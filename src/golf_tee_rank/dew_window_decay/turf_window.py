from __future__ import annotations

import math
from datetime import datetime, timezone

from golf_tee_rank.course_rank_versioner.contracts import DewDecayParams
from golf_tee_rank.dew_window_decay.contracts import DewDecayEvaluation, MaintenanceWindow
from golf_tee_rank.fairway_utility_scorer.contracts import ScoredTeeSlot


class TurfWindowDecayModel:
    """Half-open maintenance interval evaluator and golden-hour tee decay model."""

    def __init__(self) -> None:
        self._active_hash: str = ""
        self._curve_cache: dict[int, float] = {}
        self.invalidation_counter: int = 0

    def sync_cache(self, config_hash: str, params: DewDecayParams) -> None:
        if self._active_hash == config_hash and self._curve_cache:
            return
        self._curve_cache.clear()
        for bucket_min in range(0, 721, 15):
            self._curve_cache[bucket_min] = math.pow(0.5, bucket_min / params.decay_half_life_min)
        self._active_hash = config_hash
        self.invalidation_counter += 1

    def invalidate_for_hash(self, new_hash: str) -> None:
        if new_hash != self._active_hash:
            self._curve_cache.clear()
            self._active_hash = ""
            self.invalidation_counter += 1

    @staticmethod
    def find_blocking_window(
        windows: list[MaintenanceWindow],
        tee_ts: int,
    ) -> MaintenanceWindow | None:
        for win in windows:
            if win.blocks_instant(tee_ts):
                return win
        return None

    def evaluate_tee(
        self,
        scored: ScoredTeeSlot,
        now_ts: int,
        windows: list[MaintenanceWindow],
        params: DewDecayParams,
        config_hash: str,
    ) -> DewDecayEvaluation:
        self.sync_cache(config_hash=config_hash, params=params)
        slot = scored.slot
        delta_min = (slot.tee_ts - now_ts) / 60.0
        past = delta_min <= 0.0
        blocker = self.find_blocking_window(windows, slot.tee_ts)
        if past or blocker is not None:
            return DewDecayEvaluation(
                scored=scored,
                minutes_from_now=round(delta_min, 2),
                in_maintenance_blackout=(blocker is not None),
                blackout_label=blocker.label if blocker else "",
                past_tee_time=past,
                dew_decay_factor=0.0,
                decayed_utility_score=0.0,
                config_hash=config_hash,
            )

        utc_hour = datetime.fromtimestamp(slot.tee_ts, tz=timezone.utc).hour
        in_prime_band = params.prime_hour_start <= utc_hour < params.prime_hour_end
        decay = math.pow(0.5, delta_min / params.decay_half_life_min)
        factor = 0.70 + 0.45 * decay + (params.prime_lift if in_prime_band else 0.0)
        if scored.ood_blocked:
            factor *= 0.40
        return DewDecayEvaluation(
            scored=scored,
            minutes_from_now=round(delta_min, 2),
            in_maintenance_blackout=False,
            blackout_label="",
            past_tee_time=False,
            dew_decay_factor=round(factor, 6),
            decayed_utility_score=round(scored.calibrated_prob * factor, 6),
            config_hash=config_hash,
        )
