"""OIDC login, callback and logout, plus `/auth/me`.

Every route here is public (see `app.auth.PUBLIC_PREFIXES`): the middleware
sends visitors without a session to `/auth/login`, which forwards them to the
provider. A user who is still signed in there is sent straight back to
`/auth/callback` without seeing anything, so opening any page logs in
automatically.
"""

import logging

from ravyn import Request, Template, get
from ravyn.responses import JSONResponse, RedirectResponse

from app.auth import (
    FLOW_COOKIE,
    FLOW_MAX_AGE,
    SESSION_COOKIE,
    current_user,
    safe_next,
    session_cookie_value,
    sign,
    unsign,
)
from app.i18n import activate, template_context
from app.services import oidc
from app.settings import _, settings

logger = logging.getLogger(__name__)

NO_STORE = {"Cache-Control": "no-store"}


def base_url(request: Request) -> str:
    """Where the provider sends the browser back to: PUBLIC_URL if set.

    Behind a reverse proxy the request's own URL is often the internal
    address (http://bot:8000), which the provider would reject, hence the
    explicit setting.
    """
    if settings.public_url:
        return settings.public_url.rstrip("/")
    return str(request.base_url).rstrip("/")


def redirect_uri(request: Request) -> str:
    return base_url(request) + "/auth/callback"


def _secure(request: Request) -> bool:
    return base_url(request).startswith("https://")


def _message(
    request: Request, title: str, message: str, status_code: int, retry: bool
) -> Template:
    return Template(
        name="auth_message.html",
        context=template_context(
            request, title=title, message=message, retry=retry
        ),
        status_code=status_code,
        headers=NO_STORE,
    )


def _disabled(request: Request) -> Template:
    activate(request)
    return _message(
        request,
        _("Login is not configured"),
        _("This deployment does not use the built-in login."),
        404,
        retry=False,
    )


@get("/auth/login")
def auth_login(request: Request, next: str = "/") -> Template:
    """Start the login: remember state/nonce/PKCE, go to the provider."""
    if not settings.oidc.enabled:
        return _disabled(request)
    activate(request)
    try:
        start = oidc.start_login(redirect_uri(request))
    except oidc.OIDCError as exc:
        return _message(request, _("Login failed"), str(exc), 502, retry=True)
    response = RedirectResponse(url=start.url, status_code=302, headers=NO_STORE)
    response.set_cookie(
        FLOW_COOKIE,
        sign(
            {
                "state": start.state,
                "nonce": start.nonce,
                "verifier": start.code_verifier,
                "next": safe_next(next),
            },
            FLOW_MAX_AGE,
        ),
        max_age=FLOW_MAX_AGE,
        path="/auth",
        httponly=True,
        secure=_secure(request),
        samesite="lax",
    )
    return response


@get("/auth/callback")
def auth_callback(request: Request) -> Template:
    """The provider returns here; set the session and go where the user was."""
    if not settings.oidc.enabled:
        return _disabled(request)
    activate(request)
    # Read from the query string directly: Ravyn injects the application
    # state into a handler parameter called `state`.
    params = request.query_params
    code = params.get("code", "")
    state = params.get("state", "")
    error = params.get("error", "")
    error_description = params.get("error_description", "")
    flow = unsign(request.cookies.get(FLOW_COOKIE))

    if error:
        logger.info("OIDC login returned an error: %s %s", error, error_description)
        return _message(
            request,
            _("Login failed"),
            error_description or error,
            401,
            retry=True,
        )
    if not flow or not code or flow.get("state") != state:
        # Expired, replayed or forged: start over instead of guessing.
        return _message(
            request,
            _("Login failed"),
            _("The login took too long or was started elsewhere. Please try again."),
            400,
            retry=True,
        )
    try:
        user = oidc.finish_login(
            code, redirect_uri(request), flow["nonce"], flow["verifier"]
        )
    except oidc.OIDCError as exc:
        return _message(request, _("Login failed"), str(exc), 403, retry=True)

    logger.info("User %s logged in", user.username)
    response = RedirectResponse(
        url=safe_next(flow.get("next")), status_code=302, headers=NO_STORE
    )
    response.set_cookie(
        SESSION_COOKIE,
        session_cookie_value(user),
        max_age=settings.oidc.session_max_age_hours * 3600,
        path="/",
        httponly=True,
        secure=_secure(request),
        samesite="lax",
    )
    response.delete_cookie(FLOW_COOKIE, path="/auth")
    return response


@get("/auth/logout")
def auth_logout(request: Request) -> Template:
    """End the session here and, if the provider supports it, there too.

    Without ending the provider's session the next page load would log the
    user straight back in, so the browser lands on `/auth/logged-out`, which
    does not trigger a login by itself.
    """
    logged_out = base_url(request) + "/auth/logged-out"
    target = "/auth/logged-out"
    if settings.oidc.enabled:
        target = oidc.logout_url(logged_out) or target
    response = RedirectResponse(url=target, status_code=302, headers=NO_STORE)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


@get("/auth/logged-out")
def auth_logged_out(request: Request) -> Template:
    activate(request)
    return _message(
        request,
        _("Logged out"),
        _("You have been logged out."),
        200,
        retry=True,
    )


@get("/auth/me")
def auth_me(request: Request) -> JSONResponse:
    """Who the current request belongs to, for scripts and the frontend."""
    user = current_user(request)
    if user is None:
        return JSONResponse(
            {"authenticated": False, "login_enabled": settings.oidc.enabled},
            status_code=401,
            headers=NO_STORE,
        )
    return JSONResponse(
        {
            "authenticated": True,
            "login_enabled": settings.oidc.enabled,
            "username": user.username,
            "name": user.display_name,
            "email": user.email,
            "groups": user.groups,
            "via_token": user.via_token,
        },
        headers=NO_STORE,
    )
