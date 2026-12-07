"""订场确认子系统的 SQLite WAL 存储与事务边界。

并发正确性的核心：所有“读库存 -> 判定余位 -> 写占用 -> 追加账本事件”都在
单个 ``BEGIN IMMEDIATE`` 写事务内完成，库存扣减使用带余位条件的
``UPDATE ... WHERE baseline - booked - held >= ?`` 并校验 ``rowcount``。
SQLite 的 RESERVED 锁会把并发写事务串行化，因此多线程 / 多进程同时确认不同
订场时，同一时段绝不超卖。

幂等：订场以 ``booking_id`` 为主键、``idempotency_key`` 带部分唯一索引；
留位以 ``hold_id`` / 幂等键 / ``(group_id, tee_id)`` 活跃留位去重；霜冻以
``frost_event_id`` 去重。重试命中已有记录时直接回放原回执，不产生第二次
占用或第二条确认事件。
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any

from golf_tee_rank.core.tee_sqlite_vault import TeeVaultStore
from golf_tee_rank.booking_confirmation.contracts import (
    BookingConfirmationReceipt,
    BookingDisposition,
    BookingLedgerEvent,
    BookingRequest,
    BookingRequestFault,
    FrostDisruptionRequest,
    FrostDisruptionResult,
    GroupHoldRecord,
    SlotInventory,
    SlotOversellFault,
)


def _now_ts(value: int | None) -> int:
    return int(value) if value is not None and int(value) > 0 else int(time.time())


def _new_event_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


class BookingStore:
    """Explicit-connection WAL store for booking inventory and the booking ledger."""

    def __init__(self, vault: TeeVaultStore) -> None:
        self.vault = vault
        self._init_tables()

    def _conn(self) -> sqlite3.Connection:
        return self.vault.open_conn()

    def _init_tables(self) -> None:
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS booking_inventory (
                    course_id TEXT NOT NULL,
                    tee_id TEXT NOT NULL,
                    tee_ts INTEGER NOT NULL DEFAULT 0,
                    par_tier TEXT NOT NULL DEFAULT '',
                    baseline_spots INTEGER NOT NULL,
                    booked_spots INTEGER NOT NULL DEFAULT 0,
                    held_spots INTEGER NOT NULL DEFAULT 0,
                    updated_ts INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (course_id, tee_id)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS booking_records (
                    booking_id TEXT PRIMARY KEY,
                    course_id TEXT NOT NULL,
                    group_id TEXT NOT NULL DEFAULT '',
                    idempotency_key TEXT NOT NULL DEFAULT '',
                    tee_id TEXT NOT NULL,
                    original_tee_id TEXT NOT NULL,
                    current_tee_id TEXT NOT NULL,
                    tee_ts INTEGER NOT NULL DEFAULT 0,
                    party_size INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    customer_ref TEXT NOT NULL DEFAULT '',
                    request_json TEXT NOT NULL DEFAULT '{}',
                    frost_event_id TEXT NOT NULL DEFAULT '',
                    created_ts INTEGER NOT NULL,
                    updated_ts INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_booking_records_idem "
                "ON booking_records(idempotency_key) WHERE idempotency_key <> '';"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS group_holds (
                    hold_id TEXT PRIMARY KEY,
                    course_id TEXT NOT NULL,
                    group_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL DEFAULT '',
                    tee_id TEXT NOT NULL,
                    tee_ts INTEGER NOT NULL DEFAULT 0,
                    hold_spots INTEGER NOT NULL,
                    party_size INTEGER NOT NULL DEFAULT 4,
                    status TEXT NOT NULL,
                    reason_code TEXT NOT NULL DEFAULT '',
                    decision_json TEXT NOT NULL DEFAULT '{}',
                    created_ts INTEGER NOT NULL,
                    expires_ts INTEGER NOT NULL DEFAULT 0,
                    released_ts INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_group_holds_idem "
                "ON group_holds(idempotency_key) WHERE idempotency_key <> '';"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS booking_ledger_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    event_type TEXT NOT NULL,
                    course_id TEXT NOT NULL DEFAULT '',
                    booking_id TEXT NOT NULL DEFAULT '',
                    hold_id TEXT NOT NULL DEFAULT '',
                    frost_event_id TEXT NOT NULL DEFAULT '',
                    tee_id TEXT NOT NULL DEFAULT '',
                    original_tee_id TEXT NOT NULL DEFAULT '',
                    destination_tee_id TEXT NOT NULL DEFAULT '',
                    party_size INTEGER NOT NULL DEFAULT 0,
                    spots_delta INTEGER NOT NULL DEFAULT 0,
                    reason_code TEXT NOT NULL DEFAULT '',
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    recorded_ts INTEGER NOT NULL
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ble_booking ON booking_ledger_events(booking_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ble_hold ON booking_ledger_events(hold_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ble_frost ON booking_ledger_events(frost_event_id);")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS frost_disruption_events (
                    frost_event_id TEXT PRIMARY KEY,
                    course_id TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    affected_count INTEGER NOT NULL,
                    rebooked_count INTEGER NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    summary_json TEXT NOT NULL DEFAULT '{}',
                    recorded_ts INTEGER NOT NULL
                );
                """
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------ inventory

    @staticmethod
    def _row_to_inventory(row: sqlite3.Row) -> SlotInventory:
        return SlotInventory(
            course_id=str(row["course_id"]),
            tee_id=str(row["tee_id"]),
            baseline_spots=int(row["baseline_spots"]),
            booked_spots=int(row["booked_spots"]),
            held_spots=int(row["held_spots"]),
            tee_ts=int(row["tee_ts"] or 0),
            par_tier=str(row["par_tier"] or ""),
            updated_ts=int(row["updated_ts"] or 0),
        )

    def sync_inventory(self, course_id: str, seeds: list[Any], now_ts: int | None = None) -> list[SlotInventory]:
        """登记开球表基线余位。已存在的时段只刷新描述字段，绝不覆盖占用账本。"""
        ts = _now_ts(now_ts)
        normalized: list[tuple[str, int, int, str]] = []
        for seed in seeds:
            if hasattr(seed, "tee_id") and hasattr(seed, "open_spots") and not isinstance(seed, SlotInventory):
                from golf_tee_rank.booking_confirmation.contracts import InventorySeed

                seed = InventorySeed.from_any(seed, course_id)
            if seed is None:
                continue
            normalized.append((str(seed.tee_id), max(0, int(seed.open_spots)), int(seed.tee_ts or 0), str(seed.par_tier or "")))
        if not normalized:
            return self.list_inventory(course_id)
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            for tee_id, spots, tee_ts, par_tier in normalized:
                conn.execute(
                    """
                    INSERT INTO booking_inventory
                        (course_id, tee_id, tee_ts, par_tier, baseline_spots, booked_spots, held_spots, updated_ts)
                    VALUES (?, ?, ?, ?, ?, 0, 0, ?)
                    ON CONFLICT(course_id, tee_id) DO UPDATE SET
                        tee_ts = excluded.tee_ts,
                        par_tier = excluded.par_tier,
                        updated_ts = excluded.updated_ts
                    """,
                    (course_id, tee_id, tee_ts, par_tier, spots, ts),
                )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
        return self.list_inventory(course_id)

    def get_inventory(self, course_id: str, tee_id: str) -> SlotInventory | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM booking_inventory WHERE course_id = ? AND tee_id = ?",
                (course_id, tee_id),
            ).fetchone()
            return self._row_to_inventory(row) if row is not None else None
        finally:
            conn.close()

    def list_inventory(self, course_id: str | None = None) -> list[SlotInventory]:
        conn = self._conn()
        try:
            if course_id is None:
                rows = conn.execute("SELECT * FROM booking_inventory ORDER BY course_id, tee_id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM booking_inventory WHERE course_id = ? ORDER BY tee_id",
                    (course_id,),
                ).fetchall()
            return [self._row_to_inventory(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------------ events

    @staticmethod
    def _insert_event(
        conn: sqlite3.Connection,
        *,
        event_type: str,
        course_id: str,
        booking_id: str = "",
        hold_id: str = "",
        frost_event_id: str = "",
        tee_id: str = "",
        original_tee_id: str = "",
        destination_tee_id: str = "",
        party_size: int = 0,
        spots_delta: int = 0,
        reason_code: str = "",
        detail: dict[str, Any] | None = None,
        recorded_ts: int,
        event_id: str | None = None,
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO booking_ledger_events (
                event_id, event_type, course_id, booking_id, hold_id, frost_event_id,
                tee_id, original_tee_id, destination_tee_id, party_size, spots_delta,
                reason_code, detail_json, recorded_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id or _new_event_id(event_type),
                event_type,
                course_id,
                booking_id,
                hold_id,
                frost_event_id,
                tee_id,
                original_tee_id,
                destination_tee_id,
                int(party_size),
                int(spots_delta),
                reason_code,
                json.dumps(detail or {}, sort_keys=True, ensure_ascii=False),
                recorded_ts,
            ),
        )
        return int(cur.lastrowid or 0)

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> BookingLedgerEvent:
        return BookingLedgerEvent(
            event_seq=int(row["event_seq"]),
            event_id=str(row["event_id"]),
            event_type=str(row["event_type"]),
            course_id=str(row["course_id"] or ""),
            booking_id=str(row["booking_id"] or ""),
            hold_id=str(row["hold_id"] or ""),
            frost_event_id=str(row["frost_event_id"] or ""),
            tee_id=str(row["tee_id"] or ""),
            original_tee_id=str(row["original_tee_id"] or ""),
            destination_tee_id=str(row["destination_tee_id"] or ""),
            party_size=int(row["party_size"] or 0),
            spots_delta=int(row["spots_delta"] or 0),
            reason_code=str(row["reason_code"] or ""),
            detail=json.loads(row["detail_json"] or "{}"),
            recorded_ts=int(row["recorded_ts"] or 0),
        )

    def booking_trail(self, booking_id: str) -> list[BookingLedgerEvent]:
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM booking_ledger_events WHERE booking_id = ? ORDER BY event_seq ASC",
                (booking_id,),
            ).fetchall()
            return [self._row_to_event(r) for r in rows]
        finally:
            conn.close()

    def list_events(
        self,
        limit: int = 50,
        event_type: str | None = None,
        booking_id: str | None = None,
        frost_event_id: str | None = None,
    ) -> list[BookingLedgerEvent]:
        clauses: list[str] = []
        params: list[Any] = []
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        if booking_id:
            clauses.append("booking_id = ?")
            params.append(booking_id)
        if frost_event_id:
            clauses.append("frost_event_id = ?")
            params.append(frost_event_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._conn()
        try:
            rows = conn.execute(
                f"SELECT * FROM booking_ledger_events{where} ORDER BY event_seq DESC LIMIT ?",
                (*params, max(1, int(limit))),
            ).fetchall()
            return [self._row_to_event(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------- confirmation

    def _confirm_event_seq(self, booking_id: str) -> int | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT event_seq FROM booking_ledger_events "
                "WHERE booking_id = ? AND event_type = 'booking_confirmed' ORDER BY event_seq ASC LIMIT 1",
                (booking_id,),
            ).fetchone()
            return int(row["event_seq"]) if row is not None else None
        finally:
            conn.close()

    def _receipt_from_row(self, row: sqlite3.Row, *, replayed: bool, note: str = "") -> BookingConfirmationReceipt:
        # current_tee_id 是“当前去向”：霜冻退出但尚未改派时显式为空串，
        # 不能回退成原时段（原安排由 original_tee_id 单独保留）。
        current_tee = str(row["current_tee_id"] or "")
        inventory_tee = current_tee or str(row["tee_id"])
        inv = self.get_inventory(str(row["course_id"]), inventory_tee)
        remaining = inv.remaining_spots if inv is not None else 0
        return BookingConfirmationReceipt(
            booking_id=str(row["booking_id"]),
            idempotency_key=str(row["idempotency_key"] or row["booking_id"]),
            course_id=str(row["course_id"]),
            group_id=str(row["group_id"] or ""),
            tee_id=str(row["tee_id"]),
            original_tee_id=str(row["original_tee_id"] or row["tee_id"]),
            current_tee_id=current_tee,
            party_size=int(row["party_size"]),
            status=str(row["status"]),
            confirmation_seq=self._confirm_event_seq(str(row["booking_id"])),
            replayed=replayed,
            remaining_spots_after=remaining,
            recorded_ts=int(row["updated_ts"] or row["created_ts"] or 0),
            customer_ref=str(row["customer_ref"] or ""),
            frost_event_id=str(row["frost_event_id"] or ""),
            note=note,
        )

    def get_booking(self, booking_id: str) -> BookingConfirmationReceipt | None:
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM booking_records WHERE booking_id = ?", (booking_id,)).fetchone()
            if row is None:
                return None
            return self._receipt_from_row(row, replayed=False)
        finally:
            conn.close()

    def list_bookings(self, course_id: str | None = None, status: str | None = None) -> list[BookingConfirmationReceipt]:
        clauses: list[str] = []
        params: list[Any] = []
        if course_id:
            clauses.append("course_id = ?")
            params.append(course_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._conn()
        try:
            rows = conn.execute(
                f"SELECT * FROM booking_records{where} ORDER BY created_ts ASC, booking_id ASC",
                params,
            ).fetchall()
            return [self._receipt_from_row(r, replayed=False) for r in rows]
        finally:
            conn.close()

    def confirm_booking(self, req: BookingRequest, now_ts: int | None = None) -> tuple[BookingConfirmationReceipt, bool]:
        """原子确认订场；返回 (回执, 是否幂等回放)。"""
        ts = _now_ts(req.now_ts or now_ts)
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT * FROM booking_records WHERE booking_id = ? OR (idempotency_key <> '' AND idempotency_key = ?) LIMIT 1",
                (req.booking_id, req.idempotency_key or req.booking_id),
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT;")
                return self._receipt_from_row(existing, replayed=True, note="idempotent_replay"), True

            baseline = req.open_spots if req.open_spots is not None else req.party_size
            conn.execute(
                """
                INSERT INTO booking_inventory
                    (course_id, tee_id, tee_ts, par_tier, baseline_spots, booked_spots, held_spots, updated_ts)
                VALUES (?, ?, ?, '', ?, 0, 0, ?)
                ON CONFLICT(course_id, tee_id) DO NOTHING
                """,
                (req.course_id, req.tee_id, req.tee_ts, int(baseline), ts),
            )
            cur = conn.execute(
                """
                UPDATE booking_inventory
                   SET booked_spots = booked_spots + ?, updated_ts = ?
                 WHERE course_id = ? AND tee_id = ?
                   AND baseline_spots - booked_spots - held_spots >= ?
                """,
                (req.party_size, ts, req.course_id, req.tee_id, req.party_size),
            )
            if cur.rowcount != 1:
                inv = conn.execute(
                    "SELECT baseline_spots, booked_spots, held_spots FROM booking_inventory WHERE course_id = ? AND tee_id = ?",
                    (req.course_id, req.tee_id),
                ).fetchone()
                remaining = (
                    max(0, int(inv["baseline_spots"]) - int(inv["booked_spots"]) - int(inv["held_spots"]))
                    if inv is not None
                    else 0
                )
                raise SlotOversellFault(
                    f"Oversell blocked for tee {req.tee_id}: requested {req.party_size} spot(s), "
                    f"only {remaining} remaining at {req.course_id}"
                )

            conn.execute(
                """
                INSERT INTO booking_records (
                    booking_id, course_id, group_id, idempotency_key, tee_id, original_tee_id,
                    current_tee_id, tee_ts, party_size, status, customer_ref, request_json,
                    frost_event_id, created_ts, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', ?, ?, '', ?, ?)
                """,
                (
                    req.booking_id,
                    req.course_id,
                    req.group_id,
                    req.idempotency_key or req.booking_id,
                    req.tee_id,
                    req.tee_id,
                    req.tee_id,
                    req.tee_ts,
                    req.party_size,
                    req.customer_ref,
                    json.dumps(req.raw or {"booking_id": req.booking_id}, sort_keys=True, ensure_ascii=False),
                    ts,
                    ts,
                ),
            )
            seq = self._insert_event(
                conn,
                event_type="booking_confirmed",
                course_id=req.course_id,
                booking_id=req.booking_id,
                tee_id=req.tee_id,
                original_tee_id=req.tee_id,
                destination_tee_id="",
                party_size=req.party_size,
                spots_delta=req.party_size,
                reason_code="booking_confirmed",
                detail={
                    "group_id": req.group_id,
                    "customer_ref": req.customer_ref,
                    "idempotency_key": req.idempotency_key or req.booking_id,
                },
                recorded_ts=ts,
                event_id=f"confirm:{req.booking_id}",
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        receipt = self._receipt_after_confirm(req.booking_id, seq, ts)
        return receipt, False

    def _receipt_after_confirm(self, booking_id: str, seq: int, ts: int) -> BookingConfirmationReceipt:
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM booking_records WHERE booking_id = ?", (booking_id,)).fetchone()
            receipt = self._receipt_from_row(row, replayed=False)
            return BookingConfirmationReceipt(
                booking_id=receipt.booking_id,
                idempotency_key=receipt.idempotency_key,
                course_id=receipt.course_id,
                group_id=receipt.group_id,
                tee_id=receipt.tee_id,
                original_tee_id=receipt.original_tee_id,
                current_tee_id=receipt.current_tee_id,
                party_size=receipt.party_size,
                status=receipt.status,
                confirmation_seq=seq,
                replayed=False,
                remaining_spots_after=receipt.remaining_spots_after,
                recorded_ts=ts,
                customer_ref=receipt.customer_ref,
                frost_event_id=receipt.frost_event_id,
                note="confirmed",
            )
        finally:
            conn.close()

    # -------------------------------------------------------------------- holds

    def get_hold(self, hold_id: str) -> GroupHoldRecord | None:
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM group_holds WHERE hold_id = ?", (hold_id,)).fetchone()
            return self._row_to_hold(row, replayed=False) if row is not None else None
        finally:
            conn.close()

    def find_active_hold(self, course_id: str, group_id: str, tee_id: str) -> GroupHoldRecord | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM group_holds WHERE course_id = ? AND group_id = ? AND tee_id = ? AND status = 'active' "
                "ORDER BY created_ts DESC LIMIT 1",
                (course_id, group_id, tee_id),
            ).fetchone()
            return self._row_to_hold(row, replayed=False) if row is not None else None
        finally:
            conn.close()

    def find_active_hold_for_group(self, course_id: str, group_id: str) -> GroupHoldRecord | None:
        """一个整组同时至多有一条活跃留位（裁定器也只选一个最优时段）。"""
        if not group_id:
            return None
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM group_holds WHERE course_id = ? AND group_id = ? AND status = 'active' "
                "ORDER BY created_ts DESC LIMIT 1",
                (course_id, group_id),
            ).fetchone()
            return self._row_to_hold(row, replayed=False) if row is not None else None
        finally:
            conn.close()

    def list_holds(self, course_id: str | None = None, status: str | None = None) -> list[GroupHoldRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if course_id:
            clauses.append("course_id = ?")
            params.append(course_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self._conn()
        try:
            rows = conn.execute(
                f"SELECT * FROM group_holds{where} ORDER BY created_ts ASC, hold_id ASC", params
            ).fetchall()
            return [self._row_to_hold(r, replayed=False) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _row_to_hold(row: sqlite3.Row, *, replayed: bool) -> GroupHoldRecord:
        return GroupHoldRecord(
            hold_id=str(row["hold_id"]),
            course_id=str(row["course_id"]),
            group_id=str(row["group_id"]),
            idempotency_key=str(row["idempotency_key"] or row["hold_id"]),
            tee_id=str(row["tee_id"]),
            tee_ts=int(row["tee_ts"] or 0),
            hold_spots=int(row["hold_spots"]),
            party_size=int(row["party_size"] or 4),
            status=str(row["status"]),
            reason_code=str(row["reason_code"] or ""),
            decision=json.loads(row["decision_json"] or "{}"),
            created_ts=int(row["created_ts"] or 0),
            expires_ts=int(row["expires_ts"] or 0),
            replayed=replayed,
        )

    def persist_hold(
        self,
        *,
        hold_id: str,
        course_id: str,
        group_id: str,
        idempotency_key: str,
        tee_id: str,
        tee_ts: int,
        hold_spots: int,
        party_size: int,
        reason_code: str,
        decision: dict[str, Any],
        created_ts: int,
        expires_ts: int,
    ) -> tuple[GroupHoldRecord, bool]:
        """登记一条整组留位并冻结对应余位；同身份重试回放原记录。"""
        if hold_spots <= 0:
            raise BookingRequestFault(f"hold_spots must be positive for hold {hold_id}")
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT * FROM group_holds WHERE hold_id = ? OR (idempotency_key <> '' AND idempotency_key = ?) LIMIT 1",
                (hold_id, idempotency_key or hold_id),
            ).fetchone()
            if existing is None and group_id and tee_id:
                existing = conn.execute(
                    "SELECT * FROM group_holds WHERE course_id = ? AND group_id = ? AND tee_id = ? AND status = 'active' "
                    "ORDER BY created_ts DESC LIMIT 1",
                    (course_id, group_id, tee_id),
                ).fetchone()
            if existing is not None:
                conn.execute("COMMIT;")
                return self._row_to_hold(existing, replayed=True), True

            conn.execute(
                """
                INSERT INTO booking_inventory
                    (course_id, tee_id, tee_ts, par_tier, baseline_spots, booked_spots, held_spots, updated_ts)
                VALUES (?, ?, ?, '', ?, 0, 0, ?)
                ON CONFLICT(course_id, tee_id) DO NOTHING
                """,
                (course_id, tee_id, tee_ts, int(hold_spots), created_ts),
            )
            cur = conn.execute(
                """
                UPDATE booking_inventory
                   SET held_spots = held_spots + ?, updated_ts = ?
                 WHERE course_id = ? AND tee_id = ?
                   AND baseline_spots - booked_spots - held_spots >= ?
                """,
                (hold_spots, created_ts, course_id, tee_id, hold_spots),
            )
            if cur.rowcount != 1:
                raise SlotOversellFault(
                    f"Hold blocked for tee {tee_id}: {hold_spots} spot(s) requested but no actual remaining spots"
                )
            conn.execute(
                """
                INSERT INTO group_holds (
                    hold_id, course_id, group_id, idempotency_key, tee_id, tee_ts, hold_spots,
                    party_size, status, reason_code, decision_json, created_ts, expires_ts, released_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, 0)
                """,
                (
                    hold_id,
                    course_id,
                    group_id,
                    idempotency_key or hold_id,
                    tee_id,
                    tee_ts,
                    hold_spots,
                    party_size,
                    reason_code,
                    json.dumps(decision or {}, sort_keys=True, ensure_ascii=False),
                    created_ts,
                    expires_ts,
                ),
            )
            self._insert_event(
                conn,
                event_type="group_hold_created",
                course_id=course_id,
                hold_id=hold_id,
                tee_id=tee_id,
                original_tee_id=tee_id,
                party_size=party_size,
                spots_delta=hold_spots,
                reason_code=reason_code,
                detail={"group_id": group_id, "expires_ts": expires_ts},
                recorded_ts=created_ts,
                event_id=f"hold-created:{hold_id}",
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
        return self._hold_after_persist(hold_id), False

    def _hold_after_persist(self, hold_id: str) -> GroupHoldRecord:
        record = self.get_hold(hold_id)
        assert record is not None
        return record

    def release_hold(
        self,
        *,
        hold_id: str = "",
        idempotency_key: str = "",
        course_id: str = "",
        group_id: str = "",
        tee_id: str = "",
        now_ts: int | None = None,
    ) -> tuple[GroupHoldRecord | None, bool]:
        """释放活跃留位并归还余位；对已释放留位的重复调用幂等回放。"""
        ts = _now_ts(now_ts)
        conn = self._conn()
        returned_hold_id = ""
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = None
            if hold_id:
                row = conn.execute("SELECT * FROM group_holds WHERE hold_id = ?", (hold_id,)).fetchone()
            if row is None and idempotency_key:
                row = conn.execute(
                    "SELECT * FROM group_holds WHERE idempotency_key = ? ORDER BY created_ts DESC LIMIT 1",
                    (idempotency_key,),
                ).fetchone()
            if row is None and group_id and tee_id:
                row = conn.execute(
                    "SELECT * FROM group_holds WHERE course_id = ? AND group_id = ? AND tee_id = ? AND status = 'active' "
                    "ORDER BY created_ts DESC LIMIT 1",
                    (course_id, group_id, tee_id),
                ).fetchone()
            if row is None:
                conn.execute("COMMIT;")
                return None, False
            returned_hold_id = str(row["hold_id"])
            record = self._row_to_hold(row, replayed=False)
            if row["status"] != "active":
                conn.execute("COMMIT;")
                return record, True
            conn.execute(
                "UPDATE group_holds SET status = 'released', released_ts = ? WHERE hold_id = ?",
                (ts, returned_hold_id),
            )
            conn.execute(
                "UPDATE booking_inventory SET held_spots = MAX(0, held_spots - ?), updated_ts = ? "
                "WHERE course_id = ? AND tee_id = ?",
                (int(row["hold_spots"]), ts, str(row["course_id"]), str(row["tee_id"])),
            )
            self._insert_event(
                conn,
                event_type="group_hold_released",
                course_id=str(row["course_id"]),
                hold_id=returned_hold_id,
                tee_id=str(row["tee_id"]),
                original_tee_id=str(row["tee_id"]),
                party_size=int(row["party_size"] or 0),
                spots_delta=-int(row["hold_spots"]),
                reason_code="hold_released",
                detail={"group_id": str(row["group_id"] or "")},
                recorded_ts=ts,
                event_id=f"hold-released:{returned_hold_id}:{ts}",
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
        return self.get_hold(returned_hold_id), False

    def expire_holds(self, now_ts: int | None = None) -> list[GroupHoldRecord]:
        """回收已过 expires_ts 的活跃留位。"""
        ts = _now_ts(now_ts)
        expired: list[GroupHoldRecord] = []
        for hold in self.list_holds(status="active"):
            if hold.expires_ts > 0 and hold.expires_ts <= ts:
                record, _ = self.release_hold(hold_id=hold.hold_id, now_ts=ts)
                if record is not None:
                    expired.append(record)
        return expired

    def convert_hold_to_booking(
        self,
        *,
        hold_id: str,
        booking_id: str = "",
        party_size: int | None = None,
        customer_ref: str = "",
        now_ts: int | None = None,
    ) -> tuple[BookingConfirmationReceipt, GroupHoldRecord, bool]:
        """把活跃整组留位转为正式订场（单事务完成 held→booked 迁移）。

        留位冻结的 ``hold_spots`` 先归还为可售余位，再按 ``party_size``（默认
        留位槽位数）条件扣减为已确认占用；同 ``booking_id`` 重试幂等回放。
        """
        ts = _now_ts(now_ts)
        conn = self._conn()
        seq = 0
        try:
            conn.execute("BEGIN IMMEDIATE;")
            hold_row = conn.execute("SELECT * FROM group_holds WHERE hold_id = ?", (hold_id,)).fetchone()
            if hold_row is None:
                raise BookingRequestFault(f"group hold {hold_id} not found")
            final_booking_id = booking_id or f"convert-{hold_id}"
            existing_booking = conn.execute(
                "SELECT * FROM booking_records WHERE booking_id = ?", (final_booking_id,)
            ).fetchone()
            if existing_booking is not None:
                conn.execute("COMMIT;")
                hold_record = self._row_to_hold(hold_row, replayed=False)
                return self._receipt_from_row(existing_booking, replayed=True, note="conversion_replay"), hold_record, True

            h_spots = int(hold_row["hold_spots"])
            confirm_party = max(1, int(party_size or h_spots))
            course_id = str(hold_row["course_id"])
            tee_id = str(hold_row["tee_id"])

            if str(hold_row["status"]) == "active":
                cur_rel = conn.execute(
                    "UPDATE booking_inventory SET held_spots = MAX(0, held_spots - ?), updated_ts = ? "
                    "WHERE course_id = ? AND tee_id = ? AND held_spots >= ?",
                    (h_spots, ts, course_id, tee_id, h_spots),
                )
                if cur_rel.rowcount != 1:
                    raise SlotOversellFault(f"Cannot release hold {hold_id}: held inventory mismatch")
                cur_book = conn.execute(
                    """
                    UPDATE booking_inventory
                       SET booked_spots = booked_spots + ?, updated_ts = ?
                     WHERE course_id = ? AND tee_id = ?
                       AND baseline_spots - booked_spots - held_spots >= ?
                    """,
                    (confirm_party, ts, course_id, tee_id, confirm_party),
                )
                if cur_book.rowcount != 1:
                    raise SlotOversellFault(
                        f"Hold conversion blocked for {hold_id}: {confirm_party} spot(s) cannot be confirmed at {tee_id}"
                    )
                conn.execute(
                    "UPDATE group_holds SET status = 'converted' WHERE hold_id = ?",
                    (hold_id,),
                )
                self._insert_event(
                    conn,
                    event_type="group_hold_converted",
                    course_id=course_id,
                    hold_id=hold_id,
                    booking_id=final_booking_id,
                    tee_id=tee_id,
                    original_tee_id=tee_id,
                    party_size=confirm_party,
                    spots_delta=confirm_party,
                    reason_code="hold_converted_to_booking",
                    detail={"hold_spots": h_spots, "group_id": str(hold_row["group_id"] or "")},
                    recorded_ts=ts,
                    event_id=f"hold-converted:{hold_id}",
                )

            conn.execute(
                """
                INSERT INTO booking_records (
                    booking_id, course_id, group_id, idempotency_key, tee_id, original_tee_id,
                    current_tee_id, tee_ts, party_size, status, customer_ref, request_json,
                    frost_event_id, created_ts, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', ?, ?, '', ?, ?)
                """,
                (
                    final_booking_id,
                    course_id,
                    str(hold_row["group_id"] or ""),
                    final_booking_id,
                    tee_id,
                    tee_id,
                    tee_id,
                    int(hold_row["tee_ts"] or 0),
                    confirm_party,
                    customer_ref,
                    json.dumps({"converted_from_hold": hold_id, "party_size": confirm_party}, sort_keys=True),
                    ts,
                    ts,
                ),
            )
            seq = self._insert_event(
                conn,
                event_type="booking_confirmed",
                course_id=course_id,
                booking_id=final_booking_id,
                hold_id=hold_id,
                tee_id=tee_id,
                original_tee_id=tee_id,
                party_size=confirm_party,
                spots_delta=confirm_party,
                reason_code="booking_confirmed_from_hold",
                detail={"converted_from_hold": hold_id},
                recorded_ts=ts,
                event_id=f"confirm:{final_booking_id}",
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        receipt = self._receipt_after_confirm(final_booking_id, seq, ts)
        hold_record = self.get_hold(hold_id)
        assert hold_record is not None
        return receipt, hold_record, False

    # ------------------------------------------------------------------- frost

    def get_frost_summary(self, frost_event_id: str) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT summary_json FROM frost_disruption_events WHERE frost_event_id = ?",
                (frost_event_id,),
            ).fetchone()
            return json.loads(row["summary_json"] or "{}") if row is not None else None
        finally:
            conn.close()

    def apply_frost_disruption(self, req: FrostDisruptionRequest, now_ts: int | None = None) -> FrostDisruptionResult:
        """在单个事务内让受影响已确认订场退出原时段并登记改派去向。"""
        if not req.frost_event_id:
            raise BookingRequestFault("frost_event_id is required for frost disruption idempotency")
        ts = _now_ts(req.now_ts or now_ts)

        # 幂等回放：同一霜冻事件重试直接返回已落账结果。
        cached = self.get_frost_summary(req.frost_event_id)
        if cached is not None:
            return _result_from_dict(cached, replayed=True, store=self)

        # 先把请求携带的时段种子同步进库存（改派目标可能是新时段）。
        if req.slot_seeds:
            self.sync_inventory(req.course_id, list(req.slot_seeds), now_ts=ts)

        conn = self._conn()
        dispositions: list[BookingDisposition] = []
        rebooked_count = 0
        try:
            conn.execute("BEGIN IMMEDIATE;")
            affected = tuple(req.affected_tee_ids)
            placeholders = ",".join("?" for _ in affected) if affected else "''"
            if affected:
                booking_rows = conn.execute(
                    f"SELECT * FROM booking_records WHERE course_id = ? AND status = 'confirmed' "
                    f"AND tee_id IN ({placeholders}) ORDER BY created_ts ASC, booking_id ASC",
                    (req.course_id, *affected),
                ).fetchall()
            else:
                booking_rows = []

            for brow in booking_rows:
                bid = str(brow["booking_id"])
                original_tee = str(brow["tee_id"])
                original_ts = int(brow["tee_ts"] or 0)
                party = int(brow["party_size"])
                target = req.reassignments.get(bid, "")
                rebook_party = int(req.reassign_spots.get(bid, party))

                # 退出原时段：归还原时段已占槽位。
                conn.execute(
                    "UPDATE booking_inventory SET booked_spots = MAX(0, booked_spots - ?), updated_ts = ? "
                    "WHERE course_id = ? AND tee_id = ?",
                    (party, ts, req.course_id, original_tee),
                )
                self._insert_event(
                    conn,
                    event_type="frost_booking_exit",
                    course_id=req.course_id,
                    booking_id=bid,
                    frost_event_id=req.frost_event_id,
                    tee_id=original_tee,
                    original_tee_id=original_tee,
                    destination_tee_id="",
                    party_size=party,
                    spots_delta=-party,
                    reason_code=req.reason_code,
                    detail={
                        "group_id": str(brow["group_id"] or ""),
                        "frost_event_id": req.frost_event_id,
                        "note": "confirmed booking exited affected original tee after sudden frost",
                    },
                    recorded_ts=ts,
                    event_id=f"{req.frost_event_id}:exit:{bid}",
                )

                current_tee = ""
                status = "exited"
                rebooked_spots = 0
                if target:
                    # 改派目标时段：条件扣减，余量不足则整笔霜冻事务回滚（不产生半退出）。
                    conn.execute(
                        """
                        INSERT INTO booking_inventory
                            (course_id, tee_id, tee_ts, par_tier, baseline_spots, booked_spots, held_spots, updated_ts)
                        VALUES (?, ?, 0, '', ?, 0, 0, ?)
                        ON CONFLICT(course_id, tee_id) DO NOTHING
                        """,
                        (req.course_id, target, max(rebook_party, party), ts),
                    )
                    cur = conn.execute(
                        """
                        UPDATE booking_inventory
                           SET booked_spots = booked_spots + ?, updated_ts = ?
                         WHERE course_id = ? AND tee_id = ?
                           AND baseline_spots - booked_spots - held_spots >= ?
                        """,
                        (rebook_party, ts, req.course_id, target, rebook_party),
                    )
                    if cur.rowcount != 1:
                        raise SlotOversellFault(
                            f"Frost rebooking blocked for {bid}: target tee {target} has insufficient remaining spots"
                        )
                    current_tee = target
                    status = "rebooked"
                    rebooked_spots = rebook_party
                    rebooked_count += 1
                    conn.execute(
                        """
                        UPDATE booking_records
                           SET tee_id = ?, current_tee_id = ?, status = 'rebooked',
                               frost_event_id = ?, updated_ts = ?
                         WHERE booking_id = ?
                        """,
                        (target, target, req.frost_event_id, ts, bid),
                    )
                    self._insert_event(
                        conn,
                        event_type="booking_rebooked",
                        course_id=req.course_id,
                        booking_id=bid,
                        frost_event_id=req.frost_event_id,
                        tee_id=target,
                        original_tee_id=original_tee,
                        destination_tee_id=target,
                        party_size=rebook_party,
                        spots_delta=rebook_party,
                        reason_code="frost_reassignment",
                        detail={"from_tee_id": original_tee, "to_tee_id": target},
                        recorded_ts=ts,
                        event_id=f"{req.frost_event_id}:rebook:{bid}",
                    )
                else:
                    conn.execute(
                        "UPDATE booking_records SET status = 'exited', current_tee_id = '', frost_event_id = ?, updated_ts = ? "
                        "WHERE booking_id = ?",
                        (req.frost_event_id, ts, bid),
                    )

                dispositions.append(
                    BookingDisposition(
                        booking_id=bid,
                        group_id=str(brow["group_id"] or ""),
                        original_tee_id=original_tee,
                        original_tee_ts=original_ts,
                        current_tee_id=current_tee,
                        status=status,
                        party_size=party,
                        released_spots=party,
                        rebooked_spots=rebooked_spots,
                        reason_code=req.reason_code,
                        events=(),
                    )
                )

            result = FrostDisruptionResult(
                frost_event_id=req.frost_event_id,
                course_id=req.course_id,
                reason_code=req.reason_code,
                recorded_ts=ts,
                affected_count=len(dispositions),
                rebooked_count=rebooked_count,
                replayed=False,
                dispositions=tuple(dispositions),
            )
            summary = result.to_dict()
            conn.execute(
                """
                INSERT INTO frost_disruption_events
                    (frost_event_id, course_id, reason_code, affected_count, rebooked_count,
                     payload_json, summary_json, recorded_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    req.frost_event_id,
                    req.course_id,
                    req.reason_code,
                    len(dispositions),
                    rebooked_count,
                    json.dumps(req.raw or {}, sort_keys=True, ensure_ascii=False),
                    json.dumps(summary, sort_keys=True, ensure_ascii=False),
                    ts,
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        # 回填每条订场的完整轨迹（含确认事件与霜冻事件）。
        enriched: list[BookingDisposition] = []
        for disp in dispositions:
            trail = tuple(self.booking_trail(disp.booking_id))
            enriched.append(
                BookingDisposition(
                    booking_id=disp.booking_id,
                    group_id=disp.group_id,
                    original_tee_id=disp.original_tee_id,
                    original_tee_ts=disp.original_tee_ts,
                    current_tee_id=disp.current_tee_id,
                    status=disp.status,
                    party_size=disp.party_size,
                    released_spots=disp.released_spots,
                    rebooked_spots=disp.rebooked_spots,
                    reason_code=disp.reason_code,
                    events=trail,
                )
            )
        enriched_result = FrostDisruptionResult(
            frost_event_id=result.frost_event_id,
            course_id=result.course_id,
            reason_code=result.reason_code,
            recorded_ts=result.recorded_ts,
            affected_count=result.affected_count,
            rebooked_count=result.rebooked_count,
            replayed=False,
            dispositions=tuple(enriched),
        )
        self._update_frost_summary(req.frost_event_id, enriched_result.to_dict())
        return enriched_result

    def _update_frost_summary(self, frost_event_id: str, summary: dict[str, Any]) -> None:
        """回填带完整轨迹的处置摘要，保证事件重放 / 查询仍能看到原安排与去向。"""
        conn = self._conn()
        try:
            # open_conn 使用 isolation_level=None（自动提交），单条 UPDATE 即时落账。
            conn.execute(
                "UPDATE frost_disruption_events SET summary_json = ? WHERE frost_event_id = ?",
                (json.dumps(summary, sort_keys=True, ensure_ascii=False), frost_event_id),
            )
        finally:
            conn.close()


def _result_from_dict(data: dict[str, Any], *, replayed: bool, store: BookingStore) -> FrostDisruptionResult:
    dispositions: list[BookingDisposition] = []
    for d in data.get("dispositions", []):
        events = tuple(
            BookingLedgerEvent(
                event_seq=int(e["event_seq"]),
                event_id=str(e["event_id"]),
                event_type=str(e["event_type"]),
                course_id=str(e.get("course_id", "")),
                booking_id=str(e.get("booking_id", "")),
                hold_id=str(e.get("hold_id", "")),
                frost_event_id=str(e.get("frost_event_id", "")),
                tee_id=str(e.get("tee_id", "")),
                original_tee_id=str(e.get("original_tee_id", "")),
                destination_tee_id=str(e.get("destination_tee_id", "")),
                party_size=int(e.get("party_size", 0)),
                spots_delta=int(e.get("spots_delta", 0)),
                reason_code=str(e.get("reason_code", "")),
                detail=dict(e.get("detail", {})),
                recorded_ts=int(e.get("recorded_ts", 0)),
            )
            for e in d.get("events", [])
        )
        dispositions.append(
            BookingDisposition(
                booking_id=str(d["booking_id"]),
                group_id=str(d.get("group_id", "")),
                original_tee_id=str(d["original_tee_id"]),
                original_tee_ts=int(d.get("original_tee_ts", 0)),
                current_tee_id=str(d.get("current_tee_id", "") or ""),
                status=str(d["status"]),
                party_size=int(d.get("party_size", 0)),
                released_spots=int(d.get("released_spots", 0)),
                rebooked_spots=int(d.get("rebooked_spots", 0)),
                reason_code=str(d.get("reason_code", "")),
                events=events,
            )
        )
    return FrostDisruptionResult(
        frost_event_id=str(data.get("frost_event_id", data.get("event_id", ""))),
        course_id=str(data.get("course_id", "")),
        reason_code=str(data.get("reason_code", "sudden_frost")),
        recorded_ts=int(data.get("recorded_ts", 0)),
        affected_count=int(data.get("affected_count", len(dispositions))),
        rebooked_count=int(data.get("rebooked_count", 0)),
        replayed=replayed,
        dispositions=tuple(dispositions),
    )
