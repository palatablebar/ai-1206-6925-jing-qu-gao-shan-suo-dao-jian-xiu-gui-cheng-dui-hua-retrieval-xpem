"""Standard-library HTTP JSON API server for cableway maintenance SOP RAG."""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from cableway_ops_rag.license_acl_pruner.contracts import TechnicianCredential
from cableway_ops_rag.rag_service import CablewayOpsRagEngine
from cableway_ops_rag.ropeway_edition_vault.contracts import (
    EditionPublishRejectedError,
    StaleRevisionError,
)

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Service and active SOP edition health"},
    {"method": "GET", "path": "/routes", "summary": "Available JSON API endpoints"},
    {"method": "POST", "path": "/api/lexer/normalize", "summary": "Multi-turn query normalization with offsets"},
    {"method": "POST", "path": "/api/acl/prune", "summary": "Pre-retrieval technician certificate ACL pruning"},
    {"method": "POST", "path": "/api/revisions/resolve", "summary": "Revision chain SCC DAG resolution"},
    {"method": "POST", "path": "/api/rag/ask", "summary": "Full grounded maintenance checklist query"},
    {"method": "POST", "path": "/api/editions/publish", "summary": "Optimistic-lock SOP edition publish"},
    {"method": "POST", "path": "/api/editions/revoke-clause", "summary": "Online clause withdrawal with instant cache invalidation"},
    {"method": "POST", "path": "/api/editions/rollback", "summary": "Safety rollback to previous SOP edition"},
    {"method": "GET", "path": "/api/editions/queryable-receipt", "summary": "Receipt of clauses still queryable after edition change"},
    {"method": "GET", "path": "/api/ledger/entries", "summary": "Inspect SHA-256 hash-chained ledger entries"},
    {"method": "POST", "path": "/api/ledger/export", "summary": "Atomic JSON ledger snapshot export"},
    {"method": "POST", "path": "/api/eval/run", "summary": "Run offline RAG evaluation suite"},
)


def _credential_from_dict(raw: dict[str, Any]) -> TechnicianCredential:
    return TechnicianCredential(
        tech_id=str(raw["tech_id"]),
        name=str(raw.get("name", raw["tech_id"])),
        cert_no=str(raw.get("cert_no", "CERT-DEFAULT")),
        role_level=str(raw["role_level"]),
        endorsed_stations=tuple(str(s) for s in raw.get("endorsed_stations", ())),
        endorsed_subsystems=tuple(str(s) for s in raw.get("endorsed_subsystems", ())),
        valid_from=str(raw["valid_from"]),
        valid_until=str(raw["valid_until"]),
        suspended=bool(raw.get("suspended", False)),
    )


def _mutation_receipt_dict(receipt: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "operation": receipt.operation,
        "edition_id": receipt.edition_id,
        "version": receipt.version,
        "previous_version": receipt.previous_version,
        "config_hash": receipt.config_hash,
        "targets_cleared": receipt.broadcast.targets_cleared,
    }
    if receipt.queryable_receipt is not None:
        payload["queryable_receipt"] = receipt.queryable_receipt.to_dict()
    return payload


class CablewayRequestHandler(BaseHTTPRequestHandler):
    """HTTP JSON handler dispatching requests to CablewayOpsRagEngine."""

    engine: CablewayOpsRagEngine

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = int(self.headers.get("Content-Length", "0"))
        if raw_len <= 0:
            return {}
        data = self.rfile.read(raw_len)
        parsed = json.loads(data.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send_json(HTTPStatus.OK, self.engine.health_summary())
            return
        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": list(ROUTE_CATALOG)})
            return
        if path == "/api/ledger/entries":
            entries = [e.to_dict() for e in self.engine.ledger.list_entries(limit=200)]
            verify = self.engine.ledger.verify_chain()
            self._send_json(
                HTTPStatus.OK,
                {
                    "chain_valid": verify.valid,
                    "checked_count": verify.checked_count,
                    "head_hash": verify.head_hash,
                    "entries": entries,
                },
            )
            return
        if path == "/api/editions/queryable-receipt":
            receipt = self.engine.vault.current_queryable_receipt()
            self._send_json(HTTPStatus.OK, receipt.to_dict())
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
            if path == "/api/lexer/normalize":
                lexed = self.engine.lexer.lex_query(
                    str(body.get("query", "")),
                    turns=body.get("turns", []),
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "raw_query": lexed.raw_query,
                        "normalized_query": lexed.normalized_query,
                        "resolved_query": lexed.resolved_query,
                        "stripped_zero_width_count": lexed.stripped_zero_width_count,
                        "domain_terms": list(lexed.domain_terms),
                        "part_codes": list(lexed.part_codes),
                        "tokens": [t.to_dict() for t in lexed.tokens],
                    },
                )
                return

            if path == "/api/acl/prune":
                active = self.engine.vault.get_active_edition()
                cred = _credential_from_dict(body["credential"])
                res = self.engine.acl_pruner.prune_clauses(
                    clauses=body.get("clauses", active.clauses),
                    credential=cred,
                    station_id=str(body.get("station_id", "SUMMIT_ST")),
                    query_time_utc=str(body["query_time_utc"]),
                    edition_id=active.edition_id,
                    config_hash=active.config_hash,
                    policy_windows=body.get(
                        "policy_windows",
                        active.policy.get("acl_policy_windows", []),
                    ),
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "credential_valid": res.credential_valid,
                        "credential_status_code": res.credential_status_code,
                        "eligible_clause_ids": list(res.eligible_clause_ids),
                        "denied_decisions": [
                            {"clause_id": d.clause_id, "reason_code": d.reason_code}
                            for d in res.denied_decisions
                        ],
                        "window_overlaps": [
                            {
                                "subsystem": w.subsystem,
                                "window_a": w.window_a,
                                "window_b": w.window_b,
                                "reason_code": w.reason_code,
                            }
                            for w in res.window_overlaps
                        ],
                    },
                )
                return

            if path == "/api/revisions/resolve":
                active = self.engine.vault.get_active_edition()
                res = self.engine.rev_resolver.resolve_revisions(
                    clauses=body.get("clauses", active.clauses),
                    edition_id=active.edition_id,
                    config_hash=active.config_hash,
                    strict_cycles=bool(body.get("strict_cycles", False)),
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "is_dag_clean": res.is_dag_clean,
                        "active_clause_ids": list(res.active_clause_ids),
                        "topological_order": list(res.topological_order),
                        "blocked_clauses": [
                            {"clause_id": b.clause_id, "status": b.status, "reason_code": b.reason_code}
                            for b in res.blocked_clauses
                        ],
                        "cycle_diagnostics": [
                            {
                                "scc_members": list(c.scc_members),
                                "cycle_path": list(c.cycle_path),
                                "broken_edge": list(c.broken_edge),
                            }
                            for c in res.cycle_diagnostics
                        ],
                    },
                )
                return

            if path == "/api/rag/ask":
                cred = _credential_from_dict(body["credential"])
                res = self.engine.ask(
                    query=str(body.get("query", "")),
                    credential=cred,
                    station_id=str(body.get("station_id", "SUMMIT_ST")),
                    query_time_utc=body.get("query_time_utc"),
                    turns=body.get("turns", []),
                    condition=body.get("condition"),
                    top_k=int(body.get("top_k", 5)),
                    record_ledger=bool(body.get("record_ledger", True)),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/editions/publish":
                active = self.engine.vault.get_active_edition()
                receipt = self.engine.vault.publish_edition(
                    edition_id=str(body["edition_id"]),
                    expected_version=int(body["expected_version"]),
                    clauses=body.get("clauses", active.clauses),
                    policy=body.get("policy", active.policy),
                    issued_by=str(body.get("issued_by", "api_operator")),
                    note=str(body.get("note", "")),
                )
                self._send_json(HTTPStatus.OK, _mutation_receipt_dict(receipt))
                return

            if path == "/api/editions/revoke-clause":
                receipt = self.engine.vault.revoke_clause(
                    clause_id=str(body["clause_id"]),
                    expected_version=int(body["expected_version"]),
                    new_edition_id=str(body["new_edition_id"]),
                    issued_by=str(body.get("issued_by", "api_operator")),
                    note=str(body.get("note", "Revoked clause")),
                )
                self._send_json(HTTPStatus.OK, _mutation_receipt_dict(receipt))
                return

            if path == "/api/editions/rollback":
                receipt = self.engine.vault.rollback_to_edition(
                    target_edition_id=str(body["target_edition_id"]),
                    expected_version=int(body["expected_version"]),
                    issued_by=str(body.get("issued_by", "api_operator")),
                    note=str(body.get("note", "API rollback")),
                )
                self._send_json(HTTPStatus.OK, _mutation_receipt_dict(receipt))
                return

            if path == "/api/ledger/export":
                target = body.get("target_path") or str(self.engine.ledger_export_path)
                receipt = self.engine.ledger.export_snapshot(target)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "target_path": receipt.target_path,
                        "entry_count": receipt.entry_count,
                        "head_hash": receipt.head_hash,
                        "chain_valid": receipt.chain_valid,
                        "bytes_written": receipt.bytes_written,
                    },
                )
                return

            if path == "/api/eval/run":
                techs = {
                    str(item["tech_id"]): _credential_from_dict(item)
                    for item in body.get("technicians", [])
                }
                report = self.engine.evaluate_cases(
                    cases=body.get("cases", []),
                    technicians_by_id=techs,
                    station_id=str(body.get("station_id", "SUMMIT_ST")),
                    query_time_utc=str(body.get("query_time_utc", "2026-06-15T08:00:00Z")),
                )
                self._send_json(HTTPStatus.OK, report.to_dict())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})
        except StaleRevisionError as err:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "STALE_VERSION_CONFLICT",
                    "message": str(err),
                    "expected_version": err.expected_version,
                    "actual_version": err.actual_version,
                },
            )
        except EditionPublishRejectedError as err:
            self._send_json(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                {
                    "error": "EDITION_PUBLISH_REJECTED",
                    "reason_code": err.reason_code,
                    "message": str(err),
                    "cycles": [list(path) for path in err.cycles],
                    "window_overlaps": [dict(item) for item in err.window_overlaps],
                    "retained_edition_id": err.retained_edition_id,
                    "retained_version": err.retained_version,
                },
            )
        except (KeyError, ValueError) as err:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_REQUEST", "message": str(err)})


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    engine: CablewayOpsRagEngine | None = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound to the given CablewayOpsRagEngine."""
    active_engine = engine or CablewayOpsRagEngine()

    class BoundHandler(CablewayRequestHandler):
        engine = active_engine

    return ThreadingHTTPServer((host, int(port)), BoundHandler)
