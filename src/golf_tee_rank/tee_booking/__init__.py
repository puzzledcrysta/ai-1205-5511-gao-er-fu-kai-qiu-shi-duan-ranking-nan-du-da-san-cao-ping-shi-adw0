"""兼容别名包：``golf_tee_rank.tee_booking`` 等价于 ``booking_confirmation``。"""

from __future__ import annotations

from golf_tee_rank.booking_confirmation import (
    BookingConfirmationService,
    BookingConfirmationFault,
    BookingConfirmationReceipt,
    BookingDisposition,
    BookingLedgerEvent,
    BookingRequest,
    BookingRequestFault,
    FrostDisruptionRequest,
    FrostDisruptionResult,
    GroupHoldAdjudication,
    GroupHoldArbiter,
    GroupHoldDecision,
    GroupHoldOption,
    GroupHoldPolicy,
    GroupHoldRecord,
    GroupHoldRequest,
    GroupHoldResult,
    InventorySeed,
    SlotInventory,
    SlotOversellFault,
)

TeeBookingService = BookingConfirmationService
BookingService = BookingConfirmationService

__all__ = [
    "BookingConfirmationService",
    "TeeBookingService",
    "BookingService",
    "GroupHoldArbiter",
    "GroupHoldPolicy",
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
]
