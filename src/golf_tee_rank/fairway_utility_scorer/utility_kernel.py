from __future__ import annotations

import math
from decimal import Decimal, getcontext

from golf_tee_rank.fairway_utility_scorer.contracts import (
    BookingCalibrationSummary,
    ScoredTeeSlot,
    TeeSlotCandidate,
)


def max_shift_softmax(values: list[float] | tuple[float, ...], tau: float = 1.0) -> list[float]:
    if not values:
        return []
    inv_tau = 1.0 / max(1e-4, float(tau))
    scaled = [float(v) * inv_tau for v in values]
    hi = max(scaled)
    weights = [math.exp(x - hi) for x in scaled]
    total = sum(weights)
    if total <= 0.0 or not math.isfinite(total):
        n = len(values)
        return [1.0 / n for _ in range(n)]
    return [w / total for w in weights]


def decimal_softmax_oracle(values: list[float] | tuple[float, ...], tau: float = 1.0) -> list[float]:
    if not values:
        return []
    getcontext().prec = 50
    inv_tau = Decimal("1") / Decimal(str(max(1e-4, float(tau))))
    scaled = [Decimal(str(v)) * inv_tau for v in values]
    hi = max(scaled)
    weights = [(x - hi).exp() for x in scaled]
    total = sum(weights)
    return [float(w / total) for w in weights]


def logistic_stable(z: float) -> float:
    if z >= 0.0:
        return 1.0 / (1.0 + math.exp(-z))
    ez = math.exp(z)
    return ez / (1.0 + ez)


class FairwayUtilityKernel:
    """Pointwise tee-slot utility scorer with Mahalanobis OOD guard and temperature calibration."""

    BASELINE_WEIGHTS: dict[str, float] = {
        "booking_cvr_prior": 1.40,
        "handicap_slope_fit": 0.85,
        "pace_of_play_score": 0.70,
        "green_fee_value": 0.65,
        "weather_comfort": 0.55,
        "cart_friction": -0.45,
    }
    IN_DIST_CENTROID: dict[str, tuple[float, float]] = {
        "booking_cvr_prior": (0.28, 0.15),
        "handicap_slope_fit": (0.82, 0.18),
        "pace_of_play_score": (0.85, 0.18),
        "green_fee_value": (0.80, 0.20),
        "weather_comfort": (0.82, 0.20),
        "cart_friction": (0.20, 0.20),
    }

    @classmethod
    def compute_ood_distance(cls, feats: dict[str, float]) -> float:
        sq_sum = 0.0
        for key, (mean_val, std_val) in cls.IN_DIST_CENTROID.items():
            z = (feats.get(key, mean_val) - mean_val) / std_val
            sq_sum += z * z
        return math.sqrt(sq_sum)

    def evaluate_single(
        self,
        slot: TeeSlotCandidate,
        weights: dict[str, float] | None = None,
        temperature: float = 1.30,
        ood_radius_limit: float = 4.50,
        confidence_floor: float = 0.12,
    ) -> ScoredTeeSlot:
        w = weights if weights else self.BASELINE_WEIGHTS
        feats = {
            "booking_cvr_prior": slot.booking_cvr_prior,
            "handicap_slope_fit": slot.handicap_slope_fit,
            "pace_of_play_score": slot.pace_of_play_score,
            "green_fee_value": slot.green_fee_value,
            "weather_comfort": slot.weather_comfort,
            "cart_friction": slot.cart_friction,
        }
        utility = sum(float(w.get(k, 0.0)) * val for k, val in feats.items())
        # Smooth synergy between pace and weather comfort
        utility += 0.14 * (slot.pace_of_play_score * slot.weather_comfort)

        ood_dist = self.compute_ood_distance(feats)
        tau = max(0.05, float(temperature))
        prob = logistic_stable(utility / tau)

        if ood_dist > ood_radius_limit or abs(utility) > 22.0:
            return ScoredTeeSlot(
                slot=slot,
                raw_utility=round(utility, 6),
                calibrated_prob=round(min(confidence_floor, 0.10), 6),
                ood_distance=round(ood_dist, 6),
                ood_blocked=True,
                guard_note="ood_radius_exceeded",
                feature_map=feats,
            )
        if prob < confidence_floor:
            return ScoredTeeSlot(
                slot=slot,
                raw_utility=round(utility, 6),
                calibrated_prob=round(confidence_floor * 0.9, 6),
                ood_distance=round(ood_dist, 6),
                ood_blocked=False,
                guard_note="below_confidence_floor",
                feature_map=feats,
            )
        return ScoredTeeSlot(
            slot=slot,
            raw_utility=round(utility, 6),
            calibrated_prob=round(prob, 6),
            ood_distance=round(ood_dist, 6),
            ood_blocked=False,
            guard_note="",
            feature_map=feats,
        )

    @staticmethod
    def measure_ece(observations: list[dict[str, object]], tau: float, bins: int = 8) -> float:
        if not observations:
            return 0.0
        buckets: list[list[tuple[float, int]]] = [[] for _ in range(max(2, bins))]
        for obs in observations:
            logits = [float(x) for x in list(obs["logits"])]
            target = int(obs["target"])
            probs = max_shift_softmax(logits, tau=tau)
            pred = max(range(len(probs)), key=lambda idx: probs[idx])
            conf = probs[pred]
            hit = 1 if pred == target else 0
            b_idx = min(len(buckets) - 1, int(conf * len(buckets)))
            buckets[b_idx].append((conf, hit))
        total = len(observations)
        ece = 0.0
        for grp in buckets:
            if not grp:
                continue
            mean_conf = sum(c for c, _ in grp) / len(grp)
            mean_acc = sum(a for _, a in grp) / len(grp)
            ece += (len(grp) / total) * abs(mean_acc - mean_conf)
        return ece

    def calibrate_observations(self, observations: list[dict[str, object]]) -> BookingCalibrationSummary:
        if not observations:
            return BookingCalibrationSummary(1.0, 0.0, 0.0, 0)
        base_ece = self.measure_ece(observations, tau=1.0)
        best_tau = 1.0
        best_ece = base_ece
        for tick in range(50, 410, 5):
            tau = tick / 100.0
            cur_ece = self.measure_ece(observations, tau=tau)
            if cur_ece < best_ece:
                best_ece = cur_ece
                best_tau = tau
        return BookingCalibrationSummary(
            fitted_temperature=round(best_tau, 4),
            ece_uncalibrated=round(base_ece, 6),
            ece_calibrated=round(best_ece, 6),
            observation_count=len(observations),
        )
