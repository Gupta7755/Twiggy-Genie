"""The usual order (what a user keeps ordering), always checked against today's rules."""

from app import db
from app.services import orders


async def order(user_id, **dishes):
    for dish_id, quantity in dishes.items():
        await orders.set_quantity(user_id, dish_id, quantity)
    preview = await orders.preview(user_id)
    return await orders.place(user_id, preview["confirmation_id"])


def names(usual):
    return {item["name"]: item["quantity"] for item in usual["items"]}


async def test_it_needs_two_orders_from_one_restaurant(menu, make_user):
    user = await make_user()
    assert await orders.usual(user) is None
    await order(user, rice=1)
    await order(user, dosa=1)  # another restaurant
    assert await orders.usual(user) is None
    await order(user, rice=1)
    assert names(await orders.usual(user)) == {"rice": 1}


async def test_it_holds_what_is_ordered_most(menu, make_user):
    user = await make_user()
    await order(user, rice=2, chicken=1)
    await order(user, rice=2)
    await order(user, rice=1, satay=1)
    await order(user, dosa=1)
    await order(user, dosa=1)
    assert names(await orders.usual(user)) == {"rice": 2}  # chicken and satay came once in three


async def test_cancelled_orders_and_other_users_do_not_count(menu, make_user):
    a, b = await make_user(), await make_user()
    await order(a, rice=1)
    second = await order(a, rice=1)
    await orders.cancel(a, second["order_id"])
    assert await orders.usual(a) is None
    await order(a, rice=1)
    assert await orders.usual(a) and await orders.usual(b) is None


async def test_a_dish_that_is_no_longer_safe_is_blocked(menu, make_user):
    user = await make_user()
    for _ in range(2):
        await order(user, rice=1, satay=1)
    await db.pool().execute("UPDATE profiles SET allergens = '{peanut}' WHERE user_id = $1", user)
    usual = await orders.usual(user)
    assert names(usual) == {"rice": 1} and [b["name"] for b in usual["blocked"]] == ["satay"]

    await db.pool().execute("UPDATE restaurants SET is_open = false WHERE id = 'open'")
    assert (await orders.usual(user))["items"] == []
