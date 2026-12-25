"""Database connections.

Postgres (required)  users, menus, carts, confirmations, orders
MongoDB  (optional)  agent traces: large, loosely shaped, safe to lose
Redis    (optional)  cache: can be emptied at any time

Anything that decides whether an order goes through belongs in Postgres,
because one transaction cannot cover two databases.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
from pymongo import AsyncMongoClient
from redis.asyncio import Redis

from app.config import settings

log = logging.getLogger("twiggy.db")
SCHEMA = Path(__file__).with_name("schema.sql")
SCHEMA_LOCK = 748_301  # any fixed number; stops two servers creating tables at once

_pool: asyncpg.Pool | None = None
_mongo: AsyncMongoClient | None = None
_redis: Redis | None = None


async def connect() -> None:
    """Open every configured database. Only Postgres can stop the app starting."""
    global _pool, _mongo, _redis
    url = settings.database_url.get_secret_value()
    options = {}
    if "pooler" in url:  # Neon and Supabase poolers can break prepared statements
        options["statement_cache_size"] = 0
    _pool = await asyncpg.create_pool(
        url,
        min_size=1,
        max_size=settings.db_pool_size,
        timeout=settings.db_timeout_seconds,
        command_timeout=settings.db_timeout_seconds,
        **options,
    )
    try:
        async with transaction() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock($1)", SCHEMA_LOCK)
            await conn.execute(SCHEMA.read_text(encoding="utf-8"))

        if mongo_url := settings.mongo_url.get_secret_value():
            _mongo = AsyncMongoClient(
                mongo_url, serverSelectionTimeoutMS=2000, timeoutMS=5000
            )
            try:
                await _create_mongo_indexes()
            except Exception as error:
                log.warning("MongoDB is not reachable: %s", type(error).__name__)

        if redis_url := settings.redis_url.get_secret_value():
            _redis = Redis.from_url(
                redis_url,
                decode_responses=True,
                socket_connect_timeout=1,
                socket_timeout=1,
            )
    except BaseException:
        await disconnect()
        raise


async def disconnect() -> None:
    global _pool, _mongo, _redis
    pool, mongo_client, redis = _pool, _mongo, _redis
    _pool = _mongo = _redis = None
    if redis:
        await redis.aclose()
    if mongo_client:
        await mongo_client.close()
    if pool:
        await pool.close()


async def _create_mongo_indexes() -> None:
    traces = mongo()["agent_traces"]
    await traces.create_index([("user_id", 1), ("at", -1)])
    await traces.create_index(
        "at", expireAfterSeconds=settings.trace_keep_days * 86_400
    )


def pool() -> asyncpg.Pool:
    """For single queries: await pool().fetch("... WHERE user_id = $1", user_id)"""
    if _pool is None:
        raise RuntimeError("Postgres is not connected. Call connect() first.")
    return _pool


@asynccontextmanager
async def transaction():
    """Several queries that must all succeed or all be undone.

    async with transaction() as conn:
        await conn.execute(...)
    """
    async with pool().acquire() as conn:
        async with conn.transaction():
            yield conn


def mongo():
    """The MongoDB database, or None when it is turned off."""
    return _mongo[settings.mongo_db] if _mongo is not None else None


def cache() -> Redis | None:
    """The Redis client, or None when it is turned off."""
    return _redis


async def health() -> dict[str, str]:
    """Each database as "ok", "down" or "off"."""

    async def check(ping) -> str:
        try:
            async with asyncio.timeout(3):
                await ping()
            return "ok"
        except Exception:
            return "down"

    async def off() -> str:
        return "off"

    postgres, mongodb, redis = await asyncio.gather(
        check(lambda: pool().fetchval("SELECT 1")),
        check(lambda: mongo().command("ping")) if _mongo is not None else off(),
        check(lambda: _redis.ping()) if _redis is not None else off(),
    )
    return {"postgres": postgres, "mongodb": mongodb, "redis": redis}
