class TicketingError(Exception):
    status_code = 400
    detail = "Bad request"


class HoldNotFound(TicketingError):
    status_code = 404
    detail = "Hold not found"


class SeatTaken(TicketingError):
    status_code = 409
    detail = "Seat is already held or sold"


class HoldExpired(TicketingError):
    status_code = 409
    detail = "Hold expired and someone else took the seat"


class PaymentAlreadyStarted(TicketingError):
    status_code = 409
    detail = "Payment already started for this hold"


class RateLimited(TicketingError):
    status_code = 429
    detail = "Too many requests"


class SeatLimitReached(TicketingError):
    status_code = 403
    detail = "Seat limit per user reached for this show"


class InvalidSignature(TicketingError):
    status_code = 401
    detail = "Invalid webhook signature"


class UnknownPartner(TicketingError):
    status_code = 404
    detail = "Unknown payment partner"
