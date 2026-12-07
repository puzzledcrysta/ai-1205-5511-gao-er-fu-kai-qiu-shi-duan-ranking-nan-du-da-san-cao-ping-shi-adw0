from __future__ import annotations

from golf_tee_rank.course_rank_versioner.contracts import CourseEpochSpec, ParSpreadParams
from golf_tee_rank.green_open_reranker.contracts import GreenOpenCandidate
from golf_tee_rank.par_tier_spread.contracts import ParSpreadSchedule
from golf_tee_rank.par_tier_spread.difficulty_spread import ParDifficultySpreadEngine


class ParTierSpreadService:
    """Public service for spreading golf tee difficulty tiers across ranking positions."""

    def __init__(self) -> None:
        self._engine = ParDifficultySpreadEngine()

    @property
    def invalidation_counter(self) -> int:
        return self._engine.invalidation_counter

    @property
    def cached_hash(self) -> str:
        return self._engine._cache_token[1] if self._engine._cache_token else ""

    def on_epoch_invalidated(self, new_config_hash: str) -> None:
        self._engine.invalidate_for_hash(new_config_hash)

    def spread_tiers(
        self,
        open_candidates: list[GreenOpenCandidate],
        epoch_spec: CourseEpochSpec | None = None,
        limit: int | None = None,
    ) -> ParSpreadSchedule:
        if epoch_spec is not None:
            params = epoch_spec.par_spread
            epoch_num = epoch_spec.epoch_num
            cfg_hash = epoch_spec.config_hash
        else:
            params = ParSpreadParams(3, 1, 0.28)
            epoch_num = 0
            cfg_hash = "default"
        return self._engine.arrange(
            open_candidates=open_candidates,
            params=params,
            epoch_num=epoch_num,
            config_hash=cfg_hash,
            limit=limit,
        )
