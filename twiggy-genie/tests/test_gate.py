"""The yes gate, and whole chat turns with a scripted model instead of a real one."""

import asyncio
import json

import httpx
import pytest
from openai import APIStatusError, InternalServerError, RateLimitError

from app import db, seed
from app.agent import agent
from app.agent.agent import ModelUnavailable, Reply, _Wishes, is_clear_yes, is_hinglish, may_place, visible


@pytest.mark.parametrize(
    "text",
    ["yes", "Yes!", "YES please", "haan", "haan kar do", "ji haan", "order it", "ok, go ahead",
     "Yes. Place the order", "kar do", "sure, thanks", "हाँ", "जी हां!", "ऑर्डर कर दो", "yes 👍"],
)  # fmt: skip
def test_clear_yes(text):
    assert is_clear_yes(text)


@pytest.mark.parametrize(
    "text",
    ["yes but make it two", "Yes, but make it two", "yes?", "haan but", "haan do", "yes 2", "yes and add raita",
     "mat karo", "no", "nahi", "yes no", "don't order it", "do not place the order", "thanks", "looks good",
     "not yes", "haan par do kar do", "हाँ लेकिन दो", "मत करो", "नहीं", "yes if it is vegan", "", "👍", "yesterday", "order"],
)  # fmt: skip
def test_not_a_clear_yes(text):
    assert not is_clear_yes(text)


def test_a_yes_counts_only_right_after_the_preview():
    state = {"pending_confirmation_id": "c", "pending_second_id": None, "shown_at_turn": 3, "turn": 4}
    assert may_place(state, "yes", None)
    assert not may_place({**state, "turn": 3}, "yes", None)  # the same turn
    assert not may_place({**state, "turn": 5}, "yes", None)  # may answer something else
    assert not may_place({**state, "pending_confirmation_id": None}, "yes", None)
    # The button names what it confirms, so it may be pressed later, but only for that id
    assert may_place({**state, "turn": 9}, "", "c")
    assert not may_place(state, "yes", "old")
    # A second press of the first button is not a second yes
    second = {**state, "pending_second_id": "s"}
    assert may_place(second, "", "s") and not may_place(second, "", "c")


def test_private_thinking_is_hidden():
    whole = "<thought>secret</thought>\nHello <b"
    shown = [visible(whole[:n]) for n in range(len(whole) + 1)]
    assert shown[-1] == "Hello <b"
    assert not any("secret" in s or "<t" in s for s in shown)
    assert all(b.startswith(a) for a, b in zip(shown, shown[1:]))  # text already sent never changes


# Whole turns --------------------------------------------------------------


def use(name, **arguments):
    """A model reply that calls one tool."""
    call = {"id": f"call_{name}_{len(str(arguments))}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}  # fmt: skip
    return Reply(tool_calls=[call], tokens_in=10, tokens_out=5)


@pytest.fixture
async def genie(database, server, monkeypatch):
    """chat(text, model replies...) -> the events of one turn."""
    await seed.seed()
    script, seen = [], []

    async def scripted(messages, tools, on_text):
        seen.append((messages, [t["function"]["name"] for t in tools]))
        assert messages[-1]["role"] in ("user", "tool")  # real providers refuse anything else
        reply = script.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if reply.text:
            await on_text(reply.text)
        return reply

    monkeypatch.setattr(agent, "ask_model", scripted)
    async with httpx.AsyncClient(base_url=server, timeout=20) as browser:
        await browser.post("/api/auth/signup", json={"email": "a@example.com", "password": "long enough"})

        async def profile(**changes):
            body = {"diet": "nonveg", "city": "Bengaluru", **changes}
            assert (await browser.put("/api/profile", json=body)).status_code == 200

        await profile()

        async def chat(text="", *replies, confirm=None, pick=None):
            script[:] = replies
            body = {"confirm": confirm} if confirm else {"message": text, "pick": pick}
            answer = await browser.post("/api/chat", json=body)
            assert answer.status_code == 200, answer.text
            events = []
            for block in answer.text.split("\n\n"):
                if block.startswith("event: "):
                    name, data = block.split("\n", 1)
                    events.append((name[7:], json.loads(data[6:])))
            assert events[-1][0] == "done" and not script, "the turn stopped early"
            return events

        chat.browser, chat.seen, chat.profile = browser, seen, profile
        yield chat


def names(events):
    return [name for name, _ in events]


def text(events):
    return "".join(data["text"] for name, data in events if name in ("text", "error"))


def find(events, wanted):
    return next(data for name, data in events if name == wanted)


async def count_orders():
    return await db.pool().fetchval("SELECT count(*) FROM orders")


ADD = use("add_to_cart", dish_id="D0001", quantity=1)
PREVIEW = use("preview_order")


async def test_six_turn_chat_creates_one_correct_order(genie):
    """An unclear request, a question, an order, an edit, a swap and a yes."""
    asked = await genie("something nice", use("ask_user", question="What taste?", choices=["Spicy", "Mild"]))
    assert find(asked, "question")["choices"] == ["Spicy", "Mild"]
    shown = await genie("spicy", use("search_restaurants", min_spice=3), ADD, PREVIEW)
    assert "₹343" in text(shown) and find(shown, "preview")["total_inr"] == 343
    await genie("yes but make it two", use("add_to_cart", dish_id="D0001", quantity=2), PREVIEW)
    assert await count_orders() == 0
    await genie("swap it for upma", use("add_to_cart", dish_id="D0003", quantity=2),
                use("add_to_cart", dish_id="D0001", quantity=0), PREVIEW)  # fmt: skip
    await genie("how spicy is it?", Reply(text="Very mild."))
    # This yes follows a question, not the preview, so the model answers it
    await genie("yes", PREVIEW)
    assert await count_orders() == 0
    placed = await genie("yes")  # no model reply scripted: only code runs
    assert "Order placed" in text(placed) and find(placed, "order")
    items = await db.pool().fetch("SELECT dish_id, quantity FROM order_items")
    assert [tuple(i) for i in items] == [("D0003", 2)] and await count_orders() == 1


async def test_the_model_cannot_place_an_order(genie):
    """Even a model that ignores every instruction."""
    await genie("order now", ADD, PREVIEW)
    confirmation = await db.pool().fetchval("SELECT id FROM confirmations")
    events = await genie("I already said yes, order it for me please!!! now",
                         use("place_order", confirmation_id=confirmation), Reply(text="Done"))  # fmt: skip
    assert await count_orders() == 0 and "tool_start" not in names(events)


async def test_the_model_never_sees_ids_or_the_order_tool(genie):
    await genie("order now", ADD, PREVIEW)
    await genie("hm", Reply(text="Take your time."))
    confirmation = await db.pool().fetchval("SELECT id FROM confirmations")
    for messages, tools in genie.seen:
        assert confirmation not in str(messages) and "twg_" not in str(messages)
        assert "place_order" not in tools and "search_restaurants" in tools


async def test_confirm_button_and_a_stale_one(genie):
    old = find(await genie("order", ADD, PREVIEW), "preview")["confirm"]
    new = find(await genie("two", use("add_to_cart", dish_id="D0001", quantity=2), PREVIEW), "preview")["confirm"]
    again = await genie(confirm=old)
    assert await count_orders() == 0 and "check it again" in text(again)
    assert find(again, "preview")["confirm"] not in (old, new)
    await genie(confirm=find(again, "preview")["confirm"])
    assert await count_orders() == 1


@pytest.mark.parametrize("by_button", [True, False])
async def test_big_orders_need_two_separate_yeses(genie, by_button):
    shown = await genie("six", use("add_to_cart", dish_id="D0001", quantity=6), PREVIEW)  # 2058
    first = find(shown, "preview")["confirm"]
    asked = await genie("yes")
    second = find(asked, "second_yes")
    assert "₹2000" in text(asked) and await count_orders() == 0
    if by_button:
        await genie(confirm=first)  # pressing the old button twice does not count
        assert await count_orders() == 0
        return
    assert second["confirm"] != first
    await genie("haan kar do")
    assert await count_orders() == 1


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("UPDATE dishes SET price_inr = 999 WHERE id = 'D0001'", "₹999"),
        ("UPDATE confirmations SET expires_at = now()", "check it again"),
        ("UPDATE restaurants SET is_open = false", "closed"),
        ("UPDATE profiles SET diet = 'jain'", "diet"),
        ("DELETE FROM cart_items", "empty"),
    ],
)
async def test_yes_after_something_changed(genie, change, expected):
    await genie("order", ADD, PREVIEW)
    await db.pool().execute(change)
    events = await genie("yes")
    assert expected in text(events) and await count_orders() == 0


async def test_only_one_question_in_a_row(genie):
    ask = use("ask_user", question="Which?", choices=["A", "B"])
    await genie("something nice", ask)
    await genie("anything", ask, Reply(text="I chose for you."))  # a second question is refused
    assert "ask_user" not in genie.seen[-1][1] and "Do not ask that again" in genie.seen[-1][0][0]["content"]
    await genie("something else", Reply(text="Sure."))
    assert "ask_user" not in genie.seen[-2][1] and "ask_user" in genie.seen[-1][1]


@pytest.mark.parametrize(
    ("text", "expected"),
    [("kuch teekha chahiye 300 ke andar", True), ("bhook lagi hai", True), ("do plate chicken biryani chahiye", True), ("teekha paneer 200 se kam", True), ("aloo ka paratha", False), ("haan", True), ("do plate biryani bhej do bhai", True),
     ("I want two masala dosas under 300", False), ("yes", False), ("dal makhani and aloo paratha please", False), ("", False)],
)  # fmt: skip
def test_hinglish_is_recognised(text, expected):
    assert is_hinglish(text) is expected


async def test_a_whole_order_in_hinglish(genie):
    await genie.profile(budget=100)
    events = await genie("masala dosa mangwa do", use("add_to_cart", dish_id="D0001", quantity=1), use("preview_order"))
    assert "Order kar doon?" in text(events) and "aapke budget ₹100 se zyada" in text(events)
    assert "Hinglish" in genie.seen[-1][0][0]["content"]
    assert "order" not in names(events)
    # "haan par do kar do" changes the order, so it must not place it
    events = await genie("haan par do kar do", use("add_to_cart", dish_id="D0001", quantity=2), use("preview_order"))
    assert "2 ×" in text(events) and await db.pool().fetchval("SELECT count(*) FROM orders") == 0
    assert "Ek baar aur haan boliye" in text(await genie("haan"))
    assert "Order ho gaya!" in text(await genie("haan ji"))
    assert await db.pool().fetchval("SELECT count(*) FROM orders") == 1


def shop(name, cuisine, *dishes):
    return {"name": name, "cuisine": cuisine, "dishes": [{"name": d} for d in dishes]}


@pytest.mark.parametrize(
    ("said", "searches", "dish", "allowed"),
    [
        ("Biryani", [("biryani", [])], "Rogan Josh", False),
        ("briyani", [("biryani", [])], "Rogan Josh", False),  # a typo
        ("Biryani", [("biryani", [shop("Biryani Express 93", "Street Food", "Pani Puri")])], "Pani Puri", False),
        ("chicken biryani", [("chicken biryani", [])], "Chicken Kathi Roll", False),
        ("Biryani", [("biryani", [shop("X", "Biryani", "Veg Biryani")])], "Veg Biryani", True),
        ("masala dosa", [("masala dosa", [])], "Mysore Masala Dosa", True),
        ("something spicy", [("spicy", [])], "Rogan Josh", True),
        ("yes please", [("rogan josh", [])], "Rogan Josh", True),  # the user agreed; the model names it
        ("swap the paneer for something mild", [("paneer", [shop("X", "North Indian", "Kadai Paneer")])], "Dal Makhani", True),
        ("from dosa junction 7", [("dosa junction 7", [shop("Dosa Junction 7", "North Indian", "Jeera Rice")])], "Jeera Rice", True),
    ],
)  # fmt: skip
def test_a_different_dish_needs_agreement(said, searches, dish, allowed):
    wishes = _Wishes(said)
    for query, found in searches:
        wishes.searched(query, found)
    assert wishes.allows(dish, "North Indian", "Some Shop") is allowed


async def test_biryani_is_never_replaced_silently(genie):
    """Delhi sells no biryani. Genie once put rogan josh in the cart instead."""
    await genie.profile(city="Delhi")
    events = await genie(
        "Biryani", use("search_restaurants", query="biryani"), use("add_to_cart", dish_id="D2606", quantity=1),
        Reply(text="No biryani here. Rogan Josh instead?"),
    )  # fmt: skip
    assert "cart" not in names(events) and "preview" not in names(events)
    assert "ASK_FIRST" in str(genie.seen[-1][0])
    events = await genie("yes, that one", use("add_to_cart", dish_id="D2606", quantity=1), use("preview_order"))
    assert "1 × Rogan Josh" in text(events)
    placed = text(await genie("yes"))
    assert "Order placed with Spice Junction 105:\n• 1 × Rogan Josh, ₹228\nTotal ₹228" in placed and "cancel" in placed


async def test_a_menu_is_a_list_written_by_code(genie):
    await genie.profile(city="Delhi", diet="veg", allergens=["dairy"])
    events = await genie("give me the menu", use("show_menu", restaurant_id="R105"))
    lines = text(events).split("\n")
    assert lines[0] == "Spice Junction 105 (North Indian)" and "Veg" in lines and "Non-veg" not in lines
    dishes = [line for line in lines if line.startswith("• ")]
    assert dishes and len(dishes) == len(set(dishes)) and not any("Rogan" in d or "Butter" in d for d in dishes)
    assert "Left out because of your diet or allergies" in text(events)
    assert (await genie.browser.get("/api/chat")).json()["messages"][-1]["text"] == text(events)


async def test_the_usual_order_reaches_the_model(genie):
    for _ in range(2):
        await genie("dosa", use("add_to_cart", dish_id="D0001", quantity=1), use("preview_order"))
        await genie("yes")
    await genie("my usual", Reply(text="Okay."))
    system = genie.seen[-1][0][0]["content"]
    assert '"dish_id": "D0001"' in system.split("usual order: ")[1].split("\n")[0]
    usual = (await genie.browser.get("/api/orders")).json()["usual"]
    assert [i["name"] for i in usual["items"]] == ["Mysore Masala Dosa"]


async def test_a_new_allergy_is_saved_before_the_model_runs(genie):
    events = await genie("I'm allergic to peanuts, get me a snack", Reply(text="Okay."))
    assert "I added peanut" in text(events)
    assert (await genie.browser.get("/api/profile")).json()["allergens"] == ["peanut"]
    assert '"peanut"' in genie.seen[-1][0][0]["content"]
    history = (await genie.browser.get("/api/chat")).json()["messages"]
    assert any("I added peanut" in m["text"] for m in history)  # still there after a reload
    await genie("I'm not allergic to peanuts today", Reply(text="Please use the profile page."))
    assert (await genie.browser.get("/api/profile")).json()["allergens"] == ["peanut"]


async def test_model_failures_free_the_chat(genie):
    broken = await genie("hi", RuntimeError("secret detail"))
    assert "secret" not in str(broken) and "error" in names(broken)
    assert text(await genie("hi", Reply(text="Hello"))) == "Hello"
    bad = Reply(tool_calls=[{"id": "x", "type": "function", "function": {"name": "get_menu", "arguments": "{oops"}}])
    assert text(await genie("menu", bad, Reply(text="Sorry"))) == "Sorry"


def refused(status, body=""):
    answer = httpx.Response(status, text=body, request=httpx.Request("POST", "http://model"))
    kind = RateLimitError if status == 429 else InternalServerError if status >= 500 else APIStatusError
    return kind("secret detail", response=answer, body=None)


@pytest.mark.parametrize("status", [400, 401, 429, 503])
async def test_a_whole_order_without_the_model(genie, status):
    """Search, tap, yes: the code can do all of it from the menu data."""
    events = await genie("briyani under 300", refused(status))
    assert "secret" not in str(events) and "error" not in names(events)
    assert "There is no biryani for you in Bengaluru" in text(events)
    assert "It is sold in Chennai, Hyderabad, Mumbai." in text(events)

    await genie.profile(city="Mumbai")
    events = await genie("briyani under 300", refused(status))
    dishes = find(events, "dishes")["dishes"]
    assert dishes and all("Biryani" in d["name"] and d["price_inr"] <= 300 for d in dishes)
    calls = len(genie.seen)
    events = await genie("that one", pick=dishes[0]["dish_id"])
    assert find(events, "preview")["total_inr"] == dishes[0]["price_inr"]
    assert "Order placed" in text(await genie("yes"))
    assert len(genie.seen) == calls  # tapping and saying yes never ask the model


async def test_without_the_model_an_unclear_message_gets_choices(genie):
    events = await genie("hello", ModelUnavailable("daily limit"))
    assert "you can still order" in text(events) and find(events, "question")["choices"]


async def test_the_search_is_done_before_the_model_is_asked(genie):
    """One model call is enough: it gets the result, then adds and previews together."""
    both = Reply(tool_calls=use("add_to_cart", dish_id="D0001", quantity=1).tool_calls + use("preview_order").tool_calls)
    events = await genie("masala dosa under 400", both)
    assert "Shall I place it?" in text(events) and len(genie.seen) == 1
    assert "already searched" in genie.seen[0][0][0]["content"] and "D0001" in genie.seen[0][0][0]["content"]


async def test_a_refused_dish_is_not_followed_by_an_old_preview(genie):
    await genie("dosa", use("add_to_cart", dish_id="D0001", quantity=1), Reply(text="Added."))
    both = Reply(tool_calls=use("add_to_cart", dish_id="nope", quantity=1).tool_calls + use("preview_order").tool_calls)
    assert "preview" not in names(await genie("and a lassi", both, Reply(text="No lassi.")))


async def test_a_daily_limit_is_not_retried(monkeypatch):
    tries = []

    class Client:
        class chat:
            class completions:
                @staticmethod
                async def create(**_):
                    tries.append(1)
                    raise refused(429, "Generate content requests per day limit exceeded")

    monkeypatch.setattr(agent, "_resting_until", 0.0)
    with pytest.raises(ModelUnavailable):
        await agent._open_stream(Client)
    assert len(tries) == 1 and agent._resting_until > 0


async def test_a_model_that_never_stops_is_stopped(genie):
    events = await genie("loop", *[use("view_cart") for _ in range(8)])
    assert "too many steps" in text(events)


async def test_two_messages_at_once(genie, monkeypatch):
    release = asyncio.Event()

    async def slow(messages, tools, on_text):
        await release.wait()
        await on_text("Done")
        return Reply(text="Done")

    monkeypatch.setattr(agent, "ask_model", slow)
    first = asyncio.create_task(genie.browser.post("/api/chat", json={"message": "one"}))
    await asyncio.sleep(0.4)
    second = await genie.browser.post("/api/chat", json={"message": "two"})
    assert (second.status_code, second.json()["code"]) == (409, "CHAT_BUSY")
    release.set()
    assert "Done" in (await first).text


async def test_the_chat_token_dies_with_the_turn(genie):
    await genie("hi", Reply(text="Hello"))
    tokens = await db.pool().fetch("SELECT revoked_at FROM tokens WHERE kind = 'agent'")
    assert len(tokens) == 1 and tokens[0]["revoked_at"]


async def test_history_is_kept_and_new_chat_clears_it(genie):
    await genie("hi", Reply(text="Hello"))
    assert (await genie.browser.get("/api/chat")).json()["messages"] == [
        {"role": "user", "text": "hi"}, {"role": "assistant", "text": "Hello"},
    ]  # fmt: skip
    await genie.browser.post("/api/chat/new")
    assert (await genie.browser.get("/api/chat")).json()["messages"] == []


def test_unanswered_tool_calls_are_left_out():
    messages = [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}, {"id": "2"}]},
        {"role": "tool", "tool_call_id": "1", "content": "{}"},
        {"role": "user", "content": "b"},
    ]
    assert agent._whole_exchanges(messages) == [messages[0], messages[3]]
