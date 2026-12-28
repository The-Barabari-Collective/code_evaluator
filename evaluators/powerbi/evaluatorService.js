import crypto from 'crypto';
import fsp from 'fs/promises';
import os from 'os';
import path from 'path';
import { spawn } from 'child_process';
import { fileURLToPath } from 'url';
import logger from '../../config/logger.js';
import { getCachedEvaluation, setCachedEvaluation } from '../../services/evaluationCache.js';
import { loadPowerBiSubmission } from './submissionLoader.js';
import { scorePowerBiSubmission } from './scoringContract.js';
import { generatePowerBiFeedback } from './aiFeedback.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ENGINE_SCRIPT = path.join(__dirname, 'engine', 'powerbi_evaluator.py');
const ENGINE_TIMEOUT_MS = parseInt(process.env.POWERBI_ENGINE_TIMEOUT_MS || '120000', 10);

function runPythonEvaluator(inputPayload) {
  return new Promise((resolve, reject) => {
    const pyBin = process.env.PYTHON_BIN || (process.platform === 'win32' ? 'python' : 'python3');
    const child = spawn(pyBin, [ENGINE_SCRIPT], {
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
    });

    let stdout = '';
    let stderr = '';
    const timer = setTimeout(() => {
      child.kill('SIGKILL');
      reject(new Error(`Power BI Python engine timed out after ${ENGINE_TIMEOUT_MS}ms`));
    }, ENGINE_TIMEOUT_MS);

    child.stdout.on('data', (d) => { stdout += d.toString(); });
    child.stderr.on('data', (d) => { stderr += d.toString(); });
    child.on('error', (err) => {
      clearTimeout(timer);
      reject(err);
    });
    child.on('close', (code) => {
      clearTimeout(timer);
      if (code !== 0) {
        return reject(new Error(`Power BI Python engine exited ${code}: ${stderr.slice(0, 500)}`));
      }
      try {
        resolve(JSON.parse(stdout));
      } catch (e) {
        reject(new Error(`Invalid JSON from Power BI engine: ${e.message}. stderr=${stderr.slice(0, 300)}`));
      }
    });

    child.stdin.write(JSON.stringify(inputPayload));
    child.stdin.end();
  });
}

/**
 * Stage A + Stage B: Download ideal .pbix and extract expectedOutputs, schema, and KPIs.
 */
export async function extractPowerBiReferencePack(referenceUrl, testCases = []) {
  const workDir = await fsp.mkdtemp(path.join(os.tmpdir(), 'pbi-refpack-'));
  try {
    const loaded = await loadPowerBiSubmission({ submission_link: referenceUrl }, workDir);
    if (loaded.status !== 'READY_FOR_EXTRACTION') {
      return {
        approved: false,
        stage_b_status: 'FIX_THE_PACK',
        sourceUrl: referenceUrl,
        error: loaded.error || `Reference .pbix could not be loaded (${loaded.status}).`,
      };
    }
    const result = await runPythonEvaluator({
      mode: 'extract_reference_pack',
      filePath: loaded.pbixPath,
      testCases: Array.isArray(testCases) ? testCases : [],
    });
    return {
      ...result,
      sourceUrl: referenceUrl,
    };
  } finally {
    await fsp.rm(workDir, { recursive: true, force: true }).catch(() => {});
  }
}

/**
 * Evaluate a single Power BI submission end-to-end with caching and guaranteed cleanup.
 */
export async function evaluatePowerBiSubmission(jobData = {}, jobId = 'local') {
  const workDir = await fsp.mkdtemp(path.join(os.tmpdir(), `pbi-eval-${jobId}-`));
  try {
    const loaded = await loadPowerBiSubmission(jobData, workDir);
    if (loaded.status !== 'READY_FOR_EXTRACTION') {
      return {
        evaluation_status: loaded.status,
        score: null,
        marks: null,
        feedback: {
          summary: loaded.error || `Submission could not be evaluated (${loaded.status}).`,
          strengths: [],
          issues: [loaded.error || loaded.status],
          breakdown: [],
        },
        requires_facilitator_review: true,
      };
    }

    const screenshotHashes = [];
    for (const sc of (loaded.screenshots || [])) {
      const sPath = typeof sc === 'string' ? sc : sc?.path;
      if (sPath) {
        try {
          const buf = await fsp.readFile(sPath);
          screenshotHashes.push(crypto.createHash('sha256').update(buf).digest('hex'));
        } catch {
          screenshotHashes.push(String(sPath));
        }
      } else {
        screenshotHashes.push(JSON.stringify(sc));
      }
    }

    const rubric = jobData.rubric || { criteria: [] };
    const manifest = jobData.manifest || (jobData.testCases ? { testCases: jobData.testCases } : {});
    const cacheInput = JSON.stringify({
      sha256: loaded.sha256,
      answerFields: jobData.answerFields || {},
      screenshotHashes,
      flags: loaded.flags || [],
      batchNotApplicableIds: jobData.batchNotApplicableIds || [],
      manifestVersion: manifest.version || 'v1',
      referencePackVersion: jobData.referencePackVersion || manifest.referencePackVersion || 'v1',
      referencePackHash: jobData.referencePackHash || manifest.referencePackHash || '',
      extractorVersion: '1.3.0',
      pbixParserVersion: '1.1.0',
      reportParserVersion: '1.1.0',
      daxAdapterVersion: '1.1.0',
      scoringContractVersion: '1.1.0',
      comparisonPolicyVersion: '1.0.0',
    });

    if (!jobData.bypassCache && !jobData.skipCache && !jobData.reEvaluate) {
      const cached = await getCachedEvaluation('powerbi', rubric, cacheInput, '', manifest.testCases || []);
      if (cached && cached.evaluation_status === 'EVALUATED' && !cached.is_provisional) {
        return cached;
      }
    }

    const engineOut = await runPythonEvaluator({
      submissionId: jobData.submissionId || jobId,
      assignmentId: jobData.assignmentId || 'powerbi',
      filePath: loaded.pbixPath,
      rubric,
      manifest,
      answerFields: jobData.answerFields || {},
      screenshots: loaded.screenshots || [],
    });

    if (['MISSING_FILE', 'INVALID_FILE', 'TOO_LARGE'].includes(engineOut.evaluation_status)) {
      return {
        evaluation_status: engineOut.evaluation_status,
        score: null,
        marks: null,
        feedback: {
          summary: engineOut.error || `Submission flagged as ${engineOut.evaluation_status}.`,
          strengths: [],
          issues: [engineOut.error || engineOut.evaluation_status],
          breakdown: [],
        },
        requires_facilitator_review: true,
      };
    }

    const scoring = scorePowerBiSubmission(
      rubric,
      engineOut.test_results || [],
      jobData.batchNotApplicableIds || manifest.batchNotApplicableIds || []
    );

    const feedback = await generatePowerBiFeedback(
      scoring,
      engineOut.evidence || {},
      jobData.assignmentName || jobData.assignment_name || 'Power BI Assignment'
    );

    const finalResult = {
      evaluation_status: 'EVALUATED',
      score: scoring.final_score,
      marks: scoring.final_score,
      awarded_marks: scoring.awarded_marks,
      pending_marks: scoring.pending_marks,
      max_score: scoring.max_score,
      is_provisional: scoring.is_provisional,
      display_summary: scoring.display_summary,
      requires_facilitator_review: scoring.requires_facilitator_review || (loaded.flags || []).length > 0,
      flags: [...(loaded.flags || []), ...(scoring.integrity_flags || [])],
      sha256: loaded.sha256,
      feedback,
      criteria_results: scoring.criteria_results,
      test_results: engineOut.test_results || [],
    };

    if (!finalResult.is_provisional) {
      await setCachedEvaluation('powerbi', rubric, cacheInput, '', manifest.testCases || [], finalResult);
    }

    return finalResult;
  } catch (err) {
    logger.error(`[PowerBI] Evaluation failed for job ${jobId}: ${err.message}`);
    return {
      evaluation_status: 'EVALUATION_ERROR',
      score: null,
      marks: null,
      error: err.message,
      feedback: {
        summary: `Evaluation encountered an internal error (${err.message}). Marked for facilitator review.`,
        strengths: [],
        issues: [err.message],
        breakdown: [],
      },
      requires_facilitator_review: true,
    };
  } finally {
    await fsp.rm(workDir, { recursive: true, force: true }).catch(() => {});
  }
}
