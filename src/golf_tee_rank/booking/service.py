"""``golf_tee_rank.booking.service`` 兼容再导出。"""

from __future__ import annotations

from golf_tee_rank.booking_confirmation.service import BookingConfirmationService

# 常见命名别名。
BookingService = BookingConfirmationService
BookingLedgerService = BookingConfirmationService
TeeBookingService = BookingConfirmationService
BookingConfirmService = BookingConfirmationService

__all__ = [
    "BookingConfirmationService",
    "BookingService",
    "BookingLedgerService",
    "TeeBookingService",
    "BookingConfirmService",
]
