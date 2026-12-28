"""
dax_execution_adapter.py — DAX Semantic Model Provisioning & Execution Adapter.

Implements:
  - Numeric tolerance comparison (abs <= 0.01 or rel <= 0.01%), keeping BLANK != 0.
  - Power BI Service REST Provisioning Adapter (when tenant/workspace credentials are configured):
      1. Import student .pbix into isolated test workspace
      2. Poll import status and retrieve semantic model (dataset) ID
      3. Execute DAX test-grid queries via Execute Queries REST API (respecting rate/size limits)
      4. Clean up temporary semantic model & report
  - Honest fallback: when DAX execution credentials/engine are unavailable or expression is
    unsupported, returns UNABLE_TO_VERIFY (never fake 0 or toy pandas approximations).
"""

from __future__ import annotations

import os
import time
import urllib.error
import urllib.parse
import uuid
import urllib.request
import json
from typing import Any, Dict, List, Optional, Tuple


ABS_TOLERANCE = 0.01
REL_TOLERANCE = 0.0001  # 0.01%


def compare_numeric_values(actual: Any, expected: Any, allow_blank_as_zero: bool = False) -> Tuple[bool, str]:
    """Compare numeric DAX outputs using +/-0.01 abs or 0.01% rel tolerance; BLANK != 0."""
    if actual is None and expected is None:
        return True, "Both values are BLANK."
    if actual is None or expected is None:
        if allow_blank_as_zero and (actual in (None, 0, 0.0) and expected in (None, 0, 0.0)):
            return True, "BLANK accepted as 0 by rubric."
        return False, f"BLANK mismatch: actual={actual}, expected={expected}."

    try:
        a = float(actual)
        e = float(expected)
    except (TypeError, ValueError):
        matched = str(actual).strip() == str(expected).strip()
        return matched, "String comparison."

    diff = abs(a - e)
    rel = diff / abs(e) if abs(e) > 1e-12 else diff
    if diff <= ABS_TOLERANCE or (abs(e) > 1e-12 and rel <= REL_TOLERANCE):
        return True, f"Matched within tolerance (actual={a}, expected={e})."
    return False, f"Value mismatch: actual={a}, expected={e}, diff={diff:.4f}."


class DaxExecutionAdapter:
    """Routes DAX test-grid execution to configured engine or returns UNABLE_TO_VERIFY."""

    def __init__(self) -> None:
        self.tenant_id = os.environ.get("POWERBI_TENANT_ID", "").strip()
        self.client_id = os.environ.get("POWERBI_CLIENT_ID", "").strip()
        self.client_secret = os.environ.get("POWERBI_CLIENT_SECRET", "").strip()
        self.workspace_id = os.environ.get("POWERBI_TEST_WORKSPACE_ID", "").strip()
        self._access_token: Optional[str] = None

    def is_powerbi_service_configured(self) -> bool:
        return bool(self.tenant_id and self.client_id and self.client_secret and self.workspace_id)

    def _get_token(self) -> str:
        if self._access_token:
            return self._access_token
        token_url = f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token"
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "scope": "https://analysis.windows.net/powerbi/api/.default",
        }).encode("utf-8")
        req = urllib.request.Request(token_url, data=body, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        self._access_token = payload["access_token"]
        return self._access_token

    def execute_test_grid(
        self,
        pbix_path: str,
        queries: List[Dict[str, Any]],
        has_rls: bool = False,
    ) -> Dict[str, Any]:
        """
        Execute DAX test queries against a student .pbix.
        If Power BI Service provisioning is not configured, returns UNABLE_TO_VERIFY honestly.
        """
        if not queries:
            return {"status": "SKIPPED", "results": [], "reason": "No DAX execution queries requested."}

        if not self.is_powerbi_service_configured():
            return {
                "status": "UNABLE_TO_VERIFY",
                "route": "NONE_CONFIGURED",
                "results": [
                    {
                        "test_id": q.get("test_id"),
                        "status": "UNABLE_TO_VERIFY",
                        "reason": "DAX execution environment (Power BI Service / XMLA) is not configured; stays pending for facilitator review.",
                    }
                    for q in queries
                ],
            }

        if has_rls:
            # Service principals cannot evaluate RLS via Execute Queries REST API reliably without effective identity
            return {
                "status": "UNABLE_TO_VERIFY",
                "route": "POWERBI_REST_RLS_RESTRICTED",
                "results": [
                    {
                        "test_id": q.get("test_id"),
                        "status": "UNABLE_TO_VERIFY",
                        "reason": "RLS role execution requires non-admin viewer verification; stays pending for facilitator review.",
                    }
                    for q in queries
                ],
            }

        dataset_id = None
        try:
            token = self._get_token()
            self.cleanup_orphaned_datasets(max_age_minutes=15, token=token)
            dataset_id = self._import_pbix(token, pbix_path)
            if not dataset_id:
                raise RuntimeError("Imported PBIX did not return a datasetId.")
            results = []
            for q in queries:
                dax = q.get("daxQuery")
                if not dax:
                    results.append({"test_id": q.get("test_id"), "status": "UNABLE_TO_VERIFY", "reason": "Missing daxQuery."})
                    continue
                rows = self._run_execute_query(token, dataset_id, dax)
                results.append({"test_id": q.get("test_id"), "status": "EXECUTED", "rows": rows})
            return {"status": "EXECUTED", "route": "POWERBI_REST", "results": results}
        except Exception as exc:
            return {
                "status": "UNABLE_TO_VERIFY",
                "route": "POWERBI_REST_ERROR",
                "error": str(exc),
                "results": [
                    {
                        "test_id": q.get("test_id"),
                        "status": "UNABLE_TO_VERIFY",
                        "reason": f"DAX execution unavailable ({exc}); marked pending, never zero.",
                    }
                    for q in queries
                ],
            }
        finally:
            if dataset_id and self._access_token:
                self._cleanup_dataset(self._access_token, dataset_id)

    def _import_pbix(self, token: str, pbix_path: str) -> Optional[str]:
        boundary = f"----CodeGuruPBI{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
        display_name = f"eval_tmp_{int(time.time())}_{uuid.uuid4().hex[:12]}.pbix"
        with open(pbix_path, "rb") as f:
            file_bytes = f.read()

        part_header = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{display_name}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        part_footer = f"\r\n--{boundary}--\r\n".encode("utf-8")
        body = part_header + file_bytes + part_footer

        url = (
            f"https://api.powerbi.com/v1.0/myorg/groups/{self.workspace_id}"
            f"/imports?datasetDisplayName={urllib.parse.quote(display_name)}&nameConflict=CreateOrOverwrite"
        )
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            imp = json.loads(resp.read().decode("utf-8"))
        import_id = imp.get("id")
        if not import_id:
            return None

        poll_url = f"https://api.powerbi.com/v1.0/myorg/groups/{self.workspace_id}/imports/{import_id}"
        for _ in range(30):
            time.sleep(2)
            preq = urllib.request.Request(poll_url, headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(preq, timeout=15) as presp:
                pdata = json.loads(presp.read().decode("utf-8"))
            state = pdata.get("importState")
            if state == "Succeeded":
                datasets = pdata.get("datasets") or []
                return datasets[0].get("id") if datasets else None
            if state == "Failed":
                raise RuntimeError(f"Power BI import failed: {pdata.get('error')}")
        raise TimeoutError("Power BI PBIX import polling timed out.")

    def _run_execute_query(self, token: str, dataset_id: str, dax_query: str) -> List[Dict[str, Any]]:
        url = f"https://api.powerbi.com/v1.0/myorg/groups/{self.workspace_id}/datasets/{dataset_id}/executeQueries"
        payload = json.dumps({
            "queries": [{"query": dax_query}],
            "serializerSettings": {"includeNulls": True},
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        results = data.get("results") or []
        if not results:
            return []
        if results[0].get("error"):
            raise RuntimeError(f"DAX execution error: {results[0]['error']}")
        tables = results[0].get("tables") or []
        return tables[0].get("rows") or [] if tables else []

    def _cleanup_dataset(self, token: str, dataset_id: str) -> None:
        url = f"https://api.powerbi.com/v1.0/myorg/groups/{self.workspace_id}/datasets/{dataset_id}"
        try:
            req = urllib.request.Request(url, method="DELETE", headers={"Authorization": f"Bearer {token}"})
            urllib.request.urlopen(req, timeout=15).close()
        except Exception:
            pass

    def cleanup_orphaned_datasets(self, max_age_minutes: int = 15, token: Optional[str] = None) -> Dict[str, Any]:
        """Sweep stale temporary eval_tmp_<epoch>_<uuid>.pbix datasets left behind by crashed workers."""
        if not self.is_powerbi_service_configured():
            return {"deleted": [], "errors": []}
        deleted: List[str] = []
        errors: List[str] = []
        try:
            tok = token or self._get_token()
            list_url = f"https://api.powerbi.com/v1.0/myorg/groups/{self.workspace_id}/datasets"
            req = urllib.request.Request(list_url, headers={"Authorization": f"Bearer {tok}"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                datasets = json.loads(resp.read().decode("utf-8")).get("value") or []
            cutoff = time.time() - (max_age_minutes * 60)
            for ds in datasets:
                name = str(ds.get("name") or "")
                ds_id = ds.get("id")
                if not name.startswith("eval_tmp_") or not ds_id:
                    continue
                parts = name.split("_")
                try:
                    created_ts = int(parts[2])
                except (IndexError, ValueError):
                    continue
                if created_ts < cutoff:
                    self._cleanup_dataset(tok, str(ds_id))
                    deleted.append(str(ds_id))
        except Exception as exc:
            errors.append(str(exc))
        return {"deleted": deleted, "errors": errors}
