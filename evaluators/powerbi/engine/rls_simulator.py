"""
rls_simulator.py — Safe Static Row-Level Security (RLS) Filter-Propagation Simulator.

Evaluates static DAX RLS predicates over decoded table rows and relationship metadata
WITHOUT executing untrusted code (never uses eval/exec) and WITHOUT falsely equating
ordinary CrossFilteringBehavior with SecurityFilteringBehavior.

Distinct statuses:
  - STATIC_SIMULATION_VERIFIED (succeeded locally over decoded data)
  - UNABLE_TO_VERIFY (dynamic USERNAME()/USERPRINCIPALNAME(), ambiguous paths, or missing data)
"""

from __future__ import annotations

import re
from collections import deque
from typing import Any, Dict, List, Optional, Tuple


DYNAMIC_IDENTITY_TOKENS = ("USERNAME", "USERPRINCIPALNAME", "CUSTOMDATA")

# Restricted safe predicate tokens: Table[Col] = "Val" | [Col] = 123 | [Col] IN {"A","B"}
_PRED_EQ_RE = re.compile(
    r"""^\s*(?:([A-Za-z0-9_ ]+)\s*)?\[\s*([^\]]+)\s*\]\s*=\s*(?:"([^"]*)"|'([^']*)'|(-?\d+(?:\.\d+)?))\s*$"""
)
_PRED_IN_RE = re.compile(
    r"""^\s*(?:([A-Za-z0-9_ ]+)\s*)?\[\s*([^\]]+)\s*\]\s+IN\s*\{\s*([^}]*)\s*\}\s*$""",
    flags=re.IGNORECASE,
)


def parse_static_rls_expression(expr: str, default_table: str = "") -> Dict[str, Any]:
    """Safely parse restricted static DAX RLS predicates (equality, IN, AND/&&, OR/||)."""
    raw = str(expr or "").strip()
    if not raw:
        return {"supported": False, "reason": "Empty RLS filter expression."}

    upper = raw.upper()
    for tok in DYNAMIC_IDENTITY_TOKENS:
        if re.search(rf"\b{tok}\s*\(", upper):
            return {"supported": False, "reason": f"Dynamic RLS function {tok}() requires live EffectiveIdentity."}

    # Split top-level OR / || first, then AND / && (strip outer wrapping parens)
    def _strip_parens(s: str) -> str:
        s = s.strip()
        while s.startswith("(") and s.endswith(")"):
            depth = 0
            balanced = True
            for i, ch in enumerate(s):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0 and i < len(s) - 1:
                        balanced = False
                        break
            if balanced and depth == 0:
                s = s[1:-1].strip()
            else:
                break
        return s

    def _split_top(s: str, ops: Tuple[str, ...]) -> List[str]:
        parts: List[str] = []
        depth = 0
        in_str: Optional[str] = None
        in_brace = False
        cur: List[str] = []
        i = 0
        s_len = len(s)
        while i < s_len:
            ch = s[i]
            if in_str:
                cur.append(ch)
                if ch == in_str:
                    in_str = None
                i += 1
                continue
            if ch in ('"', "'"):
                in_str = ch
                cur.append(ch)
                i += 1
                continue
            if ch == "{":
                in_brace = True
            elif ch == "}":
                in_brace = False
            elif not in_brace:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth = max(0, depth - 1)

            if depth == 0 and not in_brace:
                matched_op = None
                for op in ops:
                    if op in ("AND", "OR"):
                        m = re.match(rf"\b{op}\b", s[i:], flags=re.IGNORECASE)
                        if m and (i == 0 or not s[i - 1].isalnum()):
                            matched_op = m.group(0)
                            break
                    elif s[i:].startswith(op):
                        matched_op = op
                        break
                if matched_op:
                    parts.append("".join(cur).strip())
                    cur = []
                    i += len(matched_op)
                    continue
            cur.append(ch)
            i += 1
        parts.append("".join(cur).strip())
        return [p for p in parts if p]

    def _parse_node(node_str: str) -> Dict[str, Any]:
        cleaned = _strip_parens(node_str)
        or_parts = _split_top(cleaned, ("||", "OR"))
        if len(or_parts) > 1:
            return {"op": "OR", "children": [_parse_node(p) for p in or_parts]}

        and_parts = _split_top(cleaned, ("&&", "AND"))
        if len(and_parts) > 1:
            return {"op": "AND", "children": [_parse_node(p) for p in and_parts]}

        m_eq = _PRED_EQ_RE.match(cleaned)
        if m_eq:
            tbl = (m_eq.group(1) or default_table or "").strip()
            col = m_eq.group(2).strip()
            val = m_eq.group(3) if m_eq.group(3) is not None else (m_eq.group(4) if m_eq.group(4) is not None else float(m_eq.group(5)))
            return {"op": "EQ", "table": tbl, "column": col, "value": val}

        m_in = _PRED_IN_RE.match(cleaned)
        if m_in:
            tbl = (m_in.group(1) or default_table or "").strip()
            col = m_in.group(2).strip()
            raw_items = [x.strip().strip('"').strip("'") for x in m_in.group(3).split(",") if x.strip()]
            return {"op": "IN", "table": tbl, "column": col, "values": raw_items}

        raise ValueError(f"Unsupported static RLS clause: {cleaned}")

    try:
        ast = _parse_node(raw)
        return {"supported": True, "ast": ast}
    except ValueError as exc:
        return {"supported": False, "reason": str(exc)}


def _row_matches_ast(row: Dict[str, Any], ast: Dict[str, Any]) -> bool:
    op = ast.get("op")
    if op == "AND":
        return all(_row_matches_ast(row, c) for c in ast.get("children", []))
    if op == "OR":
        return any(_row_matches_ast(row, c) for c in ast.get("children", []))

    lower_row = {str(k).strip().lower(): v for k, v in row.items()}
    col_l = str(ast.get("column") or "").strip().lower()
    if col_l not in lower_row:
        return False
    cell = lower_row[col_l]

    if op == "EQ":
        exp = ast.get("value")
        if isinstance(exp, float):
            try:
                return float(cell) == exp
            except (TypeError, ValueError):
                return False
        return str(cell if cell is not None else "").strip() == str(exp).strip()

    if op == "IN":
        cell_s = str(cell if cell is not None else "").strip()
        return cell_s in {str(v).strip() for v in ast.get("values", [])}

    return False


def _allows_security_propagation(rel: Dict[str, Any], reverse: bool) -> bool:
    """Distinguish SecurityFilteringBehavior from ordinary CrossFilteringBehavior."""
    if not reverse:
        # Normal 1 -> * direction always propagates security filters when active
        return True
    sec = str(rel.get("SecurityFilteringBehavior") or "").lower()
    if "both" in sec:
        return True
    if bool(rel.get("ApplySecurityFilterInBothDirections")) or bool(rel.get("security_filter_both")):
        return True
    return False


def _find_security_paths(
    start_table: str,
    target_table: str,
    relationships: List[Dict[str, Any]],
) -> List[List[Dict[str, Any]]]:
    """BFS over active relationships checking explicit security-filter propagation."""
    start_l = start_table.strip().lower()
    target_l = target_table.strip().lower()
    if start_l == target_l:
        return [[]]

    paths: List[List[Dict[str, Any]]] = []
    queue = deque([(start_l, [], {start_l})])
    while queue:
        curr, path, visited = queue.popleft()
        for rel in relationships:
            if rel.get("IsActive") is False:
                continue
            from_t = str(rel.get("FromTableName") or "").strip()
            to_t = str(rel.get("ToTableName") or "").strip()
            from_c = str(rel.get("FromColumnName") or "").strip()
            to_c = str(rel.get("ToColumnName") or "").strip()
            from_l, to_l = from_t.lower(), to_t.lower()
            if not from_l or not to_l:
                continue

            # Standard Power BI: ToTable is usually the "1" side and FromTable is "*" side,
            # though synthetic manifests may orient either way. Check cardinality safely:
            card = str(rel.get("Cardinality") or "ManyToOne").lower()
            # If current is ToTable ("1"), propagating to FromTable ("*") is forward.
            if curr == to_l and from_l not in visited:
                step = {"from_table": to_t, "from_col": to_c, "to_table": from_t, "to_col": from_c, "reverse": False, "rel": rel}
                nxt_path = path + [step]
                if from_l == target_l:
                    paths.append(nxt_path)
                else:
                    queue.append((from_l, nxt_path, visited | {from_l}))
            elif curr == from_l and to_l not in visited:
                # Reverse propagation (* -> 1) requires explicit SecurityFilteringBehavior = BothDirections
                is_both_ok = "one" in card and "many" in card and _allows_security_propagation(rel, reverse=True)
                if is_both_ok:
                    step = {"from_table": from_t, "from_col": from_c, "to_table": to_t, "to_col": to_c, "reverse": True, "rel": rel}
                    nxt_path = path + [step]
                    if to_l == target_l:
                        paths.append(nxt_path)
                    else:
                        queue.append((to_l, nxt_path, visited | {to_l}))
    return paths


def simulate_static_rls(
    role_specs: List[Dict[str, Any]],
    tables_by_name: Dict[str, List[Dict[str, Any]]],
    relationships: List[Dict[str, Any]],
    fact_table: str,
    sum_column: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Simulate static RLS across one or more roles assigned to a user (union of allowed fact indices).
    Returns STATIC_SIMULATION_VERIFIED or UNABLE_TO_VERIFY with full provenance.
    """
    lower_tables = {k.strip().lower(): (k, v) for k, v in tables_by_name.items()}
    fact_l = fact_table.strip().lower()
    if fact_l not in lower_tables:
        return {"status": "UNABLE_TO_VERIFY", "reason": f"Fact table '{fact_table}' rows unavailable for RLS simulation."}

    fact_real_name, fact_rows = lower_tables[fact_l]
    allowed_fact_indices = set()
    role_traces: List[Dict[str, Any]] = []

    for r in role_specs:
        r_name = str(r.get("RoleName") or r.get("Name") or "UnnamedRole")
        target_tbl = str(r.get("TableName") or r.get("Table") or "").strip()
        expr = str(r.get("FilterExpression") or r.get("Expression") or "")

        parsed = parse_static_rls_expression(expr, default_table=target_tbl)
        if not parsed.get("supported"):
            return {
                "status": "UNABLE_TO_VERIFY",
                "reason": f"Role '{r_name}': {parsed.get('reason')}",
                "verification_method": "STATIC_RLS_SIMULATOR",
            }

        ast = parsed["ast"]
        # Use table from AST if TableName wasn't set explicitly
        eff_table = target_tbl or str(ast.get("table") or "").strip()
        if not eff_table or eff_table.lower() not in lower_tables:
            return {
                "status": "UNABLE_TO_VERIFY",
                "reason": f"Role '{r_name}' target table '{eff_table}' not found in extracted data.",
                "verification_method": "STATIC_RLS_SIMULATOR",
            }

        _, dim_rows = lower_tables[eff_table.lower()]
        # Validate target column exists in target table
        col_name = ast.get("column")
        if col_name and dim_rows:
            cols_lower = {str(k).strip().lower() for k in dim_rows[0].keys()}
            if col_name.strip().lower() not in cols_lower:
                return {
                    "status": "UNABLE_TO_VERIFY",
                    "reason": f"Column '{col_name}' not found in '{eff_table}' for role '{r_name}'.",
                    "verification_method": "STATIC_RLS_SIMULATOR",
                }

        paths = _find_security_paths(eff_table, fact_real_name, relationships)
        if len(paths) > 1:
            return {
                "status": "UNABLE_TO_VERIFY",
                "reason": f"Ambiguous multiple active security paths between '{eff_table}' and '{fact_real_name}'.",
                "verification_method": "STATIC_RLS_SIMULATOR",
            }

        matched_dim_rows = [row for row in dim_rows if _row_matches_ast(row, ast)]
        if len(paths) == 0:
            # No security-propagating path -> filter fails to restrict fact table (all fact rows stay visible!)
            role_fact_indices = set(range(len(fact_rows)))
            rel_path_desc = []
        else:
            path = paths[0]
            rel_path_desc = [f"{s['from_table']}[{s['from_col']}] -> {s['to_table']}[{s['to_col']}]" for s in path]
            current_rows = matched_dim_rows
            if not path:
                role_fact_indices = {idx for idx, rw in enumerate(fact_rows) if _row_matches_ast(rw, ast)}
            else:
                role_fact_indices = set(range(len(fact_rows)))
                for step_idx, step in enumerate(path):
                    f_col_l = step["from_col"].strip().lower()
                    t_col_l = step["to_col"].strip().lower()
                    allowed_keys = {
                        str({str(k).strip().lower(): v for k, v in rw.items()}.get(f_col_l, "")).strip()
                        for rw in current_rows
                    }
                    nxt_name, nxt_rows = lower_tables[step["to_table"].strip().lower()]
                    if step_idx == len(path) - 1:
                        role_fact_indices = {
                            idx for idx, rw in enumerate(nxt_rows)
                            if str({str(k).strip().lower(): v for k, v in rw.items()}.get(t_col_l, "")).strip() in allowed_keys
                        }
                    else:
                        current_rows = [
                            rw for rw in nxt_rows
                            if str({str(k).strip().lower(): v for k, v in rw.items()}.get(t_col_l, "")).strip() in allowed_keys
                        ]

        allowed_fact_indices |= role_fact_indices
        role_traces.append({
            "role_name": r_name,
            "filter_expression": expr,
            "target_table": eff_table,
            "target_column": col_name,
            "parsed_expression": ast,
            "relationship_path": rel_path_desc,
            "security_propagated": len(paths) == 1,
            "allowed_dim_rows": len(matched_dim_rows),
            "allowed_fact_rows": len(role_fact_indices),
        })

    visible_fact_rows = [fact_rows[i] for i in sorted(allowed_fact_indices)]
    total_sum = None
    if sum_column:
        sc_l = sum_column.strip().lower()
        total_sum = round(
            sum(
                float({str(k).strip().lower(): v for k, v in rw.items()}.get(sc_l) or 0)
                for rw in visible_fact_rows
            ),
            4,
        )

    return {
        "status": "STATIC_SIMULATION_VERIFIED",
        "verification_method": "STATIC_RLS_SIMULATOR",
        "roles": role_traces,
        "allowed_fact_rows": len(visible_fact_rows),
        "total_fact_rows": len(fact_rows),
        "visible_rows": visible_fact_rows[:200],
        "total_sum": total_sum,
    }
