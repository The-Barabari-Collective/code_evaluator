"""
data_comparator.py — Full-table DuckDB multiset comparison with memory accounting.

Note on PBIXRay feasibility (verified via inspect.getsource):
  PBIXRay.get_table() materializes a pandas DataFrame (supports columns= projection
  and strings_as_categorical=True, not row-by-row streaming). Therefore we:
    1. Measure DataFrame memory via df.memory_usage(deep=True).sum()
    2. Enforce row/memory budgets (return UNABLE_TO_VERIFY if exceeded)
    3. Compare full DataFrames in DuckDB (never truncating at 5,000 rows as full proof).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
import duckdb
import pandas as pd


MAX_COMPARE_ROWS = 250_000
MAX_COMPARE_MEMORY_BYTES = 256 * 1024 * 1024  # 256 MB


def _normalize_df(df: pd.DataFrame, cols: List[str], case_sensitive: bool = True) -> pd.DataFrame:
    """Normalize column names, types, NULL vs empty string, decimals, dates, and case."""
    col_map = {str(c).strip().lower(): c for c in df.columns}
    selected = {}
    for target_col in cols:
        t_low = target_col.strip().lower()
        if t_low not in col_map:
            selected[t_low] = pd.Series([None] * len(df))
            continue
        s = df[col_map[t_low]]
        if pd.api.types.is_numeric_dtype(s):
            selected[t_low] = pd.to_numeric(s, errors="coerce").round(4)
        elif pd.api.types.is_datetime64_any_dtype(s):
            selected[t_low] = pd.to_datetime(s, errors="coerce").dt.strftime("%Y-%m-%dT%H:%M:%S")
        else:
            # Preserve None/NaN as SQL NULL distinct from empty string ""
            def _norm_val(v: Any) -> Optional[str]:
                if v is None or (isinstance(v, float) and pd.isna(v)):
                    return None
                txt = str(v).strip()
                return txt if case_sensitive else txt.lower()
            selected[t_low] = s.map(_norm_val)
    return pd.DataFrame(selected)


def compare_dataframes_full(
    actual_df: Optional[pd.DataFrame],
    expected_rows: List[Dict[str, Any]],
    case_sensitive: bool = True,
    max_rows: int = MAX_COMPARE_ROWS,
    max_mem_bytes: int = MAX_COMPARE_MEMORY_BYTES,
) -> Dict[str, Any]:
    """Compare full actual DataFrame against expected rows using DuckDB multiset SQL."""
    if actual_df is None:
        return {"status": "UNABLE_TO_VERIFY", "reason": "Table DataFrame is unavailable.", "full_table_verified": False}
    if not expected_rows:
        return {"status": "UNABLE_TO_VERIFY", "reason": "No expected rows provided in reference pack.", "full_table_verified": False}

    mem_bytes = int(actual_df.memory_usage(deep=True).sum())
    if len(actual_df) > max_rows or mem_bytes > max_mem_bytes:
        return {
            "status": "UNABLE_TO_VERIFY",
            "reason": f"Table ({len(actual_df)} rows, {mem_bytes / 1024 / 1024:.1f} MB) exceeds resource budget.",
            "full_table_verified": False,
            "peak_memory_bytes": mem_bytes,
        }

    exp_cols = sorted({str(k).strip().lower() for r in expected_rows for k in r.keys()})
    act_norm = _normalize_df(actual_df, exp_cols, case_sensitive=case_sensitive)
    exp_df_raw = pd.DataFrame(expected_rows)
    exp_norm = _normalize_df(exp_df_raw, exp_cols, case_sensitive=case_sensitive)

    con = duckdb.connect(":memory:")
    try:
        con.register("act_tbl", act_norm)
        con.register("exp_tbl", exp_norm)
        col_list = ", ".join(f'"{c}"' for c in exp_cols)

        missing_cnt = con.execute(
            f"SELECT COUNT(*) FROM (SELECT {col_list} FROM exp_tbl EXCEPT ALL SELECT {col_list} FROM act_tbl)"
        ).fetchone()[0]

        extra_cnt = con.execute(
            f"SELECT COUNT(*) FROM (SELECT {col_list} FROM act_tbl EXCEPT ALL SELECT {col_list} FROM exp_tbl)"
        ).fetchone()[0]

        if int(missing_cnt) == 0 and int(extra_cnt) == 0:
            return {
                "status": "MATCH",
                "full_table_verified": True,
                "actual_rows": int(len(act_norm)),
                "expected_rows": int(len(exp_norm)),
                "missing_rows": 0,
                "extra_rows": 0,
                "peak_memory_bytes": mem_bytes,
            }

        return {
            "status": "MISMATCH",
            "full_table_verified": True,
            "actual_rows": int(len(act_norm)),
            "expected_rows": int(len(exp_norm)),
            "missing_rows": int(missing_cnt),
            "extra_rows": int(extra_cnt),
            "peak_memory_bytes": mem_bytes,
            "reason": f"Full-table DuckDB comparison failed: {int(missing_cnt)} missing row(s), {int(extra_cnt)} unexpected row(s).",
        }
    finally:
        con.close()
