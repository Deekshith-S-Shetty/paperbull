class OrderSide:
    """Which direction an order trades."""

    BUY = "buy"
    SELL = "sell"


class OrderType:
    """How an order's price is determined."""

    MARKET = "market"
    LIMIT = "limit"


class OrderStatus:
    """Lifecycle states of an order."""

    PENDING = "pending"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    EXPIRED = "expired"


class Validity:
    """How long an order remains eligible to fill."""

    DAY = "DAY"
    GTC = "GTC"


class LedgerType:
    """The kind of cash movement a ledger entry represents."""

    INITIAL = "initial"
    BUY = "buy"
    SELL = "sell"
    CHARGES = "charges"
    DIVIDEND = "dividend"
    RESERVE = "reserve"
    RELEASE = "release"
    RESET = "reset"
    # The fractional share a consolidation leaves at an ISIN succession, paid
    # out in cash (ISIN-successions fix round, M-1). 12 characters, within
    # `cash_ledger.type`'s String(16).
    CASH_IN_LIEU = "cash_in_lieu"


class DataQuality:
    """How trustworthy a piece of market data is."""

    LIVE = "live"
    DELAYED = "delayed"
    RECONCILED = "reconciled"


class PortfolioKind:
    """Whether a portfolio belongs to a user or a model strategy."""

    USER = "user"
    MODEL = "model"


class PortfolioStatus:
    """Whether a portfolio is still tradeable."""

    ACTIVE = "active"
    ARCHIVED = "archived"


class TriggerReason:
    """Why an order was placed by the engine rather than by a person."""

    STOP_LOSS = "stop_loss"
    TARGET = "target"
    EXIT_DATE = "exit_date"


class CancelReason:
    """Why an existing order was cancelled by the engine rather than by the

    trader who placed it. `Order.cancel_reason` is `None` for a trader's own
    `POST /orders/{id}/cancel` and for `reset_portfolio`'s bulk cancel --
    neither has ever needed telling apart from the other, so neither gets a
    member here; only the one caller §3.4 requires a notification for does.
    """

    CORPORATE_ACTION = "corporate_action"
