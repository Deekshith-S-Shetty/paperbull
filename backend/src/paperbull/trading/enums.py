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
