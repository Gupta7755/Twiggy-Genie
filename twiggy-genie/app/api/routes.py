"""Every web route: pages, accounts, shop, chat, live order status, test tokens.

The shop routes call the same services as the MCP tools, so the rules are the same.
"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import AliasChoices, BaseModel, Field, field_validator

from app import db
from app.agent import agent
from app.auth.authentication import (
    create_token, current_user, end_session, rate_limit, signed_in_user, start_session,
)  # fmt: skip
from app.config import settings
from app.guards.guards import ALLERGENS, Refusal, normalise_diet
from app.services import menu, orders, users

router = APIRouter(prefix="/api")
User = Annotated[UUID, Depends(current_user)]
DIETS = ("veg", "jain", "eggetarian", "nonveg")


def visitor(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# Accounts -----------------------------------------------------------------


class Login(BaseModel):
    email: str = Field(max_length=254, pattern=r"^\s*[^@\s]+@[^@\s]+\.[^@\s]+\s*$")
    password: str = Field(min_length=1, max_length=200)


class SignUp(Login):
    password: str = Field(min_length=8, max_length=200)


async def limit_logins(request: Request, email: str) -> None:
    # An address can be faked, so the email and the total are limited as well.
    await rate_limit("login", visitor(request), settings.login_per_minute)
    await rate_limit("login-email", email.strip().lower(), settings.login_per_minute)
    await rate_limit("login", "everyone", settings.login_per_minute * 30)


@router.post("/auth/signup")
async def sign_up(body: SignUp, request: Request, response: Response) -> dict:
    await limit_logins(request, body.email)
    await start_session(response, await users.sign_up(body.email, body.password))
    return {"ok": True}


@router.post("/auth/login")
async def log_in(body: Login, request: Request, response: Response) -> dict:
    await limit_logins(request, body.email)
    await start_session(response, await users.log_in(body.email, body.password))
    return {"ok": True}


@router.post("/auth/logout")
async def log_out(request: Request, response: Response) -> dict:
    await end_session(request, response)
    return {"ok": True}


# Profile ------------------------------------------------------------------


class EvalProfile(BaseModel):
    """The same shape as "profile" in the dataset's intents.json."""

    diet: str = "nonveg"
    allergens: list[Annotated[str, Field(max_length=40)]] = Field(default=[], max_length=50)
    city: str = "Bengaluru"  # where R001 and D0001, used by the automated tests, are
    budget: int | None = Field(
        None, gt=0, le=1_000_000, validation_alias=AliasChoices("budget", "budget_inr")
    )

    @field_validator("diet")
    @classmethod
    def known_diet(cls, value: str) -> str:
        diet = normalise_diet(value)
        if diet not in DIETS:
            raise ValueError(f"Use one of: {', '.join(DIETS)}")
        return diet


class Profile(EvalProfile):
    diet: str  # the user must choose these two; there is no safe default
    city: str
    address: str | None = Field(None, max_length=200)


@router.get("/profile")
async def read_profile(user_id: User) -> dict:
    profile = await menu.get_profile(db.pool(), user_id)
    keys = ("diet", "allergens", "budget_inr", "city", "address")
    return {key: profile[key] for key in keys}


@router.put("/profile")
async def write_profile(body: Profile, user_id: User) -> dict:
    async with db.transaction() as conn:
        await users.save_profile(
            conn, user_id, body.diet, body.allergens, body.city, body.budget,
            (body.address or "").strip() or None,
        )  # fmt: skip
    return await read_profile(user_id)


async def _revoke_mcp_tokens(conn, user_id: UUID) -> None:
    await conn.execute(
        "UPDATE tokens SET revoked_at = now()"
        " WHERE user_id = $1 AND kind = 'mcp' AND revoked_at IS NULL",
        user_id,
    )


@router.post("/profile/mcp-token")
async def new_mcp_token(user_id: User) -> dict:
    """A token for Cursor or MCP Inspector. Shown once; replaces the previous one."""
    async with db.transaction() as conn:
        await _revoke_mcp_tokens(conn, user_id)
        return {"token": await create_token(conn, user_id, "mcp", None)}


@router.delete("/profile/mcp-token")
async def delete_mcp_token(user_id: User) -> dict:
    await _revoke_mcp_tokens(db.pool(), user_id)
    return {"ok": True}


# Shop ---------------------------------------------------------------------


@router.get("/restaurants")
async def restaurants(
    user_id: User,
    query: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    exclude_allergens: Annotated[list[str] | None, Query()] = None,
    max_price_inr: int | None = None,
    min_rating: float | None = None,
    max_eta_min: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    limit: int = 10,
    offset: int = 0,
) -> dict:
    return await menu.search(
        user_id, query, cuisine, veg_only, exclude_allergens, max_price_inr,
        min_rating, max_eta_min, min_spice, max_spice, limit, offset,
    )  # fmt: skip


@router.get("/restaurants/{restaurant_id}/menu")
async def restaurant_menu(restaurant_id: str, user_id: User) -> dict:
    return await menu.get_menu(user_id, restaurant_id)


@router.get("/cart")
async def cart(user_id: User) -> dict:
    return await orders.view_cart(user_id)


class Quantity(BaseModel):
    quantity: int


@router.put("/cart/items/{dish_id}")
async def set_quantity(dish_id: str, body: Quantity, user_id: User) -> dict:
    return await orders.set_quantity(user_id, dish_id, body.quantity)


@router.post("/orders/preview")
async def preview(user_id: User) -> dict:
    return await orders.preview(user_id)


class Confirmation(BaseModel):
    confirmation_id: str
    second_confirmation_id: str | None = None


@router.post("/orders")
async def place(body: Confirmation, user_id: User) -> dict:
    return await orders.place(user_id, body.confirmation_id, body.second_confirmation_id)


@router.get("/orders")
async def recent_orders(user_id: User) -> dict:
    return {"orders": await orders.recent(user_id)}


@router.get("/orders/{order_id}")
async def track(order_id: str, user_id: User) -> dict:
    return await orders.track(user_id, order_id)


@router.post("/orders/{order_id}/cancel")
async def cancel(order_id: str, user_id: User) -> dict:
    return await orders.cancel(user_id, order_id)


# Live streams (server-sent events) ----------------------------------------

STREAM_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}
HEARTBEAT = ": still here\n\n"  # keeps proxies from closing a quiet stream
HEARTBEAT_SECONDS = 15
ORDER_CHECK_SECONDS = 2


def _event(name: str, data: dict, event_id: int | None = None) -> str:
    def plain(value):
        if isinstance(value, datetime):
            return value.isoformat()
        raise TypeError(type(value).__name__)

    prefix = f"id: {event_id}\n" if event_id is not None else ""
    return f"{prefix}event: {name}\ndata: {json.dumps(data, default=plain, ensure_ascii=False)}\n\n"


@router.get("/orders/{order_id}/events")
async def order_events(
    order_id: str, user_id: User, last_event_id: Annotated[str | None, Header()] = None
) -> StreamingResponse:
    """Each status change. After a lost connection the browser sends Last-Event-ID
    and gets only what it missed."""
    first = await orders.track(user_id, order_id)  # a wrong id is refused before the stream starts
    seen = int(last_event_id) if (last_event_id or "").isdecimal() else 0

    async def stream(order: dict, seen: int) -> AsyncIterator[str]:
        quiet = 0
        while True:
            new = [change for change in order["history"] if change["id"] > seen]
            for change in new:
                seen = change["id"]
                yield _event("order_status", {**order, "status": change["status"]}, seen)
            if not orders.MOVES[order["status"]]:
                return  # delivered or cancelled
            quiet = 0 if new else quiet + ORDER_CHECK_SECONDS
            if quiet >= HEARTBEAT_SECONDS:
                quiet = 0
                yield HEARTBEAT
            await asyncio.sleep(ORDER_CHECK_SECONDS)
            order = await orders.track(user_id, order_id)

    return StreamingResponse(stream(first, seen), media_type="text/event-stream", headers=STREAM_HEADERS)


# Chat ---------------------------------------------------------------------


class ChatMessage(BaseModel):
    message: str = Field("", max_length=1000)
    confirm: str | None = Field(None, max_length=100)  # sent by the Confirm button


_turns: set[asyncio.Task] = set()  # keeps running turns alive


@router.get("/chat")
async def chat_history(user_id: User) -> dict:
    return {"messages": await agent.chat_history(user_id)}


@router.post("/chat/new")
async def new_chat(user_id: User) -> dict:
    await agent.new_conversation(user_id)
    return {"ok": True}


@router.post("/chat")
async def chat(body: ChatMessage, request: Request, user_id: User) -> StreamingResponse:
    """One message in, a stream of events out."""
    text = "Confirm order" if body.confirm else body.message.strip()
    if not text:
        raise Refusal("EMPTY_MESSAGE", "Write a message first.")
    if not (settings.llm_api_key.get_secret_value() and settings.llm_model):
        raise Refusal("CHAT_OFF", "The chat has no AI model yet. Set LLM_API_KEY and LLM_MODEL.")
    await rate_limit("chat", str(user_id), settings.chat_per_minute)
    await menu.get_profile(db.pool(), user_id)  # refuses if there is no profile
    state = await agent.start_turn(user_id, text)

    # The turn runs on its own, so closing the page cannot stop it halfway.
    events: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()

    async def emit(name: str, data: dict) -> None:
        events.put_nowait((name, data))

    port = request.scope["server"][1]  # our own port, not anything the visitor sent
    task = asyncio.create_task(agent.run_turn(user_id, state, text, body.confirm, port, emit))
    _turns.add(task)
    task.add_done_callback(_turns.discard)

    async def stream() -> AsyncIterator[str]:
        while True:
            try:
                name, data = await asyncio.wait_for(events.get(), HEARTBEAT_SECONDS)
            except TimeoutError:
                if task.done() and events.empty():
                    return
                yield HEARTBEAT
                continue
            yield _event(name, data)
            if name == "done":
                return

    return StreamingResponse(stream(), media_type="text/event-stream", headers=STREAM_HEADERS)


async def stop_chat_turns() -> None:
    """Called when the server stops."""
    for task in list(_turns):
        task.cancel()
    await asyncio.gather(*_turns, return_exceptions=True)


# Test tokens --------------------------------------------------------------


@router.post("/eval/token")
async def eval_token(profile: EvalProfile, request: Request) -> dict[str, str]:
    """Create a brand-new test user and return their MCP token. Never touches a real user."""
    await rate_limit("eval-token", visitor(request), settings.eval_tokens_per_minute)
    await rate_limit("eval-token", "everyone", settings.eval_tokens_per_minute_total)
    async with db.transaction() as conn:
        user_id = await users.create_eval_user(
            conn, profile.diet, profile.allergens, profile.city, profile.budget
        )
        token = await create_token(conn, user_id, "eval", timedelta(days=settings.eval_token_days))
    return {"token": token}


# Pages --------------------------------------------------------------------

WEB = Path(__file__).resolve().parent.parent / "web"
pages = APIRouter(include_in_schema=False)
templates = Jinja2Templates(WEB / "templates")
PAGE_HEADERS = {
    # Only our own files may run, so injected text can never become a script.
    "Content-Security-Policy": "default-src 'self'; base-uri 'none'; form-action 'self';"
    " frame-ancestors 'none'",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


def _asset(name: str) -> str:
    """A link that changes when the file does, so browsers never use an old copy."""
    return f"/static/{name}?v={hashlib.sha256((WEB / 'static' / name).read_bytes()).hexdigest()[:10]}"


templates.env.globals["asset"] = _asset


def _page(request: Request, name: str, **values) -> HTMLResponse:
    return templates.TemplateResponse(request, name, values, headers=PAGE_HEADERS)


async def _has_profile(user_id: UUID) -> bool:
    return bool(await db.pool().fetchval("SELECT 1 FROM profiles WHERE user_id = $1", user_id))


@pages.get("/")
async def chat_page(request: Request):
    user_id = await signed_in_user(request)
    if user_id is None:
        return RedirectResponse("/login", 303)
    if not await _has_profile(user_id):
        return RedirectResponse("/profile", 303)
    return _page(request, "chat.html")


@pages.get("/login")
@pages.get("/signup")
async def login_page(request: Request):
    if await signed_in_user(request):
        return RedirectResponse("/", 303)
    return _page(request, "login.html", new=request.url.path == "/signup")


@pages.get("/profile")
async def profile_page(request: Request):
    user_id = await signed_in_user(request)
    if user_id is None:
        return RedirectResponse("/login", 303)
    row = await db.pool().fetchrow("SELECT * FROM profiles WHERE user_id = $1", user_id)
    saved = set(row["allergens"]) if row else set()
    return _page(
        request, "profile.html",
        profile=row, cities=await users.cities(db.pool()), allergens=sorted(ALLERGENS), saved=saved,
        other=", ".join(sorted(saved - ALLERGENS)), mcp_url=f"{_origin()}/mcp",
    )  # fmt: skip


def _origin() -> str:
    host = settings.public_host
    return f"{'http' if host.startswith('localhost') else 'https'}://{host}"
