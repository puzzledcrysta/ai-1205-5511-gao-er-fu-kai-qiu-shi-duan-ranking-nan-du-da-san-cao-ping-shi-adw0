from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DewDecayParams:
    prime_hour_start: int
    prime_hour_end: int
    decay_half_life_min: float
    prime_lift: float

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> "DewDecayParams":
        return cls(
            prime_hour_start=int(raw.get("prime_hour_start", 7)),
            prime_hour_end=int(raw.get("prime_hour_end", 11)),
            decay_half_life_min=max(10.0, float(raw.get("decay_half_life_min", 180.0))),
            prime_lift=float(raw.get("prime_lift", 0.35)),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "prime_hour_start": self.prime_hour_start,
            "prime_hour_end": self.prime_hour_end,
            "decay_half_life_min": self.decay_half_life_min,
            "prime_lift": self.prime_lift,
        }


@dataclass(frozen=True)
class GreenRuleParams:
    rule_weights: dict[str, int] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> "GreenRuleParams":
        weights = {str(k): int(v) for k, v in dict(raw.get("rule_weights", {})).items()}
        return cls(rule_weights=weights)

    def as_dict(self) -> dict[str, Any]:
        return {"rule_weights": dict(sorted(self.rule_weights.items()))}


@dataclass(frozen=True)
class ParSpreadParams:
    window_len: int
    max_same_tier: int
    tier_penalty: float

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> "ParSpreadParams":
        return cls(
            window_len=max(1, int(raw.get("window_len", 3))),
            max_same_tier=max(1, int(raw.get("max_same_tier", 1))),
            tier_penalty=min(0.95, max(0.0, float(raw.get("tier_penalty", 0.28)))),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "window_len": self.window_len,
            "max_same_tier": self.max_same_tier,
            "tier_penalty": self.tier_penalty,
        }


@dataclass(frozen=True)
class TeeQuotaParams:
    sheet_slots: int
    block_ratios: dict[str, float] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> "TeeQuotaParams":
        ratios = {str(k): max(0.0, float(v)) for k, v in dict(raw.get("block_ratios", {})).items()}
        return cls(
            sheet_slots=max(0, int(raw.get("sheet_slots", 9))),
            block_ratios=ratios,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "sheet_slots": self.sheet_slots,
            "block_ratios": dict(sorted(self.block_ratios.items())),
        }


@dataclass(frozen=True)
class CourseEpochSpec:
    course_id: str
    epoch_num: int
    config_hash: str
    utility_weights: dict[str, float]
    softmax_temperature: float
    ood_radius_limit: float
    confidence_floor: float
    dew_decay: DewDecayParams
    green_rules: GreenRuleParams
    par_spread: ParSpreadParams
    tee_quotas: TeeQuotaParams

    def serialize(self) -> dict[str, Any]:
        return {
            "course_id": self.course_id,
            "epoch_num": self.epoch_num,
            "utility_weights": dict(sorted(self.utility_weights.items())),
            "softmax_temperature": self.softmax_temperature,
            "ood_radius_limit": self.ood_radius_limit,
            "confidence_floor": self.confidence_floor,
            "dew_decay": self.dew_decay.as_dict(),
            "green_rules": self.green_rules.as_dict(),
            "par_spread": self.par_spread.as_dict(),
            "tee_quotas": self.tee_quotas.as_dict(),
        }


@dataclass(frozen=True)
class EpochRecordMeta:
    course_id: str
    epoch_num: int
    config_hash: str
    author_tag: str
    active: bool
    recorded_ts: int
