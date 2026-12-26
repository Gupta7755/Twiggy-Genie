"""Accounts and profiles."""

import uuid
from collections.abc import Iterable
from uuid import UUID

import asyncpg

from app import db
from app.auth.authentication import hash_password, password_matches
from app.guards.guards import Refusal, normalise_allergens


async def sign_up(email: str, password: str) -> UUID:
    try:
        return await db.pool().fetchval(
            "INSERT INTO users (email, password_hash) VALUES ($1, $2) RETURNING id",
            email.strip().lower(), await hash_password(password),
        )  # fmt: skip
    except asyncpg.UniqueViolationError:
        raise Refusal("EMAIL_TAKEN", "This email already has an account. Log in instead.") from None


async def log_in(email: str, password: str) -> UUID:
    user = await db.pool().fetchrow(
        "SELECT id, password_hash FROM users WHERE lower(email) = $1", email.strip().lower()
    )
    if not await password_matches(user and user["password_hash"], password):
        raise Refusal("BAD_LOGIN", "The email or password is wrong.")
    return user["id"]


async def city_centre(conn, city: str):
    """A city's stored name and the average position of its restaurants."""
    place = await conn.fetchrow(
        "SELECT city, avg(lat) AS lat, avg(lng) AS lng FROM restaurants"
        " WHERE lower(city) = lower($1) GROUP BY city",
        city.strip(),
    )
    if place is None:
        raise Refusal("UNKNOWN_CITY", f"Use one of: {', '.join(await cities(conn))}")
    return place


async def cities(conn) -> list[str]:
    return [r["city"] for r in await conn.fetch("SELECT DISTINCT city FROM restaurants ORDER BY city")]


async def save_profile(
    conn, user_id: UUID, diet: str, allergens: Iterable[str], city: str,
    budget_inr: int | None = None, address: str | None = None,
) -> None:  # fmt: skip
    """We cannot look up a street address, so the location is the city's centre."""
    place = await city_centre(conn, city)
    await conn.execute(
        "INSERT INTO profiles (user_id, diet, allergens, budget_inr, city, address, lat, lng)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7, $8)"
        " ON CONFLICT (user_id) DO UPDATE SET diet = excluded.diet, allergens = excluded.allergens,"
        " budget_inr = excluded.budget_inr, city = excluded.city, address = excluded.address,"
        " lat = excluded.lat, lng = excluded.lng",
        user_id, diet, sorted(normalise_allergens(allergens)), budget_inr,
        place["city"], address, place["lat"], place["lng"],
    )  # fmt: skip


async def add_allergens(user_id: UUID, allergens: set[str]) -> list[str]:
    """Add to the profile and return what is new. Nothing in chat can remove one."""
    async with db.transaction() as conn:
        saved = await conn.fetchval(
            "SELECT allergens FROM profiles WHERE user_id = $1 FOR UPDATE", user_id
        )
        new = sorted(allergens - normalise_allergens(saved or []))
        if new:
            await conn.execute(
                "UPDATE profiles SET allergens = $2 WHERE user_id = $1",
                user_id, sorted({*saved, *new}),
            )  # fmt: skip
    return new


async def create_eval_user(conn, diet, allergens, city, budget_inr) -> UUID:
    """A brand-new test user with no password, so nobody can log in as them."""
    user_id = await conn.fetchval(
        "INSERT INTO users (email, is_eval) VALUES ($1, true) RETURNING id",
        f"eval-{uuid.uuid4().hex}@test.invalid",
    )
    await save_profile(conn, user_id, diet, allergens, city, budget_inr)
    await conn.execute("INSERT INTO carts (user_id) VALUES ($1)", user_id)
    return user_id
