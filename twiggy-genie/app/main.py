"""Starts everything. Run with: uvicorn app.main:app --reload"""

import json
import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app import db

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    set_up_logging()
    await db.connect()
    try:
        # Later stages start mcp.session_manager.run() and the order simulator here.
        yield
    finally:
        await db.disconnect()


app = FastAPI(title="Twiggy Genie", lifespan=lifespan)
app.add_middleware(RequestLog)


@app.get("/health")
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


# Mount the MCP app at "/" here, LAST. It matches every path, so any route
# added below it would never run.
