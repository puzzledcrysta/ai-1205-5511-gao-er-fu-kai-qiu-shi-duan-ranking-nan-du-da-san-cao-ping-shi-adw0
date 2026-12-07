"""``golf_tee_rank.booking.contracts`` 兼容再导出。"""

from __future__ import annotations

from golf_tee_rank.booking_confirmation.contracts import *  # noqa: F401,F403
from golf_tee_rank.booking_confirmation.contracts import (  # noqa: F401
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
    SlotInventory,
    SlotOversellFault,
)
