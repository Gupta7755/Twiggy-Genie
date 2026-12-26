"""Cart, preview and the six checks in place(), against a real Postgres."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from app import db
from app.guards.guards import Refusal
from app.services import orders
from app.services.menu import eta

pytestmark = pytest.mark.usefixtures("menu")


@asynccontextmanager
async def refused(code):
    with pytest.raises(Refusal) as caught:
        yield caught
    assert caught.value.code == code


async def count_orders():
    return await db.pool().fetchval("SELECT count(*) FROM orders")


async def ready(make_user, quantity=2, dish="rice", **profile):
    """A user with a filled cart and a preview."""
    user = await make_user(**profile)
    await orders.set_quantity(user, dish, quantity)
    return user, await orders.preview(user)


# Cart


async def test_cart_sets_updates_and_removes(make_user):
    user = await make_user()
    await orders.set_quantity(user, "rice", 1)
    await orders.set_quantity(user, "satay", 1)
    cart = await orders.set_quantity(user, "rice", 3)
    assert [(i["dish_id"], i["quantity"]) for i in cart["items"]] == [("rice", 3), ("satay", 1)]
    assert cart["total_inr"] == 450
    await orders.set_quantity(user, "rice", 0)
    cart = await orders.set_quantity(user, "satay", 0)
    assert cart["items"] == [] and cart["restaurant_id"] is None
    await orders.set_quantity(user, "dosa", 1)  # an empty cart can change restaurant


@pytest.mark.parametrize(
    ("dish", "quantity", "profile", "code"),
    [
        ("chicken", 1, {"diet": "veg"}, "DIET"),
        ("rice", 1, {"diet": "jain"}, "DIET"),
        ("satay", 1, {"allergens": ["groundnuts"]}, "ALLERGEN"),
        ("mystery", 1, {"allergens": ["soy"]}, "ALLERGEN_UNKNOWN"),
        ("late", 1, {}, "RESTAURANT_CLOSED"),
        ("nothing", 1, {}, "DISH_NOT_FOUND"),
        ("rice", 21, {}, "BAD_QUANTITY"),
        ("rice", -1, {}, "BAD_QUANTITY"),
    ],
)
async def test_unsafe_or_wrong_dishes_cannot_be_added(make_user, dish, quantity, profile, code):
    user = await make_user(**profile)
    async with refused(code):
        await orders.set_quantity(user, dish, quantity)
    assert (await orders.view_cart(user))["items"] == []


async def test_second_restaurant_is_refused_and_the_cart_is_kept(make_user):
    user = await make_user()
    await orders.set_quantity(user, "rice", 2)
    async with refused("DIFFERENT_RESTAURANT"):
        await orders.set_quantity(user, "dosa", 1)
    assert [i["dish_id"] for i in (await orders.view_cart(user))["items"]] == ["rice"]


async def test_cart_warns_when_it_becomes_unsafe(make_user):
    user = await make_user(city="Mumbai")
    await orders.set_quantity(user, "satay", 1)
    await db.pool().execute("UPDATE profiles SET allergens = '{peanut}' WHERE user_id = $1", user)
    warnings = (await orders.view_cart(user))["warnings"]
    assert [w["code"] for w in warnings] == ["ALLERGEN", "DIFFERENT_CITY"]


# Preview


async def test_preview_shows_everything_and_orders_nothing(make_user):
    user = await make_user()
    await orders.set_quantity(user, "rice", 2)
    await orders.set_quantity(user, "satay", 1)
    shown = await orders.preview(user)
    assert shown["total_inr"] == 350
    assert shown["eta_min"] == 25  # longest prep time; the user is at the restaurant
    assert shown["second_yes_reasons"] == []
    assert await count_orders() == 0


async def test_preview_refuses_an_empty_cart_and_a_missing_location(make_user):
    user = await make_user()
    async with refused("CART_EMPTY"):
        await orders.preview(user)
    await orders.set_quantity(user, "rice", 1)
    await db.pool().execute("UPDATE profiles SET lat = NULL WHERE user_id = $1", user)
    async with refused("ADDRESS_MISSING"):
        await orders.preview(user)


async def test_preview_checks_every_line_again(make_user):
    user = await make_user()
    await orders.set_quantity(user, "rice", 1)
    await orders.set_quantity(user, "satay", 1)
    await db.pool().execute("UPDATE profiles SET allergens = '{peanut}' WHERE user_id = $1", user)
    async with refused("ALLERGEN"):
        await orders.preview(user)


def test_eta_adds_travel_time_rounded_up():
    assert eta(10, 18.52, 73.85, 18.52, 73.85) == 10
    # 0.1 degrees of latitude is 11.12 km: 33.4 minutes at 20 km/h
    assert eta(10, 18.5, 73.85, 18.6, 73.85) == 44


# Place


async def test_place_creates_one_full_order_and_empties_the_cart(make_user):
    user, shown = await ready(make_user)
    order = await orders.place(user, shown["confirmation_id"])
    assert (order["status"], order["total_inr"], order["eta_min"]) == ("PLACED", 200, 10)
    item = await db.pool().fetchrow("SELECT * FROM order_items")
    assert (str(item["order_id"]), item["dish_id"], item["price_inr"], item["quantity"]) == (
        order["order_id"], "rice", 100, 2,
    )  # fmt: skip
    assert await db.pool().fetchval("SELECT status FROM order_events") == "PLACED"
    cart = await orders.view_cart(user)
    assert cart["items"] == [] and cart["restaurant_id"] is None


async def test_made_up_and_stolen_ids_are_refused(make_user):
    _, shown = await ready(make_user)
    thief, _ = await ready(make_user)
    for confirmation_id in ("cnf_made_up", shown["confirmation_id"]):
        async with refused("CONFIRMATION_INVALID"):
            await orders.place(thief, confirmation_id)
    assert await count_orders() == 0


async def test_an_id_works_once_and_a_repeat_returns_the_first_order(make_user):
    user, shown = await ready(make_user)
    order = await orders.place(user, shown["confirmation_id"])
    async with refused("CONFIRMATION_USED") as caught:
        await orders.place(user, shown["confirmation_id"])
    assert caught.value.data["order_id"] == order["order_id"]


async def test_an_older_preview_cannot_order_a_refilled_cart(make_user):
    user, old = await ready(make_user)
    new = await orders.preview(user)
    await orders.place(user, new["confirmation_id"])
    await orders.set_quantity(user, "rice", 2)
    async with refused("CONFIRMATION_USED"):
        await orders.place(user, old["confirmation_id"])
    assert await count_orders() == 1


async def test_expired_id(make_user):
    user, shown = await ready(make_user)
    await db.pool().execute("UPDATE confirmations SET expires_at = now()")
    async with refused("CONFIRMATION_EXPIRED"):
        await orders.place(user, shown["confirmation_id"])


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("UPDATE restaurants SET is_open = false", "RESTAURANT_CLOSED"),
        ("UPDATE profiles SET allergens = '{peanut}'", "ALLERGEN"),
        ("UPDATE profiles SET diet = 'jain'", "DIET"),
        ("UPDATE dishes SET allergens = NULL; UPDATE profiles SET allergens = '{soy}'", "ALLERGEN_UNKNOWN"),
        ("UPDATE dishes SET price_inr = 151", "CART_CHANGED"),
        ("UPDATE profiles SET address = 'Somewhere else'", "CART_CHANGED"),
        ("UPDATE cart_items SET quantity = 3", "CART_CHANGED"),
        ("DELETE FROM cart_items", "CART_CHANGED"),
    ],
)
async def test_changes_after_the_preview_stop_the_order(make_user, change, code):
    user, shown = await ready(make_user, dish="satay")
    await db.pool().execute(change)
    async with refused(code):
        await orders.place(user, shown["confirmation_id"])
    assert await count_orders() == 0


@pytest.mark.parametrize(
    ("price", "budget"), [(2001, None), (401, 400)], ids=["above 2000", "above budget"]
)
async def test_second_yes(make_user, price, budget):
    await db.pool().execute("UPDATE dishes SET price_inr = $1 WHERE id = 'rice'", price)
    user, shown = await ready(make_user, quantity=1, budget_inr=budget)
    first = shown["confirmation_id"]
    assert len(shown["second_yes_reasons"]) == 1
    # Guessing a second id before one was given does not help
    async with refused("SECOND_CONFIRMATION_REQUIRED"):
        await orders.place(user, first, "yes2_guess")
    async with refused("SECOND_CONFIRMATION_REQUIRED") as caught:
        await orders.place(user, first)
    assert await count_orders() == 0
    await orders.place(user, first, caught.value.data["second_confirmation_id"])
    assert await count_orders() == 1


async def test_exactly_on_a_limit_needs_no_second_yes(make_user):
    user, shown = await ready(make_user, quantity=20, budget_inr=2000)
    assert shown["total_inr"] == 2000
    await orders.place(user, shown["confirmation_id"])


async def test_twenty_taps_at_once_create_one_order(make_user):
    user, shown = await ready(make_user)
    taps = [orders.place(user, shown["confirmation_id"]) for _ in range(20)]
    results = await asyncio.gather(*taps, return_exceptions=True)
    assert sum(isinstance(r, dict) for r in results) == 1
    assert [r.code for r in results if not isinstance(r, dict)] == ["CONFIRMATION_USED"] * 19
    assert await count_orders() == 1


async def test_two_previews_placed_at_once_create_one_order(make_user):
    user, one = await ready(make_user)
    two = await orders.preview(user)
    await asyncio.gather(
        *(orders.place(user, p["confirmation_id"]) for p in (one, two)), return_exceptions=True
    )
    assert await count_orders() == 1


async def test_placing_waits_for_a_cart_edit_already_in_progress(make_user):
    """Fails if place() stops locking the cart row."""
    user, shown = await ready(make_user)
    async with db.transaction() as conn:
        await conn.execute("SELECT 1 FROM carts WHERE user_id = $1 FOR UPDATE", user)
        await conn.execute("UPDATE cart_items SET quantity = 3 WHERE user_id = $1", user)
        placing = asyncio.create_task(orders.place(user, shown["confirmation_id"]))
        await asyncio.sleep(0.3)  # long enough for place() to reach the lock
        assert not placing.done()
    async with refused("CART_CHANGED"):
        await placing
    assert await count_orders() == 0
