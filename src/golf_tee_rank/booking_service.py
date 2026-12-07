"""顶层模块兼容入口：``golf_tee_rank.booking_service``。"""

from __future__ import annotations

from golf_tee_rank.booking_confirmation import (
    BookingConfirmationService,
    BookingConfirmationFault,
    BookingConfirmationReceipt,
    BookingRequest,
    BookingRequestFault,
    GroupHoldArbiter,
    GroupHoldPolicy,
    GroupHoldRequest,
    GroupHoldResult,
    FrostDisruptionRequest,
    FrostDisruptionResult,
    SlotOversellFault,
)

BookingService = BookingConfirmationService
TeeBookingService = BookingConfirmationService

__all__ = [
    "BookingConfirmationService",
    "BookingService",
    "TeeBookingService",
    "GroupHoldArbiter",
    "GroupHoldPolicy",
    "GroupHoldRequest",
    "GroupHoldResult",
    "BookingRequest",
    "BookingConfirmationReceipt",
    "FrostDisruptionRequest",
    "FrostDisruptionResult",
    "BookingConfirmationFault",
    "BookingRequestFault",
    "SlotOversellFault",
]
