from __future__ import annotations

from golf_tee_rank.course_rank_versioner.contracts import GreenRuleParams
from golf_tee_rank.dew_window_decay.contracts import DewDecayEvaluation
from golf_tee_rank.green_open_reranker.contracts import (
    GreenOpenCandidate,
    GreenRerankOutcome,
    TeeRuleArbitration,
)


class OpenSlotArbiter:
    """Deterministic multi-rule conflict resolver and green-open tee filter."""

    STANDARD_WEIGHTS: dict[str, int] = {
        "maintenance_blackout": 120,
        "frost_delay_hold": 95,
        "prime_dew_bonus": 70,
        "cart_path_penalty": 45,
    }

    @classmethod
    def arbitrate_item(
        cls,
        item: DewDecayEvaluation,
        weights: dict[str, int],
    ) -> GreenOpenCandidate:
        slot = item.scored.slot
        matched: list[str] = []
        if item.in_maintenance_blackout or item.past_tee_time:
            matched.append("maintenance_blackout")
        if slot.frost_hold or slot.open_spots <= 0:
            matched.append("frost_delay_hold")
        if item.dew_decay_factor >= 1.10:
            matched.append("prime_dew_bonus")
        if slot.cart_path_only:
            matched.append("cart_path_penalty")

        if not matched:
            return GreenOpenCandidate(
                tee_eval=item,
                green_open=True,
                closed_reason="",
                arbiter_score=item.decayed_utility_score,
                arbitration=None,
            )

        ordered_rules = sorted(
            matched,
            key=lambda rule: (-weights.get(rule, 0), rule),
        )
        dominant = ordered_rules[0]
        dom_weight = weights.get(dominant, 0)
        arb = TeeRuleArbitration(
            tee_id=slot.tee_id,
            matched_rules=tuple(ordered_rules),
            dominant_rule=dominant,
            dominant_weight=dom_weight,
            adjustment_note=f"winner={dominant}({dom_weight}) from [{','.join(ordered_rules)}]",
        )

        if dominant in {"maintenance_blackout", "frost_delay_hold"} or item.in_maintenance_blackout or item.past_tee_time or slot.frost_hold or slot.open_spots <= 0:
            reason = "maintenance_blackout" if item.in_maintenance_blackout else (
                "past_tee_time" if item.past_tee_time else (
                    "frost_hold" if slot.frost_hold else "no_open_spots"
                )
            )
            return GreenOpenCandidate(
                tee_eval=item,
                green_open=False,
                closed_reason=reason,
                arbiter_score=0.0,
                arbitration=arb,
            )

        adj_score = item.decayed_utility_score
        if dominant == "prime_dew_bonus":
            adj_score = adj_score * 1.06 if not slot.cart_path_only else adj_score * 0.98
        elif dominant == "cart_path_penalty":
            adj_score = adj_score * 0.86

        return GreenOpenCandidate(
            tee_eval=item,
            green_open=True,
            closed_reason="",
            arbiter_score=round(adj_score, 6),
            arbitration=arb,
        )

    def rerank(
        self,
        evaluations: list[DewDecayEvaluation],
        params: GreenRuleParams | None = None,
    ) -> GreenRerankOutcome:
        weights = dict(self.STANDARD_WEIGHTS)
        if params is not None:
            weights.update(params.rule_weights)

        open_list: list[GreenOpenCandidate] = []
        closed_list: list[GreenOpenCandidate] = []
        arbitrations: list[TeeRuleArbitration] = []
        for ev in evaluations:
            cand = self.arbitrate_item(ev, weights)
            if cand.arbitration is not None:
                arbitrations.append(cand.arbitration)
            if cand.green_open:
                open_list.append(cand)
            else:
                closed_list.append(cand)

        open_sorted = sorted(
            open_list,
            key=lambda c: (-c.arbiter_score, c.tee_eval.scored.slot.tee_ts, c.tee_eval.scored.slot.tee_id),
        )
        closed_sorted = sorted(
            closed_list,
            key=lambda c: (c.tee_eval.scored.slot.tee_ts, c.tee_eval.scored.slot.tee_id),
        )
        arbitrations.sort(key=lambda a: a.tee_id)
        return GreenRerankOutcome(
            open_candidates=open_sorted,
            closed_candidates=closed_sorted,
            arbitrations=arbitrations,
        )
