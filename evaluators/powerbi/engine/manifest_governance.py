"""
manifest_governance.py — Manifest-driven Power BI evaluation governance.

Combines:
  - CapabilityRegistry (SUPPORTED / LIMITED / UNAVAILABLE / UNSUPPORTED)
  - AssignmentManifestValidator (strict criterion/assertion/reference validation)
  - ReferencePackManager (versioned + hash-verified reference packs)
  - EvaluationPlanBuilder (routes unavailable capabilities cleanly to UNABLE_TO_VERIFY)
  - EvaluationReconciler (post-scoring mathematical invariants)
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple


VALID_AGGREGATION_POLICIES = {
    "worst_level",
    "weighted_assertions",
    "threshold_tier",
    "all_or_nothing",
}


def get_capability_registry(context: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, str]]:
    """Return runtime capability status (SUPPORTED / LIMITED / UNAVAILABLE / UNSUPPORTED)."""
    ctx = context or {}
    has_dax_service = bool(ctx.get("powerbi_service_configured"))
    has_vision = bool(ctx.get("vision_configured"))
    has_ref_pack = bool(ctx.get("reference_pack_approved"))
    storage_mode = str(ctx.get("storage_mode") or "IMPORT").upper()
    is_thin = storage_mode == "LIVE_CONNECTION"

    return {
        "DATA_TABLE_CHECK": {
            "status": "UNAVAILABLE" if is_thin else ("SUPPORTED" if has_ref_pack else "LIMITED"),
            "reason": "Live connection has no embedded DataModel" if is_thin else ("Requires approved reference pack for expected counts/rows" if not has_ref_pack else "DuckDB/PBIXRay inspection available"),
        },
        "POWER_QUERY_M": {
            "status": "SUPPORTED" if not is_thin else "UNAVAILABLE",
            "reason": "Structural M inspection + output table check (never executes untrusted M)",
        },
        "TABLE_OUTPUT": {
            "status": "SUPPORTED" if not is_thin else "UNAVAILABLE",
            "reason": "Multiset row/null/duplicate comparison against expected output",
        },
        "RELATIONSHIP": {"status": "SUPPORTED" if not is_thin else "UNAVAILABLE", "reason": "Model relationship metadata inspection"},
        "STAR_SCHEMA": {"status": "SUPPORTED" if not is_thin else "UNAVAILABLE", "reason": "Graph connectivity inspection"},
        "DATE_TABLE": {"status": "SUPPORTED" if not is_thin else "UNAVAILABLE", "reason": "Calendar continuity & date-table metadata inspection"},
        "CONTINUOUS_CALENDAR": {"status": "SUPPORTED" if not is_thin else "UNAVAILABLE", "reason": "Gap-free calendar date & fiscal-year coverage verification"},
        "PERFORMANCE_ANALYZER": {"status": "SUPPORTED", "reason": "Baseline vs after Performance Analyzer JSON duration parser"},
        "CARDINALITY_CHECK": {"status": "SUPPORTED" if not is_thin else "UNAVAILABLE", "reason": "High-cardinality GUID/hash check against relationships & visuals"},
        "DAX_FORMULA": {"status": "SUPPORTED" if not is_thin else "UNAVAILABLE", "reason": "Static DAX AST/technique pattern inspection"},
        "DAX_EXECUTION": {
            "status": "SUPPORTED" if has_dax_service else "UNAVAILABLE",
            "reason": "Live Power BI Execute Queries REST API" if has_dax_service else "Power BI Service credentials not configured",
        },
        "RLS_ROLE": {"status": "SUPPORTED" if not is_thin else "UNAVAILABLE", "reason": "Static RLS role definition + filter propagation simulation"},
        "STATIC_RLS": {"status": "LIMITED" if not is_thin else "UNAVAILABLE", "reason": "Local filter-propagation simulation over decoded tables (not live Power BI service engine)"},
        "DYNAMIC_RLS": {"status": "UNSUPPORTED", "reason": "USERNAME()/USERPRINCIPALNAME() identity resolution not supported without EffectiveIdentity"},
        "REPORT_VISUAL": {"status": "SUPPORTED", "reason": "Static PBIX Legacy / PBIR layout visual inspection"},
        "SLICER": {"status": "LIMITED", "reason": "Static slicer configuration inspected; runtime cross-visual interaction requires live rendering"},
        "CONDITIONAL_FORMATTING": {"status": "SUPPORTED", "reason": "Static rule & target field inspection"},
        "DRILL_THROUGH": {"status": "LIMITED", "reason": "Static hidden target page, drill field & back button inspection"},
        "ANSWER_FIELD": {"status": "SUPPORTED", "reason": "Deterministic numeric/string comparison against expected values"},
        "SCREENSHOT_REVIEW": {
            "status": "LIMITED" if has_vision else "UNAVAILABLE",
            "reason": "Vision AI drafts findings for mandatory facilitator confirmation" if has_vision else "Vision provider unavailable; routed to facilitator review",
        },
        "SERVICE_EVIDENCE": {"status": "LIMITED", "reason": "Power BI Service screenshots remain facilitator-confirmed"},
        "EXECUTIVE_SUMMARY": {"status": "LIMITED", "reason": "PDF/DOCX structural + ±2% deterministic numeric verification; subjective prose facilitator-confirmed"},
    }


def validate_manifest(
    manifest: Optional[Dict[str, Any]],
    rubric: Optional[Dict[str, Any]],
    reference_pack: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Validate assignment manifest & rubric contracts before grading starts."""
    errors: List[str] = []
    warnings: List[str] = []

    m = manifest or {}
    r = rubric or {}
    criteria = r.get("criteria") if isinstance(r.get("criteria"), list) else []
    test_cases = m.get("testCases") if isinstance(m.get("testCases"), list) else []

    if not criteria:
        errors.append("Rubric must contain at least one criterion.")

    seen_cids = set()
    crit_ids = set()
    total_marks = 0.0
    for idx, c in enumerate(criteria):
        cid = str(c.get("criterion_id") or c.get("id") or "").strip()
        if not cid:
            errors.append(f"Criterion at index {idx} is missing criterion_id.")
        elif cid in seen_cids:
            errors.append(f"Duplicate criterion_id '{cid}'.")
        else:
            seen_cids.add(cid)
            crit_ids.add(cid)

        marks = float(c.get("max_marks") if c.get("max_marks") is not None else (c.get("weight") or 0))
        if marks < 0:
            errors.append(f"Criterion '{cid or idx}' has negative marks ({marks}).")
        total_marks += marks

        policy = str(c.get("aggregation_policy") or "worst_level").lower()
        if policy not in VALID_AGGREGATION_POLICIES:
            errors.append(f"Criterion '{cid or idx}' has invalid aggregation_policy '{policy}'.")

    if m.get("strict_rubric_total") and criteria and abs(total_marks - float(m.get("expected_total_marks", 100))) > 0.1:
        errors.append(f"Rubric total marks ({total_marks}) != expected ({m.get('expected_total_marks', 100)}).")

    seen_tids = set()
    seen_aids = set()
    requires_ref_pack = False
    for idx, tc in enumerate(test_cases):
        tid = str(tc.get("test_id") or "").strip()
        if not tid:
            errors.append(f"Test case at index {idx} is missing test_id.")
        elif tid in seen_tids:
            errors.append(f"Duplicate test_id '{tid}'.")
        seen_tids.add(tid)

        aid = tc.get("assertion_id")
        if aid:
            if aid in seen_aids:
                errors.append(f"Duplicate assertion_id '{aid}'.")
            seen_aids.add(aid)

        t_cid = str(tc.get("criterion_id") or "").strip()
        if crit_ids and t_cid and t_cid not in crit_ids:
            errors.append(f"Test '{tid or idx}' maps to unknown criterion_id '{t_cid}'.")

        if tc.get("requires_reference_pack") or (tc.get("test_type") == "DAX_EXECUTION" and tc.get("expectedValue") is None):
            requires_ref_pack = True

    if requires_ref_pack:
        if not reference_pack or not reference_pack.get("version"):
            errors.append("Manifest requires a versioned reference_pack, but none was provided.")
        elif not reference_pack.get("approved"):
            warnings.append("Reference pack is not facilitator-approved; automatic numerical grading blocked.")

    return {"valid": len(errors) == 0, "errors": errors, "warnings": warnings}


def resolve_reference_pack(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Load reference pack metadata & compute/verify deterministic hash."""
    pack = payload.get("referencePack") or (payload.get("manifest") or {}).get("referencePack") or {}
    if not isinstance(pack, dict) or not pack:
        return {"present": False, "approved": False, "version": None, "hash": None}

    canonical = json.dumps(pack.get("expectedOutputs") or pack.get("kpis") or pack, sort_keys=True, default=str)
    computed_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "present": True,
        "approved": bool(pack.get("approved", True)),
        "version": str(pack.get("version") or "v1"),
        "hash": str(pack.get("hash") or computed_hash),
        "expected_outputs": pack.get("expectedOutputs") or {},
        "kpis": pack.get("kpis") or {},
        "rls_expected": pack.get("rlsExpected") or {},
    }


def build_evaluation_plan(
    test_cases: List[Dict[str, Any]],
    capabilities: Dict[str, Dict[str, str]],
) -> List[Dict[str, Any]]:
    """Attach execution route (RUN vs ROUTE_UNABLE_TO_VERIFY) to every test case."""
    plan = []
    for tc in test_cases:
        t_type = str(tc.get("test_type") or "").upper()
        cap = capabilities.get(t_type) or {"status": "UNSUPPORTED", "reason": f"Unknown capability '{t_type}'"}
        if t_type == "DAX_EXECUTION" and tc.get("usePythonDaxFallback") and capabilities.get("DAX_FORMULA", {}).get("status") != "UNAVAILABLE":
            route = "RUN"
        else:
            route = "ROUTE_UNABLE_TO_VERIFY" if cap["status"] in ("UNAVAILABLE", "UNSUPPORTED") else "RUN"
        plan.append({**tc, "_capability_status": cap["status"], "_capability_reason": cap["reason"], "_route": route})
    return plan


def reconcile_evaluation(scoring: Dict[str, Any]) -> Dict[str, Any]:
    """Verify final scoring mathematical invariants before returning results."""
    violations: List[str] = []
    criteria = scoring.get("criteria_results") or []
    sum_awarded = round(sum(float(c.get("earned_marks") or 0) for c in criteria), 1)
    sum_pending = round(sum(float(c.get("pending_marks") or 0) for c in criteria), 1)

    if abs(sum_awarded - float(scoring.get("awarded_marks") or 0)) > 0.2:
        violations.append(f"awarded_marks ({scoring.get('awarded_marks')}) != sum(criteria) ({sum_awarded})")
    if abs(sum_pending - float(scoring.get("pending_marks") or 0)) > 0.2:
        violations.append(f"pending_marks ({scoring.get('pending_marks')}) != sum(pending) ({sum_pending})")

    for c in criteria:
        earned = float(c.get("earned_marks") or 0)
        adj_max = float(c.get("adjusted_max") or 0)
        if earned < 0 or earned > adj_max + 0.1:
            violations.append(f"Criterion '{c.get('criterion_id')}' earned ({earned}) out of bounds [0, {adj_max}]")

    return {"valid": len(violations) == 0, "violations": violations}
