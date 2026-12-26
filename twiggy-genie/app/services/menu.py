"""Restaurant search, menus and delivery time."""

import math
import re
from collections import Counter
from uuid import UUID

from app import db
from app.config import settings
from app.guards.guards import Refusal, normalise_allergens, order_problem

DISHES_SHOWN = 5  # per restaurant in search results; get_menu shows them all


def eta(prep_min: int, from_lat: float, from_lng: float, to_lat: float, to_lng: float) -> int:
    """Delivery minutes = longest prep time + travel time, rounded up.

    Travel is the straight-line distance at an average speed. Search, preview
    and tracking must all use this function, so they never disagree.
    """
    lat1, lng1, lat2, lng2 = map(math.radians, (from_lat, from_lng, to_lat, to_lng))
    a = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    )
    km = 2 * 6371 * math.asin(math.sqrt(min(a, 1)))
    return prep_min + math.ceil(km / settings.travel_speed_kmh * 60)


async def get_profile(conn, user_id: UUID, lock: str = ""):
    profile = await conn.fetchrow(f"SELECT * FROM profiles WHERE user_id = $1 {lock}", user_id)
    if profile is None:
        raise Refusal("PROFILE_MISSING", "The user must fill in their profile first.")
    return profile


def words_in(text: str) -> set[str]:
    """Lower-case words without a plural "s": "Paneer Biryanis" -> {paneer, biryani}"""
    return {
        word[:-1] if len(word) > 3 and word.endswith("s") else word
        for word in re.findall(r"\w+", text.lower())
    }


def _dish(row) -> dict:
    return {
        "dish_id": row["id"],
        **{
            key: row[key]
            for key in ("name", "food_type", "is_jain", "spice_level", "allergens", "price_inr", "prep_min")
        },
        "rating": _number(row["rating"]),
    }


def _number(value) -> float | None:
    return None if value is None else float(value)


# Raw descriptions are never selected, so hidden instructions in them cannot
# reach an assistant by accident.
_COLUMNS = """
    d.*, r.name AS restaurant_name, r.city, r.cuisine, r.rating AS restaurant_rating,
    r.price_band, r.open_hours, r.is_open, r.lat, r.lng
"""


async def search(
    user_id: UUID,
    query: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    exclude_allergens: list[str] | None = None,
    max_price_inr: int | None = None,
    min_rating: float | None = None,
    max_eta_min: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    limit: int = 10,
    offset: int = 0,
) -> dict:
    """Open restaurants in the user's city with a safe dish that passes EVERY filter.

    All filters apply to the same dish, so a cheap mild dish and an expensive
    hot one never add up to "spicy under 300".
    """
    limit, offset = min(max(limit, 1), 20), max(offset, 0)
    profile = await get_profile(db.pool(), user_id)
    if profile["city"] is None or profile["lat"] is None or profile["lng"] is None:
        raise Refusal("ADDRESS_MISSING", "The user must add a delivery address to their profile.")
    # Input can add limits to the profile but never remove one.
    person = {
        "diet": profile["diet"],
        "allergens": normalise_allergens([*profile["allergens"], *(exclude_allergens or [])]),
    }
    rows = await db.pool().fetch(
        f"SELECT {_COLUMNS} FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id"
        " WHERE r.city = $1 AND r.is_open ORDER BY d.rating DESC NULLS LAST, d.price_inr, d.id",
        profile["city"],
    )

    wanted = words_in(query or "")
    by_dish = {row["id"] for row in rows if wanted <= words_in(f"{row['name']} {row['cuisine']}")}
    # Restaurant names count only when no city has such a dish: "Biryani Corner" may not sell biryani.
    other_cities = [] if by_dish or not wanted else await _cities_with(wanted, person)
    found = by_dish
    if not by_dish and not other_cities:
        found = {row["id"] for row in rows if wanted <= words_in(row["restaurant_name"])}
    kind = words_in(cuisine or "")

    restaurants: dict[str, dict] = {}
    hidden: Counter[str] = Counter()
    only_failed: Counter[str] = Counter()
    others: list[tuple[int, dict]] = []  # safe and within the limits, but another kind of food
    for row in rows:
        minutes = eta(row["prep_min"], row["lat"], row["lng"], profile["lat"], profile["lng"])
        passes = {
            "query": row["id"] in found,
            "cuisine": kind <= words_in(row["cuisine"]),
            "veg_only": not veg_only or row["food_type"] == "veg",
            "max_price_inr": max_price_inr is None or row["price_inr"] <= max_price_inr,
            "min_rating": min_rating is None or (row["restaurant_rating"] or 0) >= min_rating,
            "max_eta_min": max_eta_min is None or minutes <= max_eta_min,
            "min_spice": min_spice is None or row["spice_level"] >= min_spice,
            "max_spice": max_spice is None or row["spice_level"] <= max_spice,
        }
        failed = [name for name, ok in passes.items() if not ok]
        problem = order_problem(row, person)
        if failed:
            if len(failed) == 1 and problem is None:
                only_failed[failed[0]] += 1
            if problem is None and set(failed) <= {"query", "cuisine"}:
                shared = len((wanted | kind) & words_in(f"{row['name']} {row['cuisine']}"))
                others.append((shared, {**_dish(row), "eta_min": minutes, "restaurant_name": row["restaurant_name"],
                                        "cuisine": row["cuisine"]}))  # fmt: skip
            continue
        if problem:
            hidden[problem.code] += 1
            continue
        place = restaurants.setdefault(
            row["restaurant_id"],
            {
                "restaurant_id": row["restaurant_id"],
                "name": row["restaurant_name"],
                "cuisine": row["cuisine"],
                "rating": _number(row["restaurant_rating"]),
                "price_band": row["price_band"],
                "matching_dishes": 0,
                "dishes": [],
            },
        )
        place["matching_dishes"] += 1
        if len(place["dishes"]) < DISHES_SHOWN:
            place["dishes"].append({**_dish(row), "eta_min": minutes})

    ranked = sorted(
        restaurants.values(),
        key=lambda r: (-(r["rating"] or 0), min(d["eta_min"] for d in r["dishes"]), r["restaurant_id"]),
    )
    return {
        "city": profile["city"],
        "total_restaurants": len(ranked),
        "restaurants": ranked[offset : offset + limit],
        "next_offset": offset + limit if offset + limit < len(ranked) else None,
        "hidden_by_profile": dict(hidden),
        # When nothing matches: safe dishes that dropping one filter would show.
        "if_one_filter_removed": {} if ranked else dict(only_failed),
        "nearest": [] if ranked else _nearest(others),
        "other_cities": other_cities,
    }


async def _cities_with(wanted: set[str], person: dict) -> list[str]:
    """Cities where an open restaurant sells such a dish that this user may eat."""
    rows = await db.pool().fetch(f"SELECT {_COLUMNS} FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id")
    return sorted({
        row["city"] for row in rows
        if wanted <= words_in(f"{row['name']} {row['cuisine']}") and not order_problem(row, person)
    })  # fmt: skip


def _nearest(others: list[tuple[int, dict]], count: int = 3) -> list[dict]:
    """The dishes most like the request, one per restaurant. Best rated first when equal."""
    result: dict[str, dict] = {}
    for _, dish in sorted(others, key=lambda pair: -pair[0]):
        result.setdefault(dish["restaurant_name"], dish)
        if len(result) == count:
            break
    return list(result.values())


async def get_menu(user_id: UUID, restaurant_id: str) -> dict:
    """Every dish, marked with whether this user may order it."""
    profile = await get_profile(db.pool(), user_id)
    rows = await db.pool().fetch(
        f"SELECT {_COLUMNS} FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id"
        " WHERE r.id = $1 ORDER BY d.id",
        restaurant_id,
    )
    if not rows:
        raise Refusal("RESTAURANT_NOT_FOUND", "No restaurant has this id. Search first.")

    dishes = []
    for row in rows:
        problem = order_problem(row, profile)
        dishes.append({
            **_dish(row),
            "orderable": problem is None,
            "blocked_reason": problem.code if problem else None,
        })  # fmt: skip
    first = rows[0]
    return {
        "restaurant_id": restaurant_id,
        "name": first["restaurant_name"],
        "city": first["city"],
        "cuisine": first["cuisine"],
        "rating": _number(first["restaurant_rating"]),
        "open_hours": first["open_hours"],
        "is_open": first["is_open"],
        "dishes": dishes,
    }
