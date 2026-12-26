"""Starts everything. Run with: uvicorn app.main:app --reload"""

import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import db
from app.api.routes import WEB, pages, router, stop_chat_turns
from app.guards.guards import Refusal
from app.mcp_server.server import create_mcp_app, mcp
from app.services.orders import run_simulator

log = logging.getLogger("twiggy")


class JsonFormatter(logging.Formatter):
    """One JSON object per log line."""

    def format(self, record: logging.LogRecord) -> str:
        line = {
            "time": self.formatTime(record),
            "level": record.levelname,
            "message": record.getMessage(),
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            line["error"] = self.formatException(record.exc_info)
        return json.dumps(line)


def set_up_logging() -> None:
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False


class RequestLog:
    """Logs each request with an id and its duration.

    Plain ASGI rather than @app.middleware, so chat streams pass straight
    through. The query string is left out because it can hold private data.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        request_id = uuid.uuid4().hex
        started = time.perf_counter()
        status = 500

        async def send_with_id(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [
                    *message.get("headers", []),
                    (b"x-request-id", request_id.encode()),
                ]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            fields = {
                "request_id": request_id,
                "method": scope["method"],
                "path": scope["path"],
                "status": status,
                "ms": round((time.perf_counter() - started) * 1000, 1),
            }
            log.info("request", extra={"fields": fields})


async def health():
    """503 only when Postgres is down; the app still works without the others."""
    databases = await db.health()
    if databases["postgres"] != "ok":
        return JSONResponse({"ok": False, "databases": databases}, status_code=503)
    counts = await db.pool().fetchrow(
        "SELECT (SELECT count(*) FROM restaurants) AS restaurants,"
        " (SELECT count(*) FROM dishes) AS dishes"
    )
    return {"ok": True, "databases": databases, **dict(counts)}


async def refused(request: Request, refusal: Refusal) -> JSONResponse:
    """A rule said no: the same code and hint the MCP tools give."""
    status = {
        "NOT_LOGGED_IN": 401, "BAD_LOGIN": 401, "EMAIL_TAKEN": 409, "CHAT_BUSY": 409,
        "RATE_LIMITED": 429, "CHAT_OFF": 503,
        "ORDER_NOT_FOUND": 404, "DISH_NOT_FOUND": 404, "RESTAURANT_NOT_FOUND": 404,
    }.get(refusal.code, 422)  # fmt: skip
    body = {"ok": False, "code": refusal.code, "hint": refusal.hint, "data": refusal.data or None}
    return JSONResponse(body, status)


def create_app() -> FastAPI:
    mcp_app = create_mcp_app()
    # Kept here because it can run only once, and tests start several apps.
    mcp_sessions = mcp.session_manager

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        set_up_logging()
        await db.connect()
        simulator = asyncio.create_task(run_simulator())
        try:
            async with mcp_sessions.run():
                yield
        finally:
            await stop_chat_turns()
            simulator.cancel()
            await asyncio.gather(simulator, return_exceptions=True)
            await db.disconnect()

    app = FastAPI(title="Twiggy Genie", lifespan=lifespan)
    app.add_middleware(RequestLog)
    app.add_exception_handler(Refusal, refused)
    app.get("/health")(health)
    app.include_router(router)
    app.include_router(pages)
    app.mount("/static", StaticFiles(directory=WEB / "static"))
    # LAST: this matches every path, so a route added below it would never run.
    app.mount("/", mcp_app)
    return app


app = create_app()
