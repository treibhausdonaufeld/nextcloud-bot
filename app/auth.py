"""Who is asking: OIDC sessions and the API token.

Two ways in, both checked by :class:`AuthMiddleware` in front of every route:

* a browser session — a signed cookie set by the OIDC login
  (`app/controllers/auth.py`) that carries the user's claims, so any handler
  can ask :func:`current_user` who is logged in without a database lookup;
* the API token (`API_TOKEN`) as `Authorization: Bearer <token>`, for scripts
  and other tools that read the data without a browser.

The middleware only enforces a login while the OIDC client is configured
(`settings.oidc.enabled`). Without it the deployment keeps relying on the
single-sign-on proxy in front of it, exactly as before.
"""

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

from ravyn import Request

from app.settings import settings

logger = logging.getLogger(__name__)

SESSION_COOKIE = "nb_session"
FLOW_COOKIE = "nb_oidc_flow"
FLOW_MAX_AGE = 600

# Reachable without a login: the health check, static assets, the login flow
# itself and the page shown after logging out (which must not log in again).
PUBLIC_PREFIXES = ("/static/", "/auth/")
PUBLIC_PATHS = {"/health", "/favicon.ico"}

# These check their own bearer token (DASHBOARD_API_TOKEN or API_TOKEN), so the
# dashboard backend can call them without a session.
SELF_AUTHENTICATED_PATHS = {"/api/v1/decisions", "/api/v1/protocols"}

_fallback_secret = secrets.token_bytes(32)
_warned_fallback = False


@dataclass
class User:
    """The logged-in person, as the OIDC provider described them."""

    username: str
    name: str = ""
    email: str = ""
    groups: list[str] = field(default_factory=list)
    sub: str = ""
    # Set for requests authenticated with the API token instead of a login.
    via_token: bool = False

    @property
    def display_name(self) -> str:
        return self.name or self.username


API_TOKEN_USER = User(username="api", name="API token", via_token=True)


def _session_key() -> bytes:
    global _warned_fallback
    oidc = settings.oidc
    if oidc.session_secret:
        return oidc.session_secret.encode()
    if oidc.client_secret:
        return hmac.new(
            oidc.client_secret.encode(), b"nextcloud-bot-session", hashlib.sha256
        ).digest()
    if not _warned_fallback:
        logger.warning(
            "OIDC__SESSION_SECRET is not set: sessions end when the app restarts"
        )
        _warned_fallback = True
    return _fallback_secret


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def sign(payload: dict[str, Any], max_age: int) -> str:
    """Encode `payload` as a tamper-proof cookie value valid for `max_age`s."""
    body = _b64encode(
        json.dumps(
            {**payload, "exp": int(time.time()) + max_age}, separators=(",", ":")
        ).encode()
    )
    mac = hmac.new(_session_key(), body.encode(), hashlib.sha256).digest()
    return f"{body}.{_b64encode(mac)}"


def unsign(value: str | None) -> dict[str, Any] | None:
    """The payload of a value made by :func:`sign`, None if forged or expired."""
    if not value or "." not in value:
        return None
    body, _sep, mac = value.rpartition(".")
    expected = hmac.new(_session_key(), body.encode(), hashlib.sha256).digest()
    try:
        if not hmac.compare_digest(_b64decode(mac), expected):
            return None
        payload = json.loads(_b64decode(body))
    except ValueError, TypeError:
        return None
    if not isinstance(payload, dict) or payload.get("exp", 0) < time.time():
        return None
    return payload


def session_cookie_value(user: User) -> str:
    data = asdict(user)
    data.pop("via_token", None)
    return sign(data, settings.oidc.session_max_age_hours * 3600)


def user_from_cookie(value: str | None) -> User | None:
    payload = unsign(value)
    if not payload or not payload.get("username"):
        return None
    groups = payload.get("groups") or []
    return User(
        username=str(payload["username"]),
        name=str(payload.get("name") or ""),
        email=str(payload.get("email") or ""),
        groups=[str(g) for g in groups] if isinstance(groups, list) else [],
        sub=str(payload.get("sub") or ""),
    )


def bearer_token(headers: Any) -> str:
    header = headers.get("authorization", "") or ""
    scheme, _sep, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def token_matches(token: str, expected: str) -> bool:
    """Constant-time comparison; an unset `expected` never matches."""
    return bool(expected) and hmac.compare_digest(token.encode(), expected.encode())


def is_api_token(token: str) -> bool:
    return token_matches(token, settings.api_token)


def current_user(request: Request) -> User | None:
    """The user behind `request`: their session, or the API token pseudo-user."""
    if is_api_token(bearer_token(request.headers)):
        return API_TOKEN_USER
    return user_from_cookie(request.cookies.get(SESSION_COOKIE))


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def login_url(next_path: str) -> str:
    return "/auth/login?next=" + quote(next_path, safe="/")


def safe_next(value: str | None) -> str:
    """Only local paths, so the login cannot be turned into an open redirect."""
    if not value or not value.startswith("/") or value.startswith("//"):
        return "/"
    if "\\" in value:
        return "/"
    return value


def _parse_cookies(header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in header.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep:
            cookies.setdefault(name, value)
    return cookies


class AuthMiddleware:
    """Require a session (or the API token) for everything but public paths.

    Browsers are sent to the OIDC login, which returns them to the page they
    asked for; htmx requests get `HX-Redirect` so the whole page moves along
    instead of swapping the login page into a dialog; everything else (the
    API, JSON endpoints, non-GET requests) gets a plain 401.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not settings.oidc.enabled:
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if is_public(path) or path in SELF_AUTHENTICATED_PATHS:
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        if is_api_token(bearer_token(headers)):
            await self.app(scope, receive, send)
            return
        cookies = _parse_cookies(headers.get("cookie", ""))
        if user_from_cookie(cookies.get(SESSION_COOKIE)):
            await self.app(scope, receive, send)
            return

        await self._deny(scope, headers, send)

    async def _deny(self, scope: dict, headers: dict[str, str], send: Any) -> None:
        path = scope.get("path", "")
        query = scope.get("query_string", b"").decode("latin-1")
        target = path + (f"?{query}" if query else "")
        method = scope.get("method", "GET")

        if headers.get("hx-request", "").lower() == "true":
            # Return to the page the fragment was loaded into, not the fragment.
            current = headers.get("hx-current-url", "")
            page = "/"
            if current:
                parts = urlsplit(current)
                page = parts.path + (f"?{parts.query}" if parts.query else "")
            await _respond(
                send,
                401,
                b"Login required",
                [(b"hx-redirect", login_url(safe_next(page)).encode())],
            )
            return

        wants_html = "text/html" in headers.get("accept", "")
        if method in ("GET", "HEAD") and wants_html and not path.startswith("/api/"):
            await _respond(
                send, 302, b"", [(b"location", login_url(safe_next(target)).encode())]
            )
            return

        await _respond(
            send,
            401,
            b'{"detail":"Login or API token required"}',
            [
                (b"content-type", b"application/json"),
                (b"www-authenticate", b"Bearer"),
            ],
        )


async def _respond(
    send: Any, status: int, body: bytes, headers: list[tuple[bytes, bytes]]
) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"cache-control", b"no-store"),
                (b"content-length", str(len(body)).encode()),
                *headers,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
