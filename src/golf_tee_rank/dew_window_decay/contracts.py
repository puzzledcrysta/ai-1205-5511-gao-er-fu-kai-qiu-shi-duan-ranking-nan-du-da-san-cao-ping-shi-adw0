from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from golf_tee_rank.fairway_utility_scorer.contracts import ScoredTeeSlot


@dataclass(frozen=True)
class MaintenanceWindow:
    label: str
    start_ts: int
    end_ts: int

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "MaintenanceWindow":
        start_ts = int(raw.get("start_ts", 0))
        end_ts = int(raw.get("end_ts", start_ts))
        return cls(label=str(raw.get("label", "turf_maint")), start_ts=start_ts, end_ts=end_ts)

    def blocks_instant(self, instant_ts: int) -> bool:
        return self.start_ts <= instant_ts < self.end_ts


@dataclass(frozen=True)
class DewDecayEvaluation:
    scored: ScoredTeeSlot
    minutes_from_now: float
    in_maintenance_blackout: bool
    blackout_label: str
    past_tee_time: bool
    dew_decay_factor: float
    decayed_utility_score: float
    config_hash: str
