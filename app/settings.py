import gettext
import locale
import logging
import re
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

import sentry_sdk
from pydantic import BaseModel, HttpUrl, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sentry_sdk.integrations.logging import LoggingIntegration

# Configure logging to suppress verbose HTTP logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

LOCALES_DIR = Path(__file__).parent.parent / "locales"

available_languages = {"de": "Deutsch", "en": "English"}

user_regex = re.compile(r"mention://user/([A-Za-z0-9_.-]+)")


# The active translation catalog is stored in a ContextVar so each request /
# worker thread can have its own language without racing on module globals.
_null_translation = gettext.NullTranslations()
_translations: dict[str, gettext.NullTranslations] = {}
_current_translation: ContextVar[gettext.NullTranslations] = ContextVar(
    "current_translation", default=_null_translation
)


def _(message: str) -> str:
    """Translate a message using the current language setting."""
    return _current_translation.get().gettext(message)


def _n(singular: str, plural: str, n: int) -> str:
    """Translate a message with plural forms using the current language setting."""
    return _current_translation.get().ngettext(singular, plural, n)


def set_language(language: str) -> None:
    """Activate the gettext catalog for `language` in the current context."""
    if language and language in available_languages and language != "en":
        if language not in _translations:
            _translations[language] = gettext.translation(
                "messages",
                localedir=str(LOCALES_DIR),
                languages=[language],
                fallback=True,
            )
        _current_translation.set(_translations[language])
    else:
        _current_translation.set(_null_translation)


def setup_locale() -> None:
    """Set the process-wide locale once at startup (used for date formatting).

    locale.setlocale is process-global and not thread-safe, so unlike the
    gettext catalog it is NOT switched per request.
    """
    locale_str = "de_AT.UTF-8" if settings.default_language == "de" else "en_US.UTF-8"
    try:
        locale.setlocale(locale.LC_ALL, locale_str)
    except locale.Error:
        logging.getLogger(__name__).warning("Locale %s not available", locale_str)


class AuthSettings(BaseModel):
    provider_base_url: Optional[HttpUrl] = None

    # Required to retrieve user avatars from authentik
    authentik_base_url: Optional[HttpUrl] = None
    authentik_token: str = ""

    board_group_name: str = "Vorstand"

    # Only users belonging to this authentik group count as members of the
    # association and are offered in the member overview and user pickers.
    # Set AUTH__MEMBER_GROUP_NAME to an empty string to show every user.
    member_group_name: str = "Mitglieder"

    # This authentik group is kept in sync with the shared mailboxes: it
    # typically grants access to the mail app, so everybody listed on a
    # mailbox is made a member and removed again once their last mailbox is
    # gone. Set AUTH__MAIL_GROUP_NAME to an empty string to disable the sync.
    mail_group_name: str = "Mail"

    @model_validator(mode="after")
    def set_authentik_base_url(self) -> "AuthSettings":
        # Field validators do not run for unset defaults, so the fallback has
        # to happen after the model is built — otherwise deployments that only
        # set AUTH__PROVIDER_BASE_URL end up without an authentik connection.
        if self.authentik_base_url is None:
            self.authentik_base_url = self.provider_base_url
        return self


class RocketchatSettings(BaseModel):
    hook_url: Optional[HttpUrl] = None

    info_channel: str = ""
    error_channel: str = ""

    # user to overwrite all notifications to this user/channel
    channel_overwrite: str = ""


class MailSettings(BaseModel):
    smtp_server: str = ""
    smtp_port: int = 25
    smtp_use_tls: bool = True
    smtp_username: str = ""
    smtp_password: str = ""
    from_address: str = ""
    send_delay_seconds: int = 1

    imap_server: str = ""
    imap_port: int = 143
    imap_use_tls: bool = True
    imap_username: str = ""
    imap_password: str = ""


class MatrixSettings(BaseModel):
    """Connection to a Matrix homeserver for the group chat rooms.

    The whole feature is opt-in: without a homeserver URL *and* an admin
    access token (a normal user token with the right to create rooms works
    too) nothing is created and no request is sent — see `enabled`.
    """

    # e.g. https://matrix.example.com
    homeserver_url: Optional[HttpUrl] = None

    # Access token used for every request (Authorization: Bearer ...).
    admin_token: str = ""

    # Server part of room aliases (#ag-struktur:example.com). This is the
    # homeserver's `server_name`, which is often shorter than the hostname of
    # the client API (matrix.example.com vs example.com) — hence the explicit
    # setting, falling back to the URL's host.
    server_name: str = ""

    # Server part of the user ids that get invited. Defaults to server_name;
    # set it when the association's accounts live on another server.
    user_domain: str = ""

    # Optional prefix for every generated room alias, e.g. "thd-" turns
    # "AG Struktur" into #thd-ag-struktur:example.com.
    room_prefix: str = ""

    @model_validator(mode="after")
    def set_domains(self) -> "MatrixSettings":
        if not self.server_name and self.homeserver_url:
            self.server_name = self.homeserver_url.host or ""
        if not self.user_domain:
            self.user_domain = self.server_name
        return self

    @property
    def enabled(self) -> bool:
        """Whether the group chat room sync should run at all."""
        return bool(self.homeserver_url and self.admin_token and self.server_name)


class NextcloudSettings(BaseModel):
    base_url: Optional[HttpUrl] = None
    admin_username: str = ""
    admin_password: str = ""

    collectives_id: int = 1
    configuration_page_id: int = 15158708
    configuration_page_name: str = "Bot-Config"

    timeline_page_name: str = "Timeline"


class OIDCSettings(BaseModel):
    """Login through an OpenID Connect provider (e.g. authentik).

    Opt-in: as long as `issuer_url` and `client_id` are unset the app keeps
    relying on the single-sign-on proxy in front of it and does not check
    logins itself. Once enabled, every page redirects visitors without a
    session to the provider; a user who is already signed in there comes
    straight back without seeing a login form.
    """

    # The provider's issuer, e.g. https://auth.example.com/application/o/bot/
    # (`<issuer>/.well-known/openid-configuration` must exist).
    issuer_url: Optional[HttpUrl] = None
    client_id: str = ""
    # Empty for a public client; PKCE is used either way.
    client_secret: str = ""
    scopes: str = "openid profile email groups"

    # Claim holding the username: authentik's `preferred_username` is the
    # same handle the rest of the bot uses (`NCUser.authentik_username`).
    username_claim: str = "preferred_username"
    groups_claim: str = "groups"

    # Comma-separated list of provider groups allowed to log in. Empty lets
    # in everybody the provider authenticates for this client.
    allowed_groups: str = ""

    # Key for signing the session cookie. Falls back to a value derived
    # from the client secret; set it explicitly for a public client, or
    # sessions do not survive a restart.
    session_secret: str = ""
    session_max_age_hours: int = 12

    @field_validator("issuer_url", mode="before")
    @classmethod
    def empty_issuer_is_unset(cls, value: object) -> object:
        # compose files pass unset variables as '' — that means "disabled".
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def enabled(self) -> bool:
        return bool(self.issuer_url and self.client_id)

    @property
    def allowed_group_list(self) -> list[str]:
        return [g.strip() for g in self.allowed_groups.split(",") if g.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_nested_delimiter="__")

    sentry_dsn: str = ""
    sentry_sample_rate: float = 1.0
    sentry_logs: bool = True

    timezone: str = "Europe/Berlin"
    locale: str = "de_AT.UTF-8"

    name: str = "Nextcloud-Bot"
    default_language: str = "de"

    log_level: str = "INFO"

    # SQLite database location (async driver required by Edgy/databasez)
    database_url: str = "sqlite+aiosqlite:///data/nextcloud_bot.db"

    # Optional override for the avatar storage folder. When set (env var
    # AVATAR_FOLDER) this takes precedence over the bot-config page's
    # avatare.avatar_folder value, since the path is an infrastructure
    # concern (it must match the container's volume mount).
    avatar_folder: Optional[str] = None

    # While both a Matrix homeserver and a Rocket.Chat webhook are
    # configured, send every notification to both instead of using
    # Rocket.Chat only as a fallback — so a migration can run with the old
    # chat still live. Set NOTIFY_DUAL_SEND=false to go back to
    # "Matrix first, Rocket.Chat only when Matrix cannot deliver".
    notify_dual_send: bool = True

    # Redirect *every* notification to this channel or user, whichever
    # backend it would go out through (env var NOTIFY_CHANNEL_OVERWRITE).
    # For testing a deployment without messaging the whole association:
    # "@max.mueller" sends everything as a direct message to that user,
    # "bot-test" sends everything to that one channel. Takes precedence over
    # the bot-config page's notifier.channel_overwrite.
    notify_channel_overwrite: str = ""

    # Folder for protocol attachments (env var MEDIA_FOLDER). Files are
    # stored as YYYY/MM/DD/<page-id>/attachments/<folder-id>/<name> so old
    # attachments can easily be pruned by date when space runs low.
    media_folder: str = "/data/media"

    # Where the bot publishes the desired mailbox state for the host-side
    # provisioner (env var MAILBOX_STATE_FILE). Must be on a volume the host
    # can read, e.g. /data/mailboxes.json -> /mnt/thd-data/log/data/...
    mailbox_state_file: str = "/data/mailboxes.json"

    # Public base URL of this deployment (env var PUBLIC_URL), e.g.
    # https://log.example.com. Used to build absolute links in the dashboard
    # API; without it the links stay relative (`/protocols/1/view`).
    public_url: str = ""

    # Shared secret of the read-only dashboard API (env var
    # DASHBOARD_API_TOKEN): `/api/v1/decisions` and `/api/v1/protocols`
    # answer only requests carrying `Authorization: Bearer <token>`, so the
    # dashboard backend can call the bot on its internal address without
    # going through the SSO proxy. Empty disables those two endpoints.
    dashboard_api_token: str = ""

    # Bearer token with read access to everything (env var API_TOKEN):
    # every `/api/v1/` endpoint (the dashboard ones included) and, while the
    # OIDC login is enabled, every other page and JSON endpoint as well, so
    # scripts can read the data without a browser login. Empty disables it.
    api_token: str = ""

    auth: AuthSettings = AuthSettings()
    oidc: OIDCSettings = OIDCSettings()
    nextcloud: NextcloudSettings = NextcloudSettings()
    matrix: MatrixSettings = MatrixSettings()
    rocketchat: RocketchatSettings = RocketchatSettings()
    mailinglist: MailSettings = MailSettings()


settings = Settings()


def sentry_init_options() -> dict:
    """Build the keyword arguments for ``sentry_sdk.init``.

    Kept separate from :func:`init_sentry` so a test can hand the options to
    the installed SDK without actually initializing it. Sentry rejects
    unknown options with a ``TypeError``, which at import time used to take
    down the whole app (see sentry-sdk 3.x's removal of ``send_default_pii``
    and ``enable_logs``).
    """
    return {
        "dsn": settings.sentry_dsn,
        # ``send_default_pii`` was removed in sentry-sdk 3.x. Its
        # ``data_collection`` defaults collect a comparable amount of data,
        # so there is nothing to pass here anymore.
        # Set traces_sample_rate to 1.0 to capture 100% of spans.
        "traces_sample_rate": settings.sentry_sample_rate,
        # ``enable_logs`` was removed in 3.x too; capturing stdlib log records
        # as Sentry logs is now opt-in through this integration.
        "integrations": [LoggingIntegration()] if settings.sentry_logs else [],
    }


def init_sentry() -> None:
    if not settings.sentry_dsn:
        return
    sentry_sdk.init(**sentry_init_options())


init_sentry()

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
