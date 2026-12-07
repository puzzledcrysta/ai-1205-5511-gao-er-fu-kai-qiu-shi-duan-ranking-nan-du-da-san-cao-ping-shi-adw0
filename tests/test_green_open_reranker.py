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
from golf_tee_rank.green_open_reranker import GreenOpenRerankerService


def _make_evals(specs: list[tuple[str, int, int, bool, bool]], now_ts: int = 1733382000, windows=None):
    scorer = FairwayUtilityScorerService()
    dew = DewWindowDecayService()
    slots = [
        TeeSlotCandidate.from_payload(
            {
                "tee_id": tid,
                "course_loop": "north_18",
                "tee_block": "morning_prime",
                "par_tier": "championship",
                "tee_ts": tee_ts,
                "open_spots": spots,
                "frost_hold": frost,
                "cart_path_only": cpo,
                "booking_cvr_prior": 0.30,
                "handicap_slope_fit": 0.85,
                "pace_of_play_score": 0.85,
                "green_fee_value": 0.80,
                "weather_comfort": 0.85,
                "cart_friction": 0.20,
            }
        )
        for tid, tee_ts, spots, frost, cpo in specs
    ]
    return dew.evaluate_tee_windows(scorer.score_tee_batch(slots), now_ts=now_ts, windows=windows or [])


class TestGreenOpenReranker(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = GreenOpenRerankerService()
        self.now_ts = 1733382000

    def test_multi_rule_priority_resolution_is_order_independent(self) -> None:
        # reordering rule_weights dict or shuffling candidate list yields identical ranking & arbitrations
        evals = _make_evals(
            [
                ("t_prime_cpo", 1733385600, 4, False, True),
                ("t_clean", 1733389200, 4, False, False),
                ("t_frost", 1733392800, 4, True, False),
            ]
        )
        spec_a = CourseEpochSpec(
            "pebble_ridge_links", 1, "h1", {"booking_cvr_prior": 1.0}, 1.3, 4.5, 0.12,
            DewDecayParams(7, 11, 180.0, 0.35),
            GreenRuleParams({"maintenance_blackout": 120, "frost_delay_hold": 95, "prime_dew_bonus": 70, "cart_path_penalty": 45}),
            ParSpreadParams(3, 1, 0.25),
            TeeQuotaParams(9, {"morning_prime": 1.0}),
        )
        spec_b = CourseEpochSpec(
            "pebble_ridge_links", 1, "h1", {"booking_cvr_prior": 1.0}, 1.3, 4.5, 0.12,
            DewDecayParams(7, 11, 180.0, 0.35),
            GreenRuleParams({"cart_path_penalty": 45, "prime_dew_bonus": 70, "frost_delay_hold": 95, "maintenance_blackout": 120}),
            ParSpreadParams(3, 1, 0.25),
            TeeQuotaParams(9, {"morning_prime": 1.0}),
        )
        out_a = self.svc.filter_and_rerank(evals, epoch_spec=spec_a)
        out_b = self.svc.filter_and_rerank(list(reversed(evals)), epoch_spec=spec_b)
        self.assertEqual(
            [c.tee_eval.scored.slot.tee_id for c in out_a.open_candidates],
            [c.tee_eval.scored.slot.tee_id for c in out_b.open_candidates],
        )
        self.assertEqual(out_a.arbitrations, out_b.arbitrations)

    def test_dominant_rule_uses_highest_priority_when_prime_and_cpo_collide(self) -> None:
        # prime_dew_bonus (70) beats cart_path_penalty (45) deterministically
        evals = _make_evals([("t_both", 1733385600, 4, False, True)])
        out = self.svc.filter_and_rerank(evals)
        self.assertEqual(len(out.arbitrations), 1)
        self.assertEqual(out.arbitrations[0].dominant_rule, "prime_dew_bonus")
        self.assertEqual(out.arbitrations[0].matched_rules, ("prime_dew_bonus", "cart_path_penalty"))

    def test_frost_hold_and_zero_open_spots_excluded_to_closed(self) -> None:
        evals = _make_evals(
            [
                ("t_frost", 1733392800, 4, True, False),
                ("t_full", 1733396400, 0, False, False),
                ("t_open", 1733400000, 3, False, False),
            ]
        )
        out = self.svc.filter_and_rerank(evals)
        self.assertEqual([c.tee_eval.scored.slot.tee_id for c in out.open_candidates], ["t_open"])
        closed_reasons = {c.tee_eval.scored.slot.tee_id: c.closed_reason for c in out.closed_candidates}
        self.assertEqual(closed_reasons["t_frost"], "frost_hold")
        self.assertEqual(closed_reasons["t_full"], "no_open_spots")

    def test_maintenance_blackout_excluded_with_reason(self) -> None:
        wins = [MaintenanceWindow("aerify", 1733390000, 1733394000)]
        evals = _make_evals([("t_maint", 1733392000, 4, False, False)], windows=wins)
        out = self.svc.filter_and_rerank(evals)
        self.assertEqual(out.open_candidates, [])
        self.assertEqual(out.closed_candidates[0].closed_reason, "maintenance_blackout")

    def test_cart_path_only_reduces_score_relative_to_clean_slot(self) -> None:
        evals = _make_evals(
            [
                ("clean", 1733407200, 4, False, False),
                ("cpo", 1733407200, 4, False, True),
            ]
        )
        out = self.svc.filter_and_rerank(evals)
        self.assertEqual([c.tee_eval.scored.slot.tee_id for c in out.open_candidates], ["clean", "cpo"])

    def test_empty_input_returns_empty_outcome(self) -> None:
        out = self.svc.filter_and_rerank([])
        self.assertEqual(out.open_candidates, [])
        self.assertEqual(out.closed_candidates, [])


if __name__ == "__main__":
    unittest.main()
