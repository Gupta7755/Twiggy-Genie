"""Shared test setup. Tests use their own databases, never the real ones.

database   connected databases with empty Postgres tables
make_user  creates a user with a profile and an empty cart
server     the real app on a real port; gives its URL
"""

import asyncio
import uuid

from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
import uvicorn
from pydantic import SecretStr

from app import db
from app.config import settings
from app.main import app

MAIN_URL = settings.database_url.get_secret_value()
_parts = urlsplit(MAIN_URL)
TEST_DB = _parts.path.lstrip("/") + "_test"
settings.database_url = SecretStr(urlunsplit(_parts._replace(path="/" + TEST_DB)))
settings.mongo_db += "_test"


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
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None)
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
