from __future__ import annotations

from dataclasses import replace
from fractions import Fraction

from golf_tee_rank.course_rank_versioner.contracts import TeeQuotaParams
from golf_tee_rank.par_tier_spread.contracts import SpreadTeePosition
from golf_tee_rank.tee_cap_allocator.contracts import (
    BlockCapShare,
    TeeCapAllocationResult,
    TeeSheetQuotaPlan,
)


class HamiltonTeeQuotaAllocator:
    """Exact Fraction-based largest-remainder tee-sheet capacity allocator."""

    def __init__(self) -> None:
        self._cache_key: tuple[int, str, int] | None = None
        self._cached_plan: TeeSheetQuotaPlan | None = None
        self.invalidation_counter: int = 0

    def invalidate_for_hash(self, new_hash: str) -> None:
        if self._cache_key is None or self._cache_key[1] != new_hash:
            self._cached_plan = None
            self._cache_key = None
            self.invalidation_counter += 1

    @staticmethod
    def compute_exact_quotas(
        total_slots: int,
        block_ratios: dict[str, float],
        epoch_num: int,
        config_hash: str,
    ) -> TeeSheetQuotaPlan:
        cap = max(0, int(total_slots))
        positives = {k: Fraction(str(max(0.0, v))) for k, v in sorted(block_ratios.items()) if v > 0.0}
        if cap == 0 or not positives:
            zero_blocks = {
                k: BlockCapShare(k, float(v), "0.0000", 0)
                for k, v in sorted(block_ratios.items())
            }
            return TeeSheetQuotaPlan(
                total_sheet_slots=cap,
                assigned_total=0,
                conservation_ok=(cap == 0),
                block_caps=zero_blocks,
                epoch_num=epoch_num,
                config_hash=config_hash,
            )

        denom = sum(positives.values(), Fraction(0))
        exact_shares: dict[str, Fraction] = {}
        floors: dict[str, int] = {}
        remainders: dict[str, Fraction] = {}

        for blk, frac in positives.items():
            exact = (Fraction(cap) * frac) / denom
            fl = exact.numerator // exact.denominator
            exact_shares[blk] = exact
            floors[blk] = fl
            remainders[blk] = exact - fl

        shortfall = cap - sum(floors.values())
        order = sorted(positives.keys(), key=lambda b: (-remainders[b], -positives[b], b))
        for step in range(shortfall):
            floors[order[step % len(order)]] += 1

        block_caps: dict[str, BlockCapShare] = {}
        for blk in sorted(block_ratios.keys()):
            if blk in positives:
                block_caps[blk] = BlockCapShare(
                    tee_block=blk,
                    ratio_input=float(positives[blk]),
                    exact_float=f"{float(exact_shares[blk]):.4f}",
                    assigned_slots=floors[blk],
                )
            else:
                block_caps[blk] = BlockCapShare(blk, 0.0, "0.0000", 0)

        assigned_sum = sum(item.assigned_slots for item in block_caps.values())
        return TeeSheetQuotaPlan(
            total_sheet_slots=cap,
            assigned_total=assigned_sum,
            conservation_ok=(assigned_sum == cap),
            block_caps=block_caps,
            epoch_num=epoch_num,
            config_hash=config_hash,
        )

    def fetch_or_compute(
        self,
        params: TeeQuotaParams,
        slot_limit: int | None,
        epoch_num: int,
        config_hash: str,
    ) -> TeeSheetQuotaPlan:
        cap = params.sheet_slots if slot_limit is None else max(0, int(slot_limit))
        key = (epoch_num, config_hash, cap)
        if self._cache_key == key and self._cached_plan is not None:
            return self._cached_plan
        plan = self.compute_exact_quotas(cap, params.block_ratios, epoch_num, config_hash)
        self._cache_key = key
        self._cached_plan = plan
        self.invalidation_counter += 1
        return plan

    def allocate_sheet(
        self,
        positions: list[SpreadTeePosition],
        params: TeeQuotaParams,
        epoch_num: int,
        config_hash: str,
        slot_limit: int | None = None,
    ) -> TeeCapAllocationResult:
        requested = len(positions) if slot_limit is None else min(len(positions), max(0, int(slot_limit)))
        plan = self.fetch_or_compute(params, requested, epoch_num, config_hash)
        chosen: list[SpreadTeePosition] = []
        overflow: list[SpreadTeePosition] = []
        counts: dict[str, int] = {}

        for pos in positions:
            if len(chosen) >= requested:
                break
            blk = pos.candidate.tee_eval.scored.slot.tee_block
            cap = plan.block_caps[blk].assigned_slots if blk in plan.block_caps else requested
            used = counts.get(blk, 0)
            if used < cap:
                chosen.append(pos)
                counts[blk] = used + 1
            else:
                overflow.append(pos)

        backfilled = 0
        for pos in overflow:
            if len(chosen) >= requested:
                break
            blk = pos.candidate.tee_eval.scored.slot.tee_block
            chosen.append(pos)
            counts[blk] = counts.get(blk, 0) + 1
            backfilled += 1

        renumbered = [replace(item, slot_rank=i + 1) for i, item in enumerate(chosen)]
        return TeeCapAllocationResult(
            final_positions=renumbered,
            quota_plan=plan,
            block_counts=counts,
            backfilled_count=backfilled,
        )
