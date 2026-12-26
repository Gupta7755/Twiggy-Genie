"""Accounts, sessions, and proof that users cannot reach each other's things over the web."""

import asyncio
import json

import httpx
import pytest

from app import db, seed
from app.api import routes
from app.config import settings
from app.guards.guards import allergies_in

PASSWORD = "correct horse battery"


@pytest.fixture
async def site(database, server):
    await seed.seed()
    return server


@pytest.fixture
async def join(site):
    """join("name", diet=...) signs up a user and returns their logged-in browser."""
    browsers = []

    async def join(name, **profile):
        browser = httpx.AsyncClient(base_url=site, timeout=20)
        browsers.append(browser)
        answer = await browser.post("/api/auth/signup", json={"email": f"{name}@example.com", "password": PASSWORD})
        assert answer.status_code == 200, answer.text
        if profile is not None:
            body = {"diet": "nonveg", "city": "Bengaluru", **profile}
            assert (await browser.put("/api/profile", json=body)).status_code == 200
        return browser

    yield join
    for browser in browsers:
        await browser.aclose()


async def order(browser):
    await browser.put("/api/cart/items/D0001", json={"quantity": 1})
    preview = (await browser.post("/api/orders/preview")).json()
    answer = await browser.post("/api/orders", json={"confirmation_id": preview["confirmation_id"]})
    return answer.json()["order_id"]


async def test_each_thing_a_stranger_could_try(join):
    a, b = await join("a"), await join("b")
    order_id = await order(a)
    await a.put("/api/cart/items/D0001", json={"quantity": 3})
    preview = (await a.post("/api/orders/preview")).json()
    await a.post("/api/chat/new")
    await db.pool().execute(
        "INSERT INTO messages (conversation_id, turn, data)"
        """ SELECT id, 1, '{"role": "user", "content": "private words"}' FROM conversations"""
    )
    assert (await a.get("/api/chat")).json()["messages"][0]["text"] == "private words"

    # see
    assert (await b.get("/api/orders")).json()["usual"] is None
    assert (await b.get("/api/cart")).json()["items"] == []
    assert (await b.get("/api/orders")).json()["orders"] == []
    assert (await b.get("/api/chat")).json()["messages"] == []
    # place
    stolen = await b.post("/api/orders", json={"confirmation_id": preview["confirmation_id"]})
    assert (stolen.status_code, stolen.json()["code"]) == (422, "CONFIRMATION_INVALID")
    # track, watch, cancel: the same answer as for an order that does not exist
    for method, path in (("GET", ""), ("GET", "/events"), ("POST", "/cancel")):
        real = await b.request(method, f"/api/orders/{order_id}{path}")
        fake = await b.request(method, f"/api/orders/00000000-0000-0000-0000-000000000000{path}")
        assert real.status_code == fake.status_code == 404 and real.json() == fake.json()
    # and A lost nothing
    assert (await a.get(f"/api/orders/{order_id}")).json()["status"] == "PLACED"
    assert (await a.get("/api/cart")).json()["items"][0]["quantity"] == 3


async def test_every_route_needs_a_login_except_the_public_ones(site):
    public = {"/api/auth/signup", "/api/auth/login", "/api/auth/logout", "/api/eval/token"}
    async with httpx.AsyncClient(base_url=site) as nobody:
        checked = 0
        for path, methods in (await nobody.get("/openapi.json")).json()["paths"].items():
            if not path.startswith("/api/") or path in public:
                continue
            for method in methods:
                url = path.replace("{", "").replace("}", "")
                body = {"diet": "veg", "city": "Pune", "quantity": 1, "confirmation_id": "x", "message": "hi"}
                answer = await nobody.request(method.upper(), url, json=body)
                assert (answer.status_code, answer.json()["code"]) == (401, "NOT_LOGGED_IN"), path
                checked += 1
        assert checked >= 15
        assert (await nobody.get("/")).headers["location"] == "/login"
        assert (await nobody.get("/profile")).headers["location"] == "/login"


async def test_passwords_and_cookies(site, join, monkeypatch):
    monkeypatch.setattr(settings, "cookie_secure", True)
    async with httpx.AsyncClient(base_url=site) as http:
        body = {"email": "Asha@Example.com", "password": PASSWORD}
        cookie = (await http.post("/api/auth/signup", json=body)).headers["set-cookie"]
        for flag in ("HttpOnly", "Secure", "SameSite=lax"):
            assert flag in cookie
        saved = await db.pool().fetchval("SELECT password_hash FROM users")
        assert saved.startswith("$argon2id$") and PASSWORD not in saved

        http.cookies.clear()
        again = await http.post("/api/auth/signup", json=body)
        assert (again.status_code, again.json()["code"]) == (409, "EMAIL_TAKEN")
        assert (await http.post("/api/auth/login", json={**body, "email": "asha@example.com"})).status_code == 200
        # A wrong password and an unknown email must look the same
        wrong = await http.post("/api/auth/login", json={**body, "password": "wrong password"})
        unknown = await http.post("/api/auth/login", json={**body, "email": "nobody@example.com"})
        assert wrong.status_code == unknown.status_code == 401 and wrong.json() == unknown.json()
        for bad in ({"password": "short"}, {"email": "not an email"}):
            assert (await http.post("/api/auth/signup", json={**body, **bad})).status_code == 422


async def test_test_users_cannot_log_in(site):
    async with httpx.AsyncClient(base_url=site) as http:
        await http.post("/api/eval/token", json={})
        email = await db.pool().fetchval("SELECT email FROM users")
        for password in ("None", "x", "null"):
            answer = await http.post("/api/auth/login", json={"email": email, "password": password})
            assert answer.status_code == 401


async def test_logging_out_kills_the_session_itself(join):
    browser = await join("a")
    stolen = dict(browser.cookies)
    await browser.post("/api/auth/logout")
    async with httpx.AsyncClient(base_url=browser.base_url, cookies=stolen) as thief:
        assert (await thief.get("/api/cart")).status_code == 401


async def test_guessing_passwords_is_limited(site, monkeypatch):
    monkeypatch.setattr(settings, "login_per_minute", 0)
    async with httpx.AsyncClient(base_url=site) as http:
        answer = await http.post("/api/auth/login", json={"email": "a@b.co", "password": "x"})
        assert answer.status_code == 429


async def test_mcp_token_is_replaced_and_revoked(join):
    browser = await join("a")

    async def works(token):
        answer = await browser.post("/mcp", json={}, headers={"Authorization": f"Bearer {token}"})
        return answer.status_code != 401

    first = (await browser.post("/api/profile/mcp-token")).json()["token"]
    assert await works(first)
    second = (await browser.post("/api/profile/mcp-token")).json()["token"]
    assert not await works(first) and await works(second)
    await browser.delete("/api/profile/mcp-token")
    assert not await works(second)
    assert not await works(browser.cookies["twiggy_session"])
    assert (await browser.get("/api/cart")).status_code == 200  # still logged in


async def test_profile_rules_reach_the_shop(join):
    browser = await join("a", diet="veg", allergens=["Groundnuts", "milk"], budget=300)
    assert (await browser.get("/api/profile")).json() == {
        "diet": "veg", "allergens": ["dairy", "peanut"], "budget_inr": 300, "city": "Bengaluru", "address": None,
    }  # fmt: skip
    refused = await browser.put("/api/cart/items/D0002", json={"quantity": 1})
    assert refused.json()["code"] == "DIET"
    found = (await browser.get("/api/restaurants", params={"max_price_inr": 200, "exclude_allergens": "soy"})).json()
    assert all(d["price_inr"] <= 200 and not {"soy", "dairy", "peanut"} & set(d["allergens"])
               for r in found["restaurants"] for d in r["dishes"])  # fmt: skip
    assert (await browser.get("/api/restaurants/R001/menu")).json()["name"] == "Chaat Hub 1"


async def test_pages(join, site):
    async with httpx.AsyncClient(base_url=site) as http:
        for path in ("/login", "/signup"):
            page = await http.get(path)
            assert page.status_code == 200 and "script-src" not in page.text
            assert "default-src 'self'" in page.headers["content-security-policy"]
        await http.post("/api/auth/signup", json={"email": "new@example.com", "password": PASSWORD})
        assert (await http.get("/")).headers["location"] == "/profile"  # diet comes first
    browser = await join("a", address='"><script>alert(1)</script>')
    assert "<script>alert" not in (await browser.get("/profile")).text
    assert "What do you feel like eating?" in (await browser.get("/")).text


# Live order status


async def events(browser, order_id, last=None):
    headers = {"Last-Event-ID": str(last)} if last else {}
    found = []
    async with browser.stream("GET", f"/api/orders/{order_id}/events", headers=headers) as answer:
        async for line in answer.aiter_lines():
            if line.startswith("id: "):
                found.append([int(line[4:])])
            if line.startswith("data: "):
                found[-1].append(json.loads(line[6:])["status"])
    return found


async def test_live_status_and_reconnecting(join, monkeypatch):
    monkeypatch.setattr(routes, "ORDER_CHECK_SECONDS", 0.05)
    browser = await join("a")
    order_id = await order(browser)
    watching = asyncio.create_task(events(browser, order_id))
    await asyncio.sleep(0.3)
    await db.pool().execute("UPDATE orders SET placed_at = now() - interval '3 hours'")
    seen = await asyncio.wait_for(watching, 10)  # the stream ends by itself after delivery
    assert [status for _, status in seen] == ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
    assert await events(browser, order_id, last=seen[2][0]) == seen[3:]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I'm allergic to nuts and milk, give me lunch", {"peanut", "tree_nut", "dairy"}),
        ("allergic to soy can I get paneer", {"soy"}),
        ("I have a peanut allergy", {"peanut"}),
        ("mujhe moongphali se allergy hai", {"peanut"}),
        ("mujhe moongfali se allergy hai, kuch snacks", {"peanut"}),
        ("I am allergic to sesame", {"sesame"}),
        ("I'm not allergic to peanuts today", set()),
        ("peanut se allergy nahi hai", set()),
        ("allergic to waiting", set()),
        ("no peanuts please", set()),
    ],
)
def test_allergies_said_in_chat(text, expected):
    assert allergies_in(text) == expected
