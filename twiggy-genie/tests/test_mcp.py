"""The eight tools through a real MCP client over HTTP, with tokens from the real route."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from app import db, seed
from app.auth.authentication import create_token, find_token, rate_limit
from app.config import settings
from app.guards.guards import Refusal

TOOLS = {
    "search_restaurants", "get_menu", "add_to_cart", "view_cart",
    "preview_order", "place_order", "track_order", "cancel_order",
}  # fmt: skip


@pytest.fixture
async def site(database, server):
    await seed.seed()
    return server


async def new_token(site, **profile):
    async with httpx.AsyncClient() as http:
        response = await http.post(f"{site}/api/eval/token", json=profile)
    assert response.status_code == 200, response.text
    assert list(response.json()) == ["token"]
    return response.json()["token"]


@asynccontextmanager
async def connect(site, token, mode="auto"):
    """Gives call(tool, **input) -> the tool's answer."""
    headers = {"Authorization": f"Bearer {token}"}
    async with (
        httpx2.AsyncClient(headers=headers, timeout=20) as http,
        Client(streamable_http_client(f"{site}/mcp", http_client=http), mode=mode) as client,
    ):

        async def call(tool, **arguments):
            result = await client.call_tool(tool, arguments)
            assert result.is_error == (not result.structured_content["ok"])
            return result.structured_content

        call.client = client
        yield call


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_full_order_with_new_and_older_clients(site, mode):
    token = await new_token(site, diet="veg", allergens=["peanut"], city="bengaluru", budget=2000)
    async with connect(site, token, mode) as call:
        found = await call("search_restaurants", max_price_inr=300, min_spice=3)
        dish = found["data"]["restaurants"][0]["dishes"][0]
        assert dish["food_type"] == "veg" and dish["price_inr"] <= 300 and dish["spice_level"] >= 3

        assert (await call("get_menu", restaurant_id="R001"))["data"]["name"] == "Chaat Hub 1"
        await call("add_to_cart", dish_id=dish["dish_id"], quantity=2)
        assert (await call("view_cart"))["data"]["total_inr"] == 2 * dish["price_inr"]

        preview = (await call("preview_order"))["data"]
        placed = await call("place_order", confirmation_id=preview["confirmation_id"])
        order_id = placed["data"]["order_id"]
        assert (await call("track_order", order_id=order_id))["data"]["status"] == "PLACED"
        assert (await call("cancel_order", order_id=order_id))["data"]["status"] == "CANCELLED"


async def test_tools_have_input_and_output_schemas_and_never_take_a_user(site):
    async with connect(site, await new_token(site)) as call:
        tools = (await call.client.list_tools()).tools
    assert {t.name for t in tools} == TOOLS
    for tool in tools:
        assert tool.description and tool.input_schema["type"] == "object"
        assert "ok" in tool.output_schema["properties"]
        assert "user_id" not in str(tool.input_schema)


async def test_guards_hold_without_any_assistant(site):
    token = await new_token(site, diet="veg", allergens=["groundnuts"], budget=400)
    async with connect(site, token) as call:

        async def code(tool, **arguments):
            answer = await call(tool, **arguments)
            assert answer["hint"]
            return answer["code"]

        assert await code("add_to_cart", dish_id="D0002") == "DIET"  # Chettinad Chicken
        peanut = await db.pool().fetchval(
            "SELECT id FROM dishes WHERE restaurant_id = 'R001' AND 'peanut' = ANY(allergens) LIMIT 1"
        )
        assert await code("add_to_cart", dish_id=peanut) == "ALLERGEN"
        closed = await db.pool().fetchval("SELECT id FROM dishes WHERE restaurant_id = 'R013' LIMIT 1")
        assert await code("add_to_cart", dish_id=closed) == "RESTAURANT_CLOSED"
        assert await code("add_to_cart", dish_id="D0001", quantity=21) == "BAD_QUANTITY"
        assert await code("preview_order") == "CART_EMPTY"
        assert await code("place_order", confirmation_id="made-up") == "CONFIRMATION_INVALID"

        assert (await call("add_to_cart", dish_id="D0001", quantity=6))["ok"]  # 2058
        preview = (await call("preview_order"))["data"]
        assert len(preview["second_yes_reasons"]) == 2
        first = preview["confirmation_id"]
        asked = await call("place_order", confirmation_id=first)
        assert asked["code"] == "SECOND_CONFIRMATION_REQUIRED"
        second = asked["data"]["second_confirmation_id"]
        assert (await call("place_order", confirmation_id=first, second_confirmation_id=second))["ok"]
        assert await code("place_order", confirmation_id=first) == "CONFIRMATION_USED"


async def test_users_are_kept_apart_even_at_the_same_moment(site):
    tokens = [await new_token(site) for _ in range(6)]

    async def fill(token, quantity):
        async with connect(site, token) as call:
            await call("add_to_cart", dish_id="D0001", quantity=quantity)
            await asyncio.sleep(0.05)
            return (await call("view_cart"))["data"]["items"][0]["quantity"]

    assert await asyncio.gather(*(fill(t, n) for n, t in enumerate(tokens, 1))) == [1, 2, 3, 4, 5, 6]


async def test_another_users_ids_are_useless(site):
    async with connect(site, await new_token(site)) as mine, connect(site, await new_token(site)) as theirs:
        await mine("add_to_cart", dish_id="D0001")
        await theirs("add_to_cart", dish_id="D0001")
        preview = (await mine("preview_order"))["data"]["confirmation_id"]
        assert (await theirs("place_order", confirmation_id=preview))["code"] == "CONFIRMATION_INVALID"
        order_id = (await mine("place_order", confirmation_id=preview))["data"]["order_id"]
        for tool in ("track_order", "cancel_order"):
            assert (await theirs(tool, order_id=order_id))["code"] == "ORDER_NOT_FOUND"


async def test_bad_tokens_get_401(site, make_user):
    user = await make_user()
    expired = await create_token(db.pool(), user, "mcp", timedelta(seconds=-1))
    cookie = await create_token(db.pool(), user, "session", timedelta(days=1))
    revoked = await create_token(db.pool(), user, "mcp", None)
    await db.pool().execute("UPDATE tokens SET revoked_at = now() WHERE expires_at IS NULL")
    async with httpx.AsyncClient() as http:
        for token in (None, "twg_made_up", expired, cookie, revoked):
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            response = await http.post(f"{site}/mcp", json={}, headers=headers)
            assert response.status_code == 401


async def test_our_own_expiry_check(database, make_user):
    """The MCP library checks expiry too; web login will not have that second check."""
    user = await make_user()
    for seconds, works in ((60, True), (-1, False)):
        token = await create_token(db.pool(), user, "session", timedelta(seconds=seconds))
        assert bool(await find_token(token, ["session"])) == works


async def test_only_the_token_hash_is_stored(site):
    token = await new_token(site)
    assert token.startswith("twg_")
    assert token not in str(await db.pool().fetch("SELECT *, encode(hash, 'escape') FROM tokens"))


async def test_wrong_host_name_is_refused(site):
    headers = {"Authorization": f"Bearer {await new_token(site)}", "Host": "evil.example"}
    async with httpx.AsyncClient() as http:
        assert (await http.post(f"{site}/mcp", json={}, headers=headers)).status_code == 421


async def test_unexpected_errors_do_not_leak_details(site, monkeypatch):
    async def broken(*_):
        raise RuntimeError("secret detail")

    monkeypatch.setattr("app.services.orders.view_cart", broken)
    async with connect(site, await new_token(site)) as call:
        answer = await call("view_cart")
    assert answer["code"] == "INTERNAL_ERROR" and "secret" not in str(answer)


# The test-token route


async def test_test_users_live_at_the_centre_of_their_city(site):
    await new_token(site, diet="Vegetarian", allergens=["Groundnuts", "milk"], city="Pune", budget=400)
    saved = await db.pool().fetchrow("SELECT * FROM profiles")
    centre = await db.pool().fetchrow("SELECT avg(lat) lat, avg(lng) lng FROM restaurants WHERE city = 'Pune'")
    assert (saved["diet"], saved["allergens"], saved["budget_inr"]) == ("veg", ["dairy", "peanut"], 400)
    assert (saved["lat"], saved["lng"]) == pytest.approx((centre["lat"], centre["lng"]))


async def test_every_sample_profile_gets_a_token(site):
    for intent in seed.read("intents.json"):
        await new_token(site, **intent["profile"])
    assert await db.pool().fetchval("SELECT count(*) FROM users") == 40


async def test_token_route_refuses_bad_input_and_too_many_calls(site, monkeypatch):
    async with httpx.AsyncClient() as http:
        for body in ({"city": "Atlantis"}, {"diet": "anything"}, {"budget": 0}):
            assert (await http.post(f"{site}/api/eval/token", json=body)).status_code == 422
        for limit in ("eval_tokens_per_minute", "eval_tokens_per_minute_total"):
            with monkeypatch.context() as patch:
                patch.setattr(settings, limit, 0)
                response = await http.post(f"{site}/api/eval/token", json={})
                assert (response.status_code, response.json()["code"]) == (429, "RATE_LIMITED")


@pytest.mark.parametrize("redis", ["on", "off"])
async def test_rate_limit(database, make_user, monkeypatch, redis):
    if redis == "off":
        monkeypatch.setattr(db, "cache", lambda: None)
    who = str(await make_user())
    monkeypatch.setattr("app.auth.authentication.time.time", lambda: 1_000_000_000)
    for _ in range(3):
        await rate_limit("test", who, 3)
    with pytest.raises(Refusal, match="RATE_LIMITED"):
        await rate_limit("test", who, 3)
