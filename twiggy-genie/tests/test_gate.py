"""The yes gate, and whole chat turns with a scripted model instead of a real one."""

import asyncio
import json

import httpx
import pytest
from openai import APIStatusError

from app import db, seed
from app.agent import agent
from app.agent.agent import Reply, is_clear_yes, may_place, visible


@pytest.mark.parametrize(
    "text",
    ["yes", "Yes!", "YES please", "haan", "haan kar do", "ji haan", "order it", "ok, go ahead",
     "Yes. Place the order", "kar do", "sure, thanks"],
)  # fmt: skip
def test_clear_yes(text):
    assert is_clear_yes(text)


@pytest.mark.parametrize(
    "text",
    ["yes but make it two", "Yes, but make it two", "yes?", "haan but", "haan do", "yes 2", "yes and add raita",
     "mat karo", "no", "nahi", "yes no", "don't order it", "do not place the order", "thanks", "looks good",
     "not yes", "yes if it is vegan", "", "👍", "yesterday", "order"],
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

        async def chat(text="", *replies, confirm=None):
            script[:] = replies
            body = {"confirm": confirm} if confirm else {"message": text}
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
    assert "ask_user" not in genie.seen[-1][1] and "Do not ask another" in genie.seen[-1][0][0]["content"]
    await genie("something else", Reply(text="Sure."))
    assert "ask_user" not in genie.seen[-2][1] and "ask_user" in genie.seen[-1][1]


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


@pytest.mark.parametrize("status, words", [(400, "could not answer"), (401, "could not answer"), (429, "busy"), (503, "busy")])
async def test_only_a_busy_model_is_called_busy(genie, status, words):
    answer = httpx.Response(status, request=httpx.Request("POST", "http://model"))
    events = await genie("hi", APIStatusError("secret detail", response=answer, body=None))
    assert words in str(events) and "secret" not in str(events)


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
