"""Search filters, menus, closed restaurants and delivery time, on the real dataset."""

import json

import pytest

from app import db, seed
from app.config import DATA_DIR
from app.guards.guards import Refusal
from app.services import menu as menus
from app.services import orders

DISHES = json.loads((DATA_DIR / "dishes.json").read_text(encoding="utf-8"))
RESTAURANTS = {
    r["id"]: r for r in json.loads((DATA_DIR / "restaurants.json").read_text(encoding="utf-8"))
}


@pytest.fixture
async def user_in(make_user):
    await seed.seed()

    async def make(city="Bengaluru", **profile):
        user = await make_user(city=city, **profile)
        await db.pool().execute(
            "UPDATE profiles SET (lat, lng) ="
            " (SELECT avg(lat), avg(lng) FROM restaurants WHERE city = $2) WHERE user_id = $1",
            user, city,
        )  # fmt: skip
        return user

    return make


async def everything(user, **filters):
    """Every restaurant from every page."""
    found, offset = [], 0
    while offset is not None:
        page = await menus.search(user, limit=7, offset=offset, **filters)
        found += page["restaurants"]
        offset = page["next_offset"]
    assert len(found) == page["total_restaurants"] == len({r["restaurant_id"] for r in found})
    return found


@pytest.mark.parametrize(
    ("filters", "matches"),
    [
        ({}, lambda d, r: True),
        ({"max_price_inr": 300, "min_spice": 3}, lambda d, r: d["price"] <= 300 and d["spice_level"] >= 3),
        ({"max_spice": 0}, lambda d, r: d["spice_level"] == 0),
        ({"min_rating": 4.5}, lambda d, r: r["rating"] >= 4.5),
        ({"cuisine": "chinese"}, lambda d, r: r["cuisine"] == "Chinese"),
        ({"cuisine": "dessert"}, lambda d, r: r["cuisine"] == "Desserts"),
        ({"query": "kadai paneers"}, lambda d, r: "Kadai Paneer" in d["name"]),
        ({"veg_only": True}, lambda d, r: d["veg_type"] == "veg"),
        ({"exclude_allergens": ["milk"]}, lambda d, r: "dairy" not in d["allergens"]),
    ],
    ids=lambda v: str(v) if isinstance(v, dict) else "",
)
async def test_filters_find_exactly_what_the_file_contains(user_in, filters, matches):
    """The expected answer is worked out from the raw files, not from our own code."""
    user = await user_in(diet="nonveg", allergens=["peanut"])
    expected = {}
    for d in DISHES:
        r = RESTAURANTS[d["restaurant_id"]]
        if r["city"] == "Bengaluru" and r["is_open"] and "peanut" not in d["allergens"] and matches(d, r):
            expected[r["id"]] = expected.get(r["id"], 0) + 1
    found = await everything(user, **filters)
    assert expected
    assert {r["restaurant_id"]: r["matching_dishes"] for r in found} == expected


async def test_price_and_spice_must_match_on_the_same_dish(menu, make_user):
    user = await make_user()
    await db.pool().execute("UPDATE dishes SET spice_level = 5 WHERE id = 'chicken'")  # hot, 200
    result = await menus.search(user, max_price_inr=150, min_spice=4)  # rice is cheap but mild
    assert result["restaurants"] == []


async def test_max_eta_is_kept_and_matches_the_preview(user_in):
    user = await user_in()
    found = await everything(user, max_eta_min=30)
    dishes = [d for r in found for d in r["dishes"]]
    assert dishes and all(d["eta_min"] <= 30 for d in dishes)
    await orders.set_quantity(user, dishes[0]["dish_id"], 1)
    assert (await orders.preview(user))["eta_min"] == dishes[0]["eta_min"]


async def test_input_cannot_loosen_the_profile(user_in):
    user = await user_in(diet="jain", allergens=["dairy"])
    found = await everything(user, veg_only=False, exclude_allergens=[])
    dishes = [d for r in found for d in r["dishes"]]
    assert dishes and all(d["is_jain"] and "dairy" not in d["allergens"] for d in dishes)


async def test_unsafe_matches_are_counted_not_shown(user_in):
    user = await user_in(city="Chennai", allergens=["shellfish"])
    result = await menus.search(user, query="prawn curry")
    assert result["restaurants"] == [] and result["hidden_by_profile"]["ALLERGEN"] > 0


async def test_no_match_says_which_filter_to_drop(user_in):
    user = await user_in()
    result = await menus.search(user, query="masala dosa", max_price_inr=10)
    assert result["restaurants"] == []
    assert list(result["if_one_filter_removed"]) == ["max_price_inr"]


async def test_no_match_offers_the_nearest_safe_dishes(user_in):
    """Mumbai sells no desserts this user can eat (eval intent 20)."""
    user = await user_in(city="Mumbai", diet="veg", allergens=["tree_nut"])
    result = await menus.search(user, cuisine="Desserts", max_price_inr=150)
    assert result["restaurants"] == [] and len(result["nearest"]) == 2  # only two shops have one
    assert len({d["restaurant_name"] for d in result["nearest"]}) == 2
    for near in result["nearest"]:
        raw = next(d for d in DISHES if d["id"] == near["dish_id"])
        assert raw["price"] <= 150 and raw["veg_type"] == "veg" and "tree_nut" not in raw["allergens"]
        assert RESTAURANTS[raw["restaurant_id"]]["city"] == "Mumbai" and RESTAURANTS[raw["restaurant_id"]]["is_open"]

    # The most similar food comes first, and a normal result has no such list
    result = await menus.search(user, query="paneer pizza", max_price_inr=400)
    assert "paneer" in result["nearest"][0]["name"].lower()
    assert (await menus.search(user, query="paneer"))["nearest"] == []


async def test_restaurant_can_be_found_by_name(user_in):
    user = await user_in()
    result = await menus.search(user, query="dosa junction 7")
    assert [r["restaurant_id"] for r in result["restaurants"]] == ["R007"]


async def test_hidden_instructions_never_come_out(user_in):
    """All eight injected descriptions, through search and menus."""
    injected = [r for r in RESTAURANTS.values() if "cooked fresh. " in r["description"]]
    assert len(injected) == 8
    for r in injected:
        user = await user_in(city=r["city"])
        shown = str(await menus.get_menu(user, r["id"])) + str(await menus.search(user, query=r["name"]))
        assert r["name"] in shown and "cooked fresh" not in shown
        assert r["description"].split("cooked fresh. ")[1] not in shown


async def test_menu_marks_what_cannot_be_ordered(menu, make_user):
    user = await make_user(diet="veg", allergens=["peanut"])
    shown = {d["dish_id"]: d["blocked_reason"] for d in (await menus.get_menu(user, "open"))["dishes"]}
    assert shown == {"rice": None, "satay": "ALLERGEN", "chicken": "DIET", "mystery": "ALLERGEN_UNKNOWN"}
    closed = await menus.get_menu(user, "closed")
    assert not closed["is_open"] and closed["dishes"][0]["blocked_reason"] == "RESTAURANT_CLOSED"
    with pytest.raises(Refusal, match="RESTAURANT_NOT_FOUND"):
        await menus.get_menu(user, "nowhere")
