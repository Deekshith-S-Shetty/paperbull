"""Tests for `trading/events.py`: the per-user order, fill and trigger events

Task 9 will relay to the owning trader's socket.

Three layers, deliberately kept apart:

* Unit tests directly against `events.py`'s three `publish_*` functions --
  the owning-user shape the brief's own Step 1 names, the `user_id is None`
  no-op for a MODEL portfolio, and `RedisError` swallowing in isolation.
* One integration test per production call site (`place_order`'s two
  branches, `cancel_order`, `fire_trigger`), proving the wiring is real
  rather than a tested-but-unused function sitting beside its caller. M2b
  shipped exactly that gap once -- a tick hook whose entire production call
  could be deleted with a green suite -- which is why this file asserts
  against the real channel for each call site rather than trusting that
  `events.py`'s own unit tests are enough.
* The end-to-end "a publish failure does not fail the order" case, mirroring
  `test_orders.py`'s identical watch-set guards (M2b) on the new Redis write
  this task adds.
"""

import json
import logging
from decimal import Decimal
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError

from paperbull.market_data.live.store import TickStore
from paperbull.platform.clock import FakeClock
from paperbull.trading.enums import (
    CancelReason,
    DataQuality,
    OrderSide,
    OrderStatus,
    OrderType,
    TriggerReason,
    Validity,
)
from paperbull.trading.events import (
    ORDER_CHANNEL,
    publish_fill,
    publish_order_update,
    publish_trigger_fired,
)
from paperbull.trading.models import ExitPlan, Fill, Order
from paperbull.trading.orders import cancel_order, place_order
from paperbull.trading.triggers import evaluate_tick, fire_trigger
from paperbull.trading.validation import OrderRequest

from .test_ledger import NOW, make_portfolio
from .test_orders import OPEN, market_buy, seed_price, sessions
from .test_schema import make_holding, make_instrument


def _order(**overrides: object) -> Order:
    fields: dict[str, object] = {
        "id": 1,
        "portfolio_id": 1,
        "instrument_id": 1,
        "side": OrderSide.BUY,
        "type": OrderType.MARKET,
        "qty": Decimal("10"),
        "limit_price": None,
        "validity": Validity.DAY,
        "status": OrderStatus.PENDING,
        "reserved_amount": None,
        "trigger_reason": None,
        "rejection_reason": None,
        "cancel_reason": None,
        "placed_at": NOW,
        "expires_at": None,
    }
    fields.update(overrides)
    return Order(**fields)  # type: ignore[arg-type]


def _fill(**overrides: object) -> Fill:
    fields: dict[str, object] = {
        "order_id": 1,
        "qty": Decimal("10"),
        "price": Decimal("1250.0000"),
        "charges": {"brokerage": "0.00", "stt": "1.25", "total": "1.25"},
        "charges_total": Decimal("1.25"),
        "data_quality": DataQuality.LIVE,
        "filled_at": NOW,
    }
    fields.update(overrides)
    return Fill(**fields)  # type: ignore[arg-type]


async def _subscribed(redis_client: Redis):
    pubsub = redis_client.pubsub()
    await pubsub.subscribe(ORDER_CHANNEL)
    return pubsub


async def _next(pubsub, *, wait_seconds: float = 2.0) -> dict | None:
    """The next real message, skipping pub/sub's own subscribe-confirmation

    frame -- the same shape `test_tick_store.py`'s
    `test_ticks_are_published_to_subscribers` already uses for `TICK_CHANNEL`.
    """
    message = None
    while message is None or message["type"] != "message":
        message = await pubsub.get_message(timeout=wait_seconds)
        if message is None:
            return None
    data = message["data"]
    return json.loads(data.decode() if isinstance(data, bytes) else data)


def limit_buy(inst, price: str, qty: str = "10") -> OrderRequest:
    return OrderRequest(
        instrument_id=inst.id,
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        qty=Decimal(qty),
        limit_price=Decimal(price),
        validity=Validity.DAY,
    )


# --- unit: shape, ownership, and the None no-op -------------------------


async def test_an_order_update_carries_the_owning_user(redis_client: Redis) -> None:
    # The whole security boundary this task exists for: a subscriber has to
    # be able to tell whose event this is without consulting the database.
    pubsub = await _subscribed(redis_client)
    user_id = uuid4()
    await publish_order_update(redis_client, user_id=user_id, order=_order(id=7))

    received = await _next(pubsub)
    await pubsub.aclose()
    assert received is not None
    assert received["type"] == "order_update"
    assert received["user_id"] == str(user_id)
    assert received["order"]["id"] == 7


async def test_a_fill_event_carries_the_order_and_the_fill(redis_client: Redis) -> None:
    pubsub = await _subscribed(redis_client)
    user_id = uuid4()
    await publish_fill(redis_client, user_id=user_id, order=_order(id=3), fill=_fill(order_id=3))

    received = await _next(pubsub)
    await pubsub.aclose()
    assert received is not None
    assert received["type"] == "fill"
    assert received["user_id"] == str(user_id)
    assert received["order"]["id"] == 3
    assert received["fill"]["order_id"] == 3
    # The server's own quantised string, not a float -- nothing for the
    # client to recompute.
    assert received["fill"]["price"] == "1250.0000"
    assert received["fill"]["charges_total"] == "1.25"


async def test_a_trigger_fired_event_names_its_reason(redis_client: Redis) -> None:
    pubsub = await _subscribed(redis_client)
    user_id = uuid4()
    order = _order(id=9, side=OrderSide.SELL, trigger_reason=TriggerReason.STOP_LOSS)
    await publish_trigger_fired(redis_client, user_id=user_id, order=order, fill=_fill(order_id=9))

    received = await _next(pubsub)
    await pubsub.aclose()
    assert received is not None
    assert received["type"] == "trigger_fired"
    assert received["order"]["id"] == 9
    assert received["order"]["trigger_reason"] == TriggerReason.STOP_LOSS
    assert received["fill"]["order_id"] == 9


async def test_a_model_portfolios_order_publishes_nothing(redis_client: Redis) -> None:
    """A MODEL portfolio (the strategy arena) has no human owner, so nobody

    is subscribed to hear about its orders -- publishing one anyway would
    only put a frame on the channel Task 9's relay would have to filter back
    out for nobody's benefit.

    Proven non-vacuously: a second, owned event is published right behind
    the unowned one, and this asserts *that* one is what the channel
    actually carries -- not merely that nothing arrived in some timeout.
    """
    pubsub = await _subscribed(redis_client)
    await publish_order_update(redis_client, user_id=None, order=_order(id=1))
    await publish_order_update(redis_client, user_id=uuid4(), order=_order(id=99))

    received = await _next(pubsub)
    await pubsub.aclose()
    assert received is not None
    assert received["order"]["id"] == 99


@pytest.mark.parametrize(
    ("publish", "log_fragment"),
    [
        (
            lambda redis: publish_order_update(redis, user_id=uuid4(), order=_order()),
            "event could not be published",
        ),
        (
            lambda redis: publish_fill(redis, user_id=uuid4(), order=_order(), fill=_fill()),
            "fill event could not be published",
        ),
        (
            lambda redis: publish_trigger_fired(
                redis, user_id=uuid4(), order=_order(), fill=_fill()
            ),
            "trigger event could not be published",
        ),
    ],
)
async def test_a_redis_fault_is_swallowed_with_a_warning(
    redis_client: Redis, monkeypatch, caplog, publish, log_fragment
) -> None:
    async def _unusable_publish(*args: object, **kwargs: object) -> None:
        raise RedisError("the order channel is unavailable")

    monkeypatch.setattr(redis_client, "publish", _unusable_publish)
    with caplog.at_level(logging.WARNING):
        await publish(redis_client)  # must not raise
    assert any(log_fragment in r.message for r in caplog.records)


# --- integration: each production call site really publishes -----------


async def test_a_pending_limit_order_publishes_an_order_update(
    db_session, redis_client: Redis
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")

    pubsub = await _subscribed(redis_client)
    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=limit_buy(inst, "1200.00"),  # below market, stays pending
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    received = await _next(pubsub)
    await pubsub.aclose()
    assert received is not None
    assert received["type"] == "order_update"
    assert received["user_id"] == str(portfolio.user_id)
    assert received["order"]["id"] == placed.order.id
    assert received["order"]["status"] == OrderStatus.PENDING


async def test_an_immediate_fill_publishes_both_an_order_update_and_a_fill(
    db_session, redis_client: Redis
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)

    pubsub = await _subscribed(redis_client)
    placed = await place_order(
        db_session, clock, store, portfolio=portfolio, request=market_buy(inst), sessions=sessions()
    )
    assert placed.fill is not None

    first = await _next(pubsub)
    second = await _next(pubsub)
    await pubsub.aclose()
    assert first is not None and second is not None
    assert {first["type"], second["type"]} == {"order_update", "fill"}
    for frame in (first, second):
        assert frame["user_id"] == str(portfolio.user_id)
        assert frame["order"]["id"] == placed.order.id
    fill_frame = first if first["type"] == "fill" else second
    assert fill_frame["fill"]["order_id"] == placed.order.id
    order_frame = second if first["type"] == "fill" else first
    assert order_frame["order"]["status"] == OrderStatus.FILLED


async def test_cancelling_an_order_publishes_an_order_update(
    db_session, redis_client: Redis
) -> None:
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")
    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=limit_buy(inst, "1200.00"),
        sessions=sessions(),
    )
    assert placed.order.status == OrderStatus.PENDING

    # Subscribed only after placing, so the queue holds just this call's own
    # event -- the placement's own `order_update` is not the one asserted.
    pubsub = await _subscribed(redis_client)
    cancelled = await cancel_order(db_session, clock, order=placed.order, redis=redis_client)
    assert cancelled.status == OrderStatus.CANCELLED

    received = await _next(pubsub)
    await pubsub.aclose()
    assert received is not None
    assert received["type"] == "order_update"
    assert received["user_id"] == str(portfolio.user_id)
    assert received["order"]["id"] == cancelled.id
    assert received["order"]["status"] == OrderStatus.CANCELLED
    # No `reason` was passed, matching a trader's own cancel route -- so the
    # event must not claim an attribution this call never made.
    assert received["order"]["cancel_reason"] is None


async def test_cancelling_an_order_for_a_corporate_action_names_the_reason(
    db_session, redis_client: Redis
) -> None:
    """The event carries the same attribution `cancel_order` just stored --

    not a second, independently-computed copy of it. `events.py`'s
    `_order_json` reads `order.cancel_reason` off the same `fresh` row
    `cancel_order` wrote and committed, so this is the one notification
    §3.4 row 1 asks for, naming the cause rather than only the new status.
    """
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst, "1250.00")
    placed = await place_order(
        db_session,
        clock,
        store,
        portfolio=portfolio,
        request=limit_buy(inst, "1200.00"),
        sessions=sessions(),
    )

    pubsub = await _subscribed(redis_client)
    cancelled = await cancel_order(
        db_session,
        clock,
        order=placed.order,
        redis=redis_client,
        reason=CancelReason.CORPORATE_ACTION,
    )
    assert cancelled.status == OrderStatus.CANCELLED

    received = await _next(pubsub)
    await pubsub.aclose()
    assert received is not None
    assert received["order"]["cancel_reason"] == CancelReason.CORPORATE_ACTION


async def test_firing_a_trigger_publishes_a_fill_and_a_trigger_fired_event(
    db_session, redis_client: Redis
) -> None:
    clock = FakeClock(NOW)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    holding = await make_holding(db_session, portfolio.id, inst.id)  # qty=100, avg_cost=1250.0000
    exit_plan = ExitPlan(
        holding_id=holding.id,
        stop_loss=Decimal("1200.00"),
        target=None,
        exit_date=None,
        created_at=NOW,
        updated_at=NOW,
    )
    db_session.add(exit_plan)
    await db_session.flush()
    decision = evaluate_tick(exit_plan, ltp=Decimal("1200.00"))
    assert decision is not None

    pubsub = await _subscribed(redis_client)
    order = await fire_trigger(
        db_session,
        clock,
        plan=exit_plan,
        decision=decision,
        data_quality=DataQuality.LIVE,
        redis=redis_client,
    )
    assert order is not None

    first = await _next(pubsub)
    second = await _next(pubsub)
    await pubsub.aclose()
    assert first is not None and second is not None
    assert {first["type"], second["type"]} == {"fill", "trigger_fired"}
    for frame in (first, second):
        assert frame["user_id"] == str(portfolio.user_id)
        assert frame["order"]["id"] == order.id
    trigger_frame = first if first["type"] == "trigger_fired" else second
    assert trigger_frame["order"]["trigger_reason"] == TriggerReason.STOP_LOSS
    assert trigger_frame["fill"]["order_id"] == order.id


# --- the M2b-shaped guarantee: a publish fault cannot fail the order ----


async def test_a_publish_failure_does_not_fail_the_order(
    db_session, redis_client: Redis, monkeypatch, caplog
) -> None:
    """A Redis fault after the commit must not report a placed order as failed.

    Identical in shape to `place_order`'s watch-set `sadd` guard (M2b, see
    `test_orders.py`): raising does not deliver the event, the order is
    committed either way, and a trader who re-submits on a 500 doubles a buy.
    """
    clock = FakeClock(OPEN)
    portfolio = await make_portfolio(db_session)
    inst = await make_instrument(db_session)
    store = TickStore(redis_client, clock)
    await seed_price(db_session, store, inst)

    async def _unusable_publish(*args: object, **kwargs: object) -> None:
        raise RedisError("the order channel is unavailable")

    monkeypatch.setattr(redis_client, "publish", _unusable_publish)

    with caplog.at_level(logging.WARNING):
        placed = await place_order(
            db_session,
            clock,
            store,
            portfolio=portfolio,
            request=market_buy(inst),
            sessions=sessions(),
        )

    # Returned normally rather than raising -- the order really did fill.
    assert placed.order.status == OrderStatus.FILLED
    assert placed.fill is not None
    assert any("could not be published" in r.message for r in caplog.records)

    order_id = placed.order.id
    await db_session.rollback()  # what `get_db` does at request end
    committed = await db_session.get(Order, order_id)
    assert committed is not None and committed.status == OrderStatus.FILLED
