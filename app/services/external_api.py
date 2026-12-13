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

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.models import Group, NCUserList
from app.models.group_role import ROLE_FIELDS, ROLES
from app.services.matrix import matrix_enabled
from app.services.matrix_rooms import group_channels, room_alias
from app.services.rooms import floor_rows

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
