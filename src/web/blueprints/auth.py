"""Authentication routes: login, logout, setup, password change, optional OAuth, health check."""

import logging
from urllib.parse import urlparse

from flask import (
    Blueprint,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask import session as flask_session

from src.web.auth import authenticate_user, change_password, create_user, get_user_count
from src.web.blueprints.helpers import (
    _get_session,
    login_required,
)

auth_bp = Blueprint("auth", __name__)
logger = logging.getLogger(__name__)


def _is_safe_url(target):
    """Validate that a redirect URL is safe (relative, same-origin)."""
    if not target:
        return False
    parsed = urlparse(target)
    # Must be relative (no scheme, no netloc) and not protocol-relative (//)
    return not parsed.scheme and not parsed.netloc and not target.startswith("//")


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    """Handle user login via form POST or render login page on GET."""
    session = _get_session()
    user_count = get_user_count(session)
    if user_count > 0 and request.method == "GET":
        pass  # Normal login page
    elif user_count == 0 and request.method == "GET":
        return redirect(url_for("auth.setup"), code=303)

    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")

        # Try DB-based auth first (if users exist)
        if user_count > 0:
            user = authenticate_user(session, username, password)
            if user:
                _start_session(user)
                next_url = request.args.get("next", "")
                if not _is_safe_url(next_url):
                    next_url = url_for("main.dashboard")
                return redirect(next_url, code=303)
            else:
                return render_template("login.html", error="Invalid username or password."), 401
        else:
            # No DB users — force setup wizard
            return redirect(url_for("auth.setup"), code=303)

    return render_template("login.html")


def _start_session(user, auth_method="password"):
    """Sign a teacher in. Clears the old session first to prevent fixation."""
    flask_session.clear()
    flask_session["logged_in"] = True
    flask_session["user_id"] = user.id
    flask_session["username"] = user.username
    flask_session["display_name"] = user.display_name
    flask_session["role"] = user.role or "teacher"
    flask_session["auth_method"] = auth_method


# --- Optional OAuth sign-in (ADR 0008) -------------------------------------
# Every route 404s unless auth.oauth.enabled is true and the provider has
# credentials. OAuth only decides which teacher_id goes in the session.

# Pending flows, keyed by their OAuth state value. Binding the link intent and
# the next URL to the state means a forged or stray callback (which carries a
# state this browser never started) cannot cancel or change a real flow.
_OAUTH_FLOWS_KEY = "oauth_flows"
_MAX_PENDING_FLOWS = 5


def _oauth_provider_or_404(provider):
    from src.web.oauth import get_provider

    found = get_provider(provider)
    if found is None:
        abort(404)
    return found


def _oauth_redirect_uri(provider):
    from src.web.oauth import get_settings

    base = get_settings().redirect_base_url
    if base:
        return base + url_for("auth.oauth_callback", provider=provider)
    return url_for("auth.oauth_callback", provider=provider, _external=True)


def _oauth_failure(message, status=400, linking=False):
    if linking:
        flash(message, "error")
        return redirect(url_for("auth.oauth_settings"), code=303)
    return render_template("login.html", error=message), status


def _begin_oauth_flow(client, provider, link_user_id=None, next_url=None):
    """Redirect to the provider, remembering this flow's purpose under its state value."""
    redirect_uri = _oauth_redirect_uri(provider)
    rv = client.create_authorization_url(redirect_uri)  # adds PKCE verifier, state and nonce
    state = rv["state"]
    client.save_authorize_data(redirect_uri=redirect_uri, **rv)
    flows = dict(flask_session.get(_OAUTH_FLOWS_KEY) or {})
    flows[state] = {"provider": provider, "link_user_id": link_user_id, "next": next_url}
    flask_session[_OAUTH_FLOWS_KEY] = dict(list(flows.items())[-_MAX_PENDING_FLOWS:])
    return redirect(rv["url"])


@auth_bp.route("/login/oauth/<provider>")
def oauth_login(provider):
    """Send the browser to the identity provider (authorization code + PKCE)."""
    _, client = _oauth_provider_or_404(provider)
    if get_user_count(_get_session()) == 0:
        # The first (admin) account is always created locally.
        return redirect(url_for("auth.setup"), code=303)
    next_url = request.args.get("next", "")
    return _begin_oauth_flow(client, provider, next_url=next_url if _is_safe_url(next_url) else None)


@auth_bp.route("/settings/oauth/<provider>/link", methods=["POST"])
@login_required
def oauth_link(provider):
    """Link an identity-provider account to the signed-in teacher."""
    _, client = _oauth_provider_or_404(provider)
    user_id = flask_session.get("user_id")
    if not user_id:
        flash("Linking is only available for teacher accounts.", "error")
        return redirect(url_for("auth.oauth_settings"), code=303)
    return _begin_oauth_flow(client, provider, link_user_id=user_id)


@auth_bp.route("/login/oauth/<provider>/callback")
def oauth_callback(provider):
    """Finish the flow: check state, exchange the code, validate the ID token, sign in."""
    from src.oauth_login import OAuthLoginError, claims_options, identity_from_claims, resolve_teacher
    from src.web.oauth import get_settings

    provider_settings, client = _oauth_provider_or_404(provider)
    flows = dict(flask_session.get(_OAUTH_FLOWS_KEY) or {})
    flow = flows.pop(request.args.get("state", ""), None)
    if flow is None or flow.get("provider") != provider:
        # Unknown state: forged, replayed, from another browser or another provider.
        # Leave any real pending flow untouched.
        logger.warning("OAuth callback for %s with an unknown state", provider)
        return _oauth_failure("Sign-in failed. Please try again.")
    flask_session[_OAUTH_FLOWS_KEY] = flows
    link_user_id = flow.get("link_user_id")
    next_url = flow.get("next")
    linking = link_user_id is not None
    if linking and (not flask_session.get("logged_in") or flask_session.get("user_id") != link_user_id):
        logger.warning("OAuth link callback without the linking teacher's session")
        return _oauth_failure("Sign-in failed. Please try again.")
    if not linking and get_user_count(_get_session()) == 0:
        return redirect(url_for("auth.setup"), code=303)

    try:
        issuer = client.load_server_metadata().get("issuer")
        token = client.authorize_access_token(claims_options=claims_options(provider_settings, issuer))
        claims = token.get("userinfo")
        if not claims:
            raise ValueError("the token response had no ID token")
    except Exception as exc:  # state mismatch, provider error, bad ID token, network
        logger.warning("OAuth sign-in with %s failed: %s", provider, exc)
        return _oauth_failure("Sign-in failed. Please try again.", linking=linking)

    settings = get_settings()
    try:
        identity = identity_from_claims(provider_settings, claims, settings)
        user, created = resolve_teacher(_get_session(), identity, settings, link_user_id=link_user_id)
    except OAuthLoginError as exc:
        logger.info("OAuth sign-in with %s refused: %s", provider, exc.reason)
        return _oauth_failure(exc.user_message, 403, linking=linking)

    if linking:
        flash(f"{provider_settings.label} account linked.", "success")
        return redirect(url_for("auth.oauth_settings"), code=303)

    _start_session(user, auth_method=f"oauth:{provider}")
    if created:
        flash("Account created. Welcome to QuizWeaver!", "success")
    if not _is_safe_url(next_url or ""):
        next_url = url_for("main.dashboard")
    return redirect(next_url, code=303)


@auth_bp.route("/settings/oauth", methods=["GET"])
@login_required
def oauth_settings():
    """List the signed-in teacher's linked accounts."""
    from src.oauth_login import PROVIDER_LABELS, list_identities
    from src.web.oauth import get_settings

    if not get_settings().enabled:
        abort(404)
    user_id = flask_session.get("user_id")
    linked = list_identities(_get_session(), user_id) if user_id else []
    return render_template(
        "settings/oauth.html",
        linked=linked,
        linked_providers={row.provider for row in linked},
        labels=PROVIDER_LABELS,
    )


@auth_bp.route("/settings/oauth/<provider>/unlink", methods=["POST"])
@login_required
def oauth_unlink(provider):
    """Remove the link between the signed-in teacher and a provider account."""
    from src.oauth_login import OAuthLoginError, unlink_identity
    from src.web.oauth import get_settings

    if not get_settings().enabled:
        abort(404)
    user_id = flask_session.get("user_id")
    try:
        removed = bool(user_id) and unlink_identity(_get_session(), user_id, provider)
    except OAuthLoginError as exc:
        flash(exc.user_message, "error")
        return redirect(url_for("auth.oauth_settings"), code=303)
    if removed:
        flash("Account unlinked.", "success")
    else:
        flash("No linked account to remove.", "error")
    return redirect(url_for("auth.oauth_settings"), code=303)


@auth_bp.route("/logout", methods=["POST"])
def logout():
    """Clear session and redirect to login page."""
    flask_session.clear()
    return redirect(url_for("auth.login"), code=303)


@auth_bp.route("/setup", methods=["GET", "POST"])
def setup():
    """First-time admin registration (only when no users in DB)."""
    session = _get_session()
    if get_user_count(session) > 0:
        return redirect(url_for("auth.login"), code=303)

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        display_name = request.form.get("display_name", "").strip() or None

        if not username:
            return render_template("setup.html", error="Username is required."), 400
        if len(password) < 8:
            return render_template("setup.html", error="Password must be at least 8 characters."), 400
        if password != confirm:
            return render_template("setup.html", error="Passwords do not match."), 400

        user = create_user(session, username, password, display_name=display_name, role="admin")
        if not user:
            return render_template("setup.html", error="Could not create user."), 400

        flask_session.clear()  # Regenerate session to prevent fixation
        flask_session["logged_in"] = True
        flask_session["user_id"] = user.id
        flask_session["username"] = user.username
        flask_session["display_name"] = user.display_name
        flask_session["role"] = user.role or "admin"
        flash("Account created successfully. Welcome to QuizWeaver!", "success")
        return redirect(url_for("main.dashboard"), code=303)

    return render_template("setup.html")


@auth_bp.route("/settings/password", methods=["GET", "POST"])
@login_required
def settings_password():
    """Change password form."""
    if request.method == "POST":
        current_pw = request.form.get("current_password", "")
        new_pw = request.form.get("new_password", "")
        confirm_pw = request.form.get("confirm_password", "")

        user_id = flask_session.get("user_id")
        if not user_id:
            flash("Password change is only available for database-authenticated users.", "error")
            return redirect(url_for("settings.settings"), code=303)

        if len(new_pw) < 8:
            return render_template("settings/password.html", error="New password must be at least 8 characters.")
        if new_pw != confirm_pw:
            return render_template("settings/password.html", error="New passwords do not match.")

        session = _get_session()
        if change_password(session, user_id, current_pw, new_pw):
            flask_session.clear()
            flash("Password changed. Please log in again.", "success")
            return redirect(url_for("auth.login"), code=303)
        else:
            return render_template("settings/password.html", error="Current password is incorrect.")

    return render_template("settings/password.html")


@auth_bp.route("/health")
def health():
    """Health check endpoint for monitoring and Docker."""
    return jsonify({"status": "ok", "service": "quizweaver"})
