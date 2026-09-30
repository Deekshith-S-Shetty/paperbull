from datetime import timedelta
from decimal import Decimal

from paperbull.market_data.candles.models import CandleDaily
from paperbull.market_data.instruments.models import Instrument
from paperbull.market_data.live.store import Quote, TickStore
from paperbull.platform.clock import IST

from .conftest import ApiHarness, signup

PRICE = Decimal("1250.00")


async def create_portfolio(api: ApiHarness, csrf: str, name: str = "Practice") -> dict:
    response = await api.client.post(
        "/api/v1/portfolios",
        json={"name": name},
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


async def test_every_trading_route_needs_a_session(api: ApiHarness) -> None:
    for method, path in [
        ("get", "/api/v1/portfolios"),
        ("post", "/api/v1/portfolios"),
        ("get", "/api/v1/portfolios/1"),
        ("get", "/api/v1/portfolios/1/holdings"),
        ("get", "/api/v1/portfolios/1/orders"),
        ("get", "/api/v1/portfolios/1/fills"),
        ("post", "/api/v1/orders"),
        ("post", "/api/v1/orders/1/cancel"),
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
        ("post", "/api/v1/orders/1/cancel", None),
    ]:
        response = await getattr(api.client, method)(path, json=body)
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
