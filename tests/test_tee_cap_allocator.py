from __future__ import annotations

import unittest

from golf_tee_rank.course_rank_versioner.contracts import (
    CourseEpochSpec,
    DewDecayParams,
    GreenRuleParams,
    ParSpreadParams,
    TeeQuotaParams,
)
from golf_tee_rank.dew_window_decay import DewWindowDecayService
from golf_tee_rank.fairway_utility_scorer import FairwayUtilityScorerService, TeeSlotCandidate
from golf_tee_rank.green_open_reranker import GreenOpenRerankerService
from golf_tee_rank.par_tier_spread import ParTierSpreadService
from golf_tee_rank.tee_cap_allocator import TeeCapAllocatorService


def _spread_positions(blocks: list[str], now_ts: int = 1733382000):
    scorer = FairwayUtilityScorerService()
    dew = DewWindowDecayService()
    reranker = GreenOpenRerankerService()
    spread = ParTierSpreadService()
    slots = [
        TeeSlotCandidate.from_payload(
            {
                "tee_id": f"tee_{i}",
                "course_loop": "north_18",
                "tee_block": blk,
                "par_tier": ("championship", "resort", "executive")[i % 3],
                "tee_ts": now_ts + 3600 + i * 600,
                "open_spots": 4,
                "booking_cvr_prior": 0.34 - i * 0.01,
                "handicap_slope_fit": 0.85,
                "pace_of_play_score": 0.85,
                "green_fee_value": 0.80,
                "weather_comfort": 0.85,
                "cart_friction": 0.15,
            }
        )
        for i, blk in enumerate(blocks)
    ]
    open_out = reranker.filter_and_rerank(dew.evaluate_tee_windows(scorer.score_tee_batch(slots), now_ts=now_ts, windows=[])).open_candidates
    return spread.spread_tiers(open_out).positions


class TestTeeCapAllocator(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = TeeCapAllocatorService()

    def test_hamilton_tee_quota_conserves_exact_total_across_equal_thirds(self) -> None:
        # splitting 8 slots equally across 3 tee blocks must conserve sum == 8 without rounding drift
        plan = self.svc.plan_quotas(
            total_slots=8,
            block_ratios={"morning_prime": 1.0, "midday_flow": 1.0, "twilight_value": 1.0},
        )
        self.assertTrue(plan.conservation_ok)
        self.assertEqual(plan.assigned_total, 8)
        self.assertEqual(sorted(b.assigned_slots for b in plan.block_caps.values()), [2, 3, 3])

    def test_quota_conservation_holds_across_prime_sheet_sizes(self) -> None:
        # exact Fraction arithmetic guarantees assigned_total == total_slots for any sheet size
        ratios = {"morning_prime": 0.45, "midday_flow": 0.35, "twilight_value": 0.20}
        for cap in (1, 2, 5, 7, 11, 17, 23):
            plan = self.svc.plan_quotas(total_slots=cap, block_ratios=ratios)
            self.assertTrue(plan.conservation_ok)
            self.assertEqual(plan.assigned_total, cap)

    def test_zero_slots_returns_conserved_empty_plan(self) -> None:
        plan = self.svc.plan_quotas(total_slots=0, block_ratios={"morning_prime": 0.6, "twilight_value": 0.4})
        self.assertTrue(plan.conservation_ok)
        self.assertEqual(plan.assigned_total, 0)

    def test_allocate_positions_respects_caps_and_backfills_missing_blocks(self) -> None:
        positions = _spread_positions(["morning_prime", "morning_prime", "morning_prime", "morning_prime", "midday_flow"])
        spec = CourseEpochSpec(
            "pebble_ridge_links", 1, "hk1", {"booking_cvr_prior": 1.0}, 1.3, 4.5, 0.12,
            DewDecayParams(7, 11, 180.0, 0.35), GreenRuleParams({}), ParSpreadParams(3, 1, 0.25),
            TeeQuotaParams(4, {"morning_prime": 0.5, "midday_flow": 0.25, "twilight_value": 0.25}),
        )
        res = self.svc.allocate_positions(positions, epoch_spec=spec, slot_limit=4)
        self.assertEqual(len(res.final_positions), 4)
        self.assertGreaterEqual(res.backfilled_count, 1)
        self.assertEqual([p.slot_rank for p in res.final_positions], [1, 2, 3, 4])

    def test_empty_positions_allocation_is_safe(self) -> None:
        res = self.svc.allocate_positions([], slot_limit=5)
        self.assertEqual(res.final_positions, [])
        self.assertEqual(res.quota_plan.assigned_total, 0)

    def test_config_hash_invalidation_clears_cached_quota_plan(self) -> None:
        # invalidation callback drops cached quota schedule when config_hash changes
        positions = _spread_positions(["morning_prime", "midday_flow", "twilight_value"])
        spec = CourseEpochSpec(
            "pebble_ridge_links", 1, "hk_old", {"booking_cvr_prior": 1.0}, 1.3, 4.5, 0.12,
            DewDecayParams(7, 11, 180.0, 0.35), GreenRuleParams({}), ParSpreadParams(3, 1, 0.25),
            TeeQuotaParams(3, {"morning_prime": 0.4, "midday_flow": 0.4, "twilight_value": 0.2}),
        )
        self.svc.allocate_positions(positions, epoch_spec=spec, slot_limit=3)
        self.assertEqual(self.svc.cached_hash, "hk_old")
        self.svc.on_epoch_invalidated("hk_new")
        self.assertEqual(self.svc.cached_hash, "")
        self.assertEqual(self.svc.invalidation_counter, 2)


if __name__ == "__main__":
    unittest.main()
