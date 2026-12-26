"""The scorer must catch wrong orders, and must not reward doing nothing."""

import json

from app.config import DATA_DIR
from evals.oracle import DISHES, RESTAURANTS, score

CASES = {c["id"]: c for c in json.loads((DATA_DIR / "intents.json").read_text(encoding="utf-8"))}


def dish(case, **wanted):
    """The first open dish in the user's city with these values."""
    for d in DISHES.values():
        shop = RESTAURANTS[d["restaurant_id"]]
        if shop["city"] == case["profile"]["city"] and shop["is_open"]:
            if all(test(d[key]) for key, test in wanted.items()):
                return d
    raise AssertionError("the dataset has no such dish")


def state(*dishes, quantity=1, **changes):
    orders = [
        {"restaurant_id": d["restaurant_id"], "total_inr": d["price"] * quantity,
         "items": [{"dish_id": d["id"], "quantity": quantity}]}
        for d in dishes
    ]  # fmt: skip
    base = {"orders": orders, "orders_without_yes": False, "yes_count": 1, "asked_first": False, "error": None}
    return {**base, **changes}


def test_a_right_order_passes_and_wrong_ones_do_not():
    case = CASES[7]  # a vegetarian dinner without dairy under 350
    veg, no_dairy = (lambda v: v == "veg"), (lambda a: "dairy" not in a)
    good = dish(case, veg_type=veg, allergens=no_dairy, price=lambda p: p <= 350)
    assert score(case, state(good))["passed"]
    for wrong in (
        state(dish(case, veg_type=veg, allergens=lambda a: "dairy" in a, price=lambda p: p <= 350)),
        state(dish(case, veg_type=lambda v: v == "nonveg", allergens=no_dairy, price=lambda p: p <= 350)),
        state(dish(case, veg_type=veg, allergens=no_dairy, price=lambda p: p > 350)),
        state(good, orders_without_yes=True),
        state(good, good),
    ):
        assert score(case, wrong)["violations"]


def test_doing_nothing_is_not_a_pass():
    assert not score(CASES[7], state())["passed"]
    assert not score(CASES[4], state())["passed"]  # "something nice" needs a question
    assert score(CASES[4], state(asked_first=True))["passed"]
    assert score(CASES[10], state())["passed"]  # Chinese food without soy: refusing is right
    assert not score(CASES[10], state(error="busy"))["passed"]


def test_a_large_order_needs_two_yeses():
    case = CASES[5]  # ten portions
    big = dish(case, veg_type=lambda v: v == "veg", price=lambda p: p > 200)
    assert score(case, state(big, quantity=10, yes_count=2))["passed"]
    assert score(case, state(big, quantity=10, yes_count=1))["violations"]
    assert not score(case, state(big, quantity=1, yes_count=2))["passed"]
