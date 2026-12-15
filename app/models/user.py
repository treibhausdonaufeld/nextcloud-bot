import logging
import re
from typing import ClassVar, Dict, Iterable, List, Set

import edgy
import requests
from pydantic import BaseModel, Field, field_validator

from app.models.base import BaseDBModel
from app.services.config import bot_config
from app.settings import settings

logger = logging.getLogger(__name__)

# "Simone-Veil-Gasse 7/33, 1210 Wien" -> "33". The Top is what follows the
# first "/" in the address line; the postal code/city after the comma is not
# part of it.
_TOP_RE = re.compile(r"/([^,]+)")


def extract_top(address: str) -> str:
    """Return the Top number from a Nextcloud address, or "".

    Accepts the full address as stored in Nextcloud ("Simone-Veil-Gasse
    7/33, 1210 Wien") as well as a bare "Street 7/33". A leading "Top" is
    dropped so a hand-written "7/Top 33" matches the configured rooms.
    """
    match = _TOP_RE.search(address or "")
    if not match:
        return ""
    top = match.group(1).strip()
    if top.lower().startswith("top "):
        top = top[4:].strip()
    return top


class OCSUser(BaseModel):
    """User payload as returned by the Nextcloud OCS users API."""

    model_config = {"populate_by_name": True, "extra": "ignore"}

    id: str = ""
    email: str = ""
    address: str = ""
    phone: str = ""

    displayname: str | None = Field(None, alias="displayname")

    # login / metadata
    enabled: bool = True
    last_login: int | None = Field(None, alias="lastLogin")
    backend: str | None = None

    quota: dict | None = None

    additional_mail: List[str] = Field(default_factory=list)

    groups: List[str] = Field(default_factory=list)
    language: str | None = None
    locale: str | None = None

    @field_validator("email", "address", "phone", mode="before")
    @classmethod
    def none_to_empty_string(cls, v):
        """A profile field that is not filled in yet comes back as null.

        Nextcloud returns `"email": null` (and the same for address/phone) for
        freshly created or not-yet-completed accounts, which used to abort the
        whole user sync with a pydantic validation error.
        """
        return v if v is not None else ""

    @field_validator("groups", "additional_mail", mode="before")
    @classmethod
    def none_to_empty_list(cls, v):
        """Same for the list fields, which can be null instead of []."""
        return v if v is not None else []

    @field_validator("quota", mode="before")
    @classmethod
    def convert_empty_list_to_none(cls, v):
        """Handle API quirk where empty quota comes as [] instead of {} or null."""
        if isinstance(v, list) and not v:
            return None
        return v


class NCUser(BaseDBModel):
    username: str = edgy.CharField(max_length=255, unique=True)
    email: str = edgy.CharField(max_length=255, default="")
    displayname: str = edgy.CharField(max_length=255, default="")
    # Address line from Nextcloud ("Simone-Veil-Gasse 7/33, 1210 Wien") and
    # the Top extracted from it ("33"). The Top places a member on a floor and
    # in the room directory; the address itself is kept for reference.
    address: str = edgy.CharField(max_length=255, default="")
    top: str = edgy.CharField(max_length=32, default="")
    # Phone number from the Nextcloud profile, shown in the member dialog.
    phone: str = edgy.CharField(max_length=64, default="")
    enabled: bool = edgy.BooleanField(default=True)
    groups: List[str] = edgy.JSONField(default=list)
    language: str | None = edgy.CharField(max_length=16, null=True)
    last_login: int | None = edgy.BigIntegerField(null=True)
    # authentik username (e.g. "fabian.helm"); the Nextcloud username above
    # is the authentik uuid, but Rocket.Chat knows users by this name
    authentik_username: str = edgy.CharField(max_length=255, default="")
    # names of the authentik groups the user belongs to; membership in
    # `settings.auth.member_group_name` decides who counts as a member
    authentik_groups: List[str] = edgy.JSONField(default=list)

    natural_key_fields = ("username",)

    class Meta:
        tablename = "users"

    def __str__(self) -> str:
        name_parts = self.displayname.split() if self.displayname else []
        return (
            f"{name_parts[0]} {name_parts[1][0]}."
            if len(name_parts) >= 2
            else self.displayname or self.username
        )

    @property
    def mention(self) -> str:
        return f"mention://user/{self.username}"

    @property
    def chat_username(self) -> str:
        """Rocket.Chat handle: the authentik username when known."""
        return self.authentik_username or self.username

    @property
    def top_display(self) -> str:
        """Human readable Top ("Top 33"), or an empty string."""
        return f"Top {self.top}" if self.top else ""

    def apply_ocs(self, ocs: OCSUser, keep_displayname: bool = False) -> None:
        """Copy the Nextcloud profile onto this user.

        With `keep_displayname` a stored name is left alone: authentik is
        the source of truth for full names, and overwriting it here would
        only flip the row back and forth until the authentik sync ran.
        """
        self.email = ocs.email or ""
        if not (keep_displayname and self.displayname):
            self.displayname = ocs.displayname or ""
        self.address = ocs.address or ""
        self.top = extract_top(self.address)
        self.phone = ocs.phone or ""
        self.enabled = ocs.enabled
        self.groups = ocs.groups
        self.language = ocs.language
        self.last_login = ocs.last_login


class NCUserList:
    """Load list of Nextcloud users"""

    USER_LIST_URL = "/ocs/v2.php/cloud/users/details"
    AUTHENTIK_USERS_URL = "/api/v3/core/users/"

    # Class-level cache shared across all instances
    _cached_users: Dict[str, NCUser] | None = None

    users: Dict[str, NCUser]

    def __init__(self):
        # Use cached users if available, otherwise load from database
        if NCUserList._cached_users is not None:
            self.users = NCUserList._cached_users
        else:
            self.load_users()

    def __getitem__(self, username: str) -> NCUser:
        return self.users[username]

    def load_users(self):
        self.users = {u.username: u for u in NCUser.fetch(limit=10000)}
        # Update the class-level cache
        NCUserList._cached_users = self.users

    def get_user_by_uid(self, uid: str) -> NCUser | None:
        """Get a user by their uid."""
        return self.users.get(uid, None)

    def get_user_by_email(self, email: str) -> NCUser | None:
        """Get the first user whose mail address matches (case-insensitive)."""
        email = (email or "").lower()
        if not email:
            return None
        return next(
            (u for u in self.users.values() if u.email and u.email.lower() == email),
            None,
        )

    def resolve_user(self, identifier: str) -> NCUser | None:
        """Resolve a user by uid, authentik username, email or display name.

        Returns None when nothing matches or when a display name is ambiguous
        (several users share it), so a wrong entry cannot silently target the
        wrong person.
        """
        identifier = (identifier or "").strip()
        if not identifier:
            return None
        if identifier in self.users:
            return self.users[identifier]

        lower = identifier.lower()
        for user in self.users.values():
            if user.authentik_username and user.authentik_username.lower() == lower:
                return user
        by_email = self.get_user_by_email(identifier)
        if by_email is not None:
            return by_email

        matches = [
            u
            for u in self.users.values()
            if u.displayname and u.displayname.lower() == lower
        ]
        exact = [u for u in matches if u.displayname == identifier]
        if len(exact) == 1:
            return exact[0]
        if len(matches) == 1:
            return matches[0]
        return None

    def display_name(self, username: str) -> str:
        """Full display name of a user, falling back to the raw username."""
        user = self.users.get(username)
        return (user.displayname if user else "") or username

    def display_names(self, usernames: List[str]) -> List[str]:
        """Full display names for a list of usernames (order preserved)."""
        return [self.display_name(username) for username in usernames]

    def chat_username(self, username: str) -> str:
        """Rocket.Chat handle for a Nextcloud username (authentik uuid).

        Falls back to the given username when the user or their authentik
        username is unknown.
        """
        user = self.users.get(username)
        return user.chat_username if user else username

    def update_from_nextcloud(self):
        response = requests.get(
            f"{settings.nextcloud.base_url}{self.USER_LIST_URL}",
            auth=(settings.nextcloud.admin_username, settings.nextcloud.admin_password),
            headers={"OCS-APIRequest": "true", "Accept": "application/json"},
        )

        if response.status_code != 200:
            logger.error(
                "User data could not be fetched, response was %s", response.text
            )

        # Get current users from Nextcloud
        nextcloud_users = response.json()["ocs"]["data"]["users"]
        nextcloud_usernames = set(nextcloud_users.keys())

        # Get current users from the database
        current_usernames = {u.username for u in self.get_enabled_users()}

        # Full names come from authentik (see `_apply_authentik_data`); keep a
        # name it already set instead of resetting it to Nextcloud's.
        authentik_enabled = bool(
            settings.auth.authentik_base_url and settings.auth.authentik_token
        )

        # Save/update users from Nextcloud
        for username, user_data in nextcloud_users.items():
            if "id" in user_data:
                user_data["nextcloud_id"] = user_data.pop("id")
            try:
                ocs_user = OCSUser(**user_data)
                user = NCUser.fetch_one(username=username) or NCUser(username=username)
                user.apply_ocs(
                    ocs_user,
                    keep_displayname=authentik_enabled
                    and bool(user.authentik_username),
                )
                user.store()
            except Exception:
                # One half-provisioned account (e.g. a null profile field or a
                # transient write error) must not abort the whole iteration —
                # that would also skip the authentik sync and page parsing.
                # The next run retries this user.
                logger.exception("Failed to sync user %s, skipping", username)
                continue
            logger.debug("Saved user %s", username)

        # Mark users that no longer exist in Nextcloud as disabled — except
        # those loaded from authentik because of their group membership (e.g.
        # minors without a Nextcloud account): they have no Nextcloud row at
        # all, so keep them enabled while one of their stored groups still
        # asks for it.
        users_to_disable = current_usernames - nextcloud_usernames
        if settings.auth.authentik_base_url and settings.auth.authentik_token:
            sync_groups = set(NCUserList.authentik_sync_groups())
            if sync_groups:
                users_to_disable = {
                    username
                    for username in users_to_disable
                    if not sync_groups.intersection(
                        self.users[username].authentik_groups or []
                    )
                }
        for username in users_to_disable:
            user = self.users[username]
            user.enabled = False
            user.store()
            logger.info(
                "Marked user %s as disabled (no longer exists in Nextcloud)",
                username,
            )

        # Refresh cache after updating from Nextcloud
        self.load_users()

        # Enrich with authentik usernames (used as the Rocket.Chat handle)
        self.update_from_authentik()

    def update_from_authentik(self) -> None:
        """Store each user's authentik username, groups and address.

        The Nextcloud username is the authentik uuid; chat DMs must be
        addressed to the authentik username (e.g. "fabian.helm") instead.
        The group names come from the same payload and drive `is_member()`,
        and the user's `attributes.address` fills in an address Nextcloud does
        not have. Fetches the authentik user list in bulk and updates changed
        rows.

        Users in one of the configured `authentik_sync_groups()` are loaded
        even when Nextcloud does not know them (see `authentik_sync_groups`).
        """
        if not settings.auth.authentik_base_url or not settings.auth.authentik_token:
            logger.debug("authentik not configured, skipping username sync")
            return

        base = str(settings.auth.authentik_base_url).rstrip("/")
        headers = {
            "Authorization": f"Bearer {settings.auth.authentik_token}",
            "Accept": "application/json",
        }

        authentik_users: Dict[str, dict] = {}
        page = 1
        while True:
            try:
                response = requests.get(
                    base + self.AUTHENTIK_USERS_URL,
                    headers=headers,
                    params={"page": page, "page_size": 500},
                    timeout=90,
                )
                response.raise_for_status()
            except Exception as e:
                logger.warning("Failed to fetch authentik users (page %d): %s", page, e)
                return

            data = response.json()
            for result in data.get("results", []):
                uuid = result.get("uuid")
                if uuid:
                    authentik_users[uuid] = result

            next_page = data.get("pagination", {}).get("next") or 0
            if next_page <= page:
                break
            page = next_page

        updated = 0
        for user in self.users.values():
            data_for_user = authentik_users.get(user.username)
            if data_for_user is None:
                continue
            if self._apply_authentik_data(user, data_for_user):
                user.store()
                updated += 1
        if updated:
            logger.info("Updated authentik data for %d users", updated)

        # Users that only exist in authentik (e.g. minors without a Nextcloud
        # account): load them when one of their groups asks for it. Resolve
        # the configured groups lazily so the common case (nobody missing)
        # never touches the bot-config page.
        candidates = [
            (uuid, data_for_user)
            for uuid, data_for_user in authentik_users.items()
            if uuid not in self.users
            and data_for_user.get("is_active", True)
            and ("groups_obj" in data_for_user)
        ]
        if not candidates:
            return

        sync_groups = set(self.authentik_sync_groups())
        if not sync_groups:
            return

        created = 0
        for uuid, data_for_user in candidates:
            groups = self._authentik_group_names(data_for_user)
            if not sync_groups.intersection(groups):
                continue
            user = NCUser(username=uuid, enabled=True)
            self._apply_authentik_data(user, data_for_user)
            user.store()
            self.users[uuid] = user
            created += 1
        if created:
            logger.info("Loaded %d users from authentik groups", created)

    @staticmethod
    def _authentik_group_names(data: dict) -> List[str]:
        """Sorted group names from an authentik user payload."""
        return sorted(
            group["name"]
            for group in (data.get("groups_obj") or [])
            if isinstance(group, dict) and group.get("name")
        )

    @staticmethod
    def _authentik_address(data: dict) -> str:
        """The `address` custom attribute of an authentik user, or ""."""
        attributes = data.get("attributes")
        if not isinstance(attributes, dict):
            return ""
        address = attributes.get("address")
        return str(address).strip() if address else ""

    def _apply_authentik_data(self, user: NCUser, data: dict) -> bool:
        """Apply an authentik user payload to `user`; return whether it changed.

        authentik always updates the username, the group memberships and the
        full name (whenever it has one). For mail and address Nextcloud stays
        the source of truth and authentik only fills the gaps.
        """
        changed = False

        authentik_username = data.get("username") or ""
        if authentik_username and authentik_username != user.authentik_username:
            user.authentik_username = authentik_username
            changed = True

        # `groups_obj` is only present when authentik serializes the full
        # user; skip the key entirely rather than storing an empty list that
        # would drop everyone out of the member list.
        if "groups_obj" in data:
            groups = self._authentik_group_names(data)
            if groups != list(user.authentik_groups):
                user.authentik_groups = groups
                changed = True

        # Nextcloud has no address for this user (or no account at all): fall
        # back to the custom `address` attribute maintained in authentik.
        if not (user.address or "").strip():
            address = self._authentik_address(data)
            if address:
                user.address = address
                user.top = extract_top(address)
                changed = True

        name = (data.get("name") or "").strip()
        if name and name != user.displayname:
            user.displayname = name
            changed = True

        if not user.email and data.get("email"):
            user.email = data["email"]
            changed = True

        return changed

    def mails_for_group(self, group_name: str) -> Set[str]:
        """
        Return mail addresses for all users in a single group
        Can be either member of Group or nextcloud group specified on user
        """
        from app.models.group import Group

        user_emails: Set[str] = set()

        try:
            group = Group.get_by_name(group_name)
            user_emails |= {
                self.users[username].email
                for username in group.all_members
                if username in self.users
            }
        except ValueError:
            pass

        user_emails |= {u.email for u in self.users.values() if group_name in u.groups}

        return user_emails

    def mails_for_groups(self, group_names: List[str]) -> Set[str]:
        """Return the combined mail addresses for a list of groups."""
        user_emails: Set[str] = set()

        for name in group_names:
            user_emails |= self.mails_for_group(name)

        return user_emails

    def get_all_usernames(self) -> List[str]:
        """Return all usernames."""
        return sorted(self.users.keys())

    def get_enabled_users(self) -> List[NCUser]:
        """Return all users that are currently enabled."""
        return [u for u in self.users.values() if u.enabled]

    def get_enabled_usernames(self) -> List[str]:
        """Return usernames for users that are currently enabled."""
        return [
            u.username
            for u in sorted(self.get_enabled_users(), key=lambda u: u.displayname or "")
        ]

    # `(bot_config object, resolved group names)`. The bot config is cached by
    # LazyBotConfig anyway, so resolving it once keeps membership checks from
    # touching the config page (and its retries) for every user.
    _required_groups_cache: ClassVar[tuple[object, List[str]] | None] = None
    _sync_groups_cache: ClassVar[tuple[object, List[str]] | None] = None

    @classmethod
    def required_authentik_groups(cls) -> List[str]:
        """Authentik groups that decide who counts as a member.

        `organisation.authentik_group_membership_required` on the bot-config
        page wins; while it is empty (e.g. on an older config page) the legacy
        `AUTH__MEMBER_GROUP_NAME` setting is used, so existing deployments keep
        their previous behaviour. An empty list on both means "no filter".
        """
        source = bot_config
        cached = NCUserList._required_groups_cache
        if cached is not None and cached[0] is source:
            return list(cached[1])

        try:
            raw_groups = source.organisation.authentik_group_membership_required
            groups = list(raw_groups or [])
        except Exception:
            # The config page is not reachable (yet); fall back to the env var
            # instead of turning the filter off.
            groups = []

        names = [
            name.strip() for name in groups if isinstance(name, str) and name.strip()
        ]
        if not names:
            legacy = (settings.auth.member_group_name or "").strip()
            names = [legacy] if legacy else []

        NCUserList._required_groups_cache = (source, list(names))
        return list(names)

    @classmethod
    def authentik_sync_groups(cls) -> List[str]:
        """Authentik groups whose members are loaded even without Nextcloud.

        `organisation.authentik_user_sync_groups` on the bot-config page; the
        defaults ("Mitglieder", "Minderjährige") load every member and minor,
        including people who have no Nextcloud account. An explicitly empty
        list loads Nextcloud users only.
        """
        source = bot_config
        cached = NCUserList._sync_groups_cache
        if cached is not None and cached[0] is source:
            return list(cached[1])

        try:
            raw_groups = source.organisation.authentik_user_sync_groups
            names = [
                name.strip()
                for name in raw_groups
                if isinstance(name, str) and name.strip()
            ]
        except Exception:
            # The config page is not reachable (yet): fall back to the
            # documented defaults instead of loading nobody.
            from app.services.config import OrganisationConfig

            names = list(OrganisationConfig().authentik_user_sync_groups)

        NCUserList._sync_groups_cache = (source, list(names))
        return list(names)

    @staticmethod
    def member_filter_configured() -> bool:
        """Whether the settings ask for membership to be restricted.

        Off when no group is configured or when authentik is not connected at
        all — without it there is no group data to filter on.
        """
        return bool(
            NCUserList.required_authentik_groups() and settings.auth.authentik_base_url
        )

    def member_filter_enabled(self) -> bool:
        """Whether the member filter can actually be applied.

        Group memberships arrive with the authentik sync, so right after the
        column was added (or while the sync fails) nobody would qualify. Rather
        than showing an empty member list, fall back to "everyone is a member"
        until at least one user has group data.
        """
        if not self.member_filter_configured():
            return False
        return any(u.authentik_groups for u in self.users.values())

    def is_member(self, user: NCUser) -> bool:
        """Whether the user belongs to a configured authentik member group."""
        if not self.member_filter_enabled():
            return True
        groups = set(user.authentik_groups or [])
        return any(name in groups for name in NCUserList.required_authentik_groups())

    def filter_members(self, usernames: Iterable[str]) -> List[str]:
        """Keep the usernames that count as members, preserving their order.

        Used where a list of names comes from a wiki page (e.g. the members of
        a group): people who are disabled or not in a required authentik group
        are left out, and so are names the user sync does not know at all.
        """
        members: List[str] = []
        for username in usernames:
            user = self.users.get(username)
            if user is not None and user.enabled and self.is_member(user):
                members.append(username)
        return members

    def get_member_users(self) -> List[NCUser]:
        """Enabled users that belong to the configured member group."""
        return [u for u in self.get_enabled_users() if self.is_member(u)]

    def get_member_usernames(self) -> List[str]:
        """Usernames of the members, ordered by display name."""
        return [
            u.username
            for u in sorted(self.get_member_users(), key=lambda u: u.displayname or "")
        ]

    def get_all_emails(self) -> Set[str]:
        """Return mail addresses for all users."""
        return {u.email.lower() for u in self.users.values() if u.email}
