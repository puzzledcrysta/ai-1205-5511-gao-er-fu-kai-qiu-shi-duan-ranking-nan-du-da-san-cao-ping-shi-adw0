from __future__ import annotations

from typing import Any

from golf_tee_rank.course_rank_versioner.contracts import CourseEpochSpec
from golf_tee_rank.fairway_utility_scorer.contracts import (
    BookingCalibrationSummary,
    ScoredTeeSlot,
    TeeSlotCandidate,
)
from golf_tee_rank.fairway_utility_scorer.utility_kernel import (
    FairwayUtilityKernel,
    decimal_softmax_oracle,
    max_shift_softmax,
)


class FairwayUtilityScorerService:
    """Public service for tee-time utility scoring, softmax stability, and OOD checks."""

    def __init__(self) -> None:
        self._kernel = FairwayUtilityKernel()

    def parse_tee_slots(self, raw_slots: list[dict[str, Any]]) -> list[TeeSlotCandidate]:
        return [TeeSlotCandidate.from_payload(item) for item in raw_slots]

    def score_single_tee(
        self,
        slot: TeeSlotCandidate,
        epoch_spec: CourseEpochSpec | None = None,
    ) -> ScoredTeeSlot:
        if epoch_spec is not None:
            return self._kernel.evaluate_single(
                slot,
                weights=epoch_spec.utility_weights,
                temperature=epoch_spec.softmax_temperature,
                ood_radius_limit=epoch_spec.ood_radius_limit,
                confidence_floor=epoch_spec.confidence_floor,
            )
        return self._kernel.evaluate_single(slot)

    def score_tee_batch(
        self,
        slots: list[TeeSlotCandidate],
        epoch_spec: CourseEpochSpec | None = None,
    ) -> list[ScoredTeeSlot]:
        return [self.score_single_tee(slot, epoch_spec=epoch_spec) for slot in slots]

    def calibrate_booking_logits(self, observations: list[dict[str, Any]]) -> BookingCalibrationSummary:
        return self._kernel.calibrate_observations(observations)

    def stable_softmax(self, logits: list[float], tau: float = 1.0) -> list[float]:
        return max_shift_softmax(logits, tau=tau)

    def reference_softmax(self, logits: list[float], tau: float = 1.0) -> list[float]:
        return decimal_softmax_oracle(logits, tau=tau)
