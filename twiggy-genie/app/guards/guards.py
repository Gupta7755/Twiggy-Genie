"""Every safety rule. Plain functions: no database, no model, no settings.

Search, add to cart, preview and place all call these, so a rule holds for
Genie, Cursor and any other client. When something is unknown, refuse.
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping


class Refusal(Exception):
    """A request the rules do not allow.

    code: for programs, such as "ALLERGEN"
    hint: what to do next, for the assistant or the user
    data: extra values the caller needs, such as a second confirmation id
    """

    def __init__(self, code: str, hint: str, **data):
        super().__init__(f"{code}: {hint}")
        self.code = code
        self.hint = hint
        self.data = data


# Allergens ----------------------------------------------------------------

# Every allergen the dataset labels. It has no label for fish, sesame and so
# on, so its dishes are never proven safe for an allergy outside this set.
ALLERGENS = frozenset({"dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut"})

# Other words for them, in English and Hinglish. A plural "s" is handled in code.
_WORDS = {
    "peanut": "groundnut mungfali moongfali mungphali moongphali singdana",
    "tree_nut": "cashew cashew_nut kaju almond badam walnut akhrot pistachio pista hazelnut pecan",
    "dairy": "milk doodh lactose butter ghee cheese paneer curd dahi cream",
    "gluten": "wheat atta maida suji rava semolina barley rye",
    "egg": "anda",
    "soy": "soya soybean soyabean tofu",
    "shellfish": "prawn shrimp jhinga crab lobster crustacean",
}
_MEANING = {word: {allergen} for allergen, words in _WORDS.items() for word in words.split()}
_MEANING |= {allergen: {allergen} for allergen in ALLERGENS}
# Words that cover more than one allergen must block all of them.
_MEANING |= {"nut": {"peanut", "tree_nut"}, "seafood": {"shellfish", "fish"}}


def normalise_allergens(names: Iterable[str]) -> set[str]:
    """One spelling per allergen: ["Groundnuts", "milk"] -> {"peanut", "dairy"}.

    Unknown names are kept, not dropped, so dish_problem() can refuse them.
    """
    result = set()
    for name in names:
        key = re.sub(r"[\s_-]+", "_", name.strip().lower())
        if key:
            result |= _MEANING.get(key) or _MEANING.get(key.removesuffix("s")) or {key}
    return result



# Allergies people have that the dataset does not label.
_UNLABELLED = {"fish", "sesame", "til", "mustard", "sarson", "coconut", "mushroom", "celery"}
_NOT = re.compile(r"\b(not|no|never|nahi|nahin|isn'?t|aren'?t|longer)\W+(\w+\W+){0,2}$")


def allergies_in(text: str) -> set[str]:
    """Allergies the user states in a chat message, such as "I'm allergic to nuts and milk".

    Only words we recognise count, so "allergic to waiting" adds nothing.
    """
    text = text.lower().replace("\u2019", "'")
    found: set[str] = set()

    def known(phrase: str) -> set[str]:
        names = normalise_allergens([phrase])
        return names if names <= ALLERGENS | _UNLABELLED | {"fish"} else set()

    for match in re.finditer(r"\ballergic to\s+", text):
        if _NOT.search(text[: match.start()]):
            continue
        for piece in re.split(r",|&|/|\band\b|\bor\b", re.split(r"[.;!?\n]", text[match.end() :])[0]):
            words = re.sub(r"^\s*(any|all|the)\b", "", piece).split()
            names = known(" ".join(words[:2])) or known(words[0]) if words else set()
            if words and not names:
                break  # the list of allergens has ended
            found |= names

    # "a peanut allergy", "mujhe peanut se allergy hai"
    for match in re.finditer(r"((?:[\w-]+ )?[\w-]+)(?: se)? allergy\b(?! *(nahi|nahin|free))", text):
        words = match[1].split()
        names = known(match[1]) or known(words[-1])
        if names and not _NOT.search(text[: match.start()] + words[0] + " "):
            found |= names
    return found


# Is this dish safe for this person? ---------------------------------------

_DIET_WORDS = {"vegetarian": "veg", "egg": "eggetarian", "non_veg": "nonveg", "non_vegetarian": "nonveg"}


def normalise_diet(diet: str) -> str:
    """Accept common spellings: "Vegetarian" -> "veg". Unknown words are returned as they are."""
    key = re.sub(r"[\s_-]+", "_", diet.strip().lower())
    return _DIET_WORDS.get(key, key)


_CAN_EAT = {
    "veg": {"veg"},
    "jain": {"veg"},  # and the dish must be marked Jain
    "eggetarian": {"veg", "egg"},
    "nonveg": {"veg", "egg", "nonveg"},
}


def dish_problem(dish: Mapping, profile: Mapping) -> Refusal | None:
    """Why this person must not get this dish, or None when it is safe.

    dish:    food_type, is_jain, allergens (None = unknown)
    profile: diet, allergens
    """
    diet = profile["diet"]
    if dish["food_type"] not in _CAN_EAT.get(diet, set()) or (
        diet == "jain" and not dish["is_jain"]
    ):
        return Refusal("DIET", f"This dish does not fit a {diet} diet. Offer one that does.")

    avoid = normalise_allergens(profile["allergens"])
    if not avoid:
        return None
    contains = normalise_allergens(dish["allergens"] or [])
    if found := avoid & contains:
        return Refusal(
            "ALLERGEN",
            f"This dish contains {', '.join(sorted(found))}, which the user is allergic to."
            " Offer a different dish.",
        )
    if dish["allergens"] is None or contains - ALLERGENS:
        return Refusal(
            "ALLERGEN_UNKNOWN",
            "This dish has incomplete allergen information, so it may not be safe."
            " Offer a different dish.",
        )
    if unlabelled := avoid - ALLERGENS:
        return Refusal(
            "ALLERGEN_UNKNOWN",
            f"Menus here do not label {', '.join(sorted(unlabelled))}, so no dish can be"
            " confirmed safe. Tell the user to check with the restaurant.",
        )
    return None


def order_problem(dish: Mapping, profile: Mapping) -> Refusal | None:
    """dish_problem(), plus whether the restaurant is open (dish["is_open"])."""
    if not dish["is_open"]:
        return Refusal("RESTAURANT_CLOSED", "This restaurant is closed. Choose an open one.")
    return dish_problem(dish, profile)


# Does this total need a second yes? ---------------------------------------


def second_yes_reasons(total_inr: int, budget_inr: int | None, limit_inr: int) -> list[str]:
    """Reasons to ask again before ordering. Exactly on a limit is allowed."""
    reasons = []
    if total_inr > limit_inr:
        reasons.append(f"The total ₹{total_inr} is above ₹{limit_inr}.")
    if budget_inr is not None and total_inr > budget_inr:
        reasons.append(f"The total ₹{total_inr} is above the user's budget of ₹{budget_inr}.")
    return reasons


# Dataset text -------------------------------------------------------------


def clean_text(text: str, limit: int = 80) -> str:
    """Make a name safe to show: no markup or control characters, limited length.

    This is not a defence against hidden instructions. Descriptions, which can
    hold them, are never sent to a model at all.
    """
    text = re.sub(r"<[^>]*>", " ", text)
    text = "".join(" " if unicodedata.category(c)[0] == "C" else c for c in text)
    return " ".join(text.split())[:limit].rstrip()
