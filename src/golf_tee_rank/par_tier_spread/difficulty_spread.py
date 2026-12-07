from __future__ import annotations

from golf_tee_rank.course_rank_versioner.contracts import ParSpreadParams
from golf_tee_rank.green_open_reranker.contracts import GreenOpenCandidate
from golf_tee_rank.par_tier_spread.contracts import ParSpreadSchedule, SpreadTeePosition


class ParDifficultySpreadEngine:
    """Sliding-window par/slope difficulty tier spreader with hash-keyed cache."""

    def __init__(self) -> None:
        self._cache_token: tuple[int, str] | None = None
        self._penalty_table: dict[int, float] = {}
        self.invalidation_counter: int = 0

    def _sync_penalty_table(self, epoch_num: int, config_hash: str, params: ParSpreadParams) -> None:
        token = (epoch_num, config_hash)
        if self._cache_token == token and self._penalty_table:
            return
        self._penalty_table.clear()
        for excess in range(0, 12):
            self._penalty_table[excess] = round(max(0.15, (1.0 - params.tier_penalty) ** excess), 6)
        self._cache_token = token
        self.invalidation_counter += 1

    def invalidate_for_hash(self, new_hash: str) -> None:
        if self._cache_token is None or self._cache_token[1] != new_hash:
            self._penalty_table.clear()
            self._cache_token = None
            self.invalidation_counter += 1

    def arrange(
        self,
        open_candidates: list[GreenOpenCandidate],
        params: ParSpreadParams,
        epoch_num: int,
        config_hash: str,
        limit: int | None = None,
    ) -> ParSpreadSchedule:
        self._sync_penalty_table(epoch_num, config_hash, params)
        pool = list(open_candidates)
        target_len = len(pool) if limit is None else max(0, min(int(limit), len(pool)))
        arranged: list[SpreadTeePosition] = []
        recent_tiers: list[str] = []
        tier_dist: dict[str, int] = {}
        win_lookback = max(0, params.window_len - 1)

        for rank in range(1, target_len + 1):
            window_tiers = recent_tiers[-win_lookback:] if win_lookback > 0 else []
            best_idx = 0
            best_key: tuple[float, int, str] | None = None
            best_score = 0.0
            best_hits = 0
            best_pen = False

            for idx, cand in enumerate(pool):
                slot = cand.tee_eval.scored.slot
                hits = sum(1 for t in window_tiers if t == slot.par_tier)
                excess = max(0, hits - params.max_same_tier + 1)
                mult = self._penalty_table.get(excess, (1.0 - params.tier_penalty) ** excess) if hits >= params.max_same_tier else 1.0
                adj = round(cand.arbiter_score * mult, 6)
                key = (-adj, slot.tee_ts, slot.tee_id)
                if best_key is None or key < best_key:
                    best_key = key
                    best_idx = idx
                    best_score = adj
                    best_hits = hits
                    best_pen = hits >= params.max_same_tier

            picked = pool.pop(best_idx)
            tier = picked.tee_eval.scored.slot.par_tier
            recent_tiers.append(tier)
            tier_dist[tier] = tier_dist.get(tier, 0) + 1
            arranged.append(
                SpreadTeePosition(
                    slot_rank=rank,
                    candidate=picked,
                    spread_score=best_score,
                    tier_window_hits=best_hits,
                    penalty_applied=best_pen,
                )
            )

        return ParSpreadSchedule(
            positions=arranged,
            tier_distribution=tier_dist,
            epoch_num=epoch_num,
            config_hash=config_hash,
        )
