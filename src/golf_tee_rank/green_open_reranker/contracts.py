from __future__ import annotations

from dataclasses import dataclass, field

from golf_tee_rank.dew_window_decay.contracts import DewDecayEvaluation


@dataclass(frozen=True)
class TeeRuleArbitration:
    tee_id: str
    matched_rules: tuple[str, ...]
    dominant_rule: str
    dominant_weight: int
    adjustment_note: str


@dataclass(frozen=True)
class GreenOpenCandidate:
    tee_eval: DewDecayEvaluation
    green_open: bool
    closed_reason: str
    arbiter_score: float
    arbitration: TeeRuleArbitration | None = None


@dataclass(frozen=True)
class GreenRerankOutcome:
    open_candidates: list[GreenOpenCandidate]
    closed_candidates: list[GreenOpenCandidate]
    arbitrations: list[TeeRuleArbitration] = field(default_factory=list)
