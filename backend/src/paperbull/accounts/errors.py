from paperbull.platform.errors import DomainError


class EmailAlreadyRegistered(DomainError):
    code, status_code = "email_taken", 409


class WeakPassword(DomainError):
    code, status_code = "weak_password", 422


class InvalidCredentials(DomainError):
    code, status_code = "invalid_credentials", 401


class NotAuthenticated(DomainError):
    code, status_code = "not_authenticated", 401


class CsrfFailed(DomainError):
    code, status_code = "csrf_failed", 403


class TooManyAttempts(DomainError):
    code, status_code = "too_many_attempts", 429
