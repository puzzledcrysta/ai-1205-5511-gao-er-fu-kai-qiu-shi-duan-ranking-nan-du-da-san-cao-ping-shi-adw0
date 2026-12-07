from __future__ import annotations

import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from golf_tee_rank.core.tee_sqlite_vault import TeeVaultStore, load_json_dict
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
                "calibrated_prob": pos.candidate.tee_eval.scored.calibrated_prob,
                "ood_blocked": pos.candidate.tee_eval.scored.ood_blocked,
                "guard_note": pos.candidate.tee_eval.scored.guard_note,
                "spread_score": pos.spread_score,
                "dominant_rule": pos.candidate.arbitration.dominant_rule if pos.candidate.arbitration else None,
            }
            for pos in cap_result.final_positions
        ]
        closed_tees = [
            {
                "tee_id": c.tee_eval.scored.slot.tee_id,
                "closed_reason": c.closed_reason,
                "blackout_label": c.tee_eval.blackout_label,
            }
            for c in open_outcome.closed_candidates
        ]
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
            "cache_invalidations": {
                "dew_decay": self.dew_decay.invalidation_counter,
                "par_spread": self.par_spread.invalidation_counter,
                "tee_allocator": self.tee_allocator.invalidation_counter,
            },
        }

    def run_fixture(self, filename: str) -> dict[str, Any]:
        payload = load_json_dict(locate_samples_folder() / filename)
        return self.rerank_tee_sheet(payload)


__all__ = [
    "GolfTeeCoordinator",
    "locate_defaults_json",
    "locate_samples_folder",
]
