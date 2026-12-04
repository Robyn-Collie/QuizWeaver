# ADR 0008: Optional OAuth sign-in with Google and Microsoft

**Status:** Accepted, 2026-12.

## Context

Teachers sign in to QuizWeaver with a local username and password (`users`, migration 006). That
suits a single teacher on a laptop, but a school that runs one shared instance would rather let
teachers use the Google or Microsoft account they already have, so there is one less password to
manage and leavers lose access when their school account is closed.

Sign-in is security-critical and easy to get subtly wrong. The well-known failures are: accepting
an ID token issued for another application (audience), from another issuer, or replayed (nonce);
login CSRF through a missing or unchecked `state`; leaking the authorization code (no PKCE); and
account takeover by matching on an email address the identity provider never verified. Microsoft
Entra adds one more: the `email` claim of a work account is not verified and can be set by any
tenant administrator.

ADR 0003 says every front end turns "who is this" into a `RequestContext`, and nothing below the
context depends on how the teacher authenticated. Sign-in must fit that.

## Decision

1. **Off by default.** `auth.oauth.enabled: false` in `config.yaml.example`. Every OAuth route
   (`/login/oauth/<provider>`, its callback, `/settings/oauth`, link and unlink) returns 404 unless
   OAuth is enabled *and* the provider's client id and secret are both set. Password sign-in is
   unchanged and always available; the first (admin) account is always created through `/setup`.
2. **Secrets only in the environment.** `GOOGLE_OAUTH_CLIENT_ID` / `_SECRET` and
   `MICROSOFT_OAUTH_CLIENT_ID` / `_SECRET` (names can be changed per provider with
   `client_id_env` / `client_secret_env`). A secret in config.yaml is ignored.
3. **Authlib's Flask client runs the flow.** Authorization code flow with PKCE (S256), a random
   `state` stored in the signed session and removed after one use, and a random `nonce`. Authlib
   (pinned exactly, `authlib==1.9.10`) checks the ID token's signature against the provider's
   published key set. QuizWeaver passes explicit claim rules so the token must also have this
   client in `aud`, an accepted `iss`, and an unexpired `exp`; `iat` and `sub` are required. For
   Microsoft's multi-tenant aliases the issuer must name the token's own tenant
   (`https://login.microsoftonline.com/{tid}/v2.0`), and that tenant must be of the allowed kind
   (`organizations` refuses the personal-account tenant, `consumers` accepts only it). A fixed
   tenant id pins the issuer to the one in its metadata; if that metadata has no usable issuer,
   every token is refused.
   Each pending flow's purpose (sign in or link, and the page to return to) is stored in the
   session under its `state` value, so a forged callback carrying an unknown state cannot cancel
   or redirect a real flow, and a state only completes the provider that issued it.
4. **A verified email is required on every sign-in.** Google's `email_verified` must be true.
   For Microsoft, the `xms_edov` optional claim (email domain owner verified) must be true; an
   explicit `xms_edov: false` always refuses, and only without that claim is `email_verified`
   considered. The app registration has to request `xms_edov`, or work-account sign-ins are
   refused. An optional `allowed_domains` list restricts which email domains may sign in.
5. **Identities are keyed by `(provider, sub)`, never by email.** Migration 019 adds
   `oauth_identities (user_id, provider, subject, email, ...)` with `UNIQUE (provider, subject)`
   and `UNIQUE (user_id, provider)` (one account per provider per teacher).
   An identity reaches a teacher in one of three ways:
   - **Linking while signed in** (Settings > Linked sign-in accounts). The teacher proves both
     identities in one browser session; the callback refuses the link if the session changed.
   - **`link_by_email: true`** (off by default): a verified email equal to an existing username
     links that account on first sign-in. Meant for schools whose usernames are school emails.
     It never links an admin account; admins link while signed in.
   - **`allow_signup: true`** (off by default): a first sign-in creates a `teacher` (never an
     admin) whose username is the email. It refuses when that username already exists, so signup
     can never take over an account.
   Otherwise the sign-in is refused with a message pointing to password sign-in and linking.
6. **OAuth only produces a `teacher_id`.** The callback clears the session (preventing fixation)
   and stores the same fields as password login, plus `auth_method`. `service_context()` builds
   the `RequestContext` from `user_id` exactly as before, so ownership checks, the privacy guard,
   the gateway's data policy and budgets are untouched. The REST API keeps its own tokens.
7. **CLI parity.** `python main.py oauth-links list|unlink --user <name>` shows or removes a
   teacher's linked accounts (linking itself needs a browser).

## Options rejected

- **Writing the OAuth/OIDC client by hand.** Small, but every check above is a chance to get it
  wrong. Authlib is maintained, widely used and does PKCE, state and nonce by default.
- **Flask-Dance / python-social-auth.** Heavier, more plugins than needed, and less direct control
  over ID token claim rules.
- **Matching accounts by email by default.** The classic takeover path; kept as an opt-in that
  still requires a verified email.
- **Trusting `email` from Microsoft work accounts.** Unverified and tenant-controlled (the
  "nOAuth" class of bugs). Required `xms_edov` instead.
- **Accepting `iss` from the multi-tenant metadata as is.** The metadata issuer is a template
  (`{tenantid}`); comparing to it would either fail every login or tempt a looser check.
- **Storing provider access or refresh tokens.** QuizWeaver only needs to know who signed in, so
  tokens are used once and discarded. Nothing about classes or students is sent to the provider.

## Consequences

- One new pinned dependency (Authlib, which brings joserfc); `cryptography` was already locked.
- Tests use a mocked identity provider only: a locally generated RSA key signs ID tokens, the
  provider metadata is preloaded, and the token exchange is replaced. No network, no credentials.
- An account created through `allow_signup` has no usable password (its `password_hash` is a
  marker that never matches), and its last linked identity cannot be unlinked, so it cannot be
  locked out by accident.
- Microsoft sign-in needs one extra step in the app registration (the `xms_edov` optional claim).
  Personal Microsoft accounts are not supported unless they assert `email_verified`.
- Behind a reverse proxy, set `auth.oauth.redirect_base_url` so the redirect URI uses the public
  address; it must match the URI registered with the provider exactly.
- Sign-in still trusts the signed Flask session cookie for flow state, as password login does;
  serve over HTTPS (`FLASK_HTTPS=1` for secure cookies) whenever OAuth is enabled off localhost.
