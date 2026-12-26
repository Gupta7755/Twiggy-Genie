"""Cart, preview, place, track, cancel, and the simulator that delivers orders.

Every function takes the user_id that came from the token, and every query
filters on it. Anything not allowed raises Refusal.

Each change runs in one transaction that first locks the user's cart row, so
two requests from the same user run one after the other.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import math
import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID

from app import db
from app.config import settings
from app.guards.guards import Refusal, order_problem, second_yes_reasons
from app.services.menu import eta, get_profile

log = logging.getLogger("twiggy.orders")


def _hash(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()


# Reading the cart ---------------------------------------------------------


async def _lock_cart(conn, user_id: UUID) -> str | None:
    """Lock this user's cart and return its restaurant id (None when empty)."""
    await conn.execute(
        "INSERT INTO carts (user_id) VALUES ($1) ON CONFLICT DO NOTHING", user_id
    )
    return await conn.fetchval(
        "SELECT restaurant_id FROM carts WHERE user_id = $1 FOR UPDATE", user_id
    )


async def _lines(conn, user_id: UUID, lock: str = ""):
    """Cart lines with today's price, labels and restaurant."""
    return await conn.fetch(
        f"""
        SELECT c.quantity, d.*, r.name AS restaurant_name, r.city, r.is_open, r.lat, r.lng
        FROM cart_items c
        JOIN dishes d ON d.id = c.dish_id
        JOIN restaurants r ON r.id = d.restaurant_id
        WHERE c.user_id = $1
        ORDER BY d.id {lock}
        """,
        user_id,
    )


def _total(lines) -> int:
    return sum(line["price_inr"] * line["quantity"] for line in lines)


def _cart(lines, profile) -> dict:
    """The cart as shown to the user or an assistant."""
    warnings = []
    for line in lines:
        if problem := order_problem(line, profile):
            warnings.append(
                {"dish_id": line["id"], "code": problem.code, "message": problem.hint}
            )
    if lines and profile["city"] and lines[0]["city"] != profile["city"]:
        warnings.append({
            "dish_id": None,
            "code": "DIFFERENT_CITY",
            "message": f"This restaurant is in {lines[0]['city']}, not {profile['city']}.",
        })  # fmt: skip
    return {
        "restaurant_id": lines[0]["restaurant_id"] if lines else None,
        "restaurant_name": lines[0]["restaurant_name"] if lines else None,
        "items": [
            {
                "dish_id": line["id"],
                "name": line["name"],
                "quantity": line["quantity"],
                "price_inr": line["price_inr"],
                "line_total_inr": line["price_inr"] * line["quantity"],
            }
            for line in lines
        ],
        "total_inr": _total(lines),
        "warnings": warnings,
    }


# Cart ---------------------------------------------------------------------


async def view_cart(user_id: UUID) -> dict:
    async with db.transaction() as conn:
        return _cart(await _lines(conn, user_id), await get_profile(conn, user_id))


async def set_quantity(user_id: UUID, dish_id: str, quantity: int) -> dict:
    """Set how many of a dish are in the cart. 0 removes it."""
    if not 0 <= quantity <= settings.max_quantity:
        raise Refusal("BAD_QUANTITY", f"Use a quantity from 0 to {settings.max_quantity}.")

    async with db.transaction() as conn:
        cart_restaurant = await _lock_cart(conn, user_id)
        profile = await get_profile(conn, user_id)

        if quantity == 0:
            await conn.execute(
                "DELETE FROM cart_items WHERE user_id = $1 AND dish_id = $2", user_id, dish_id
            )
        else:
            dish = await conn.fetchrow(
                "SELECT d.*, r.is_open FROM dishes d"
                " JOIN restaurants r ON r.id = d.restaurant_id WHERE d.id = $1",
                dish_id,
            )
            if dish is None:
                raise Refusal("DISH_NOT_FOUND", "No dish has this id. Search or open a menu first.")
            if problem := order_problem(dish, profile):
                raise problem
            if cart_restaurant not in (None, dish["restaurant_id"]):
                raise Refusal(
                    "DIFFERENT_RESTAURANT",
                    "The cart has dishes from another restaurant. Ask the user, then remove"
                    " those dishes (quantity 0) before adding this one.",
                )
            await conn.execute(
                "UPDATE carts SET restaurant_id = $2 WHERE user_id = $1",
                user_id, dish["restaurant_id"],
            )  # fmt: skip
            await conn.execute(
                "INSERT INTO cart_items (user_id, restaurant_id, dish_id, quantity)"
                " VALUES ($1, $2, $3, $4)"
                " ON CONFLICT (user_id, dish_id) DO UPDATE SET quantity = excluded.quantity",
                user_id, dish["restaurant_id"], dish_id, quantity,
            )  # fmt: skip

        lines = await _lines(conn, user_id)
        await conn.execute(
            "UPDATE carts SET updated_at = now(),"
            " restaurant_id = CASE WHEN $2 THEN NULL ELSE restaurant_id END WHERE user_id = $1",
            user_id, not lines,
        )  # fmt: skip
        return _cart(lines, profile)


# Preview ------------------------------------------------------------------


def _check_order(lines, profile) -> int:
    """Re-check every line. Returns the delivery minutes."""
    for line in lines:
        if problem := order_problem(line, profile):
            raise Refusal(problem.code, f"{line['name']}: {problem.hint}", dish_id=line["id"])
    if profile["lat"] is None or profile["lng"] is None:
        raise Refusal("ADDRESS_MISSING", "The user must add a delivery address to their profile.")
    return eta(
        max(line["prep_min"] for line in lines),
        lines[0]["lat"], lines[0]["lng"], profile["lat"], profile["lng"],
    )  # fmt: skip


def _fingerprint(lines, profile) -> str:
    """Changes when anything the user agreed to changes: dishes, prices, profile."""
    agreed = [
        [[line["id"], line["quantity"], line["price_inr"]] for line in lines],
        profile["diet"], sorted(profile["allergens"]), profile["budget_inr"],
        profile["city"], profile["address"], profile["lat"], profile["lng"],
    ]  # fmt: skip
    return _hash(json.dumps(agreed)).hex()


async def preview(user_id: UUID) -> dict:
    """What would be ordered, with the id that place() needs. Orders nothing."""
    async with db.transaction() as conn:
        await _lock_cart(conn, user_id)
        profile = await get_profile(conn, user_id)
        lines = await _lines(conn, user_id)
        if not lines:
            raise Refusal("CART_EMPTY", "Add a dish to the cart first.")
        eta_min = _check_order(lines, profile)

        cart = _cart(lines, profile)
        confirmation_id = "cnf_" + secrets.token_urlsafe(24)
        expires_at = await conn.fetchval(
            "INSERT INTO confirmations (id, user_id, cart_hash, total_inr, expires_at)"
            " VALUES ($1, $2, $3, $4, now() + make_interval(mins => $5)) RETURNING expires_at",
            confirmation_id, user_id, _fingerprint(lines, profile), cart["total_inr"],
            settings.confirmation_minutes,
        )  # fmt: skip
        return {
            **cart,
            "address": profile["address"] or profile["city"],
            "eta_min": eta_min,
            "confirmation_id": confirmation_id,
            "expires_at": expires_at,
            "second_yes_reasons": second_yes_reasons(
                cart["total_inr"], profile["budget_inr"], settings.second_yes_above_inr
            ),
        }


# Place --------------------------------------------------------------------


async def place(user_id: UUID, confirmation_id: str, second_id: str | None = None) -> dict:
    """Create the order, only if all six checks pass."""
    async with db.transaction() as conn:
        result = await _place(conn, user_id, confirmation_id, second_id)
    # Raised out here so the transaction, which saved the second id, is kept.
    if isinstance(result, Refusal):
        raise result
    return result


async def _place(conn, user_id, confirmation_id, second_id) -> dict | Refusal:
    await _lock_cart(conn, user_id)

    # 1. Does this id exist and belong to this user?
    saved = await conn.fetchrow(
        "SELECT *, expires_at <= clock_timestamp() AS expired FROM confirmations"
        " WHERE id = $1 AND user_id = $2 FOR UPDATE",
        confirmation_id, user_id,
    )  # fmt: skip
    if saved is None:
        raise Refusal("CONFIRMATION_INVALID", "Call preview_order and use the id it returns.")

    # 2. Is it still unused?
    if saved["used_at"]:
        order_id = await conn.fetchval(
            "SELECT id FROM orders WHERE confirmation_id = $1 AND user_id = $2",
            confirmation_id, user_id,
        )  # fmt: skip
        if order_id:
            raise Refusal(
                "CONFIRMATION_USED",
                "This order was already placed. Do not place it again.",
                order_id=str(order_id),
            )
        raise Refusal("CONFIRMATION_USED", "This preview is out of date. Call preview_order again.")

    # 3. Is it recent enough?
    if saved["expired"]:
        raise Refusal("CONFIRMATION_EXPIRED", "Call preview_order again and ask the user again.")

    # 4. Restaurant open, diet and allergens still safe? FOR SHARE stops the
    # profile, prices and labels changing between these checks and the order.
    profile = await get_profile(conn, user_id, "FOR SHARE")
    lines = await _lines(conn, user_id, "FOR SHARE OF d, r")
    changed = Refusal(
        "CART_CHANGED",
        "The cart, a price or the profile changed. Call preview_order again and ask the user again.",
    )
    if not lines:
        raise changed
    eta_min = _check_order(lines, profile)

    # 5. Same cart, prices and profile as the preview?
    if _fingerprint(lines, profile) != saved["cart_hash"]:
        raise changed

    # 6. Within the limits, or a second yes already given?
    total = _total(lines)
    reasons = second_yes_reasons(total, profile["budget_inr"], settings.second_yes_above_inr)
    second_ok = (
        second_id is not None
        and saved["challenge_hash"] is not None
        and hmac.compare_digest(_hash(second_id), saved["challenge_hash"])
    )
    if reasons and not second_ok:
        new_second_id = "yes2_" + secrets.token_urlsafe(24)
        await conn.execute(
            "UPDATE confirmations SET challenge_hash = $2 WHERE id = $1",
            confirmation_id, _hash(new_second_id),
        )  # fmt: skip
        return Refusal(
            "SECOND_CONFIRMATION_REQUIRED",
            " ".join(reasons) + " Tell the user this and ask again. Only after another yes, call"
            " place_order with the same confirmation_id and this second_confirmation_id.",
            second_confirmation_id=new_second_id,
            reasons=reasons,
        )

    return await _create_order(conn, user_id, confirmation_id, lines, total, eta_min)


async def _create_order(conn, user_id, confirmation_id, lines, total, eta_min) -> dict:
    order = await conn.fetchrow(
        "INSERT INTO orders (user_id, restaurant_id, confirmation_id, total_inr, eta_min)"
        " VALUES ($1, $2, $3, $4, $5) RETURNING id, status",
        user_id, lines[0]["restaurant_id"], confirmation_id, total, eta_min,
    )  # fmt: skip
    await conn.executemany(
        "INSERT INTO order_items (order_id, dish_id, name, price_inr, quantity)"
        " VALUES ($1, $2, $3, $4, $5)",
        [(order["id"], x["id"], x["name"], x["price_inr"], x["quantity"]) for x in lines],
    )
    await conn.execute(
        "INSERT INTO order_events (order_id, status) VALUES ($1, $2)", order["id"], order["status"]
    )
    # Retire every open preview, not just this one. Otherwise an older id could
    # order the same dishes again if the user refilled the cart.
    await conn.execute(
        "UPDATE confirmations SET used_at = now() WHERE user_id = $1 AND used_at IS NULL", user_id
    )
    await conn.execute("DELETE FROM cart_items WHERE user_id = $1", user_id)
    await conn.execute(
        "UPDATE carts SET restaurant_id = NULL, updated_at = now() WHERE user_id = $1", user_id
    )
    return {
        "order_id": str(order["id"]),
        "status": order["status"],
        "total_inr": total,
        "eta_min": eta_min,
    }


# Status -------------------------------------------------------------------

# The only moves allowed.
MOVES = {
    "PLACED": {"ACCEPTED", "CANCELLED"},
    "ACCEPTED": {"PREPARING", "CANCELLED"},
    "PREPARING": {"OUT_FOR_DELIVERY"},
    "OUT_FOR_DELIVERY": {"DELIVERED"},
    "DELIVERED": set(),
    "CANCELLED": set(),
}
# When the simulator makes each move, as a share of the delivery time.
SCHEDULE = [("ACCEPTED", 0.05), ("PREPARING", 0.15), ("OUT_FOR_DELIVERY", 0.6), ("DELIVERED", 1.0)]


async def _move(conn, order_id: UUID, old: str, new: str, at: datetime) -> bool:
    """Change the status only if it is still `old`, so two changes cannot both win."""
    if new not in MOVES[old]:
        raise ValueError(f"An order cannot go from {old} to {new}")
    moved = await conn.fetchval(
        "UPDATE orders SET status = $3 WHERE id = $1 AND status = $2 RETURNING true",
        order_id, old, new,
    )  # fmt: skip
    if moved:
        await conn.execute(
            "INSERT INTO order_events (order_id, status, at) VALUES ($1, $2, $3)", order_id, new, at
        )
    return bool(moved)


async def _catch_up(conn, order, now: datetime) -> str:
    """Make every move that is due and return the current status.

    Works from placed_at, so a restart loses nothing.
    """
    status = order["status"]
    for new, share in SCHEDULE:
        due = order["placed_at"] + timedelta(
            minutes=order["eta_min"] * share / settings.simulator_speed
        )
        if new in MOVES[status] and due <= now:
            if not await _move(conn, order["id"], status, new, due):
                break  # someone else changed it first
            status = new
    return status


async def simulate_once(now: datetime | None = None) -> None:
    """Move every active order to the status it should have by now."""
    now = now or datetime.now(timezone.utc)
    active = await db.pool().fetch(
        "SELECT * FROM orders WHERE status NOT IN ('DELIVERED', 'CANCELLED') ORDER BY placed_at"
    )
    for order in active:
        async with db.transaction() as conn:
            await _catch_up(conn, order, now)


async def run_simulator() -> None:
    """Runs for as long as the server does. Started in main.py."""
    while True:
        try:
            await simulate_once()
        except Exception:
            log.exception("The simulator failed and will try again")
        await asyncio.sleep(settings.simulator_seconds)


# Track and cancel ---------------------------------------------------------


async def _lock_order(conn, user_id: UUID, order_id: str):
    """This user's order. Someone else's looks exactly like one that does not exist."""
    try:
        wanted = UUID(order_id)
    except ValueError:
        wanted = None
    order = await conn.fetchrow(
        "SELECT o.*, r.name AS restaurant_name FROM orders o"
        " JOIN restaurants r ON r.id = o.restaurant_id"
        " WHERE o.id = $1 AND o.user_id = $2 FOR UPDATE OF o",
        wanted, user_id,
    )  # fmt: skip
    if order is None:
        raise Refusal("ORDER_NOT_FOUND", "This user has no order with this id.")
    return order


async def track(user_id: UUID, order_id: str) -> dict:
    now = datetime.now(timezone.utc)
    async with db.transaction() as conn:
        order = await _lock_order(conn, user_id, order_id)
        status = await _catch_up(conn, order, now)
        items = await conn.fetch(
            "SELECT dish_id, name, quantity, price_inr, price_inr * quantity AS line_total_inr"
            " FROM order_items WHERE order_id = $1 ORDER BY dish_id",
            order["id"],
        )
        history = await conn.fetch(
            "SELECT id, status, at FROM order_events WHERE order_id = $1 ORDER BY id", order["id"]
        )
    minutes_left = 0
    if MOVES[status]:
        passed = (now - order["placed_at"]).total_seconds() / 60 * settings.simulator_speed
        minutes_left = max(math.ceil(order["eta_min"] - passed), 0)
    return {
        "order_id": str(order["id"]),
        "status": status,
        "restaurant_name": order["restaurant_name"],
        "items": [dict(item) for item in items],
        "total_inr": order["total_inr"],
        "eta_min": order["eta_min"],
        "minutes_left": minutes_left,
        "can_cancel": "CANCELLED" in MOVES[status],
        "history": [dict(event) for event in history],
    }


async def recent(user_id: UUID, limit: int = 5) -> list[dict]:
    """This user's newest orders."""
    rows = await db.pool().fetch(
        "SELECT o.id::text AS order_id, o.status, o.total_inr, o.placed_at, r.name AS restaurant_name"
        " FROM orders o JOIN restaurants r ON r.id = o.restaurant_id"
        " WHERE o.user_id = $1 ORDER BY o.placed_at DESC LIMIT $2",
        user_id, limit,
    )  # fmt: skip
    return [dict(row) for row in rows]


async def usual(user_id: UUID) -> dict | None:
    """The usual order: what this user keeps ordering from their favourite restaurant.

    It needs two past orders from one restaurant in the user's city, and holds
    the dishes that were in at least half of them. Each dish is checked against
    today's menu and profile; one that no longer passes is listed as blocked.
    """
    profile = await get_profile(db.pool(), user_id)
    rows = await db.pool().fetch(
        """
        WITH mine AS (
            SELECT o.id, o.restaurant_id, o.placed_at FROM orders o
            JOIN restaurants r ON r.id = o.restaurant_id
            WHERE o.user_id = $1 AND o.status <> 'CANCELLED' AND r.city = $2
        ), favourite AS (
            SELECT restaurant_id, count(*) AS visits FROM mine GROUP BY restaurant_id
            HAVING count(*) >= 2 ORDER BY visits DESC, max(placed_at) DESC LIMIT 1
        )
        SELECT d.*, r.name AS restaurant_name, r.is_open,
               mode() WITHIN GROUP (ORDER BY i.quantity) AS quantity
        FROM favourite f
        JOIN mine USING (restaurant_id)
        JOIN order_items i ON i.order_id = mine.id
        JOIN dishes d ON d.id = i.dish_id
        JOIN restaurants r ON r.id = d.restaurant_id
        GROUP BY d.id, r.id, f.visits
        HAVING count(*) * 2 >= f.visits
        ORDER BY count(*) DESC, d.id
        """,
        user_id, profile["city"],
    )  # fmt: skip
    if not rows:
        return None
    items, blocked = [], []
    for row in rows:
        if problem := order_problem(row, profile):
            blocked.append({"name": row["name"], "reason": problem.hint})
        else:
            items.append({"dish_id": row["id"], "name": row["name"], "quantity": row["quantity"]})
    return {"restaurant_name": rows[0]["restaurant_name"], "items": items, "blocked": blocked}


async def cancel(user_id: UUID, order_id: str) -> dict:
    """Cancel, but only before the kitchen starts."""
    now = datetime.now(timezone.utc)
    async with db.transaction() as conn:
        order = await _lock_order(conn, user_id, order_id)
        status = await _catch_up(conn, order, now)
        cancelled = "CANCELLED" in MOVES[status]
        if cancelled:
            await _move(conn, order["id"], status, "CANCELLED", now)
    if not cancelled:  # raised out here so any moves made above are kept
        raise Refusal(
            "NOT_CANCELLABLE",
            f"The order is already {status}. Orders can be cancelled only before the kitchen starts.",
            status=status,
        )
    return {"order_id": str(order["id"]), "status": "CANCELLED"}
