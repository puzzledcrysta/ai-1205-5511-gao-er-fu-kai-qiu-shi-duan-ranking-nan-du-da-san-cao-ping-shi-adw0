"""``golf_tee_rank.tee_booking.service`` 兼容再导出。"""

from __future__ import annotations

from golf_tee_rank.booking_confirmation.service import BookingConfirmationService

TeeBookingService = BookingConfirmationService
BookingService = BookingConfirmationService

__all__ = ["BookingConfirmationService", "TeeBookingService", "BookingService"]
