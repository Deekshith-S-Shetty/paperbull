from paperbull.platform.errors import DomainError


class PortfolioNotFound(DomainError):
    code, status_code = "portfolio_not_found", 404


class NotYourPortfolio(DomainError):
    code, status_code = "forbidden", 403


class PortfolioAlreadyArchived(DomainError):
    code, status_code = "portfolio_already_archived", 409


class OrderRejected(DomainError):
    code, status_code = "order_rejected", 422


class OrderNotFound(DomainError):
    code, status_code = "order_not_found", 404


class OrderNotCancellable(DomainError):
    code, status_code = "order_not_cancellable", 409


class OrderNotFillable(DomainError):
    code, status_code = "order_not_fillable", 409


class ExitPlanInvalid(DomainError):
    code, status_code = "exit_plan_invalid", 422


class HoldingNotFound(DomainError):
    code, status_code = "holding_not_found", 404


class ExitPlanNotFound(DomainError):
    code, status_code = "exit_plan_not_found", 404
