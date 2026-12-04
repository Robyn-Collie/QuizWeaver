"""Tests for optional OAuth sign-in (ADR 0008).

The identity provider is mocked: a locally generated RSA key signs the ID
tokens, the provider metadata (with its public key set) is preloaded on the
Authlib client, and the token exchange is replaced. Nothing touches the
network and no real credentials are used.
"""

import base64
import hashlib
import os
import tempfile
import time
from urllib.parse import parse_qs, urlparse

import pytest
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey

from src.database import Base, OAuthIdentity, User, get_engine, get_session
from src.oauth_login import (
    OAuthLoginError,
    OAuthSettings,
    ProviderSettings,
    VerifiedIdentity,
    claims_options,
    identity_from_claims,
    load_oauth_settings,
    resolve_teacher,
)

CLIENT_ID = "test-client-id.apps.example"
GOOGLE_ISSUER = "https://accounts.google.com"
FAKE_ENV = {
    "GOOGLE_OAUTH_CLIENT_ID": CLIENT_ID,
    "GOOGLE_OAUTH_CLIENT_SECRET": "test-secret-not-real",
    "MICROSOFT_OAUTH_CLIENT_ID": "ms-test-client",
    "MICROSOFT_OAUTH_CLIENT_SECRET": "ms-test-secret-not-real",
}

SIGNING_KEY = RSAKey.generate_key(2048, parameters={"kid": "test-key-1"}, private=True)
OTHER_KEY = RSAKey.generate_key(2048, parameters={"kid": "test-key-1"}, private=True)


def _metadata(issuer=GOOGLE_ISSUER):
    return {
        "issuer": issuer,
        "authorization_endpoint": "https://idp.invalid/authorize",
        "token_endpoint": "https://idp.invalid/token",
        "jwks": KeySet([SIGNING_KEY]).as_dict(private=False),
        "id_token_signing_alg_values_supported": ["RS256"],
        "_loaded_at": time.time(),  # tells Authlib the metadata is already loaded
    }


def _id_token(nonce, key=SIGNING_KEY, **overrides):
    now = int(time.time())
    claims = {
        "iss": GOOGLE_ISSUER,
        "aud": CLIENT_ID,
        "sub": "google-subject-123",
        "email": "pat.teacher@school.example",
        "email_verified": True,
        "name": "Pat Teacher",
        "iat": now,
        "exp": now + 600,
        "nonce": nonce,
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode({"alg": "RS256", "kid": "test-key-1"}, claims, key)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_app(oauth_section=None, env=True, monkeypatch=None):
    db_fd, db_path = tempfile.mkstemp(suffix=".db")
    engine = get_engine(db_path)
    Base.metadata.create_all(engine)
    engine.dispose()
    if env:
        for k, v in FAKE_ENV.items():
            monkeypatch.setenv(k, v)
    else:
        for k in FAKE_ENV:
            monkeypatch.delenv(k, raising=False)

    from src.web.app import create_app

    config = {
        "paths": {"database_file": db_path},
        "llm": {"provider": "mock"},
        "generation": {"default_grade_level": "8th Grade"},
    }
    if oauth_section is not None:
        config["auth"] = {"oauth": oauth_section}
    app = create_app(config)
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["SERVER_NAME"] = "quizweaver.test"
    return app, db_fd, db_path


def _cleanup(app, db_fd, db_path):
    app.config["DB_ENGINE"].dispose()
    os.close(db_fd)
    try:
        os.unlink(db_path)
    except PermissionError:
        pass


def _seed_user(app, username="admin", password="secret12345", role="admin"):
    from src.web.auth import create_user

    session = get_session(app.config["DB_ENGINE"])
    user = create_user(session, username, password, display_name=username.title(), role=role)
    uid = user.id
    session.close()
    return uid


@pytest.fixture
def make_app(monkeypatch):
    made = []

    def factory(oauth_section=None, env=True):
        app, fd, path = _make_app(oauth_section, env, monkeypatch)
        made.append((app, fd, path))
        _seed_user(app)  # an admin exists, as after /setup
        return app

    yield factory
    for app, fd, path in made:
        _cleanup(app, fd, path)


ENABLED = {"enabled": True, "providers": {"google": {}}}


class FakeIdP:
    """Stands in for the provider: preloads metadata and answers the token exchange."""

    def __init__(self, app, provider="google", issuer=GOOGLE_ISSUER):
        with app.app_context():
            from src.web.oauth import get_provider

            _, self.client = get_provider(provider)
        self.client.server_metadata.update(_metadata(issuer))
        self.exchanges = []
        self.next_token = None
        self.client.fetch_access_token = self._fetch_access_token

    def _fetch_access_token(self, **kwargs):
        self.exchanges.append(kwargs)
        return {"access_token": "test-access-token", "token_type": "Bearer", "id_token": self.next_token}


def _start(client, path="/login/oauth/google"):
    resp = client.get(path)
    assert resp.status_code == 302, resp.status_code
    query = parse_qs(urlparse(resp.headers["Location"]).query)
    return {k: v[0] for k, v in query.items()}


def _finish(client, state, provider="google", code="test-auth-code"):
    return client.get(f"/login/oauth/{provider}/callback?code={code}&state={state}")


def _signed_in_user(client):
    with client.session_transaction() as sess:
        return sess.get("user_id") if sess.get("logged_in") else None


def _link_identity(app, user_id, subject="google-subject-123", provider="google"):
    session = get_session(app.config["DB_ENGINE"])
    session.add(OAuthIdentity(user_id=user_id, provider=provider, subject=subject, email="x@school.example"))
    session.commit()
    session.close()


# ---------------------------------------------------------------------------
# Off by default
# ---------------------------------------------------------------------------


class TestDisabledByDefault:
    def test_settings_default_off(self):
        assert load_oauth_settings({}).enabled is False
        assert load_oauth_settings({"auth": {"oauth": {"enabled": "yes"}}}, FAKE_ENV).enabled is False

    @pytest.mark.parametrize(
        "path",
        ["/login/oauth/google", "/login/oauth/google/callback?code=x&state=y", "/login/oauth/microsoft"],
    )
    def test_routes_404_when_not_configured(self, make_app, path):
        app = make_app()  # no auth section at all
        assert app.test_client().get(path).status_code == 404

    def test_routes_404_when_explicitly_disabled(self, make_app):
        app = make_app({"enabled": False, "providers": {"google": {}}})
        client = app.test_client()
        assert client.get("/login/oauth/google").status_code == 404
        client.post("/login", data={"username": "admin", "password": "secret12345"})
        assert client.get("/settings/oauth").status_code == 404
        assert client.post("/settings/oauth/google/link").status_code == 404
        assert client.post("/settings/oauth/google/unlink").status_code == 404

    def test_enabled_without_credentials_is_off(self, make_app):
        app = make_app(ENABLED, env=False)
        assert app.test_client().get("/login/oauth/google").status_code == 404

    def test_unconfigured_provider_404(self, make_app):
        app = make_app(ENABLED)  # google only
        assert app.test_client().get("/login/oauth/microsoft").status_code == 404
        assert app.test_client().get("/login/oauth/github").status_code == 404

    def test_password_login_unchanged_and_no_buttons(self, make_app):
        app = make_app()
        client = app.test_client()
        page = client.get("/login").get_data(as_text=True)
        assert "Sign in with" not in page
        resp = client.post("/login", data={"username": "admin", "password": "secret12345"})
        assert resp.status_code == 303
        with client.session_transaction() as sess:
            assert sess["auth_method"] == "password"

    def test_login_page_shows_button_when_enabled(self, make_app):
        app = make_app(ENABLED)
        page = app.test_client().get("/login").get_data(as_text=True)
        assert "Sign in with Google" in page
        assert "Sign in with Microsoft" not in page


# ---------------------------------------------------------------------------
# The flow
# ---------------------------------------------------------------------------


class TestHappyPath:
    def test_authorization_request_uses_pkce_state_and_nonce(self, make_app):
        app = make_app(ENABLED)
        FakeIdP(app)
        params = _start(app.test_client())
        assert params["response_type"] == "code"
        assert params["client_id"] == CLIENT_ID
        assert params["code_challenge_method"] == "S256"
        assert params["code_challenge"] and params["state"] and params["nonce"]
        assert set(params["scope"].split()) == {"openid", "email", "profile"}
        assert params["redirect_uri"] == "http://quizweaver.test/login/oauth/google/callback"

    def test_linked_teacher_signs_in(self, make_app):
        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", role="teacher")
        _link_identity(app, uid)
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client, "/login/oauth/google?next=/classes")
        idp.next_token = _id_token(params["nonce"])

        resp = _finish(client, params["state"])

        assert resp.status_code == 303
        assert resp.headers["Location"].endswith("/classes")
        assert _signed_in_user(client) == uid
        with client.session_transaction() as sess:
            assert sess["auth_method"] == "oauth:google"
            assert sess["username"] == "pat"
            assert not any(k.startswith("_state_") for k in sess)  # flow state not left behind
        # PKCE: the verifier sent to the token endpoint matches the challenge.
        verifier = idp.exchanges[0]["code_verifier"]
        digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        assert digest == params["code_challenge"]
        assert idp.exchanges[0]["code"] == "test-auth-code"
        # The signed-in teacher can use the app like a password user.
        assert client.get("/classes").status_code == 200

    def test_service_context_gets_teacher_id(self, make_app):
        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", role="teacher")
        _link_identity(app, uid)
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        idp.next_token = _id_token(params["nonce"])
        _finish(client, params["state"])
        with client.session_transaction() as sess:
            stored = dict(sess)
        with app.test_request_context("/"):
            from flask import session as flask_session

            from src.web.blueprints.helpers import service_context

            flask_session.update(stored)
            ctx = service_context()
            assert ctx.teacher_id == uid and ctx.source == "web"

    def test_open_redirect_next_is_ignored(self, make_app):
        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", role="teacher")
        _link_identity(app, uid)
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client, "/login/oauth/google?next=https://evil.example/")
        idp.next_token = _id_token(params["nonce"])
        resp = _finish(client, params["state"])
        assert resp.status_code == 303
        assert "evil.example" not in resp.headers["Location"]

    def test_session_is_regenerated(self, make_app):
        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", role="teacher")
        _link_identity(app, uid)
        idp = FakeIdP(app)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["planted"] = "attacker-value"
        params = _start(client)
        idp.next_token = _id_token(params["nonce"])
        _finish(client, params["state"])
        with client.session_transaction() as sess:
            assert "planted" not in sess

    def test_first_admin_still_created_locally(self, monkeypatch):
        app, fd, path = _make_app(ENABLED, True, monkeypatch)
        try:
            resp = app.test_client().get("/login/oauth/google")
            assert resp.status_code == 303 and resp.headers["Location"].endswith("/setup")
        finally:
            _cleanup(app, fd, path)


class TestRejectedTokens:
    def _attempt(self, make_app, **token_overrides):
        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", role="teacher")
        _link_identity(app, uid)
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        key = token_overrides.pop("key", SIGNING_KEY)
        nonce = token_overrides.pop("nonce", params["nonce"])
        idp.next_token = _id_token(nonce, key=key, **token_overrides)
        resp = _finish(client, params["state"])
        return resp, client

    def test_bad_state(self, make_app):
        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", role="teacher")
        _link_identity(app, uid)
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        idp.next_token = _id_token(params["nonce"])
        resp = _finish(client, "forged-state")
        assert resp.status_code == 400
        assert _signed_in_user(client) is None
        assert idp.exchanges == []  # the code is never exchanged

    def test_state_from_another_browser(self, make_app):
        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", role="teacher")
        _link_identity(app, uid)
        idp = FakeIdP(app)
        attacker = app.test_client()
        params = _start(attacker)
        idp.next_token = _id_token(params["nonce"])
        victim = app.test_client()
        assert _finish(victim, params["state"]).status_code == 400
        assert _signed_in_user(victim) is None

    def test_state_cannot_be_replayed(self, make_app):
        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", role="teacher")
        _link_identity(app, uid)
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        idp.next_token = _id_token(params["nonce"])
        assert _finish(client, params["state"]).status_code == 303
        client.post("/logout")
        assert _finish(client, params["state"]).status_code == 400

    def test_bad_nonce(self, make_app):
        resp, client = self._attempt(make_app, nonce="a-different-nonce")
        assert resp.status_code == 400 and _signed_in_user(client) is None

    def test_missing_nonce(self, make_app):
        resp, client = self._attempt(make_app, nonce=None)
        assert resp.status_code == 400 and _signed_in_user(client) is None

    def test_bad_audience(self, make_app):
        resp, client = self._attempt(make_app, aud="someone-elses-client-id")
        assert resp.status_code == 400 and _signed_in_user(client) is None

    def test_audience_with_azp_for_another_client(self, make_app):
        resp, client = self._attempt(make_app, aud=["someone-else"], azp=CLIENT_ID)
        assert resp.status_code == 400 and _signed_in_user(client) is None

    def test_bad_issuer(self, make_app):
        resp, client = self._attempt(make_app, iss="https://evil.example")
        assert resp.status_code == 400 and _signed_in_user(client) is None

    def test_expired_token(self, make_app):
        old = int(time.time()) - 7200
        resp, client = self._attempt(make_app, iat=old, exp=old + 600)
        assert resp.status_code == 400 and _signed_in_user(client) is None

    def test_wrong_signing_key(self, make_app):
        resp, client = self._attempt(make_app, key=OTHER_KEY)
        assert resp.status_code == 400 and _signed_in_user(client) is None

    def test_provider_error_response(self, make_app):
        app = make_app(ENABLED)
        FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        resp = client.get(f"/login/oauth/google/callback?error=access_denied&state={params['state']}")
        assert resp.status_code == 400 and _signed_in_user(client) is None


class TestEmailVerification:
    @pytest.mark.parametrize("verified", [False, "false", None])
    def test_unverified_email_refused_even_when_linked(self, make_app, verified):
        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", role="teacher")
        _link_identity(app, uid)
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        idp.next_token = _id_token(params["nonce"], email_verified=verified)
        resp = _finish(client, params["state"])
        assert resp.status_code == 403
        assert "not verified" in resp.get_data(as_text=True)
        assert _signed_in_user(client) is None

    def test_unverified_email_cannot_take_over_by_email(self, make_app):
        """The classic takeover: an attacker's IdP account claims the victim's address, unverified."""
        app = make_app({**ENABLED, "link_by_email": True, "allow_signup": True})
        _seed_user(app, "pat.teacher@school.example", role="teacher")
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        idp.next_token = _id_token(params["nonce"], sub="attacker-subject", email_verified=False)
        assert _finish(client, params["state"]).status_code == 403
        assert _signed_in_user(client) is None
        session = get_session(app.config["DB_ENGINE"])
        assert session.query(OAuthIdentity).count() == 0
        session.close()

    def test_domain_allowlist(self, make_app):
        app = make_app({**ENABLED, "allowed_domains": ["district.example"], "allow_signup": True})
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        idp.next_token = _id_token(params["nonce"])  # school.example
        resp = _finish(client, params["state"])
        assert resp.status_code == 403 and "domain" in resp.get_data(as_text=True)


class TestAccounts:
    def test_unknown_identity_refused_by_default(self, make_app):
        app = make_app(ENABLED)
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        idp.next_token = _id_token(params["nonce"])
        resp = _finish(client, params["state"])
        assert resp.status_code == 403 and "No QuizWeaver account" in resp.get_data(as_text=True)
        session = get_session(app.config["DB_ENGINE"])
        assert session.query(User).count() == 1  # only the admin
        session.close()

    def test_signup_creates_teacher_when_allowed(self, make_app):
        app = make_app({**ENABLED, "allow_signup": True})
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        idp.next_token = _id_token(params["nonce"])
        assert _finish(client, params["state"]).status_code == 303
        session = get_session(app.config["DB_ENGINE"])
        user = session.query(User).filter_by(username="pat.teacher@school.example").one()
        assert user.role == "teacher" and user.display_name == "Pat Teacher"
        assert _signed_in_user(client) == user.id
        assert session.query(OAuthIdentity).filter_by(user_id=user.id).one().subject == "google-subject-123"
        uid = user.id
        session.close()

        # No password works for the new account, and its only sign-in cannot be unlinked.
        client.post("/logout")
        resp = client.post("/login", data={"username": "pat.teacher@school.example", "password": "!oauth-only"})
        assert resp.status_code == 401
        with client.session_transaction() as sess:
            sess.update({"logged_in": True, "user_id": uid, "username": "pat.teacher@school.example"})
        client.post("/settings/oauth/google/unlink")
        session = get_session(app.config["DB_ENGINE"])
        assert session.query(OAuthIdentity).filter_by(user_id=uid).count() == 1
        session.close()

    def test_signup_never_takes_over_existing_username(self, make_app):
        app = make_app({**ENABLED, "allow_signup": True})  # link_by_email stays off
        _seed_user(app, "pat.teacher@school.example", role="teacher")
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        idp.next_token = _id_token(params["nonce"])
        resp = _finish(client, params["state"])
        assert resp.status_code == 403 and _signed_in_user(client) is None

    def test_link_by_email_links_existing_account(self, make_app):
        app = make_app({**ENABLED, "link_by_email": True})
        uid = _seed_user(app, "Pat.Teacher@school.example", role="teacher")
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        idp.next_token = _id_token(params["nonce"])
        assert _finish(client, params["state"]).status_code == 303
        assert _signed_in_user(client) == uid

    def test_signed_in_teacher_links_account(self, make_app):
        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", password="pat-password-1", role="teacher")
        idp = FakeIdP(app)
        client = app.test_client()
        client.post("/login", data={"username": "pat", "password": "pat-password-1"})
        resp = client.post("/settings/oauth/google/link")
        assert resp.status_code == 302
        params = {k: v[0] for k, v in parse_qs(urlparse(resp.headers["Location"]).query).items()}
        idp.next_token = _id_token(params["nonce"], email="pat.personal@mail.example")

        resp = _finish(client, params["state"])
        assert resp.status_code == 303 and resp.headers["Location"].endswith("/settings/oauth")
        page = client.get("/settings/oauth").get_data(as_text=True)
        assert "pat.personal@mail.example" in page and "Unlink" in page

        # Later: sign in with Google alone.
        client.post("/logout")
        params = _start(client)
        idp.next_token = _id_token(params["nonce"], email="pat.personal@mail.example")
        assert _finish(client, params["state"]).status_code == 303
        assert _signed_in_user(client) == uid

        # Unlink, and the Google sign-in stops working.
        client.post("/settings/oauth/google/unlink")
        client.post("/logout")
        params = _start(client)
        idp.next_token = _id_token(params["nonce"], email="pat.personal@mail.example")
        assert _finish(client, params["state"]).status_code == 403

    def test_cannot_link_identity_owned_by_another_teacher(self, make_app):
        app = make_app(ENABLED)
        other = _seed_user(app, "other", role="teacher")
        _link_identity(app, other)
        _seed_user(app, "pat", password="pat-password-1", role="teacher")
        idp = FakeIdP(app)
        client = app.test_client()
        client.post("/login", data={"username": "pat", "password": "pat-password-1"})
        resp = client.post("/settings/oauth/google/link")
        params = {k: v[0] for k, v in parse_qs(urlparse(resp.headers["Location"]).query).items()}
        idp.next_token = _id_token(params["nonce"])
        resp = _finish(client, params["state"])
        assert resp.status_code == 303
        session = get_session(app.config["DB_ENGINE"])
        assert session.query(OAuthIdentity).one().user_id == other
        session.close()

    def test_link_requires_same_session_at_callback(self, make_app):
        app = make_app(ENABLED)
        _seed_user(app, "pat", password="pat-password-1", role="teacher")
        idp = FakeIdP(app)
        client = app.test_client()
        client.post("/login", data={"username": "pat", "password": "pat-password-1"})
        resp = client.post("/settings/oauth/google/link")
        params = {k: v[0] for k, v in parse_qs(urlparse(resp.headers["Location"]).query).items()}
        with client.session_transaction() as sess:
            sess["logged_in"] = False  # signed out in between
        idp.next_token = _id_token(params["nonce"])
        assert _finish(client, params["state"]).status_code == 400
        session = get_session(app.config["DB_ENGINE"])
        assert session.query(OAuthIdentity).count() == 0
        session.close()

    def test_link_requires_login(self, make_app):
        app = make_app(ENABLED)
        resp = app.test_client().post("/settings/oauth/google/link")
        assert resp.status_code == 303 and "/login" in resp.headers["Location"]


# ---------------------------------------------------------------------------
# Units: settings, claims and Microsoft specifics
# ---------------------------------------------------------------------------


class TestUnits:
    def test_secrets_only_from_environment(self):
        cfg = {"auth": {"oauth": {"enabled": True, "providers": {"google": {"client_secret": "in-yaml"}}}}}
        settings = load_oauth_settings(cfg, FAKE_ENV)
        assert settings.providers["google"].client_secret == "test-secret-not-real"
        assert load_oauth_settings(cfg, {}).enabled is False

    def test_custom_env_names_and_microsoft_tenant(self):
        cfg = {
            "auth": {
                "oauth": {
                    "enabled": True,
                    "allowed_domains": ["@District.Example "],
                    "providers": {"microsoft": {"tenant": "contoso-tenant-id", "client_id_env": "MY_ID"}},
                }
            }
        }
        settings = load_oauth_settings(cfg, {**FAKE_ENV, "MY_ID": "custom"})
        ms = settings.providers["microsoft"]
        assert ms.client_id == "custom" and "contoso-tenant-id" in ms.metadata_url
        assert settings.allowed_domains == ("district.example",)

    def test_microsoft_multi_tenant_issuer_must_match_tid(self):
        from joserfc.jwt import JWTClaimsRegistry

        ms = ProviderSettings("microsoft", "ms-client", "s", "url", "organizations")
        opts = claims_options(ms, "https://login.microsoftonline.com/{tenantid}/v2.0")
        validate = opts["iss"]["validate"]
        tid = "11111111-2222-3333-4444-555555555555"
        good = {"tid": tid, "iss": f"https://login.microsoftonline.com/{tid}/v2.0"}
        bad = {"tid": tid, "iss": "https://login.microsoftonline.com/99999999-0000-0000-0000-000000000000/v2.0"}
        assert validate(good, good["iss"]) and not validate(bad, bad["iss"])
        assert not validate({"iss": good["iss"]}, good["iss"])  # no tid
        assert opts["aud"]["values"] == ["ms-client"]
        JWTClaimsRegistry(aud=opts["aud"])  # the options are accepted by the validator

    def test_microsoft_single_tenant_issuer_is_fixed(self):
        ms = ProviderSettings("microsoft", "ms-client", "s", "url", "tenant-guid")
        issuer = "https://login.microsoftonline.com/tenant-guid/v2.0"
        assert claims_options(ms, issuer)["iss"] == {"essential": True, "values": [issuer]}

    def test_microsoft_xms_edov_counts_as_verified_only_for_microsoft(self):
        ms = ProviderSettings("microsoft", "c", "s", "u", "organizations")
        google = ProviderSettings("google", "c", "s", "u")
        claims = {"sub": "s1", "email": "a@b.example", "xms_edov": True}
        assert identity_from_claims(ms, claims, OAuthSettings(enabled=True)).email == "a@b.example"
        with pytest.raises(OAuthLoginError):
            identity_from_claims(google, claims, OAuthSettings(enabled=True))
        with pytest.raises(OAuthLoginError):
            identity_from_claims(ms, {"sub": "s1", "email": "a@b.example"}, OAuthSettings(enabled=True))

    def test_missing_email_refused(self):
        google = ProviderSettings("google", "c", "s", "u")
        with pytest.raises(OAuthLoginError):
            identity_from_claims(google, {"sub": "s1", "email_verified": True}, OAuthSettings(enabled=True))

    def test_resolve_refuses_identity_of_deleted_teacher(self, tmp_path):
        engine = get_engine(str(tmp_path / "t.db"))
        Base.metadata.create_all(engine)
        session = get_session(engine)
        session.add(OAuthIdentity(user_id=999, provider="google", subject="s1"))
        session.commit()
        ident = VerifiedIdentity("google", "s1", "a@b.example", None)
        with pytest.raises(OAuthLoginError):
            resolve_teacher(session, ident, OAuthSettings(enabled=True, allow_signup=True))
        session.close()
        engine.dispose()


class TestMigration:
    def test_migration_019_creates_table_idempotently(self, tmp_path):
        import sqlite3

        from src.migrations import check_if_migration_needed, run_migrations

        db = str(tmp_path / "m.db")
        engine = get_engine(db)
        Base.metadata.create_all(engine)
        engine.dispose()
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE oauth_identities")
        conn.commit()
        conn.close()
        assert check_if_migration_needed(db)
        run_migrations(db, verbose=False)
        run_migrations(db, verbose=False)
        conn = sqlite3.connect(db)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(oauth_identities)")]
        conn.close()
        assert {"user_id", "provider", "subject", "email"} <= set(cols)
        assert not check_if_migration_needed(db)


# ---------------------------------------------------------------------------
# Fixes from the cross-vendor review
# ---------------------------------------------------------------------------


def _start_link(client):
    resp = client.post("/settings/oauth/google/link")
    assert resp.status_code == 302
    return {k: v[0] for k, v in parse_qs(urlparse(resp.headers["Location"]).query).items()}


class TestReviewFixes:
    def test_forged_callback_does_not_cancel_a_pending_link(self, make_app):
        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", password="pat-password-1", role="teacher")
        idp = FakeIdP(app)
        client = app.test_client()
        client.post("/login", data={"username": "pat", "password": "pat-password-1"})
        params = _start_link(client)
        # A cross-site request hits the callback with a state this browser never issued.
        assert _finish(client, "forged-state").status_code == 400
        idp.next_token = _id_token(params["nonce"])
        resp = _finish(client, params["state"])
        assert resp.status_code == 303 and resp.headers["Location"].endswith("/settings/oauth")
        assert _signed_in_user(client) == uid
        session = get_session(app.config["DB_ENGINE"])
        assert session.query(OAuthIdentity).one().user_id == uid
        session.close()

    def test_state_is_bound_to_its_provider(self, make_app):
        app = make_app({"enabled": True, "providers": {"google": {}, "microsoft": {}}})
        FakeIdP(app)
        FakeIdP(app, provider="microsoft", issuer="https://login.microsoftonline.com/{tenantid}/v2.0")
        client = app.test_client()
        params = _start(client)  # a Google flow
        assert _finish(client, params["state"], provider="microsoft").status_code == 400

    def test_link_token_error_returns_to_settings(self, make_app):
        app = make_app(ENABLED)
        _seed_user(app, "pat", password="pat-password-1", role="teacher")
        idp = FakeIdP(app)
        client = app.test_client()
        client.post("/login", data={"username": "pat", "password": "pat-password-1"})
        params = _start_link(client)
        idp.next_token = _id_token("wrong-nonce")
        resp = _finish(client, params["state"])
        assert resp.status_code == 303 and resp.headers["Location"].endswith("/settings/oauth")

    def test_link_by_email_never_links_an_admin(self, make_app):
        app = make_app({**ENABLED, "link_by_email": True})
        _seed_user(app, "pat.teacher@school.example", role="admin")
        idp = FakeIdP(app)
        client = app.test_client()
        params = _start(client)
        idp.next_token = _id_token(params["nonce"])
        assert _finish(client, params["state"]).status_code == 403
        assert _signed_in_user(client) is None

    def test_links_to_a_disabled_provider_are_listed(self, make_app):
        app = make_app(ENABLED)  # google only
        uid = _seed_user(app, "pat", password="pat-password-1", role="teacher")
        _link_identity(app, uid, subject="ms-sub", provider="microsoft")
        client = app.test_client()
        client.post("/login", data={"username": "pat", "password": "pat-password-1"})
        page = client.get("/settings/oauth").get_data(as_text=True)
        assert "Microsoft (not enabled)" in page and "/settings/oauth/microsoft/unlink" in page
        assert "None" not in page

    def test_one_identity_per_provider_per_teacher(self, make_app):
        from sqlalchemy.exc import IntegrityError

        app = make_app(ENABLED)
        uid = _seed_user(app, "pat", role="teacher")
        _link_identity(app, uid, subject="first")
        with pytest.raises(IntegrityError):
            _link_identity(app, uid, subject="second")

    def test_microsoft_explicit_xms_edov_false_wins(self):
        ms = ProviderSettings("microsoft", "c", "s", "u", "organizations")
        claims = {"sub": "s1", "email": "a@b.example", "email_verified": True, "xms_edov": False}
        with pytest.raises(OAuthLoginError):
            identity_from_claims(ms, claims, OAuthSettings(enabled=True))

    @pytest.mark.parametrize(
        "tenant,tid,ok",
        [
            ("organizations", "11111111-2222-3333-4444-555555555555", True),
            ("organizations", "9188040d-6c67-4c5b-b112-36a304b66dad", False),
            ("consumers", "9188040d-6c67-4c5b-b112-36a304b66dad", True),
            ("consumers", "11111111-2222-3333-4444-555555555555", False),
            ("common", "11111111-2222-3333-4444-555555555555", True),
        ],
    )
    def test_microsoft_tenant_kinds(self, tenant, tid, ok):
        ms = ProviderSettings("microsoft", "c", "s", "u", tenant)
        validate = claims_options(ms, "https://login.microsoftonline.com/{tenantid}/v2.0")["iss"]["validate"]
        iss = f"https://login.microsoftonline.com/{tid}/v2.0"
        assert validate({"tid": tid, "iss": iss}, iss) is ok

    @pytest.mark.parametrize("issuer", [None, "", "https://login.microsoftonline.com/{tenantid}/v2.0"])
    def test_single_tenant_without_usable_issuer_fails_closed(self, issuer):
        ms = ProviderSettings("microsoft", "c", "s", "u", "tenant-guid")
        validate = claims_options(ms, issuer)["iss"]["validate"]
        iss = "https://login.microsoftonline.com/tenant-guid/v2.0"
        assert validate({"tid": "tenant-guid", "iss": iss}, iss) is False
