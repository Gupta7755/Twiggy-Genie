"""Shared test setup. Tests use their own databases, never the real ones.

database   connected databases with empty Postgres tables
make_user  creates a user with a profile and an empty cart
server     the real app on a real port; gives its URL
menu       a small made-up menu
"""

import asyncio
import os
import uuid

from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
import uvicorn
from pydantic import SecretStr

from app import db
from app.config import settings
from app.main import create_app

MAIN_URL = settings.database_url.get_secret_value()
_parts = urlsplit(MAIN_URL)
# Tests can run in parallel (pytest -n 4): each worker gets its own databases.
_SUFFIX = "_test" + os.environ.get("PYTEST_XDIST_WORKER", "")
TEST_DB = _parts.path.lstrip("/") + _SUFFIX
settings.database_url = SecretStr(urlunsplit(_parts._replace(path="/" + TEST_DB)))
settings.mongo_db += _SUFFIX
settings.llm_api_key = SecretStr("not-a-real-key")  # tests never call a real model
settings.llm_base_url = "http://127.0.0.1:1"
settings.cookie_secure = False  # tests use plain http
settings.login_per_minute = 10_000


@pytest.fixture
async def database():
    """Connected databases with empty Postgres tables."""
    admin = await asyncpg.connect(MAIN_URL)
    try:
        if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", TEST_DB):
            await admin.execute(f'CREATE DATABASE "{TEST_DB}"')
    finally:
        await admin.close()

    await db.connect()
    try:
        assert await db.pool().fetchval("SELECT current_database()") == TEST_DB
        await db.pool().execute("TRUNCATE users, restaurants CASCADE")
        yield db
    finally:
        await db.disconnect()


@pytest.fixture
def make_user(database):
    async def make(diet="nonveg", allergens=(), budget_inr=None, city="Pune"):
        async with db.transaction() as conn:
            user_id = await conn.fetchval(
                "INSERT INTO users (email, is_eval) VALUES ($1, true) RETURNING id",
                f"{uuid.uuid4().hex}@test.invalid",
            )
            await conn.execute(
                "INSERT INTO profiles (user_id, diet, allergens, budget_inr, city, lat, lng)"
                " VALUES ($1, $2, $3, $4, $5, 18.52, 73.85)",
                user_id, diet, list(allergens), budget_inr, city,
            )  # fmt: skip
            await conn.execute("INSERT INTO carts (user_id) VALUES ($1)", user_id)
        return user_id

    return make


@pytest.fixture
async def server(database):
    await db.disconnect()  # the app opens its own connections when it starts
    config = uvicorn.Config(create_app(), host="127.0.0.1", port=0, log_config=None)
    web = uvicorn.Server(config)
    task = asyncio.create_task(web.serve())
    try:
        async with asyncio.timeout(20):
            while not web.started:
                if task.done():
                    raise RuntimeError("The test server did not start") from task.exception()
                await asyncio.sleep(0.02)
        port = web.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        web.should_exit = True
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
async def menu(database):
    """Two open restaurants and a closed one, with a few known dishes."""
    async with db.transaction() as conn:
        await conn.executemany(
            "INSERT INTO restaurants (id, name, city, cuisine, lat, lng, open_hours, is_open, price_band)"
            " VALUES ($1, $1, 'Pune', 'Chinese', 18.52, 73.85, '10:00-23:00', $2, 2)",
            [("open", True), ("other", True), ("closed", False)],
        )
        await conn.executemany(
            "INSERT INTO dishes (id, restaurant_id, name, food_type, spice_level, allergens,"
            " price_inr, prep_min) VALUES ($1, $2, $1, $3, 1, $4, $5, $6)",
            [
                ("rice", "open", "veg", [], 100, 10),
                ("satay", "open", "veg", ["peanut"], 150, 25),
                ("chicken", "open", "nonveg", [], 200, 20),
                ("mystery", "open", "veg", None, 120, 10),
                ("dosa", "other", "veg", [], 90, 10),
                ("late", "closed", "veg", [], 90, 10),
            ],
        )
