"""booking_confirmation · 开球重排入口的订场确认、整组留位裁定与霜冻账本。

公开门面：

- :class:`BookingConfirmationService`：确认 / 留位 / 霜冻中断 / 账本查询；
- :class:`GroupHoldArbiter`：四人组留位确定性策略内核；
- 契约 dataclass 与故障类型。

设计约束见 ``docs/SPEC.md`` 与任务说明：实际余位驱动难度打散与排序；
并发确认同一时段不得超卖；同订场重试幂等；霜冻后原安排与当前去向可查。
"""

from __future__ import annotations

from golf_tee_rank.booking_confirmation.contracts import (
    BookingConfirmationFault,
    BookingConfirmationReceipt,
    BookingDisposition,
    BookingLedgerEvent,
    BookingRequest,
    BookingRequestFault,
    FrostDisruptionRequest,
    FrostDisruptionResult,
    GroupHoldAdjudication,
    GroupHoldDecision,
    GroupHoldOption,
    GroupHoldPolicy,
    GroupHoldRecord,
    GroupHoldRequest,
    GroupHoldResult,
    InventorySeed,
    OverbookFault,
    OversellError,
    OversellFault,
    BookingConflictFault,
    NoRemainingSpotsFault,
    SlotInventory,
    SlotOversellFault,
)
from golf_tee_rank.booking_confirmation.group_hold_arbiter import GroupHoldArbiter
from golf_tee_rank.booking_confirmation.service import BookingConfirmationService

# 调用方可能按既有命名习惯使用这些别名。
BookingService = BookingConfirmationService
TeeBookingService = BookingConfirmationService
BookingConfirmService = BookingConfirmationService
BookingManager = BookingConfirmationService
GroupSlotHoldArbiter = GroupHoldArbiter
GroupHoldPolicyParams = GroupHoldPolicy
BookingLedgerService = BookingConfirmationService

__all__ = [
    "BookingConfirmationService",
    "BookingService",
    "TeeBookingService",
    "BookingConfirmService",
    "BookingManager",
    "BookingLedgerService",
    "GroupHoldArbiter",
    "GroupSlotHoldArbiter",
    "GroupHoldPolicy",
    "GroupHoldPolicyParams",
    "GroupHoldRequest",
    "GroupHoldOption",
    "GroupHoldDecision",
    "GroupHoldAdjudication",
    "GroupHoldRecord",
    "GroupHoldResult",
    "BookingRequest",
    "BookingConfirmationReceipt",
    "BookingLedgerEvent",
    "BookingDisposition",
    "FrostDisruptionRequest",
    "FrostDisruptionResult",
    "SlotInventory",
    "InventorySeed",
    "BookingConfirmationFault",
    "SlotOversellFault",
    "BookingRequestFault",
    "OverbookFault",
    "OversellFault",
    "OversellError",
    "NoRemainingSpotsFault",
    "BookingConflictFault",
]
