"""订场确认公共服务门面（子包对外唯一交互入口之一）。

``BookingConfirmationService`` 把三类能力编排成稳定 API：

- :meth:`confirm_booking`：订场确认（幂等、并发不超卖）；
- :meth:`adjudicate_group_hold`：四人组留位裁定并落账；
- :meth:`disrupt_frost`：突发霜冻中断，退出原时段并记录当前去向；
- :meth:`apply_actual_remaining`：把账本中的真实余位回写开球重排候选，
  让实际余位参与后续难度打散与排序。

入参既接受契约 dataclass，也接受 HTTP / CLI 风格的普通 dict 或关键字参数，
返回契约 dataclass（均带 ``to_dict``）。
"""

from __future__ import annotations

import os
import tempfile
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable

from golf_tee_rank.core.tee_sqlite_vault import TeeVaultStore
from golf_tee_rank.booking_confirmation.booking_store import BookingStore
from golf_tee_rank.booking_confirmation.contracts import (
    BookingConfirmationReceipt,
    BookingRequest,
    BookingRequestFault,
    BookingLedgerEvent,
    FrostDisruptionRequest,
    FrostDisruptionResult,
    GroupHoldAdjudication,
    GroupHoldDecision,
    GroupHoldPolicy,
    GroupHoldRecord,
    GroupHoldRequest,
    GroupHoldResult,
    InventorySeed,
    SlotInventory,
    SlotOversellFault,
)
from golf_tee_rank.booking_confirmation.group_hold_arbiter import GroupHoldArbiter


def _adjudication_from_hold_record(
    record: GroupHoldRecord,
    req: GroupHoldRequest,
) -> GroupHoldAdjudication:
    """把已落账留位的裁定快照重建为裁定结论（用于同组重试的幂等回放）。"""
    snapshot = dict(record.decision or {})
    decision = GroupHoldDecision(
        tee_id=record.tee_id,
        action=str(snapshot.get("action", "hold")),
        reason_code=record.reason_code or str(snapshot.get("reason_code", "")),
        reason_note=str(snapshot.get("reason_note", "")),
        remaining_spots=int(snapshot.get("remaining_spots", record.hold_spots)),
        party_size=record.party_size,
        hold_spots=record.hold_spots,
        lead_minutes=float(snapshot.get("lead_minutes", 0.0) or 0.0),
        has_alternative=bool(snapshot.get("has_alternative_slot", False)),
        hold_score=float(snapshot.get("hold_score", 0.0) or 0.0),
        factors=dict(snapshot.get("factors", {}) or {}),
    )
    return GroupHoldAdjudication(
        group_id=record.group_id or req.group_id,
        now_ts=req.now_ts or record.created_ts,
        party_size=record.party_size,
        policy=req.policy.as_dict() if req.policy is not None else GroupHoldPolicy().as_dict(),
        decisions=(decision,),
        selected=(decision,),
        selected_tee_ids=(record.tee_id,),
        summary={
            "total_options": 1,
            "hold_count": 1,
            "release_count": 0,
            "confirm_full_count": 0,
            "held_spot_count": record.hold_spots,
        },
    )


class BookingConfirmationService:
    """Public facade for booking confirmation, group-hold arbitration and frost disruption ledger."""

    def __init__(
        self,
        vault: TeeVaultStore | None = None,
        policy: GroupHoldPolicy | dict[str, Any] | None = None,
    ) -> None:
        if vault is None:
            db_path = Path(tempfile.gettempdir()) / f"golf_tee_booking_{os.getpid()}_{uuid.uuid4().hex[:8]}.db"
            vault = TeeVaultStore(db_path)
            self._owns_vault = True
        else:
            self._owns_vault = False
        self.vault = vault
        self.store = BookingStore(vault)
        if isinstance(policy, dict):
            policy = GroupHoldPolicy.from_dict(policy)
        self.policy = policy or GroupHoldPolicy()
        self.arbiter = GroupHoldArbiter(self.policy)

    # ----------------------------------------------------------- inventory API

    def sync_inventory(
        self,
        tee_slots: Iterable[Any],
        course_id: str = "pebble_ridge_links",
        now_ts: int | None = None,
    ) -> list[SlotInventory]:
        """把开球重排表的时段基线余位同步进订场账本（已存在基线不被覆盖）。"""
        seeds: list[InventorySeed] = []
        for item in tee_slots:
            seed = InventorySeed.from_any(item, course_id)
            if seed is not None:
                seeds.append(seed)
        return self.store.sync_inventory(course_id, seeds, now_ts=now_ts)

    def inventory_snapshot(self, course_id: str = "pebble_ridge_links") -> list[SlotInventory]:
        return self.store.list_inventory(course_id)

    def remaining_spots(self, tee_id: str, course_id: str = "pebble_ridge_links", reported_open_spots: int | None = None) -> int:
        inv = self.store.get_inventory(course_id, tee_id)
        if inv is not None:
            return inv.remaining_spots
        if reported_open_spots is not None:
            return max(0, int(reported_open_spots))
        return 0

    def availability_report(self, course_id: str = "pebble_ridge_links") -> list[dict[str, Any]]:
        return [inv.to_dict() for inv in self.store.list_inventory(course_id)]

    def apply_actual_remaining(
        self,
        tee_slots: list[Any],
        course_id: str = "pebble_ridge_links",
        now_ts: int | None = None,
    ) -> tuple[list[Any], list[dict[str, Any]]]:
        """用账本中的实际余位替换候选 ``open_spots``。

        返回 ``(调整后的候选列表, 余位报告)``。候选对象为 frozen dataclass
        （``TeeSlotCandidate``），通过 ``dataclasses.replace`` 生成副本，
        不修改入参；没有账本记录的时段以重排表报告值为准并登记基线。
        """
        self.sync_inventory(tee_slots, course_id=course_id, now_ts=now_ts)
        report: list[dict[str, Any]] = []
        adjusted: list[Any] = []
        for slot in tee_slots:
            tee_id = str(getattr(slot, "tee_id", None) or (slot.get("tee_id") if isinstance(slot, dict) else ""))
            reported = int(getattr(slot, "open_spots", slot.get("open_spots", 0) if isinstance(slot, dict) else 0) or 0)
            inv = self.store.get_inventory(course_id, tee_id)
            if inv is None:
                remaining = max(0, reported)
                report.append(
                    {
                        "course_id": course_id,
                        "tee_id": tee_id,
                        "baseline_spots": reported,
                        "booked_spots": 0,
                        "held_spots": 0,
                        "remaining_spots": remaining,
                    }
                )
            else:
                remaining = inv.remaining_spots
                report.append(inv.to_dict())
            if hasattr(slot, "__dataclass_fields__"):
                adjusted.append(replace(slot, open_spots=remaining))
            elif isinstance(slot, dict):
                merged = dict(slot)
                merged["open_spots"] = remaining
                adjusted.append(merged)
            else:
                adjusted.append(slot)
        return adjusted, report

    # ----------------------------------------------------------- confirmation

    @staticmethod
    def _coerce_booking_request(request: Any = None, kwargs: dict[str, Any] | None = None) -> BookingRequest:
        merged: dict[str, Any] = {}
        if isinstance(request, BookingRequest):
            return request
        if isinstance(request, dict):
            merged.update(request)
        elif request is not None:
            # 允许传入任意带 to_dict / 属性的请求对象。
            if hasattr(request, "to_dict"):
                merged.update(request.to_dict())
            else:
                merged.update({k: getattr(request, k) for k in dir(request) if not k.startswith("_") and not callable(getattr(request, k))})
        if kwargs:
            merged.update({k: v for k, v in kwargs.items() if v is not None})
        return BookingRequest.from_dict(merged)

    def confirm_booking(self, request: Any = None, **kwargs: Any) -> BookingConfirmationReceipt:
        """确认一笔订场；同一 booking_id / 幂等键重试返回原回执。

        余位不足时抛出 :class:`SlotOversellFault`（HTTP 层映射为 409）。
        """
        req = self._coerce_booking_request(request, kwargs)
        receipt, _replayed = self.store.confirm_booking(req)
        return receipt

    # 语义别名：部分调用方把该动作称为“下单 / 订场”。
    def confirm(self, request: Any = None, **kwargs: Any) -> BookingConfirmationReceipt:
        return self.confirm_booking(request, **kwargs)

    def book(self, request: Any = None, **kwargs: Any) -> BookingConfirmationReceipt:
        return self.confirm_booking(request, **kwargs)

    def create_booking(self, request: Any = None, **kwargs: Any) -> BookingConfirmationReceipt:
        return self.confirm_booking(request, **kwargs)

    def try_confirm_booking(self, request: Any = None, **kwargs: Any) -> tuple[bool, BookingConfirmationReceipt | str]:
        """不抛超卖异常的确认变体：返回 ``(是否成功, 回执或原因码)``。"""
        try:
            return True, self.confirm_booking(request, **kwargs)
        except SlotOversellFault as exc:
            return False, str(exc)

    def get_booking(self, booking_id: str) -> BookingConfirmationReceipt | None:
        return self.store.get_booking(booking_id)

    def list_bookings(
        self, course_id: str = "pebble_ridge_links", status: str | None = None
    ) -> list[BookingConfirmationReceipt]:
        return self.store.list_bookings(course_id=course_id, status=status)

    # ------------------------------------------------------- group hold arbiter

    def _coerce_hold_request(self, request: Any = None, kwargs: dict[str, Any] | None = None) -> GroupHoldRequest:
        merged: dict[str, Any] = {}
        if isinstance(request, GroupHoldRequest):
            return request
        if isinstance(request, dict):
            merged.update(request)
        elif request is not None and hasattr(request, "to_dict"):
            merged.update(request.to_dict())
        if kwargs:
            merged.update({k: v for k, v in kwargs.items() if v is not None})
        req = GroupHoldRequest.from_dict(merged)
        # 请求未显式给策略时，继承服务构造时注入的策略阈值。
        if not isinstance(merged.get("policy"), dict):
            req = replace(req, policy=self.policy)
        return req

    def adjudicate_group_hold(self, request: Any = None, **kwargs: Any) -> GroupHoldResult:
        """裁定四人组留位并把入选时段的留位原子落账。

        重试同一 ``hold_id`` / ``idempotency_key``（或同组已有活跃留位）时
        回放原记录，不重复冻结余位。
        """
        req = self._coerce_hold_request(request, kwargs)
        # 没有显式留位幂等身份时，以 (course_id, group_id) 作为整组留位身份：
        # 同组已存在活跃留位则回放原裁定与记录，重试不会在别的时段重复占位。
        if not req.hold_id and not req.idempotency_key and req.group_id:
            existing_hold = self.store.find_active_hold_for_group(req.course_id, req.group_id)
            if existing_hold is not None:
                replay_adjudication = _adjudication_from_hold_record(existing_hold, req)
                return GroupHoldResult(
                    adjudication=replay_adjudication,
                    holds=(replace(existing_hold, replayed=True),),
                    replayed=True,
                )
        adjudication = self.arbiter.adjudicate(req)

        ts = req.now_ts or int(time.time())
        records: list[GroupHoldRecord] = []
        any_replayed = False
        for decision in adjudication.selected:
            if decision.hold_spots <= 0:
                continue
            option = next((o for o in req.options if o.tee_id == decision.tee_id), None)
            tee_ts = int(option.tee_ts) if option is not None else 0
            hold_id = req.hold_id or req.idempotency_key or f"hold-{req.group_id}-{decision.tee_id}"
            idem = req.idempotency_key or hold_id
            expires_ts = ts + int(req.policy.hold_ttl_minutes * 60)
            record, replayed = self.store.persist_hold(
                hold_id=hold_id,
                course_id=req.course_id,
                group_id=req.group_id,
                idempotency_key=idem,
                tee_id=decision.tee_id,
                tee_ts=tee_ts,
                hold_spots=decision.hold_spots,
                party_size=req.party_size,
                reason_code=decision.reason_code,
                decision=decision.to_dict(),
                created_ts=ts,
                expires_ts=expires_ts,
            )
            any_replayed = any_replayed or replayed
            records.append(record)
        return GroupHoldResult(
            adjudication=adjudication,
            holds=tuple(records),
            replayed=any_replayed and len(records) > 0,
        )

    # 别名：让不同命名习惯的调用方都能命中同一入口。
    def decide_group_hold(self, request: Any = None, **kwargs: Any) -> GroupHoldResult:
        return self.adjudicate_group_hold(request, **kwargs)

    def arbitrate_group_hold(self, request: Any = None, **kwargs: Any) -> GroupHoldResult:
        return self.adjudicate_group_hold(request, **kwargs)

    def evaluate_group_hold(self, request: Any = None, **kwargs: Any) -> GroupHoldResult:
        return self.adjudicate_group_hold(request, **kwargs)

    def plan_group_hold(self, request: Any = None, **kwargs: Any) -> GroupHoldResult:
        return self.adjudicate_group_hold(request, **kwargs)

    def preview_group_hold(self, request: Any = None, **kwargs: Any) -> GroupHoldAdjudication:
        """只跑纯裁定内核、不落账（供排序入口预览）。"""
        req = self._coerce_hold_request(request, kwargs)
        return self.arbiter.adjudicate(req)

    def release_group_hold(self, hold_id: str = "", **kwargs: Any) -> GroupHoldRecord | None:
        return self.store.release_hold(hold_id=hold_id, **kwargs)[0]

    def release_hold(self, hold_id: str = "", **kwargs: Any) -> GroupHoldRecord | None:
        return self.release_group_hold(hold_id, **kwargs)

    def expire_holds(self, now_ts: int | None = None) -> list[GroupHoldRecord]:
        return self.store.expire_holds(now_ts)

    def list_holds(self, course_id: str = "pebble_ridge_links", status: str | None = None) -> list[GroupHoldRecord]:
        return self.store.list_holds(course_id=course_id, status=status)

    def convert_group_hold(
        self,
        hold_id: str,
        booking_id: str = "",
        party_size: int | None = None,
        customer_ref: str = "",
        now_ts: int | None = None,
    ) -> BookingConfirmationReceipt:
        """把已裁定的整组留位转为正式订场（余位由 held 迁移为 booked，不重复占位）。"""
        receipt, _hold, _replayed = self.store.convert_hold_to_booking(
            hold_id=hold_id,
            booking_id=booking_id,
            party_size=party_size,
            customer_ref=customer_ref,
            now_ts=now_ts,
        )
        return receipt

    def convert_hold_to_booking(
        self,
        hold_id: str,
        booking_id: str = "",
        party_size: int | None = None,
        customer_ref: str = "",
        now_ts: int | None = None,
    ) -> BookingConfirmationReceipt:
        return self.convert_group_hold(hold_id, booking_id, party_size, customer_ref, now_ts)

    # -------------------------------------------------------------- frost flow

    @staticmethod
    def _coerce_frost_request(request: Any = None, kwargs: dict[str, Any] | None = None) -> FrostDisruptionRequest:
        merged: dict[str, Any] = {}
        if isinstance(request, FrostDisruptionRequest):
            return request
        if isinstance(request, dict):
            merged.update(request)
        elif request is not None and hasattr(request, "to_dict"):
            merged.update(request.to_dict())
        if kwargs:
            merged.update({k: v for k, v in kwargs.items() if v is not None})
        if not merged.get("frost_event_id") and not merged.get("event_id"):
            merged["frost_event_id"] = f"frost-{int(time.time())}-{uuid.uuid4().hex[:10]}"
        return FrostDisruptionRequest.from_dict(merged)

    def disrupt_frost(self, request: Any = None, **kwargs: Any) -> FrostDisruptionResult:
        """突发霜冻：受影响的已确认订场退出原时段，登记原安排与当前去向。"""
        req = self._coerce_frost_request(request, kwargs)
        return self.store.apply_frost_disruption(req)

    def handle_frost(self, request: Any = None, **kwargs: Any) -> FrostDisruptionResult:
        return self.disrupt_frost(request, **kwargs)

    def apply_frost_disruption(self, request: Any = None, **kwargs: Any) -> FrostDisruptionResult:
        return self.disrupt_frost(request, **kwargs)

    def frost_disruption(self, request: Any = None, **kwargs: Any) -> FrostDisruptionResult:
        return self.disrupt_frost(request, **kwargs)

    def get_frost_disruption(self, frost_event_id: str) -> FrostDisruptionResult | None:
        summary = self.store.get_frost_summary(frost_event_id)
        if summary is None:
            return None
        from golf_tee_rank.booking_confirmation.booking_store import _result_from_dict

        return _result_from_dict(summary, replayed=True, store=self.store)

    # ------------------------------------------------------------------ ledger

    def booking_trail(self, booking_id: str) -> list[BookingLedgerEvent]:
        """查询一笔订场从确认、留位到霜冻退出 / 改派的完整账本轨迹。"""
        return self.store.booking_trail(booking_id)

    def ledger_events(self, limit: int = 50, **filters: Any) -> list[BookingLedgerEvent]:
        return self.store.list_events(limit=limit, **filters)

    def booking_ledger(self, limit: int = 50) -> list[BookingLedgerEvent]:
        return self.store.list_events(limit=limit)

    # 查询别名，兼容不同命名习惯。
    booking_history = booking_trail
    get_booking_trail = booking_trail
    get_booking_history = booking_trail

    def list_booking_events(self, limit: int = 50, **filters: Any) -> list[BookingLedgerEvent]:
        return self.ledger_events(limit=limit, **filters)

    def booking_origins_and_destinations(self, course_id: str = "pebble_ridge_links") -> list[dict[str, Any]]:
        """汇总每笔订场的原安排与当前去向（霜冻账本的只读视图）。"""
        out: list[dict[str, Any]] = []
        for receipt in self.store.list_bookings(course_id=course_id):
            out.append(
                {
                    "booking_id": receipt.booking_id,
                    "group_id": receipt.group_id,
                    "status": receipt.status,
                    "original_tee_id": receipt.original_tee_id,
                    "original_arrangement": {
                        "tee_id": receipt.original_tee_id,
                        "party_size": receipt.party_size,
                    },
                    "current_tee_id": receipt.current_tee_id,
                    "current_destination": receipt.current_tee_id or "unassigned",
                    "frost_event_id": receipt.frost_event_id,
                    "remaining_spots_after": receipt.remaining_spots_after,
                    "trail": [e.to_dict() for e in self.booking_trail(receipt.booking_id)],
                }
            )
        return out


__all__ = [
    "BookingConfirmationService",
    "BookingRequest",
    "BookingConfirmationReceipt",
    "BookingStore",
    "GroupHoldArbiter",
    "GroupHoldPolicy",
    "GroupHoldRequest",
    "GroupHoldOption",
    "GroupHoldDecision",
    "GroupHoldAdjudication",
    "GroupHoldRecord",
    "GroupHoldResult",
    "FrostDisruptionRequest",
    "FrostDisruptionResult",
    "BookingLedgerEvent",
    "BookingDisposition",
    "SlotInventory",
    "InventorySeed",
    "BookingConfirmationFault",
    "SlotOversellFault",
    "BookingRequestFault",
]
