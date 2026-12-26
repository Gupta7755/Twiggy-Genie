"""Who is asking? Tokens, passwords and the web session.

A token is 32 random bytes. The user sees it once and we store only its
SHA-256, so a stolen database cannot be used to log in. (A fast hash is fine
here because nobody can guess 32 random bytes. Passwords need Argon2id.)
"""

import asyncio
import hashlib
import secrets
import time
from collections import Counter
from datetime import datetime, timedelta
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError
from fastapi import Request, Response
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken

from app import db
from app.config import settings
from app.guards.guards import Refusal

# Tokens the MCP server accepts. A web session cookie is not one of them.
MCP_KINDS = ["mcp", "eval", "agent"]


def _hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


async def create_token(conn, user_id: UUID, kind: str, lifetime: timedelta | None) -> str:
    """Save a new token and return it. This is the only time it can be read."""
    token = "twg_" + secrets.token_urlsafe(32)
    await conn.execute(
        "INSERT INTO tokens (hash, user_id, kind, expires_at)"
        " VALUES ($1, $2, $3, now() + $4::interval)",
        _hash(token), user_id, kind, lifetime,
    )  # fmt: skip
    return token


async def find_token(token: str, kinds: list[str]) -> tuple[UUID, datetime | None] | None:
    """The user and expiry of a valid token, or None."""
    row = await db.pool().fetchrow(
        "SELECT user_id, expires_at FROM tokens WHERE hash = $1 AND kind = ANY($2)"
        " AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now())",
        _hash(token), kinds,
    )  # fmt: skip
    return (row["user_id"], row["expires_at"]) if row else None


class McpTokenVerifier:
    """The MCP server calls this before any tool runs. None means 401."""

    async def verify_token(self, token: str) -> AccessToken | None:
        found = await find_token(token, MCP_KINDS)
        if found is None:
            return None
        user_id, expires_at = found
        return AccessToken(
            token=token,
            client_id=str(user_id),
            subject=str(user_id),
            scopes=[],
            expires_at=int(expires_at.timestamp()) if expires_at else None,
        )


def current_mcp_user() -> UUID:
    """The user behind the current tool call. Never taken from tool input."""
    access = get_access_token()
    if access is None:
        raise RuntimeError("A tool ran without a verified token")
    return UUID(access.client_id)


async def revoke_token(token: str) -> None:
    await db.pool().execute("UPDATE tokens SET revoked_at = now() WHERE hash = $1", _hash(token))


# Passwords ----------------------------------------------------------------

_argon2id = PasswordHasher()
# Checked when the email is unknown, so both cases take equally long.
_NOBODY = _argon2id.hash(secrets.token_urlsafe(16))


async def hash_password(password: str) -> str:
    return await asyncio.to_thread(_argon2id.hash, password)  # slow on purpose, so off the main loop


async def password_matches(saved_hash: str | None, password: str) -> bool:
    try:
        await asyncio.to_thread(_argon2id.verify, saved_hash or _NOBODY, password)
    except (Argon2Error, InvalidHashError):
        return False
    return saved_hash is not None


# Web session --------------------------------------------------------------

COOKIE = "twiggy_session"


async def start_session(response: Response, user_id: UUID) -> None:
    lifetime = timedelta(days=settings.session_days)
    response.set_cookie(
        COOKIE,
        await create_token(db.pool(), user_id, "session", lifetime),
        max_age=int(lifetime.total_seconds()),
        httponly=True,  # scripts cannot read it
        secure=settings.cookie_secure,  # sent over HTTPS only
        samesite="lax",  # not sent with another site's POST requests
    )


async def end_session(request: Request, response: Response) -> None:
    if token := request.cookies.get(COOKIE):
        await revoke_token(token)
    response.delete_cookie(COOKIE)


async def signed_in_user(request: Request) -> UUID | None:
    found = await find_token(request.cookies.get(COOKIE, ""), ["session"])
    return found[0] if found else None


async def current_user(request: Request) -> UUID:
    """For web routes: user_id = Depends(current_user)"""
    user_id = await signed_in_user(request)
    if user_id is None:
        raise Refusal("NOT_LOGGED_IN", "Log in first.")
    return user_id


# Rate limits --------------------------------------------------------------

_counts: Counter[str] = Counter()  # used only when Redis is off or down
_counts_window = 0


async def rate_limit(name: str, who: str, per_minute: int) -> None:
    """Raise RATE_LIMITED after too many calls in the current minute."""
    global _counts_window
    window = int(time.time() // 60)
    key = f"rate:{name}:{who}:{window}"
    try:
        if (redis := db.cache()) is None:
            raise ConnectionError
        async with redis.pipeline(transaction=True) as pipe:
            count, _ = await pipe.incr(key).expire(key, 120).execute()
    except Exception:  # a broken cache must not switch the limit off
        if window != _counts_window:
            _counts.clear()
            _counts_window = window
        _counts[key] += 1
        count = _counts[key]
    if count > per_minute:
        raise Refusal("RATE_LIMITED", "Too many requests. Wait a minute and try again.")
