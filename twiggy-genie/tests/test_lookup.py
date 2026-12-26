"""Reading a request without a model, against the real menus' words."""

import json

import pytest

from app.config import DATA_DIR
from app.services.lookup import _SIZES, read_request
from app.services.menu import words_in

DISHES = json.loads((DATA_DIR / "dishes.json").read_text(encoding="utf-8"))
SHOPS = json.loads((DATA_DIR / "restaurants.json").read_text(encoding="utf-8"))
KNOWN = set().union(*(words_in(d["name"]) for d in DISHES), *(words_in(r["cuisine"]) for r in SHOPS)) - _SIZES - {"food"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Biryani", {"query": "biryani"}),
        ("briyani", {"query": "biryani"}),
        ("chicken biryani for two", {"query": "chicken biryani"}),
        ("order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian",
         {"max_price_inr": 300, "max_eta_min": 30, "min_spice": 3, "veg_only": True}),
        ("kuch teekha mangwa do 300 ke andar", {"max_price_inr": 300, "min_spice": 3}),
        ("kuch meetha chahiye 150 se kam", {"max_price_inr": 150, "query": "dessert"}),
        ("a dessert under 150", {"max_price_inr": 150, "query": "dessert"}),
        ("chinese food, I am allergic to soy", {"query": "chinese"}),
        ("mujhe moongfali se allergy hai, dosa khana hai", {"query": "dosa"}),
        ("south indian", {"query": "south indian"}),
        ("egg fried rice please", {"query": "egg fried rice"}),
        # Not a search: the model has to read these
        ("yes but make it two", None),
        ("swap the paneer for something less spicy", None),
        ("dosa and biryani", None),
        ("my usual", None),
        ("what is the price", None),
        ("hii", None),
        ("thank you so much", None),
        ("something nice", None),
        ("I am vegetarian", None),
        ("where is my order", None),
    ],
)  # fmt: skip
def test_read_request(text, expected):
    assert read_request(text, KNOWN) == expected
