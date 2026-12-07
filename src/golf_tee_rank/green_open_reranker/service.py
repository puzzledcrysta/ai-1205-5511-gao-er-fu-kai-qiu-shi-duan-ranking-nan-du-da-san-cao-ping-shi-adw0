from __future__ import annotations

from golf_tee_rank.course_rank_versioner.contracts import CourseEpochSpec
from golf_tee_rank.dew_window_decay.contracts import DewDecayEvaluation
from golf_tee_rank.green_open_reranker.contracts import GreenRerankOutcome
from golf_tee_rank.green_open_reranker.open_slot_arbiter import OpenSlotArbiter


class GreenOpenRerankerService:
    """Public service for green-open filtering and deterministic tee rule arbitration."""

    def __init__(self) -> None:
        self._arbiter = OpenSlotArbiter()

    def filter_and_rerank(
        self,
        dew_evaluations: list[DewDecayEvaluation],
        epoch_spec: CourseEpochSpec | None = None,
    ) -> GreenRerankOutcome:
        params = epoch_spec.green_rules if epoch_spec is not None else None
        return self._arbiter.rerank(dew_evaluations, params=params)
