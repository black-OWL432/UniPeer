"""Session authentication with optional multi-tab token enforcement."""

from __future__ import annotations

import secrets

from django.conf import settings
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import AuthenticationFailed

TAB_TOKENS_SESSION_KEY = "unipeer_tab_tokens"
MAX_TAB_TOKENS = 20


def issue_tab_token(request) -> str | None:
    """Issue and record a tab token in the session when multi-tab token mode is enabled."""
    if getattr(settings, "UNIPEER_TAB_TOKEN_MODE", "off") != "multi":
        return None
    token = secrets.token_urlsafe(32)
    tokens: list[str] = list(request.session.get(TAB_TOKENS_SESSION_KEY, []))
    tokens.append(token)
    request.session[TAB_TOKENS_SESSION_KEY] = tokens[-MAX_TAB_TOKENS:]
    return token


class UniPeerSessionAuthentication(SessionAuthentication):
    """Standard Django Session + CSRF auth with optional bounded multi-tab token check."""

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            return None

        if getattr(settings, "UNIPEER_TAB_TOKEN_MODE", "off") == "multi":
            provided = request.headers.get("X-Tab-Token", "").strip()
            valid_tokens = request.session.get(TAB_TOKENS_SESSION_KEY, [])
            if not provided or provided not in valid_tokens:
                raise AuthenticationFailed("Invalid or missing X-Tab-Token header.")

        return result


class UniPeerSessionAuthenticationScheme(OpenApiAuthenticationExtension):
    """Register UniPeerSessionAuthentication with drf-spectacular OpenAPI schema."""

    target_class = "apps.common.authentication.UniPeerSessionAuthentication"
    name = "cookieAuth"

    def get_security_definition(self, auto_schema):
        return {
            "type": "apiKey",
            "in": "cookie",
            "name": settings.SESSION_COOKIE_NAME,
        }
