"""
pbix_extractor.py — Sandboxed, read-only .pbix package & semantic-model extractor.

Security & boundaries:
  - Enforces ZIP-bomb, decompressed-byte, compression-ratio, and path-traversal guards.
  - Never executes arbitrary M, DAX, or external connections during extraction.
  - Supports separate report adapters: PBIX_LEGACY_LAYOUT, PBIR_LEGACY, PBIR_FOLDER.
  - Emits normalized Evidence Registry entries with strict source provenance.
"""

from __future__ import annotations

import gc
import json
import tracemalloc
import os
import posixpath
import re
import zipfile
from typing import Any, Dict, List, Optional

MAX_FILE_SIZE_BYTES = int(os.environ.get("POWERBI_MAX_FILE_BYTES", 100 * 1024 * 1024))
MAX_UNCOMPRESSED_BYTES = int(os.environ.get("POWERBI_MAX_UNZIP_BYTES", 300 * 1024 * 1024))
MAX_COMPRESSION_RATIO = 100
MAX_SAMPLE_ROWS = 50
MAX_FULL_ROWS = int(os.environ.get("POWERBI_MAX_FULL_ROWS", 100000))


def _decode_json_bytes(raw: bytes) -> Optional[Any]:
    """Decode UTF-16LE/BE or UTF-8 JSON payloads found inside .pbix archives."""
    if not raw:
        return None
    for enc in ("utf-16-le", "utf-8-sig", "utf-8", "utf-16"):
        try:
            text = raw.decode(enc).lstrip("\ufeff\x00").strip()
            if text:
                return json.loads(text)
        except Exception:
            continue
    return None


def _df_to_records(df: Any, max_rows: int = MAX_SAMPLE_ROWS) -> List[Dict[str, Any]]:
    """Safely convert a pandas DataFrame to JSON-serializable records."""
    if df is None:
        return []
    try:
        if hasattr(df, "head") and max_rows is not None:
            df = df.head(max_rows)
        if hasattr(df, "to_dict"):
            records = df.to_dict(orient="records")
            cleaned = []
            for row in records:
                cleaned.append({str(k): _json_safe(v) for k, v in row.items()})
            return cleaned
    except Exception:
        pass
    return []


def _json_safe(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, float, str)):
        if isinstance(val, float) and (val != val):  # NaN
            return None
        return val
    try:
        if hasattr(val, "isoformat"):
            return val.isoformat()
        if hasattr(val, "item"):
            return _json_safe(val.item())
    except Exception:
        pass
    return str(val)


def validate_pbix_archive(file_path: str) -> Dict[str, Any]:
    """Verify .pbix archive integrity, size bounds, ZIP-bomb ratio, and path safety."""
    if not os.path.isfile(file_path):
        return {"valid": False, "status": "MISSING_FILE", "error": "PBIX file not found on disk."}

    size_bytes = os.path.getsize(file_path)
    if size_bytes == 0:
        return {"valid": False, "status": "INVALID_FILE", "error": "PBIX file is empty (0 bytes)."}
    if size_bytes > MAX_FILE_SIZE_BYTES:
        return {
            "valid": False,
            "status": "TOO_LARGE",
            "error": f"PBIX file ({size_bytes / 1024 / 1024:.1f} MB) exceeds limit ({MAX_FILE_SIZE_BYTES / 1024 / 1024:.0f} MB).",
        }

    if not zipfile.is_zipfile(file_path):
        return {"valid": False, "status": "INVALID_FILE", "error": "File is not a valid PBIX ZIP package."}

    total_uncompressed = 0
    entries: List[str] = []
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            for info in zf.infolist():
                norm = posixpath.normpath(info.filename.replace("\\", "/"))
                if norm.startswith("..") or norm.startswith("/"):
                    return {"valid": False, "status": "INVALID_FILE", "error": f"Unsafe archive path: {info.filename}"}
                total_uncompressed += info.file_size
                if info.compress_size > 0 and (info.file_size / info.compress_size) > MAX_COMPRESSION_RATIO:
                    return {"valid": False, "status": "INVALID_FILE", "error": "Suspicious compression ratio in archive."}
                entries.append(norm)
    except zipfile.BadZipFile:
        return {"valid": False, "status": "INVALID_FILE", "error": "Corrupted or password-protected PBIX archive."}
    except RuntimeError as exc:
        return {"valid": False, "status": "INVALID_FILE", "error": f"Archive unreadable: {exc}"}

    if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
        return {
            "valid": False,
            "status": "TOO_LARGE",
            "error": f"Uncompressed PBIX size ({total_uncompressed / 1024 / 1024:.1f} MB) exceeds limit.",
        }

    lower_entries = {e.lower() for e in entries}
    has_pbi_markers = any(
        k in lower_entries for k in ("datamodel", "datamashup", "report/layout", "connections", "datamodelschema")
    ) or any(e.endswith(".pbir") or e.endswith("definition/report.json") for e in lower_entries)
    if not has_pbi_markers:
        return {"valid": False, "status": "INVALID_FILE", "error": "Archive is not a valid Power BI (.pbix) package."}

    return {"valid": True, "status": "READY_FOR_EXTRACTION", "size_bytes": size_bytes, "entries": entries}


def _parse_legacy_layout(layout_obj: Dict[str, Any]) -> Dict[str, Any]:
    """Parse Report/Layout (PBIX_LEGACY_LAYOUT / PBIR_LEGACY report.json)."""
    pages: List[Dict[str, Any]] = []
    for sec in layout_obj.get("sections", []) or []:
        page_name = sec.get("displayName") or sec.get("name") or ""
        visibility = "HIDDEN" if sec.get("visibility") == 1 else "VISIBLE"
        visuals: List[Dict[str, Any]] = []
        for vc in sec.get("visualContainers", []) or []:
            cfg = {}
            if isinstance(vc.get("config"), str):
                try:
                    cfg = json.loads(vc["config"])
                except Exception:
                    cfg = {}
            elif isinstance(vc.get("config"), dict):
                cfg = vc["config"]

            sv = cfg.get("singleVisual") or {}
            visual_type = sv.get("visualType") or cfg.get("singleVisualGroup", {}).get("displayName") or "unknown"
            projections = sv.get("projections") or {}
            bound_fields: Dict[str, List[str]] = {}
            for role, items in projections.items():
                if isinstance(items, list):
                    bound_fields[role] = [it.get("queryRef") for it in items if isinstance(it, dict) and it.get("queryRef")]

            title_text = ""
            vc_objects = sv.get("vcObjects") or {}
            title_list = vc_objects.get("title") or []
            if title_list and isinstance(title_list[0], dict):
                expr = title_list[0].get("properties", {}).get("text", {}).get("expr", {})
                title_text = str(expr.get("Literal", {}).get("Value", "")).strip("'\"")

            objects = sv.get("objects") or {}
            action_btn = vc_objects.get("visualLink") or objects.get("action") or []
            is_back_btn = "back" in json.dumps(action_btn).lower() or (visual_type.lower() == "actionbutton" and "back" in json.dumps(sv).lower())
            matrix_layout = None
            if visual_type.lower() in ("pivotTable".lower(), "matrix"):
                row_hdrs = (objects.get("rowHeaders") or [{}])[0].get("properties", {})
                stepped = (row_hdrs.get("stepped") or {}).get("expr", {}).get("Literal", {}).get("Value")
                plus_minus = (row_hdrs.get("plusMinus") or {}).get("expr", {}).get("Literal", {}).get("Value")
                matrix_layout = {"stepped": stepped, "plus_minus_icons": plus_minus}

            visuals.append({
                "visual_id": cfg.get("name") or str(vc.get("id") or ""),
                "visual_type": visual_type,
                "title": title_text,
                "x": vc.get("x"),
                "y": vc.get("y"),
                "width": vc.get("width"),
                "height": vc.get("height"),
                "bound_fields": bound_fields,
                "has_conditional_formatting": "conditionalFormatting" in json.dumps(sv).lower() or "rules" in json.dumps(vc_objects).lower() or "backcolor" in json.dumps(objects).lower(),
                "conditional_formatting_raw": objects,
                "matrix_layout": matrix_layout,
                "is_back_button": is_back_btn,
                "slicer_mode": _extract_slicer_mode(sv),
            })

        raw_filters = sec.get("filters") or []
        if isinstance(raw_filters, str):
            try:
                raw_filters = json.loads(raw_filters)
            except Exception:
                raw_filters = []
        drill_filters = [f for f in (raw_filters if isinstance(raw_filters, list) else []) if "drill" in json.dumps(f).lower() or f.get("howCreated") == 1]

        pages.append({
            "name": page_name,
            "width": sec.get("width") or 1280,
            "height": sec.get("height") or 720,
            "visibility": visibility,
            "visuals": visuals,
            "filters": raw_filters,
            "drill_through_filters": drill_filters,
            "has_back_button": any(v.get("is_back_button") for v in visuals),
        })
    return {"pages": pages}


def _extract_slicer_mode(sv: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if (sv.get("visualType") or "").lower() != "slicer":
        return None
    objs = sv.get("objects") or {}
    data_list = objs.get("data") or []
    selection_list = objs.get("selection") or []
    mode = None
    single_select = None
    if data_list and isinstance(data_list[0], dict):
        mode = data_list[0].get("properties", {}).get("mode", {}).get("expr", {}).get("Literal", {}).get("Value")
    if selection_list and isinstance(selection_list[0], dict):
        single_select = selection_list[0].get("properties", {}).get("singleSelect", {}).get("expr", {}).get("Literal", {}).get("Value")
    return {"style": str(mode).strip("'\"") if mode else None, "single_select": single_select}


def _extract_report_layer(zf: zipfile.ZipFile, entries: List[str]) -> Dict[str, Any]:
    """Detect report format (PBIX_LEGACY_LAYOUT vs PBIR_FOLDER) and normalize pages/visuals."""
    lower_map = {e.lower(): e for e in entries}

    if "report/layout" in lower_map:
        raw = zf.read(lower_map["report/layout"])
        parsed = _decode_json_bytes(raw)
        if isinstance(parsed, dict):
            norm = _parse_legacy_layout(parsed)
            return {"report_format": "PBIX_LEGACY_LAYOUT", "status": "EXTRACTED", **norm}
        return {"report_format": "PBIX_LEGACY_LAYOUT", "status": "PARSE_FAILED", "pages": []}

    pbir_pages = [e for e in entries if e.lower().startswith("report/definition/pages/") and e.lower().endswith("page.json")]
    if pbir_pages:
        pages: List[Dict[str, Any]] = []
        for p_entry in sorted(pbir_pages):
            p_json = _decode_json_bytes(zf.read(p_entry)) or {}
            page_dir = posixpath.dirname(p_entry)
            visual_entries = [e for e in entries if e.lower().startswith(page_dir.lower() + "/visuals/") and e.lower().endswith("visual.json")]
            visuals = []
            for v_entry in sorted(visual_entries):
                v_json = _decode_json_bytes(zf.read(v_entry)) or {}
                v_obj = v_json.get("visual") or {}
                visuals.append({
                    "visual_id": v_json.get("name") or "",
                    "visual_type": v_obj.get("visualType") or "unknown",
                    "title": "",
                    "x": (v_json.get("position") or {}).get("x"),
                    "y": (v_json.get("position") or {}).get("y"),
                    "width": (v_json.get("position") or {}).get("width"),
                    "height": (v_json.get("position") or {}).get("height"),
                    "bound_fields": v_obj.get("query") or {},
                    "has_conditional_formatting": "rules" in json.dumps(v_obj).lower(),
                    "slicer_mode": None,
                })
            pages.append({
                "name": p_json.get("displayName") or p_json.get("name") or "",
                "width": p_json.get("width"),
                "height": p_json.get("height"),
                "visibility": "HIDDEN" if p_json.get("visibility") == "HiddenInViewMode" else "VISIBLE",
                "visuals": visuals,
                "filters": (p_json.get("filterConfig") or {}).get("filters") or [],
            })
        return {"report_format": "PBIR_FOLDER", "status": "EXTRACTED", "pages": pages}

    return {"report_format": "UNKNOWN", "status": "UNABLE_TO_VERIFY", "pages": []}


def _extract_datamashup_m(zf: zipfile.ZipFile, entries: List[str]) -> List[Dict[str, Any]]:
    """Scan DataMashup zip-inside-binary if present to recover raw M formulas."""
    lower_map = {e.lower(): e for e in entries}
    if "datamashup" not in lower_map:
        return []
    raw = zf.read(lower_map["datamashup"])
    idx = raw.find(b"PK\x03\x04")
    if idx < 0:
        return []
    import io
    m_scripts: List[Dict[str, Any]] = []
    inner_uncompressed = 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw[idx:]), "r") as inner:
            for info in inner.infolist():
                if info.file_size > 10 * 1024 * 1024:
                    continue
                if info.compress_size > 0 and (info.file_size / info.compress_size) > MAX_COMPRESSION_RATIO:
                    return []
                inner_uncompressed += info.file_size
                if inner_uncompressed > 50 * 1024 * 1024:
                    return []
                if info.filename.lower().endswith(".m"):
                    text = inner.read(info.filename).decode("utf-8", errors="replace")
                    m_scripts.append({"file": info.filename, "expression": text})
    except Exception:
        return []
    return m_scripts


def extract_pbix(
    file_path: str,
    submission_id: str = "sub_local",
    assignment_id: str = "unknown",
    source_namespace: str = "student_pbix",
    include_table_rows: bool = True,
    keep_full_rows: bool = False,
) -> Dict[str, Any]:
    """
    Extract and normalize semantic model, Power Query, data, and report evidence from a .pbix file.
    """
    check = validate_pbix_archive(file_path)
    if not check["valid"]:
        return {
            "submission_id": submission_id,
            "assignment_id": assignment_id,
            "source_namespace": source_namespace,
            "extraction_status": check["status"],
            "error": check["error"],
            "evidence_registry": [],
        }

    entries: List[str] = check["entries"]
    lower_entries = {e.lower() for e in entries}
    has_datamodel = "datamodel" in lower_entries or "datamodelschema" in lower_entries
    has_connections = "connections" in lower_entries

    report_evidence: Dict[str, Any] = {"report_format": "UNKNOWN", "status": "UNABLE_TO_VERIFY", "pages": []}
    mashup_m: List[Dict[str, Any]] = []
    desktop_version: Optional[str] = None

    with zipfile.ZipFile(file_path, "r") as zf:
        report_evidence = _extract_report_layer(zf, entries)
        mashup_m = _extract_datamashup_m(zf, entries)
        for ver_name in ("Version", "Metadata"):
            match = [e for e in entries if e.lower() == ver_name.lower()]
            if match:
                raw_v = zf.read(match[0])
                decoded = _decode_json_bytes(raw_v)
                if isinstance(decoded, dict):
                    desktop_version = decoded.get("Version") or decoded.get("version") or desktop_version
                else:
                    txt = raw_v.decode("utf-16-le", errors="ignore").strip("\x00 \r\n")
                    if txt and len(txt) < 64:
                        desktop_version = desktop_version or txt

    model_status = "EXTRACTED"
    storage_mode = "IMPORT"
    tables_meta: List[Dict[str, Any]] = []
    relationships: List[Dict[str, Any]] = []
    dax_measures: List[Dict[str, Any]] = []
    calculated_columns: List[Dict[str, Any]] = []
    power_query_m: List[Dict[str, Any]] = []
    rls_roles: List[Dict[str, Any]] = []
    table_data: Dict[str, Dict[str, Any]] = {}
    full_tables: Dict[str, List[Dict[str, Any]]] = {}

    if not has_datamodel and has_connections:
        storage_mode = "LIVE_CONNECTION"
        model_status = "MISSING_MODEL"
    elif has_datamodel:
        try:
            from pbixray import PBIXRay
            model = PBIXRay(file_path)
            raw_tables = getattr(model, "tables", None)
            table_names = list(raw_tables) if raw_tables is not None else []
            schema_records = _df_to_records(getattr(model, "schema", None), max_rows=None)
            rel_records = _df_to_records(getattr(model, "relationships", None), max_rows=None)
            meas_records = _df_to_records(getattr(model, "dax_measures", None), max_rows=None)
            calc_records = _df_to_records(getattr(model, "dax_columns", None), max_rows=None)
            pq_records = _df_to_records(getattr(model, "power_query", None), max_rows=None)
            rls_records = _df_to_records(getattr(model, "rls", None), max_rows=None)

            relationships = rel_records
            dax_measures = meas_records
            calculated_columns = calc_records
            power_query_m = pq_records
            rls_roles = rls_records

            for t_name in table_names:
                t_cols = [c for c in schema_records if c.get("TableName") == t_name]
                t_info: Dict[str, Any] = {
                    "table_name": t_name,
                    "columns": t_cols,
                    "row_count": None,
                    "is_date_table": bool(any(c.get("IsKey") and "date" in str(c.get("ColumnName") or "").lower() for c in t_cols) and any(str(c.get("DataCategory") or "") == "Time" for c in t_cols)),
                    "sample_rows": [],
                }
                if include_table_rows:
                    try:
                        tracemalloc.start()
                        df = model.get_table(t_name, strings_as_categorical=True)
                        cur_mem, peak_mem = tracemalloc.get_traced_memory()
                        tracemalloc.stop()
                        df_mem = int(df.memory_usage(deep=True).sum()) if df is not None else 0
                        t_info["row_count"] = int(len(df)) if df is not None else 0
                        t_info["peak_extract_bytes"] = max(int(peak_mem), df_mem)
                        t_info["sample_rows"] = _df_to_records(df, max_rows=MAX_SAMPLE_ROWS)
                        t_info["rows"] = _df_to_records(df, max_rows=5000)
                        if keep_full_rows:
                            if df is not None and len(df) > MAX_FULL_ROWS:
                                t_info["full_rows_truncated"] = True
                            else:
                                full_tables[t_name] = _df_to_records(df, max_rows=None)
                        t_info["null_counts"] = {str(k): int(v) for k, v in df.isna().sum().items()} if df is not None else {}
                        t_info["duplicate_rows"] = int(df.duplicated().sum()) if df is not None else 0
                        del df
                        gc.collect()
                    except Exception as table_err:
                        if tracemalloc.is_tracing():
                            tracemalloc.stop()
                        t_info["read_error"] = str(table_err)
                tables_meta.append(t_info)
                table_data[t_name] = t_info

            if tables_meta and all((t.get("row_count") or 0) == 0 for t in tables_meta) and power_query_m:
                storage_mode = "DIRECTQUERY_OR_EMPTY"
        except Exception as exc:
            model_status = "PARTIAL_OR_FAILED"
            tables_meta = []
            dax_measures = []
            power_query_m = []
            relationships = []
            rls_roles = []
            table_data = {"_error": str(exc)}
    else:
        model_status = "MISSING_MODEL"

    # Build Evidence Registry entries with explicit provenance
    evidence_registry: List[Dict[str, Any]] = []
    ev_seq = 1

    def add_ev(component_type: str, object_name: str, content: Any, status: str = "EXTRACTED") -> str:
        nonlocal ev_seq
        ev_id = f"EV_{source_namespace.upper()}_{component_type}_{ev_seq:03d}"
        ev_seq += 1
        evidence_registry.append({
            "evidence_id": ev_id,
            "submission_id": submission_id,
            "assignment_id": assignment_id,
            "source": source_namespace,
            "component_type": component_type,
            "object_name": object_name,
            "extracted_content": content,
            "extractor": "PBIXRay+ReportExtractor",
            "verification_status": status,
        })
        return ev_id

    for m in dax_measures:
        add_ev("DAX_MEASURE", str(m.get("Name") or m.get("MeasureName") or "unnamed"), m)
    for cc in calculated_columns:
        add_ev("CALCULATED_COLUMN", str(cc.get("ColumnName") or "unnamed"), cc)
    for pq in power_query_m:
        add_ev("POWER_QUERY_M", str(pq.get("TableName") or "query"), pq)
    for rel in relationships:
        add_ev("RELATIONSHIP", f"{rel.get('FromTableName')}[{rel.get('FromColumnName')}]->{rel.get('ToTableName')}[{rel.get('ToColumnName')}]", rel)
    for role in rls_roles:
        add_ev("RLS_ROLE", str(role.get("RoleName") or role.get("Name") or "role"), role)
    for page in report_evidence.get("pages", []):
        add_ev("REPORT_PAGE", str(page.get("name") or "page"), page)

    overall_status = "COMPLETE"
    if model_status != "EXTRACTED" and report_evidence.get("status") == "EXTRACTED":
        overall_status = "PARTIAL_EXTRACTION"
    elif model_status != "EXTRACTED" and report_evidence.get("status") != "EXTRACTED":
        overall_status = "EXTRACTION_FAILED"

    return {
        "submission_id": submission_id,
        "assignment_id": assignment_id,
        "source_namespace": source_namespace,
        "desktop_version": desktop_version,
        "report_format": report_evidence.get("report_format"),
        "storage_mode": storage_mode,
        "extraction_status": overall_status,
        "model_status": model_status,
        "data_evidence": {"tables": tables_meta},
        "power_query_evidence": {"queries": power_query_m, "datamashup_m": mashup_m},
        "model_evidence": {
            "relationships": relationships,
            "calculated_columns": calculated_columns,
            "rls_roles": rls_roles,
        },
        "dax_evidence": {"measures": dax_measures},
        "report_evidence": report_evidence,
        "evidence_registry": evidence_registry,
        **({"_full_tables": full_tables} if keep_full_rows else {}),
    }
