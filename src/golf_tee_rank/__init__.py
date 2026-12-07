from __future__ import annotations

import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from golf_tee_rank.core.tee_sqlite_vault import TeeVaultStore, load_json_dict
from golf_tee_rank.booking_confirmation.service import BookingConfirmationService
from golf_tee_rank.course_rank_versioner.service import CourseRankVersionerService
from golf_tee_rank.dew_window_decay.service import DewWindowDecayService
from golf_tee_rank.fairway_utility_scorer.service import FairwayUtilityScorerService
from golf_tee_rank.golf_rerank_ledger.service import GolfRerankLedgerService
from golf_tee_rank.green_open_reranker.service import GreenOpenRerankerService
from golf_tee_rank.par_tier_spread.service import ParTierSpreadService
from golf_tee_rank.tee_cap_allocator.service import TeeCapAllocatorService


def locate_defaults_json() -> Path:
    custom = os.environ.get("GOLF_TEE_DEFAULTS")
    if custom:
        return Path(custom)
    return Path(__file__).resolve().parents[2] / "configs" / "tee_rank_defaults.json"


def locate_samples_folder() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


class GolfTeeCoordinator:
    """Top-level coordinator wiring all 7 golf tee ranking modules and cache invalidations."""

    def __init__(
        self,
        sqlite_path: Path | str,
        snapshot_path: Path | str,
        defaults_path: Path | str | None = None,
    ) -> None:
        self.vault = TeeVaultStore(sqlite_path)
        self.versioner = CourseRankVersionerService(self.vault, snapshot_path)
        self.utility_scorer = FairwayUtilityScorerService()
        self.dew_decay = DewWindowDecayService()
        self.open_reranker = GreenOpenRerankerService()
        self.par_spread = ParTierSpreadService()
        self.tee_allocator = TeeCapAllocatorService()
        self.ledger = GolfRerankLedgerService(self.vault)
        # 第八个子系统：开球重排入口上的订场确认 / 四人组留位裁定 / 霜冻账本。
        self.booking = BookingConfirmationService(self.vault)
        # 命名别名，便于按 booking_service / booking_confirmation 等习惯访问。
        self.booking_service = self.booking
        self.booking_confirmation = self.booking
        self.booking_confirmation_service = self.booking

        self.versioner.attach_invalidation_hook(self.dew_decay.on_epoch_invalidated)
        self.versioner.attach_invalidation_hook(self.par_spread.on_epoch_invalidated)
        self.versioner.attach_invalidation_hook(self.tee_allocator.on_epoch_invalidated)

        cfg_file = Path(defaults_path) if defaults_path is not None else locate_defaults_json()
        self.versioner.seed_from_json(cfg_file)

    def rerank_tee_sheet(
        self,
        sheet_payload: dict[str, Any],
        course_id: str = "pebble_ridge_links",
        persist_ledger: bool = True,
    ) -> dict[str, Any]:
        spec = self.versioner.active_epoch(course_id)
        sheet_id = str(sheet_payload.get("sheet_id", "sheet-adhoc"))
        now_ts = int(sheet_payload.get("now_ts", 0))
        slot_limit = int(sheet_payload.get("sheet_slots", spec.tee_quotas.sheet_slots))
        relevant_ids = [str(x) for x in sheet_payload.get("relevant_tee_ids", [])]

        slots = self.utility_scorer.parse_tee_slots(list(sheet_payload.get("tee_slots", [])))
        windows = self.dew_decay.parse_windows(list(sheet_payload.get("maintenance_windows", [])))

        # ---- 开球重排入口：先登记重排表基线余位，再办好随表带入的订场确认 ----
        # 基线只在首次同步时落账；之后以订场账本中的已确认 / 留位占用为准。
        self.booking.sync_inventory(slots, course_id=spec.course_id, now_ts=now_ts)

        embedded_bookings_raw = (
            sheet_payload.get("bookings")
            or sheet_payload.get("booking_confirmations")
            or sheet_payload.get("booking_requests")
            or sheet_payload.get("confirmation_requests")
            or sheet_payload.get("confirmations")
            or sheet_payload.get("booking")
            or []
        )
        if isinstance(embedded_bookings_raw, dict):
            embedded_bookings = [embedded_bookings_raw]
        else:
            embedded_bookings = list(embedded_bookings_raw)
        booking_receipts = [
            self.booking.confirm_booking(item, course_id=spec.course_id)
            for item in embedded_bookings
        ]

        # 已确认订场先扣减实际余位；四人组留位裁定基于该真实余位进行。
        slots, _availability_after_bookings = self.booking.apply_actual_remaining(
            slots, course_id=spec.course_id, now_ts=now_ts
        )

        group_hold_payload = (
            sheet_payload.get("group_hold")
            or sheet_payload.get("group_hold_request")
            or sheet_payload.get("group_hold_review")
            or sheet_payload.get("group_holds")
            or sheet_payload.get("group_hold_arbitration")
        )
        group_hold_results: list[dict[str, Any]] = []
        if isinstance(group_hold_payload, list):
            hold_requests = group_hold_payload
        elif isinstance(group_hold_payload, dict):
            hold_requests = [group_hold_payload]
        else:
            hold_requests = []
        for hold_raw in hold_requests:
            hold_doc = dict(hold_raw)
            # 未显式给候选时段时，用当前实际余位构造裁定选项，
            # 让“离开球多久 / 有没有别的时段”的裁定直接作用于本重排表。
            if not any(key in hold_doc for key in ("options", "slots", "tee_slots", "candidates")):
                hold_doc["options"] = [
                    {
                        "tee_id": slot.tee_id,
                        "tee_ts": slot.tee_ts,
                        "remaining_spots": slot.open_spots,
                        "par_tier": slot.par_tier,
                        "course_loop": slot.course_loop,
                    }
                    for slot in slots
                ]
            hold_result = self.booking.adjudicate_group_hold(hold_doc, course_id=spec.course_id, now_ts=now_ts)
            group_hold_results.append(hold_result.to_dict())

        # 留位冻结后再次回写实际余位：被整组保留的槽位不再作为可售余位进入
        # 果岭开放过滤、难度打散与排序。
        slots, availability_report = self.booking.apply_actual_remaining(
            slots, course_id=spec.course_id, now_ts=now_ts
        )
        held_reserved_ids = {
            item["tee_id"]
            for item in availability_report
            if int(item.get("held_spots", 0)) > 0 and int(item.get("remaining_spots", 0)) == 0
        }

        scored = self.utility_scorer.score_tee_batch(slots, epoch_spec=spec)
        decayed = self.dew_decay.evaluate_tee_windows(scored, now_ts=now_ts, windows=windows, epoch_spec=spec)
        open_outcome = self.open_reranker.filter_and_rerank(decayed, epoch_spec=spec)
        spread_sched = self.par_spread.spread_tiers(open_outcome.open_candidates, epoch_spec=spec, limit=slot_limit)
        cap_result = self.tee_allocator.allocate_positions(spread_sched.positions, epoch_spec=spec, slot_limit=slot_limit)

        bucket_metrics, ledger_seq = self.ledger.record_bucket_eval(
            sheet_id=sheet_id,
            course_id=spec.course_id,
            positions=cap_result.final_positions,
            closed_count=len(open_outcome.closed_candidates),
            relevant_ids=relevant_ids,
            epoch_num=spec.epoch_num,
            config_hash=spec.config_hash,
            top_k=slot_limit,
            persist=persist_ledger,
        )

        ranked_tees = [
            {
                "rank": pos.slot_rank,
                "tee_id": pos.candidate.tee_eval.scored.slot.tee_id,
                "course_loop": pos.candidate.tee_eval.scored.slot.course_loop,
                "tee_block": pos.candidate.tee_eval.scored.slot.tee_block,
                "par_tier": pos.candidate.tee_eval.scored.slot.par_tier,
                "minutes_from_now": pos.candidate.tee_eval.minutes_from_now,
                "remaining_spots": pos.candidate.tee_eval.scored.slot.open_spots,
                "calibrated_prob": pos.candidate.tee_eval.scored.calibrated_prob,
                "ood_blocked": pos.candidate.tee_eval.scored.ood_blocked,
                "guard_note": pos.candidate.tee_eval.scored.guard_note,
                "spread_score": pos.spread_score,
                "dominant_rule": pos.candidate.arbitration.dominant_rule if pos.candidate.arbitration else None,
            }
            for pos in cap_result.final_positions
        ]
        closed_tees = []
        for c in open_outcome.closed_candidates:
            tee_id = c.tee_eval.scored.slot.tee_id
            reason = c.closed_reason
            entry: dict[str, Any] = {
                "tee_id": tee_id,
                "closed_reason": reason,
                "blackout_label": c.tee_eval.blackout_label,
                "remaining_spots": c.tee_eval.scored.slot.open_spots,
            }
            # 余位为 0 且全部由活跃整组留位冻结时，给出可审计的留位原因码。
            if reason == "no_open_spots" and tee_id in held_reserved_ids:
                inv = next((item for item in availability_report if item["tee_id"] == tee_id), {})
                entry["closed_reason"] = "group_hold_reserved"
                entry["hold_spots"] = int(inv.get("held_spots", 0))
            closed_tees.append(entry)
        return {
            "sheet_id": sheet_id,
            "course_id": spec.course_id,
            "epoch_num": spec.epoch_num,
            "config_hash": spec.config_hash,
            "ledger_seq": ledger_seq,
            "ranked_tees": ranked_tees,
            "closed_tees": closed_tees,
            "block_counts": cap_result.block_counts,
            "quota_conservation_ok": cap_result.quota_plan.conservation_ok,
            "block_allocations": {k: v.assigned_slots for k, v in cap_result.quota_plan.block_caps.items()},
            "bucket_metrics": asdict(bucket_metrics),
            "booking_confirmations": [r.to_dict() for r in booking_receipts],
            "group_hold_results": group_hold_results,
            "availability": availability_report,
            "actual_remaining_applied": True,
            "cache_invalidations": {
                "dew_decay": self.dew_decay.invalidation_counter,
                "par_spread": self.par_spread.invalidation_counter,
                "tee_allocator": self.tee_allocator.invalidation_counter,
            },
        }

    def run_fixture(self, filename: str) -> dict[str, Any]:
        payload = load_json_dict(locate_samples_folder() / filename)
        return self.rerank_tee_sheet(payload)

    # ---- 订场确认子系统的协调层快捷委托（供 CLI / HTTP / 测试使用） ----

    def confirm_booking(self, request: Any = None, **kwargs: Any):
        return self.booking.confirm_booking(request, **kwargs)

    def adjudicate_group_hold(self, request: Any = None, **kwargs: Any):
        return self.booking.adjudicate_group_hold(request, **kwargs)

    def disrupt_frost(self, request: Any = None, **kwargs: Any):
        return self.booking.disrupt_frost(request, **kwargs)

    def booking_trail(self, booking_id: str):
        return self.booking.booking_trail(booking_id)

    def booking_ledger(self, limit: int = 50):
        return self.booking.booking_ledger(limit=limit)


__all__ = [
    "GolfTeeCoordinator",
    "BookingConfirmationService",
    "locate_defaults_json",
    "locate_samples_folder",
]
