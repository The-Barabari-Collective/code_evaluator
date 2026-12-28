"""
executive_summary_evaluator.py — PDF / DOCX Executive Summary Extraction & Deterministic Verifier.

Safeguards:
  - PDF extracted page-by-page with PyMuPDF (fitz); scanned/image-only pages flagged individually.
  - DOCX extracted safely via python-docx (zero macro execution); true page count uses controlled
    LibreOffice/soffice PDF conversion when available (never guesses page count from paragraphs).
  - Numerical claims checked deterministically against approved Reference Pack (±2% framework
    tolerance, explicit zero / near-zero handling, BLANK != 0).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional
import docx
import fitz  # PyMuPDF


NUMERIC_TOLERANCE_PCT = 0.02  # Official ±2% framework tolerance


def extract_pdf_summary(file_path: str) -> Dict[str, Any]:
    """Extract text page-by-page and detect scanned/image-only pages."""
    if not os.path.isfile(file_path):
        return {"status": "MISSING_FILE", "reason": "Executive summary PDF not found."}
    try:
        doc = fitz.open(file_path)
    except Exception as exc:
        return {"status": "INVALID_FILE", "reason": f"Corrupt or unreadable PDF: {exc}"}

    pages = []
    scanned_pages = []
    try:
        for idx, page in enumerate(doc):
            txt = (page.get_text("text") or "").strip()
            imgs = page.get_images(full=False)
            is_scanned = len(txt) < 30 and len(imgs) > 0
            if is_scanned:
                scanned_pages.append(idx + 1)
            pages.append({
                "page": idx + 1,
                "text": txt,
                "image_count": len(imgs),
                "is_scanned": is_scanned,
            })
        page_count = len(doc)
    finally:
        doc.close()

    full_text = "\n\n".join(p["text"] for p in pages if p["text"])
    if scanned_pages and len(scanned_pages) == page_count and not full_text.strip():
        return {
            "status": "SCANNED_PDF",
            "page_count": page_count,
            "page_count_verified": True,
            "scanned_pages": scanned_pages,
            "pages": pages,
            "text": "",
            "reason": "Scanned/image-only PDF detected; requires OCR or facilitator review.",
        }

    return {
        "status": "EXTRACTED",
        "format": "PDF",
        "page_count": page_count,
        "page_count_verified": True,
        "scanned_pages": scanned_pages,
        "pages": pages,
        "text": full_text,
    }


def extract_docx_summary(file_path: str) -> Dict[str, Any]:
    """Extract DOCX paragraphs/tables safely; render to PDF for true page count only via soffice."""
    if not os.path.isfile(file_path):
        return {"status": "MISSING_FILE", "reason": "Executive summary DOCX not found."}
    try:
        d = docx.Document(file_path)
    except Exception as exc:
        return {"status": "INVALID_FILE", "reason": f"Corrupt or unreadable DOCX: {exc}"}

    blocks: List[str] = []
    for p in d.paragraphs:
        if p.text and p.text.strip():
            blocks.append(p.text.strip())
    for tbl in d.tables:
        for row in tbl.rows:
            cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
            if cells:
                blocks.append(" | ".join(cells))

    rendered_pages = None
    page_count_verified = False
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice:
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                subprocess.run(
                    [soffice, "--headless", "--convert-to", "pdf", "--outdir", tmpdir, file_path],
                    timeout=30,
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                pdfs = [f for f in os.listdir(tmpdir) if f.lower().endswith(".pdf")]
                if pdfs:
                    pdoc = fitz.open(os.path.join(tmpdir, pdfs[0]))
                    rendered_pages = len(pdoc)
                    pdoc.close()
                    page_count_verified = True
            except Exception:
                rendered_pages = None

    return {
        "status": "EXTRACTED",
        "format": "DOCX",
        "page_count": rendered_pages,
        "page_count_verified": page_count_verified,
        "pages": [{"page": 1, "text": "\n".join(blocks), "is_scanned": False}],
        "text": "\n".join(blocks),
    }


def validate_summary_structure(extracted: Dict[str, Any]) -> Dict[str, Any]:
    """Check 1-page requirement and detect insights/recommendations headings cleanly."""
    if extracted.get("status") != "EXTRACTED":
        return {"result_level": "UNABLE_TO_VERIFY", "reason": extracted.get("reason") or "Summary unreadable."}

    text = extracted.get("text") or ""
    if not text.strip():
        return {"result_level": "NOT_ATTEMPTED", "reason": "Executive summary contains no readable text."}

    issues = []
    if extracted.get("page_count_verified") and (extracted.get("page_count") or 0) > 1:
        issues.append(f"Document is {extracted['page_count']} pages (expected 1 page).")

    # Heuristic structural markers (never replaces facilitator confirmation on prose quality)
    has_insights = bool(re.search(r"\binsight|\bfinding|\btrend|\bprofit|\brevenue", text, re.IGNORECASE))
    has_recs = bool(re.search(r"\brecommend|\baction|\bsuggest|\bnext step", text, re.IGNORECASE))
    if not has_insights or not has_recs:
        issues.append("Missing clearly separated insights or actionable recommendations.")

    if issues:
        return {"result_level": "PARTIALLY_CORRECT", "reason": " ".join(issues)}
    if not extracted.get("page_count_verified"):
        return {
            "result_level": "UNABLE_TO_VERIFY",
            "reason": "DOCX text extracted, but true page count requires LibreOffice/PDF renderer; routed to facilitator check.",
        }
    return {"result_level": "FULLY_CORRECT", "reason": "One-page structure with insights and recommendations verified."}


def classify_raw_numeric_candidates(text: str) -> List[Dict[str, Any]]:
    """Safeguard 3: Find every numeric token in prose so LLMs cannot silently miss wrong numbers."""
    candidates = []
    for m in re.finditer(r"(?<!\w)(?:[$€£₹]\s*)?-?\d[\d,]*(?:\.\d+)?(?:\s*[%KMBkmb])?(?!\w)", text or ""):
        raw = m.group(0).strip()
        start = m.start()
        prefix = (text or "")[max(0, start - 15):start]
        if re.fullmatch(r"20\d{2}", raw) or re.search(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec|Q[1-4]|FY)\s*$", prefix, re.I):
            kind = "DATE_OR_PERIOD"
        elif re.match(r"^\d+$", raw) and (text or "")[m.end():m.end() + 2] in (". ", ") "):
            kind = "LIST_ENUM"
        else:
            kind = "BUSINESS_CLAIM_CANDIDATE"
        candidates.append({"raw": raw, "kind": kind})
    return candidates


def verify_numeric_claims(
    claims: List[Dict[str, Any]],
    reference_kpis: Dict[str, Any],
    raw_text: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Deterministically check extracted numerical claims against approved reference KPIs.
    Supports both relative ±2% tolerance and explicit percentage_points tolerance.
    """
    raw_candidates = classify_raw_numeric_candidates(raw_text) if raw_text else []
    business_raw = [c["raw"] for c in raw_candidates if c["kind"] == "BUSINESS_CLAIM_CANDIDATE"]

    if not reference_kpis:
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "No approved reference KPI values provided.", "checked": [], "unmapped_candidates": business_raw}
    if not claims:
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "No structured numerical claims extracted.", "checked": [], "unmapped_candidates": business_raw}

    checked = []
    mismatches = 0
    unverified = 0
    mapped_texts = " ".join(str(c.get("source_text") or c.get("reported_value") or "") for c in claims)
    unmapped_candidates = [tok for tok in business_raw if tok not in mapped_texts and tok.replace(",", "") not in mapped_texts]

    for c in claims:
        metric_key = str(c.get("metric") or "").strip()
        dim_key = str(c.get("dimension_value") or "").strip()
        period = str(c.get("period") or "").strip()
        lookup_keys = [
            f"{metric_key}|{dim_key}|{period}".strip("|"),
            f"{metric_key}|{dim_key}".strip("|"),
            metric_key,
        ]
        ref_val = None
        matched_key = None
        for lk in lookup_keys:
            if lk in reference_kpis:
                ref_val = reference_kpis[lk]
                matched_key = lk
                break

        if matched_key is None:
            unverified += 1
            checked.append({**c, "status": "UNVERIFIED_METRIC", "reason": f"Metric '{metric_key}' not in reference pack."})
            continue

        reported = c.get("reported_value")
        if reported is None and ref_val is None:
            checked.append({**c, "status": "MATCH", "expected_value": None})
            continue
        if (reported is None) != (ref_val is None):
            mismatches += 1
            checked.append({**c, "status": "MISMATCH", "expected_value": ref_val, "reason": "BLANK vs numeric mismatch."})
            continue

        rep_f = float(reported)
        ref_f = float(ref_val)
        tol_mode = str(c.get("tolerance_mode") or "relative_pct").lower()
        if tol_mode == "percentage_points":
            pp_tol = float(c.get("tolerance_pp") or 2.0)
            ok = abs(rep_f - ref_f) <= pp_tol
        elif abs(ref_f) < 1e-6:
            ok = abs(rep_f - ref_f) <= 0.01
        else:
            ok = (abs(rep_f - ref_f) / abs(ref_f)) <= NUMERIC_TOLERANCE_PCT

        if not ok:
            mismatches += 1
        checked.append({
            **c,
            "status": "MATCH" if ok else "MISMATCH",
            "expected_value": ref_f,
            "tolerance_mode": tol_mode,
            "reason": None if ok else f"Claimed {rep_f} vs expected {ref_f} (outside tolerance).",
        })

    if unverified == len(claims) or unmapped_candidates:
        reason = "Unmapped business numbers require review." if unmapped_candidates else "None of the extracted metrics matched the reference pack."
        return {"result_level": "UNABLE_TO_VERIFY", "reason": reason, "checked": checked, "unmapped_candidates": unmapped_candidates}
    if mismatches == 0:
        return {"result_level": "FULLY_CORRECT", "reason": f"All {len(claims) - unverified} verified claims match within tolerance.", "checked": checked, "unmapped_candidates": []}
    if mismatches == 1:
        return {"result_level": "MOSTLY_CORRECT", "reason": "One numerical claim is outside tolerance.", "checked": checked, "unmapped_candidates": []}
    return {"result_level": "PARTIALLY_CORRECT", "reason": f"{mismatches} numerical claims are outside tolerance.", "checked": checked, "unmapped_candidates": []}
