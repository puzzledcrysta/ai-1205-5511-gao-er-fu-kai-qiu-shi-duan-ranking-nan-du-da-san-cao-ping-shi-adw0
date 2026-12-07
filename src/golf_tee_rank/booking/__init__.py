"""兼容别名包：``golf_tee_rank.booking`` 等价于 ``booking_confirmation``。

新功能的规范子包是 :mod:`golf_tee_rank.booking_confirmation`；本包仅做
再导出，方便以 ``golf_tee_rank.booking`` 路径集成或测试。
"""

from __future__ import annotations

from golf_tee_rank.booking_confirmation import (
    BookingConfirmationService,
    BookingConfirmationFault,
    BookingConfirmationReceipt,
    BookingDisposition,
    BookingLedgerEvent,
    BookingRequest,
    BookingRequestFault,
    BookingService,
    BookingConflictFault,
    FrostDisruptionRequest,
    FrostDisruptionResult,
    GroupHoldAdjudication,
    GroupHoldArbiter,
    GroupHoldDecision,
    GroupHoldOption,
    GroupHoldPolicy,
    GroupHoldPolicyParams,
    GroupHoldRecord,
    GroupHoldRequest,
    GroupHoldResult,
    InventorySeed,
    NoRemainingSpotsFault,
    OverbookFault,
    OversellError,
    OversellFault,
    SlotInventory,
    SlotOversellFault,
    TeeBookingService,
)

__all__ = [
    "BookingConfirmationService",
    "BookingService",
    "TeeBookingService",
    "GroupHoldArbiter",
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
