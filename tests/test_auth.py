"""OIDC login, session cookie, middleware and API token.

The whole app runs in-process (httpx ASGI transport) against a fake provider:
discovery, JWKS, token and userinfo requests are answered by `FakeProvider`,
which signs real RS256 ID tokens, so the signature/nonce/audience checks are
exercised for real. Only routes that need no database are hit.
"""

import asyncio
import time
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import auth
from app.main import app
from app.services import oidc
from app.settings import settings

ISSUER = "https://sso.example.com/application/o/bot"
CLIENT_ID = "bot-client"
API_TOKEN = "api-token-with-plenty-of-entropy-0123456789"


class FakeProvider:
    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.claims: dict[str, Any] = {
            "preferred_username": "anna",
            "name": "Anna Muster",
            "email": "anna@example.com",
            "groups": ["Mitglieder"],
        }
        self.userinfo: dict[str, Any] = {}
        self.nonce = ""
        self.algorithm = "RS256"
        self.token_requests: list[dict] = []

    def id_token(self, **overrides: Any) -> str:
        now = int(time.time())
        payload = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": "sub-anna",
            "iat": now,
            "exp": now + 300,
            "nonce": self.nonce,
            **self.claims,
            **overrides,
        }
        if self.algorithm == "HS256":
            return jwt.encode(payload, "client-secret-" * 4, algorithm="HS256")
        return jwt.encode(
            payload, self.key, algorithm="RS256", headers={"kid": "key-1"}
        )

    def jwks(self) -> dict:
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        return {"keys": [{**jwk, "kid": "key-1", "use": "sig", "alg": "RS256"}]}

    def get(self, url: str, **kwargs: Any) -> Mock:
        if url.endswith("/.well-known/openid-configuration"):
            data: dict = {
                "issuer": ISSUER,
                "authorization_endpoint": "https://sso.example.com/authorize/",
                "token_endpoint": "https://sso.example.com/token/",
                "userinfo_endpoint": "https://sso.example.com/userinfo/",
                "jwks_uri": "https://sso.example.com/jwks/",
                "end_session_endpoint": "https://sso.example.com/end-session/",
            }
        elif url.endswith("/jwks/"):
            data = self.jwks()
        elif url.endswith("/userinfo/"):
            data = {"sub": "sub-anna", **self.userinfo}
        else:  # pragma: no cover - test bug
            raise AssertionError(url)
        response = Mock(status_code=200)
        response.json.return_value = data
        response.raise_for_status.return_value = None
        return response

    def post(self, url: str, data: dict, **kwargs: Any) -> Mock:
        self.token_requests.append({"url": url, "data": data, **kwargs})
        response = Mock(status_code=200, text="")
        response.json.return_value = {
            "access_token": "access",
            "id_token": self.id_token(),
            "token_type": "Bearer",
        }
        return response


@pytest.fixture
def provider():
    fake = FakeProvider()
    oidc.reset_cache()
    with (
        patch.object(settings.oidc, "issuer_url", ISSUER),
        patch.object(settings.oidc, "client_id", CLIENT_ID),
        patch.object(settings.oidc, "client_secret", "client-secret"),
        patch.object(settings.oidc, "session_secret", "session-secret"),
        patch.object(settings.oidc, "allowed_groups", ""),
        patch.object(settings, "public_url", "https://bot.example.com"),
        patch.object(settings, "api_token", API_TOKEN),
        patch.object(oidc.requests, "get", side_effect=fake.get),
        patch.object(oidc.requests, "post", side_effect=fake.post),
    ):
        yield fake
    oidc.reset_cache()


async def _request(
    method: str, url: str, cookies: dict | None = None, **kwargs: Any
) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies=cookies,
    ) as client:
        return await client.request(method, url, **kwargs)


def call(method: str, url: str, **kwargs: Any) -> httpx.Response:
    return asyncio.run(_request(method, url, **kwargs))


HTML = {"Accept": "text/html,application/xhtml+xml"}


def login(provider: FakeProvider, next_path: str = "/members") -> httpx.Response:
    """Run the login flow, return the callback response."""
    start = call("GET", f"/auth/login?next={next_path}", headers=HTML)
    assert start.status_code == 302
    query = parse_qs(urlsplit(start.headers["location"]).query)
    provider.nonce = query["nonce"][0]
    flow = start.cookies[auth.FLOW_COOKIE]
    return call(
        "GET",
        f"/auth/callback?code=the-code&state={query['state'][0]}",
        cookies={auth.FLOW_COOKIE: flow},
    )


class TestLoginFlow:
    def test_a_page_without_session_redirects_to_the_login(self, provider):
        response = call("GET", "/members?top=3", headers=HTML)

        assert response.status_code == 302
        assert response.headers["location"] == "/auth/login?next=/members%3Ftop%3D3"

    def test_login_redirects_to_the_provider_with_pkce(self, provider):
        response = call("GET", "/auth/login?next=/rooms", headers=HTML)

        assert response.status_code == 302
        url = urlsplit(response.headers["location"])
        assert url.netloc == "sso.example.com"
        query = parse_qs(url.query)
        assert query["client_id"] == [CLIENT_ID]
        assert query["redirect_uri"] == ["https://bot.example.com/auth/callback"]
        assert query["code_challenge_method"] == ["S256"]
        assert query["scope"] == ["openid profile email groups"]
        assert auth.FLOW_COOKIE in response.cookies

    def test_callback_sets_the_session_and_returns_to_the_page(self, provider):
        response = login(provider, "/rooms")

        assert response.status_code == 302
        assert response.headers["location"] == "/rooms"
        session = response.cookies[auth.SESSION_COOKIE]
        user = auth.user_from_cookie(session)
        assert user is not None
        assert user.username == "anna"
        assert user.name == "Anna Muster"
        assert user.groups == ["Mitglieder"]
        # PKCE verifier and client secret go to the token endpoint.
        request = provider.token_requests[0]
        assert request["data"]["code"] == "the-code"
        assert request["data"]["code_verifier"]
        assert request["auth"] == (CLIENT_ID, "client-secret")

    def test_the_app_knows_the_logged_in_user(self, provider):
        session = login(provider).cookies[auth.SESSION_COOKIE]

        me = call("GET", "/auth/me", cookies={auth.SESSION_COOKIE: session})

        assert me.status_code == 200
        assert me.json()["username"] == "anna"
        assert me.json()["email"] == "anna@example.com"
        assert me.json()["via_token"] is False

    def test_a_session_opens_protected_pages(self, provider):
        session = login(provider).cookies[auth.SESSION_COOKIE]

        response = call(
            "GET",
            "/lang?code=de&next=/rooms",
            headers=HTML,
            cookies={auth.SESSION_COOKIE: session},
        )

        assert response.status_code == 302
        assert response.headers["location"] == "/rooms"

    def test_userinfo_claims_complete_the_id_token(self, provider):
        provider.claims.pop("groups")
        provider.userinfo = {"groups": ["Vorstand"]}

        user = auth.user_from_cookie(login(provider).cookies[auth.SESSION_COOKIE])

        assert user is not None and user.groups == ["Vorstand"]

    def test_wrong_state_is_rejected(self, provider):
        start = call("GET", "/auth/login", headers=HTML)

        response = call(
            "GET",
            "/auth/callback?code=x&state=forged",
            cookies={auth.FLOW_COOKIE: start.cookies[auth.FLOW_COOKIE]},
        )

        assert response.status_code == 400
        assert auth.SESSION_COOKIE not in response.cookies

    def test_missing_flow_cookie_is_rejected(self, provider):
        response = call("GET", "/auth/callback?code=x&state=y")

        assert response.status_code == 400

    def test_provider_error_is_shown_not_retried(self, provider):
        response = call("GET", "/auth/callback?error=access_denied")

        assert response.status_code == 401
        assert "access_denied" in response.text

    def test_wrong_nonce_is_rejected(self, provider):
        start = call("GET", "/auth/login", headers=HTML)
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        provider.nonce = "someone-elses-nonce"

        response = call(
            "GET",
            f"/auth/callback?code=x&state={state}",
            cookies={auth.FLOW_COOKIE: start.cookies[auth.FLOW_COOKIE]},
        )

        assert response.status_code == 403

    def test_symmetric_id_tokens_are_rejected(self, provider):
        provider.algorithm = "HS256"

        assert login(provider).status_code == 403

    def test_users_outside_the_allowed_groups_are_refused(self, provider):
        with patch.object(settings.oidc, "allowed_groups", "Vorstand, Admins"):
            response = login(provider)

        assert response.status_code == 403
        assert auth.SESSION_COOKIE not in response.cookies

    def test_allowed_groups_match_case_insensitively(self, provider):
        with patch.object(settings.oidc, "allowed_groups", "mitglieder"):
            assert login(provider).status_code == 302

    def test_logout_clears_the_session_and_ends_the_provider_session(self, provider):
        response = call("GET", "/auth/logout")

        assert response.status_code == 302
        location = urlsplit(response.headers["location"])
        assert location.netloc == "sso.example.com"
        assert parse_qs(location.query)["post_logout_redirect_uri"] == [
            "https://bot.example.com/auth/logged-out"
        ]
        assert 'nb_session=""' in response.headers["set-cookie"]

    def test_the_logged_out_page_does_not_log_in_again(self, provider):
        assert call("GET", "/auth/logged-out", headers=HTML).status_code == 200


class TestMiddleware:
    def test_health_and_static_stay_public(self, provider):
        assert call("GET", "/health").status_code == 200
        assert call("GET", "/static/app.css").status_code == 200

    def test_api_without_credentials_gets_401(self, provider):
        response = call("GET", "/api/v1/groups", headers=HTML)

        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"

    def test_htmx_requests_redirect_the_whole_page(self, provider):
        response = call(
            "GET",
            "/members/detail?username=anna",
            headers={
                "HX-Request": "true",
                "HX-Current-URL": "https://bot.example.com/members?top=3",
            },
        )

        assert response.status_code == 401
        assert response.headers["hx-redirect"] == (
            "/auth/login?next=/members%3Ftop%3D3"
        )

    def test_the_api_token_opens_every_route(self, provider):
        bearer = {"Authorization": f"Bearer {API_TOKEN}"}

        me = call("GET", "/auth/me", headers=bearer)
        page = call("GET", "/lang?code=de&next=/rooms", headers={**HTML, **bearer})

        assert me.json()["via_token"] is True
        assert page.status_code == 302 and page.headers["location"] == "/rooms"

    def test_a_wrong_token_is_rejected(self, provider):
        response = call(
            "GET", "/api/v1/groups", headers={"Authorization": "Bearer nope"}
        )

        assert response.status_code == 401

    def test_a_tampered_session_is_rejected(self, provider):
        session = login(provider).cookies[auth.SESSION_COOKIE]
        body, _sep, mac = session.rpartition(".")
        forged = auth._b64encode(b'{"username":"admin","exp":9999999999}')

        response = call(
            "GET",
            "/members",
            headers=HTML,
            cookies={auth.SESSION_COOKIE: f"{forged}.{mac}"},
        )

        assert response.status_code == 302

    def test_nothing_is_enforced_without_oidc(self):
        with patch.object(settings.oidc, "issuer_url", None):
            response = call("GET", "/lang?code=de&next=/rooms", headers=HTML)

        assert response.headers["location"] == "/rooms"


class TestSessionCookie:
    def test_expired_sessions_are_rejected(self, provider):
        value = auth.sign({"username": "anna"}, max_age=-1)

        assert auth.user_from_cookie(value) is None

    def test_garbage_is_rejected(self, provider):
        assert auth.user_from_cookie("not-a-cookie") is None
        assert auth.user_from_cookie("a.b") is None
        assert auth.user_from_cookie(None) is None


class TestSafeNext:
    @pytest.mark.parametrize(
        "value", ["https://evil.example", "//evil.example", "/\\evil", "", None]
    )
    def test_foreign_targets_fall_back_to_root(self, value):
        assert auth.safe_next(value) == "/"

    def test_local_paths_pass(self):
        assert auth.safe_next("/members?top=3") == "/members?top=3"


class TestDashboardToken:
    def test_the_api_token_also_opens_the_dashboard_endpoints(self):
        from app.controllers.api import _dashboard_auth_error

        request = Mock()
        request.headers = {"authorization": f"Bearer {API_TOKEN}"}
        with (
            patch.object(settings, "dashboard_api_token", ""),
            patch.object(settings, "api_token", API_TOKEN),
        ):
            assert _dashboard_auth_error(request) is None
            request.headers = {"authorization": "Bearer wrong"}
            assert _dashboard_auth_error(request).status_code == 401


class TestSettings:
    def test_an_empty_issuer_disables_the_login(self):
        from app.settings import OIDCSettings

        oidc_settings = OIDCSettings(issuer_url="", client_id="bot")

        assert oidc_settings.issuer_url is None
        assert not oidc_settings.enabled

    def test_allowed_groups_are_split(self):
        from app.settings import OIDCSettings

        assert OIDCSettings(allowed_groups=" A, ,B ").allowed_group_list == ["A", "B"]
