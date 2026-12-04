"""Optional OAuth sign-in with Google and Microsoft (ADR 0008).

This module holds the parts of OAuth sign-in that do not depend on Flask:
reading the ``auth.oauth`` settings, checking the claims of an ID token that
Authlib has already verified (signature, issuer, audience, expiry, nonce),
and turning a verified identity into a QuizWeaver teacher.

Per ADR 0003, the only output of OAuth sign-in is a ``teacher_id`` that the
web layer puts in the session, where ``service_context()`` turns it into a
``RequestContext``. Nothing below the context knows how the teacher signed in.

Security rules (do not weaken):

- OAuth is off unless ``auth.oauth.enabled`` is true, and a provider is only
  offered when its client id and secret are both set in the environment.
- A sign-in is refused unless the provider says the email address is
  verified (``email_verified``; for Microsoft, the ``xms_edov`` optional
  claim). This applies to every sign-in, not just the first.
- An identity is found by ``(provider, sub)``, never by email. Matching an
  email to an existing username (``link_by_email``) is off by default.
- New teacher accounts are only created when ``allow_signup`` is true, and
  never take over an existing username.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime

from src.database import OAuthIdentity, User

logger = logging.getLogger(__name__)

GOOGLE_METADATA_URL = "https://accounts.google.com/.well-known/openid-configuration"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
MICROSOFT_METADATA_URL = "https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration"
MICROSOFT_ISSUER = "https://login.microsoftonline.com/{tid}/v2.0"
# Microsoft tenant aliases whose metadata issuer is a template ("{tenantid}").
MICROSOFT_MULTI_TENANT = ("common", "organizations", "consumers")
# The fixed tenant id of personal Microsoft accounts.
MICROSOFT_CONSUMER_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"

SCOPES = "openid email profile"

# password_hash of an account created by OAuth sign-in. It is not a valid
# Werkzeug hash, so check_password_hash() is always False: no password works.
OAUTH_ONLY_PASSWORD = "!oauth-only"

PROVIDER_LABELS = {"google": "Google", "microsoft": "Microsoft"}

# Default environment variable names for each provider's credentials.
DEFAULT_ENV = {
    "google": ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"),
    "microsoft": ("MICROSOFT_OAUTH_CLIENT_ID", "MICROSOFT_OAUTH_CLIENT_SECRET"),
}


class OAuthLoginError(Exception):
    """A sign-in that must be refused. ``user_message`` is safe to show."""

    def __init__(self, reason: str, user_message: str):
        super().__init__(reason)
        self.reason = reason
        self.user_message = user_message


@dataclass
class ProviderSettings:
    """One configured identity provider."""

    name: str
    client_id: str
    client_secret: str
    metadata_url: str
    tenant: str | None = None

    @property
    def label(self) -> str:
        return PROVIDER_LABELS.get(self.name, self.name.title())


@dataclass
class OAuthSettings:
    """The ``auth.oauth`` section of config.yaml, with secrets from the environment."""

    enabled: bool = False
    allow_signup: bool = False
    link_by_email: bool = False
    allowed_domains: tuple[str, ...] = ()
    redirect_base_url: str = ""
    providers: dict[str, ProviderSettings] = field(default_factory=dict)


def load_oauth_settings(config: dict | None, environ=None) -> OAuthSettings:
    """Read ``auth.oauth`` from the app config. Disabled unless explicitly enabled.

    Client ids and secrets come only from environment variables (``.env``),
    never from config.yaml. A provider missing either value is left out.
    """
    environ = os.environ if environ is None else environ
    section = ((config or {}).get("auth") or {}).get("oauth") or {}
    if section.get("enabled") is not True:
        return OAuthSettings()

    providers: dict[str, ProviderSettings] = {}
    for name, raw in (section.get("providers") or {}).items():
        if name not in DEFAULT_ENV:
            logger.warning("Ignoring unknown OAuth provider %r (supported: google, microsoft)", name)
            continue
        raw = raw or {}
        if raw.get("enabled") is False:
            continue
        id_env, secret_env = DEFAULT_ENV[name]
        id_env = raw.get("client_id_env") or id_env
        secret_env = raw.get("client_secret_env") or secret_env
        client_id = (environ.get(id_env) or "").strip()
        client_secret = (environ.get(secret_env) or "").strip()
        if not client_id or not client_secret:
            logger.warning("OAuth provider %s is configured but %s or %s is not set", name, id_env, secret_env)
            continue
        tenant = None
        if name == "google":
            metadata_url = GOOGLE_METADATA_URL
        else:
            tenant = str(raw.get("tenant") or "organizations").strip()
            metadata_url = MICROSOFT_METADATA_URL.format(tenant=tenant)
        providers[name] = ProviderSettings(name, client_id, client_secret, metadata_url, tenant)

    domains = tuple(d.strip().lower().lstrip("@") for d in (section.get("allowed_domains") or []) if d and d.strip())
    return OAuthSettings(
        enabled=bool(providers),
        allow_signup=section.get("allow_signup") is True,
        link_by_email=section.get("link_by_email") is True,
        allowed_domains=domains,
        redirect_base_url=str(section.get("redirect_base_url") or "").rstrip("/"),
        providers=providers,
    )


def claims_options(provider: ProviderSettings, metadata_issuer: str | None) -> dict:
    """Authlib claim rules for the ID token: issuer, audience, expiry and subject are required.

    Authlib checks the signature against the provider's JWKS and the nonce
    against the one saved in the session; these options make it also check
    that the token was issued by this provider, for this client, and is unexpired.
    """
    options = {
        "aud": {"essential": True, "values": [provider.client_id]},
        "exp": {"essential": True},
        "iat": {"essential": True},
        "sub": {"essential": True},
    }
    if provider.name == "google":
        options["iss"] = {"essential": True, "values": list(GOOGLE_ISSUERS)}
    elif provider.tenant in MICROSOFT_MULTI_TENANT:
        # Multi-tenant Microsoft: the issuer must name the token's own tenant,
        # and that tenant must be of the kind the alias allows.
        options["iss"] = {"essential": True, "validate": _microsoft_issuer_validator(provider.tenant)}
    elif metadata_issuer and "{" not in metadata_issuer:
        options["iss"] = {"essential": True, "values": [metadata_issuer]}
    else:
        # A single tenant whose metadata gave no usable issuer: fail closed.
        options["iss"] = {"essential": True, "validate": lambda claims, value: False}
    return options


def _microsoft_issuer_validator(tenant: str):
    def validate(claims, value) -> bool:
        tid = claims.get("tid")
        if not tid or value != MICROSOFT_ISSUER.format(tid=tid):
            return False
        if tenant == "organizations":
            return tid != MICROSOFT_CONSUMER_TENANT
        if tenant == "consumers":
            return tid == MICROSOFT_CONSUMER_TENANT
        return True  # "common"

    return validate


@dataclass
class VerifiedIdentity:
    """What sign-in needs from a validated ID token."""

    provider: str
    subject: str
    email: str
    name: str | None


def identity_from_claims(provider: ProviderSettings, claims, settings: OAuthSettings) -> VerifiedIdentity:
    """Turn validated ID token claims into an identity, refusing unverified or disallowed emails."""
    subject = str(claims.get("sub") or "").strip()
    if not subject:
        raise OAuthLoginError("missing sub", "Sign-in failed. Please try again.")

    email = str(claims.get("email") or "").strip().lower()
    if not email or "@" not in email:
        raise OAuthLoginError("missing email", "Your account did not share an email address, so sign-in was refused.")
    if not _email_is_verified(provider.name, claims):
        raise OAuthLoginError(
            "email not verified",
            "Your email address is not verified by the identity provider, so sign-in was refused.",
        )
    if settings.allowed_domains:
        domain = email.rsplit("@", 1)[1]
        if domain not in settings.allowed_domains:
            raise OAuthLoginError("domain not allowed", "Accounts from this email domain cannot sign in here.")

    name = claims.get("name")
    return VerifiedIdentity(provider.name, subject, email, str(name).strip() if name else None)


def _is_true(value) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def _email_is_verified(provider_name: str, claims) -> bool:
    """True only when the provider asserts the email is verified.

    Google sends ``email_verified``. Microsoft Entra does not verify the
    ``email`` claim of work accounts; it can send the ``xms_edov`` optional
    claim (email domain owner verified), which the app registration must
    request. Without one of these, sign-in is refused, and an explicit
    ``xms_edov: false`` always refuses.
    """
    if provider_name == "microsoft":
        if "xms_edov" in claims:
            return _is_true(claims.get("xms_edov"))
        return _is_true(claims.get("email_verified"))
    return _is_true(claims.get("email_verified"))


def resolve_teacher(session, identity: VerifiedIdentity, settings: OAuthSettings, link_user_id: int | None = None):
    """Find, link or create the teacher for a verified identity.

    Args:
        session: SQLAlchemy session.
        identity: A verified identity from ``identity_from_claims``.
        settings: OAuth settings.
        link_user_id: When a signed-in teacher is linking an account, their id.

    Returns:
        ``(user, created)``.

    Raises:
        OAuthLoginError: when the identity may not sign in.
    """
    existing = session.query(OAuthIdentity).filter_by(provider=identity.provider, subject=identity.subject).first()

    if link_user_id is not None:
        if existing and existing.user_id != link_user_id:
            raise OAuthLoginError(
                "identity linked to another teacher",
                "That account is already linked to a different QuizWeaver teacher.",
            )
        user = session.query(User).filter_by(id=link_user_id).first()
        if user is None:
            raise OAuthLoginError("linking user missing", "Sign-in failed. Please try again.")
        if existing is None:
            other = session.query(OAuthIdentity).filter_by(user_id=link_user_id, provider=identity.provider).first()
            if other is not None:
                raise OAuthLoginError(
                    "provider already linked",
                    f"A different {PROVIDER_LABELS.get(identity.provider, identity.provider)} account is already "
                    "linked. Unlink it first.",
                )
            _add_identity(session, user, identity)
        else:
            _touch(existing, identity)
        session.commit()
        return user, False

    if existing is not None:
        user = session.query(User).filter_by(id=existing.user_id).first()
        if user is None:  # the teacher was removed; the identity fails closed
            raise OAuthLoginError("identity user missing", "No QuizWeaver account is linked to that sign-in.")
        _touch(existing, identity)
        session.commit()
        return user, False

    username_owner = _user_by_username(session, identity.email)

    # link_by_email never links an admin account: admins link while signed in.
    if settings.link_by_email and username_owner is not None and (username_owner.role or "teacher") != "admin":
        if session.query(OAuthIdentity).filter_by(user_id=username_owner.id, provider=identity.provider).first():
            raise OAuthLoginError(
                "provider already linked",
                "That QuizWeaver account is linked to a different account from this provider.",
            )
        _add_identity(session, username_owner, identity)
        session.commit()
        return username_owner, False

    if settings.allow_signup:
        if username_owner is not None:
            # Never take over an existing account by creating or matching on email.
            raise OAuthLoginError(
                "username exists",
                "A QuizWeaver account with this email already exists. Sign in with your password, "
                "then link this account from Settings.",
            )
        user = User(
            username=identity.email,
            password_hash=OAUTH_ONLY_PASSWORD,  # no password sign-in for this account
            display_name=identity.name or identity.email,
            role="teacher",
        )
        session.add(user)
        session.flush()
        _add_identity(session, user, identity)
        session.commit()
        return user, True

    raise OAuthLoginError(
        "no linked account",
        "No QuizWeaver account is linked to that sign-in. Sign in with your password, then link it from Settings.",
    )


def _user_by_username(session, email: str):
    from sqlalchemy import func

    return session.query(User).filter(func.lower(User.username) == email.lower()).first()


def _add_identity(session, user, identity: VerifiedIdentity):
    session.add(
        OAuthIdentity(
            user_id=user.id,
            provider=identity.provider,
            subject=identity.subject,
            email=identity.email,
            last_login_at=datetime.utcnow(),
        )
    )


def _touch(row, identity: VerifiedIdentity):
    row.email = identity.email
    row.last_login_at = datetime.utcnow()


def list_identities(session, user_id: int):
    """The OAuth identities linked to a teacher, oldest first."""
    return session.query(OAuthIdentity).filter_by(user_id=user_id).order_by(OAuthIdentity.id).all()


def unlink_identity(session, user_id: int, provider: str) -> bool:
    """Remove a teacher's link to a provider. Returns True when something was removed.

    Raises:
        OAuthLoginError: when it is the last sign-in of an account that has no password.
    """
    row = session.query(OAuthIdentity).filter_by(user_id=user_id, provider=provider).first()
    if row is None:
        return False
    user = session.query(User).filter_by(id=user_id).first()
    passwordless = user is not None and user.password_hash == OAUTH_ONLY_PASSWORD
    if passwordless and session.query(OAuthIdentity).filter_by(user_id=user_id).count() <= 1:
        raise OAuthLoginError(
            "last sign-in of a password-less account",
            "This is the only way to sign in to this account, so it cannot be unlinked.",
        )
    session.delete(row)
    session.commit()
    return True
