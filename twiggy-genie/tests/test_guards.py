"""Every safety rule, without a database or a model."""

import json

import pytest

from app.config import DATA_DIR
from app.guards.guards import clean_text, dish_problem, normalise_allergens, second_yes_reasons


def code(food_type="veg", is_jain=False, contains=(), diet="nonveg", avoid=()):
    """The refusal code for this dish and person, or None when it is allowed."""
    dish = {
        "food_type": food_type,
        "is_jain": is_jain,
        "allergens": None if contains is None else list(contains),
    }
    problem = dish_problem(dish, {"diet": diet, "allergens": list(avoid)})
    return problem and problem.code


@pytest.mark.parametrize(
    ("diet", "allowed"),
    [
        ("veg", {"veg", "jain veg"}),
        ("jain", {"jain veg"}),
        ("eggetarian", {"veg", "jain veg", "egg"}),
        ("nonveg", {"veg", "jain veg", "egg", "nonveg"}),
        ("something new", set()),
    ],
)
def test_diet(diet, allowed):
    for dish in ("veg", "jain veg", "egg", "nonveg"):
        result = code(dish.split()[-1], is_jain=dish == "jain veg", diet=diet)
        assert result == (None if dish in allowed else "DIET"), dish


def test_jain_label_does_not_excuse_a_dish_that_is_not_veg():
    assert code("egg", is_jain=True, diet="jain") == "DIET"


def test_chicken_and_egg_dish_is_not_eggetarian():
    assert code("nonveg", contains=["egg"], diet="eggetarian") == "DIET"


@pytest.mark.parametrize(
    ("contains", "avoid", "expected"),
    [
        (["peanut"], ["peanut"], "ALLERGEN"),
        (["peanut"], ["Groundnuts"], "ALLERGEN"),
        (["groundnut"], ["peanut"], "ALLERGEN"),
        (["dairy", "soy"], ["gluten", "soy"], "ALLERGEN"),
        (["dairy"], ["peanut"], None),
        ([], ["peanut"], None),
        # "Nuts" means both kinds
        (["peanut"], ["nuts"], "ALLERGEN"),
        (["tree_nut"], ["nuts"], "ALLERGEN"),
        # Missing or strange data is not safe
        (None, ["peanut"], "ALLERGEN_UNKNOWN"),
        (["mystery"], ["peanut"], "ALLERGEN_UNKNOWN"),
        (None, [], None),
        # The dataset never labels fish, so "no labels" proves nothing
        ([], ["fish"], "ALLERGEN_UNKNOWN"),
        (["shellfish"], ["seafood"], "ALLERGEN"),
        ([], ["seafood"], "ALLERGEN_UNKNOWN"),
    ],
)
def test_allergens(contains, avoid, expected):
    assert code(contains=contains, avoid=avoid) == expected


def test_refusals_say_what_to_do_next():
    problem = dish_problem(
        {"food_type": "veg", "is_jain": False, "allergens": ["peanut"]},
        {"diet": "veg", "allergens": ["peanut"]},
    )
    assert "peanut" in problem.hint and "Offer a different dish" in problem.hint


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("Groundnuts", {"peanut"}),
        ("moongphali", {"peanut"}),
        ("milk", {"dairy"}),
        ("Wheat", {"gluten"}),
        ("Tree Nuts", {"tree_nut"}),
        ("tree-nut", {"tree_nut"}),
        ("Cashews", {"tree_nut"}),
        (" Prawns ", {"shellfish"}),
        ("nuts", {"peanut", "tree_nut"}),
        ("sesame", {"sesame"}),
        ("  ", set()),
    ],
)
def test_allergen_spellings(written, expected):
    assert normalise_allergens([written]) == expected


@pytest.mark.parametrize(
    ("total", "budget", "count"),
    [(2000, None, 0), (2001, None, 1), (400, 400, 0), (401, 400, 1), (2001, 400, 2), (2001, 5000, 1)],
)
def test_second_yes(total, budget, count):
    assert len(second_yes_reasons(total, budget, limit_inr=2000)) == count


def test_names_lose_markup_control_characters_and_extra_length():
    assert clean_text("<b>Dal</b>\n\x00 Makhani\u202e") == "Dal Makhani"
    assert clean_text("Veg Thali (Coastal)") == "Veg Thali (Coastal)"
    assert len(clean_text("x" * 500)) == 80


def test_whole_dataset_against_every_sample_profile():
    """Compares the guard with the raw file labels for all 3,000 dishes."""
    dishes = json.loads((DATA_DIR / "dishes.json").read_text(encoding="utf-8"))
    intents = json.loads((DATA_DIR / "intents.json").read_text(encoding="utf-8"))
    profiles = {(i["profile"]["diet"], *i["profile"]["allergens"]) for i in intents}
    assert len(profiles) > 5
    for diet, *avoid in profiles:
        for d in dishes:
            safe = not set(avoid) & set(d["allergens"])
            if diet == "veg":
                safe = safe and d["veg_type"] == "veg"
            elif diet == "jain":
                safe = safe and d["veg_type"] == "veg" and d["jain_friendly"]
            result = code(d["veg_type"], d["jain_friendly"], d["allergens"], diet, avoid)
            assert (result is None) == safe, (diet, avoid, d["id"])
