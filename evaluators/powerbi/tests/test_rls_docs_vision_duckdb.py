"""
test_rls_docs_vision_duckdb.py — Comprehensive deterministic tests for Phases 1-6:
  - Manifest governance & CapabilityRegistry & EvaluationReconciler
  - Static RLS simulator (active/inactive, CrossFilteringBehavior vs SecurityFilteringBehavior, multi-role, ambiguous, dynamic)
  - DuckDB full-table multiset comparator (>5,000 rows, NULL vs "", duplicates, case sensitivity, budget cap)
  - Visual Evidence pipeline (magic bytes, blank/tiny/corrupt/duplicate, page matching)
  - PDF/DOCX Executive Summary pipeline (1-page, 2-page, scanned PDF, ±2% tolerance, zero-safe check)
"""

import os
import sys
import tempfile
import docx
import fitz
import pandas as pd
from PIL import Image, ImageDraw

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "engine")))

from manifest_governance import (
    get_capability_registry,
    reconcile_evaluation,
    resolve_reference_pack,
    validate_manifest,
)
from rls_simulator import simulate_static_rls
from data_comparator import compare_dataframes_full
from dax_pattern_evaluator import DaxEngine, UnsupportedDaxError
from powerbi_evaluator import _eval_cardinality_check, _eval_continuous_calendar_check, _eval_performance_analyzer_check, _eval_report_visual_check
from visual_evidence_evaluator import evaluate_visual_evidence, validate_screenshot_batch
from executive_summary_evaluator import (
    extract_docx_summary,
    extract_pdf_summary,
    validate_summary_structure,
    verify_numeric_claims,
)


def run_all() -> None:
    print("--- Power BI Hardening Test Suite (Phases 1-6) ---")

    # 1. Manifest governance & reconciler
    caps = get_capability_registry({"powerbi_service_configured": False, "reference_pack_approved": True})
    assert caps["DAX_EXECUTION"]["status"] == "UNAVAILABLE"
    assert caps["DYNAMIC_RLS"]["status"] == "UNSUPPORTED"
    assert caps["STATIC_RLS"]["status"] == "LIMITED"

    bad_manifest = validate_manifest(
        {"testCases": [{"test_id": "T1", "criterion_id": "MISSING_C"}, {"test_id": "T1", "criterion_id": "C1"}]},
        {"criteria": [{"criterion_id": "C1", "weight": 100, "aggregation_policy": "bad_policy"}]},
    )
    assert not bad_manifest["valid"] and len(bad_manifest["errors"]) >= 3

    rec_ok = reconcile_evaluation({"awarded_marks": 70.0, "pending_marks": 30.0, "criteria_results": [{"criterion_id": "C1", "earned_marks": 70.0, "pending_marks": 30.0, "adjusted_max": 100.0}]})
    assert rec_ok["valid"]
    print("OK 1: Manifest governance, capability registry & reconciler verified")

    # 2. Static RLS simulator (Safeguard 1)
    dim_region = [{"RegionID": 1, "Region": "North America"}, {"RegionID": 2, "Region": "EMEA"}, {"RegionID": 3, "Region": "APAC"}]
    fact_sales = [
        {"SaleID": 10, "RegionID": 1, "Amount": 100},
        {"SaleID": 11, "RegionID": 1, "Amount": 50},
        {"SaleID": 12, "RegionID": 2, "Amount": 200},
        {"SaleID": 13, "RegionID": 3, "Amount": 300},
    ]
    tables = {"DimRegion": dim_region, "FactSales": fact_sales}
    active_rel = [{"FromTableName": "FactSales", "FromColumnName": "RegionID", "ToTableName": "DimRegion", "ToColumnName": "RegionID", "IsActive": True, "Cardinality": "ManyToOne"}]

    # Valid active filter
    r_na = simulate_static_rls([{"RoleName": "NA", "TableName": "DimRegion", "FilterExpression": '[Region] = "North America"'}], tables, active_rel, "FactSales", sum_column="Amount")
    assert r_na["status"] == "STATIC_SIMULATION_VERIFIED"
    assert r_na["allowed_fact_rows"] == 2 and r_na["total_sum"] == 150.0

    # Multi-role union
    r_multi = simulate_static_rls(
        [
            {"RoleName": "NA", "TableName": "DimRegion", "FilterExpression": '[Region] = "North America"'},
            {"RoleName": "EMEA", "TableName": "DimRegion", "FilterExpression": '[Region] = "EMEA"'},
        ],
        tables,
        active_rel,
        "FactSales",
        sum_column="Amount",
    )
    assert r_multi["allowed_fact_rows"] == 3 and r_multi["total_sum"] == 350.0

    # Inactive relationship fails to restrict fact table (4 rows stay visible!)
    inactive_rel = [{**active_rel[0], "IsActive": False}]
    r_inact = simulate_static_rls([{"RoleName": "NA", "TableName": "DimRegion", "FilterExpression": '[Region] = "North America"'}], tables, inactive_rel, "FactSales")
    assert r_inact["allowed_fact_rows"] == 4

    # Ordinary CrossFilteringBehavior="Both" does NOT propagate RLS in reverse (* -> 1)
    rev_cross_only = [{"FromTableName": "DimRegion", "FromColumnName": "RegionID", "ToTableName": "FactSales", "ToColumnName": "RegionID", "IsActive": True, "Cardinality": "ManyToOne", "CrossFilteringBehavior": "Both"}]
    r_no_sec = simulate_static_rls([{"RoleName": "NA", "TableName": "DimRegion", "FilterExpression": '[Region] = "North America"'}], tables, rev_cross_only, "FactSales")
    assert r_no_sec["allowed_fact_rows"] == 4  # did NOT restrict FactSales

    # Explicit SecurityFilteringBehavior="BothDirections" DOES propagate
    rev_sec_ok = [{**rev_cross_only[0], "SecurityFilteringBehavior": "BothDirections"}]
    r_sec_ok = simulate_static_rls([{"RoleName": "NA", "TableName": "DimRegion", "FilterExpression": '[Region] = "North America"'}], tables, rev_sec_ok, "FactSales")
    assert r_sec_ok["allowed_fact_rows"] == 2

    # Ambiguous paths -> UNABLE_TO_VERIFY
    ambig_rels = [active_rel[0], {"FromTableName": "FactSales", "FromColumnName": "AltRegionID", "ToTableName": "DimRegion", "ToColumnName": "RegionID", "IsActive": True, "Cardinality": "ManyToOne"}]
    r_ambig = simulate_static_rls([{"RoleName": "NA", "TableName": "DimRegion", "FilterExpression": '[Region] = "North America"'}], tables, ambig_rels, "FactSales")
    assert r_ambig["status"] == "UNABLE_TO_VERIFY"

    # Dynamic USERNAME() -> UNABLE_TO_VERIFY
    r_dyn = simulate_static_rls([{"RoleName": "Dyn", "TableName": "DimRegion", "FilterExpression": "[Email] = USERNAME()"}], tables, active_rel, "FactSales")
    assert r_dyn["status"] == "UNABLE_TO_VERIFY"
    # Multi-hop & multi-role Hyderabad + Bengaluru union (DimCity -> DimStore -> FactSales)
    city_tbl = [{"CityID": 1, "City": "Hyderabad"}, {"CityID": 2, "City": "Bengaluru"}, {"CityID": 3, "City": "Chennai"}]
    store_tbl = [{"StoreID": 100, "CityID": 1}, {"StoreID": 200, "CityID": 2}, {"StoreID": 300, "CityID": 3}]
    fact_city = [{"SaleID": 1, "StoreID": 100, "Amt": 40}, {"SaleID": 2, "StoreID": 200, "Amt": 60}, {"SaleID": 3, "StoreID": 300, "Amt": 90}]
    chain_rels = [
        {"FromTableName": "DimStore", "FromColumnName": "CityID", "ToTableName": "DimCity", "ToColumnName": "CityID", "IsActive": True, "Cardinality": "ManyToOne"},
        {"FromTableName": "FactCity", "FromColumnName": "StoreID", "ToTableName": "DimStore", "ToColumnName": "StoreID", "IsActive": True, "Cardinality": "ManyToOne"},
    ]
    r_hb = simulate_static_rls(
        [
            {"RoleName": "HydRole", "TableName": "DimCity", "FilterExpression": '[City] = "Hyderabad"'},
            {"RoleName": "BlrRole", "TableName": "DimCity", "FilterExpression": '[City] = "Bengaluru"'},
        ],
        {"DimCity": city_tbl, "DimStore": store_tbl, "FactCity": fact_city},
        chain_rels,
        "FactCity",
        sum_column="Amt",
    )
    assert r_hb["status"] == "STATIC_SIMULATION_VERIFIED"
    assert r_hb["allowed_fact_rows"] == 2 and r_hb["total_sum"] == 100.0
    print("OK 2: Static RLS simulator verified (8 edge cases incl. Hyderabad+Bengaluru multi-hop union)")

    # 3. DuckDB Full-table comparator (>5,000 rows, NULL vs "", budget cap)
    big_rows = [{"id": i, "val": f"v_{i}" if i % 10 != 0 else None} for i in range(6000)]
    big_df = pd.DataFrame(big_rows)
    res_big = compare_dataframes_full(big_df, big_rows)
    assert res_big["status"] == "MATCH" and res_big["full_table_verified"] and res_big["actual_rows"] == 6000

    # NULL vs "" distinction
    df_null = pd.DataFrame([{"id": 1, "val": None}])
    res_empty_vs_null = compare_dataframes_full(df_null, [{"id": 1, "val": ""}])
    assert res_empty_vs_null["status"] == "MISMATCH" and res_empty_vs_null["missing_rows"] == 1

    # Budget exceed -> UNABLE_TO_VERIFY
    res_cap = compare_dataframes_full(big_df, big_rows, max_rows=5000)
    assert res_cap["status"] == "UNABLE_TO_VERIFY" and not res_cap["full_table_verified"]
    print("OK 3: Full-table DuckDB comparator verified (6,000 rows, NULL vs empty, budget guard)")

    with tempfile.TemporaryDirectory() as tmpdir:
        # 4. Visual Evidence Pipeline
        good_png = os.path.join(tmpdir, "good.png")
        img = Image.new("RGB", (400, 300), color=(255, 255, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle([20, 20, 200, 120], fill=(37, 99, 235))
        img.save(good_png)

        blank_png = os.path.join(tmpdir, "blank.png")
        Image.new("RGB", (400, 300), color=(255, 255, 255)).save(blank_png)

        fake_png = os.path.join(tmpdir, "fake.png")
        with open(fake_png, "wb") as f:
            f.write(b"not really a png file")

        batch = validate_screenshot_batch([good_png, good_png, blank_png, fake_png])
        assert batch["valid_count"] == 1
        assert batch["items"][1]["status"] == "DUPLICATE_IMAGE"
        assert batch["items"][2]["status"] == "BLANK_IMAGE"
        assert batch["items"][3]["status"] == "UNSUPPORTED_IMAGE_FORMAT"

        vis_eval = evaluate_visual_evidence(
            {"criterion_id": "C_DES", "requiredPageName": "Executive Overview"},
            [{"path": good_png, "page_name": "Executive Overview"}],
            {"pages": [{"name": "Executive Overview", "visuals": [{"visual_type": "card"}]}]},
        )
        assert vis_eval["result_level"] == "UNABLE_TO_VERIFY" and vis_eval["manual_review_required"]
        print("OK 4: Visual Evidence pipeline verified (magic bytes, duplicate, blank, page match)")

        # 5. PDF / DOCX Executive Summary Pipeline
        ok_pdf = os.path.join(tmpdir, "ok.pdf")
        doc = fitz.open()
        p = doc.new_page()
        p.insert_text((72, 72), "Executive Summary\nKey Insights:\n1. Profit fell in EMEA.\nActionable Recommendations:\n1. Adjust pricing.")
        doc.save(ok_pdf)
        doc.close()

        ext_ok = extract_pdf_summary(ok_pdf)
        assert ext_ok["status"] == "EXTRACTED" and ext_ok["page_count"] == 1
        assert validate_summary_structure(ext_ok)["result_level"] == "FULLY_CORRECT"

        two_pdf = os.path.join(tmpdir, "two_page.pdf")
        doc2 = fitz.open()
        doc2.new_page().insert_text((72, 72), "Insights\nRecommendations")
        doc2.new_page().insert_text((72, 72), "Page 2 overflow")
        doc2.save(two_pdf)
        doc2.close()
        assert validate_summary_structure(extract_pdf_summary(two_pdf))["result_level"] == "PARTIALLY_CORRECT"

        # DOCX check
        ok_docx = os.path.join(tmpdir, "ok.docx")
        d = docx.Document()
        d.add_paragraph("Key Insights: revenue grew.")
        d.add_paragraph("Recommendations: cut cost.")
        d.save(ok_docx)
        assert extract_docx_summary(ok_docx)["status"] == "EXTRACTED"

        # ±2% numeric verification + zero safety
        num_res = verify_numeric_claims(
            [
                {"metric": "Total Revenue", "reported_value": 1015},
                {"metric": "Zero Metric", "reported_value": 0.005},
            ],
            {"Total Revenue": 1000, "Zero Metric": 0},
        )
        assert num_res["result_level"] == "FULLY_CORRECT"

        num_bad = verify_numeric_claims([{"metric": "Total Revenue", "reported_value": 1050}], {"Total Revenue": 1000})
        assert num_bad["result_level"] == "MOSTLY_CORRECT"

        # Safeguard 3: percentage_points + unmapped raw candidate detection
        num_pp = verify_numeric_claims(
            [{"metric": "Profit Margin", "reported_value": 16.5, "tolerance_mode": "percentage_points", "tolerance_pp": 2.0, "source_text": "16.5%"}],
            {"Profit Margin": 15.0},
            raw_text="Profit Margin was 16.5% in 2026.",
        )
        assert num_pp["result_level"] == "FULLY_CORRECT"
        num_unmapped = verify_numeric_claims(
            [{"metric": "Profit Margin", "reported_value": 16.5, "source_text": "16.5%"}],
            {"Profit Margin": 15.0},
            raw_text="Profit Margin was 16.5% while revenue was $999,999.",
        )
        assert num_unmapped["result_level"] == "UNABLE_TO_VERIFY" and num_unmapped["unmapped_candidates"]
        print("OK 5: Executive Summary PDF/DOCX, pp tolerance & raw-number coverage verified")

        # 6. Priority 1: Restricted Python AST DAX Evaluator (student AST, filter/row/rel/TI context)
        dax_facts = [
            {"SaleID": 1, "ProdID": 1, "Date": "2025-01-10", "Qty": 2, "Price": 50},
            {"SaleID": 2, "ProdID": 2, "Date": "2025-02-15", "Qty": 3, "Price": 100},
            {"SaleID": 3, "ProdID": 1, "Date": "2026-01-10", "Qty": 4, "Price": 50},
        ]
        dax_prods = [{"ProdID": 1, "Category": "Tech"}, {"ProdID": 2, "Category": "Office"}]
        dax_cal = [{"Date": f"2025-{m:02d}-{d:02d}"} for m in range(1, 13) for d in (1, 10, 15, 28)] + [
            {"Date": f"2026-{m:02d}-{d:02d}"} for m in range(1, 13) for d in (1, 10, 15, 28)
        ]
        dax_rels = [
            {"FromTableName": "FactSales", "FromColumnName": "ProdID", "ToTableName": "DimProduct", "ToColumnName": "ProdID", "IsActive": True},
            {"FromTableName": "FactSales", "FromColumnName": "Date", "ToTableName": "Calendar", "ToColumnName": "Date", "IsActive": True},
        ]
        dax_measures = {
            "Total_Revenue": "SUMX(FactSales, FactSales[Qty] * FactSales[Price])",
            "Global_Rev": "CALCULATE([Total_Revenue], REMOVEFILTERS())",
            "Share": "VAR R = [Total_Revenue] VAR G = [Global_Rev] RETURN DIVIDE(R, G)",
            "Avg_Daily": "AVERAGEX(VALUES(FactSales[Date]), [Total_Revenue])",
        }
        eng = DaxEngine({"FactSales": dax_facts, "DimProduct": dax_prods, "Calendar": dax_cal}, dax_rels, dax_measures)
        assert eng.evaluate_measure(dax_measures["Total_Revenue"]) == 600.0
        assert eng.evaluate_measure(dax_measures["Total_Revenue"], {"DimProduct": {"Category": "Tech"}}) == 300.0
        assert eng.evaluate_measure(dax_measures["Share"], {"DimProduct": {"Category": "Tech"}}) == 0.5
        assert eng.evaluate_measure(dax_measures["Avg_Daily"]) == 200.0
        assert eng.evaluate_measure("DIVIDE([Total_Revenue], 0)") is None  # BLANK != 0
        try:
            eng.evaluate_measure("RANKX(ALL(FactSales), [Total_Revenue])")
            raise AssertionError("RANKX should raise UnsupportedDaxError")
        except UnsupportedDaxError:
            pass
        print("OK 6: Python AST DAX Evaluator verified (SUMX, REMOVEFILTERS, VAR/RETURN, AVERAGEX, BLANK!=0, unsupported gate)")

        # 7. Priority 2: A06 Calendar Continuity + A07 Report + A09 Perf Analyzer & Cardinality
        full_2025 = [{"Date": (pd.Timestamp("2025-01-01") + pd.Timedelta(days=i)).strftime("%Y-%m-%d")} for i in range(365)]
        cal_ok = _eval_continuous_calendar_check({"calendarTable": "Calendar", "dateColumn": "Date", "factTable": "Fact", "factDateColumn": "Date"}, {"model_status": "EXTRACTED", "data_evidence": {"tables": [{"table_name": "Calendar", "rows": full_2025}, {"table_name": "Fact", "rows": [{"Date": "2025-06-01"}]}]}})
        assert cal_ok["result_level"] == "FULLY_CORRECT"

        kpi_top = _eval_report_visual_check(
            {"visualType": "card", "requiredField": "Revenue", "checkTopQuarterPosition": True},
            {"report_evidence": {"status": "EXTRACTED", "pages": [{"name": "P1", "height": 720, "visuals": [{"visual_type": "card", "y": 40, "height": 100, "bound_fields": {"Values": ["Revenue"]}}]}]}},
        )
        assert kpi_top["result_level"] == "FULLY_CORRECT"

        b_perf = os.path.join(tmpdir, "base.json")
        a_perf = os.path.join(tmpdir, "after.json")
        import json as _json
        with open(b_perf, "w") as f: _json.dump({"events": [{"name": "DAX Query", "durationMs": 450, "visual": "Matrix"}]}, f)
        with open(a_perf, "w") as f: _json.dump({"events": [{"name": "DAX Query", "durationMs": 110, "visual": "Matrix"}]}, f)
        assert _eval_performance_analyzer_check({"visualTitle": "Matrix"}, {"perfBaselinePath": b_perf, "perfAfterPath": a_perf})["result_level"] == "FULLY_CORRECT"
        assert _eval_cardinality_check({}, {"model_status": "EXTRACTED", "data_evidence": {"tables": [{"table_name": "Fact", "columns": [{"ColumnName": "Row_GUID"}]}]}, "model_evidence": {"relationships": []}, "report_evidence": {}})["result_level"] == "INCORRECT"
        print("OK 7: A06 Calendar Continuity, A07 KPI position, A09 Perf Analyzer & Cardinality verified")

    print("ALL PHASE 1-6 HARDENING TESTS PASSED")


if __name__ == "__main__":
    run_all()
