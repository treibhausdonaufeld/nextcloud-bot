"""OpenID Connect client (authorization code flow with PKCE).

Kept free of web-framework code so it can be tested on its own: the
controller in `app/controllers/auth.py` stores the values returned by
:func:`start_login` in a short-lived signed cookie and hands them back to
:func:`finish_login` on the callback.
"""

import base64
import hashlib
import logging
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import jwt
import requests

from app.auth import User
from app.settings import _, settings

logger = logging.getLogger(__name__)

TIMEOUT = 10
METADATA_TTL = 3600
CLOCK_SKEW = 60
# Asymmetric algorithms only: a symmetric (HS*) or unsigned token would let
# anyone who knows the client secret, or nobody at all, mint a login.
SIGNING_ALGORITHMS = [
    "RS256", "RS384", "RS512", "PS256", "PS384", "PS512",
    "ES256", "ES384", "ES512", "EdDSA",
]  # fmt: skip


class OIDCError(Exception):
    """The login failed; the message is safe to show to the user."""


@dataclass
class LoginStart:
    url: str
    state: str
    nonce: str
    code_verifier: str


_lock = threading.Lock()
_metadata: dict[str, Any] | None = None
_metadata_at = 0.0
_jwks: dict[str, Any] | None = None
_jwks_at = 0.0


def reset_cache() -> None:
    global _metadata, _metadata_at, _jwks, _jwks_at
    with _lock:
        _metadata, _metadata_at, _jwks, _jwks_at = None, 0.0, None, 0.0


def issuer() -> str:
    return str(settings.oidc.issuer_url or "").rstrip("/")


def metadata() -> dict[str, Any]:
    """The provider's discovery document, cached for an hour."""
    global _metadata, _metadata_at
    with _lock:
        if _metadata is not None and time.time() - _metadata_at < METADATA_TTL:
            return _metadata
    try:
        response = requests.get(
            issuer() + "/.well-known/openid-configuration", timeout=TIMEOUT
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.error("OIDC discovery failed: %s", exc)
        raise OIDCError(_("The login provider cannot be reached")) from exc
    with _lock:
        _metadata, _metadata_at = data, time.time()
    return data


def _jwk_set(force: bool = False) -> dict[str, Any]:
    global _jwks, _jwks_at
    with _lock:
        if not force and _jwks is not None and time.time() - _jwks_at < METADATA_TTL:
            return _jwks
    try:
        response = requests.get(metadata()["jwks_uri"], timeout=TIMEOUT)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError, KeyError) as exc:
        logger.error("Fetching the OIDC signing keys failed: %s", exc)
        raise OIDCError(_("The login provider cannot be reached")) from exc
    with _lock:
        _jwks, _jwks_at = data, time.time()
    return data


def _signing_key(kid: str | None) -> jwt.PyJWK:
    for force in (False, True):  # refetch once: the provider may have rotated
        keys = jwt.PyJWKSet.from_dict(_jwk_set(force)).keys
        for key in keys:
            if kid is None or key.key_id == kid:
                return key
    raise OIDCError(_("The login token is signed with an unknown key"))


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def start_login(redirect_uri: str) -> LoginStart:
    """The provider URL to send the browser to, plus the values to remember."""
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    params = {
        "response_type": "code",
        "client_id": settings.oidc.client_id,
        "redirect_uri": redirect_uri,
        "scope": settings.oidc.scopes,
        "state": state,
        "nonce": nonce,
        "code_challenge": _pkce_challenge(verifier),
        "code_challenge_method": "S256",
    }
    url = metadata()["authorization_endpoint"] + "?" + urlencode(params)
    return LoginStart(url=url, state=state, nonce=nonce, code_verifier=verifier)


def _exchange_code(code: str, redirect_uri: str, verifier: str) -> dict[str, Any]:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
        "client_id": settings.oidc.client_id,
    }
    auth = None
    if settings.oidc.client_secret:
        auth = (settings.oidc.client_id, settings.oidc.client_secret)
    try:
        response = requests.post(
            metadata()["token_endpoint"], data=data, auth=auth, timeout=TIMEOUT
        )
    except requests.RequestException as exc:
        logger.error("OIDC token request failed: %s", exc)
        raise OIDCError(_("The login provider cannot be reached")) from exc
    if response.status_code != 200:
        logger.warning(
            "OIDC token request rejected (%s): %s",
            response.status_code,
            response.text[:500],
        )
        raise OIDCError(_("The login provider rejected the login"))
    try:
        return response.json()
    except ValueError as exc:
        raise OIDCError(_("The login provider sent an invalid answer")) from exc


def validate_id_token(id_token: str, nonce: str) -> dict[str, Any]:
    """Verify signature, issuer, audience, expiry and nonce of an ID token."""
    try:
        header = jwt.get_unverified_header(id_token)
        algorithm = header.get("alg", "")
        if algorithm not in SIGNING_ALGORITHMS:
            raise OIDCError(_("The login token uses an unsupported signature"))
        key = _signing_key(header.get("kid"))
        claims = jwt.decode(
            id_token,
            key=key,
            algorithms=[algorithm],
            audience=settings.oidc.client_id,
            issuer=metadata().get("issuer", issuer()),
            leeway=CLOCK_SKEW,
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.PyJWTError as exc:
        logger.warning("Invalid OIDC ID token: %s", exc)
        raise OIDCError(_("The login token is invalid")) from exc
    if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
        raise OIDCError(_("The login token does not belong to this login"))
    return claims


def _userinfo(access_token: str) -> dict[str, Any]:
    endpoint = metadata().get("userinfo_endpoint")
    if not endpoint or not access_token:
        return {}
    try:
        response = requests.get(
            endpoint,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        # The ID token already identifies the user; userinfo only adds claims.
        logger.warning("OIDC userinfo request failed: %s", exc)
        return {}
    return data if isinstance(data, dict) else {}


def user_from_claims(claims: dict[str, Any]) -> User:
    oidc = settings.oidc
    username = (
        claims.get(oidc.username_claim)
        or claims.get("preferred_username")
        or claims.get("sub")
    )
    if not username:
        raise OIDCError(_("The login provider did not send a username"))
    groups = claims.get(oidc.groups_claim) or []
    if isinstance(groups, str):
        groups = [groups]
    return User(
        username=str(username),
        name=str(claims.get("name") or ""),
        email=str(claims.get("email") or ""),
        groups=[str(g) for g in groups] if isinstance(groups, list) else [],
        sub=str(claims.get("sub") or ""),
    )


def is_allowed(user: User) -> bool:
    allowed = {g.casefold() for g in settings.oidc.allowed_group_list}
    if not allowed:
        return True
    return any(g.casefold() in allowed for g in user.groups)


def finish_login(code: str, redirect_uri: str, nonce: str, verifier: str) -> User:
    """Exchange the authorization code and return the verified user."""
    tokens = _exchange_code(code, redirect_uri, verifier)
    id_token = tokens.get("id_token")
    if not id_token:
        raise OIDCError(_("The login provider did not send an ID token"))
    claims = validate_id_token(id_token, nonce)
    info = _userinfo(tokens.get("access_token", ""))
    if info and info.get("sub") not in (None, claims["sub"]):
        raise OIDCError(_("The login provider sent inconsistent user data"))
    user = user_from_claims({**claims, **info})
    if not is_allowed(user):
        logger.info("OIDC login refused for %s: not in an allowed group", user.username)
        raise OIDCError(_("Your account may not use this application"))
    return user


def logout_url(post_logout_redirect_uri: str) -> str | None:
    """The provider's end-session URL, if it advertises one."""
    try:
        endpoint = metadata().get("end_session_endpoint")
    except OIDCError:
        return None
    if not endpoint:
        return None
    params = {
        "client_id": settings.oidc.client_id,
        "post_logout_redirect_uri": post_logout_redirect_uri,
    }
    return endpoint + ("&" if "?" in endpoint else "?") + urlencode(params)
