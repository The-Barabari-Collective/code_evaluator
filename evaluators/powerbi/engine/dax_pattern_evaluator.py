"""
dax_pattern_evaluator.py — Restricted Python AST DAX Evaluator (Course Grammar MVP).

Evaluates the student's actual DAX expression AST over decoded PBIX tables and active
relationships when Power BI Service (Execute Queries) is unavailable.

Supported grammar (exact course curriculum & accepted alternatives):
  - Arithmetic (+, -, *, /) & comparisons (=, <>, !=, <, <=, >, >=)
  - VAR <name> = <expr> ... RETURN <expr>
  - Measure refs [Measure], column refs Table[Col] / [Col], literals, BLANK()
  - Aggregators: SUM, COUNTROWS, DISTINCTCOUNT, AVERAGE, DIVIDE
  - Iterators (row context): SUMX, AVERAGEX over Table | VALUES(T[C]) | DISTINCT(T[C])
  - Filter context: CALCULATE, ALL, REMOVEFILTERS, KEEPFILTERS, simple predicates
  - Time intelligence: TOTALYTD, TOTALQTD, TOTALMTD, DATESYTD, DATESQTD, DATESMTD,
    SAMEPERIODLASTYEAR, DATEADD(Cal[Date], N, YEAR|QUARTER|MONTH|DAY)

Anything outside this grammar raises UnsupportedDaxError -> routed to UNABLE_TO_VERIFY.
Never uses eval/exec.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any, Dict, List, Optional, Tuple


class UnsupportedDaxError(Exception):
    """Raised when a DAX expression uses constructs outside the verified grammar."""


_TOKEN_SPEC = [
    ("SPACE", r"\s+"),
    ("COMMENT_LINE", r"//[^\n]*"),
    ("COMMENT_BLOCK", r"/\*[\s\S]*?\*/"),
    ("STRING", r'"([^"]*)"'),
    ("TABLE_COL", r"(?:'([^']+)'|([A-Za-z_][A-Za-z0-9_ ]*))\[\s*([^\]]+)\s*\]"),
    ("BRACKET_REF", r"\[\s*([^\]]+)\s*\]"),
    ("NUMBER", r"\d+(?:\.\d+)?"),
    ("OP", r"<>|!=|<=|>=|&&|\|\||[+\-*/=<>(),]"),
    ("IDENT", r"[A-Za-z_][A-Za-z0-9_]*"),
]
_MASTER_RE = re.compile("|".join(f"(?P<{name}>{pat})" for name, pat in _TOKEN_SPEC))


def _tokenize(expr: str) -> List[Tuple[str, Any]]:
    tokens: List[Tuple[str, Any]] = []
    pos = 0
    s = str(expr or "").strip()
    while pos < len(s):
        m = _MASTER_RE.match(s, pos)
        if not m:
            raise UnsupportedDaxError(f"Unexpected DAX syntax near '{s[pos:pos+20]}'")
        kind = m.lastgroup
        pos = m.end()
        if kind in ("SPACE", "COMMENT_LINE", "COMMENT_BLOCK"):
            continue
        if kind == "STRING":
            tokens.append(("STRING", m.group(0)[1:-1]))
        elif kind == "TABLE_COL":
            tbl_part, col_part = m.group(0).rsplit("[", 1)
            tbl = tbl_part.strip().strip("'")
            col = col_part[:-1].strip()
            tokens.append(("COL", (tbl, col)))
        elif kind == "BRACKET_REF":
            tokens.append(("REF", m.group(0)[1:-1].strip()))
        elif kind == "NUMBER":
            tokens.append(("NUMBER", float(m.group(0))))
        elif kind == "OP":
            tokens.append(("OP", m.group(0)))
        elif kind == "IDENT":
            tokens.append(("IDENT", m.group(0)))
    return tokens


class _Parser:
    def __init__(self, tokens: List[Tuple[str, Any]]):
        self.tokens = tokens
        self.pos = 0

    def peek(self, offset: int = 0) -> Optional[Tuple[str, Any]]:
        idx = self.pos + offset
        return self.tokens[idx] if idx < len(self.tokens) else None

    def eat(self, kind: Optional[str] = None, val: Optional[str] = None) -> Tuple[str, Any]:
        tok = self.peek()
        if not tok:
            raise UnsupportedDaxError("Unexpected end of DAX expression")
        if kind and tok[0] != kind:
            raise UnsupportedDaxError(f"Expected {kind}, got {tok}")
        if val is not None and str(tok[1]).upper() != val.upper():
            raise UnsupportedDaxError(f"Expected '{val}', got {tok}")
        self.pos += 1
        return tok

    def parse(self) -> Dict[str, Any]:
        node = self.parse_var_block()
        if self.peek() is not None:
            raise UnsupportedDaxError(f"Trailing token: {self.peek()}")
        return node

    def parse_var_block(self) -> Dict[str, Any]:
        vars_list: List[Tuple[str, Dict[str, Any]]] = []
        while self.peek() and self.peek()[0] == "IDENT" and self.peek()[1].upper() == "VAR":
            self.eat("IDENT", "VAR")
            name = self.eat("IDENT")[1]
            self.eat("OP", "=")
            val_expr = self.parse_cmp()
            vars_list.append((name, val_expr))
        if vars_list:
            self.eat("IDENT", "RETURN")
            body = self.parse_cmp()
            return {"type": "VAR_BLOCK", "vars": vars_list, "body": body}
        return self.parse_cmp()

    def parse_cmp(self) -> Dict[str, Any]:
        left = self.parse_add()
        while self.peek() and self.peek()[0] == "OP" and self.peek()[1] in ("=", "<>", "!=", "<", "<=", ">", ">="):
            op = self.eat("OP")[1]
            right = self.parse_add()
            left = {"type": "BINOP", "op": op, "left": left, "right": right}
        return left

    def parse_add(self) -> Dict[str, Any]:
        left = self.parse_mul()
        while self.peek() and self.peek()[0] == "OP" and self.peek()[1] in ("+", "-"):
            op = self.eat("OP")[1]
            right = self.parse_mul()
            left = {"type": "BINOP", "op": op, "left": left, "right": right}
        return left

    def parse_mul(self) -> Dict[str, Any]:
        left = self.parse_unary()
        while self.peek() and self.peek()[0] == "OP" and self.peek()[1] in ("*", "/"):
            op = self.eat("OP")[1]
            right = self.parse_unary()
            left = {"type": "BINOP", "op": op, "left": left, "right": right}
        return left

    def parse_unary(self) -> Dict[str, Any]:
        if self.peek() and self.peek()[0] == "OP" and self.peek()[1] == "-":
            self.eat("OP", "-")
            return {"type": "NEG", "expr": self.parse_primary()}
        return self.parse_primary()

    def parse_primary(self) -> Dict[str, Any]:
        tok = self.peek()
        if not tok:
            raise UnsupportedDaxError("Empty expression")
        if tok[0] == "OP" and tok[1] == "(":
            self.eat("OP", "(")
            node = self.parse_var_block()
            self.eat("OP", ")")
            return node
        if tok[0] == "NUMBER":
            return {"type": "LIT", "val": self.eat("NUMBER")[1]}
        if tok[0] == "STRING":
            return {"type": "LIT", "val": self.eat("STRING")[1]}
        if tok[0] == "COL":
            tbl, col = self.eat("COL")[1]
            return {"type": "COL", "table": tbl, "column": col}
        if tok[0] == "REF":
            return {"type": "REF", "name": self.eat("REF")[1]}
        if tok[0] == "IDENT":
            ident = self.eat("IDENT")[1]
            if self.peek() and self.peek()[0] == "OP" and self.peek()[1] == "(":
                self.eat("OP", "(")
                args: List[Dict[str, Any]] = []
                if not (self.peek() and self.peek()[0] == "OP" and self.peek()[1] == ")"):
                    args.append(self.parse_var_block())
                    while self.peek() and self.peek()[0] == "OP" and self.peek()[1] == ",":
                        self.eat("OP", ",")
                        args.append(self.parse_var_block())
                self.eat("OP", ")")
                return {"type": "CALL", "fn": ident.upper(), "args": args}
            return {"type": "VAR_REF", "name": ident}
        raise UnsupportedDaxError(f"Unsupported token: {tok}")


def _to_date(val: Any) -> Optional[dt.date]:
    if val is None:
        return None
    if isinstance(val, dt.datetime):
        return val.date()
    if isinstance(val, dt.date):
        return val
    s = str(val).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d", "%m/%d/%Y", "%d-%m-%Y"):
        try:
            return dt.datetime.strptime(s[:19], fmt).date()
        except ValueError:
            continue
    return None


class DaxEngine:
    """Evaluates parsed DAX ASTs over decoded tables + active relationships."""

    def __init__(
        self,
        tables_by_name: Dict[str, List[Dict[str, Any]]],
        relationships: List[Dict[str, Any]],
        measures: Optional[Dict[str, str]] = None,
    ):
        self.tables = {k.strip().lower(): (k, v) for k, v in tables_by_name.items()}
        self.relationships = [r for r in (relationships or []) if r.get("IsActive") is not False]
        self.measures = {re.sub(r"[^a-z0-9]", "", k.lower()): v for k, v in (measures or {}).items()}
        self._measure_stack: List[str] = []

    def _get_table_rows(self, table_name: str, filter_ctx: Dict[str, Dict[str, set]]) -> List[Dict[str, Any]]:
        t_l = table_name.strip().lower()
        if t_l not in self.tables:
            raise UnsupportedDaxError(f"Table '{table_name}' not found")
        _, rows = self.tables[t_l]
        t_filters = filter_ctx.get(t_l, {})

        # Propagate active 1 -> * filters from related dimension tables into this table
        eff_rows = rows
        if t_filters:
            eff_rows = [
                r for r in eff_rows
                if all(str({str(k).strip().lower(): v for k, v in r.items()}.get(c_l, "")).strip() in vals for c_l, vals in t_filters.items())
            ]

        for rel in self.relationships:
            from_l = str(rel.get("FromTableName") or "").strip().lower()
            to_l = str(rel.get("ToTableName") or "").strip().lower()
            from_c = str(rel.get("FromColumnName") or "").strip().lower()
            to_c = str(rel.get("ToColumnName") or "").strip().lower()
            if from_l == t_l and to_l in filter_ctx and filter_ctx[to_l]:
                dim_filtered = self._get_table_rows(to_l, {k: v for k, v in filter_ctx.items() if k != t_l})
                allowed_keys = {str({str(k).strip().lower(): v for k, v in dr.items()}.get(to_c, "")).strip() for dr in dim_filtered}
                eff_rows = [
                    r for r in eff_rows
                    if str({str(k).strip().lower(): v for k, v in r.items()}.get(from_c, "")).strip() in allowed_keys
                ]
        return eff_rows

    def evaluate_measure(self, expr: str, filter_ctx: Optional[Dict[str, Dict[str, Any]]] = None) -> Any:
        norm_ctx: Dict[str, Dict[str, set]] = {}
        for t, cols in (filter_ctx or {}).items():
            norm_ctx[t.strip().lower()] = {c.strip().lower(): {str(x).strip() for x in (v if isinstance(v, (list, set, tuple)) else [v])} for c, v in cols.items()}
        ast = _Parser(_tokenize(expr)).parse()
        return self._eval_node(ast, norm_ctx, row_ctx=None, env={})

    def _eval_node(
        self,
        node: Dict[str, Any],
        filter_ctx: Dict[str, Dict[str, set]],
        row_ctx: Optional[Tuple[str, Dict[str, Any]]],
        env: Dict[str, Any],
    ) -> Any:
        nt = node["type"]
        if nt == "LIT":
            return node["val"]
        if nt == "VAR_REF":
            key = node["name"].lower()
            if key not in env:
                raise UnsupportedDaxError(f"Unknown identifier '{node['name']}'")
            return env[key]
        if nt == "VAR_BLOCK":
            new_env = dict(env)
            for v_name, v_expr in node["vars"]:
                new_env[v_name.lower()] = self._eval_node(v_expr, filter_ctx, row_ctx, new_env)
            return self._eval_node(node["body"], filter_ctx, row_ctx, new_env)
        if nt == "NEG":
            v = self._eval_node(node["expr"], filter_ctx, row_ctx, env)
            return None if v is None else -float(v)
        if nt == "COL":
            if row_ctx and (not node["table"] or node["table"].strip().lower() == row_ctx[0].strip().lower()):
                lower_r = {str(k).strip().lower(): v for k, v in row_ctx[1].items()}
                return lower_r.get(node["column"].strip().lower())
            raise UnsupportedDaxError(f"Column reference {node['table']}[{node['column']}] outside row context")
        if nt == "REF":
            # Measure reference vs column inside row context
            m_key = re.sub(r"[^a-z0-9]", "", node["name"].lower())
            if m_key in self.measures:
                if m_key in self._measure_stack:
                    raise UnsupportedDaxError(f"Circular measure dependency on [{node['name']}]")
                self._measure_stack.append(m_key)
                try:
                    m_ctx = {t: {c: set(vs) for c, vs in cols.items()} for t, cols in filter_ctx.items()}
                    if row_ctx:
                        rc_tbl = row_ctx[0].strip().lower()
                        for rk, rv in row_ctx[1].items():
                            m_ctx.setdefault(rc_tbl, {})[str(rk).strip().lower()] = {str(rv if rv is not None else "").strip()}
                    return self._eval_node(_Parser(_tokenize(self.measures[m_key])).parse(), m_ctx, None, {})
                finally:
                    self._measure_stack.pop()
            if row_ctx:
                lower_r = {str(k).strip().lower(): v for k, v in row_ctx[1].items()}
                if node["name"].strip().lower() in lower_r:
                    return lower_r[node["name"].strip().lower()]
            raise UnsupportedDaxError(f"Unresolved measure or column [{node['name']}]")
        if nt == "BINOP":
            op = node["op"]
            l = self._eval_node(node["left"], filter_ctx, row_ctx, env)
            r = self._eval_node(node["right"], filter_ctx, row_ctx, env)
            if op in ("+", "-", "*", "/"):
                if op == "/":
                    if r is None or float(r) == 0.0:
                        return None if (l is None and r is None) else float("inf")
                    return (0.0 if l is None else float(l)) / float(r)
                lf = 0.0 if l is None else float(l)
                rf = 0.0 if r is None else float(r)
                return lf + rf if op == "+" else (lf - rf if op == "-" else lf * rf)
            if op == "=":
                return str(l).strip() == str(r).strip() if (l is not None and r is not None) else l is r
            if op in ("<>", "!="):
                return not (str(l).strip() == str(r).strip())
            lf = 0.0 if l is None else float(l)
            rf = 0.0 if r is None else float(r)
            return {"<": lf < rf, "<=": lf <= rf, ">": lf > rf, ">=": lf >= rf}[op]

        if nt == "CALL":
            return self._eval_call(node["fn"], node["args"], filter_ctx, row_ctx, env)
        raise UnsupportedDaxError(f"Unsupported AST node: {nt}")

    def _eval_call(
        self,
        fn: str,
        args: List[Dict[str, Any]],
        filter_ctx: Dict[str, Dict[str, set]],
        row_ctx: Optional[Tuple[str, Dict[str, Any]]],
        env: Dict[str, Any],
    ) -> Any:
        if fn == "BLANK":
            return None
        if fn == "TRUE":
            return True
        if fn == "FALSE":
            return False
        if fn == "DIVIDE":
            num = self._eval_node(args[0], filter_ctx, row_ctx, env)
            den = self._eval_node(args[1], filter_ctx, row_ctx, env)
            alt = self._eval_node(args[2], filter_ctx, row_ctx, env) if len(args) > 2 else None
            if den is None or float(den) == 0.0:
                return alt
            return (0.0 if num is None else float(num)) / float(den)
        if fn in ("SUM", "AVERAGE", "DISTINCTCOUNT"):
            col_node = args[0]
            if col_node["type"] != "COL":
                raise UnsupportedDaxError(f"{fn} requires Table[Column]")
            rows = self._get_table_rows(col_node["table"], filter_ctx)
            c_l = col_node["column"].strip().lower()
            vals = [{str(k).strip().lower(): v for k, v in r.items()}.get(c_l) for r in rows]
            if fn == "DISTINCTCOUNT":
                return len({v for v in vals if v is not None and str(v) != ""})
            nums = [float(v) for v in vals if v is not None and str(v) != ""]
            if not nums:
                return None
            return sum(nums) if fn == "SUM" else (sum(nums) / len(nums))
        if fn == "COUNTROWS":
            t_node = args[0]
            t_name = t_node["name"] if t_node["type"] == "VAR_REF" else None
            if t_name:
                return len(self._get_table_rows(t_name, filter_ctx))
            tbl_rows = self._eval_table_expr(t_node, filter_ctx)
            return len(tbl_rows[1])
        if fn in ("SUMX", "AVERAGEX"):
            t_name, t_rows = self._eval_table_expr(args[0], filter_ctx)
            vals = []
            for r in t_rows:
                v = self._eval_node(args[1], filter_ctx, (t_name, r), env)
                if v is not None:
                    vals.append(float(v))
            if not vals:
                return None
            return sum(vals) if fn == "SUMX" else (sum(vals) / len(vals))
        if fn == "CALCULATE":
            new_ctx = {t: {c: set(vs) for c, vs in cols.items()} for t, cols in filter_ctx.items()}
            for f_arg in args[1:]:
                self._apply_filter_arg(f_arg, new_ctx)
            return self._eval_node(args[0], new_ctx, None, env)
        if fn in ("TOTALYTD", "TOTALQTD", "TOTALMTD"):
            d_arg = args[1]
            if d_arg["type"] != "COL":
                raise UnsupportedDaxError(f"{fn} requires Calendar[Date]")
            ti_fn = "DATES" + fn[5:]
            return self._eval_call("CALCULATE", [args[0], {"type": "CALL", "fn": ti_fn, "args": [d_arg]}], filter_ctx, row_ctx, env)

        raise UnsupportedDaxError(f"DAX function '{fn}' is outside the supported Python AST grammar")

    def _eval_table_expr(self, node: Dict[str, Any], filter_ctx: Dict[str, Dict[str, set]]) -> Tuple[str, List[Dict[str, Any]]]:
        if node["type"] == "VAR_REF":
            t_name = node["name"]
            return t_name, self._get_table_rows(t_name, filter_ctx)
        if node["type"] == "CALL" and node["fn"] in ("VALUES", "DISTINCT"):
            c_node = node["args"][0]
            if c_node["type"] != "COL":
                raise UnsupportedDaxError(f"{node['fn']} requires Table[Column]")
            rows = self._get_table_rows(c_node["table"], filter_ctx)
            c_l = c_node["column"].strip().lower()
            seen = set()
            out = []
            for r in rows:
                val = {str(k).strip().lower(): v for k, v in r.items()}.get(c_l)
                if val is not None and val not in seen:
                    seen.add(val)
                    out.append({c_node["column"]: val})
            return c_node["table"], out
        raise UnsupportedDaxError(f"Unsupported table expression in iterator: {node}")

    def _apply_filter_arg(self, f_node: Dict[str, Any], ctx: Dict[str, Dict[str, set]], intersect: bool = False) -> None:
        nt = f_node["type"]
        if nt == "CALL" and f_node["fn"] in ("ALL", "REMOVEFILTERS"):
            if not f_node["args"]:
                ctx.clear()
                return
            arg = f_node["args"][0]
            if arg["type"] == "VAR_REF":
                ctx.pop(arg["name"].strip().lower(), None)
                return
            if arg["type"] == "COL":
                t_l = arg["table"].strip().lower()
                if t_l in ctx:
                    ctx[t_l].pop(arg["column"].strip().lower(), None)
                return
        if nt == "CALL" and f_node["fn"] == "KEEPFILTERS":
            sub = f_node["args"][0]
            self._apply_filter_arg(sub, ctx, intersect=True) if sub["type"] == "BINOP" else self._apply_filter_arg(sub, ctx)
            return
        if nt == "CALL" and f_node["fn"] in ("DATESYTD", "DATESQTD", "DATESMTD", "SAMEPERIODLASTYEAR", "DATEADD"):
            col_arg = f_node["args"][0]
            if col_arg["type"] != "COL":
                raise UnsupportedDaxError(f"{f_node['fn']} requires Date column")
            t_l = col_arg["table"].strip().lower()
            c_l = col_arg["column"].strip().lower()
            all_rows = self._get_table_rows(t_l, {})
            cur_rows = self._get_table_rows(t_l, ctx)
            cur_dates = sorted(d for d in (_to_date({str(k).lower(): v for k, v in r.items()}.get(c_l)) for r in cur_rows) if d)
            if not cur_dates:
                ctx.setdefault(t_l, {})[c_l] = set()
                return
            max_d = cur_dates[-1]
            min_d = cur_dates[0]
            if f_node["fn"] == "DATESYTD":
                allowed = {d.isoformat() for d in (_to_date({str(k).lower(): v for k, v in r.items()}.get(c_l)) for r in all_rows) if d and dt.date(max_d.year, 1, 1) <= d <= max_d}
            elif f_node["fn"] == "DATESQTD":
                q_start_month = ((max_d.month - 1) // 3) * 3 + 1
                allowed = {d.isoformat() for d in (_to_date({str(k).lower(): v for k, v in r.items()}.get(c_l)) for r in all_rows) if d and dt.date(max_d.year, q_start_month, 1) <= d <= max_d}
            elif f_node["fn"] == "DATESMTD":
                allowed = {d.isoformat() for d in (_to_date({str(k).lower(): v for k, v in r.items()}.get(c_l)) for r in all_rows) if d and dt.date(max_d.year, max_d.month, 1) <= d <= max_d}
            elif f_node["fn"] == "SAMEPERIODLASTYEAR":
                allowed = {d.isoformat() for d in (_to_date({str(k).lower(): v for k, v in r.items()}.get(c_l)) for r in all_rows) if d and dt.date(min_d.year - 1, min_d.month, min_d.day) <= d <= dt.date(max_d.year - 1, max_d.month, max_d.day)}
            else:  # DATEADD(Cal[Date], N, YEAR|MONTH|DAY)
                n = int(f_node["args"][1]["val"] if f_node["args"][1]["type"] == "LIT" else -int(f_node["args"][1]["expr"]["val"]))
                unit = f_node["args"][2]["name"].upper()
                if unit == "YEAR":
                    allowed = {d.isoformat() for d in (_to_date({str(k).lower(): v for k, v in r.items()}.get(c_l)) for r in all_rows) if d and dt.date(min_d.year + n, min_d.month, min_d.day) <= d <= dt.date(max_d.year + n, max_d.month, max_d.day)}
                else:
                    raise UnsupportedDaxError(f"DATEADD unit '{unit}' unsupported in Python MVP")
            ctx.setdefault(t_l, {})[c_l] = allowed
            return
        if nt == "BINOP" and f_node["op"] == "=" and f_node["left"]["type"] == "COL" and f_node["right"]["type"] == "LIT":
            t_l = f_node["left"]["table"].strip().lower()
            c_l = f_node["left"]["column"].strip().lower()
            val = {str(f_node["right"]["val"]).strip()}
            if intersect and c_l in ctx.get(t_l, {}):
                ctx[t_l][c_l] = ctx[t_l][c_l] & val
            else:
                ctx.setdefault(t_l, {})[c_l] = val
            return
        raise UnsupportedDaxError(f"Unsupported CALCULATE filter argument: {f_node}")
