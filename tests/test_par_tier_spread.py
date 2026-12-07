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


def _open_candidates(specs: list[tuple[str, str, float]], now_ts: int = 1733382000):
    scorer = FairwayUtilityScorerService()
    dew = DewWindowDecayService()
    reranker = GreenOpenRerankerService()
    slots = [
        TeeSlotCandidate.from_payload(
            {
                "tee_id": tid,
                "course_loop": "north_18",
                "tee_block": "morning_prime",
                "par_tier": tier,
                "tee_ts": now_ts + 3600 + idx * 600,
                "open_spots": 4,
                "booking_cvr_prior": cvr,
                "handicap_slope_fit": 0.85,
                "pace_of_play_score": 0.85,
                "green_fee_value": 0.80,
                "weather_comfort": 0.85,
                "cart_friction": 0.15,
            }
        )
        for idx, (tid, tier, cvr) in enumerate(specs)
    ]
    return reranker.filter_and_rerank(dew.evaluate_tee_windows(scorer.score_tee_batch(slots), now_ts=now_ts, windows=[])).open_candidates


def _epoch(epoch_num: int, cfg_hash: str, penalty: float = 0.35):
    return CourseEpochSpec(
        "pebble_ridge_links", epoch_num, cfg_hash, {"booking_cvr_prior": 1.0}, 1.3, 4.5, 0.12,
        DewDecayParams(7, 11, 180.0, 0.35),
        GreenRuleParams({}),
        ParSpreadParams(3, 1, penalty),
        TeeQuotaParams(9, {"morning_prime": 1.0}),
    )


class TestParTierSpread(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = ParTierSpreadService()

    def test_spread_breaks_consecutive_championship_cluster(self) -> None:
        cands = _open_candidates(
            [
                ("c1", "championship", 0.35),
                ("c2", "championship", 0.34),
                ("c3", "championship", 0.33),
                ("r1", "resort", 0.31),
            ]
        )
        sched = self.svc.spread_tiers(cands, epoch_spec=_epoch(1, "h1", penalty=0.45))
        tiers = [p.candidate.tee_eval.scored.slot.par_tier for p in sched.positions]
        self.assertEqual(tiers[:2], ["championship", "resort"])
        self.assertTrue(any(p.penalty_applied for p in sched.positions))

    def test_tier_distribution_counts_all_selected_items(self) -> None:
        cands = _open_candidates([("a", "championship", 0.3), ("b", "resort", 0.28), ("c", "executive", 0.25)])
        sched = self.svc.spread_tiers(cands)
        self.assertEqual(sched.tier_distribution, {"championship": 1, "resort": 1, "executive": 1})

    def test_limit_truncates_schedule_cleanly(self) -> None:
        cands = _open_candidates([("a", "championship", 0.3), ("b", "resort", 0.28), ("c", "executive", 0.25)])
        sched = self.svc.spread_tiers(cands, limit=2)
        self.assertEqual(len(sched.positions), 2)
        self.assertEqual([p.slot_rank for p in sched.positions], [1, 2])

    def test_empty_candidates_produces_empty_schedule(self) -> None:
        sched = self.svc.spread_tiers([])
        self.assertEqual(sched.positions, [])
        self.assertEqual(sched.tier_distribution, {})

    def test_epoch_hash_invalidation_clears_penalty_cache(self) -> None:
        # config_hash change forces par_tier_spread cache invalidation & recomputation
        cands = _open_candidates([("a", "championship", 0.3), ("b", "resort", 0.28)])
        self.svc.spread_tiers(cands, epoch_spec=_epoch(1, "hash_a", penalty=0.25))
        self.assertEqual(self.svc.cached_hash, "hash_a")
        self.svc.on_epoch_invalidated("hash_b")
        self.assertEqual(self.svc.cached_hash, "")
        self.assertEqual(self.svc.invalidation_counter, 2)

    def test_zero_penalty_preserves_pure_arbiter_order(self) -> None:
        cands = _open_candidates([("c1", "championship", 0.36), ("c2", "championship", 0.34), ("r1", "resort", 0.22)])
        sched = self.svc.spread_tiers(cands, epoch_spec=_epoch(1, "h_zero", penalty=0.0))
        self.assertEqual([p.candidate.tee_eval.scored.slot.tee_id for p in sched.positions], ["c1", "c2", "r1"])


if __name__ == "__main__":
    unittest.main()
