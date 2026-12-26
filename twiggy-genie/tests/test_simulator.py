"""Order status: the right order, the right time, and no late cancelling."""

import asyncio
from datetime import timedelta

import pytest

from app import db
from app.config import settings
from app.guards.guards import Refusal
from app.services import orders

pytestmark = pytest.mark.usefixtures("menu")
ALL = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]


@pytest.fixture
async def order(make_user):
    """A placed order that takes 20 minutes. Gives (user, order_id)."""
    user = await make_user()
    await orders.set_quantity(user, "chicken", 2)
    shown = await orders.preview(user)
    placed = await orders.place(user, shown["confirmation_id"])
    assert placed["eta_min"] == 20
    return user, placed["order_id"]


async def age(minutes):
    """Pretend every order was placed this long ago."""
    await db.pool().execute("UPDATE orders SET placed_at = now() - $1::interval", timedelta(minutes=minutes))


async def saved_status():
    return await db.pool().fetchval("SELECT status FROM orders")


@pytest.mark.parametrize(
    ("minutes", "status", "left"),
    [(0, "PLACED", 20), (1.1, "ACCEPTED", 19), (3.1, "PREPARING", 17),
     (12.1, "OUT_FOR_DELIVERY", 8), (20.1, "DELIVERED", 0)],
)  # fmt: skip
async def test_status_follows_the_clock_one_step_at_a_time(order, minutes, status, left):
    await age(minutes)
    await orders.simulate_once()
    assert await saved_status() == status
    seen = await orders.track(*order)
    assert [e["status"] for e in seen["history"]] == ALL[: ALL.index(status) + 1]
    assert (seen["status"], seen["minutes_left"]) == (status, left)
    assert seen["can_cancel"] == (status in ("PLACED", "ACCEPTED"))


async def test_tracking_is_right_even_between_simulator_checks(order):
    await age(12.1)
    assert (await orders.track(*order))["status"] == "OUT_FOR_DELIVERY"


async def test_running_twice_adds_nothing(order):
    await age(30)
    await asyncio.gather(*(orders.simulate_once() for _ in range(5)))
    assert await db.pool().fetchval("SELECT count(*) FROM order_events") == 5


async def test_speed_setting(order, monkeypatch):
    monkeypatch.setattr(settings, "simulator_speed", 10)
    await age(2.1)
    assert (await orders.track(*order))["status"] == "DELIVERED"


@pytest.mark.parametrize("minutes", [0, 1.1])
async def test_cancel_before_the_kitchen_starts(order, minutes):
    await age(minutes)
    assert (await orders.cancel(*order))["status"] == "CANCELLED"
    await age(60)
    await orders.simulate_once()  # a cancelled order must never move again
    assert await saved_status() == "CANCELLED"


@pytest.mark.parametrize("minutes", [3.1, 12.1, 20.1])
async def test_late_cancel_is_refused_even_before_the_simulator_checks(order, minutes):
    await age(minutes)
    with pytest.raises(Refusal) as caught:
        await orders.cancel(*order)
    assert caught.value.code == "NOT_CANCELLABLE"
    assert await saved_status() == caught.value.data["status"]


async def test_cancelling_twice_is_refused(order):
    await orders.cancel(*order)
    with pytest.raises(Refusal, match="NOT_CANCELLABLE"):
        await orders.cancel(*order)


async def test_illegal_moves_are_impossible(order):
    _, order_id = order
    for old, allowed in orders.MOVES.items():
        for new in set(orders.MOVES) - allowed:
            with pytest.raises(ValueError):
                await orders._move(db.pool(), order_id, old, new, None)


async def test_a_stale_simulator_cannot_undo_a_cancel(order):
    stale = await db.pool().fetchrow("SELECT * FROM orders")
    await orders.cancel(*order)
    async with db.transaction() as conn:
        await orders._catch_up(conn, stale, stale["placed_at"] + timedelta(hours=1))
    assert await saved_status() == "CANCELLED"
    assert await db.pool().fetchval("SELECT count(*) FROM order_events") == 2


async def test_other_users_and_bad_ids_look_the_same(order, make_user):
    _, order_id = order
    stranger = await make_user()
    for wanted in (order_id, "00000000-0000-0000-0000-000000000000", "not-an-id"):
        for action in (orders.track, orders.cancel):
            with pytest.raises(Refusal, match="ORDER_NOT_FOUND"):
                await action(stranger, wanted)
    assert await saved_status() == "PLACED"
