"""Read-only view of the current organisation for external tools.

The external API intentionally exposes only the *present*: the active `Group`
rows (which mirror the current wiki pages) and the usernames they list today.
The `GroupRole` and `MemberLeave` history tables are never consulted, and
retired groups keep their last known membership internally but are left out
here.

Two shapes are built from the same data, so an external tool can pick the
direction that suits it:

- :func:`groups_payload` groups the members by group (and carries the parent
  group and the primary Matrix room of every group);
- :func:`members_payload` groups the groups by member (and includes members
  without any current group).

:func:`rooms_payload` additionally exposes the room directory (`floor_config`)
with each room's emoji, the residents of each Top and the groups responsible
for each room, built from the same join as the `/rooms` page.
"""

import logging
import re
from collections import defaultdict
from datetime import UTC, date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.models import CollectivePage, Decision, Group, NCUserList, Protocol
from app.models.group_role import ROLE_FIELDS, ROLES
from app.services.matrix import matrix_enabled
from app.services.matrix_rooms import group_channels, room_alias
from app.models.kv import get_state, set_state
from app.services.rooms import floor_rows
from app.settings import settings
from app.textnorm import strip_markdown, strip_mentions

RoleName = Literal["coordination", "delegate", "member"]
RoomKind = Literal["community", "private"]
RoomFilter = Literal["all", "community", "private"]
ROOM_FILTERS: tuple[str, ...] = ("all", "community", "private")


class GroupMembership(BaseModel):
    """The role a member holds in one group."""

    username: str = Field(description="Nextcloud uid (the Nextcloud username)")
    authentik_username: str = Field(
        default="",
        description="authentik username/handle, when known (falls back to an empty string)",
    )
    displayname: str = Field(
        description="Human readable name, falling back to the username"
    )
    top: str = Field(
        default="",
        description='Top number from the Nextcloud address ("33" for '
        '"Simone-Veil-Gasse 7/33"), or an empty string',
    )
    role: RoleName = Field(
        description="Role in this group: `coordination`, `delegate` or `member`"
    )


class GroupWithMembers(BaseModel):
    name: str
    emoji: str = Field(
        default="",
        description="Emoji of the group's Collectives page, or an empty string",
    )
    parent_group: str | None = Field(
        default=None,
        description="Name of the parent group, or null for a top-level group",
    )
    matrix_room: str = Field(
        default="",
        description="Alias of the group's primary Matrix room "
        '("#ag-struktur:example.com"), or an empty string when Matrix chat '
        "is not configured",
    )
    members: list[GroupMembership]


class GroupsResponse(BaseModel):
    generated_at: str = Field(description="ISO 8601 timestamp of this snapshot (UTC)")
    groups: list[GroupWithMembers]


class MemberGroup(BaseModel):
    name: str
    emoji: str = Field(
        default="",
        description="Emoji of the group's Collectives page, or an empty string",
    )
    parent_group: str | None = Field(
        default=None,
        description="Name of the parent group, or null for a top-level group",
    )
    role: RoleName = Field(
        description="Role the member holds in this group: `coordination`, `delegate` or `member`"
    )


class MemberWithGroups(BaseModel):
    username: str = Field(description="Nextcloud uid (the Nextcloud username)")
    authentik_username: str = Field(
        default="",
        description="authentik username/handle, when known (falls back to an empty string)",
    )
    authentik_groups: list[str] = Field(
        default_factory=list,
        description="Names of the authentik groups the user belongs to, e.g. "
        '["Mitglieder"] or ["Mitglieder", "Vorstand"] (empty when unknown)',
    )
    displayname: str = Field(
        description="Human readable name, falling back to the username"
    )
    top: str = Field(
        default="",
        description='Top number from the Nextcloud address ("33" for '
        '"Simone-Veil-Gasse 7/33"), or an empty string',
    )
    groups: list[MemberGroup]


class MembersResponse(BaseModel):
    generated_at: str = Field(description="ISO 8601 timestamp of this snapshot (UTC)")
    members: list[MemberWithGroups]


def _snapshot_time() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _active_groups() -> list[Group]:
    """Current groups, ordered by name (retired groups are not exported)."""
    return sorted(
        Group.active_cached(), key=lambda group: (group.name.casefold(), group.name)
    )


def _user_fields(user_list: NCUserList, username: str) -> dict[str, str]:
    user = user_list.get_user_by_uid(username)
    return {
        "username": username,
        "authentik_username": (user.authentik_username if user else "") or "",
        "displayname": (user.displayname if user else "") or username,
        "top": (getattr(user, "top", "") if user else "") or "",
    }


def _authentik_groups(user_list: NCUserList, username: str) -> list[str]:
    """Names of the authentik groups the user belongs to (empty if unknown)."""
    user = user_list.get_user_by_uid(username)
    return list(user.authentik_groups or []) if user else []


def _association_usernames(user_list: NCUserList) -> set[str]:
    """Enabled users that belong to the association, members or not.

    That is everybody passing the member filter plus everyone in one of the
    authentik groups the user sync loads from (`authentik_user_sync_groups`,
    by default "Mitglieder" and "Minderjährige"). The latter is what puts
    minors without a Nextcloud account into this view even though the
    `/members` page deliberately lists full members only.
    """
    usernames = {user.username for user in user_list.get_member_users()}
    sync_groups = set(NCUserList.authentik_sync_groups())
    if sync_groups:
        usernames |= {
            user.username
            for user in user_list.get_enabled_users()
            if sync_groups.intersection(user.authentik_groups or [])
        }
    return usernames


def _primary_matrix_room(group: Group) -> str:
    """Alias of the room named after the group, or "" when Matrix is unset.

    Every active group gets one public room derived from its name
    (`"AG Struktur"` -> `#ag-struktur:<server>`, see
    `app.services.matrix_rooms.channels_for`); the extra channels of its page
    come behind it. Without a configured homeserver no such room exists, so
    the field stays empty rather than pointing at nothing.
    """
    if not matrix_enabled():
        return ""

    # The group's own room comes first, the extra page channels behind it.
    channels = group_channels(group)
    return room_alias(channels[0]) if channels else ""


def _assignments(group: Group) -> list[tuple[str, str]]:
    """Current (username, role) pairs of a group, deduplicated by seniority.

    The parsed group fields are already disjoint (members excludes
    coordination/delegates), but an old or hand-edited row could name somebody
    twice. Keeping the first hit means the more senior role wins.
    """
    seen: dict[str, str] = {}
    for role in ROLES:
        field = ROLE_FIELDS[role]
        for username in getattr(group, field, []) or []:
            seen.setdefault(username, role)
    return list(seen.items())


def groups_payload() -> dict[str, Any]:
    """All active groups with the members and roles they currently have."""
    user_list = NCUserList()
    groups: list[dict[str, Any]] = []

    for group in _active_groups():
        members = [
            {**_user_fields(user_list, username), "role": role}
            for username, role in _assignments(group)
        ]
        members.sort(
            key=lambda member: (
                ROLES.index(member["role"]),
                member["displayname"].casefold(),
                member["username"],
            )
        )
        groups.append(
            {
                "name": group.name,
                "emoji": getattr(group, "emoji", "") or "",
                "parent_group": group.parent_group or None,
                "matrix_room": _primary_matrix_room(group),
                "members": members,
            }
        )

    return {"generated_at": _snapshot_time(), "groups": groups}


def members_payload(authentik_group: str = "") -> dict[str, Any]:
    """All association users with the groups and roles they currently hold.

    The list covers the member-filtered users plus everybody in the authentik
    groups the user sync loads from, so minors who are deliberately not on
    `/members` are included here. Members without any group are included with
    an empty list, and so is anybody who still appears on a current group page
    even if they are not in the configured authentik member group (e.g. an
    external delegate) — the two API views then always describe the same
    membership.

    `authentik_group` restricts the list to users who belong to that authentik
    group, e.g. ``Mitglieder`` for full members only or ``Minderjährige`` for
    the minors. Matching is case-insensitive; an unknown group yields an empty
    list.
    """
    user_list = NCUserList()
    assignments: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for group in _active_groups():
        for username, role in _assignments(group):
            assignments[username].append(
                {
                    "name": group.name,
                    "emoji": getattr(group, "emoji", "") or "",
                    "parent_group": group.parent_group or None,
                    "role": role,
                }
            )

    usernames = _association_usernames(user_list) | set(assignments)
    wanted_group = (authentik_group or "").strip().casefold()

    rows: list[dict[str, Any]] = []
    for username in usernames:
        user_groups = _authentik_groups(user_list, username)
        if wanted_group and wanted_group not in {
            name.casefold() for name in user_groups
        }:
            continue
        user = _user_fields(user_list, username)
        groups = sorted(
            assignments.get(username, []),
            key=lambda entry: (entry["name"].casefold(), entry["name"]),
        )
        rows.append({**user, "authentik_groups": user_groups, "groups": groups})

    rows.sort(key=lambda row: (row["displayname"].casefold(), row["username"]))
    return {"generated_at": _snapshot_time(), "members": rows}


class Person(BaseModel):
    """A member, identified the same way as in the group/member views."""

    username: str = Field(description="Nextcloud uid (the Nextcloud username)")
    authentik_username: str = Field(
        default="",
        description="authentik username/handle, when known (falls back to an empty string)",
    )
    displayname: str = Field(
        description="Human readable name, falling back to the username"
    )


class ResponsibleGroup(BaseModel):
    name: str
    emoji: str = Field(
        default="",
        description="Emoji of the group's Collectives page, or an empty string",
    )
    parent_group: str | None = Field(
        default=None,
        description="Name of the parent group, or null for a top-level group",
    )
    coordination: list[Person] = Field(
        description="Current coordinators of the group, as contact persons"
    )


class Room(BaseModel):
    name: str = Field(description='Room name as configured ("33", "Viertelsaal")')
    label: str = Field(description='Display label ("Top 33", "Viertelsaal")')
    emoji: str = Field(
        default="",
        description="Emoji configured for the room in `floor_config`, or 🏠 when "
        "the room has none",
    )
    floor: int = Field(description="Floor number from `floor_config`")
    kind: RoomKind = Field(
        description="`private` for a Top (a flat), `community` for a shared room"
    )
    residents: list[Person] = Field(
        description="Members living in this Top; always empty for community rooms"
    )
    groups: list[ResponsibleGroup] = Field(
        description="Active groups that name this room on their page"
    )


class RoomsResponse(BaseModel):
    generated_at: str = Field(description="ISO 8601 timestamp of this snapshot (UTC)")
    rooms: list[Room]


def _person(user_list: NCUserList, username: str) -> dict[str, str]:
    fields = _user_fields(user_list, username)
    fields.pop("top")
    return fields


def rooms_payload(kind: str = "all") -> dict[str, Any]:
    """All configured rooms with floor, residents and responsible groups.

    `kind` is one of :data:`ROOM_FILTERS`: `community` keeps the shared rooms
    only (e.g. for a cleaning schedule), `private` the Tops only.
    """
    if kind not in ROOM_FILTERS:
        raise ValueError(f"unknown room filter {kind!r}")

    user_list = NCUserList()
    rooms: list[dict[str, Any]] = []
    floors = floor_rows(
        include_shared=kind in ("all", "community"),
        include_private=kind in ("all", "private"),
    )
    for floor in floors:
        for room in floor["rooms"]:
            rooms.append(
                {
                    "name": room["name"],
                    "label": room["label"],
                    "emoji": room["emoji"],
                    "floor": floor["floor"],
                    "kind": "private" if room["is_top"] else "community",
                    "residents": [
                        _person(user_list, user.username) for user in room["residents"]
                    ],
                    "groups": [
                        {
                            "name": group.name,
                            "emoji": getattr(group, "emoji", "") or "",
                            "parent_group": group.parent_group or None,
                            "coordination": [
                                _person(user_list, username)
                                for username in group.coordination or []
                            ],
                        }
                        for group in room["groups"]
                    ],
                }
            )

    return {"generated_at": _snapshot_time(), "rooms": rooms}


# --- Dashboard API: decisions and protocols ---------------------------------
#
# Unlike the organisation views above these two are meant for a machine
# client (the Treibhaus dashboard backend) that calls the bot on its internal
# address with a dedicated bearer token (`settings.dashboard_api_token`). They
# return plain text only — never rendered template HTML — and order by the
# *meeting* date, not by `updated_at`, because re-parsing an old protocol
# touches the latter.

SYNC_STATE_KEY = "dashboard_api.last_sync"
API_LIMIT_MIN = 1
API_LIMIT_MAX = 50
API_LIMIT_DEFAULT = 5
PREVIEW_MAX_CHARS = 280

_ISO_DATE = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})")
_DOTTED_DATE = re.compile(r"^\s*(\d{1,2})\.(\d{1,2})\.(\d{4})")


def record_sync_time() -> None:
    """Remember when the worker last finished mirroring Nextcloud pages."""
    try:
        set_state(SYNC_STATE_KEY, {"at": _snapshot_time()})
    except Exception:  # pragma: no cover - never break the worker for this
        logging.getLogger(__name__).warning("Could not record sync time")


def last_sync_time() -> str | None:
    """ISO timestamp of the last finished sync, or None if unknown."""
    try:
        value = get_state(SYNC_STATE_KEY)
    except Exception:
        return None
    if isinstance(value, dict) and isinstance(value.get("at"), str):
        return value["at"]
    return None


def parse_loose_date(value: str | None) -> date | None:
    """Parse `YYYY-MM-DD…` or `DD.MM.YYYY…`; anything else yields None."""
    if not value:
        return None
    for pattern, order in ((_ISO_DATE, (0, 1, 2)), (_DOTTED_DATE, (2, 1, 0))):
        match = pattern.match(value)
        if match:
            parts = match.groups()
            try:
                return date(
                    int(parts[order[0]]), int(parts[order[1]]), int(parts[order[2]])
                )
            except ValueError:
                return None
    return None


def clamp_limit(limit: int | str | None) -> int:
    """Bound a client supplied limit to API_LIMIT_MIN..API_LIMIT_MAX."""
    if limit is None or limit == "":
        return API_LIMIT_DEFAULT
    try:
        value = int(limit)
    except TypeError, ValueError:
        value = API_LIMIT_DEFAULT
    return max(API_LIMIT_MIN, min(API_LIMIT_MAX, value))


def plain_preview(text: str | None, limit: int = PREVIEW_MAX_CHARS) -> str:
    """Markdown and mentions stripped, whitespace collapsed, word-truncated."""
    plain = strip_markdown(strip_mentions(text or ""))
    plain = " ".join(plain.split())
    if len(plain) <= limit:
        return plain
    return plain[:limit].rsplit(" ", 1)[0].rstrip() + "…"


def _public_link(path: str) -> str:
    base = (settings.public_url or "").rstrip("/")
    return f"{base}{path}" if base else path


def _safe_external_link(url: str | None) -> str | None:
    url = (url or "").strip()
    return url if url.startswith("https://") else None


def _today() -> date:
    return datetime.now().date()


class DecisionItem(BaseModel):
    id: int = Field(description="Stable database id of the decision")
    title: str = Field(description="Plain-text title (markdown stripped)")
    text: str = Field(description="Plain-text preview of the decision, truncated")
    date: str | None = Field(
        description="Decision/meeting date as YYYY-MM-DD, or null if unparseable"
    )
    group_name: str = Field(description="Group that took the decision, or empty")
    valid_until: str | None = Field(
        description="Free-text validity as written in the protocol, or null"
    )
    context: str | None = Field(
        description="Plain-text agenda heading above the decision, or null"
    )
    page_id: int | None = Field(description="Collectives page id of the protocol")
    url: str = Field(
        description="Link to the protocol view on the bot, or to the decision's "
        "external https link when it has no protocol"
    )


class DecisionsResponse(BaseModel):
    generated_at: str = Field(description="ISO 8601 timestamp of this snapshot (UTC)")
    source_synced_at: str | None = Field(
        description="When the bot last finished mirroring Nextcloud (UTC), or null"
    )
    decisions: list[DecisionItem]


class ProtocolItem(BaseModel):
    page_id: int = Field(description="Collectives page id (stable)")
    title: str = Field(description="Page title, falling back to the date")
    date: str | None = Field(description="Meeting date as YYYY-MM-DD, or null")
    time: str = Field(description='Time of day ("18:00") or empty')
    location_type: str = Field(
        description="`online`, `in_person`, `hybrid` or empty when unknown"
    )
    group: str = Field(description="Group the protocol belongs to, or empty")
    preview: str = Field(description="Plain-text preview (agenda and decisions)")
    attendee_count: int
    decision_count: int
    url: str = Field(description="Link to the protocol view on the bot")
    collectives_url: str | None = Field(
        description="Link to the page in Nextcloud Collectives, if known"
    )


class ProtocolsResponse(BaseModel):
    generated_at: str = Field(description="ISO 8601 timestamp of this snapshot (UTC)")
    source_synced_at: str | None = Field(
        description="When the bot last finished mirroring Nextcloud (UTC), or null"
    )
    protocols: list[ProtocolItem]


def _decision_is_active(decision: Decision, today: date) -> bool:
    until = parse_loose_date(decision.valid_until)
    return until is None or until >= today


def decisions_payload(
    limit: int = API_LIMIT_DEFAULT, group: str = "", active_only: bool = False
) -> dict[str, Any]:
    """Newest decisions by decision date (then id), as plain text."""
    limit = clamp_limit(limit)
    group = (group or "").strip()
    filters: dict[str, Any] = {"group_name": group} if group else {}
    decisions = Decision.fetch(limit=100000, **filters)
    today = _today()
    if active_only:
        decisions = [d for d in decisions if _decision_is_active(d, today)]

    def sort_key(decision: Decision) -> tuple[date, int]:
        return (parse_loose_date(decision.date) or date.min, decision.id or 0)

    rows: list[dict[str, Any]] = []
    for decision in sorted(decisions, key=sort_key, reverse=True)[:limit]:
        parsed = parse_loose_date(decision.date)
        if decision.page_id:
            url = _public_link(f"/protocols/{decision.page_id}/view")
        else:
            url = _safe_external_link(decision.external_link) or _public_link(
                "/logbook"
            )
        rows.append(
            {
                "id": decision.id,
                "title": plain_preview(decision.title, 200),
                "text": plain_preview(decision.text),
                "date": parsed.isoformat() if parsed else None,
                "group_name": decision.group_name or "",
                "valid_until": (decision.valid_until or "").strip() or None,
                "context": plain_preview(decision.context, 200) or None,
                "page_id": decision.page_id,
                "url": url,
            }
        )

    return {
        "generated_at": _snapshot_time(),
        "source_synced_at": last_sync_time(),
        "decisions": rows,
    }


def protocols_payload(
    limit: int = API_LIMIT_DEFAULT, group: str = "", include_future: bool = False
) -> dict[str, Any]:
    """Newest protocols by meeting date (then page id).

    Future meetings are excluded unless `include_future` is set — the same rule
    applies with and without a group filter. Protocols without a parseable
    date are kept and sort last.
    """
    limit = clamp_limit(limit)
    group = (group or "").strip()
    group_names: dict[int | None, str] = {g.page_id: g.name for g in Group.all_cached()}
    today = _today()

    protocols = Protocol.fetch(limit=100000)
    if group:
        protocols = [p for p in protocols if group_names.get(p.group_page_id) == group]
    if not include_future:
        protocols = [p for p in protocols if not p.date_obj or p.date_obj <= today]

    def sort_key(protocol: Any) -> tuple[date, int]:
        return (protocol.date_obj or date.min, protocol.page_id or 0)

    rows: list[dict[str, Any]] = []
    for protocol in sorted(protocols, key=sort_key, reverse=True)[:limit]:
        page = CollectivePage.get_from_page_id_or_none(protocol.page_id)
        parsed = protocol.date_obj
        rows.append(
            {
                "page_id": protocol.page_id,
                "title": ((page.title if page else "") or protocol.date or "").strip(),
                "date": parsed.isoformat() if parsed else None,
                "time": protocol.time or "",
                "location_type": protocol.location_type or "",
                "group": group_names.get(protocol.group_page_id, ""),
                "preview": plain_preview(protocol.preview, 400),
                "attendee_count": protocol.attendee_count,
                "decision_count": Decision.count(page_id=protocol.page_id),
                "url": _public_link(f"/protocols/{protocol.page_id}/view"),
                "collectives_url": _safe_external_link(page.url if page else None),
            }
        )

    return {
        "generated_at": _snapshot_time(),
        "source_synced_at": last_sync_time(),
        "protocols": rows,
    }
