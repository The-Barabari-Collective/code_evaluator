"""
powerbi_evaluator.py — Deterministic Power BI test-case & assertion evaluator.

Reads a JSON job payload from stdin and writes normalized test & evidence results to stdout.
Never awards marks for presence alone; never turns evaluator limitations into 0.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional

from dax_execution_adapter import DaxExecutionAdapter, compare_numeric_values
from dax_pattern_evaluator import DaxEngine, UnsupportedDaxError, _to_date
from executive_summary_evaluator import extract_docx_summary, extract_pdf_summary, validate_summary_structure, verify_numeric_claims
from manifest_governance import build_evaluation_plan, get_capability_registry, resolve_reference_pack, validate_manifest
from pbix_extractor import extract_pbix
from rls_simulator import simulate_static_rls
from visual_evidence_evaluator import build_deepseek_vision_fn, evaluate_visual_evidence


def _find_table(tables: List[Dict[str, Any]], target_name: str, expected_cols: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
    """Find table by exact/case-insensitive name first, then by unambiguous structural column match."""
    if not tables:
        return None
    target_lower = (target_name or "").strip().lower()
    for t in tables:
        if (t.get("table_name") or "").strip().lower() == target_lower:
            return t
    target_norm = re.sub(r"[\s_]+", "", target_lower)
    if target_norm:
        for t in tables:
            if re.sub(r"[\s_]+", "", (t.get("table_name") or "").strip().lower()) == target_norm:
                return t
    if expected_cols:
        req_set = {c.strip().lower() for c in expected_cols if c}
        matches = []
        for t in tables:
            cols = {
                ((c.get("ColumnName") if isinstance(c, dict) else c) or "").strip().lower()
                for c in (t.get("columns") or [])
            }
            if req_set and req_set.issubset(cols):
                matches.append(t)
        if len(matches) == 1:
            return matches[0]
    return None


def _find_measure(measures: List[Dict[str, Any]], target_name: str, formula_hints: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
    """Find measure by name (normalized) or unambiguous formula/keyword content."""
    norm_target = re.sub(r"[^a-z0-9]", "", (target_name or "").lower())
    for m in measures:
        m_name = str(m.get("Name") or m.get("MeasureName") or "")
        if re.sub(r"[^a-z0-9]", "", m_name.lower()) == norm_target and norm_target:
            return m
    if formula_hints:
        for m in measures:
            expr = str(m.get("Expression") or "").upper()
            if all(h.upper() in expr for h in formula_hints):
                return m
    return None


def _compare_table_rows(actual_rows: List[Dict[str, Any]], expected_rows: List[Dict[str, Any]]) -> Optional[str]:
    """Multiset comparison of actual vs expected table rows across expected columns. Returns mismatch reason or None."""
    if not expected_rows:
        return None
    exp_cols = sorted({str(k).strip().lower() for r in expected_rows for k in r.keys()})
    def _norm_row(row: Dict[str, Any]) -> tuple:
        lower_map = {str(k).strip().lower(): ("" if v is None else str(v).strip()) for k, v in row.items()}
        return tuple((c, lower_map.get(c, "")) for c in exp_cols)

    from collections import Counter
    exp_counter = Counter(_norm_row(r) for r in expected_rows)
    act_counter = Counter(_norm_row(r) for r in actual_rows)
    if exp_counter == act_counter:
        return None
    missing = sum((exp_counter - act_counter).values())
    extra = sum((act_counter - exp_counter).values())
    return f"Table cell values do not match expected output ({missing} missing row(s), {extra} unexpected row(s))."


def _eval_data_table_check(tc: Dict[str, Any], evidence: Dict[str, Any]) -> Dict[str, Any]:
    tables = (evidence.get("data_evidence") or {}).get("tables") or []
    if evidence.get("model_status") != "EXTRACTED":
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "Semantic model could not be extracted from .pbix."}

    tbl = _find_table(tables, tc.get("tableName", ""), tc.get("expectedColumns"))
    if not tbl:
        return {"result_level": "NOT_ATTEMPTED", "reason": f"Expected table '{tc.get('tableName')}' not found in model."}

    exp_rows = tc.get("expectedRowCount")
    actual_rows = tbl.get("row_count")
    if actual_rows is None:
        return {"result_level": "UNABLE_TO_VERIFY", "reason": f"Row count unreadable for '{tbl.get('table_name')}'."}

    assertions = []
    if exp_rows is not None:
        passed = int(actual_rows) == int(exp_rows)
        assertions.append({
            "assertion_id": tc.get("assertion_id") or f"AS_{tc.get('test_id')}_ROWS",
            "passed": passed,
            "actual": actual_rows,
            "expected": exp_rows,
        })
        if not passed:
            if abs(int(actual_rows) - int(exp_rows)) == 1:
                return {"result_level": "MOSTLY_CORRECT", "reason": f"Row count off by 1 ({actual_rows} vs {exp_rows}, likely unpromoted header).", "assertions": assertions}
            return {"result_level": "PARTIALLY_CORRECT", "reason": f"Row count mismatch on '{tbl.get('table_name')}': got {actual_rows}, expected {exp_rows}.", "assertions": assertions}

    exp_rows_data = tc.get("expectedRows")
    if isinstance(exp_rows_data, list) and exp_rows_data:
        actual_rows_data = tbl.get("rows")
        if actual_rows_data is None:
            return {"result_level": "UNABLE_TO_VERIFY", "reason": f"Table rows unreadable for '{tbl.get('table_name')}'."}
        mismatch = _compare_table_rows(actual_rows_data, exp_rows_data)
        if mismatch:
            return {"result_level": "INCORRECT", "reason": mismatch, "assertions": assertions}

    return {"result_level": "FULLY_CORRECT", "reason": f"Table '{tbl.get('table_name')}' matches expected structure/row count ({actual_rows}).", "assertions": assertions}


def _eval_power_query_check(tc: Dict[str, Any], evidence: Dict[str, Any]) -> Dict[str, Any]:
    """Separate M Structural validation from M Output validation."""
    queries = (evidence.get("power_query_evidence") or {}).get("queries") or []
    mashup = (evidence.get("power_query_evidence") or {}).get("datamashup_m") or []
    all_m_text = "\n".join(
        [str(q.get("Expression") or "") for q in queries] + [str(m.get("expression") or "") for m in mashup]
    )

    if not all_m_text.strip():
        if str(tc.get("test_type") or "").upper() == "TABLE_OUTPUT" and not (tc.get("requiredMTokens") or []) and tc.get("tableName"):
            return _eval_data_table_check(tc, evidence)
        if tc.get("allowExcelPreclean"):
            return {"result_level": "PARTIALLY_CORRECT", "reason": "No Power Query M steps found (main Power Query technique bypassed; capped at 50%)."}
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "No Power Query M expressions extracted."}

    target_table = (tc.get("tableName") or "").strip()
    m_text = all_m_text
    if target_table and queries:
        target_names = {target_table.lower()}
        tables = (evidence.get("data_evidence") or {}).get("tables") or []
        matched_tbl = _find_table(tables, target_table, tc.get("expectedColumns"))
        if matched_tbl and matched_tbl.get("table_name"):
            target_names.add(str(matched_tbl["table_name"]).strip().lower())
        scoped_exprs = [
            str(q.get("Expression") or "")
            for q in queries
            if str(q.get("TableName") or q.get("table_name") or q.get("Name") or q.get("name") or "").strip().lower() in target_names
        ]
        if not scoped_exprs:
            if str(tc.get("test_type") or "").upper() == "TABLE_OUTPUT" and not (tc.get("requiredMTokens") or []):
                return _eval_data_table_check(tc, evidence)
            return {"result_level": "INCORRECT", "reason": f"No Power Query M expression found for table '{target_table}'."}
        m_text = "\n".join(scoped_exprs)

    required_tokens = tc.get("requiredMTokens") or []
    missing = [tok for tok in required_tokens if tok.lower() not in m_text.lower()]
    if missing:
        return {"result_level": "INCORRECT", "reason": f"Missing expected Power Query M operation(s): {', '.join(missing)}."}

    # Also verify output table if expectedRowCount / noNullColumns are specified
    if tc.get("tableName"):
        tables = (evidence.get("data_evidence") or {}).get("tables") or []
        tbl = _find_table(tables, tc["tableName"], tc.get("expectedColumns"))
        if not tbl:
            return {"result_level": "UNABLE_TO_VERIFY", "reason": f"M step found, but output table '{tc['tableName']}' is not loaded (check Enable Load)."}
        if tbl.get("read_error"):
            return {"result_level": "UNABLE_TO_VERIFY", "reason": f"M step found, but output table '{tbl.get('table_name')}' failed to read ({tbl.get('read_error')})."}
        null_map = {str(k).strip().lower(): v for k, v in (tbl.get("null_counts") or {}).items()}
        for col in (tc.get("noNullColumns") or []):
            col_l = str(col).strip().lower()
            if col_l not in null_map:
                return {"result_level": "UNABLE_TO_VERIFY", "reason": f"Column '{col}' null statistics unavailable for '{tbl.get('table_name')}'."}
            nulls = null_map[col_l]
            if nulls > 0:
                return {"result_level": "PARTIALLY_CORRECT", "reason": f"M step present, but column '{col}' still has {nulls} null values."}
        if tc.get("expectNoDuplicates") and (tbl.get("duplicate_rows") or 0) > 0:
            return {"result_level": "INCORRECT", "reason": f"Output table '{tbl.get('table_name')}' still contains {tbl.get('duplicate_rows')} duplicate rows."}
        exp_rows_data = tc.get("expectedRows")
        if isinstance(exp_rows_data, list) and exp_rows_data:
            actual_rows_data = tbl.get("rows")
            if actual_rows_data is None:
                return {"result_level": "UNABLE_TO_VERIFY", "reason": f"M step found, but output rows for '{tbl.get('table_name')}' could not be read."}
            mismatch = _compare_table_rows(actual_rows_data, exp_rows_data)
            if mismatch:
                return {"result_level": "INCORRECT", "reason": f"M step present, but {mismatch}"}

    return {"result_level": "FULLY_CORRECT", "reason": "Power Query M expression and output table verified."}


def _eval_relationship_check(tc: Dict[str, Any], evidence: Dict[str, Any]) -> Dict[str, Any]:
    if evidence.get("model_status") != "EXTRACTED":
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "Model relationships unavailable."}
    rels = (evidence.get("model_evidence") or {}).get("relationships") or []
    from_t = (tc.get("fromTable") or "").lower()
    from_c = (tc.get("fromColumn") or "").lower()
    to_t = (tc.get("toTable") or "").lower()
    to_c = (tc.get("toColumn") or "").lower()

    matched = None
    for r in rels:
        ft = str(r.get("FromTableName") or "").lower()
        fc = str(r.get("FromColumnName") or "").lower()
        tt = str(r.get("ToTableName") or "").lower()
        tc_col = str(r.get("ToColumnName") or "").lower()
        if (ft == from_t and fc == from_c and tt == to_t and tc_col == to_c) or (
            ft == to_t and fc == to_c and tt == from_t and tc_col == from_c
        ):
            matched = r
            break

    if not matched:
        return {"result_level": "NOT_ATTEMPTED", "reason": f"Missing relationship {tc.get('fromTable')}[{tc.get('fromColumn')}] -> {tc.get('toTable')}[{tc.get('toColumn')}]."}

    exp_active = tc.get("expectActive")
    is_active = matched.get("IsActive")
    if exp_active is not None and is_active is not None and bool(is_active) != bool(exp_active):
        return {"result_level": "INCORRECT", "reason": f"Relationship active state is {is_active}, expected {exp_active}."}

    cross = str(matched.get("CrossFilteringBehavior") or "").lower()
    if tc.get("expectSingleDirection") and "both" in cross:
        return {"result_level": "MOSTLY_CORRECT", "reason": "Relationship exists but cross-filter direction is Both instead of Single."}

    return {"result_level": "FULLY_CORRECT", "reason": "Relationship keys, active status, and direction verified."}


def _eval_dax_formula_check(tc: Dict[str, Any], evidence: Dict[str, Any]) -> Dict[str, Any]:
    if evidence.get("model_status") != "EXTRACTED":
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "DAX measures unavailable from model."}
    measures = (evidence.get("dax_evidence") or {}).get("measures") or []
    calc_cols = (evidence.get("model_evidence") or {}).get("calculated_columns") or []
    target_raw = tc.get("measureName", "")
    m = _find_measure(measures, target_raw, tc.get("formulaHints"))
    if not m:
        norm_t = re.sub(r"[^a-z0-9]", "", target_raw.lower())
        for cc in calc_cols:
            cname = str(cc.get("ColumnName") or "")
            if norm_t and re.sub(r"[^a-z0-9]", "", cname.lower()) == norm_t:
                m = {"Name": cname, "Expression": cc.get("Expression") or ""}
                break
    if not m:
        return {"result_level": "NOT_ATTEMPTED", "reason": f"Measure '{target_raw}' not found in model."}

    expr = str(m.get("Expression") or "")
    # Detect hardcoded numeric constant
    if re.fullmatch(r"\s*-?\d+(\.\d+)?\s*", expr):
        return {"result_level": "NOT_ATTEMPTED", "integrity_flag": "HARDCODED_MEASURE", "reason": f"Measure '{m.get('Name')}' is hardcoded ({expr.strip()})."}

    req_funcs = tc.get("requiredFunctions") or []
    missing_funcs = [
        fn for fn in req_funcs
        if (fn.lower() not in expr.lower() if "[" in fn else not re.search(rf"\b{re.escape(fn)}\s*\(", expr, flags=re.IGNORECASE))
    ]
    if missing_funcs:
        cap = tc.get("techniqueBypassLevel") or "MOSTLY_CORRECT"
        return {"result_level": cap, "reason": f"Measure '{m.get('Name')}' present, but required technique missing: {', '.join(missing_funcs)}."}

    return {"result_level": "FULLY_CORRECT", "reason": f"Measure '{m.get('Name')}' formula structure verified ({expr[:120]})."}


def _eval_report_visual_check(tc: Dict[str, Any], evidence: Dict[str, Any]) -> Dict[str, Any]:
    rep = evidence.get("report_evidence") or {}
    if rep.get("status") != "EXTRACTED":
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "Report definition could not be extracted."}

    pages = rep.get("pages") or []
    target_pages = pages
    scoped_visuals = [v for p in pages for v in (p.get("visuals") or [])]

    if tc.get("requiredPageName"):
        p_match = [p for p in pages if (p.get("name") or "").strip().lower() == tc["requiredPageName"].strip().lower()]
        if not p_match:
            return {"result_level": "INCORRECT", "reason": f"Required page '{tc['requiredPageName']}' not found."}
        target_pages = p_match
        scoped_visuals = [v for p in p_match for v in (p.get("visuals") or [])]

    if str(tc.get("test_type") or "").upper() in ("CONDITIONAL_FORMATTING", "DRILL_THROUGH") and rep.get("report_format") == "PBIR_FOLDER":
        return {"result_level": "UNABLE_TO_VERIFY", "reason": f"{tc.get('test_type')} metadata is not extracted for PBIR_FOLDER reports; routed to facilitator review."}

    if str(tc.get("test_type") or "").upper() == "DRILL_THROUGH":
        tp = target_pages[0] if target_pages else {}
        if tc.get("expectHidden") and tp.get("visibility") != "HIDDEN":
            return {"result_level": "MOSTLY_CORRECT", "reason": f"Drill-through page '{tp.get('name')}' must be hidden."}
        if tc.get("expectBackButton") and not tp.get("has_back_button"):
            return {"result_level": "MOSTLY_CORRECT", "reason": f"Drill-through page '{tp.get('name')}' is missing a Back button."}
        if tc.get("drillField"):
            df_txt = json.dumps(tp.get("drill_through_filters") or tp.get("filters") or []).lower()
            if tc["drillField"].lower() not in df_txt:
                return {"result_level": "INCORRECT", "reason": f"Drill-through field '{tc['drillField']}' not configured on '{tp.get('name')}'."}
        return {"result_level": "FULLY_CORRECT", "reason": "Drill-through static configuration verified (runtime navigation requires live rendering)."}

    req_type = (tc.get("visualType") or "").lower()
    type_aliases = {"matrix": ("matrix", "pivottable"), "pivottable": ("matrix", "pivottable"), "table": ("table", "tableex")}.get(req_type, (req_type,) if req_type else ())
    req_field = (tc.get("requiredField") or "").lower()
    candidates = [v for v in scoped_visuals if (not type_aliases or any(a in (v.get("visual_type") or "").lower() for a in type_aliases))]
    if not candidates:
        return {"result_level": "NOT_ATTEMPTED", "reason": f"No visual of type '{tc.get('visualType')}' found."}

    matched_visual = candidates[0]
    if req_field:
        field_hit = [v for v in candidates if req_field in json.dumps(v.get("bound_fields") or {}).lower()]
        if not field_hit:
            return {"result_level": "INCORRECT", "reason": f"Visual '{tc.get('visualType')}' found, but required field/measure '{tc.get('requiredField')}' is not bound."}
        matched_visual = field_hit[0]

    # A07 KPI normalized top-25% center position check
    if tc.get("checkTopQuarterPosition"):
        p_h = float((target_pages[0] if target_pages else {}).get("height") or 720)
        vy = matched_visual.get("y")
        vh = matched_visual.get("height") or 0
        if vy is not None and p_h > 0:
            center_ratio = (float(vy) + float(vh) / 2.0) / p_h
            if center_ratio > 0.25:
                return {"result_level": "MOSTLY_CORRECT", "reason": f"KPI card center is at {center_ratio*100:.0f}% page height (expected top 25%)."}

    # A07 Conditional Formatting rule & threshold check (0.15 vs 15 kept strictly distinct)
    if str(tc.get("test_type") or "").upper() == "CONDITIONAL_FORMATTING":
        cf_txt = json.dumps(matched_visual.get("conditional_formatting_raw") or {}).lower()
        if not matched_visual.get("has_conditional_formatting"):
            return {"result_level": "NOT_ATTEMPTED", "reason": "No conditional formatting rule found on target visual."}
        exp_thresh = tc.get("expectedThresholdLiteral")
        if exp_thresh is not None and not re.search(rf"(?<![\d.]){re.escape(str(exp_thresh).lower())}(?![\d.])", cf_txt):
            return {"result_level": "PARTIALLY_CORRECT", "reason": f"Conditional formatting rule present, but expected threshold '{exp_thresh}' not matched."}

    # A07 Matrix layout (Outline/Tabular vs Compact)
    if tc.get("expectNonCompactMatrix") and matched_visual.get("matrix_layout"):
        ml = matched_visual["matrix_layout"]
        if str(ml.get("stepped")).lower() == "true":
            return {"result_level": "MOSTLY_CORRECT", "reason": "Matrix uses Compact (stepped) layout instead of Outline/Tabular."}

    return {"result_level": "FULLY_CORRECT", "reason": f"Report visual '{tc.get('visualType')}' and bindings verified."}


def _eval_continuous_calendar_check(tc: Dict[str, Any], evidence: Dict[str, Any], full_tables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A06 continuous calendar check: min/max, gap days, duplicates, full-year policy, fact date coverage."""
    if evidence.get("model_status") != "EXTRACTED":
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "Calendar table unavailable."}
    tables = (evidence.get("data_evidence") or {}).get("tables") or []
    cal_tbl = _find_table(tables, tc.get("calendarTable") or "Calendar_Dimension", tc.get("expectedColumns"))
    if not cal_tbl:
        return {"result_level": "NOT_ATTEMPTED", "reason": f"Calendar table '{tc.get('calendarTable') or 'Calendar_Dimension'}' not found."}
    if cal_tbl.get("full_rows_truncated"):
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "Calendar table exceeds in-memory row limit; requires Power BI Service."}

    rows = (full_tables or {}).get(cal_tbl.get("table_name")) or cal_tbl.get("rows") or cal_tbl.get("sample_rows") or []
    date_col = (tc.get("dateColumn") or "Date").strip().lower()
    raw_dates = [_to_date({str(k).strip().lower(): v for k, v in r.items()}.get(date_col)) for r in rows]
    valid_dates = [d for d in raw_dates if d is not None]
    if not valid_dates:
        return {"result_level": "UNABLE_TO_VERIFY", "reason": f"No valid dates found in '{cal_tbl.get('table_name')}[{date_col}]'."}

    if len(valid_dates) != len(set(valid_dates)):
        return {"result_level": "INCORRECT", "reason": "Calendar table contains duplicate dates."}

    min_d, max_d = min(valid_dates), max(valid_dates)
    expected_days = (max_d - min_d).days + 1
    if len(valid_dates) < expected_days:
        return {"result_level": "INCORRECT", "reason": f"Calendar has {expected_days - len(valid_dates)} missing gap day(s) between {min_d} and {max_d}."}

    start_month = int(tc.get("calendarYearStartMonth") or 1)
    end_month = 12 if start_month == 1 else start_month - 1
    if min_d.month != start_month or min_d.day != 1 or max_d.month != end_month:
        return {"result_level": "MOSTLY_CORRECT", "reason": f"Calendar dates are continuous ({min_d} to {max_d}) but do not span full configured fiscal/calendar years (start month {start_month})."}

    if tc.get("factTable"):
        fact_tbl = _find_table(tables, tc["factTable"])
        if fact_tbl:
            if fact_tbl.get("full_rows_truncated"):
                return {"result_level": "UNABLE_TO_VERIFY", "reason": f"Fact table '{fact_tbl.get('table_name')}' exceeds in-memory row limit."}
            f_col = (tc.get("factDateColumn") or "Order_Date").strip().lower()
            cal_set = set(valid_dates)
            f_rows = (full_tables or {}).get(fact_tbl.get("table_name")) or fact_tbl.get("rows") or fact_tbl.get("sample_rows") or []
            uncovered = [d for d in (_to_date({str(k).strip().lower(): v for k, v in r.items()}.get(f_col)) for r in f_rows) if d and d not in cal_set]
            if uncovered:
                return {"result_level": "PARTIALLY_CORRECT", "reason": f"{len(uncovered)} fact transaction date(s) fall outside calendar range."}

    return {"result_level": "FULLY_CORRECT", "reason": f"Continuous calendar ({min_d}..{max_d}, {len(valid_dates)} days, 0 gaps) verified."}


def _eval_performance_analyzer_check(tc: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    """A09 Performance Analyzer JSON parser: compares matching visual baseline vs after durations."""
    base_path = payload.get("perfBaselinePath") or tc.get("perfBaselinePath")
    after_path = payload.get("perfAfterPath") or tc.get("perfAfterPath")
    if not base_path or not after_path or not os.path.isfile(base_path) or not os.path.isfile(after_path):
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "Performance Analyzer baseline/after JSON files not supplied; check screenshot or review."}
    try:
        with open(base_path, "r", encoding="utf-8-sig") as f1, open(after_path, "r", encoding="utf-8-sig") as f2:
            b_events = json.load(f1).get("events") or []
            a_events = json.load(f2).get("events") or []
    except Exception as exc:
        return {"result_level": "UNABLE_TO_VERIFY", "reason": f"Invalid Performance Analyzer JSON: {exc}"}

    def _dax_ms(events: List[Dict[str, Any]], visual_hint: Optional[str]) -> float:
        total = 0.0
        for ev in events:
            name = str(ev.get("name") or "")
            if "dax query" in name.lower():
                if visual_hint and visual_hint.lower() not in json.dumps(ev).lower():
                    continue
                if ev.get("start") and ev.get("end"):
                    total += max(0.0, float(ev["end"]) - float(ev["start"]))
                elif ev.get("durationMs") is not None:
                    total += float(ev["durationMs"])
        return total

    b_ms = _dax_ms(b_events, tc.get("visualTitle"))
    a_ms = _dax_ms(a_events, tc.get("visualTitle"))
    if b_ms == 0 and a_ms == 0:
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "No DAX Query timing events matched target visual."}
    improved = a_ms <= b_ms
    return {
        "result_level": "FULLY_CORRECT" if improved else "PARTIALLY_CORRECT",
        "reason": f"Performance Analyzer DAX duration: baseline={b_ms:.1f}ms -> after={a_ms:.1f}ms.",
    }


def _eval_cardinality_check(tc: Dict[str, Any], evidence: Dict[str, Any]) -> Dict[str, Any]:
    """A09 high-cardinality column removal check (respects active relationship keys & visual bindings)."""
    if evidence.get("model_status") != "EXTRACTED":
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "Schema metadata unavailable."}
    tables = (evidence.get("data_evidence") or {}).get("tables") or []
    rels = (evidence.get("model_evidence") or {}).get("relationships") or []
    rel_keys = {f"{str(r.get('FromTableName','')).lower()}.{str(r.get('FromColumnName','')).lower()}" for r in rels} | {
        f"{str(r.get('ToTableName','')).lower()}.{str(r.get('ToColumnName','')).lower()}" for r in rels
    }
    vis_txt = json.dumps(evidence.get("report_evidence") or {}).lower()

    leftover = []
    for t in tables:
        t_low = str(t.get("table_name") or "").lower()
        for c in (t.get("columns") or []):
            cn = str(c.get("ColumnName") or "")
            if any(tok in cn.lower() for tok in ("guid", "hash", "uuid")):
                if f"{t_low}.{cn.lower()}" not in rel_keys and cn.lower() not in vis_txt:
                    leftover.append(f"{t.get('table_name')}[{cn}]")
    if leftover:
        return {"result_level": "INCORRECT", "reason": f"Unused high-cardinality GUID/hash column(s) still present: {', '.join(leftover)}."}
    return {"result_level": "FULLY_CORRECT", "reason": "No unused high-cardinality GUID/hash columns found."}


def _eval_rls_role_check(tc: Dict[str, Any], evidence: Dict[str, Any], full_tables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if evidence.get("model_status") != "EXTRACTED":
        return {"result_level": "UNABLE_TO_VERIFY", "reason": "RLS roles unavailable from model."}
    roles = (evidence.get("model_evidence") or {}).get("rls_roles") or []
    target_role = (tc.get("roleName") or "").lower()
    matched = [r for r in roles if str(r.get("RoleName") or r.get("Name") or "").lower() == target_role]
    if not matched:
        return {"result_level": "NOT_ATTEMPTED", "reason": f"RLS role '{tc.get('roleName')}' not found."}
    expr = json.dumps(matched[0]).lower()
    if tc.get("expectedFilterContains") and tc["expectedFilterContains"].lower() not in expr:
        return {"result_level": "INCORRECT", "reason": f"RLS role '{tc.get('roleName')}' filter expression does not match '{tc['expectedFilterContains']}'."}

    if tc.get("factTable") and (tc.get("expectedFactRows") is not None or tc.get("expectedSum") is not None):
        tables = (evidence.get("data_evidence") or {}).get("tables") or []
        role_tbl = str(matched[0].get("TableName") or matched[0].get("Table") or "").strip().lower()
        fact_tbl_l = str(tc["factTable"]).strip().lower()
        if any(t.get("full_rows_truncated") and str(t.get("table_name") or "").strip().lower() in (fact_tbl_l, role_tbl) for t in tables):
            return {"result_level": "UNABLE_TO_VERIFY", "reason": "Referenced table exceeds in-memory row limit for RLS simulation; requires Power BI Service."}
        tables_by_name = {t["table_name"]: ((full_tables or {}).get(t["table_name"]) or t.get("rows") or t.get("sample_rows") or []) for t in tables if t.get("table_name")}
        rels = (evidence.get("model_evidence") or {}).get("relationships") or []
        sim = simulate_static_rls(matched, tables_by_name, rels, tc["factTable"], sum_column=tc.get("sumColumn"))
        if sim.get("status") != "STATIC_SIMULATION_VERIFIED":
            return {"result_level": "UNABLE_TO_VERIFY", "reason": sim.get("reason"), "rls_simulation": sim}
        if tc.get("expectedFactRows") is not None and sim["allowed_fact_rows"] != int(tc["expectedFactRows"]):
            return {
                "result_level": "INCORRECT",
                "reason": f"RLS static simulation yielded {sim['allowed_fact_rows']} visible fact rows, expected {tc['expectedFactRows']}.",
                "rls_simulation": sim,
            }
        if tc.get("expectedSum") is not None:
            ok, msg = compare_numeric_values(sim.get("total_sum"), tc["expectedSum"])
            if not ok:
                return {"result_level": "INCORRECT", "reason": f"RLS static simulation total mismatch: {msg}", "rls_simulation": sim}
        return {
            "result_level": "FULLY_CORRECT",
            "reason": f"RLS role '{tc.get('roleName')}' verified via static filter-propagation simulation.",
            "verification_status": "STATIC_SIMULATION_VERIFIED",
            "rls_simulation": sim,
        }

    return {"result_level": "FULLY_CORRECT", "reason": f"RLS role '{tc.get('roleName')}' definition verified."}


def _eval_answer_field_check(tc: Dict[str, Any], answer_fields: Dict[str, Any]) -> Dict[str, Any]:
    key = tc.get("fieldKey")
    val = answer_fields.get(key) if isinstance(answer_fields, dict) else None
    if val is None or str(val).strip() == "":
        return {"result_level": "NOT_ATTEMPTED", "reason": f"Required answer field '{key}' is empty."}
    expected = tc.get("expectedValue")
    if expected is not None:
        ok, msg = compare_numeric_values(val, expected)
        return {"result_level": "FULLY_CORRECT" if ok else "INCORRECT", "reason": msg}
    return {"result_level": "FULLY_CORRECT", "reason": f"Answer field '{key}' provided."}


def evaluate_submission(payload: Dict[str, Any]) -> Dict[str, Any]:
    file_path = payload.get("filePath") or ""
    submission_id = str(payload.get("submissionId") or "sub_1")
    assignment_id = str(payload.get("assignmentId") or "pbi_1")
    manifest = payload.get("manifest") or {}
    answer_fields = payload.get("answerFields") or {}
    screenshots = payload.get("screenshots") or []
    test_cases = manifest.get("testCases") or payload.get("testCases") or []

    evidence = extract_pbix(file_path, submission_id=submission_id, assignment_id=assignment_id, keep_full_rows=True)
    full_tables = evidence.pop("_full_tables", {})
    if evidence.get("extraction_status") in ("MISSING_FILE", "INVALID_FILE", "TOO_LARGE", "EXTRACTION_FAILED"):
        return {
            "evaluation_status": evidence["extraction_status"],
            "error": evidence.get("error"),
            "evidence": evidence,
            "test_results": [],
        }

    ref_pack = resolve_reference_pack(payload)
    vision_fn = build_deepseek_vision_fn()
    capabilities = get_capability_registry({
        "powerbi_service_configured": DaxExecutionAdapter().is_powerbi_service_configured(),
        "vision_configured": bool(vision_fn),
        "reference_pack_approved": ref_pack.get("approved"),
        "storage_mode": evidence.get("storage_mode"),
    })
    manifest_check = validate_manifest(manifest, payload.get("rubric"), ref_pack) if payload.get("rubric") else {"valid": True, "errors": [], "warnings": []}
    plan = build_evaluation_plan(test_cases, capabilities)

    # Optional DAX execution grid (only for planned RUN cases)
    dax_exec_cases = [tc for tc in plan if tc.get("test_type") == "DAX_EXECUTION" and tc.get("_route") == "RUN"]
    dax_exec_map: Dict[str, Dict[str, Any]] = {}
    if dax_exec_cases:
        has_rls = bool((evidence.get("model_evidence") or {}).get("rls_roles"))
        adapter = DaxExecutionAdapter()
        exec_out = adapter.execute_test_grid(file_path, dax_exec_cases, has_rls=has_rls)
        for r in exec_out.get("results") or []:
            dax_exec_map[str(r.get("test_id"))] = r

    # Build per-table expectedColumns lookup from referencePack and sibling test cases
    # so POWER_QUERY_M / TABLE_OUTPUT match by actual schema even when table/sheet names differ.
    table_expected_cols: Dict[str, List[str]] = {}
    for tname, info in ((ref_pack.get("expected_outputs") or ref_pack.get("expectedOutputs") or {}).items()):
        cols = [
            c.get("ColumnName") if isinstance(c, dict) else str(c)
            for c in (info.get("columns") or [])
            if (c.get("ColumnName") if isinstance(c, dict) else c)
        ]
        if cols:
            tn_l = str(tname).strip().lower()
            table_expected_cols[tn_l] = cols
            table_expected_cols[re.sub(r"[\s_]+", "", tn_l)] = cols
    for tc_item in plan:
        tn = str(tc_item.get("tableName") or "").strip().lower()
        ec = tc_item.get("expectedColumns") or []
        if tn and ec and tn not in table_expected_cols:
            table_expected_cols[tn] = list(ec)
            table_expected_cols[re.sub(r"[\s_]+", "", tn)] = list(ec)

    test_results: List[Dict[str, Any]] = []
    for tc in plan:
        t_id = tc.get("test_id")
        t_type = str(tc.get("test_type") or "").upper()
        c_id = tc.get("criterion_id")

        if tc.get("_route") == "ROUTE_UNABLE_TO_VERIFY":
            res = {"result_level": "UNABLE_TO_VERIFY", "reason": tc.get("_capability_reason") or f"Capability '{t_type}' unavailable."}
        elif t_type in ("DATA_TABLE_CHECK", "POWER_QUERY_M", "TABLE_OUTPUT"):
            tn_key = str(tc.get("tableName") or "").strip().lower()
            tn_norm = re.sub(r"[\s_]+", "", tn_key)
            matched_cols = table_expected_cols.get(tn_key) or table_expected_cols.get(tn_norm)
            resolved_tc = tc if tc.get("expectedColumns") or not matched_cols else {**tc, "expectedColumns": matched_cols}
            res = _eval_data_table_check(resolved_tc, evidence) if t_type == "DATA_TABLE_CHECK" else _eval_power_query_check(resolved_tc, evidence)
        elif t_type in ("RELATIONSHIP", "STAR_SCHEMA", "DATE_TABLE"):
            res = _eval_relationship_check(tc, evidence)
        elif t_type == "DAX_FORMULA":
            res = _eval_dax_formula_check(tc, evidence)
        elif t_type == "CONTINUOUS_CALENDAR":
            res = _eval_continuous_calendar_check(tc, evidence, full_tables)
        elif t_type == "PERFORMANCE_ANALYZER":
            res = _eval_performance_analyzer_check(tc, payload)
        elif t_type == "CARDINALITY_CHECK":
            res = _eval_cardinality_check(tc, evidence)
        elif t_type == "DAX_EXECUTION":
            ex = dax_exec_map.get(str(t_id)) or {}
            if ex.get("status") == "EXECUTED":
                rows = ex.get("rows") or []
                actual_val = next(iter(rows[0].values())) if rows and isinstance(rows[0], dict) else None
                ok, msg = compare_numeric_values(actual_val, tc.get("expectedValue"), bool(tc.get("allowBlankAsZero")))
                res = {"result_level": "FULLY_CORRECT" if ok else "INCORRECT", "reason": msg, "actual": actual_val, "expected": tc.get("expectedValue"), "execution_route": "POWERBI_SERVICE"}
            elif tc.get("usePythonDaxFallback") and tc.get("measureName"):
                # Restricted Python AST DAX fallback evaluating student's actual formula
                tables = (evidence.get("data_evidence") or {}).get("tables") or []
                m_list = (evidence.get("dax_evidence") or {}).get("measures") or []
                m_map = {str(m.get("Name") or m.get("MeasureName")): str(m.get("Expression") or "") for m in m_list}
                target_m = _find_measure(m_list, tc["measureName"], tc.get("formulaHints"))
                truncated_names = {str(t["table_name"]).lower() for t in tables if t.get("full_rows_truncated") and t.get("table_name")}
                fc_txt = json.dumps(tc.get("filterContext") or {}).lower()
                def _hits_truncated(expr_txt: str, seen: Optional[set] = None) -> bool:
                    seen = seen or set()
                    low = expr_txt.lower()
                    if any(tn in low or tn in fc_txt for tn in truncated_names):
                        return True
                    for mn, me in m_map.items():
                        if mn not in seen and f"[{mn.lower()}]" in low:
                            if _hits_truncated(me, seen | {mn}):
                                return True
                    return False
                if not target_m:
                    res = {"result_level": "NOT_ATTEMPTED", "reason": f"Measure '{tc['measureName']}' not found in model."}
                elif truncated_names and _hits_truncated(str(target_m.get("Expression") or "")):
                    res = {"result_level": "UNABLE_TO_VERIFY", "reason": "Referenced table exceeds in-memory Python DAX limit; requires Power BI Service."}
                else:
                    t_map = {t["table_name"]: (full_tables.get(t["table_name"]) or t.get("rows") or t.get("sample_rows") or []) for t in tables if t.get("table_name")}
                    rels = (evidence.get("model_evidence") or {}).get("relationships") or []
                    try:
                        eng = DaxEngine(t_map, rels, m_map)
                        val = eng.evaluate_measure(str(target_m.get("Expression") or ""), tc.get("filterContext"))
                        ok, msg = compare_numeric_values(val, tc.get("expectedValue"), bool(tc.get("allowBlankAsZero")))
                        res = {"result_level": "FULLY_CORRECT" if ok else "INCORRECT", "reason": f"[Python AST DAX] {msg}", "actual": val, "expected": tc.get("expectedValue"), "execution_route": "PYTHON_AST_FALLBACK"}
                    except UnsupportedDaxError as uerr:
                        res = {"result_level": "UNABLE_TO_VERIFY", "reason": f"DAX outside Python fallback grammar: {uerr}"}
            else:
                res = {"result_level": "UNABLE_TO_VERIFY", "reason": ex.get("reason") or "DAX execution unavailable."}
        elif t_type in ("REPORT_VISUAL", "SLICER", "CONDITIONAL_FORMATTING", "DRILL_THROUGH"):
            res = _eval_report_visual_check(tc, evidence)
        elif t_type == "RLS_ROLE":
            res = _eval_rls_role_check(tc, evidence, full_tables)
        elif t_type == "ANSWER_FIELD":
            res = _eval_answer_field_check(tc, answer_fields)
        elif t_type in ("SCREENSHOT_REVIEW", "SERVICE_EVIDENCE"):
            res = evaluate_visual_evidence(tc, screenshots, evidence.get("report_evidence") or {}, vision_fn=vision_fn)
        elif t_type == "EXECUTIVE_SUMMARY":
            summary_path = payload.get("executiveSummaryPath") or tc.get("executiveSummaryPath") or ""
            if not summary_path:
                res = {"result_level": "UNABLE_TO_VERIFY", "reason": "No executive summary PDF/DOCX provided.", "requires_ai_review": True}
            else:
                ext_doc = extract_pdf_summary(summary_path) if summary_path.lower().endswith(".pdf") else extract_docx_summary(summary_path)
                struct = validate_summary_structure(ext_doc)
                claims = tc.get("extractedClaims") or []
                num_check = verify_numeric_claims(claims, ref_pack.get("kpis") or tc.get("referenceKpis") or {}) if claims else None
                res = {
                    "result_level": "UNABLE_TO_VERIFY",
                    "reason": struct.get("reason"),
                    "document_extraction": ext_doc,
                    "structure_check": struct,
                    "numeric_verification": num_check,
                    "requires_ai_review": True,
                }
        else:
            res = {"result_level": "UNABLE_TO_VERIFY", "reason": f"Unsupported validator type '{t_type}'; stays pending."}

        test_results.append({
            "test_id": t_id,
            "criterion_id": c_id,
            "criterion": tc.get("criterion"),
            "test_type": t_type,
            **res,
        })

    return {
        "evaluation_status": "EVALUATED",
        "capabilities": capabilities,
        "manifest_validation": manifest_check,
        "reference_pack": {"version": ref_pack.get("version"), "hash": ref_pack.get("hash"), "approved": ref_pack.get("approved")},
        "evidence": evidence,
        "test_results": test_results,
    }


def extract_reference_pack_from_pbix(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Stage A + Stage B: Extract expected outputs, schema, and DAX KPIs from ideal .pbix."""
    import hashlib
    file_path = payload.get("filePath") or ""
    assignment_id = str(payload.get("assignmentId") or "ref_pack")
    test_cases = payload.get("testCases") or []

    evidence = extract_pbix(file_path, submission_id="ref_pack", assignment_id=assignment_id, keep_full_rows=True)
    full_tables = evidence.pop("_full_tables", {})
    if evidence.get("extraction_status") in ("MISSING_FILE", "INVALID_FILE", "TOO_LARGE", "EXTRACTION_FAILED"):
        return {
            "approved": False,
            "stage_b_status": "FIX_THE_PACK",
            "error": evidence.get("error") or evidence.get("extraction_status"),
        }

    tables = (evidence.get("data_evidence") or {}).get("tables") or []
    read_errors = [f"{t.get('table_name')}: {t.get('read_error')}" for t in tables if t.get("read_error")]
    non_empty = [t for t in tables if int(t.get("row_count") or 0) > 0]
    if not tables or not non_empty or read_errors:
        msg = "; ".join(read_errors) if read_errors else "Reference .pbix contains no non-empty tables."
        return {
            "approved": False,
            "stage_b_status": "FIX_THE_PACK",
            "error": f"Fix the pack: {msg}",
        }

    expected_outputs: Dict[str, Any] = {}
    schema_tables = []
    t_map = {}
    for t in tables:
        t_name = t.get("table_name")
        if not t_name:
            continue
        rows = full_tables.get(t_name) or t.get("rows") or t.get("sample_rows") or []
        t_map[t_name] = rows
        expected_outputs[t_name] = {
            "table_name": t_name,
            "row_count": int(t.get("row_count") or len(rows)),
            "columns": t.get("columns") or [],
            "column_types": t.get("column_types") or {},
            "null_counts": t.get("null_counts") or {},
            "duplicate_rows": int(t.get("duplicate_rows") or 0),
        }
        schema_tables.append({
            "table_name": t_name,
            "row_count": int(t.get("row_count") or len(rows)),
            "columns": t.get("columns") or [],
        })

    m_list = (evidence.get("dax_evidence") or {}).get("measures") or []
    m_map = {str(m.get("Name") or m.get("MeasureName")): str(m.get("Expression") or "") for m in m_list if m.get("Name") or m.get("MeasureName")}
    rels = (evidence.get("model_evidence") or {}).get("relationships") or []
    pages_raw = (evidence.get("report_evidence") or {}).get("pages") or []
    pages = [p.get("name") or p.get("displayName") for p in pages_raw if p.get("name") or p.get("displayName")]
    report_visuals = [
        {"page": p.get("name") or p.get("displayName"), "visual_types": sorted({str(v.get("visual_type") or "") for v in (p.get("visuals") or []) if v.get("visual_type")})}
        for p in pages_raw
        if p.get("name") or p.get("displayName")
    ]
    pq_list = (evidence.get("power_query_evidence") or {}).get("queries") or []
    schema_queries = [
        {
            "table_name": str(q.get("TableName") or q.get("Name") or ""),
            "m_functions": sorted(set(re.findall(r"\b(?:Table|Text|Splitter|Excel|Csv|List|Date|Number)\.[A-Za-z]+\b", str(q.get("Expression") or "")))),
        }
        for q in pq_list
        if q.get("TableName") or q.get("Name")
    ]

    kpis: Dict[str, Any] = {}
    if not any(t.get("full_rows_truncated") for t in tables):
        eng = DaxEngine(t_map, rels, m_map)
        for m_name, m_expr in m_map.items():
            try:
                kpis[m_name] = eng.evaluate_measure(m_expr, None)
            except Exception:
                pass

        for tc in test_cases:
            if isinstance(tc, dict) and tc.get("measureName") and tc.get("filterContext"):
                m_name = str(tc["measureName"])
                if m_name in m_map:
                    try:
                        kpis[f"{m_name}::{json.dumps(tc['filterContext'], sort_keys=True)}"] = eng.evaluate_measure(m_map[m_name], tc["filterContext"])
                    except Exception:
                        pass

    digest = hashlib.sha256(json.dumps({"expectedOutputs": expected_outputs, "kpis": kpis}, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    return {
        "approved": True,
        "stage_b_status": "APPROVED",
        "version": "v1",
        "hash": digest,
        "schema": {
            "tables": schema_tables,
            "queries": schema_queries,
            "measures": list(m_map.keys()),
            "relationships": rels,
            "report_pages": pages,
            "report_visuals": report_visuals,
        },
        "expectedOutputs": expected_outputs,
        "kpis": kpis,
    }


if __name__ == "__main__":
    raw = sys.stdin.read()
    job_payload = json.loads(raw) if raw.strip() else {}
    output = (
        extract_reference_pack_from_pbix(job_payload)
        if job_payload.get("mode") == "extract_reference_pack"
        else evaluate_submission(job_payload)
    )
    sys.stdout.write(json.dumps(output, default=str))
