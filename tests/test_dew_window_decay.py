from __future__ import annotations

import unittest

from golf_tee_rank.course_rank_versioner.contracts import (
    CourseEpochSpec,
    DewDecayParams,
    GreenRuleParams,
    ParSpreadParams,
    TeeQuotaParams,
)
from golf_tee_rank.dew_window_decay import DewWindowDecayService, MaintenanceWindow
from golf_tee_rank.fairway_utility_scorer import FairwayUtilityScorerService, TeeSlotCandidate


def _scored_at(tee_id: str, tee_ts: int):
    scorer = FairwayUtilityScorerService()
    slot = TeeSlotCandidate.from_payload(
        {
            "tee_id": tee_id,
            "course_loop": "north_18",
            "tee_block": "morning_prime",
            "par_tier": "championship",
            "tee_ts": tee_ts,
            "open_spots": 4,
            "frost_hold": False,
            "cart_path_only": False,
            "booking_cvr_prior": 0.32,
            "handicap_slope_fit": 0.86,
            "pace_of_play_score": 0.84,
            "green_fee_value": 0.80,
            "weather_comfort": 0.88,
            "cart_friction": 0.15,
        }
    )
    return scorer.score_single_tee(slot)


class TestDewWindowDecay(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = DewWindowDecayService()
        self.now_ts = 1733382000

    def test_half_open_maintenance_window_blocks_start_and_opens_exact_end(self) -> None:
        # maintenance blackout [start_ts, end_ts) blocks start_ts and frees exact end_ts
        start_ts = self.now_ts + 1800
        end_ts = self.now_ts + 5400
        windows = [MaintenanceWindow("dew_mow", start_ts, end_ts)]
        at_start = _scored_at("t_start", start_ts)
        inside = _scored_at("t_in", start_ts + 600)
        at_end = _scored_at("t_end", end_ts)

        evals = self.svc.evaluate_tee_windows([at_start, inside, at_end], now_ts=self.now_ts, windows=windows)
        self.assertTrue(evals[0].in_maintenance_blackout)
        self.assertTrue(evals[1].in_maintenance_blackout)
        self.assertFalse(evals[2].in_maintenance_blackout)
        self.assertGreater(evals[2].decayed_utility_score, 0.0)

    def test_past_and_exact_now_tee_times_marked_past(self) -> None:
        # tee_ts <= now_ts is excluded as already elapsed
        at_now = _scored_at("t_now", self.now_ts)
        past = _scored_at("t_past", self.now_ts - 60)
        evals = self.svc.evaluate_tee_windows([at_now, past], now_ts=self.now_ts, windows=[])
        self.assertTrue(evals[0].past_tee_time)
        self.assertTrue(evals[1].past_tee_time)
        self.assertEqual(evals[0].decayed_utility_score, 0.0)

    def test_prime_hour_tee_receives_lift_over_late_afternoon(self) -> None:
        # 1733385600 is 2024-12-05 08:00 UTC (inside prime_hour [7, 11))
        prime = _scored_at("t_prime", 1733385600)
        late = _scored_at("t_late", 1733407200)
        evals = self.svc.evaluate_tee_windows([prime, late], now_ts=self.now_ts, windows=[])
        self.assertGreater(evals[0].dew_decay_factor, evals[1].dew_decay_factor)

    def test_ood_blocked_tee_receives_damped_decay_factor(self) -> None:
        scorer = FairwayUtilityScorerService()
        ood = TeeSlotCandidate.from_payload(
            {
                "tee_id": "ood",
                "course_loop": "north_18",
                "tee_block": "morning_prime",
                "par_tier": "championship",
                "tee_ts": 1733392800,
                "open_spots": 4,
                "booking_cvr_prior": 40.0,
                "handicap_slope_fit": 30.0,
                "pace_of_play_score": 0.5,
                "green_fee_value": 0.5,
                "weather_comfort": 0.5,
                "cart_friction": 0.1,
            }
        )
        ood_scored = scorer.score_single_tee(ood)
        norm_scored = _scored_at("norm", 1733392800)
        evals = self.svc.evaluate_tee_windows([norm_scored, ood_scored], now_ts=self.now_ts, windows=[])
        self.assertLess(evals[1].dew_decay_factor, evals[0].dew_decay_factor)

    def test_config_hash_invalidation_clears_stale_decay_cache(self) -> None:
        # epoch config_hash mutation invalidates cached decay curve
        item = _scored_at("t1", 1733392800)
        s1 = CourseEpochSpec(
            "pebble_ridge_links", 1, "hash_1", {"booking_cvr_prior": 1.0}, 1.3, 4.5, 0.12,
            DewDecayParams(7, 11, 180.0, 0.35), GreenRuleParams({}), ParSpreadParams(3, 1, 0.25), TeeQuotaParams(9, {"morning_prime": 1.0}),
        )
        self.svc.evaluate_tee_windows([item], now_ts=self.now_ts, windows=[], epoch_spec=s1)
        self.assertEqual(self.svc.cached_config_hash, "hash_1")
        self.svc.on_epoch_invalidated("hash_2")
        self.assertEqual(self.svc.cached_config_hash, "")
        self.assertEqual(self.svc.invalidation_counter, 2)

    def test_parse_windows_constructs_maintenance_windows(self) -> None:
        wins = self.svc.parse_windows([{"label": "topdress", "start_ts": 100, "end_ts": 200}])
        self.assertEqual(len(wins), 1)
        self.assertTrue(wins[0].blocks_instant(100))
        self.assertFalse(wins[0].blocks_instant(200))


if __name__ == "__main__":
    unittest.main()
