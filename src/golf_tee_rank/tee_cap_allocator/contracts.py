from __future__ import annotations

from dataclasses import dataclass, field

from golf_tee_rank.par_tier_spread.contracts import SpreadTeePosition


@dataclass(frozen=True)
class BlockCapShare:
    tee_block: str
    ratio_input: float
    exact_float: str
    assigned_slots: int


@dataclass(frozen=True)
class TeeSheetQuotaPlan:
    total_sheet_slots: int
    assigned_total: int
    conservation_ok: bool
    block_caps: dict[str, BlockCapShare]
    epoch_num: int
    config_hash: str


@dataclass(frozen=True)
class TeeCapAllocationResult:
    final_positions: list[SpreadTeePosition]
    quota_plan: TeeSheetQuotaPlan
    block_counts: dict[str, int] = field(default_factory=dict)
    backfilled_count: int = 0
