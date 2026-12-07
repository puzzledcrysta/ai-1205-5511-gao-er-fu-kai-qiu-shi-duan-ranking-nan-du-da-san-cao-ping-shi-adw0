from __future__ import annotations

from golf_tee_rank.course_rank_versioner.contracts import CourseEpochSpec, TeeQuotaParams
from golf_tee_rank.par_tier_spread.contracts import SpreadTeePosition
from golf_tee_rank.tee_cap_allocator.contracts import TeeCapAllocationResult, TeeSheetQuotaPlan
from golf_tee_rank.tee_cap_allocator.hamilton_tee_quota import HamiltonTeeQuotaAllocator


class TeeCapAllocatorService:
    """Public service for tee-sheet block quota allocation and conservation."""

    def __init__(self) -> None:
        self._allocator = HamiltonTeeQuotaAllocator()

    @property
    def invalidation_counter(self) -> int:
        return self._allocator.invalidation_counter

    @property
    def cached_hash(self) -> str:
        return self._allocator._cache_key[1] if self._allocator._cache_key else ""

    def on_epoch_invalidated(self, new_config_hash: str) -> None:
        self._allocator.invalidate_for_hash(new_config_hash)

    def plan_quotas(
        self,
        total_slots: int,
        block_ratios: dict[str, float],
        epoch_num: int = 0,
        config_hash: str = "adhoc",
    ) -> TeeSheetQuotaPlan:
        return self._allocator.compute_exact_quotas(
            total_slots=total_slots,
            block_ratios=block_ratios,
            epoch_num=epoch_num,
            config_hash=config_hash,
        )

    def allocate_positions(
        self,
        positions: list[SpreadTeePosition],
        epoch_spec: CourseEpochSpec | None = None,
        slot_limit: int | None = None,
    ) -> TeeCapAllocationResult:
        if epoch_spec is not None:
            params = epoch_spec.tee_quotas
            epoch_num = epoch_spec.epoch_num
            cfg_hash = epoch_spec.config_hash
        else:
            params = TeeQuotaParams(
                sheet_slots=9,
                block_ratios={"morning_prime": 0.45, "midday_flow": 0.35, "twilight_value": 0.20},
            )
            epoch_num = 0
            cfg_hash = "default"
        return self._allocator.allocate_sheet(
            positions=positions,
            params=params,
            epoch_num=epoch_num,
            config_hash=cfg_hash,
            slot_limit=slot_limit,
        )
