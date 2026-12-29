"""Small dependency-free, read-only localhost API for valuation reports."""

from __future__ import annotations

import json
from pathlib import Path
from .funds.service import query as query_funds
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlparse

from .storage import SQLiteStore


class IndexQueryService:
    def __init__(self, database_path: str, fund_root=None):
        self.store = SQLiteStore(database_path, read_only=True)
        data_dir = next((p for p in Path(database_path).resolve().parents if p.name == 'data'), None)
        inferred = data_dir.parent / 'reports/index_valuation/funds' if data_dir else Path(database_path).resolve().parent / 'funds'
        self.fund_root = Path(fund_root) if fund_root else inferred

    def daily_reports(self, report_date: Optional[str] = None, market: Optional[str] = None, known_at: Optional[str] = None) -> list:
        snapshots = self.store.load_report_snapshots(report_date, market, known_at)
        latest_by_market = {}
        for report in snapshots:
            key = report.get("metadata", {}).get("market")
            if key and key not in latest_by_market:
                latest_by_market[key] = report
        return [latest_by_market[key] for key in sorted(latest_by_market)]

    def sector_snapshot(self, index_id: str, report_date: Optional[str] = None, known_at: Optional[str] = None) -> Optional[dict]:
        for report in self.store.load_report_snapshots(report_date, known_at=known_at):
            for item in report.get("sectors", []):
                if item.get("index_id") == index_id:
                    return {
                        "metadata": report.get("metadata", {}),
                        "sector": item,
                    }
        return None

    def rankings(self, report_date: Optional[str] = None, market: Optional[str] = None, known_at: Optional[str] = None) -> list:
        rows = []
        for report in self.daily_reports(report_date, market, known_at):
            metadata = report.get("metadata", {})
            for item in report.get("sectors", []):
                rows.append(
                    {
                        "index_id": item.get("index_id"),
                        "name": item.get("sector"),
                        "market": item.get("market"),
                        "trade_date": item.get("trade_date"),
                        "valuation_score": item.get("valuation", {}).get("valuation_score"),
                        "erp": item.get("valuation", {}).get("erp"),
                        "drawdown_from_ath": item.get("position", {}).get("drawdown_from_ath"),
                        "pit_quality": item.get("data_vintage", {}).get("pit_quality"),
                        "quality_status": item.get("quality_status"),
                        "feature_version": metadata.get("feature_version"),
                        "model_version": metadata.get("model_version"),
                    }
                )
        return sorted(
            rows,
            key=lambda row: (
                row["valuation_score"] is None,
                row["valuation_score"] if row["valuation_score"] is not None else 0,
            ),
        )

    def quality_issues(self, report_date: Optional[str] = None, market: Optional[str] = None, known_at: Optional[str] = None) -> list:
        issues = []
        for report in self.daily_reports(report_date, market, known_at):
            for item in report.get("sectors", []):
                shadow = item.get("model_diagnostics", {}).get("live_shadow_validation", {})
                calibration = item.get("model_diagnostics", {}).get("live_prediction_calibration", {})
                reasons = []
                if item.get("quality_status") != "ok":
                    reasons.append("data_quality_%s" % item.get("quality_status", "unknown"))
                reasons.extend(shadow.get("failed_gates", []))
                if calibration.get("status") not in {"validated"}:
                    reasons.append("live_calibration_%s" % calibration.get("status", "unknown"))
                if reasons:
                    issues.append(
                        {
                            "index_id": item.get("index_id"),
                            "market": item.get("market"),
                            "trade_date": item.get("trade_date"),
                            "issues": sorted(set(reasons)),
                        }
                    )
        return issues


def _json(handler: BaseHTTPRequestHandler, status: int, payload: object) -> None:
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def make_handler(service: IndexQueryService):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            report_date = query.get("date", [None])[0] or query.get("as_of", [None])[0]
            known_at = query.get("known_at", [None])[0]
            market = query.get("market", [None])[0]
            fund_path = parsed.path.removeprefix('/v1') if hasattr(str, 'removeprefix') else parsed.path
            parts = fund_path.strip('/').split('/')
            if fund_path == '/funds' or (len(parts) == 3 and (parts[0], parts[2]) in {('indices', 'funds'), ('funds', 'purchase-options')}):
                try:
                    payload = query_funds(service.fund_root, query=query.get('query', [''])[0],
                        index_id=parts[1] if parts[0] == 'indices' else None,
                        code=parts[1] if len(parts) == 3 and parts[0] == 'funds' else None,
                        channel=query.get('channel', [None])[0], known_at=known_at,
                        amount=query.get('amount', [None])[0], holding_days=query.get('holding_days', [180])[0])
                    _json(self, 200, payload)
                except ValueError as exc:
                    _json(self, 400, {'error': str(exc)})
                return
            if parsed.path == "/health":
                _json(self, 200, {"status": "ok", "mode": "read_only"})
                return
            try:
                if parsed.path == "/v1/reports/daily":
                    _json(self, 200, {"reports": service.daily_reports(report_date, market, known_at)})
                    return
                if parsed.path == "/v1/sectors/rankings":
                    _json(self, 200, {"rankings": service.rankings(report_date, market, known_at)})
                    return
                if parsed.path == "/v1/quality/issues":
                    _json(self, 200, {"issues": service.quality_issues(report_date, market, known_at)})
                    return
                prefix = "/v1/sectors/"
                suffix = "/snapshot"
                if parsed.path.startswith(prefix) and parsed.path.endswith(suffix):
                    index_id = parsed.path[len(prefix) : -len(suffix)]
                    result = service.sector_snapshot(index_id, report_date, known_at)
                    _json(self, 200 if result else 404, result or {"error": "not_found"})
                    return
            except ValueError as exc:
                _json(self, 400, {"error": "invalid_parameter", "detail": str(exc)})
                return
            _json(self, 404, {"error": "not_found"})

        def log_message(self, format, *args):
            return

    return Handler


def serve(database_path: str, host: str = "127.0.0.1", port: int = 8765, fund_root=None) -> None:
    server = ThreadingHTTPServer((host, port), make_handler(IndexQueryService(database_path, fund_root)))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
