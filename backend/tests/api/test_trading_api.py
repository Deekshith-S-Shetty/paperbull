from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import delete

from paperbull.market_data.calendar.domain import TradingCalendar
from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.indices import ensure_index_instrument
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.store import LTP_KEY, Quote, TickStore
from paperbull.market_data.series import keys
from paperbull.market_data.series.repository import SeriesPoint, upsert_points
from paperbull.market_data.sessions import NseSessions
from paperbull.platform.clock import IST, FakeClock
from paperbull.trading import ledger
from paperbull.trading.enums import (
    LedgerType,
    OrderSide,
    OrderStatus,
    OrderType,
    TriggerReason,
    Validity,
)
from paperbull.trading.models import Order
from paperbull.trading.snapshots import write_snapshot

from .conftest import PASSWORD, ApiHarness, signup

PRICE = Decimal("1250.00")


async def create_portfolio(api: ApiHarness, csrf: str, name: str = "Practice") -> dict:
    response = await api.client.post(
        "/api/v1/portfolios",
        json={"name": name},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def buy(
    api: ApiHarness, csrf: str, portfolio_id: int, instrument_id: int, qty: str = "10"
) -> dict:
    """Place a filling market buy, so the portfolio ends up with a holding on

    `instrument_id` -- the exit-plan routes need a real holding row, and this
    is the only way the HTTP API creates one.
    """
    response = await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio_id,
            "instrument_id": instrument_id,
            "side": "buy",
            "type": "market",
            "qty": qty,
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def seed_tradeable_instrument(api: ApiHarness, db_session, redis_client) -> Instrument:
    """Insert a tradeable NSE instrument, publish a live ₹1,250 quote for it,

    and seed one daily candle so `average_daily_traded` has something to
    average. Committed (not just flushed): the app under test opens its own
    sessions on a separate connection from `db_session`, so anything only
    flushed here would be invisible to every route.
    """
    now = api.clock.now()
    inst = Instrument(
        isin="INE002A01018",
        symbol="RELIANCE",
        name="Reliance Industries Ltd",
        series="EQ",
        symbol_as_of=now.date(),
        created_at=now,
        updated_at=now,
        tick_size_paise=5,
        asset_class="nse_equity",
    )
    db_session.add(inst)
    await db_session.flush()

    store = TickStore(redis_client, api.clock)
    await store.publish(
        [
            Quote(
                instrument_id=inst.id,
                last_price=PRICE,
                close_price=PRICE,
                volume=None,
                ts=now,
                source="upstox_ws",
                mode="live",
            )
        ]
    )

    trade_date = now.astimezone(IST).date() - timedelta(days=3)
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=trade_date,
            open=PRICE,
            high=PRICE,
            low=PRICE,
            close=PRICE,
            prev_close=PRICE,
            volume=1_000_000,
            turnover=Decimal("1250000000"),
            source="nse_bhavcopy",
        )
    )
    await db_session.commit()
    return inst


async def seed_cheap_instrument(api: ApiHarness, db_session, redis_client) -> Instrument:
    """A one-rupee instrument -- used to show that a tiny sale's flat ₹15.34

    depository charge can exceed its proceeds, so `net_cash_effect` must stay
    negative rather than being clamped to zero (same defect class as the
    negative-cash bug M2a fixed).
    """
    now = api.clock.now()
    inst = Instrument(
        isin="INE999999999",
        symbol="PENNY",
        name="Penny Testco Ltd",
        series="EQ",
        symbol_as_of=now.date(),
        created_at=now,
        updated_at=now,
        tick_size_paise=5,
        asset_class="nse_equity",
    )
    db_session.add(inst)
    await db_session.flush()

    store = TickStore(redis_client, api.clock)
    price = Decimal("1.00")
    await store.publish(
        [
            Quote(
                instrument_id=inst.id,
                last_price=price,
                close_price=price,
                volume=None,
                ts=now,
                source="upstox_ws",
                mode="live",
            )
        ]
    )

    trade_date = now.astimezone(IST).date() - timedelta(days=3)
    db_session.add(
        CandleDaily(
            instrument_id=inst.id,
            trade_date=trade_date,
            open=price,
            high=price,
            low=price,
            close=price,
            prev_close=price,
            volume=1_000_000,
            turnover=Decimal("1000000"),
            source="nse_bhavcopy",
        )
    )
    await db_session.commit()
    return inst


async def test_every_trading_route_needs_a_session(api: ApiHarness) -> None:
    for method, path in [
        ("get", "/api/v1/portfolios"),
        ("post", "/api/v1/portfolios"),
        ("get", "/api/v1/portfolios/1"),
        ("get", "/api/v1/portfolios/1/holdings"),
        ("get", "/api/v1/portfolios/1/orders"),
        ("get", "/api/v1/portfolios/1/fills"),
        ("get", "/api/v1/portfolios/1/snapshots"),
        ("post", "/api/v1/orders"),
        ("post", "/api/v1/orders/preview"),
        ("post", "/api/v1/orders/1/cancel"),
        ("get", "/api/v1/watchlist"),
        ("post", "/api/v1/watchlist"),
        ("delete", "/api/v1/watchlist/1"),
    ]:
        response = await api.client.request(method, path, json={})
        assert response.status_code == 401, f"{method} {path} was not protected"


async def test_mutating_trading_routes_reject_a_session_without_csrf(api: ApiHarness) -> None:
    """A logged-in request with no CSRF header must be refused, not just an

    unauthenticated one -- otherwise a page on another origin could ride the
    session cookie to place trades, cancel orders, or reset a portfolio.
    """
    await signup(api.client, "a@example.com")
    for method, path, body in [
        ("post", "/api/v1/portfolios", {"name": "Practice"}),
        ("post", "/api/v1/portfolios/1/reset", None),
        (
            "post",
            "/api/v1/orders",
            {
                "portfolio_id": 1,
                "instrument_id": 1,
                "side": "buy",
                "type": "market",
                "qty": "1",
                "validity": "DAY",
            },
        ),
        (
            "post",
            "/api/v1/orders/preview",
            {
                "portfolio_id": 1,
                "instrument_id": 1,
                "side": "buy",
                "type": "market",
                "qty": "1",
                "validity": "DAY",
            },
        ),
        ("post", "/api/v1/orders/1/cancel", None),
        ("post", "/api/v1/watchlist", {"instrument_id": 1}),
        ("delete", "/api/v1/watchlist/1", None),
        ("put", "/api/v1/portfolios/1/holdings/1/exit-plan", {"stop_loss": "1200.00"}),
        ("delete", "/api/v1/portfolios/1/holdings/1/exit-plan", None),
    ]:
        # `.request(...)`, not `getattr(api.client, method)(...)`: httpx's
        # `delete()` convenience method takes no body, and `/watchlist/{id}`
        # is this table's first DELETE entry.
        response = await api.client.request(method, path, json=body)
        assert response.status_code == 403, f"{method} {path} was not CSRF-protected"
        assert response.json()["error"]["code"] == "csrf_failed"


async def test_a_new_portfolio_starts_with_ten_lakh(api: ApiHarness) -> None:
    signed_up = await signup(api.client, "a@example.com")
    body = await create_portfolio(api, signed_up["csrf_token"])
    assert body["cash"] == "1000000.00"
    assert body["starting_capital"] == "1000000.00"
    assert body["status"] == "active"


async def test_you_cannot_read_someone_elses_portfolio(api: ApiHarness) -> None:
    owner = await signup(api.client, "owner@example.com")
    mine = await create_portfolio(api, owner["csrf_token"])
    await api.client.post("/api/v1/auth/logout")
    await signup(api.client, "intruder@example.com")

    response = await api.client.get(f"/api/v1/portfolios/{mine['id']}")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"


async def test_placing_a_market_buy_fills_and_shows_up_in_holdings(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    response = await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["order"]["status"] == "filled"
    assert body["fill"] is not None
    assert Decimal(body["fill"]["charges_total"]) > 0
    assert body["warnings"] == []

    holdings = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/holdings")).json()
    assert len(holdings) == 1
    assert holdings[0]["qty"] == "10.00000000"
    assert holdings[0]["symbol"] == inst.symbol
    # A price is known, so market value and unrealised P&L are real numbers.
    assert holdings[0]["market_value"] is not None
    assert holdings[0]["data_quality"] == "live"


async def test_an_unaffordable_order_is_rejected_with_a_usable_message(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    response = await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "100000",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "order_rejected"
    assert "cash" in response.json()["error"]["message"]
    # Rejected for a reason unrelated to the instrument -- the instrument
    # itself is real, so the streamer must still pick it up.
    assert inst.id in await TickStore(redis_client, api.clock).interested()


async def test_placing_an_order_for_an_unknown_instrument_registers_no_interest(
    api: ApiHarness, redis_client
) -> None:
    """The bogus-id hole `market_data/live_routes.py` already guards against:

    `pb:interest` is a shared set the streamer key-maps on every poll, so an
    id that names no instrument must never land in it, or any logged-in
    client could pad the set without bound.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)

    response = await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": 999_999,
            "side": "buy",
            "type": "market",
            "qty": "1",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "order_rejected"
    assert await TickStore(redis_client, api.clock).interested() == set()


async def test_placing_an_order_registers_interest_so_the_streamer_subscribes(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "1",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert inst.id in await TickStore(redis_client, api.clock).interested()


async def test_a_pending_order_can_be_cancelled_and_returns_the_cash(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    placed = (
        await api.client.post(
            "/api/v1/orders",
            json={
                "portfolio_id": portfolio["id"],
                "instrument_id": inst.id,
                "side": "buy",
                "type": "limit",
                "qty": "10",
                "limit_price": "1000.00",
                "validity": "DAY",
            },
            headers={"X-CSRF-Token": csrf},
        )
    ).json()
    assert placed["order"]["status"] == "pending"
    reserved = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}")).json()["cash"]
    assert Decimal(reserved) < Decimal("1000000.00")

    cancelled = await api.client.post(
        f"/api/v1/orders/{placed['order']['id']}/cancel",
        headers={"X-CSRF-Token": csrf},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    # A trader's own cancel route passes no reason, and `OrderOut` must
    # actually carry the field for a disconnected or later-reconnecting
    # trader to read -- unlike `trigger_reason`, which M2d found absent
    # from this same schema (deferred item 21).
    assert cancelled.json()["cancel_reason"] is None
    assert (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}")).json()[
        "cash"
    ] == "1000000.00"


async def test_you_cannot_cancel_someone_elses_order(
    api: ApiHarness, db_session, redis_client
) -> None:
    owner = await signup(api.client, "owner@example.com")
    owner_csrf = owner["csrf_token"]
    portfolio = await create_portfolio(api, owner_csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    placed = (
        await api.client.post(
            "/api/v1/orders",
            json={
                "portfolio_id": portfolio["id"],
                "instrument_id": inst.id,
                "side": "buy",
                "type": "limit",
                "qty": "1",
                "limit_price": "1000.00",
                "validity": "DAY",
            },
            headers={"X-CSRF-Token": owner_csrf},
        )
    ).json()
    await api.client.post("/api/v1/auth/logout")
    intruder = await signup(api.client, "intruder@example.com")

    response = await api.client.post(
        f"/api/v1/orders/{placed['order']['id']}/cancel",
        headers={"X-CSRF-Token": intruder["csrf_token"]},
    )
    assert response.status_code in (403, 404)


async def test_reset_archives_the_old_portfolio(api: ApiHarness) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    fresh = await api.client.post(
        f"/api/v1/portfolios/{portfolio['id']}/reset",
        headers={"X-CSRF-Token": csrf},
    )
    assert fresh.status_code == 201
    assert fresh.json()["id"] != portfolio["id"]
    old = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}")).json()
    assert old["status"] == "archived"


async def test_you_cannot_reset_an_already_archived_portfolio(api: ApiHarness) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    await api.client.post(
        f"/api/v1/portfolios/{portfolio['id']}/reset", headers={"X-CSRF-Token": csrf}
    )

    again = await api.client.post(
        f"/api/v1/portfolios/{portfolio['id']}/reset", headers={"X-CSRF-Token": csrf}
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "portfolio_already_archived"


async def test_ownership_enforced_on_every_portfolio_scoped_route(api: ApiHarness) -> None:
    """Every route that takes a portfolio id (in the path, or in the body for

    order placement) must check ownership itself -- not rely on the caller
    happening to pass their own id. A later "optimisation" that filtered a
    query on the path parameter instead of calling `get_portfolio` would stay
    green without this.
    """
    owner = await signup(api.client, "owner@example.com")
    portfolio = await create_portfolio(api, owner["csrf_token"])
    await api.client.post("/api/v1/auth/logout")
    intruder = await signup(api.client, "intruder@example.com")
    csrf = intruder["csrf_token"]

    checks = [
        ("get", f"/api/v1/portfolios/{portfolio['id']}", None, {}),
        ("get", f"/api/v1/portfolios/{portfolio['id']}/holdings", None, {}),
        ("get", f"/api/v1/portfolios/{portfolio['id']}/orders", None, {}),
        (
            "get",
            f"/api/v1/portfolios/{portfolio['id']}/orders?trigger_reason=stop_loss",
            None,
            {},
        ),
        ("get", f"/api/v1/portfolios/{portfolio['id']}/fills", None, {}),
        ("get", f"/api/v1/portfolios/{portfolio['id']}/snapshots", None, {}),
        ("post", f"/api/v1/portfolios/{portfolio['id']}/reset", None, {"X-CSRF-Token": csrf}),
        (
            "post",
            "/api/v1/orders",
            {
                "portfolio_id": portfolio["id"],
                "instrument_id": 1,
                "side": "buy",
                "type": "market",
                "qty": "1",
                "validity": "DAY",
            },
            {"X-CSRF-Token": csrf},
        ),
    ]
    for method, path, body, headers in checks:
        response = await api.client.request(method, path, json=body, headers=headers)
        assert response.status_code == 403, f"{method} {path}"
        assert response.json()["error"]["code"] == "forbidden"


async def test_listing_portfolios_only_shows_your_own(api: ApiHarness) -> None:
    owner = await signup(api.client, "owner@example.com")
    await create_portfolio(api, owner["csrf_token"], name="Owner's")
    await api.client.post("/api/v1/auth/logout")
    intruder = await signup(api.client, "intruder@example.com")
    await create_portfolio(api, intruder["csrf_token"], name="Intruder's")

    listed = (await api.client.get("/api/v1/portfolios")).json()
    assert [p["name"] for p in listed] == ["Intruder's"]


async def test_the_status_filter_on_orders_actually_filters(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    filled = (
        await api.client.post(
            "/api/v1/orders",
            json={
                "portfolio_id": portfolio["id"],
                "instrument_id": inst.id,
                "side": "buy",
                "type": "market",
                "qty": "1",
                "validity": "DAY",
            },
            headers={"X-CSRF-Token": csrf},
        )
    ).json()
    pending = (
        await api.client.post(
            "/api/v1/orders",
            json={
                "portfolio_id": portfolio["id"],
                "instrument_id": inst.id,
                "side": "buy",
                "type": "limit",
                "qty": "1",
                "limit_price": "1000.00",
                "validity": "DAY",
            },
            headers={"X-CSRF-Token": csrf},
        )
    ).json()
    assert filled["order"]["status"] == "filled"
    assert pending["order"]["status"] == "pending"

    only_pending = (
        await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/orders?status=pending")
    ).json()
    assert [o["id"] for o in only_pending] == [pending["order"]["id"]]

    only_filled = (
        await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/orders?status=filled")
    ).json()
    assert [o["id"] for o in only_filled] == [filled["order"]["id"]]


async def _seed_trigger_order(
    db_session,
    clock: FakeClock,
    *,
    portfolio_id: int,
    instrument_id: int,
    trigger_reason: str,
    status: str = OrderStatus.FILLED,
) -> Order:
    """Insert an order the way `fire_trigger` would have produced one --

    directly, rather than wiring up a full exit plan, a tick and a real
    `fire_trigger` round trip. `test_triggers.py` and `test_sweeps.py`
    already cover that machinery; what a route test needs is only a row
    with `trigger_reason` set to filter on, the same way
    `test_a_snapshots_cash_is_what_was_stored_not_a_later_ledger_balance`
    above writes a snapshot directly rather than waiting for the sweep that
    would otherwise produce one.
    """
    order = Order(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        side=OrderSide.SELL,
        type=OrderType.MARKET,
        qty=Decimal("1"),
        limit_price=None,
        validity=Validity.DAY,
        status=status,
        trigger_reason=trigger_reason,
        placed_at=clock.now(),
    )
    db_session.add(order)
    await db_session.commit()
    return order


async def test_the_trigger_reason_filter_on_orders_actually_filters(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    # A hand-placed order: no trigger reason at all. Must never show up
    # under any trigger_reason filter.
    manual = await buy(api, csrf, portfolio["id"], inst.id)

    stop_loss_order = await _seed_trigger_order(
        db_session,
        api.clock,
        portfolio_id=portfolio["id"],
        instrument_id=inst.id,
        trigger_reason=TriggerReason.STOP_LOSS,
    )
    target_order = await _seed_trigger_order(
        db_session,
        api.clock,
        portfolio_id=portfolio["id"],
        instrument_id=inst.id,
        trigger_reason=TriggerReason.TARGET,
    )

    only_stop_loss = (
        await api.client.get(
            f"/api/v1/portfolios/{portfolio['id']}/orders?trigger_reason=stop_loss"
        )
    ).json()
    assert [o["id"] for o in only_stop_loss] == [stop_loss_order.id]

    only_target = (
        await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/orders?trigger_reason=target")
    ).json()
    assert [o["id"] for o in only_target] == [target_order.id]

    unfiltered = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/orders")).json()
    assert {o["id"] for o in unfiltered} == {
        manual["order"]["id"],
        stop_loss_order.id,
        target_order.id,
    }


async def test_an_unknown_trigger_reason_on_orders_is_a_422_not_an_empty_list(
    api: ApiHarness,
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api, signed_up["csrf_token"])

    response = await api.client.get(
        f"/api/v1/portfolios/{portfolio['id']}/orders?trigger_reason=not_a_real_reason"
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_the_status_and_trigger_reason_filters_on_orders_compose(
    api: ApiHarness, db_session, redis_client
) -> None:
    """Status and trigger reason are independent filters -- a caller who

    sets both must get their intersection, not either one alone. Three rows
    are seeded so that each filter, applied on its own, would match a
    *different* row than the other -- an implementation that ORs the two
    conditions together instead of ANDing them would return more than one
    row for the query below; only the AND reading returns exactly one.
    """
    signed_up = await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api, signed_up["csrf_token"])
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    # Matches both filters -- the one row the AND query must return.
    both = await _seed_trigger_order(
        db_session,
        api.clock,
        portfolio_id=portfolio["id"],
        instrument_id=inst.id,
        trigger_reason=TriggerReason.STOP_LOSS,
        status=OrderStatus.FILLED,
    )
    # Matches `status=filled` but not `trigger_reason=stop_loss`. An OR
    # would wrongly include this row.
    await _seed_trigger_order(
        db_session,
        api.clock,
        portfolio_id=portfolio["id"],
        instrument_id=inst.id,
        trigger_reason=TriggerReason.TARGET,
        status=OrderStatus.FILLED,
    )
    # Matches `trigger_reason=stop_loss` but not `status=filled`. An OR
    # would wrongly include this row too.
    await _seed_trigger_order(
        db_session,
        api.clock,
        portfolio_id=portfolio["id"],
        instrument_id=inst.id,
        trigger_reason=TriggerReason.STOP_LOSS,
        status=OrderStatus.PENDING,
    )

    response = await api.client.get(
        f"/api/v1/portfolios/{portfolio['id']}/orders?status=filled&trigger_reason=stop_loss"
    )
    assert response.status_code == 200
    assert [o["id"] for o in response.json()] == [both.id]


async def test_orders_and_fills_break_ties_by_id_not_arbitrarily(
    api: ApiHarness, db_session, redis_client
) -> None:
    """Under the harness's fake clock, two orders placed back to back share

    one `placed_at`/`filled_at` instant, so an ordering that only sorts on
    that timestamp leaves the tie to whatever Postgres feels like -- measured
    coming back oldest-first, the opposite of "most recent first".
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    first = (
        await api.client.post(
            "/api/v1/orders",
            json={
                "portfolio_id": portfolio["id"],
                "instrument_id": inst.id,
                "side": "buy",
                "type": "market",
                "qty": "1",
                "validity": "DAY",
            },
            headers={"X-CSRF-Token": csrf},
        )
    ).json()
    second = (
        await api.client.post(
            "/api/v1/orders",
            json={
                "portfolio_id": portfolio["id"],
                "instrument_id": inst.id,
                "side": "buy",
                "type": "market",
                "qty": "1",
                "validity": "DAY",
            },
            headers={"X-CSRF-Token": csrf},
        )
    ).json()
    assert first["order"]["id"] != second["order"]["id"]

    orders = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/orders")).json()
    assert [o["id"] for o in orders] == [second["order"]["id"], first["order"]["id"]]

    fills = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/fills")).json()
    assert [f["order_id"] for f in fills] == [second["order"]["id"], first["order"]["id"]]


async def test_the_same_order_serialises_identically_from_both_endpoints(
    api: ApiHarness, db_session, redis_client
) -> None:
    """`POST /orders` and `GET .../orders` must agree string-for-string, or a

    frontend caching one response and refetching the other sees the same
    order change shape underneath it.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    placed = (
        await api.client.post(
            "/api/v1/orders",
            json={
                "portfolio_id": portfolio["id"],
                "instrument_id": inst.id,
                "side": "buy",
                "type": "limit",
                "qty": "10",
                "limit_price": "1000.00",
                "validity": "DAY",
            },
            headers={"X-CSRF-Token": csrf},
        )
    ).json()

    listed = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/orders")).json()
    assert len(listed) == 1
    assert listed[0]["qty"] == placed["order"]["qty"] == "10.00000000"
    assert listed[0]["limit_price"] == placed["order"]["limit_price"] == "1000.0000"


async def test_the_same_fill_serialises_identically_from_both_endpoints(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    placed = (
        await api.client.post(
            "/api/v1/orders",
            json={
                "portfolio_id": portfolio["id"],
                "instrument_id": inst.id,
                "side": "buy",
                "type": "market",
                "qty": "10",
                "validity": "DAY",
            },
            headers={"X-CSRF-Token": csrf},
        )
    ).json()
    assert placed["fill"] is not None

    fills = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/fills")).json()
    assert len(fills) == 1
    assert fills[0]["qty"] == placed["fill"]["qty"] == "10.00000000"
    assert fills[0]["price"] == placed["fill"]["price"]
    assert fills[0]["charges_total"] == placed["fill"]["charges_total"]


async def test_selling_a_holding_reduces_it_and_charges_a_dp_fee(
    api: ApiHarness, db_session, redis_client
) -> None:
    """Nothing else at route level exercises the sell path: a different

    charge breakdown (the depository charge applies) and holdings reduction
    rather than accumulation.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )

    sold = (
        await api.client.post(
            "/api/v1/orders",
            json={
                "portfolio_id": portfolio["id"],
                "instrument_id": inst.id,
                "side": "sell",
                "type": "market",
                "qty": "4",
                "validity": "DAY",
            },
            headers={"X-CSRF-Token": csrf},
        )
    ).json()
    assert sold["order"]["status"] == "filled"
    assert sold["fill"] is not None
    # A sell's charge breakdown includes the depository charge; a buy's does not.
    assert Decimal(sold["fill"]["charges"]["dp"]) > 0

    holdings = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/holdings")).json()
    assert holdings[0]["qty"] == "6.00000000"


async def test_when_no_price_is_known_value_and_pnl_and_data_quality_are_all_null(
    api: ApiHarness, db_session, redis_client
) -> None:
    """A missing price is not a zero price: market value, unrealised P&L and

    data quality all stay null together -- collapsing any one of them to a
    default would misreport a holding with no known price as worth nothing,
    or as confidently priced.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    # Remove *every* source of a price, not just the live one. The shared
    # fixture seeds a daily candle too (`average_daily_traded` needs one to
    # price the order above), and since the holdings route falls back to the
    # last close, deleting only the tick would leave this instrument priced --
    # which is the whole point of that fallback, and would make this test's
    # premise false rather than its subject wrong.
    await redis_client.delete(LTP_KEY.format(instrument_id=inst.id))
    await db_session.execute(delete(CandleDaily).where(CandleDaily.instrument_id == inst.id))
    await db_session.commit()

    holdings = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/holdings")).json()
    assert holdings[0]["last_price"] is None
    assert holdings[0]["market_value"] is None
    assert holdings[0]["unrealised_pnl"] is None
    assert holdings[0]["data_quality"] is None


async def test_a_delayed_price_labels_the_holding_delayed_not_live(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    # Republish the same instrument's quote in delayed mode.
    store = TickStore(redis_client, api.clock)
    await store.publish(
        [
            Quote(
                instrument_id=inst.id,
                last_price=PRICE,
                close_price=PRICE,
                volume=None,
                ts=api.clock.now(),
                source="upstox_ws",
                mode="delayed",
            )
        ]
    )

    holdings = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/holdings")).json()
    assert holdings[0]["data_quality"] == "delayed"
    assert holdings[0]["market_value"] is not None


async def test_an_asset_class_with_no_registered_sessions_fails_honestly_not_with_a_500(
    api: ApiHarness, db_session
) -> None:
    """`sessions_for` raises for an asset class nothing has registered

    `MarketSessions` for. `POST /orders` is the first caller that can reach
    that seam; it must fail as a clean 422, not an unhandled 500.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)

    now = api.clock.now()
    inst = Instrument(
        isin="INE999999999",
        symbol="CRYPTOX",
        name="Crypto X",
        series="EQ",
        symbol_as_of=now.date(),
        created_at=now,
        updated_at=now,
        tick_size_paise=5,
        asset_class="crypto",
    )
    db_session.add(inst)
    await db_session.commit()

    response = await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "1",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unknown_asset_class"


async def test_previewing_an_order_returns_the_figures_the_fill_will_use(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    body = {
        "portfolio_id": portfolio["id"],
        "instrument_id": inst.id,
        "side": "buy",
        "type": "market",
        "qty": "10",
        "validity": "DAY",
    }
    preview = await api.client.post(
        "/api/v1/orders/preview", json=body, headers={"X-CSRF-Token": csrf}
    )
    assert preview.status_code == 200, preview.text
    quoted = preview.json()
    assert Decimal(quoted["charges_total"]) > 0
    assert quoted["market_open"] is True
    assert quoted["fills_now"] is True
    assert quoted["available_cash"] == "1000000.00"
    assert set(quoted["charges"]) >= {"stt", "exchange_txn", "gst", "stamp_duty"}
    # A market order always slips, if only by the 0.05% base -- nothing else
    # proves `slippage_pct` is wired to the real fraction rather than stubbed.
    # Pinned exactly, not just "> 0": the impact term is otherwise invisible,
    # because 1250 x 1.000501 = 1250.62625 and the base-only 1250.625 both ceil
    # to the same 1250.65 tick, so every charge figure is identical with or
    # without it. 0.0005 + 0.10 x (12,500 / 1.25e9) = 0.000501 -> 0.0501%.
    assert quoted["slippage_pct"] == "0.0501"
    # Nothing is held, and a zero quantity must still render as a plain number:
    # Decimal would stringify eight-decimal zero as "0E-8".
    assert quoted["holding_qty"] == "0.00000000"
    # Pin the two largest individual components, not just their total: a
    # positive total survives a wrong rate on any one component.
    assert quoted["charges"]["stt"] == "12.51"
    assert quoted["charges"]["stamp_duty"] == "1.88"
    # Every money field must be a JSON string, never a number -- a float
    # would silently lose paise. Checked on the wire, not on the Pydantic
    # model, which would pass even if encoding regressed.
    assert isinstance(preview.json()["charges_total"], str)

    # The promise this endpoint exists to keep: placing the order books exactly
    # what the preview quoted.
    placed = await api.client.post("/api/v1/orders", json=body, headers={"X-CSRF-Token": csrf})
    assert placed.status_code == 201, placed.text
    fill = placed.json()["fill"]
    assert fill["price"] == quoted["estimated_price"]
    assert fill["charges_total"] == quoted["charges_total"]


async def test_a_preview_writes_nothing(api: ApiHarness, db_session, redis_client) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    before = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}")).json()["cash"]
    await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    after = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}")).json()
    assert after["cash"] == before
    assert (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/orders")).json() == []


async def test_an_unaffordable_preview_explains_why_rather_than_succeeding(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    response = await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "100000",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "order_rejected"
    assert "cash" in response.json()["error"]["message"]


async def test_you_cannot_preview_against_someone_elses_portfolio(
    api: ApiHarness, db_session, redis_client
) -> None:
    owner = await signup(api.client, "owner@example.com")
    mine = await create_portfolio(api, owner["csrf_token"])
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await api.client.post("/api/v1/auth/logout")
    intruder = await signup(api.client, "intruder@example.com")

    response = await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": mine["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "1",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": intruder["csrf_token"]},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"


async def test_the_preview_route_needs_a_session_and_a_csrf_token(api: ApiHarness) -> None:
    unauthenticated = await api.client.post("/api/v1/orders/preview", json={})
    assert unauthenticated.status_code == 401

    await signup(api.client, "a@example.com")
    bare = await api.client.post(
        "/api/v1/orders/preview",
        json={},
        headers={"X-CSRF-Token": ""},
    )
    assert bare.status_code == 403
    assert bare.json()["error"]["code"] == "csrf_failed"


async def test_a_limit_orders_preview_reports_no_slippage(
    api: ApiHarness, db_session, redis_client
) -> None:
    """A limit order either fills at its own limit or not at all, so

    `quote_order` passes it `fraction=Decimal(0)` instead of running the
    market-order slippage formula. Nothing else distinguishes the two order
    types' slippage, so pin the limit side here to match the market side
    pinned in `test_previewing_an_order_returns_the_figures_the_fill_will_use`.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    response = await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "limit",
            "qty": "10",
            "limit_price": "1200.00",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200, response.text
    assert response.json()["slippage_pct"] == "0.0000"


async def test_previewing_a_sell_reports_the_quantity_you_actually_hold(
    api: ApiHarness, db_session, redis_client
) -> None:
    """`holding_qty` on the quote must reflect a real holding, not a stub

    zero: buy first so a holding exists, then preview a sell and check the
    figure that comes back is what was actually bought, not the portfolio's
    pre-trade (zero) holding.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )

    preview = await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "sell",
            "type": "market",
            "qty": "4",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["holding_qty"] == "10.00000000"


async def test_a_preview_registers_no_tick_store_interest(
    api: ApiHarness, db_session, redis_client
) -> None:
    """`pb:interest` is a shared set the streamer key-maps on every poll, and
    `POST /orders` grows it deliberately. A preview must not: otherwise any
    authenticated client could pad a third-party request by quoting orders it
    never places.
    """
    from paperbull.market_data.live.store import TickStore

    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    response = await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200, response.text
    assert await TickStore(redis_client, api.clock).interested() == set()


async def test_you_cannot_preview_against_an_archived_portfolio(
    api: ApiHarness, db_session, redis_client
) -> None:
    """An archived portfolio keeps its ledger, so without a status check the
    preview would quote a comfortably affordable order that placement then
    refuses outright -- a ticket showing a price for something unplaceable.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    reset = await api.client.post(
        f"/api/v1/portfolios/{portfolio['id']}/reset", headers={"X-CSRF-Token": csrf}
    )
    assert reset.status_code == 201, reset.text

    body = {
        "portfolio_id": portfolio["id"],
        "instrument_id": inst.id,
        "side": "buy",
        "type": "market",
        "qty": "10",
        "validity": "DAY",
    }
    preview = await api.client.post(
        "/api/v1/orders/preview", json=body, headers={"X-CSRF-Token": csrf}
    )
    assert preview.status_code == 422
    assert preview.json()["error"]["code"] == "order_rejected"
    assert "archived" in preview.json()["error"]["message"]

    # And it refuses for the same reason placement does, with the same message.
    placed = await api.client.post("/api/v1/orders", json=body, headers={"X-CSRF-Token": csrf})
    assert placed.status_code == 422
    assert placed.json()["error"]["message"] == preview.json()["error"]["message"]


async def test_a_non_crossing_limit_preview_shows_the_price_it_could_execute_at(
    api: ApiHarness, db_session, redis_client
) -> None:
    """A limit buy below the market cannot execute at the market, so quoting the
    slipped reference would show a price the order can never get -- and would
    not reconcile with the charges and cash requirement beside it, which are
    both computed from the limit.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    preview = await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "limit",
            "qty": "10",
            "limit_price": "1200.00",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert preview.status_code == 200, preview.text
    quoted = preview.json()
    assert quoted["fills_now"] is False
    assert quoted["estimated_price"] == "1200.0000"
    # The market is still reported separately, so the ticket can show both.
    assert quoted["reference_price"] == "1250.0000"
    # Charges and the cash requirement reconcile with the price shown: STT is
    # 0.1% of 10 x 1200 = 12.00, and 12,000 x 1.005 + 14.25 = 12,074.25.
    assert quoted["charges"]["stt"] == "12.00"
    assert quoted["cash_required"] == "12074.25"
    # A limit order never slips.
    assert quoted["slippage_pct"] == "0.0000"


async def test_a_market_buy_previews_a_negative_net_cash_effect(
    api: ApiHarness, db_session, redis_client
) -> None:
    """`net_cash_effect` is what actually leaves the account on a buy: the

    order value at the quoted price plus every charge. Computed from the
    preview's own `estimated_price`/`charges_total` rather than hand-derived,
    so this fails the moment the two stop agreeing on the formula -- including
    a sign flip, which a bare `< 0` check would not catch.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    preview = await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert preview.status_code == 200, preview.text
    quoted = preview.json()
    turnover = (Decimal("10") * Decimal(quoted["estimated_price"])).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    expected = -(turnover + Decimal(quoted["charges_total"]))
    assert quoted["net_cash_effect"] == str(expected)
    assert Decimal(quoted["net_cash_effect"]) < 0


async def test_a_market_sell_previews_a_positive_net_cash_effect(
    api: ApiHarness, db_session, redis_client
) -> None:
    """The mirror of the buy case: a seller receives the order value minus

    charges. Assert the exact string (not just `> 0`) -- `turnover -
    charges.total` and `-(turnover + charges.total)` can both be positive or
    negative depending on the numbers, so only pinning the precise figure
    catches a buy/sell branch that got swapped or a sign that flipped.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )

    preview = await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "sell",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert preview.status_code == 200, preview.text
    quoted = preview.json()
    turnover = (Decimal("10") * Decimal(quoted["estimated_price"])).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    expected = turnover - Decimal(quoted["charges_total"])
    assert quoted["net_cash_effect"] == str(expected)
    assert Decimal(quoted["net_cash_effect"]) > 0


async def test_a_tiny_sale_can_show_a_negative_net_cash_effect(
    api: ApiHarness, db_session, redis_client
) -> None:
    """A sale's flat ₹15.34 depository charge does not scale down with the

    trade: selling 1 share of a ₹1 stock raises about a rupee and costs more
    than fifteen to charge. `net_cash_effect` must report that loss, not clamp
    it to zero -- the same defect class M2a's negative-cash fix addressed.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_cheap_instrument(api, db_session, redis_client)

    await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "1",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )

    preview = await api.client.post(
        "/api/v1/orders/preview",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "sell",
            "type": "market",
            "qty": "1",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert preview.status_code == 200, preview.text
    quoted = preview.json()
    # The depository charge alone exceeds a one-rupee sale's proceeds.
    assert Decimal(quoted["charges"]["dp"]) > 0
    assert Decimal(quoted["net_cash_effect"]) < 0


async def test_the_watchlist_round_trips(api: ApiHarness, db_session, redis_client) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    inst = await seed_tradeable_instrument(api, db_session, redis_client)

    assert (await api.client.get("/api/v1/watchlist")).json() == []

    added = await api.client.post(
        "/api/v1/watchlist", json={"instrument_id": inst.id}, headers={"X-CSRF-Token": csrf}
    )
    assert added.status_code == 201
    assert added.json()["symbol"] == inst.symbol

    assert [row["instrument_id"] for row in (await api.client.get("/api/v1/watchlist")).json()] == [
        inst.id
    ]

    # Adding twice leaves one row rather than erroring.
    assert (
        await api.client.post(
            "/api/v1/watchlist", json={"instrument_id": inst.id}, headers={"X-CSRF-Token": csrf}
        )
    ).status_code == 201
    assert len((await api.client.get("/api/v1/watchlist")).json()) == 1

    removed = await api.client.delete(
        f"/api/v1/watchlist/{inst.id}", headers={"X-CSRF-Token": csrf}
    )
    assert removed.status_code == 204
    assert (await api.client.get("/api/v1/watchlist")).json() == []

    # Removing something not on the list is a 404, not a silent success.
    assert (
        await api.client.delete(f"/api/v1/watchlist/{inst.id}", headers={"X-CSRF-Token": csrf})
    ).status_code == 404


async def test_watching_registers_interest_so_the_streamer_subscribes(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await api.client.post(
        "/api/v1/watchlist",
        json={"instrument_id": inst.id},
        headers={"X-CSRF-Token": signed_up["csrf_token"]},
    )
    assert inst.id in await TickStore(redis_client, api.clock).interested()


async def test_watching_an_unknown_instrument_registers_no_interest(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    response = await api.client.post(
        "/api/v1/watchlist",
        json={"instrument_id": 999_999},
        headers={"X-CSRF-Token": signed_up["csrf_token"]},
    )
    assert response.status_code == 404
    assert await TickStore(redis_client, api.clock).interested() == set()


async def test_one_users_watchlist_is_invisible_to_another(
    api: ApiHarness, db_session, redis_client
) -> None:
    owner = await signup(api.client, "owner@example.com")
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await api.client.post(
        "/api/v1/watchlist",
        json={"instrument_id": inst.id},
        headers={"X-CSRF-Token": owner["csrf_token"]},
    )
    await api.client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": owner["csrf_token"]})

    await signup(api.client, "other@example.com")
    assert (await api.client.get("/api/v1/watchlist")).json() == []


async def test_the_watchlist_routes_need_a_session(api: ApiHarness) -> None:
    for method, path in [
        ("get", "/api/v1/watchlist"),
        ("post", "/api/v1/watchlist"),
        ("delete", "/api/v1/watchlist/1"),
    ]:
        response = await api.client.request(method, path, json={})
        assert response.status_code == 401, f"{method} {path} was not protected"


async def test_you_cannot_delete_another_users_watchlist_entry(
    api: ApiHarness, db_session, redis_client
) -> None:
    """Removal is scoped to the caller, so one user cannot drop another's row.

    `remove()` filters on both `user_id` and `instrument_id`, which makes this
    structurally impossible rather than merely checked -- but that is exactly
    why it needs pinning: a later refactor that widened the WHERE clause would
    turn a 404 into someone else's entry disappearing, and nothing else here
    would notice.
    """
    owner = await signup(api.client, "owner@example.com")
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await api.client.post(
        "/api/v1/watchlist",
        json={"instrument_id": inst.id},
        headers={"X-CSRF-Token": owner["csrf_token"]},
    )
    await api.client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": owner["csrf_token"]})

    intruder = await signup(api.client, "intruder@example.com")
    refused = await api.client.request(
        "delete",
        f"/api/v1/watchlist/{inst.id}",
        headers={"X-CSRF-Token": intruder["csrf_token"]},
    )
    assert refused.status_code == 404
    await api.client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": intruder["csrf_token"]})

    # The owner's entry is still there.
    back = await api.client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": PASSWORD},
    )
    assert back.status_code == 200, back.text
    assert [row["instrument_id"] for row in (await api.client.get("/api/v1/watchlist")).json()] == [
        inst.id
    ]


async def test_a_holding_is_valued_against_the_last_close_when_the_market_is_shut(
    api: ApiHarness, db_session, redis_client
) -> None:
    """Previously `market_value` came back null outside market hours, because the

    holdings route read only the tick store. A position must still be worth
    something when the market is closed -- labelled delayed, never live.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    placed = await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert placed.status_code == 201, placed.text

    # Drop the cached tick: this is the state fifteen minutes after any close.
    await TickStore(redis_client, api.clock).publish([])
    await redis_client.delete(f"pb:ltp:{inst.id}")

    holdings = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/holdings")).json()
    assert len(holdings) == 1
    assert holdings[0]["last_price"] is not None
    assert holdings[0]["market_value"] is not None
    assert holdings[0]["unrealised_pnl"] is not None
    assert holdings[0]["data_quality"] == "delayed"


async def test_a_holding_reports_whether_its_instrument_is_suspended(
    api: ApiHarness, db_session, redis_client
) -> None:
    """Spec Section 4.5: a suspended position is frozen -- `validation` refuses to

    sell it and it stays valued at its last known price. The engine half held
    from M2a, but nothing told the browser, so a user discovered a frozen
    position only by trying to sell it. `InstrumentOut` publishes this flag; a
    holdings row renders no instrument, so it needs the flag itself.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    placed = await api.client.post(
        "/api/v1/orders",
        json={
            "portfolio_id": portfolio["id"],
            "instrument_id": inst.id,
            "side": "buy",
            "type": "market",
            "qty": "10",
            "validity": "DAY",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert placed.status_code == 201, placed.text

    # A tradeable instrument reports false, so the test cannot pass by the field
    # being hardcoded true, or absent and read as a truthy default.
    holdings = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/holdings")).json()
    assert holdings[0]["is_suspended"] is False

    # Suspended after the position was opened -- the only order these two
    # states can occur in, since `validation` would have refused the buy.
    inst.is_suspended = True
    await db_session.commit()

    holdings = (await api.client.get(f"/api/v1/portfolios/{portfolio['id']}/holdings")).json()
    assert holdings[0]["is_suspended"] is True
    # Still valued, not blanked: the position is frozen, not unknown.
    assert holdings[0]["market_value"] is not None


async def test_exit_plan_round_trips(api: ApiHarness, db_session, redis_client) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await buy(api, csrf, portfolio["id"], inst.id)

    url = f"/api/v1/portfolios/{portfolio['id']}/holdings/{inst.id}/exit-plan"
    assert (await api.client.get(url)).status_code == 404

    put = await api.client.put(
        url,
        json={"stop_loss": "1200.00", "target": "1400.00", "exit_date": None},
        headers={"X-CSRF-Token": csrf},
    )
    assert put.status_code == 200, put.text
    assert put.json()["stop_loss"] == "1200.0000"

    assert (await api.client.get(url)).json()["target"] == "1400.0000"
    assert (await api.client.delete(url, headers={"X-CSRF-Token": csrf})).status_code == 204
    assert (await api.client.get(url)).status_code == 404


async def test_exit_plan_ownership_is_403_on_every_verb(
    api: ApiHarness, db_session, redis_client
) -> None:
    """M2a's routes establish the pattern (`get_portfolio`'s `user_id=`

    argument): another user's portfolio must be a 403, never a 404 that
    would leak whether the portfolio id exists at all.
    """
    owner = await signup(api.client, "owner@example.com")
    owner_csrf = owner["csrf_token"]
    portfolio = await create_portfolio(api, owner_csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await buy(api, owner_csrf, portfolio["id"], inst.id)

    await api.client.post("/api/v1/auth/logout")
    intruder = await signup(api.client, "intruder@example.com")
    csrf = intruder["csrf_token"]

    url = f"/api/v1/portfolios/{portfolio['id']}/holdings/{inst.id}/exit-plan"

    get_resp = await api.client.get(url)
    assert get_resp.status_code == 403
    assert get_resp.json()["error"]["code"] == "forbidden"

    put_resp = await api.client.put(
        url, json={"stop_loss": "1200.00"}, headers={"X-CSRF-Token": csrf}
    )
    assert put_resp.status_code == 403
    assert put_resp.json()["error"]["code"] == "forbidden"

    delete_resp = await api.client.delete(url, headers={"X-CSRF-Token": csrf})
    assert delete_resp.status_code == 403
    assert delete_resp.json()["error"]["code"] == "forbidden"


async def test_you_cannot_change_an_exit_plan_on_an_archived_portfolio(
    api: ApiHarness, db_session, redis_client
) -> None:
    """The same guard `POST /orders/preview` carries: an archived portfolio

    keeps its holdings, so without this a plan could still be set or cleared
    on a portfolio the user can no longer otherwise act on.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await buy(api, csrf, portfolio["id"], inst.id)

    reset = await api.client.post(
        f"/api/v1/portfolios/{portfolio['id']}/reset", headers={"X-CSRF-Token": csrf}
    )
    assert reset.status_code == 201, reset.text

    url = f"/api/v1/portfolios/{portfolio['id']}/holdings/{inst.id}/exit-plan"

    put_resp = await api.client.put(
        url, json={"stop_loss": "1200.00"}, headers={"X-CSRF-Token": csrf}
    )
    assert put_resp.status_code == 422
    assert put_resp.json()["error"]["code"] == "exit_plan_invalid"

    delete_resp = await api.client.delete(url, headers={"X-CSRF-Token": csrf})
    assert delete_resp.status_code == 422
    assert delete_resp.json()["error"]["code"] == "exit_plan_invalid"


async def test_exit_plan_404s_when_there_is_no_holding_for_the_instrument(
    api: ApiHarness, db_session, redis_client
) -> None:
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    # Deliberately no buy: the instrument is real, but nothing is held.

    url = f"/api/v1/portfolios/{portfolio['id']}/holdings/{inst.id}/exit-plan"

    get_resp = await api.client.get(url)
    assert get_resp.status_code == 404
    assert get_resp.json()["error"]["code"] == "holding_not_found"

    put_resp = await api.client.put(
        url, json={"stop_loss": "1200.00"}, headers={"X-CSRF-Token": csrf}
    )
    assert put_resp.status_code == 404
    assert put_resp.json()["error"]["code"] == "holding_not_found"

    delete_resp = await api.client.delete(url, headers={"X-CSRF-Token": csrf})
    assert delete_resp.status_code == 404
    assert delete_resp.json()["error"]["code"] == "holding_not_found"


async def test_getting_an_unset_exit_plan_404s_not_an_empty_object(
    api: ApiHarness, db_session, redis_client
) -> None:
    """The frontend must be able to tell "no plan" apart from "a plan with

    every field null" -- an empty `ExitPlanOut` would make the two
    indistinguishable on the wire.
    """
    signed_up = await signup(api.client, "a@example.com")
    csrf = signed_up["csrf_token"]
    portfolio = await create_portfolio(api, csrf)
    inst = await seed_tradeable_instrument(api, db_session, redis_client)
    await buy(api, csrf, portfolio["id"], inst.id)

    response = await api.client.get(
        f"/api/v1/portfolios/{portfolio['id']}/holdings/{inst.id}/exit-plan"
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "exit_plan_not_found"


DAY = date(2026, 9, 28)  # a Monday
AFTER_CLOSE = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)  # 17:30 IST, after the 15:30 close


def _sessions() -> NseSessions:
    return NseSessions(TradingCalendar([]))


def _after_close(day: date) -> datetime:
    """17:30 IST on `day`, well after the 15:30 close -- `write_snapshot` refuses

    to run before it.
    """
    return datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC)


async def _put_index_level(db_session, day: date, close: str) -> None:
    """One day's Nifty 50 level, written the way `sync_market_series` writes it.

    The benchmark reads the official NSE index close series from
    `market_series` under `keys.NIFTY_50` -- the same series the Dashboard's
    Market Mood tile reads -- so these round trips seed it through its real
    writer rather than through a second, Yahoo-sourced copy in
    `candles_daily` (M2d deferred note, item 28).
    """
    await upsert_points(
        db_session,
        [SeriesPoint(keys.NIFTY_50, day, Decimal(close))],
        source="nse",
        clock=FakeClock(datetime(day.year, day.month, day.day, 13, 30, tzinfo=UTC)),
    )


async def test_the_snapshot_route_returns_points_and_the_benchmark_beside_them(
    api: ApiHarness, db_session
) -> None:
    """The route's whole contract in one round trip: a portfolio's own

    history, raw, and the Nifty 50 beside it, indexed server-side -- the
    client receives `indexed` already finished (Global Constraints forbid
    computing it in TypeScript).
    """
    signed_up = await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api, signed_up["csrf_token"])

    snap = await write_snapshot(
        db_session,
        FakeClock(AFTER_CLOSE),
        portfolio_id=portfolio["id"],
        day=DAY,
        sessions=_sessions(),
    )
    assert snap is not None

    await _put_index_level(db_session, DAY, "24850.0000")
    await db_session.commit()

    response = await api.client.get(
        f"/api/v1/portfolios/{portfolio['id']}/snapshots",
        params={"from": str(DAY), "to": str(DAY)},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["points"] == [
        {
            "date": str(DAY),
            "total_value": "1000000.0000",
            "cash": "1000000.0000",
            "invested": "0.0000",
            "realised_pnl": "0.0000",
            "unrealised_pnl": "0.0000",
            # A single point indexes to itself: not an error state, and
            # distinguishable from the no-snapshots-yet case (an empty
            # `points` list) only because it is a real point.
            "indexed": "100.0000",
        }
    ]
    # A single shared day is the base, and both series read 100 on it.
    assert body["benchmark"] == [{"date": str(DAY), "close": "24850.0000", "indexed": "100.0000"}]
    # Named on the wire so the client can label the axis with the base
    # instead of implying that 100 is a universal figure.
    assert body["base_date"] == str(DAY)


async def test_a_benchmark_gap_survives_the_round_trip_as_a_gap(
    api: ApiHarness, db_session
) -> None:
    """A day the index has no stored level for must be *absent* from the

    response, never a zero and never the previous day's level repeated --
    levels exist on both sides of the gap, which is what proves this is a
    deliberate omission rather than the fixture simply never reaching that
    far.
    """
    signed_up = await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api, signed_up["csrf_token"])
    day1, gap_day, day3 = DAY, DAY + timedelta(days=1), DAY + timedelta(days=2)

    for day in (day1, day3):
        snap = await write_snapshot(
            db_session,
            FakeClock(_after_close(day)),
            portfolio_id=portfolio["id"],
            day=day,
            sessions=_sessions(),
        )
        assert snap is not None

    await _put_index_level(db_session, day1, "24850.0000")
    # gap_day deliberately gets no index level.
    await _put_index_level(db_session, day3, "25000.0000")
    await db_session.commit()

    response = await api.client.get(
        f"/api/v1/portfolios/{portfolio['id']}/snapshots",
        params={"from": str(day1), "to": str(day3)},
    )
    assert response.status_code == 200, response.text
    benchmark_dates = [p["date"] for p in response.json()["benchmark"]]
    assert benchmark_dates == [str(day1), str(day3)]
    assert str(gap_day) not in benchmark_dates


async def test_a_portfolio_with_no_benchmark_to_share_is_indexed_to_its_own_first_point(
    api: ApiHarness, db_session
) -> None:
    """Task 10b: the portfolio's own curve gets the same base-100 treatment

    as the benchmark, so the two can share one axis. Nothing has ingested
    an index level here, so there is no shared base and no comparison to
    draw -- the portfolio still gets its curve, indexed to the *window's*
    own first point, with `base_date` naming it. Not its last point: a
    day-two total_value 1% above day one must read back as 101.0000, which
    a server that indexed to the window's last point instead would report
    as exactly 100.0000 for every point (since every point would equal
    "itself").
    """
    signed_up = await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api, signed_up["csrf_token"])
    day1, day2 = DAY, DAY + timedelta(days=1)

    for day in (day1, day2):
        snap = await write_snapshot(
            db_session,
            FakeClock(_after_close(day)),
            portfolio_id=portfolio["id"],
            day=day,
            sessions=_sessions(),
        )
        assert snap is not None

    # Day two's total_value moves 1% above day one's ₹10,00,000 -- a
    # dividend credit, exactly as the cash test below uses to move a
    # figure between two otherwise-identical snapshots.
    await ledger.append(
        db_session,
        portfolio_id=portfolio["id"],
        amount=Decimal("10000.00"),
        kind=LedgerType.DIVIDEND,
        clock=FakeClock(_after_close(day2)),
    )
    snap2 = await write_snapshot(
        db_session,
        FakeClock(_after_close(day2)),
        portfolio_id=portfolio["id"],
        day=day2,
        sessions=_sessions(),
    )
    assert snap2 is not None
    assert snap2.total_value == Decimal("1010000.0000")
    await db_session.commit()

    response = await api.client.get(
        f"/api/v1/portfolios/{portfolio['id']}/snapshots",
        params={"from": str(day1), "to": str(day2)},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    points = body["points"]
    assert [p["indexed"] for p in points] == ["100.0000", "101.0000"]
    assert (body["base_date"], body["benchmark"]) == (str(day1), [])
    # The four served figures still add up with `indexed` in the response --
    # adding a field must not disturb the invariant Task 5 built.
    for point in points:
        assert Decimal(point["total_value"]) == (
            Decimal(point["cash"]) + Decimal(point["invested"]) + Decimal(point["unrealised_pnl"])
        )


async def test_the_two_series_share_one_base_date_over_the_round_trip(
    api: ApiHarness, db_session
) -> None:
    """The M2d whole-branch review's F1, end to end.

    The default path §4.5's reset guarantees: a fresh portfolio against a
    backfilled index. Measured on the pre-fix code, this exact shape sent
    portfolio `100.0000 -> 100.0000` against benchmark `120.0000 ->
    121.2000` on the same two dates -- a twenty-point visual gap for a
    one-point truth, on one shared axis, unlabelled. Both series must read
    exactly 100 on one named base date, and the end-of-window gap must be
    the real one point.
    """
    signed_up = await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api, signed_up["csrf_token"])
    early, day1, day2 = DAY - timedelta(days=7), DAY, DAY + timedelta(days=1)

    # The portfolio's history starts on day1 and is flat across both days.
    for day in (day1, day2):
        snap = await write_snapshot(
            db_session,
            FakeClock(_after_close(day)),
            portfolio_id=portfolio["id"],
            day=day,
            sessions=_sessions(),
        )
        assert snap is not None

    # The index is backfilled from a week earlier, and gains 1.0% over the
    # two days the portfolio exists for.
    await _put_index_level(db_session, early, "20000.0000")
    await _put_index_level(db_session, day1, "24000.0000")
    await _put_index_level(db_session, day2, "24240.0000")
    await db_session.commit()

    response = await api.client.get(
        f"/api/v1/portfolios/{portfolio['id']}/snapshots",
        params={"from": str(early), "to": str(day2)},
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["base_date"] == str(day1)
    benchmark = {p["date"]: p["indexed"] for p in body["benchmark"]}
    portfolio_series = {p["date"]: p["indexed"] for p in body["points"]}
    # 100 means the same day on both lines.
    assert benchmark[str(day1)] == portfolio_series[str(day1)] == "100.0000"
    # And the gap the reader sees at the end of the window is one point.
    assert (benchmark[str(day2)], portfolio_series[str(day2)]) == ("101.0000", "100.0000")
    # The index's own earlier history is kept, not trimmed away, and reads
    # below 100 because that is where the market actually was.
    assert benchmark[str(early)] == "83.3333"


async def test_a_non_positive_published_level_never_reaches_the_wire(
    api: ApiHarness, db_session
) -> None:
    """The follow-up review's F1, measured where the reviewer measured it.

    `sync_market_series` applies no bar validation, so a published
    `0.000000` or a negative level lands in `market_series` as written.
    `_on_base`'s zero guard covers only a zero on the *base* date, so on
    any other day the reviewer read back `close=0.0000, indexed=0.0000`
    for a zero and `indexed=-100.0000` for `-24000.000000` -- a crash to
    zero and a sign flip the chart draws as real, which is exactly what
    `benchmark.py`'s own docstring forbids.

    Both bad days sit *inside* the window with good levels on either side,
    so this cannot pass merely because the fixture never reached them: the
    served dates prove the omission is deliberate. Asserted on the response
    body, not on the stored row -- the stored row is the ingest guard's
    business (`tests/market_data/test_jobs.py`) and this is the figure a
    reader actually sees.
    """
    signed_up = await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api, signed_up["csrf_token"])
    day1, zero_day, negative_day, day4 = (DAY + timedelta(days=offset) for offset in range(4))

    for day in (day1, zero_day, negative_day, day4):
        snap = await write_snapshot(
            db_session,
            FakeClock(_after_close(day)),
            portfolio_id=portfolio["id"],
            day=day,
            sessions=_sessions(),
        )
        assert snap is not None

    await _put_index_level(db_session, day1, "24000.0000")
    await _put_index_level(db_session, zero_day, "0.000000")
    await _put_index_level(db_session, negative_day, "-24000.000000")
    await _put_index_level(db_session, day4, "24240.0000")
    await db_session.commit()

    response = await api.client.get(
        f"/api/v1/portfolios/{portfolio['id']}/snapshots",
        params={"from": str(day1), "to": str(day4)},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    # The two unusable days are gaps, and the two real days are untouched --
    # the base is still day1 and the real move is still the real move.
    assert body["benchmark"] == [
        {"date": str(day1), "close": "24000.0000", "indexed": "100.0000"},
        {"date": str(day4), "close": "24240.0000", "indexed": "101.0000"},
    ]
    assert body["base_date"] == str(day1)
    for point in body["benchmark"]:
        assert Decimal(point["close"]) > 0 and Decimal(point["indexed"]) > 0


async def test_you_cannot_read_someone_elses_snapshots(api: ApiHarness) -> None:
    """`get_portfolio` -- the same ownership check every other portfolio

    route makes -- raises `NotYourPortfolio` (403) for someone else's
    portfolio, reserving 404 for a portfolio id that does not exist at all
    (see `test_you_cannot_read_someone_elses_portfolio` and
    `test_exit_plan_ownership_is_403_on_every_verb` above for the
    established pattern).
    """
    owner = await signup(api.client, "owner@example.com")
    mine = await create_portfolio(api, owner["csrf_token"])
    await api.client.post("/api/v1/auth/logout")
    await signup(api.client, "intruder@example.com")

    response = await api.client.get(f"/api/v1/portfolios/{mine['id']}/snapshots")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"


async def test_a_nonexistent_portfolios_snapshots_are_a_404(api: ApiHarness) -> None:
    await signup(api.client, "a@example.com")
    response = await api.client.get("/api/v1/portfolios/999999/snapshots")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "portfolio_not_found"


async def test_an_invalid_snapshot_range_is_rejected(api: ApiHarness) -> None:
    signed_up = await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api, signed_up["csrf_token"])

    response = await api.client.get(
        f"/api/v1/portfolios/{portfolio['id']}/snapshots",
        params={"from": "2026-10-01", "to": "2026-09-01"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_range"


async def test_a_snapshots_cash_is_what_was_stored_not_a_later_ledger_balance(
    api: ApiHarness, db_session
) -> None:
    """`cash` on a stored snapshot is a record of what the derivation

    returned that evening -- never re-derived from today's `cash_ledger`
    (project constraint, and `snapshots.py`'s own docstring: "cash is read,
    never read back"). A ledger entry posted *after* the snapshot was
    written must not change what this route reports for that day.
    """
    signed_up = await signup(api.client, "a@example.com")
    portfolio = await create_portfolio(api, signed_up["csrf_token"])

    snap = await write_snapshot(
        db_session,
        FakeClock(AFTER_CLOSE),
        portfolio_id=portfolio["id"],
        day=DAY,
        sessions=_sessions(),
    )
    assert snap is not None
    assert snap.cash == Decimal("1000000.0000")

    # Cash moves after the snapshot was taken -- a dividend credit, say.
    await ledger.append(
        db_session,
        portfolio_id=portfolio["id"],
        amount=Decimal("500.00"),
        kind=LedgerType.DIVIDEND,
        clock=FakeClock(AFTER_CLOSE),
    )
    await db_session.commit()

    response = await api.client.get(
        f"/api/v1/portfolios/{portfolio['id']}/snapshots",
        params={"from": str(DAY), "to": str(DAY)},
    )
    assert response.status_code == 200, response.text
    assert response.json()["points"][0]["cash"] == "1000000.0000"


async def test_you_cannot_add_an_index_to_the_watchlist(api: ApiHarness, db_session) -> None:
    """Global Constraint: an index must not appear on the watchlist. Pinned

    at the route so a caller gets an error it can act on, not a silent
    no-op -- `watchlist.add`'s own refusal is pinned directly in
    `tests/trading/test_watchlist.py`.
    """
    signed_up = await signup(api.client, "a@example.com")
    index = await ensure_index_instrument(db_session)
    await db_session.commit()

    response = await api.client.post(
        "/api/v1/watchlist",
        json={"instrument_id": index.id},
        headers={"X-CSRF-Token": signed_up["csrf_token"]},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "instrument_not_watchable"
    assert (await api.client.get("/api/v1/watchlist")).json() == []
