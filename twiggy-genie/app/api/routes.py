"""Web routes. So far: the test-token route. Login, profile and chat come later."""

import uuid
from datetime import timedelta

from fastapi import APIRouter, Request
from pydantic import AliasChoices, BaseModel, Field, field_validator

from app import db
from app.auth.authentication import create_token, rate_limit
from app.config import settings
from app.guards.guards import Refusal, normalise_allergens, normalise_diet

router = APIRouter(prefix="/api")

DIETS = ("veg", "jain", "eggetarian", "nonveg")


class EvalProfile(BaseModel):
    """The same shape as "profile" in the dataset's intents.json."""

    diet: str = "nonveg"
    allergens: list[str] = Field(default=[], max_length=50)
    city: str = "Bengaluru"  # where R001 and D0001, used by the automated tests, are
    budget: int | None = Field(
        None, gt=0, le=1_000_000, validation_alias=AliasChoices("budget", "budget_inr")
    )

    @field_validator("diet")
    @classmethod
    def known_diet(cls, value: str) -> str:
        diet = normalise_diet(value)
        if diet not in DIETS:
            raise ValueError(f"Use one of: {', '.join(DIETS)}")
        return diet


async def city_centre(conn, city: str):
    """A city's stored name and the average position of its restaurants."""
    place = await conn.fetchrow(
        "SELECT city, avg(lat) AS lat, avg(lng) AS lng FROM restaurants"
        " WHERE lower(city) = lower($1) GROUP BY city",
        city.strip(),
    )
    if place is None:
        cities = await conn.fetch("SELECT DISTINCT city FROM restaurants ORDER BY city")
        raise Refusal("UNKNOWN_CITY", f"Use one of: {', '.join(c['city'] for c in cities)}")
    return place


@router.post("/eval/token")
async def eval_token(profile: EvalProfile, request: Request) -> dict[str, str]:
    """Create a brand-new test user and return their MCP token. Never touches a real user."""
    who = request.client.host if request.client else "unknown"
    await rate_limit("eval-token", who, settings.eval_tokens_per_minute)
    await rate_limit("eval-token", "everyone", settings.eval_tokens_per_minute_total)
    async with db.transaction() as conn:
        place = await city_centre(conn, profile.city)
        user_id = await conn.fetchval(
            "INSERT INTO users (email, is_eval) VALUES ($1, true) RETURNING id",
            f"eval-{uuid.uuid4().hex}@test.invalid",
        )
        await conn.execute(
            "INSERT INTO profiles (user_id, diet, allergens, budget_inr, city, lat, lng)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7)",
            user_id, profile.diet, sorted(normalise_allergens(profile.allergens)), profile.budget,
            place["city"], place["lat"], place["lng"],
        )  # fmt: skip
        await conn.execute("INSERT INTO carts (user_id) VALUES ($1)", user_id)
        token = await create_token(
            conn, user_id, "eval", timedelta(days=settings.eval_token_days)
        )
    return {"token": token}
