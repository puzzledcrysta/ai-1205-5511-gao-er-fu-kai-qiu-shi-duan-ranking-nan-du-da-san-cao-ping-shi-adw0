from __future__ import annotations

from dataclasses import dataclass, field

from golf_tee_rank.green_open_reranker.contracts import GreenOpenCandidate


@dataclass(frozen=True)
class SpreadTeePosition:
    slot_rank: int
    candidate: GreenOpenCandidate
    spread_score: float
    tier_window_hits: int
    penalty_applied: bool


@dataclass(frozen=True)
class ParSpreadSchedule:
    positions: list[SpreadTeePosition]
    tier_distribution: dict[str, int] = field(default_factory=dict)
    epoch_num: int = 0
    config_hash: str = ""
