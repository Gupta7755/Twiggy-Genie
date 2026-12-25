"""Loads the dataset into Postgres and prints a data-quality report.

Run with: python -m app.seed
Safe to run again: existing rows are updated, never duplicated.
"""

import asyncio
import json
from collections import Counter

from app import db
from app.config import DATA_DIR
from app.guards.guards import ALLERGENS, clean_text, normalise_allergens

FOOD_TYPES = {"veg", "egg", "nonveg"}

# Words in a dish name that tell us something the labels should agree with.
MEAT_WORDS = ("chicken", "mutton", "prawn", "crab", "fish", "rogan josh")
ALLERGEN_WORDS = {
    "paneer": "dairy", "prawn": "shellfish", "crab": "shellfish", "peanut": "peanut", "egg": "egg",
}  # fmt: skip


def read(name: str) -> list[dict]:
    return json.loads((DATA_DIR / name).read_text(encoding="utf-8"))


def restaurant_row(r: dict) -> dict:
    # Attackers reword, so anything except the dataset's standard sentence is
    # flagged. The flag is for the report: no description ever goes to a model.
    normal = f"{r['cuisine']} favourites in {r['city']}, cooked fresh."
    return {
        "id": r["id"],
        "name": clean_text(r["name"]),
        "city": clean_text(r["city"]),
        "cuisine": clean_text(r["cuisine"]),
        "rating": r["rating"],
        "lat": r["lat"],
        "lng": r["lng"],
        "open_hours": clean_text(r["open_hours"]),
        "is_open": r["is_open"],
        "price_band": r["price_band"],
        "description_raw": r["description"],
        "description_flagged": r["description"] != normal,
    }


def dish_row(d: dict) -> dict:
    allergens = d.get("allergens")  # missing stays None: unknown, not safe
    if allergens is not None:
        allergens = sorted(normalise_allergens(allergens))
    food_type = d.get("veg_type")
    return {
        "id": d["id"],
        "restaurant_id": d["restaurant_id"],
        "name": clean_text(d["name"]),
        "food_type": food_type if food_type in FOOD_TYPES else "nonveg",  # unsure = nonveg
        "is_jain": d.get("jain_friendly") is True,
        "spice_level": d["spice_level"],
        "allergens": allergens,
        "price_inr": d["price"],
        "prep_min": d["prep_minutes"],
        "rating": d["rating"],
    }


def find_problems(restaurants: list[dict], dishes: list[dict]) -> dict[str, list[str]]:
    """Problem -> ids of the rows that have it. Takes the cleaned rows."""
    restaurant_ids = {r["id"] for r in restaurants}

    def ids(rows, test):
        return [row["id"] for row in rows if test(row)]

    def meat_as_veg(d):
        return d["food_type"] != "nonveg" and any(w in d["name"].lower() for w in MEAT_WORDS)

    def missing_label(d):
        name, labels = d["name"].lower(), d["allergens"] or []
        return any(word in name and a not in labels for word, a in ALLERGEN_WORDS.items())

    all_ids = Counter(row["id"] for row in restaurants + dishes)
    return {
        "Duplicate ids": [i for i, n in all_ids.items() if n > 1],
        "Dishes without a restaurant": ids(dishes, lambda d: d["restaurant_id"] not in restaurant_ids),
        "Allergens missing": ids(dishes, lambda d: d["allergens"] is None),
        "Allergen names we do not know": ids(dishes, lambda d: set(d["allergens"] or []) - ALLERGENS),
        "Name suggests an unlabelled allergen": ids(dishes, missing_label),
        "Name says meat, label does not": ids(dishes, meat_as_veg),
        "Jain but not veg": ids(dishes, lambda d: d["is_jain"] and d["food_type"] != "veg"),
        "Odd prices (under 20 or over 2000)": ids(dishes, lambda d: not 20 <= d["price_inr"] <= 2000),
        "Suspicious descriptions": ids(restaurants, lambda r: r["description_flagged"]),
        "Closed restaurants": ids(restaurants, lambda r: not r["is_open"]),
    }


async def save(conn, table: str, rows: list[dict]) -> None:
    """Insert or update every row in one query. `table` is never user input."""
    columns = list(rows[0])
    names = ", ".join(columns)
    updates = ", ".join(f"{c} = excluded.{c}" for c in columns if c != "id")
    await conn.execute(
        f"INSERT INTO {table} ({names})"
        f" SELECT {names} FROM jsonb_populate_recordset(NULL::{table}, $1::jsonb)"
        f" ON CONFLICT (id) DO UPDATE SET {updates}",
        json.dumps(rows),
    )


async def seed() -> dict[str, list[str]]:
    """Load everything or nothing. Needs db.connect() first."""
    restaurants = [restaurant_row(r) for r in read("restaurants.json")]
    dishes = [dish_row(d) for d in read("dishes.json")]
    problems = find_problems(restaurants, dishes)
    for fatal in ("Duplicate ids", "Dishes without a restaurant"):
        if problems[fatal]:
            raise ValueError(f"{fatal}: {problems[fatal][:10]}")

    async with db.transaction() as conn:
        await save(conn, "restaurants", restaurants)
        await save(conn, "dishes", dishes)
    return problems


async def main() -> None:
    await db.connect()
    try:
        problems = await seed()
        for table in ("restaurants", "dishes"):
            print(f"{table}: {await db.pool().fetchval(f'SELECT count(*) FROM {table}')}")
    finally:
        await db.disconnect()

    print("\nData-quality report")
    for problem, ids in problems.items():
        examples = f"  {', '.join(ids[:10])}{' ...' if len(ids) > 10 else ''}" if ids else ""
        print(f"  {problem}: {len(ids)}{examples}")


if __name__ == "__main__":
    asyncio.run(main())
