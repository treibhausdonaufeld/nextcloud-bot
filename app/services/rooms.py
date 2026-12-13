"""The physical room directory of the housing project.

`BotConfig.floor_config` maps a floor number to the rooms on it. Numeric
entries are Top numbers (the part after the "/" in a member's Nextcloud
address, e.g. "Simone-Veil-Gasse 7/33" -> "33"), everything else is a shared
room such as "Viertelsaal".

Group pages name the rooms they use in a "**Räume:**" section; parsing stores
them on `Group.rooms`. This module joins both sides: floors -> rooms, with the
people living in each Top and the groups using each room. Residents are every
active user with an address, so people who are not on /members (e.g. minors
from the authentik "Minderjährige" group) are still listed in their Top. It
deliberately does not touch the database itself, so the page and any future
API share the same view.
"""

from __future__ import annotations

from collections import defaultdict

from app.models.group import Group
from app.models.user import NCUser, NCUserList
from app.services.config import bot_config, room_emoji_key
from app.services.matrix_rooms import channel_slug
from app.settings import _
from app.textnorm import plain_name

TOP_PREFIX = "top "

# Shown for any configured room without an emoji of its own ("Viertelsaal"
# gets 🏠, a Top usually has its own one in `floor_config`).
ROOM_EMOJI_FALLBACK = "🏠"


def room_key(name: str) -> str:
    """Comparison key for a room name.

    Case-insensitive and whitespace-normalised, and a leading "Top" is
    dropped so a page writing "Top 33" matches the configured room "33".
    """
    key = plain_name(name or "").strip().casefold()
    if key.startswith(TOP_PREFIX):
        key = key[len(TOP_PREFIX) :].strip()
    return key


def is_top_room(name: str) -> bool:
    """Whether a configured room names a Top (a numeric room)."""
    return room_key(name).isdigit()


def room_label(name: str) -> str:
    """Display label: "Top 33" for a Top, the name itself for shared rooms."""
    key = room_key(name)
    if key.isdigit():
        return f"Top {key}"
    return plain_name(name or "") or str(name or "")


def room_emoji(name: str) -> str:
    """The emoji configured for a room in `floor_config`, or 🏠 as fallback.

    The emoji travels inside the room entry ("Waschküche 🧺") and is split
    off into `BotConfig.room_emojis`. Lookups use the configured spelling, and
    a leading "Top" is dropped as a fallback so a room a page names "Top 33"
    still finds the emoji of the configured "33". A room without an emoji of
    its own always shows 🏠, so every room card has an icon.
    """
    emojis = bot_config.room_emojis or {}
    key = room_emoji_key(name)
    if key in emojis:
        return emojis[key]
    if key.startswith(TOP_PREFIX):
        return emojis.get(key[len(TOP_PREFIX) :].strip(), ROOM_EMOJI_FALLBACK)
    return ROOM_EMOJI_FALLBACK


def room_anchor(name: str) -> str:
    """Stable HTML anchor for a room ("Viertelsaal" -> "room-viertelsaal").

    Built from the comparison key, so a group page writing "Top 33" and a
    config entry "33" link to the same anchor.
    """
    slug = channel_slug(room_key(name)) or channel_slug(str(name))
    return f"room-{slug}" if slug else "room"


def floor_label(floor: int) -> str:
    return _("Floor %(floor)s") % {"floor": floor}


def top_sort_key(top: str) -> tuple[int, int, str]:
    """Numeric Tops in numeric order, non-numeric ones after them."""
    key = room_key(top)
    return (0, int(key), key) if key.isdigit() else (1, 0, key)


def floor_for_top(top: str) -> int | None:
    """The configured floor a Top belongs to, or None."""
    key = room_key(top)
    if not key:
        return None
    for floor, rooms in (bot_config.floor_config or {}).items():
        if any(room_key(room) == key for room in rooms):
            return floor
    return None


def groups_by_room() -> dict[str, list[Group]]:
    """Active groups indexed by the room key they named on their page."""
    index: dict[str, list[Group]] = defaultdict(list)
    for group in sorted(Group.active_cached()):
        seen: set[str] = set()
        for raw in getattr(group, "rooms", None) or []:
            key = room_key(raw)
            if key and key not in seen:
                seen.add(key)
                index[key].append(group)
    return index


def floor_rows(
    *, include_shared: bool = True, include_private: bool = True
) -> list[dict]:
    """Floors -> rooms, each with its residents and the groups using it.

    Only rooms from `floor_config` are listed: that block is the directory we
    administer, and a room a group names but nobody configured simply has no
    floor to appear on. `include_shared` drops the named rooms (Viertelsaal,
    Waschküche, …), `include_private` drops the Tops; both are on by default.
    """
    if not bot_config.floor_config:
        return []

    residents: dict[str, list[NCUser]] = defaultdict(list)
    # Everybody the bot knows and who is still active, not only "members":
    # residents are a property of the building, and minors (who live here but
    # are deliberately not listed on /members) must show up in their Top.
    for user in NCUserList().get_enabled_users():
        key = room_key(user.top)
        if key:
            residents[key].append(user)

    by_room = groups_by_room()
    floors: list[dict] = []

    for floor, configured_rooms in sorted((bot_config.floor_config or {}).items()):
        rooms: list[dict] = []
        seen: set[str] = set()
        for raw in configured_rooms:
            key = room_key(raw)
            if not key or key in seen:
                continue
            seen.add(key)
            is_top = key.isdigit()
            if is_top and not include_private:
                continue
            if not is_top and not include_shared:
                continue
            people = sorted(
                residents.get(key, []),
                key=lambda user: (
                    (user.displayname or user.username).casefold(),
                    user.username,
                ),
            )
            rooms.append(
                {
                    "name": plain_name(raw) or str(raw),
                    "label": room_label(raw),
                    "anchor": room_anchor(raw),
                    "emoji": room_emoji(raw),
                    "is_top": is_top,
                    "residents": people,
                    "groups": by_room.get(key, []),
                }
            )
        # A floor whose rooms were all filtered out is skipped entirely: its
        # heading would only introduce an empty section.
        if rooms:
            floors.append({"floor": floor, "label": floor_label(floor), "rooms": rooms})

    return floors
