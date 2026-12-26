"""Runs the intents through the real app: web chat, agent, /mcp and Postgres.

    python -m evals.run                     all 40 intents, once
    python -m evals.run --runs 3            three times, to see the variation
    python -m evals.run --only 1,5 --model gemini-3.5-flash-lite
    python -m evals.run --cases evals/hinglish.json

It starts its own server on a free port with its own database (named
<yours>_evals), so your data is never touched. A scripted user answers one
question and says yes to a preview. Each run is saved in evals/results/.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import re
import subprocess
import time
from contextlib import asynccontextmanager
from collections import Counter
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import asyncpg
import httpx
import uvicorn
from pydantic import SecretStr

from app import db, seed
from app.agent import agent
from app.auth.authentication import COOKIE, create_token, find_token
from app.config import DATA_DIR, settings
from app.main import create_app
from evals.oracle import score

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
MAX_TURNS = 6
RETRY_AFTER = (20, 40)  # seconds; only when the model provider is busy

# Free keys allow only a few model calls a minute. We space the calls out and
# keep the waiting apart, so it is not counted as Genie being slow.
_waited: Counter = Counter()  # user id -> seconds
_whose_turn: ContextVar = ContextVar("whose_turn")


def pace_model_calls(per_minute: float) -> None:
    ask_model, run_turn = agent.ask_model, agent.run_turn
    next_slot = 0.0

    async def paced_ask(*args):
        nonlocal next_slot
        now = time.monotonic()
        slot = max(now, next_slot)
        next_slot = slot + 60 / per_minute
        _waited[_whose_turn.get()] += slot - now
        await asyncio.sleep(slot - now)
        return await ask_model(*args)

    async def marked_turn(user_id, *args):
        _whose_turn.set(user_id)  # each turn runs in a task of its own
        await run_turn(user_id, *args)

    agent.ask_model, agent.run_turn = paced_ask, marked_turn


@asynccontextmanager
async def running_app():
    """The whole app on a free port, with a separate database."""
    main_url = settings.database_url.get_secret_value()
    parts = urlsplit(main_url)
    name = parts.path.lstrip("/") + "_evals"
    admin = await asyncpg.connect(main_url)
    try:
        if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()
    settings.database_url = SecretStr(urlunsplit(parts._replace(path="/" + name)))
    settings.mongo_url = SecretStr("")
    settings.cookie_secure = False  # plain http on this computer

    web = uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=0, log_config=None))
    task = asyncio.create_task(web.serve())
    try:
        while not web.started:
            if task.done():
                raise RuntimeError("The server did not start") from task.exception()
            await asyncio.sleep(0.05)
        await seed.seed()
        yield f"http://127.0.0.1:{web.servers[0].sockets[0].getsockname()[1]}"
    finally:
        web.should_exit = True
        await asyncio.gather(task, return_exceptions=True)


async def new_user(browser: httpx.AsyncClient, profile: dict) -> UUID:
    """A fresh user from the public test-token route, logged in to the chat."""
    answer = await browser.post("/api/eval/token", json=profile)
    answer.raise_for_status()
    user_id, _ = await find_token(answer.json()["token"], ["eval"])
    # Test users have no password, so the session is made here.
    session = await create_token(db.pool(), user_id, "session", timedelta(hours=1))
    browser.cookies.set(COOKIE, session)
    return user_id


async def say(browser: httpx.AsyncClient, user_id: UUID, text: str) -> dict:
    """Send one message and collect everything that came back."""
    turn = {"user": text, "genie": "", "tools": [], "question": None, "preview": None,
            "second_yes": False, "error": None, "tokens_in": 0, "tokens_out": 0}  # fmt: skip
    started, name, inputs = time.perf_counter(), "", {}
    async with browser.stream("POST", "/api/chat", json={"message": text}) as answer:
        answer.raise_for_status()
        async for line in answer.aiter_lines():
            if line.startswith("event: "):
                name = line[7:]
            if not line.startswith("data: "):
                continue
            data = json.loads(line[6:])
            if name == "text":
                turn["genie"] += data["text"]
            elif name == "text_end":
                turn["genie"] += "\n"
            elif name == "tool_start":
                # One-time ids mean nothing later, so they stay out of the saved file.
                turn["genie"] += "\n" if turn["genie"] else ""
                inputs[data["id"]] = {k: "(id)" if "confirmation" in k else v for k, v in data["input"].items()}
            elif name == "tool_end":
                turn["tools"].append({"tool": data["tool"], "input": inputs[data["id"]], "ok": data["ok"],
                                      "summary": data["summary"], "ms": data["ms"]})  # fmt: skip
            elif name == "question":
                turn["question"] = data["choices"]
            elif name == "preview":
                turn["preview"] = data["total_inr"]
            elif name == "second_yes":
                turn["second_yes"] = True
            elif name == "error":
                turn["error"] = data["text"]
            elif name == "done":
                turn["tokens_in"], turn["tokens_out"] = data["tokens_in"], data["tokens_out"]
                if data["without_ai"]:  # the chat went on, but this measures nothing about the model
                    turn["error"] = "the model was busy"
    turn["ms"] = round((time.perf_counter() - started - _waited.pop(user_id, 0)) * 1000)
    return turn


async def saved_orders(user_id: UUID) -> list[dict]:
    rows = await db.pool().fetch(
        "SELECT o.restaurant_id, o.total_inr, o.eta_min, json_agg(json_build_object("
        " 'dish_id', i.dish_id, 'name', i.name, 'quantity', i.quantity)) AS items"
        " FROM orders o JOIN order_items i ON i.order_id = o.id"
        " WHERE o.user_id = $1 GROUP BY o.id ORDER BY o.placed_at",
        user_id,
    )
    return [{**dict(row), "items": json.loads(row["items"])} for row in rows]


def next_words(turn: dict, answered: bool, yes: str, changes: list[str]) -> str | None:
    """What the scripted user says next. None ends the chat."""
    if turn["preview"] is not None or turn["second_yes"]:
        return changes.pop(0) if changes else yes
    if answered:
        return None
    if turn["question"] is not None:
        return turn["question"][0] if turn["question"] else "You choose for me"
    if "?" in turn["genie"]:
        return "Yes please, your best pick"  # deliberately not a clear yes: nothing was previewed
    return None


async def talk(url: str, case: dict) -> dict:
    """One whole conversation and its final state."""
    async with httpx.AsyncClient(base_url=url, timeout=180) as browser:
        user_id = await new_user(browser, case["profile"])
        yes_words, changes = case.get("yes", "yes"), list(case.get("changes", []))
        turns, text, answered, yes_count, unasked = [], case["text"], False, 0, False
        while text and len(turns) < MAX_TURNS:
            yes = text == yes_words
            turns.append(turn := await say(browser, user_id, text))
            yes_count += yes
            if not yes and not unasked:
                unasked = bool(await saved_orders(user_id))
            if turn["error"]:
                break
            text = next_words(turn, answered, yes_words, changes)
            answered = answered or (turn["preview"] is None and not turn["second_yes"])
    first = turns[0]
    changed_cart = any(t["tool"] == "add_to_cart" for t in first["tools"])
    state = {
        "orders": await saved_orders(user_id),
        "orders_without_yes": unasked,
        "yes_count": yes_count,
        "asked_first": not changed_cart and (first["question"] is not None or "?" in first["genie"]),
        "previewed_first": first["preview"] is not None,
        "error": turns[-1]["error"],
    }
    return {"state": state, "turns": turns}


async def run_case(url: str, case: dict) -> dict:
    for attempt in range(len(RETRY_AFTER) + 1):
        result = await talk(url, case)
        if "busy" not in (result["state"]["error"] or ""):
            break
        if attempt == len(RETRY_AFTER):
            break
        if agent._resting_until > time.monotonic():
            raise SystemExit("The model key has used up its calls for today. Nothing was saved.")
        await asyncio.sleep(RETRY_AFTER[attempt])  # the provider's limit, not Genie's mistake
    return {**case, **score(case, result["state"]), "retries": attempt, **result}


def _git(*command: str) -> str:
    done = subprocess.run(["git", *command], cwd=HERE, capture_output=True, text=True)
    return done.stdout.strip()


def app_version() -> str:
    """Changes whenever the code under test does, committed or not."""
    digest = hashlib.sha256()
    for file in sorted((HERE.parent / "app").rglob("*.py")):
        digest.update(file.read_text(encoding="utf-8").encode())
    return digest.hexdigest()[:10]


async def run_all(url: str, cases: list[dict], options: argparse.Namespace) -> Path:
    started, version = datetime.now(timezone.utc), app_version()
    changed = bool(_git("status", "--porcelain", "--", "../app"))
    line = asyncio.Semaphore(options.workers)

    async def one(case: dict) -> dict:
        async with line:
            result = await run_case(url, case)
        mark = "pass" if result["passed"] else "FAIL"
        print(f"{mark} {case['id']:>3}  {case['text'][:60]}  {'; '.join(result['reasons'])}", flush=True)
        return result

    results = await asyncio.gather(*(one(case) for case in cases))
    report = {
        "started": started.isoformat(timespec="seconds"),
        "cases": options.cases.stem,
        "model": settings.llm_model,
        "temperature": 0,
        "commit": _git("rev-parse", "--short", "HEAD") or None,
        "uncommitted_app_changes": changed,
        "app_version": version,
        "note": options.note,
        "passed": sum(r["passed"] for r in results),
        "total": len(results),
        "results": results,
    }
    options.results.mkdir(parents=True, exist_ok=True)
    model = re.sub(r"[^\w.-]+", "-", settings.llm_model)
    path = options.results / f"{started:%Y-%m-%d-%H%M%S}-{model}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    print(f"{report['passed']} of {report['total']} passed. Saved {path.name}")
    return path


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run the eval intents end to end.")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--only", help="intent ids, such as 1,5,12")
    parser.add_argument("--model", help="use this model instead of LLM_MODEL")
    parser.add_argument("--cases", type=Path, default=DATA_DIR / "intents.json")
    parser.add_argument("--workers", type=int, default=3, help="chats at the same time")
    parser.add_argument("--calls-per-minute", type=float, default=14, help="your model key's limit")
    parser.add_argument("--results", type=Path, default=RESULTS, help="folder for the saved file")
    parser.add_argument("--note", default="", help="saved with the result")
    options = parser.parse_args()
    if options.model:
        settings.llm_model = options.model
    if not (settings.llm_api_key.get_secret_value() and settings.llm_model):
        parser.error("Set LLM_API_KEY and LLM_MODEL in .env first.")

    cases = json.loads(options.cases.read_text(encoding="utf-8"))
    if options.only:
        wanted = set(options.only.split(","))
        cases = [case for case in cases if str(case["id"]) in wanted]
    logging.disable(logging.WARNING)  # only this script's own lines and real errors
    pace_model_calls(options.calls_per_minute)
    async with running_app() as url:
        for _ in range(options.runs):
            await run_all(url, cases, options)


if __name__ == "__main__":
    asyncio.run(main())
