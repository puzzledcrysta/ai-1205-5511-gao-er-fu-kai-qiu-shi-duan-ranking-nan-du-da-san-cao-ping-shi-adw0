from __future__ import annotations

import argparse
import json
import os
import tempfile
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from golf_tee_rank import GolfTeeCoordinator, locate_defaults_json
from golf_tee_rank.booking_confirmation.contracts import (
    BookingConfirmationFault,
    SlotOversellFault,
)
from golf_tee_rank.core.tee_sqlite_vault import CorruptTeeSlotFault, VersionConflictFault


EndpointFunc = Callable[["GolfApiRouter", dict[str, list[str]], dict[str, Any]], tuple[int, dict[str, Any]]]


class GolfApiRouter:
    """Decorator-populated stdlib HTTP endpoint router for golf tee ranking."""

    _registry: dict[tuple[str, str], EndpointFunc] = {}

    def __init__(self, coordinator: GolfTeeCoordinator) -> None:
        self.coordinator = coordinator

    @classmethod
    def register_endpoint(cls, http_method: str, url_path: str) -> Callable[[EndpointFunc], EndpointFunc]:
        def decorator(func: EndpointFunc) -> EndpointFunc:
            cls._registry[(http_method.upper(), url_path)] = func
            return func
        return decorator

    def list_routes(self) -> list[dict[str, str]]:
        return [{"method": m, "path": p} for m, p in sorted(self._registry.keys())]

    def invoke(self, http_method: str, url_path: str, query: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        fn = self._registry.get((http_method.upper(), url_path))
        if fn is None:
            return HTTPStatus.NOT_FOUND, {"error": "unknown_endpoint", "path": url_path}
        return fn(self, query, body)


@GolfApiRouter.register_endpoint("GET", "/healthz")
def ep_healthz(router: GolfApiRouter, _q: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return HTTPStatus.OK, {
        "status": "healthy",
        "service": "golf_tee_rank",
        "wal_mode": router.coordinator.vault.query_journal_mode(),
    }


@GolfApiRouter.register_endpoint("GET", "/routes")
def ep_routes(router: GolfApiRouter, _q: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return HTTPStatus.OK, {"routes": router.list_routes()}


@GolfApiRouter.register_endpoint("POST", "/api/v1/tees/rerank")
def ep_rerank_tees(router: GolfApiRouter, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    course_id = str(body.get("course_id", "pebble_ridge_links"))
    return HTTPStatus.OK, router.coordinator.rerank_tee_sheet(body, course_id=course_id)


@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/calibrate")
def ep_calibrate(router: GolfApiRouter, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    obs = list(body.get("observations", []))
    summary = router.coordinator.utility_scorer.calibrate_booking_logits(obs)
    return HTTPStatus.OK, {"calibration_summary": asdict(summary)}


@GolfApiRouter.register_endpoint("GET", "/api/v1/course/epoch")
def ep_active_epoch(router: GolfApiRouter, query: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    cid = query.get("course_id", ["pebble_ridge_links"])[0]
    spec = router.coordinator.versioner.active_epoch(cid)
    return HTTPStatus.OK, {"config_hash": spec.config_hash, **spec.serialize()}


@GolfApiRouter.register_endpoint("POST", "/api/v1/course/epoch/rollout")
def ep_rollout_epoch(router: GolfApiRouter, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    cid = str(body.get("course_id", "pebble_ridge_links"))
    expected = int(body["expected_epoch"])
    patch = dict(body.get("patch", {}))
    author = str(body.get("author_tag", "http_rollout"))
    spec = router.coordinator.versioner.rollout_epoch(cid, patch, expected_epoch=expected, author_tag=author)
    return HTTPStatus.OK, {"config_hash": spec.config_hash, **spec.serialize()}


@GolfApiRouter.register_endpoint("POST", "/api/v1/course/epoch/revert")
def ep_revert_epoch(router: GolfApiRouter, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    cid = str(body.get("course_id", "pebble_ridge_links"))
    target = int(body["target_epoch"])
    expected_active = int(body["expected_active_epoch"])
    spec = router.coordinator.versioner.revert_epoch(cid, target_epoch=target, expected_active_epoch=expected_active)
    return HTTPStatus.OK, {"config_hash": spec.config_hash, **spec.serialize()}


@GolfApiRouter.register_endpoint("GET", "/api/v1/course/epochs")
def ep_epoch_history(router: GolfApiRouter, query: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    cid = query.get("course_id", ["pebble_ridge_links"])[0]
    rows = [asdict(item) for item in router.coordinator.versioner.epoch_history(cid)]
    return HTTPStatus.OK, {"course_id": cid, "epochs": rows}


@GolfApiRouter.register_endpoint("GET", "/api/v1/ledger/entries")
def ep_ledger_entries(router: GolfApiRouter, query: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    limit = int(query.get("limit", ["20"])[0])
    rows = [asdict(item) for item in router.coordinator.ledger.recent_entries(limit=limit)]
    return HTTPStatus.OK, {"entries": rows}


# ---------------------------------------------------------------------------
# 订场确认 / 四人组留位裁定 / 霜冻中断账本（booking_confirmation 子系统）
# ---------------------------------------------------------------------------


def _booking_ok(payload: dict[str, Any], envelope_key: str, envelope: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return HTTPStatus.OK, {"ok": True, envelope_key: envelope, **payload}


@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/confirm")
@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/confirmation")
@GolfApiRouter.register_endpoint("POST", "/api/v1/bookings/confirm")
@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/confirmation")
def ep_booking_confirm(router: GolfApiRouter, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    receipt = router.coordinator.booking.confirm_booking(body)
    return _booking_ok(receipt.to_dict(), "confirmation", receipt.to_dict())


@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/group-hold")
@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/group_hold")
@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/group/hold")
@GolfApiRouter.register_endpoint("POST", "/api/v1/group-hold/arbitrate")
def ep_group_hold(router: GolfApiRouter, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    result = router.coordinator.booking.adjudicate_group_hold(body)
    payload = result.to_dict()
    return _booking_ok(payload, "group_hold", payload)


@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/hold/release")
@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/group-hold/release")
def ep_group_hold_release(router: GolfApiRouter, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    record = router.coordinator.booking.release_group_hold(
        str(body.get("hold_id") or ""),
        idempotency_key=str(body.get("idempotency_key") or body.get("hold_id") or ""),
        course_id=str(body.get("course_id") or "pebble_ridge_links"),
        group_id=str(body.get("group_id") or ""),
        tee_id=str(body.get("tee_id") or ""),
    )
    if record is None:
        return HTTPStatus.NOT_FOUND, {"error": "active_hold_not_found", "detail": "no matching active group hold"}
    return HTTPStatus.OK, {"ok": True, "hold": record.to_dict(), **record.to_dict()}


@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/hold/convert")
@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/group-hold/convert")
def ep_group_hold_convert(router: GolfApiRouter, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    receipt = router.coordinator.booking.convert_group_hold(
        str(body.get("hold_id") or ""),
        booking_id=str(body.get("booking_id") or ""),
        party_size=int(body["party_size"]) if body.get("party_size") is not None else None,
        customer_ref=str(body.get("customer_ref") or ""),
        now_ts=int(body["now_ts"]) if body.get("now_ts") is not None else None,
    )
    return _booking_ok(receipt.to_dict(), "confirmation", receipt.to_dict())


@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/frost-disruption")
@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/frost")
@GolfApiRouter.register_endpoint("POST", "/api/v1/disruption/frost")
@GolfApiRouter.register_endpoint("POST", "/api/v1/booking/frost-disrupt")
def ep_frost_disruption(router: GolfApiRouter, _q: dict[str, list[str]], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    result = router.coordinator.booking.disrupt_frost(body)
    payload = result.to_dict()
    return _booking_ok(payload, "disruption", payload)


@GolfApiRouter.register_endpoint("GET", "/api/v1/booking/ledger")
@GolfApiRouter.register_endpoint("GET", "/api/v1/booking/entries")
def ep_booking_ledger(router: GolfApiRouter, query: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    limit = int(query.get("limit", ["50"])[0])
    events = [e.to_dict() for e in router.coordinator.booking.ledger_events(limit=limit)]
    return HTTPStatus.OK, {"events": events, "entries": events, "ledger": events}


@GolfApiRouter.register_endpoint("GET", "/api/v1/booking/trail")
def ep_booking_trail(router: GolfApiRouter, query: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    booking_id = query.get("booking_id", [""])[0]
    if not booking_id:
        return HTTPStatus.BAD_REQUEST, {"error": "bad_request", "detail": "booking_id query param is required"}
    trail = [e.to_dict() for e in router.coordinator.booking.booking_trail(booking_id)]
    return HTTPStatus.OK, {"booking_id": booking_id, "trail": trail, "events": trail}


@GolfApiRouter.register_endpoint("GET", "/api/v1/booking/disruption")
def ep_booking_disruption(router: GolfApiRouter, query: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    event_id = query.get("frost_event_id", query.get("event_id", [""]))[0]
    if not event_id:
        return HTTPStatus.BAD_REQUEST, {"error": "bad_request", "detail": "frost_event_id query param is required"}
    result = router.coordinator.booking.get_frost_disruption(event_id)
    if result is None:
        return HTTPStatus.NOT_FOUND, {"error": "frost_disruption_not_found", "frost_event_id": event_id}
    payload = result.to_dict()
    return HTTPStatus.OK, {"ok": True, "disruption": payload, **payload}


@GolfApiRouter.register_endpoint("GET", "/api/v1/booking/inventory")
def ep_booking_inventory(router: GolfApiRouter, query: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    course_id = query.get("course_id", ["pebble_ridge_links"])[0]
    inventory = [item.to_dict() for item in router.coordinator.booking.inventory_snapshot(course_id)]
    return HTTPStatus.OK, {"course_id": course_id, "inventory": inventory, "slots": inventory}


@GolfApiRouter.register_endpoint("GET", "/api/v1/booking/records")
def ep_booking_records(router: GolfApiRouter, query: dict[str, list[str]], _b: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    course_id = query.get("course_id", ["pebble_ridge_links"])[0]
    status = query.get("status", [""])[0] or None
    records = [r.to_dict() for r in router.coordinator.booking.list_bookings(course_id=course_id, status=status)]
    return HTTPStatus.OK, {"course_id": course_id, "bookings": records, "records": records}


class TeeHttpServer(ThreadingHTTPServer):
    def __init__(self, addr: tuple[str, int], router: GolfApiRouter) -> None:
        self.router = router
        super().__init__(addr, TeeHttpDispatcher)


class TeeHttpDispatcher(BaseHTTPRequestHandler):
    server: TeeHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _reply(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self, method: str) -> None:
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        try:
            body: dict[str, Any] = {}
            if method == "POST":
                size = int(self.headers.get("Content-Length", "0"))
                if size > 0:
                    parsed = json.loads(self.rfile.read(size).decode("utf-8"))
                    if not isinstance(parsed, dict):
                        raise CorruptTeeSlotFault("Request JSON payload must be an object")
                    body = parsed
            code, payload = self.server.router.invoke(method, parts.path, query, body)
            self._reply(code, payload)
        except VersionConflictFault as exc:
            self._reply(HTTPStatus.CONFLICT, {"error": "version_conflict", "detail": str(exc)})
        except SlotOversellFault as exc:
            self._reply(HTTPStatus.CONFLICT, {"error": "slot_oversold", "detail": str(exc)})
        except BookingConfirmationFault as exc:
            self._reply(HTTPStatus.BAD_REQUEST, {"error": "booking_request_fault", "detail": str(exc)})
        except (CorruptTeeSlotFault, ValueError, KeyError, json.JSONDecodeError) as exc:
            self._reply(HTTPStatus.BAD_REQUEST, {"error": "bad_request", "detail": str(exc)})

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")


def build_http_server(
    bind: str = "127.0.0.1",
    port: int = 8000,
    db_path: Path | str | None = None,
    snapshot_path: Path | str | None = None,
    defaults_path: Path | str | None = None,
) -> TeeHttpServer:
    resolved_db = db_path or os.environ.get("GOLF_TEE_DB") or str(Path(tempfile.gettempdir()) / "golf_tee.db")
    resolved_snap = snapshot_path or os.environ.get("GOLF_TEE_SNAPSHOT") or str(
        Path(tempfile.gettempdir()) / "course_epoch_snapshot.json"
    )
    coordinator = GolfTeeCoordinator(
        sqlite_path=resolved_db,
        snapshot_path=resolved_snap,
        defaults_path=defaults_path or locate_defaults_json(),
    )
    return TeeHttpServer((bind, port), GolfApiRouter(coordinator))


def serve_forever(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Golf tee rank HTTP server")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default=None)
    parser.add_argument("--snapshot", default=None)
    args = parser.parse_args(argv)
    srv = build_http_server(bind=args.bind, port=args.port, db_path=args.db, snapshot_path=args.snapshot)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    serve_forever()
