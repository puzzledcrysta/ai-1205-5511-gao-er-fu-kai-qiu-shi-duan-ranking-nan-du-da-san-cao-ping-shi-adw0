from __future__ import annotations

from typing import Any

from golf_tee_rank.course_rank_versioner.contracts import CourseEpochSpec, DewDecayParams
from golf_tee_rank.dew_window_decay.contracts import DewDecayEvaluation, MaintenanceWindow
from golf_tee_rank.dew_window_decay.turf_window import TurfWindowDecayModel
from golf_tee_rank.fairway_utility_scorer.contracts import ScoredTeeSlot


class DewWindowDecayService:
    """Public service for maintenance blackout window checks and dew-time decay."""

    def __init__(self) -> None:
        self._model = TurfWindowDecayModel()

    @property
    def invalidation_counter(self) -> int:
        return self._model.invalidation_counter

    @property
    def cached_config_hash(self) -> str:
        return self._model._active_hash

    def on_epoch_invalidated(self, new_config_hash: str) -> None:
        self._model.invalidate_for_hash(new_config_hash)

    def parse_windows(self, raw_windows: list[dict[str, Any]]) -> list[MaintenanceWindow]:
        return [MaintenanceWindow.from_dict(item) for item in raw_windows]

    def evaluate_tee_windows(
        self,
        scored_tees: list[ScoredTeeSlot],
        now_ts: int,
        windows: list[MaintenanceWindow],
        epoch_spec: CourseEpochSpec | None = None,
    ) -> list[DewDecayEvaluation]:
        if epoch_spec is not None:
            params = epoch_spec.dew_decay
            cfg_hash = epoch_spec.config_hash
        else:
            params = DewDecayParams(7, 11, 180.0, 0.35)
            cfg_hash = "default"
        return [
            self._model.evaluate_tee(
                scored=item,
                now_ts=now_ts,
                windows=windows,
                params=params,
                config_hash=cfg_hash,
            )
            for item in scored_tees
        ]
