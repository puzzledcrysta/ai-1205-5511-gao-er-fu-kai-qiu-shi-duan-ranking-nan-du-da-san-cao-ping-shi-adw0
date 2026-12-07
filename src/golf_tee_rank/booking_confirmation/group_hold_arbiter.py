"""四人组整组留位的确定性裁定内核（无 I/O，可独立单测）。

裁定只使用两个业务因子：

1. 距开球还有多久（``lead_minutes = (tee_ts - now_ts) / 60``）：
   已过开球时间直接释放；不足策略下限 ``min_lead_minutes`` 时，四人组已来
   不及等余位凑齐，留位只会挡住愿意拼组的散客，故释放。
2. 整组是否还有别的时段（``has_alternative_slot``）：只要存在其它可安排时段，
   就不应把当前稀缺余位锁给整组，释放给散客并引导整组改走其它时段。

其余情形（余位不足以一次容纳四人、无替代时段、且距开球仍有凑齐窗口）判定
``hold``：把当前全部实际余位留给整组，并带 TTL 落账。

若一次请求给出多个候选时段，``adjudicate`` 会在所有 ``hold``  verdict 中按
“重排仲裁分高 → 开球更早 → 余位更多（更接近凑齐）→ tee_id 字典序” 选出
唯一最值得留的时段（``policy.select_best=True``），避免同一整组在多个时段
重复占位。
"""

from __future__ import annotations

from typing import Any

from golf_tee_rank.booking_confirmation.contracts import (
    GroupHoldAdjudication,
    GroupHoldDecision,
    GroupHoldOption,
    GroupHoldPolicy,
    GroupHoldRequest,
)

# 原因码集中定义，便于测试与 HTTP 调用方按码断言。
REASON_PAST_TEE = "past_tee_time"
REASON_FULL_SPOTS = "full_spots_available"
REASON_NO_REMAINING = "no_remaining_spots"
REASON_ALTERNATIVE = "alternative_slot_available"
REASON_TOO_SOON = "tee_too_soon_to_gather"
REASON_HOLD_WAIT = "group_waiting_for_spots"
REASON_SELECTED_ELSEWHERE = "group_hold_selected_other_slot"


class GroupHoldArbiter:
    """Deterministic policy arbiter for four-person group slot holds."""

    def __init__(self, policy: GroupHoldPolicy | None = None) -> None:
        self.default_policy = policy or GroupHoldPolicy()

    def decide_option(
        self,
        option: GroupHoldOption,
        *,
        now_ts: int = 0,
        party_size: int = 4,
        has_alternative: bool = False,
        policy: GroupHoldPolicy | None = None,
    ) -> GroupHoldDecision:
        pol = policy or self.default_policy
        lead_seconds = int(option.tee_ts) - int(now_ts)
        lead_minutes = lead_seconds / 60.0
        remaining = int(option.remaining_spots)
        factors: dict[str, Any] = {
            "lead_seconds": lead_seconds,
            "min_lead_minutes": pol.min_lead_minutes,
            "hold_ttl_minutes": pol.hold_ttl_minutes,
            "remaining_spots": remaining,
            "party_size": party_size,
            "deficit_spots": max(0, party_size - remaining),
            "has_alternative_slot": bool(has_alternative),
            "arbiter_score": option.arbiter_score,
        }

        def make(action: str, reason: str, note: str, hold_spots: int, score: float) -> GroupHoldDecision:
            return GroupHoldDecision(
                tee_id=option.tee_id,
                action=action,
                reason_code=reason,
                reason_note=note,
                remaining_spots=remaining,
                party_size=party_size,
                hold_spots=hold_spots,
                lead_minutes=lead_minutes,
                has_alternative=bool(has_alternative),
                hold_score=round(score, 6),
                factors=factors,
            )

        # 1) 已过开球时刻：任何留位都无意义。
        if lead_seconds <= 0:
            return make(
                "release",
                REASON_PAST_TEE,
                f"tee {option.tee_id} already started at {option.tee_ts} (now={now_ts}); release all spots",
                0,
                0.0,
            )

        # 2) 余位已够整组：直接确认即可，不需要“等凑齐”的留位。
        if remaining >= party_size:
            return make(
                "confirm_full",
                REASON_FULL_SPOTS,
                f"tee {option.tee_id} has {remaining} spots >= party {party_size}; confirm the whole group directly",
                0,
                1.0,
            )

        # 2b) 已无实际余位（可能已被确认订场或其它留位占满）：无位可留。
        if remaining <= 0:
            return make(
                "release",
                REASON_NO_REMAINING,
                f"tee {option.tee_id} has no remaining spots; nothing to hold for the group",
                0,
                0.0,
            )

        # 3) 整组还有别的时段：当前余位释放给愿意拼组的散客。
        if has_alternative:
            return make(
                "release",
                REASON_ALTERNATIVE,
                f"group has alternative tee slots; release {remaining} spots at {option.tee_id} to joiners",
                0,
                0.2,
            )

        # 4) 距开球太近，已无凑齐窗口：释放给即时散客。
        if lead_minutes < pol.min_lead_minutes:
            return make(
                "release",
                REASON_TOO_SOON,
                f"only {lead_minutes:.1f} min to tee {option.tee_id} (< {pol.min_lead_minutes:g}); no time to gather missing spots",
                0,
                max(0.0, lead_minutes / max(pol.min_lead_minutes, 1e-9)) * 0.5,
            )

        # 5) 无替代时段且仍有凑齐窗口：把当前全部余位留给四人组。
        #    紧迫度越高（但仍在窗口内）留位价值越高，分数仅用于多时段选择，
        #    不改变 hold/release  verdict。
        urgency = 1.0 - min(1.0, lead_minutes / max(pol.hold_ttl_minutes * 4.0, 1e-9))
        score = 0.6 + 0.2 * urgency + 0.2 * min(1.0, remaining / max(party_size, 1))
        return make(
            "hold",
            REASON_HOLD_WAIT,
            f"group of {party_size} waits for {max(0, party_size - remaining)} more spot(s) at {option.tee_id}; "
            f"hold all {remaining} remaining spot(s) for the group (lead={lead_minutes:.1f} min, no alternative)",
            remaining,
            score,
        )

    def adjudicate(self, request: GroupHoldRequest) -> GroupHoldAdjudication:
        pol = request.policy or self.default_policy
        raw_decisions = [
            self.decide_option(
                option,
                now_ts=request.now_ts,
                party_size=request.party_size,
                has_alternative=request.has_alternative_slot,
                policy=pol,
            )
            for option in request.options
        ]

        hold_verdicts = [d for d in raw_decisions if d.action == "hold"]
        if pol.select_best and len(hold_verdicts) > 1:
            option_by_id: dict[str, GroupHoldOption] = {o.tee_id: o for o in request.options}
            chosen = min(
                hold_verdicts,
                key=lambda d: (
                    -float(option_by_id[d.tee_id].arbiter_score),
                    int(option_by_id[d.tee_id].tee_ts),
                    -int(d.remaining_spots),
                    d.tee_id,
                ),
            )
            selected = (chosen,)
            # 未被选中的 hold 候选改写为 release，并保留原判定因子与原因链。
            decisions: list[GroupHoldDecision] = []
            for d in raw_decisions:
                if d.action == "hold" and d.tee_id != chosen.tee_id:
                    decisions.append(
                        GroupHoldDecision(
                            tee_id=d.tee_id,
                            action="release",
                            reason_code=REASON_SELECTED_ELSEWHERE,
                            reason_note=f"hold verdict at {d.tee_id} loses deterministic selection to {chosen.tee_id}; spots stay open",
                            remaining_spots=d.remaining_spots,
                            party_size=d.party_size,
                            hold_spots=0,
                            lead_minutes=d.lead_minutes,
                            has_alternative=d.has_alternative,
                            hold_score=d.hold_score,
                            factors={**d.factors, "selected_tee_id": chosen.tee_id, "original_verdict": "hold"},
                        )
                    )
                else:
                    decisions.append(d)
        else:
            selected = tuple(hold_verdicts)
            decisions = raw_decisions

        summary = {
            "total_options": len(decisions),
            "hold_count": sum(1 for d in decisions if d.action == "hold"),
            "release_count": sum(1 for d in decisions if d.action == "release"),
            "confirm_full_count": sum(1 for d in decisions if d.action == "confirm_full"),
            "held_spot_count": sum(d.hold_spots for d in selected),
        }
        return GroupHoldAdjudication(
            group_id=request.group_id,
            now_ts=request.now_ts,
            party_size=request.party_size,
            policy=pol.as_dict(),
            decisions=tuple(decisions),
            selected=selected,
            selected_tee_ids=tuple(d.tee_id for d in selected),
            summary=summary,
        )

    # 便于以字典负载直接调用的便捷入口。
    def adjudicate_dict(self, payload: dict[str, Any]) -> GroupHoldAdjudication:
        return self.adjudicate(GroupHoldRequest.from_dict(payload))

    # 调用风格别名：位置参数的单时段裁定与整体仲裁入口。
    def decide(
        self,
        option: GroupHoldOption,
        now_ts: int = 0,
        party_size: int = 4,
        has_alternative: bool = False,
        policy: GroupHoldPolicy | None = None,
    ) -> GroupHoldDecision:
        return self.decide_option(
            option,
            now_ts=now_ts,
            party_size=party_size,
            has_alternative=has_alternative,
            policy=policy,
        )

    arbitrate = adjudicate
    arbitrate_dict = adjudicate_dict
