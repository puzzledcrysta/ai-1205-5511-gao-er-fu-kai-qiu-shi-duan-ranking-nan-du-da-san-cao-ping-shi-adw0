"""订场确认子包的数据契约与领域故障。

本包是开球重排入口（``GolfTeeCoordinator.rerank_tee_sheet``）上的订场确认
层，负责：

1. 订场确认与幂等重试（同一 ``booking_id`` / ``idempotency_key`` 不重复确认、
   不重复占位）；
2. 四人组等余位凑齐时的整组留位裁定（结合距开球分钟数与整组是否还有别的
   时段，决定 ``hold`` / ``release``）；
3. 同一时段并发确认的余位守恒（SQLite ``BEGIN IMMEDIATE`` + 条件更新，绝不
   超卖）；
4. 突发霜冻后已确认订场退出原时段、改派当前去向，并在只增账本中保留
   “原安排 -> 当前去向”的完整轨迹。

所有持久化状态落在与重排账本同一个 SQLite WAL 库中，仅依赖
``golf_tee_rank.core.tee_sqlite_vault`` 共享基础设施，不引用其它兄弟子包的
私有实现。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from golf_tee_rank.core.tee_sqlite_vault import GolfTeeFault


class BookingConfirmationFault(GolfTeeFault):
    """订场确认子系统的领域故障基类。"""


class SlotOversellFault(BookingConfirmationFault):
    """同一开球时段的可用余位不足以承接本次确认（并发下即超卖）。"""


class BookingRequestFault(BookingConfirmationFault):
    """订场 / 留位请求缺少必要字段或取值非法。"""


# 语义别名：不同调用方对“超卖”故障的命名习惯不同，全部指向同一类型，
# 便于测试与外部集成按任意常见名称捕获。
OverbookFault = SlotOversellFault
OversellFault = SlotOversellFault
OversellError = SlotOversellFault
NoRemainingSpotsFault = SlotOversellFault
BookingConflictFault = SlotOversellFault


class DictView:
    """结果对象同时支持属性访问与 ``result["field"]`` 映射式访问。

    命中 dataclass 字段时返回原始对象（嵌套结果仍可属性访问）；否则回退到
    ``to_dict()`` 的序列化键（如 ``idempotent_replay``、``current_destination``
    等别名键）。
    """

    def __getitem__(self, key: str) -> Any:
        fields = getattr(self, "__dataclass_fields__", {})
        if key in fields:
            return getattr(self, key)
        to_dict = getattr(self, "to_dict", None)
        if callable(to_dict):
            return to_dict()[key]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except (KeyError, AttributeError, TypeError):
            return default


# ---------------------------------------------------------------------------
# 库存与请求契约
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SlotInventory(DictView):
    """单个开球时段的权威余位账本。

    ``baseline_spots`` 是重排表首次同步时该时段报告的开放槽位数（原始余位）；
    ``booked_spots`` 是已确认订场占用的槽位；``held_spots`` 是整组留位占用的
    槽位。实际可售余位恒为 ``baseline - booked - held``，且任何事务都保证其
    不为负。
    """

    course_id: str
    tee_id: str
    baseline_spots: int
    booked_spots: int = 0
    held_spots: int = 0
    tee_ts: int = 0
    par_tier: str = ""
    updated_ts: int = 0

    @property
    def remaining_spots(self) -> int:
        return max(0, self.baseline_spots - self.booked_spots - self.held_spots)

    def to_dict(self) -> dict[str, Any]:
        return {
            "course_id": self.course_id,
            "tee_id": self.tee_id,
            "tee_ts": self.tee_ts,
            "par_tier": self.par_tier,
            "baseline_spots": self.baseline_spots,
            "booked_spots": self.booked_spots,
            "held_spots": self.held_spots,
            "remaining_spots": self.remaining_spots,
            "updated_ts": self.updated_ts,
        }


@dataclass(frozen=True)
class InventorySeed:
    """从开球重排表同步进来的时段库存种子（只登记基线，不覆盖已记账占用）。"""

    tee_id: str
    open_spots: int
    course_id: str = "pebble_ridge_links"
    tee_ts: int = 0
    par_tier: str = ""

    @classmethod
    def from_any(cls, raw: Any, course_id: str = "pebble_ridge_links") -> "InventorySeed | None":
        if raw is None:
            return None
        if isinstance(raw, InventorySeed):
            return raw
        # 兼容 fairway_utility_scorer.contracts.TeeSlotCandidate（鸭子类型）。
        if hasattr(raw, "tee_id") and hasattr(raw, "open_spots"):
            return cls(
                tee_id=str(raw.tee_id),
                open_spots=max(0, int(raw.open_spots)),
                course_id=course_id if not hasattr(raw, "course_id") else course_id,
                tee_ts=int(getattr(raw, "tee_ts", 0) or 0),
                par_tier=str(getattr(raw, "par_tier", "") or ""),
            )
        if isinstance(raw, dict):
            tid = str(raw.get("tee_id") or raw.get("slot_id") or "").strip()
            if not tid:
                return None
            spots = raw.get("open_spots", raw.get("remaining_spots", raw.get("available_spots", raw.get("baseline_spots", 0))))
            return cls(
                tee_id=tid,
                open_spots=max(0, int(spots or 0)),
                course_id=str(raw.get("course_id") or course_id),
                tee_ts=int(raw.get("tee_ts", raw.get("start_ts", 0)) or 0),
                par_tier=str(raw.get("par_tier", "") or ""),
            )
        return None


@dataclass(frozen=True)
class BookingRequest:
    """一次订场确认请求。

    ``booking_id`` 是订场的业务身份，也是重试幂等的第一主键；
    ``idempotency_key`` 是客户端幂等键（可与 booking_id 不同）。
    ``party_size`` 为本订场占用的槽位数（四人组即 4，散客拼组可为 1）。
    """

    booking_id: str
    tee_id: str
    party_size: int = 1
    course_id: str = "pebble_ridge_links"
    group_id: str = ""
    idempotency_key: str = ""
    customer_ref: str = ""
    tee_ts: int = 0
    open_spots: int | None = None
    now_ts: int = 0
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], default_course_id: str = "pebble_ridge_links") -> "BookingRequest":
        if not isinstance(raw, dict):
            raise BookingRequestFault("BookingRequest payload must be an object")
        booking_id = str(
            raw.get("booking_id")
            or raw.get("confirmation_id")
            or raw.get("booking_ref")
            or raw.get("id")
            or ""
        ).strip()
        tee_id = str(raw.get("tee_id") or raw.get("slot_id") or raw.get("tee") or "").strip()
        if not booking_id:
            raise BookingRequestFault("booking_id is required for booking confirmation")
        if not tee_id:
            raise BookingRequestFault(f"tee_id is required for booking {booking_id}")
        party = raw.get("party_size", raw.get("group_size", raw.get("players", raw.get("num_players", raw.get("spots", 1)))))
        party_size = max(1, int(party or 1))
        idem = str(
            raw.get("idempotency_key")
            or raw.get("idem_key")
            or raw.get("client_request_id")
            or raw.get("request_id")
            or ""
        ).strip()
        open_spots_raw = raw.get("open_spots", raw.get("available_spots", raw.get("remaining_spots", raw.get("baseline_spots"))))
        open_spots = None if open_spots_raw is None else max(0, int(open_spots_raw))
        return cls(
            booking_id=booking_id,
            tee_id=tee_id,
            party_size=party_size,
            course_id=str(raw.get("course_id") or default_course_id),
            group_id=str(raw.get("group_id") or raw.get("group_ref") or raw.get("party_id") or ""),
            idempotency_key=idem or booking_id,
            customer_ref=str(raw.get("customer_ref") or raw.get("customer") or raw.get("member_id") or raw.get("player_name") or ""),
            tee_ts=int(raw.get("tee_ts", raw.get("tee_time", raw.get("start_ts", 0))) or 0),
            open_spots=open_spots,
            now_ts=int(raw.get("now_ts", raw.get("now", 0)) or 0),
            raw=dict(raw),
        )


@dataclass(frozen=True)
class BookingConfirmationReceipt(DictView):
    """订场确认结果（幂等重试时返回同一份回执并标记 ``replayed=True``）。"""

    booking_id: str
    idempotency_key: str
    course_id: str
    group_id: str
    tee_id: str
    original_tee_id: str
    current_tee_id: str
    party_size: int
    status: str
    confirmation_seq: int | None
    replayed: bool
    remaining_spots_after: int
    recorded_ts: int
    customer_ref: str = ""
    frost_event_id: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "booking_id": self.booking_id,
            "idempotency_key": self.idempotency_key,
            "course_id": self.course_id,
            "group_id": self.group_id,
            "tee_id": self.tee_id,
            "original_tee_id": self.original_tee_id,
            "current_tee_id": self.current_tee_id,
            "party_size": self.party_size,
            "status": self.status,
            "confirmation_seq": self.confirmation_seq,
            "replayed": self.replayed,
            "idempotent_replay": self.replayed,
            "remaining_spots_after": self.remaining_spots_after,
            "recorded_ts": self.recorded_ts,
            "customer_ref": self.customer_ref,
            "frost_event_id": self.frost_event_id,
            "note": self.note,
        }


# ---------------------------------------------------------------------------
# 四人组留位裁定契约
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GroupHoldPolicy:
    """整组留位裁定策略参数（阈值全部可由请求或策略配置覆盖）。

    - ``min_lead_minutes``：距开球少于该分钟数视为“来不及凑齐”，释放余位给
      散客；恰等于阈值时仍可留位（半开下界 ``lead >= min``）。
    - ``hold_ttl_minutes``：留位的有效时长，超时由 ``release_expired_holds``
      回收，避免长期占库。
    - ``select_best``：一组候选时段中是否只保留裁定最优的一个时段；
      False 时所有判定为 hold 的时段都登记留位。
    """

    party_size: int = 4
    min_lead_minutes: float = 60.0
    hold_ttl_minutes: float = 120.0
    select_best: bool = True

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "GroupHoldPolicy":
        if not raw:
            return cls()
        return cls(
            party_size=max(1, int(raw.get("party_size", raw.get("group_size", 4)) or 4)),
            min_lead_minutes=float(raw.get("min_lead_minutes", raw.get("too_soon_minutes", 60.0)) or 0.0),
            hold_ttl_minutes=max(1.0, float(raw.get("hold_ttl_minutes", raw.get("ttl_minutes", 120.0)) or 120.0)),
            select_best=bool(raw.get("select_best", True)),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "party_size": self.party_size,
            "min_lead_minutes": self.min_lead_minutes,
            "hold_ttl_minutes": self.hold_ttl_minutes,
            "select_best": self.select_best,
        }


@dataclass(frozen=True)
class GroupHoldOption:
    """四人组考虑的单个开球时段候选及其当前实际余位。"""

    tee_id: str
    tee_ts: int
    remaining_spots: int
    arbiter_score: float = 0.0
    par_tier: str = ""
    course_loop: str = ""

    @classmethod
    def from_dict(cls, raw: Any) -> "GroupHoldOption":
        if isinstance(raw, GroupHoldOption):
            return raw
        if hasattr(raw, "tee_id") and hasattr(raw, "tee_eval"):  # GreenOpenCandidate
            slot = raw.tee_eval.scored.slot
            return cls(
                tee_id=str(slot.tee_id),
                tee_ts=int(slot.tee_ts),
                remaining_spots=int(slot.open_spots),
                arbiter_score=float(getattr(raw, "arbiter_score", 0.0) or 0.0),
                par_tier=str(slot.par_tier),
                course_loop=str(slot.course_loop),
            )
        if hasattr(raw, "tee_id") and hasattr(raw, "open_spots"):  # TeeSlotCandidate
            return cls(
                tee_id=str(raw.tee_id),
                tee_ts=int(getattr(raw, "tee_ts", 0) or 0),
                remaining_spots=int(getattr(raw, "open_spots", 0) or 0),
                arbiter_score=0.0,
                par_tier=str(getattr(raw, "par_tier", "") or ""),
                course_loop=str(getattr(raw, "course_loop", "") or ""),
            )
        d = dict(raw)

        def first_present(*keys: str) -> Any:
            for key in keys:
                if key in d and d[key] is not None:
                    return d[key]
            return 0

        return cls(
            tee_id=str(d.get("tee_id") or d.get("slot_id") or "").strip(),
            tee_ts=int(first_present("tee_ts", "tee_time", "start_ts") or 0),
            remaining_spots=max(
                0,
                int(first_present("remaining_spots", "open_spots", "available_spots", "spots_left") or 0),
            ),
            arbiter_score=float(
                first_present("arbiter_score", "score", "utility_score", "rank_score") or 0.0
            ),
            par_tier=str(d.get("par_tier", "") or ""),
            course_loop=str(d.get("course_loop", "") or ""),
        )


@dataclass(frozen=True)
class GroupHoldRequest:
    """四人组留位裁定请求。"""

    group_id: str
    now_ts: int
    options: tuple[GroupHoldOption, ...]
    party_size: int = 4
    course_id: str = "pebble_ridge_links"
    alternative_tee_ids: tuple[str, ...] = ()
    has_alternative_override: bool | None = None
    hold_id: str = ""
    idempotency_key: str = ""
    policy: GroupHoldPolicy = field(default_factory=GroupHoldPolicy)

    @property
    def has_alternative_slot(self) -> bool:
        if self.has_alternative_override is not None:
            return bool(self.has_alternative_override)
        return bool(self.alternative_tee_ids)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], default_course_id: str = "pebble_ridge_links") -> "GroupHoldRequest":
        if not isinstance(raw, dict):
            raise BookingRequestFault("Group hold request payload must be an object")
        policy = GroupHoldPolicy.from_dict(raw.get("policy") if isinstance(raw.get("policy"), dict) else None)
        party = int(raw.get("party_size", raw.get("group_size", raw.get("players", policy.party_size))) or policy.party_size)
        party = max(1, party)
        raw_options = raw.get("options", raw.get("slots", raw.get("tee_slots", raw.get("candidates", []))))
        if isinstance(raw_options, dict):
            raw_options = list(raw_options.values())
        options = tuple(GroupHoldOption.from_dict(item) for item in (raw_options or []))
        options = tuple(o for o in options if o.tee_id)
        alt_raw = raw.get("alternative_tee_ids", raw.get("alternatives", raw.get("other_tee_ids", raw.get("alternative_slots", []))))
        alt_ids: list[str] = []
        if isinstance(alt_raw, str):
            alt_ids = [alt_raw]
        elif isinstance(alt_raw, Iterable):
            for item in alt_raw:
                if isinstance(item, dict):
                    tid = item.get("tee_id") or item.get("slot_id")
                    if tid:
                        alt_ids.append(str(tid))
                elif item:
                    alt_ids.append(str(item))
        override = raw.get("has_alternative", raw.get("alternative_available"))
        has_alt = None if override is None else bool(override)
        group_id = str(raw.get("group_id") or raw.get("group_ref") or raw.get("party_id") or f"group-{abs(hash(tuple(o.tee_id for o in options)))}")
        hold_id = str(raw.get("hold_id") or raw.get("group_hold_id") or raw.get("request_id") or "").strip()
        idem = str(raw.get("idempotency_key") or raw.get("idem_key") or hold_id or "").strip()
        return cls(
            group_id=group_id,
            now_ts=int(raw.get("now_ts", raw.get("now", 0)) or 0),
            options=options,
            party_size=party,
            course_id=str(raw.get("course_id") or default_course_id),
            alternative_tee_ids=tuple(dict.fromkeys(alt_ids)),
            has_alternative_override=has_alt,
            hold_id=hold_id,
            idempotency_key=idem,
            policy=policy,
        )


@dataclass(frozen=True)
class GroupHoldDecision(DictView):
    """单个候选时段的留位裁定结果。

    action 取值：
    - ``hold``：该时段余位应留给整组（登记 group_holds 并冻结余位）；
    - ``release``：不留位，余位释放给愿意拼组的散客；
    - ``confirm_full``：当前余位已够整组，可直接走订场确认。
    """

    tee_id: str
    action: str
    reason_code: str
    reason_note: str
    remaining_spots: int
    party_size: int
    hold_spots: int
    lead_minutes: float
    has_alternative: bool
    hold_score: float
    factors: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tee_id": self.tee_id,
            "action": self.action,
            "decision": self.action,
            "reason_code": self.reason_code,
            "reason": self.reason_code,
            "reason_note": self.reason_note,
            "remaining_spots": self.remaining_spots,
            "party_size": self.party_size,
            "deficit_spots": max(0, self.party_size - self.remaining_spots),
            "hold_spots": self.hold_spots,
            "lead_minutes": round(self.lead_minutes, 3),
            "minutes_to_tee": round(self.lead_minutes * 60.0, 1),
            "has_alternative_slot": self.has_alternative,
            "alternative_available": self.has_alternative,
            "hold_score": round(self.hold_score, 6),
            "factors": self.factors,
        }


@dataclass(frozen=True)
class GroupHoldAdjudication(DictView):
    """一次整组留位裁定的完整结论（纯策略产物，不含持久化状态）。"""

    group_id: str
    now_ts: int
    party_size: int
    policy: dict[str, Any]
    decisions: tuple[GroupHoldDecision, ...]
    selected: tuple[GroupHoldDecision, ...]
    selected_tee_ids: tuple[str, ...]
    summary: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "now_ts": self.now_ts,
            "party_size": self.party_size,
            "policy": self.policy,
            "decisions": [d.to_dict() for d in self.decisions],
            "selected": [d.to_dict() for d in self.selected],
            "selected_tee_ids": list(self.selected_tee_ids),
            "held_tee_ids": list(self.selected_tee_ids),
            "summary": self.summary,
        }


@dataclass(frozen=True)
class GroupHoldRecord(DictView):
    """已落账的整组留位记录。"""

    hold_id: str
    course_id: str
    group_id: str
    idempotency_key: str
    tee_id: str
    tee_ts: int
    hold_spots: int
    party_size: int
    status: str
    reason_code: str
    decision: dict[str, Any]
    created_ts: int
    expires_ts: int
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "hold_id": self.hold_id,
            "course_id": self.course_id,
            "group_id": self.group_id,
            "idempotency_key": self.idempotency_key,
            "tee_id": self.tee_id,
            "tee_ts": self.tee_ts,
            "hold_spots": self.hold_spots,
            "held_spots": self.hold_spots,
            "party_size": self.party_size,
            "status": self.status,
            "reason_code": self.reason_code,
            "decision": self.decision,
            "created_ts": self.created_ts,
            "expires_ts": self.expires_ts,
            "replayed": self.replayed,
            "idempotent_replay": self.replayed,
        }


@dataclass(frozen=True)
class GroupHoldResult(DictView):
    """服务层留位裁定 + 落账结果。"""

    adjudication: GroupHoldAdjudication
    holds: tuple[GroupHoldRecord, ...]
    replayed: bool = False

    # 便捷代理：允许直接在服务结果上访问裁定结论。
    @property
    def decisions(self) -> tuple[GroupHoldDecision, ...]:
        return self.adjudication.decisions

    @property
    def selected(self) -> tuple[GroupHoldDecision, ...]:
        return self.adjudication.selected

    @property
    def selected_tee_ids(self) -> tuple[str, ...]:
        return self.adjudication.selected_tee_ids

    @property
    def summary(self) -> dict[str, int]:
        return self.adjudication.summary

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.adjudication.to_dict(),
            "holds": [h.to_dict() for h in self.holds],
            "hold_records": [h.to_dict() for h in self.holds],
            "replayed": self.replayed,
        }


# ---------------------------------------------------------------------------
# 霜冻中断与账本事件契约
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BookingLedgerEvent(DictView):
    """只增订场账本中的一条事件（原安排 / 占位 / 退出 / 改派轨迹）。"""

    event_seq: int
    event_id: str
    event_type: str
    course_id: str
    booking_id: str
    hold_id: str
    frost_event_id: str
    tee_id: str
    original_tee_id: str
    destination_tee_id: str
    party_size: int
    spots_delta: int
    reason_code: str
    detail: dict[str, Any]
    recorded_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_seq": self.event_seq,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "course_id": self.course_id,
            "booking_id": self.booking_id,
            "hold_id": self.hold_id,
            "frost_event_id": self.frost_event_id,
            "tee_id": self.tee_id,
            "original_tee_id": self.original_tee_id,
            "current_tee_id": self.destination_tee_id or self.tee_id,
            "destination_tee_id": self.destination_tee_id,
            "party_size": self.party_size,
            "spots_delta": self.spots_delta,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "recorded_ts": self.recorded_ts,
        }


@dataclass(frozen=True)
class BookingDisposition(DictView):
    """霜冻后单个受影响订场的处置：原时段与当前去向。"""

    booking_id: str
    group_id: str
    original_tee_id: str
    original_tee_ts: int
    current_tee_id: str
    status: str
    party_size: int
    released_spots: int
    rebooked_spots: int
    reason_code: str
    events: tuple[BookingLedgerEvent, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "booking_id": self.booking_id,
            "group_id": self.group_id,
            "original_tee_id": self.original_tee_id,
            "original_tee_ts": self.original_tee_ts,
            "original_arrangement": {
                "tee_id": self.original_tee_id,
                "tee_ts": self.original_tee_ts,
                "party_size": self.party_size,
            },
            "current_tee_id": self.current_tee_id,
            "current_destination": self.current_tee_id or "unassigned",
            "status": self.status,
            "party_size": self.party_size,
            "released_spots": self.released_spots,
            "rebooked_spots": self.rebooked_spots,
            "reason_code": self.reason_code,
            "events": [e.to_dict() for e in self.events],
            "trail": [e.to_dict() for e in self.events],
        }


@dataclass(frozen=True)
class FrostDisruptionRequest:
    """突发霜冻中断请求。

    ``affected_tee_ids`` 为受霜冻影响的原时段；``reassignments`` 给出
    ``booking_id -> 目标时段`` 的改派映射；``frost_event_id`` 是本次中断的
    幂等身份，重试同一事件不会重复退出或重复释放。
    """

    frost_event_id: str
    affected_tee_ids: tuple[str, ...]
    reassignments: dict[str, str]
    course_id: str = "pebble_ridge_links"
    now_ts: int = 0
    reason_code: str = "sudden_frost"
    slot_seeds: tuple[InventorySeed, ...] = ()
    reassign_spots: dict[str, int] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], default_course_id: str = "pebble_ridge_links") -> "FrostDisruptionRequest":
        if not isinstance(raw, dict):
            raise BookingRequestFault("Frost disruption payload must be an object")
        event_id = str(
            raw.get("frost_event_id")
            or raw.get("event_id")
            or raw.get("disruption_id")
            or raw.get("frost_id")
            or raw.get("incident_id")
            or ""
        ).strip()
        affected_raw = raw.get("affected_tee_ids", raw.get("frost_tee_ids", raw.get("tee_ids", raw.get("affected", []))))
        affected: list[str] = []
        if isinstance(affected_raw, str):
            affected = [affected_raw]
        elif isinstance(affected_raw, Iterable):
            for item in affected_raw:
                if isinstance(item, dict):
                    tid = item.get("tee_id") or item.get("slot_id")
                    if tid:
                        affected.append(str(tid))
                elif item:
                    affected.append(str(item))
        reassign: dict[str, str] = {}
        reassign_spots: dict[str, int] = {}
        for item in raw.get("reassignments", raw.get("rebookings", raw.get("relocations", raw.get("moves", [])))) or []:
            if isinstance(item, dict):
                bid = str(item.get("booking_id") or item.get("booking_ref") or "").strip()
                target = str(
                    item.get("target_tee_id")
                    or item.get("destination_tee_id")
                    or item.get("new_tee_id")
                    or item.get("tee_id")
                    or ""
                ).strip()
                if bid and target:
                    reassign[bid] = target
                    if item.get("party_size") or item.get("spots"):
                        reassign_spots[bid] = max(1, int(item.get("party_size") or item.get("spots")))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                reassign[str(item[0])] = str(item[1])
        # 支持 {"booking_id": "target_tee"} 的映射形式。
        mapping = raw.get("reassignment_map") or raw.get("rebook_map")
        if isinstance(mapping, dict):
            for bid, target in mapping.items():
                if target:
                    reassign[str(bid)] = str(target)
        slot_seeds: list[InventorySeed] = []
        for item in raw.get("tee_slots", raw.get("slots", raw.get("inventory", []))) or []:
            seed = InventorySeed.from_any(item, default_course_id)
            if seed is not None:
                slot_seeds.append(seed)
        return cls(
            frost_event_id=event_id,
            affected_tee_ids=tuple(dict.fromkeys(affected)),
            reassignments=reassign,
            course_id=str(raw.get("course_id") or default_course_id),
            now_ts=int(raw.get("now_ts", raw.get("event_ts", raw.get("recorded_ts", 0))) or 0),
            reason_code=str(raw.get("reason_code") or raw.get("reason") or "sudden_frost"),
            slot_seeds=tuple(slot_seeds),
            reassign_spots=reassign_spots,
            raw=dict(raw),
        )


@dataclass(frozen=True)
class FrostDisruptionResult(DictView):
    """霜冻中断处置结果（可由账本重建）。"""

    frost_event_id: str
    course_id: str
    reason_code: str
    recorded_ts: int
    affected_count: int
    rebooked_count: int
    replayed: bool
    dispositions: tuple[BookingDisposition, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "frost_event_id": self.frost_event_id,
            "event_id": self.frost_event_id,
            "course_id": self.course_id,
            "reason_code": self.reason_code,
            "recorded_ts": self.recorded_ts,
            "affected_count": self.affected_count,
            "rebooked_count": self.rebooked_count,
            "replayed": self.replayed,
            "dispositions": [d.to_dict() for d in self.dispositions],
            "affected_bookings": [d.to_dict() for d in self.dispositions],
        }
