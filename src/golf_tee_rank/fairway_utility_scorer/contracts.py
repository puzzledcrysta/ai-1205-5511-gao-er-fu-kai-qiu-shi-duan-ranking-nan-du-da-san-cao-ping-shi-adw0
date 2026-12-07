from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from golf_tee_rank.core.tee_sqlite_vault import CorruptTeeSlotFault


@dataclass(frozen=True)
class TeeSlotCandidate:
    tee_id: str
    course_loop: str
    tee_block: str
    par_tier: str
    tee_ts: int
    open_spots: int
    frost_hold: bool
    cart_path_only: bool
    booking_cvr_prior: float
    handicap_slope_fit: float
    pace_of_play_score: float
    green_fee_value: float
    weather_comfort: float
    cart_friction: float

    @classmethod
    def from_payload(cls, raw: dict[str, Any]) -> "TeeSlotCandidate":
        tid = str(raw.get("tee_id", "")).strip()
        if not tid:
            raise CorruptTeeSlotFault("TeeSlotCandidate missing tee_id")
        floats = {
            "booking_cvr_prior": float(raw.get("booking_cvr_prior", 0.0)),
            "handicap_slope_fit": float(raw.get("handicap_slope_fit", 0.0)),
            "pace_of_play_score": float(raw.get("pace_of_play_score", 0.0)),
            "green_fee_value": float(raw.get("green_fee_value", 0.0)),
            "weather_comfort": float(raw.get("weather_comfort", 0.0)),
            "cart_friction": float(raw.get("cart_friction", 0.0)),
        }
        for key, val in floats.items():
            if not math.isfinite(val):
                raise CorruptTeeSlotFault(f"Non-finite feature {key} on {tid}")
        return cls(
            tee_id=tid,
            course_loop=str(raw.get("course_loop", "main_18")).strip().lower(),
            tee_block=str(raw.get("tee_block", "midday_flow")).strip().lower(),
            par_tier=str(raw.get("par_tier", "resort")).strip().lower(),
            tee_ts=int(raw.get("tee_ts", 0)),
            open_spots=max(0, int(raw.get("open_spots", 0))),
            frost_hold=bool(raw.get("frost_hold", False)),
            cart_path_only=bool(raw.get("cart_path_only", False)),
            booking_cvr_prior=floats["booking_cvr_prior"],
            handicap_slope_fit=floats["handicap_slope_fit"],
            pace_of_play_score=floats["pace_of_play_score"],
            green_fee_value=floats["green_fee_value"],
            weather_comfort=floats["weather_comfort"],
            cart_friction=floats["cart_friction"],
        )


@dataclass(frozen=True)
class ScoredTeeSlot:
    slot: TeeSlotCandidate
    raw_utility: float
    calibrated_prob: float
    ood_distance: float
    ood_blocked: bool
    guard_note: str
    feature_map: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class BookingCalibrationSummary:
    fitted_temperature: float
    ece_uncalibrated: float
    ece_calibrated: float
    observation_count: int
