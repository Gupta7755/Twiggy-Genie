"""Finds what a chat message asks for by comparing it with the menu data. No AI.

"briyani under 300" -> search for biryani, at most 300 rupees. Genie runs this
search before asking the model, so most requests need one model call, and
ordering still works when the model is unavailable.
"""

import re
from difflib import get_close_matches

from app import db
from app.services.menu import words_in

# Other words people use, and what the menus call it.
_SAME = {
    "anda": "egg", "murgh": "chicken", "murga": "chicken", "machli": "fish", "machhli": "fish",
    "jhinga": "prawn", "chawal": "rice", "meetha": "dessert", "mitha": "dessert", "mithai": "dessert",
    "sweet": "dessert", "prata": "paratha",
}  # fmt: skip
# In dish names, but they do not say which dish.
_SIZES = {"regular", "combo", "special", "large", "bowl", "veg"}
# English words that look like a misspelt dish.
_NOT_TYPOS = words_in("price place please great order spicy light lunch dinner total rating indie grill grilled friend")
# These change an order or ask about one, so the model must read them.
_NOT_A_SEARCH = re.compile(
    r"\b(swap|change|replace|remove|delete|instead|cancel|track|status|where is|usual|badal\w*|hata\w*|make it|menu)\b"
)
_AVOID = re.compile(
    r"\ballergic to [^.;!?]*|\b[\w-]+(?: se)? allergy\b|\b(?:no|not|without|except|bina) (?:any )?[\w-]+|\b[\w-]+[- ]free\b"
)
_MONEY = re.compile(
    r"(?:under|below|less than|within|upto|up to|max|<)\s*(?:₹|rs\.?|inr)?\s*(\d{2,5})(?!\s*min)"
    r"|(?:₹|rs\.?)?\s*(\d{2,5})\s*(?:rs|rupees|rupaye|₹)?\s*(?:ke andar|se kam|tak)\b"
)
_MINUTES = re.compile(r"(\d{1,3})\s*min")


async def food_words() -> set[str]:
    """Every word that names a dish or a kind of food in the menus."""
    rows = await db.pool().fetch("SELECT DISTINCT name FROM dishes UNION SELECT DISTINCT cuisine FROM restaurants")
    return set().union(*(words_in(row["name"]) for row in rows)) - _SIZES - {"food"}


def read_request(text: str, known: set[str]) -> dict | None:
    """The search this message asks for, or None when it is not clearly one."""
    text = text.lower()
    if _NOT_A_SEARCH.search(text):
        return None
    limits: dict = {}
    if money := _MONEY.search(text):
        limits["max_price_inr"] = int(money[1] or money[2])
    if minutes := _MINUTES.search(text):
        limits["max_eta_min"] = int(minutes[1])
    text = _AVOID.sub(" ", _MINUTES.sub(" ", _MONEY.sub(" ", text)))
    if re.search(r"\b(less spicy|not spicy|mild|kam (?:teekha|tikha|mirch))\b", text):
        limits["max_spice"] = 1
    elif re.search(r"\b(spicy|teekha|tikha)\b", text):
        limits["min_spice"] = 3
    if re.search(r"(?<!non )(?<!non-)\bveg(?:etarian)?\b", text):
        limits["veg_only"] = True

    foods: list[str] = []
    for word in re.findall(r"[a-z]+", text):
        for word in words_in(word):  # drops a plural "s"
            word = _SAME.get(word, word)
            if word not in known and len(word) >= 5 and word not in _NOT_TYPOS:
                word = next(iter(get_close_matches(word, known, 1, 0.75)), word)
            if word in known and word not in foods:
                foods.append(word)
    if len(foods) > 1 and re.search(r"\b(and|aur|or|ya)\b|[,&+]", text):
        return None  # may be two dishes; one search cannot find both
    if foods:
        limits["query"] = " ".join(foods)
    return limits if limits.keys() - {"veg_only"} else None


async def shop_for_menu(user_id, text: str) -> str | None:
    """The restaurant whose menu a short message asks for: named in it, in the cart, or ordered from last."""
    if not re.search(r"\bmenu\b", text.lower()) or len(text.split()) > 10:
        return None
    return await db.pool().fetchval(
        "SELECT id FROM ("
        " SELECT id, 1 AS rank, now() AS at FROM restaurants WHERE position(lower(name) IN lower($2)) > 0"
        " UNION ALL SELECT restaurant_id, 2, now() FROM carts WHERE user_id = $1 AND restaurant_id IS NOT NULL"
        " UNION ALL SELECT restaurant_id, 3, placed_at FROM orders WHERE user_id = $1"
        ") found ORDER BY rank, at DESC, length(id) DESC LIMIT 1",
        user_id, text,
    )  # fmt: skip
