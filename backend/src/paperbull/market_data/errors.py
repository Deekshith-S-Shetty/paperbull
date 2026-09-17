from paperbull.platform.errors import DomainError


class InstrumentNotFound(DomainError):
    code, status_code = "instrument_not_found", 404


class InvalidDateRange(DomainError):
    code, status_code = "invalid_range", 422
