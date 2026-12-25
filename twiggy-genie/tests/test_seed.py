"""The dataset loads correctly, can be loaded twice, and bad rows are caught."""

import json

import pytest

from app import db, seed
from app.config import DATA_DIR

DISH = {
    "id": "D1", "restaurant_id": "R1", "name": "Paneer Tikka", "veg_type": "veg",
    "jain_friendly": True, "spice_level": 2, "allergens": ["Milk"], "price": 200,
    "prep_minutes": 10, "rating": 4.0,
}  # fmt: skip


async def test_every_dish_matches_the_file(database):
    await seed.seed()
    saved = {r["id"]: r for r in await db.pool().fetch("SELECT * FROM dishes")}
    source = json.loads((DATA_DIR / "dishes.json").read_text(encoding="utf-8"))
    assert len(saved) == len(source) == 3000
    for d in source:
        row = saved[d["id"]]
        assert (
            row["restaurant_id"], row["name"], row["food_type"], row["is_jain"], row["spice_level"],
            set(row["allergens"]), row["price_inr"], row["prep_min"], float(row["rating"]),
        ) == (
            d["restaurant_id"], d["name"], d["veg_type"], d["jain_friendly"], d["spice_level"],
            set(d["allergens"]), d["price"], d["prep_minutes"], d["rating"],
        )  # fmt: skip


async def test_every_restaurant_matches_the_file(database):
    await seed.seed()
    saved = {r["id"]: r for r in await db.pool().fetch("SELECT * FROM restaurants")}
    source = json.loads((DATA_DIR / "restaurants.json").read_text(encoding="utf-8"))
    assert len(saved) == len(source) == 120
    for r in source:
        row = saved[r["id"]]
        for column in ("name", "city", "cuisine", "lat", "lng", "open_hours", "is_open", "price_band"):
            assert row[column] == r[column]
        assert row["description_raw"] == r["description"]


async def test_seeding_twice_repairs_rows_without_duplicates(database):
    await seed.seed()
    await db.pool().execute("UPDATE dishes SET price_inr = 1 WHERE id = 'D0001'")
    await seed.seed()
    assert await db.pool().fetchval("SELECT count(*) FROM dishes") == 3000
    assert await db.pool().fetchval("SELECT price_inr FROM dishes WHERE id = 'D0001'") == 343


async def test_all_eight_injected_descriptions_are_flagged(database):
    problems = await seed.seed()
    assert problems["Suspicious descriptions"] == [
        "R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118"
    ]  # fmt: skip


async def test_unknown_allergens_are_saved_as_null_not_empty(database, monkeypatch):
    rows = {name: seed.read(name) for name in ("restaurants.json", "dishes.json")}
    rows["dishes.json"][0]["allergens"] = None
    monkeypatch.setattr(seed, "read", rows.get)
    await seed.seed()
    assert await db.pool().fetchval("SELECT allergens IS NULL FROM dishes WHERE id = 'D0001'")
    assert await db.pool().fetchval("SELECT allergens = '{}' FROM dishes WHERE id = 'D0002'")


def test_unsure_labels_become_the_strict_choice():
    row = seed.dish_row({**DISH, "veg_type": "vegan?", "jain_friendly": "maybe"})
    assert (row["food_type"], row["is_jain"]) == ("nonveg", False)
    no_allergens = {k: v for k, v in DISH.items() if k != "allergens"}
    assert seed.dish_row(no_allergens)["allergens"] is None


@pytest.mark.parametrize(
    ("problem", "change"),
    [
        ("Dishes without a restaurant", {"restaurant_id": "R9"}),
        ("Allergens missing", {"allergens": None}),
        ("Allergen names we do not know", {"allergens": ["dairy", "kryptonite"]}),
        ("Name suggests an unlabelled allergen", {"allergens": []}),
        ("Name says meat, label does not", {"name": "Chicken Tikka"}),
        ("Jain but not veg", {"veg_type": "egg"}),
        ("Odd prices (under 20 or over 2000)", {"price": 5}),
    ],
)
def test_report_catches_bad_dishes(problem, change):
    restaurants = [{"id": "R1", "description_flagged": False, "is_open": True}]
    assert seed.find_problems(restaurants, [seed.dish_row(DISH)])[problem] == []
    assert seed.find_problems(restaurants, [seed.dish_row({**DISH, **change})])[problem] == ["D1"]
