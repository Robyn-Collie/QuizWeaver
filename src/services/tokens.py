"""Personal access tokens for the REST API (ADR 0006).

A token is ``qw_`` followed by 43 random URL-safe characters (256 bits).
Only its SHA-256 hash is stored. A fast hash is enough here: the token is
random, not a password a person chose, so there is nothing to guess with a
dictionary, and lookup by hash keeps the check constant-time with respect to
the stored secrets.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import secrets
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy.orm import Session

from src.database import ApiToken, User
from src.services.context import RequestContext
from src.services.errors import ServiceError, invalid, not_found
from src.services.registry import READS, WRITES, service
from src.services.schema import meta

TOKEN_PREFIX = "qw_"
SCOPES = {"read": frozenset({"read"}), "write": frozenset({"read", "write"})}
LAST_USED_RESOLUTION = _dt.timedelta(minutes=1)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class TokenOut:
    """A token's details. The secret itself is never shown again after creation."""

    id: int
    name: str
    scope: str
    token_prefix: str
    created_at: _dt.datetime | None = None
    last_used_at: _dt.datetime | None = None
    revoked: bool = False


@dataclass
class CreateTokenRequest:
    """A name to recognise the token by, and what it may do."""

    name: str = field(metadata=meta("e.g. 'grading laptop'", min_length=1, max_length=100))
    scope: Literal["read", "write"] = "read"


@dataclass
class CreatedToken:
    """The new token. Copy ``token`` now: QuizWeaver keeps only its hash."""

    token: str
    details: TokenOut


@dataclass
class TokenList:
    """The caller's tokens."""

    items: list[TokenOut]


@dataclass
class RevokeTokenRequest:
    """Which token to revoke."""

    token_id: int


def _out(t: ApiToken) -> TokenOut:
    return TokenOut(
        id=t.id,
        name=t.name,
        scope=t.scope,
        token_prefix=t.token_prefix,
        created_at=t.created_at,
        last_used_at=t.last_used_at,
        revoked=t.revoked_at is not None,
    )


def _require_teacher(ctx: RequestContext) -> int:
    if ctx.teacher_id is None:
        raise invalid("API tokens belong to a teacher account. Sign in, or pass --user on the command line.")
    return ctx.teacher_id


@service(WRITES, request=CreateTokenRequest, result=CreatedToken)
def create_token(ctx: RequestContext, req: CreateTokenRequest) -> CreatedToken:
    """Create a personal access token for the caller."""
    teacher_id = _require_teacher(ctx)
    if ctx.source not in ("web", "cli"):
        # A leaked token (API) or an agent (MCP) must not be able to mint more tokens.
        raise ServiceError("forbidden", "Create tokens in Settings > API tokens or with the api-token command.")
    name = (req.name or "").strip()
    if not name:
        raise invalid("Token name is required.")
    if req.scope not in SCOPES:
        raise invalid("Scope must be 'read' or 'write'.")
    secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
    row = ApiToken(
        user_id=teacher_id,
        name=name[:100],
        token_prefix=secret[:10],
        token_hash=hash_token(secret),
        scope=req.scope,
    )
    ctx.session.add(row)
    ctx.session.commit()
    return CreatedToken(token=secret, details=_out(row))


@service(READS, result=TokenList)
def list_tokens(ctx: RequestContext) -> TokenList:
    """List the caller's tokens (never the secrets)."""
    teacher_id = _require_teacher(ctx)
    rows = ctx.session.query(ApiToken).filter_by(user_id=teacher_id).order_by(ApiToken.id).all()
    return TokenList(items=[_out(t) for t in rows])


@service(WRITES, request=RevokeTokenRequest, result=TokenOut)
def revoke_token(ctx: RequestContext, req: RevokeTokenRequest) -> TokenOut:
    """Revoke one of the caller's tokens. It stops working at once."""
    teacher_id = _require_teacher(ctx)
    row = ctx.session.query(ApiToken).filter_by(id=req.token_id, user_id=teacher_id).first()
    if row is None:
        raise not_found("Token")
    if row.revoked_at is None:
        row.revoked_at = _dt.datetime.utcnow()
        ctx.session.commit()
    return _out(row)


@dataclass
class Me:
    """The account the caller is acting as."""

    user_id: int | None
    username: str | None
    display_name: str | None
    scopes: list[str]
    source: str


@service(READS, result=Me)
def whoami(ctx: RequestContext) -> Me:
    """Show which teacher and scopes this request has."""
    user = ctx.session.get(User, ctx.teacher_id) if ctx.teacher_id is not None else None
    return Me(
        user_id=user.id if user else None,
        username=user.username if user else None,
        display_name=user.display_name if user else None,
        scopes=sorted(ctx.scopes),
        source=ctx.source,
    )


@dataclass
class TokenIdentity:
    """Who a valid token belongs to."""

    user_id: int
    username: str
    scopes: frozenset[str]
    token_id: int


def authenticate(session: Session, token: str | None) -> TokenIdentity | None:
    """Return the identity for a valid, unrevoked token, or None.

    Not a service: it runs before there is a ``RequestContext``.
    """
    if not token or not token.startswith(TOKEN_PREFIX) or len(token) > 200:
        return None
    row = session.query(ApiToken).filter_by(token_hash=hash_token(token)).first()
    if row is None or row.revoked_at is not None or row.scope not in SCOPES:
        return None
    user = session.get(User, row.user_id)
    if user is None:
        return None
    now = _dt.datetime.utcnow()
    if row.last_used_at is None or now - row.last_used_at > LAST_USED_RESOLUTION:
        # At most one write per token per minute, so read-only calls rarely write to SQLite.
        row.last_used_at = now
        session.commit()
    return TokenIdentity(user_id=user.id, username=user.username, scopes=SCOPES[row.scope], token_id=row.id)
