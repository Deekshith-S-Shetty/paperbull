"""Per-user order, fill and trigger events, for Task 9's relay to pick up.

Follows `market_data/live/store.py`'s shape exactly: one channel, a JSON
payload, published through whatever Redis client the caller already holds --
no new dependency, no second publish mechanism. But the *filter* is
different on purpose. Ticks are filtered by instrument subscription, an
anonymous fact true for everyone watching a symbol; an order, fill or trigger
belongs to exactly one trader. That is why every payload below carries
`user_id` in the clear -- Task 9's subscriber has to decide whose event this
is without a database round trip, and conflating the two filters would leak
one trader's activity to another. That is this milestone's one
security-shaped requirement for this piece of work.

All three event types share one channel rather than one each: a subscriber
already has to branch on the frame's own `"type"` to build the right message
(`order_update` / `fill` / `trigger_fired`), so a second axis -- which
channel -- would only be two things to keep in sync instead of one.

Every payload carries the server's own quantised strings for money,
quantity and price, matching `trading/routes.py`'s `_money` / `_price` /
`_qty` scales -- never a raw float, and never something the client is meant
to recompute. The scales are re-declared here rather than imported from
`routes.py`, which already imports `orders`, `fills` and `triggers` (this
module's callers); importing the other way would close a cycle.

Nothing here ever runs before the commit that made the event true, and
nothing in this module is the thing enforcing that -- every call site below
is required to call these functions only after its own commit has landed
(`exit_plans.py`'s Redis-after-Postgres discipline). What this module does
own is swallowing `RedisError`: every caller reaches these functions only
once its write is already durable, so centralising the catch here is correct
for all of them, for the same reason `exit_plans.settle_watch_entry` swallows
its own `RedisError` internally rather than leaving it to each call site. The
event is a convenience; the order, fill or trigger already happened --
raising here would report a successful write as a failed request, and a
trader who retries on a 500 doubles a buy or double-sells.
"""

import json
import logging
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

from paperbull.trading.models import Fill, Order

log = logging.getLogger("paperbull.trading.events")

ORDER_CHANNEL = "pb:orders"

_PAISE = Decimal("0.01")
_PRICE = Decimal("0.0001")
_QTY = Decimal("0.00000001")


def _money(value: Decimal) -> str:
    return str(value.quantize(_PAISE, rounding=ROUND_HALF_UP))


def _price(value: Decimal) -> str:
    return str(value.quantize(_PRICE, rounding=ROUND_HALF_UP))


def _qty(value: Decimal) -> str:
    return str(value.quantize(_QTY, rounding=ROUND_HALF_UP))


def _order_json(order: Order) -> dict[str, Any]:
    return {
        "id": order.id,
        "portfolio_id": order.portfolio_id,
        "instrument_id": order.instrument_id,
        "side": order.side,
        "type": order.type,
        "qty": _qty(order.qty),
        "limit_price": _price(order.limit_price) if order.limit_price is not None else None,
        "validity": order.validity,
        "status": order.status,
        "reserved_amount": (
            _money(order.reserved_amount) if order.reserved_amount is not None else None
        ),
        "trigger_reason": order.trigger_reason,
        "rejection_reason": order.rejection_reason,
        "cancel_reason": order.cancel_reason,
        "placed_at": order.placed_at.isoformat(),
        "expires_at": order.expires_at.isoformat() if order.expires_at is not None else None,
    }


def _fill_json(fill: Fill) -> dict[str, Any]:
    return {
        "order_id": fill.order_id,
        "qty": _qty(fill.qty),
        "price": _price(fill.price),
        "charges": {
            component: _money(Decimal(amount)) for component, amount in fill.charges.items()
        },
        "charges_total": _money(fill.charges_total),
        "data_quality": fill.data_quality,
        "filled_at": fill.filled_at.isoformat(),
    }


async def publish_order_update(redis: Redis, *, user_id: UUID | None, order: Order) -> None:
    """Announce an order's placement or cancellation to its owner.

    A silent no-op when `user_id is None`: a MODEL portfolio's orders (the
    strategy arena) have no human owner, so there is nobody subscribed to
    hear about them -- publishing anyway would only put a frame on the
    channel that Task 9's relay would have to filter back out.
    """
    if user_id is None:
        return
    payload = {"type": "order_update", "user_id": str(user_id), "order": _order_json(order)}
    try:
        await redis.publish(ORDER_CHANNEL, json.dumps(payload))
    except RedisError:
        log.warning(
            "publish_order_update: order %s's event could not be published; the order "
            "itself is committed regardless",
            order.id,
            exc_info=True,
        )


async def publish_fill(redis: Redis, *, user_id: UUID | None, order: Order, fill: Fill) -> None:
    """Announce a fill to the order's owner. See `publish_order_update` for

    why a `None` owner (a MODEL portfolio) is a silent no-op rather than a
    published-but-unaddressed frame.
    """
    if user_id is None:
        return
    payload = {
        "type": "fill",
        "user_id": str(user_id),
        "order": _order_json(order),
        "fill": _fill_json(fill),
    }
    try:
        await redis.publish(ORDER_CHANNEL, json.dumps(payload))
    except RedisError:
        log.warning(
            "publish_fill: order %s's fill event could not be published; the fill itself "
            "is committed regardless",
            order.id,
            exc_info=True,
        )


async def publish_trigger_fired(
    redis: Redis, *, user_id: UUID | None, order: Order, fill: Fill
) -> None:
    """Announce a stop-loss or target firing to the holding's owner. See

    `publish_order_update` for why a `None` owner (a MODEL portfolio) is a
    silent no-op rather than a published-but-unaddressed frame.
    """
    if user_id is None:
        return
    payload = {
        "type": "trigger_fired",
        "user_id": str(user_id),
        "order": _order_json(order),
        "fill": _fill_json(fill),
    }
    try:
        await redis.publish(ORDER_CHANNEL, json.dumps(payload))
    except RedisError:
        log.warning(
            "publish_trigger_fired: order %s's trigger event could not be published; the "
            "trigger's fill is committed regardless",
            order.id,
            exc_info=True,
        )
