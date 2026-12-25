"""Stage 1: connections, transaction() and the rules Postgres enforces itself."""

import asyncpg
import httpx
import pytest
from pydantic import SecretStr

from app import db
from app.config import settings
from app.main import app


async def add_user(conn, email="a@example.com"):
    return await conn.fetchval(
        "INSERT INTO users (email, password_hash) VALUES ($1, 'x') RETURNING id", email
    )


async def add_menu(conn):
    for r in ("r1", "r2"):
        await conn.execute(
            "INSERT INTO restaurants (id, name, city, cuisine, lat, lng, open_hours, is_open, price_band)"
            " VALUES ($1, $1, 'Pune', 'Chinese', 18.5, 73.8, '10:00-23:00', true, 2)", r)
        await conn.execute(
            "INSERT INTO dishes (id, restaurant_id, name, food_type, spice_level, price_inr, prep_min)"
            " VALUES ($1, $2, 'Dish', 'veg', 1, 100, 10)", f"{r}-d", r)


async def get_health():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/health")


async def test_transaction_saves_everything_or_nothing(database):
    with pytest.raises(ValueError):
        async with db.transaction() as conn:
            await add_user(conn)
            raise ValueError
    assert await db.pool().fetchval("SELECT count(*) FROM users") == 0

    async with db.transaction() as conn:
        await add_user(conn)
    assert await db.pool().fetchval("SELECT count(*) FROM users") == 1


async def test_schema_can_run_twice(database):
    await add_user(db.pool())
    await db.disconnect()
    await db.connect()
    assert await db.pool().fetchval("SELECT count(*) FROM users") == 1


async def test_email_is_unique_ignoring_case(database):
    await add_user(db.pool(), "a@example.com")
    with pytest.raises(asyncpg.UniqueViolationError):
        await add_user(db.pool(), "A@Example.com")


async def test_only_eval_users_have_no_password(database):
    with pytest.raises(asyncpg.CheckViolationError):
        await db.pool().execute("INSERT INTO users (email) VALUES ('a@example.com')")
    await db.pool().execute("INSERT INTO users (email, is_eval) VALUES ('e@example.com', true)")


async def test_cart_holds_one_restaurant_and_at_most_20(database):
    user = await add_user(db.pool())
    await add_menu(db.pool())
    await db.pool().execute("INSERT INTO carts (user_id, restaurant_id) VALUES ($1, 'r1')", user)
    add = "INSERT INTO cart_items (user_id, restaurant_id, dish_id, quantity) VALUES ($1, $2, $3, $4)"

    for restaurant, dish in (("r2", "r2-d"), ("r1", "r2-d")):
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await db.pool().execute(add, user, restaurant, dish, 1)
    for quantity in (0, 21):
        with pytest.raises(asyncpg.CheckViolationError):
            await db.pool().execute(add, user, "r1", "r1-d", quantity)
    await db.pool().execute(add, user, "r1", "r1-d", 20)


async def test_one_confirmation_creates_one_order(database):
    user = await add_user(db.pool())
    await add_menu(db.pool())
    await db.pool().execute(
        "INSERT INTO confirmations (id, user_id, cart_hash, total_inr, expires_at)"
        " VALUES ('c1', $1, 'h', 100, now())", user)
    order = ("INSERT INTO orders (user_id, restaurant_id, confirmation_id, total_inr, eta_min)"
             " VALUES ($1, 'r1', 'c1', 100, 30)")
    await db.pool().execute(order, user)
    with pytest.raises(asyncpg.UniqueViolationError):
        await db.pool().execute(order, user)


async def test_health_reports_databases_and_counts(database):
    await add_menu(db.pool())
    response = await get_health()
    assert response.status_code == 200
    body = response.json()
    assert body["databases"]["postgres"] == "ok"
    assert (body["restaurants"], body["dishes"]) == (2, 2)
    assert response.headers["x-request-id"]


async def test_app_works_when_mongo_and_redis_are_down(database, monkeypatch):
    await db.disconnect()
    monkeypatch.setattr(settings, "mongo_url", SecretStr("mongodb://127.0.0.1:1"))
    monkeypatch.setattr(settings, "redis_url", SecretStr("redis://127.0.0.1:1"))
    await db.connect()
    response = await get_health()
    assert response.status_code == 200
    assert response.json()["databases"] == {"postgres": "ok", "mongodb": "down", "redis": "down"}


async def test_health_is_503_without_postgres():
    assert (await get_health()).status_code == 503


def test_passwords_stay_out_of_printed_settings():
    password = settings.database_url.get_secret_value().split("@")[0].split(":")[-1]
    assert password not in repr(settings)


async def test_server_and_users_from_conftest(server, make_user):
    first = await make_user("jain", ["peanut"], 400)
    assert first != await make_user()
    profile = await db.pool().fetchrow("SELECT * FROM profiles WHERE user_id = $1", first)
    assert (profile["diet"], profile["allergens"], profile["budget_inr"]) == ("jain", ["peanut"], 400)
    async with httpx.AsyncClient() as client:
        assert (await client.get(f"{server}/health")).json()["ok"] is True
