import crypto from 'crypto';
import fs from 'fs';
import fsp from 'fs/promises';
import os from 'os';
import path from 'path';
import { Readable } from 'stream';
import { assertSafeUrl } from '../visual/utils/urlGuard.js';

const MAX_PBIX_BYTES = parseInt(process.env.POWERBI_MAX_FILE_BYTES || String(100 * 1024 * 1024), 10);
const MAX_SCREENSHOT_BYTES = 10 * 1024 * 1024;
const MAX_SCREENSHOTS = 10;
const MAX_REDIRECTS = 8;

const DISALLOWED_FORMATS = ['.pbit', '.xlsx', '.xls', '.csv', '.pdf', '.pbip'];
const IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg']);

function parseGoogleDriveTarget(rawUrl) {
  try {
    const u = new URL(rawUrl.trim());
    if (u.hostname.toLowerCase() !== 'drive.google.com') return null;
    const resourceKey = u.searchParams.get('resourcekey') || u.searchParams.get('resourceKey') || null;
    const folderMatch = u.pathname.match(/\/folders\/([a-zA-Z0-9_-]+)/);
    if (folderMatch) return { kind: 'folder', id: folderMatch[1], resourceKey };
    const fileMatch = u.pathname.match(/\/file\/d\/([a-zA-Z0-9_-]+)/);
    if (fileMatch) return { kind: 'file', id: fileMatch[1], resourceKey };
    const idParam = u.searchParams.get('id');
    if (idParam && /^[a-zA-Z0-9_-]+$/.test(idParam)) return { kind: 'file', id: idParam, resourceKey };
    return { kind: 'unknown', id: null, resourceKey };
  } catch {
    return null;
  }
}

async function streamUrlToFile(targetUrl, destPath, maxBytes, extraHeaders = {}) {
  let currentUrl = targetUrl;
  let res = null;
  for (let hop = 0; hop <= MAX_REDIRECTS; hop++) {
    await assertSafeUrl(currentUrl);
    res = await fetch(currentUrl, { redirect: 'manual', headers: extraHeaders, signal: AbortSignal.timeout(60000) });
    if ([301, 302, 303, 307, 308].includes(res.status)) {
      const loc = res.headers.get('location');
      if (!loc) throw new Error(`HTTP ${res.status} redirect without Location.`);
      currentUrl = new URL(loc, currentUrl).href;
      continue;
    }
    break;
  }
  if (!res || !res.ok || !res.body) {
    const code = res ? res.status : 0;
    const err = new Error(`Download failed with HTTP ${code}`);
    err.httpStatus = code;
    throw err;
  }

  const contentType = String(res.headers.get('content-type') || '').toLowerCase();
  if (contentType.includes('text/html')) {
    const err = new Error('Link returned an HTML login/warning page instead of a .pbix file. Ensure Google Drive link sharing is set to "Anyone with the link" or upload the .pbix directly.');
    err.submissionStatus = 'LINK_NOT_ACCESSIBLE';
    throw err;
  }

  const contentLength = Number(res.headers.get('content-length') || 0);
  if (contentLength > maxBytes) {
    const err = new Error(`File size exceeds limit (${(maxBytes / 1024 / 1024).toFixed(0)}MB).`);
    err.submissionStatus = 'TOO_LARGE';
    throw err;
  }

  const hash = crypto.createHash('sha256');
  let bytes = 0;
  const ws = fs.createWriteStream(destPath);
  try {
    const readable = Readable.fromWeb(res.body);
    for await (const chunk of readable) {
      bytes += chunk.length;
      if (bytes > maxBytes) {
        const err = new Error(`File size exceeds limit (${(maxBytes / 1024 / 1024).toFixed(0)}MB).`);
        err.submissionStatus = 'TOO_LARGE';
        throw err;
      }
      hash.update(chunk);
      if (!ws.write(chunk)) {
        await new Promise((r) => ws.once('drain', r));
      }
    }
  } finally {
    ws.end();
  }
  await new Promise((r) => ws.on('finish', r));
  return { sha256: hash.digest('hex'), sizeBytes: bytes };
}

async function getDriveServiceAccountToken() {
  const raw = process.env.GOOGLE_SERVICE_ACCOUNT_JSON;
  if (!raw) return null;
  try {
    const sa = JSON.parse(raw);
    if (!sa.client_email || !sa.private_key) return null;
    const now = Math.floor(Date.now() / 1000);
    const hdr = Buffer.from(JSON.stringify({ alg: 'RS256', typ: 'JWT' })).toString('base64url');
    const claim = {
      iss: sa.client_email,
      scope: 'https://www.googleapis.com/auth/drive.readonly',
      aud: 'https://oauth2.googleapis.com/token',
      iat: now,
      exp: now + 3600,
    };
    if (process.env.GOOGLE_DRIVE_IMPERSONATE_EMAIL) claim.sub = process.env.GOOGLE_DRIVE_IMPERSONATE_EMAIL;
    const pay = Buffer.from(JSON.stringify(claim)).toString('base64url');
    const sig = crypto.createSign('RSA-SHA256').update(`${hdr}.${pay}`).sign(sa.private_key, 'base64url');
    const res = await fetch('https://oauth2.googleapis.com/token', {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: `grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer&assertion=${hdr}.${pay}.${sig}`,
      signal: AbortSignal.timeout(15000),
    });
    if (!res.ok) return null;
    const data = await res.json();
    return data.access_token || null;
  } catch {
    return null;
  }
}

async function fetchDriveJson(apiUrl, apiKey, resourceKey, bearerToken = null) {
  const headers = {};
  if (bearerToken) headers.Authorization = `Bearer ${bearerToken}`;
  if (resourceKey) headers['X-Goog-Drive-Resource-Keys'] = resourceKey;
  const sep = apiUrl.includes('?') ? '&' : '?';
  const urlWithKey = !bearerToken && apiKey ? `${apiUrl}${sep}key=${encodeURIComponent(apiKey)}` : apiUrl;
  const res = await fetch(urlWithKey, { headers, signal: AbortSignal.timeout(30000) });
  if (!res.ok) {
    const err = new Error(`Google Drive API HTTP ${res.status}`);
    err.httpStatus = res.status;
    throw err;
  }
  return res.json();
}

function pickBestPbix(pbixFiles, assignmentName = '') {
  if (pbixFiles.length === 1) return { chosen: pbixFiles[0], multipleFlag: false };
  const normAssign = String(assignmentName || '').toLowerCase().replace(/[^a-z0-9]/g, '');
  if (normAssign) {
    const match = pbixFiles.find((f) =>
      String(f.name || '').toLowerCase().replace(/[^a-z0-9]/g, '').includes(normAssign)
    );
    if (match) return { chosen: match, multipleFlag: true };
  }
  const sorted = [...pbixFiles].sort((a, b) => new Date(b.modifiedTime || 0) - new Date(a.modifiedTime || 0));
  return { chosen: sorted[0], multipleFlag: true };
}

async function resolveJobScreenshots(rawShots, workDir) {
  const list = Array.isArray(rawShots) ? rawShots.slice(0, MAX_SCREENSHOTS) : [];
  const out = [];
  for (let i = 0; i < list.length; i++) {
    const item = list[i];
    const url = typeof item === 'string' ? item : (item?.url || item?.path || '');
    if (!url) continue;
    if (url.startsWith('http://') || url.startsWith('https://')) {
      const extMatch = url.split('?')[0].match(/\.(png|jpe?g)$/i);
      const ext = extMatch ? `.${extMatch[1].toLowerCase()}` : '.png';
      const dest = path.join(workDir, `upload_shot_${i + 1}${ext}`);
      try {
        await streamUrlToFile(url, dest, MAX_SCREENSHOT_BYTES);
        out.push({ name: item?.name || `screenshot_${i + 1}${ext}`, path: dest });
      } catch {
        // Ignore unreadable optional screenshot URL so .pbix evaluation still proceeds
      }
    } else {
      out.push(typeof item === 'string' ? { name: path.basename(item), path: item } : item);
    }
  }
  return out;
}

/**
 * Snapshot a Power BI submission (.pbix + optional screenshots) into workDir.
 * Returns early non-zero status objects on access/format/missing-file errors.
 */
export async function loadPowerBiSubmission(jobData, workDir) {
  await fsp.mkdir(workDir, { recursive: true });
  const rawUrl = (jobData.fileUrl || jobData.submission_file_url || jobData.submission_link || jobData.filePath || '').trim();
  const assignmentName = jobData.assignmentName || jobData.assignment_name || '';

  if (!rawUrl) {
    return { status: 'MISSING_FILE', error: 'No .pbix file or Google Drive link was submitted.' };
  }

  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(rawUrl) && !rawUrl.startsWith('http://') && !rawUrl.startsWith('https://')) {
    return { status: 'LINK_NOT_ACCESSIBLE', error: 'Disallowed URL scheme. Use HTTPS or upload the .pbix file directly.' };
  }

  // Local path (used in tests / direct local files within temp/workspace)
  if (!rawUrl.startsWith('http://') && !rawUrl.startsWith('https://')) {
    const resolved = path.resolve(rawUrl);
    const tmpBase = path.resolve(os.tmpdir());
    const cwdBase = path.resolve(process.cwd());
    if (!resolved.startsWith(tmpBase) && !resolved.startsWith(cwdBase)) {
      return { status: 'INVALID_FILE', error: 'Local file path outside allowed temporary/workspace directories.' };
    }
    const lower = resolved.toLowerCase();
    if (DISALLOWED_FORMATS.some((ext) => lower.endsWith(ext))) {
      return { status: 'WRONG_FORMAT', error: 'Upload the .pbix saved from Power BI Desktop (not .pbit, .xlsx, .pdf, or PBIP).' };
    }
    const stat = await fsp.stat(resolved).catch(() => null);
    if (!stat || !stat.isFile()) return { status: 'MISSING_FILE', error: 'Submitted .pbix file not found.' };
    if (stat.size > MAX_PBIX_BYTES) return { status: 'TOO_LARGE', error: 'Submitted .pbix exceeds size limit.' };
    const dest = path.join(workDir, path.basename(resolved));
    await fsp.copyFile(resolved, dest);
    const buf = await fsp.readFile(dest);
    const sha256 = crypto.createHash('sha256').update(buf).digest('hex');
    return {
      status: 'READY_FOR_EXTRACTION',
      pbixPath: dest,
      fileName: path.basename(resolved),
      sha256,
      sizeBytes: stat.size,
      screenshots: Array.isArray(jobData.screenshots) ? jobData.screenshots.slice(0, MAX_SCREENSHOTS) : [],
      flags: [],
    };
  }

  // Check explicit non-PBIX extension or Google Docs/Sheets URLs
  let parsedHostname = '';
  let parsedUrlObj = null;
  try {
    parsedUrlObj = new URL(rawUrl);
    parsedHostname = parsedUrlObj.hostname.toLowerCase();
  } catch {}
  if (parsedHostname === 'docs.google.com') {
    return { status: 'WRONG_FORMAT', error: 'Upload the .pbix saved from Power BI Desktop (not a Google Sheet, Doc, or Slides link).' };
  }
  const cleanPath = rawUrl.split('?')[0].toLowerCase();
  if (parsedHostname !== 'drive.google.com' && DISALLOWED_FORMATS.some((ext) => cleanPath.endsWith(ext))) {
    return { status: 'WRONG_FORMAT', error: 'Upload the .pbix saved from Power BI Desktop (not .pbit, .xlsx, .pdf, or PBIP).' };
  }

  const driveInfo = parseGoogleDriveTarget(rawUrl);
  const driveApiKey = process.env.GOOGLE_DRIVE_API_KEY || '';
  const serviceToken = (driveInfo && driveInfo.id) ? await getDriveServiceAccountToken() : null;

  if (driveInfo && driveInfo.id && (serviceToken || driveApiKey)) {
    try {
      const flags = [];
      let chosenFile = null;
      const screenshots = [];

      if (driveInfo.kind === 'folder') {
        const q = encodeURIComponent(`'${driveInfo.id}' in parents and trashed = false`);
        const fields = encodeURIComponent('files(id,name,mimeType,size,modifiedTime)');
        const listing = await fetchDriveJson(
          `https://www.googleapis.com/drive/v3/files?q=${q}&fields=${fields}&pageSize=100`,
          driveApiKey,
          driveInfo.resourceKey,
          serviceToken
        );
        const allFiles = listing.files || [];
        const pbixFiles = allFiles.filter((f) => String(f.name || '').toLowerCase().endsWith('.pbix'));
        if (pbixFiles.length === 0) {
          const hasWrong = allFiles.some((f) => DISALLOWED_FORMATS.some((ext) => String(f.name || '').toLowerCase().endsWith(ext)));
          return {
            status: hasWrong ? 'WRONG_FORMAT' : 'MISSING_FILE',
            error: hasWrong
              ? 'Folder contains an unsupported format instead of .pbix. Upload the .pbix saved from Power BI Desktop.'
              : 'No .pbix file found in the submitted Google Drive folder.',
          };
        }
        const { chosen, multipleFlag } = pickBestPbix(pbixFiles, assignmentName);
        chosenFile = chosen;
        if (multipleFlag) flags.push(`MULTIPLE_PBIX_IN_FOLDER:${chosen.name}`);

        const imgFiles = allFiles
          .filter((f) => IMAGE_EXTS.has(path.extname(String(f.name || '')).toLowerCase()))
          .slice(0, MAX_SCREENSHOTS);
        for (const img of imgFiles) {
          const imgPath = path.join(workDir, `shot_${screenshots.length + 1}_${path.basename(img.name)}`);
          const headers = {};
          if (serviceToken) headers.Authorization = `Bearer ${serviceToken}`;
          if (driveInfo.resourceKey) headers['X-Goog-Drive-Resource-Keys'] = `${img.id}/${driveInfo.resourceKey}`;
          const dlUrl = serviceToken
            ? `https://www.googleapis.com/drive/v3/files/${img.id}?alt=media`
            : `https://www.googleapis.com/drive/v3/files/${img.id}?alt=media&key=${encodeURIComponent(driveApiKey)}`;
          await streamUrlToFile(dlUrl, imgPath, MAX_SCREENSHOT_BYTES, headers);
          screenshots.push({ name: img.name, path: imgPath });
        }
      } else {
        chosenFile = await fetchDriveJson(
          `https://www.googleapis.com/drive/v3/files/${driveInfo.id}?fields=id,name,mimeType,size,modifiedTime`,
          driveApiKey,
          driveInfo.resourceKey,
          serviceToken
        );
        const lname = String(chosenFile.name || '').toLowerCase();
        if (DISALLOWED_FORMATS.some((ext) => lname.endsWith(ext))) {
          return { status: 'WRONG_FORMAT', error: 'Upload the .pbix saved from Power BI Desktop.' };
        }
        if (!lname.endsWith('.pbix')) {
          return { status: 'WRONG_FORMAT', error: `Expected a .pbix file, received '${chosenFile.name}'.` };
        }
      }

      const pbixPath = path.join(workDir, path.basename(chosenFile.name || 'submission.pbix'));
      const headers = {};
      if (serviceToken) headers.Authorization = `Bearer ${serviceToken}`;
      if (driveInfo.resourceKey) headers['X-Goog-Drive-Resource-Keys'] = `${chosenFile.id}/${driveInfo.resourceKey}`;
      const pbixDlUrl = serviceToken
        ? `https://www.googleapis.com/drive/v3/files/${chosenFile.id}?alt=media`
        : `https://www.googleapis.com/drive/v3/files/${chosenFile.id}?alt=media&key=${encodeURIComponent(driveApiKey)}`;
      const { sha256, sizeBytes } = await streamUrlToFile(
        pbixDlUrl,
        pbixPath,
        MAX_PBIX_BYTES,
        headers
      );
      if (jobData.dueDate && chosenFile.modifiedTime && new Date(chosenFile.modifiedTime) > new Date(jobData.dueDate)) {
        flags.push('EDITED_AFTER_DEADLINE');
      }
      const extraShots = await resolveJobScreenshots(jobData.screenshots, workDir);
      return {
        status: 'READY_FOR_EXTRACTION',
        pbixPath,
        fileName: chosenFile.name,
        sha256,
        sizeBytes,
        originalModifiedAt: chosenFile.modifiedTime || null,
        screenshots: [...screenshots, ...extraShots].slice(0, MAX_SCREENSHOTS),
        flags,
      };
    } catch (err) {
      if (err.submissionStatus === 'TOO_LARGE') return { status: 'TOO_LARGE', error: err.message };
      if (err.httpStatus === 401 || err.httpStatus === 403 || err.httpStatus === 404) {
        return {
          status: 'LINK_NOT_ACCESSIBLE',
          error: 'Google Drive link is private or deleted. Share as "Anyone with the link - Viewer" and resubmit.',
        };
      }
      return { status: 'LINK_NOT_ACCESSIBLE', error: err.message };
    }
  }

  if (driveInfo && driveInfo.kind === 'folder' && !(serviceToken || driveApiKey)) {
    return {
      status: 'LINK_NOT_ACCESSIBLE',
      error: 'Google Drive folder links require GOOGLE_DRIVE_API_KEY in central-evaluator/.env. Paste a direct .pbix file link (https://drive.google.com/file/d/.../view) instead.',
    };
  }

  // Direct presigned S3, GitHub raw, or public Drive uc?export=download URL
  let normalizedDirectUrl = rawUrl;
  if (parsedHostname === 'github.com' && parsedUrlObj) {
    const ghMatch = parsedUrlObj.pathname.match(/^\/([^/]+)\/([^/]+)\/(?:blob|blame|raw)\/(.+)$/);
    if (ghMatch) {
      normalizedDirectUrl = `https://raw.githubusercontent.com/${ghMatch[1]}/${ghMatch[2]}/${ghMatch[3]}`;
    }
  }
  const downloadUrl =
    driveInfo && driveInfo.kind === 'file' && driveInfo.id
      ? `https://drive.google.com/uc?export=download&id=${encodeURIComponent(driveInfo.id)}`
      : normalizedDirectUrl;
  const dest = path.join(workDir, 'submission.pbix');
  try {
    const { sha256, sizeBytes } = await streamUrlToFile(downloadUrl, dest, MAX_PBIX_BYTES);
    const resolvedShots = await resolveJobScreenshots(jobData.screenshots, workDir);
    return {
      status: 'READY_FOR_EXTRACTION',
      pbixPath: dest,
      fileName: path.basename(cleanPath) || 'submission.pbix',
      sha256,
      sizeBytes,
      screenshots: resolvedShots,
      flags: [],
    };
  } catch (err) {
    if (err.submissionStatus === 'TOO_LARGE') return { status: 'TOO_LARGE', error: err.message };
    return { status: 'LINK_NOT_ACCESSIBLE', error: err.message };
  }
}
