from __future__ import annotations

import math
import unittest

from golf_tee_rank.core.tee_sqlite_vault import CorruptTeeSlotFault
from golf_tee_rank.fairway_utility_scorer import FairwayUtilityScorerService, TeeSlotCandidate


def _slot_dict(
    tee_id: str,
    cvr: float = 0.30,
    slope: float = 0.85,
    pace: float = 0.85,
    fee: float = 0.80,
) -> dict[str, object]:
    return {
        "tee_id": tee_id,
        "course_loop": "north_18",
        "tee_block": "morning_prime",
        "par_tier": "championship",
        "tee_ts": 1733389200,
        "open_spots": 4,
        "frost_hold": False,
        "cart_path_only": False,
        "booking_cvr_prior": cvr,
        "handicap_slope_fit": slope,
        "pace_of_play_score": pace,
        "green_fee_value": fee,
        "weather_comfort": 0.88,
        "cart_friction": 0.15,
    }


class TestFairwayUtilityScorer(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = FairwayUtilityScorerService()

    def test_max_shift_softmax_matches_decimal_oracle_on_extreme_logits(self) -> None:
        # +/-450 logits must remain finite and match 50-digit Decimal oracle within 1e-6
        logits = [450.0, 449.2, -450.0, 447.8]
        probs = self.svc.stable_softmax(logits, tau=1.2)
        oracle = self.svc.reference_softmax(logits, tau=1.2)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        for p, o in zip(probs, oracle):
            self.assertTrue(math.isfinite(p))
            self.assertLess(abs(p - o), 1e-6)

    def test_mahalanobis_ood_radius_blocks_extreme_feature_outlier(self) -> None:
        # synthetic OOD tee slot with out-of-distribution feature spikes is blocked cleanly
        ood = TeeSlotCandidate.from_payload(_slot_dict("ood_tee", cvr=42.0, slope=30.0, pace=-18.0))
        res = self.svc.score_single_tee(ood)
        self.assertTrue(res.ood_blocked)
        self.assertEqual(res.guard_note, "ood_radius_exceeded")
        self.assertLess(res.calibrated_prob, 0.15)

    def test_temperature_calibration_lowers_booking_ece(self) -> None:
        # fitting softmax temperature reduces expected calibration error
        observations = [
            {"logits": [5.5, 1.0, 0.2], "target": 0},
            {"logits": [4.8, 2.5, 0.3], "target": 1},
            {"logits": [0.9, 5.2, 0.4], "target": 1},
            {"logits": [4.2, 2.9, 0.5], "target": 1},
            {"logits": [0.4, 0.6, 5.0], "target": 2},
            {"logits": [4.1, 2.6, 0.4], "target": 0},
            {"logits": [0.8, 4.3, 2.1], "target": 2},
            {"logits": [5.1, 1.7, 0.3], "target": 0},
        ]
        summary = self.svc.calibrate_booking_logits(observations)
        self.assertGreater(summary.fitted_temperature, 1.0)
        self.assertLess(summary.ece_calibrated, summary.ece_uncalibrated)

    def test_batch_one_vs_batch_n_utility_invariance(self) -> None:
        # scoring tee_target alone vs inside a mixed batch with OOD outlier must match identically
        target = TeeSlotCandidate.from_payload(_slot_dict("tee_target", cvr=0.31, slope=0.88))
        outlier = TeeSlotCandidate.from_payload(_slot_dict("tee_outlier", cvr=55.0, slope=40.0))
        low_item = TeeSlotCandidate.from_payload(_slot_dict("tee_low", cvr=0.05, slope=0.20))

        single = self.svc.score_single_tee(target)
        batch = self.svc.score_tee_batch([outlier, target, low_item])
        self.assertAlmostEqual(single.raw_utility, batch[1].raw_utility, places=9)
        self.assertAlmostEqual(single.calibrated_prob, batch[1].calibrated_prob, places=9)
        self.assertAlmostEqual(single.ood_distance, batch[1].ood_distance, places=9)

    def test_non_finite_feature_raises_corrupt_fault(self) -> None:
        bad = _slot_dict("bad_inf")
        bad["green_fee_value"] = float("inf")
        with self.assertRaises(CorruptTeeSlotFault):
            self.svc.parse_tee_slots([bad])

    def test_empty_softmax_returns_empty_list(self) -> None:
        self.assertEqual(self.svc.stable_softmax([]), [])


if __name__ == "__main__":
    unittest.main()
