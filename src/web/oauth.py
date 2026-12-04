"""Flask wiring for optional OAuth sign-in (ADR 0008).

``init_oauth(app)`` reads ``auth.oauth`` and, only when it is enabled and a
provider has credentials, registers that provider with Authlib. The routes
live in the ``auth`` blueprint and return 404 for any provider not returned
by ``get_provider()``.

Authlib runs the authorization code flow with PKCE (S256), a random
``state`` bound to this browser's session, and a random ``nonce``; it checks
the ID token's signature against the provider's published keys. The claim
rules from ``src.oauth_login.claims_options`` make it check the issuer,
audience and expiry too.
"""

from __future__ import annotations

from flask import current_app

from src.oauth_login import SCOPES, OAuthSettings, ProviderSettings, load_oauth_settings

EXTENSION_KEY = "quizweaver_oauth"


def init_oauth(app, config: dict) -> OAuthSettings:
    """Register the configured identity providers on the app. A no-op when OAuth is off."""
    settings = load_oauth_settings(config)
    registry = None
    if settings.enabled:
        from authlib.integrations.flask_client import OAuth

        registry = OAuth(app)
        for provider in settings.providers.values():
            registry.register(
                name=provider.name,
                client_id=provider.client_id,
                client_secret=provider.client_secret,
                server_metadata_url=provider.metadata_url,
                client_kwargs={"scope": SCOPES, "code_challenge_method": "S256"},
            )
    app.extensions[EXTENSION_KEY] = (settings, registry)

    @app.context_processor
    def inject_oauth_providers():
        """Login and settings pages show a button per configured provider."""
        return {"oauth_providers": [(p.name, p.label) for p in settings.providers.values()]}

    return settings


def get_settings() -> OAuthSettings:
    settings, _ = current_app.extensions.get(EXTENSION_KEY, (OAuthSettings(), None))
    return settings


def get_provider(name: str):
    """``(ProviderSettings, Authlib client)`` for an enabled provider, or ``None``."""
    settings, registry = current_app.extensions.get(EXTENSION_KEY, (OAuthSettings(), None))
    provider: ProviderSettings | None = settings.providers.get(name) if settings.enabled else None
    if provider is None or registry is None:
        return None
    return provider, registry.create_client(name)
