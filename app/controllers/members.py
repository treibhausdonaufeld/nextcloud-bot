"""Members: who currently holds which role in which group, plus role history.

The overview lists every member with the roles they hold right now (read from
the parsed `Group` pages, which are the source of truth). Clicking a member
opens their full role history, clicking a role badge lists everyone who holds
or held that role — both from the `GroupRole` history table.
"""

import base64
import logging
import threading
import time

from ravyn import Request, Template, get
from ravyn.responses import Response

from app.controllers.logbook import group_hue
from app.i18n import activate, template_context
from app.models import Group, GroupRole, MemberLeave, NCUserList
from app.models.base import format_date
from app.models.group_role import ROLE_FIELDS, ROLES
from app.services.avatar_fetcher import AvatarFetcher, to_jpeg, to_thumbnail
from app.services.config import AvatarConfig, bot_config
from app.services.rooms import floor_for_top, floor_label
from app.settings import _

logger = logging.getLogger(__name__)


def role_label(role: str) -> str:
    """Translated label for a role key."""
    labels = {
        "coordination": _("Coordination"),
        "delegate": _("Delegate"),
        "member": _("Member"),
    }
    return labels.get(role, role)


def role_options() -> list[dict]:
    return [{"key": role, "label": role_label(role)} for role in ROLES]


def current_assignments(groups: list[Group]) -> list[dict]:
    """Every role currently held, straight from the parsed group pages."""
    assignments = []
    for group in groups:
        for role, field in ROLE_FIELDS.items():
            for username in getattr(group, field, []) or []:
                assignments.append(
                    {
                        "username": username,
                        "group": group.name,
                        "emoji": group.emoji or "",
                        "page_id": group.page_id,
                        "role": role,
                    }
                )
    return assignments


def group_emoji(group_name: str) -> str:
    """Emoji of a group by name, or "" (retired groups included)."""
    if not group_name:
        return ""
    return {group.name: group.emoji or "" for group in Group.all_cached()}.get(
        group_name, ""
    )


def _decorate(assignment: dict, start: int | None) -> dict:
    """Add the display fields the templates need to a raw assignment."""
    return assignment | {
        "role_label": role_label(assignment["role"]),
        "hue": group_hue(assignment["group"]),
        "start": format_date(start) or "",
    }


def leave_fields(leave: MemberLeave | None) -> dict:
    """Display fields describing a member's current leave, if any.

    Being on leave is global, so the same fields apply to every group the
    member belongs to — the templates show it once per member rather than per
    role.
    """
    if leave is None:
        return {
            "on_leave": False,
            "leave_until": "",
            "leave_since": "",
            "leave_group": "",
        }
    return {
        "on_leave": True,
        "leave_until": leave.until_display or "",
        "leave_since": leave.start_display,
        # The group page the marker was written on. Worth naming because the
        # status applies everywhere: the group showing the badge is often not
        # the one the leave was recorded in.
        "leave_group": leave.group_name or "",
    }


def selected_member_groups(
    requested: list[str] | None, configured: list[str]
) -> list[str]:
    """The configured member groups the /members filter has ticked.

    `None` (the page opened without the filter form) means all of them; any
    requested name that is not configured is dropped, compared
    case-insensitively, and the configured spelling is kept.
    """
    if requested is None:
        return list(configured)
    wanted = {name.casefold() for name in requested}
    return [name for name in configured if name.casefold() in wanted]


def available_floors() -> list[int]:
    """The floors configured in `floor_config`, lowest first."""
    try:
        floors = bot_config.floor_config or {}
    except Exception:  # the bot config page may be unreachable
        return []
    return sorted(floors)


def member_rows(
    role_filter: str = "",
    group_filter: str = "",
    query: str = "",
    floor_filter: str = "",
    member_groups: list[str] | None = None,
) -> list[dict]:
    """One row per member: their current roles and how much history they have.

    Members without any current role are listed too (with an empty role list)
    as long as they pass the filters, so the page really is an overview of all
    members. Who counts as a member comes from the configured authentik group
    (`AUTH__MEMBER_GROUP_NAME`); without that restriction the list falls back
    to every enabled user plus anyone who appears in the role history.

    `member_groups` narrows the list to users in some of the groups configured
    in `organisation.authentik_group_membership_required` (`None`: all of
    them); it only applies while the member filter itself is in effect.
    `floor_filter` keeps the residents of the Tops on one `floor_config` floor.
    """
    user_list = NCUserList()
    # Retired groups keep their last membership, but nobody holds a role in a
    # group that no longer exists — those periods are in the history instead.
    groups = sorted(Group.active_cached())
    assignments = current_assignments(groups)
    starts = GroupRole.start_dates_by_key()
    leaves = MemberLeave.current_by_user()

    history = GroupRole.all_rows()

    current_by_user: dict[str, list[dict]] = {}
    for assignment in assignments:
        key = (assignment["page_id"], assignment["username"], assignment["role"])
        current_by_user.setdefault(assignment["username"], []).append(
            _decorate(assignment, starts.get(key))
        )

    enabled = {u.username for u in user_list.get_enabled_users()}
    member_users = user_list.get_member_users()
    members = {u.username for u in member_users}
    if user_list.member_filter_enabled():
        selected = {
            name.casefold()
            for name in selected_member_groups(
                member_groups, NCUserList.required_authentik_groups()
            )
        }
        usernames = {
            u.username
            for u in member_users
            if any(g.casefold() in selected for g in u.authentik_groups or [])
        }
    else:
        # Former members keep showing up as long as they appear in the history.
        usernames = members | set(current_by_user) | {r.username for r in history}

    rows: list[dict] = []
    for username in usernames:
        user = user_list.get_user_by_uid(username)
        roles = sorted(
            current_by_user.get(username, []),
            key=lambda r: (list(ROLES).index(r["role"]), r["group"]),
        )

        if role_filter and not any(r["role"] == role_filter for r in roles):
            continue
        if group_filter and not any(r["group"] == group_filter for r in roles):
            continue

        top = (getattr(user, "top", "") if user else "") or ""
        if floor_filter and str(floor_for_top(top)) != floor_filter:
            continue

        displayname = (user.displayname if user else "") or username
        if query and query.lower() not in displayname.lower():
            continue

        rows.append(
            {
                "username": username,
                "displayname": displayname,
                "active": username in enabled,
                "roles": roles,
                "top": top,
                "top_display": f"Top {top}" if top else "",
                "avatar": avatar_thumb_uri(username) if user else None,
            }
            | leave_fields(leaves.get(username))
        )

    rows.sort(key=lambda row: (not row["active"], str(row["displayname"]).lower()))
    return rows


def member_history(username: str) -> tuple[list[dict], list[dict]]:
    """Current and past roles of one member, both newest first."""
    # Retired groups are included: a past role should show the group's current
    # name (and stay clickable) even after the group was dissolved.
    groups = {g.page_id: g for g in Group.all_cached()}
    rows = GroupRole.for_user(username)
    current: list[dict] = []
    past: list[dict] = []
    for row in rows:
        group = groups.get(row.page_id)
        entry = {
            "group": group.name if group else row.group_name,
            "page_id": row.page_id,
            "role": row.role,
            "role_label": role_label(row.role),
            "hue": group_hue(group.name if group else row.group_name),
            "start": row.start_display,
            "end": row.end_display,
        }
        (current if row.is_current else past).append(entry)
    past.sort(key=lambda entry: entry["end"] or "", reverse=True)

    # Being on leave does not end the role: the group that recorded the leave
    # stays a current role of the member, even though the wiki usually moves
    # the name out of the role sections into a "**Karenz:**" section (which
    # does not confer membership, so `GroupRole.sync_group` closed the row).
    leave = MemberLeave.current_by_user().get(username)
    if leave is not None and leave.page_id is not None:
        group = groups.get(leave.page_id)
        if group is None and leave.group_name:
            group = next(
                (g for g in groups.values() if g.name == leave.group_name), None
            )
        if group is not None and not any(
            entry["page_id"] == group.page_id for entry in current
        ):
            held = next(
                (r for r in rows if r.page_id == group.page_id),
                None,
            )
            current.append(
                {
                    "group": group.name,
                    "page_id": group.page_id,
                    "role": held.role if held else "member",
                    "role_label": role_label(held.role if held else "member"),
                    "hue": group_hue(group.name),
                    "start": held.start_display if held else leave.start_display,
                    "end": None,
                }
            )
    return current, past


def member_leaves(username: str) -> tuple[dict | None, list[dict]]:
    """The member's running leave (if any) and the ones already over.

    Both carry the dates the leave was announced for, which is what makes the
    history answer "how long is this person unavailable".
    """
    current: dict | None = None
    past: list[dict] = []
    for row in MemberLeave.for_user(username):
        entry = {
            "start": row.start_display,
            "until": row.until_display,
            "end": row.end_display,
            "group": row.group_name,
        }
        if row.is_current() and current is None:
            current = entry
        elif not row.is_current():
            past.append(entry)
    past.sort(key=lambda entry: entry["end"] or entry["until"] or "", reverse=True)
    return current, past


def role_holders(role: str, group_name: str = "") -> tuple[list[dict], list[dict]]:
    """Members who hold (current) and held (past) a role, newest first."""
    user_list = NCUserList()
    leaves = MemberLeave.current_by_user()
    emojis = {group.name: group.emoji or "" for group in Group.all_cached()}
    current: list[dict] = []
    past: list[dict] = []
    for row in GroupRole.for_role(role, group_name):
        user = user_list.get_user_by_uid(row.username)
        entry = {
            "username": row.username,
            "displayname": (user.displayname if user else "") or row.username,
            "group": row.group_name,
            "emoji": emojis.get(row.group_name, ""),
            "hue": group_hue(row.group_name),
            "start": row.start_display,
            "end": row.end_display,
        } | leave_fields(leaves.get(row.username))
        (current if row.is_current else past).append(entry)
    current.sort(key=lambda entry: (entry["group"], entry["displayname"].lower()))
    past.sort(key=lambda entry: entry["end"] or "", reverse=True)
    return current, past


@get("/members")
def members_page(
    request: Request,
    role: str = "",
    group: str = "",
    q: str = "",
    floor: str = "",
    member_groups_filtered: str = "",
) -> Template:
    # Role labels are translated while collecting the rows, so the request
    # language has to be active before that (template_context activates it
    # only when the context is built).
    activate(request)

    if role not in ROLES:
        role = ""

    # Every configured member group is ticked by default. The form's
    # `member_groups_filtered` marker tells that default apart from "all boxes
    # unticked", which an empty query string could not.
    configured_groups = NCUserList.required_authentik_groups()
    requested = (
        list(request.query_params.getall("member_group", []))
        if member_groups_filtered
        else None
    )
    member_groups = selected_member_groups(requested, configured_groups)
    floors = available_floors()
    if floor not in {str(f) for f in floors}:
        floor = ""

    rows = member_rows(
        role_filter=role,
        group_filter=group,
        query=q.strip(),
        floor_filter=floor,
        member_groups=member_groups,
    )
    # The filter works on current roles, so only existing groups are offered.
    group_names = sorted({g.name for g in Group.active_cached()})

    return Template(
        name="members.html",
        context=template_context(
            request,
            members=rows,
            group_names=group_names,
            role_options=role_options(),
            floors=floors,
            floor_labels={f: floor_label(f) for f in floors},
            member_group_options=(
                configured_groups if NCUserList().member_filter_enabled() else []
            ),
            selected_member_groups=member_groups,
            selected_floor=floor,
            selected_role=role,
            selected_group=group,
            query=q.strip(),
        ),
    )


@get("/members/user/{username}")
def member_detail(request: Request, username: str) -> Template:
    activate(request)
    user_list = NCUserList()
    user = user_list.get_user_by_uid(username)
    current, past = member_history(username)
    current_leave, past_leaves = member_leaves(username)
    top = (getattr(user, "top", "") if user else "") or ""
    floor = floor_for_top(top)

    return Template(
        name="partials/member_detail.html",
        context=template_context(
            request,
            username=username,
            displayname=(user.displayname if user else "") or username,
            top=top,
            floor=floor_label(floor) if floor is not None else "",
            address=(getattr(user, "address", "") if user else "") or "",
            phone=(getattr(user, "phone", "") if user else "") or "",
            email=(getattr(user, "email", "") if user else "") or "",
            authentik_groups=(getattr(user, "authentik_groups", []) if user else [])
            or [],
            avatar=avatar_data_uri(username) if user else None,
            current_roles=current,
            past_roles=past,
            current_leave=current_leave,
            past_leaves=past_leaves,
        ),
    )


AVATAR_HEADERS = {
    "cache-control": "private, max-age=3600",
    "x-content-type-options": "nosniff",
}


def _not_found() -> Response:
    return Response(content=b"Not found", status_code=404, media_type="text/plain")


def _avatar_config() -> AvatarConfig:
    """The bot config's avatar settings, or the defaults if it cannot load.

    Showing a photo must not depend on the Nextcloud config page being
    reachable at that moment.
    """
    try:
        return bot_config.avatare
    except Exception as e:
        logger.warning("Bot config unavailable, using default avatar settings: %s", e)
        return AvatarConfig()


def _avatar_jpeg(username: str) -> bytes | None:
    """The user's profile photo as a complete, upright JPEG, or None.

    Tries the file the worker's AvatarFetcher stored first and fetches the
    photo live from Nextcloud when there is none or it does not decode (e.g.
    a file cut short). Everything goes through `to_jpeg()`, so the browser
    always receives a fully decodable JPEG — never SVG, never a truncated
    file and never whatever format the upstream content-type claims.
    """
    config = _avatar_config()
    fetcher = AvatarFetcher(config)
    stored = fetcher.stored_avatar(username)
    if stored is not None:
        try:
            return to_jpeg(stored.read_bytes())
        except Exception as e:
            logger.warning("Stored avatar of %s is unreadable: %s", username, e)

    if fetcher.is_placeholder(username):
        # The worker already found nothing but a generated stand-in.
        return None
    return _live_avatar(fetcher, username)


# Live Nextcloud fetches (users without a stored file) are remembered for a
# while, so reopening the dialog does not wait for Nextcloud again; a miss is
# remembered for a shorter time so a newly uploaded photo shows up soon.
_LIVE_AVATAR_TTL = 3600
_LIVE_MISS_TTL = 600
_live_avatars: dict[str, tuple[float, bytes | None]] = {}
_live_lock = threading.Lock()


def _live_avatar(fetcher: AvatarFetcher, username: str) -> bytes | None:
    now = time.monotonic()
    with _live_lock:
        cached = _live_avatars.get(username)
    if cached is not None and cached[0] > now:
        return cached[1]
    result = fetcher._fetch_raw_avatar(username)
    content: bytes | None = None
    if result is not None and not result.is_placeholder:
        try:
            content = to_jpeg(result.content)
        except Exception as e:
            logger.warning("Fetched avatar of %s is unreadable: %s", username, e)
    ttl = _LIVE_AVATAR_TTL if content else _LIVE_MISS_TTL
    with _live_lock:
        _live_avatars[username] = (now + ttl, content)
    return content


def _data_uri(content: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(content).decode("ascii")


def avatar_data_uri(username: str) -> str | None:
    """The profile photo as a `data:` URI for the member dialog, or None.

    None (no image at all, not a placeholder) for users without a Nextcloud
    account, without an uploaded photo (Nextcloud's generated initials do not
    count) or whose photo could not be loaded.

    Embedding the photo in the dialog's own htmx response means the browser
    needs no second request for it — a separate image request can be
    intercepted on the way (an SSO proxy redirecting it to the login page,
    which the browser then blocks), while the dialog request demonstrably
    gets through.
    """
    content = _avatar_jpeg(username)
    return _data_uri(content) if content else None


# Thumbnails for the member list, keyed by username and remembered together
# with the source file's mtime so a refreshed photo is picked up.
_thumbs: dict[str, tuple[float, str | None]] = {}
_thumbs_lock = threading.Lock()


def avatar_thumb_uri(username: str) -> str | None:
    """A tiny round-croppable thumbnail as `data:` URI for the member list.

    Only uses what is already at hand — the worker's stored file or a photo
    the dialog fetched live earlier — so rendering the list never waits for
    Nextcloud. None when the user has no real photo.
    """
    fetcher = AvatarFetcher(_avatar_config())
    stored = fetcher.stored_avatar(username)
    if stored is None:
        with _live_lock:
            cached = _live_avatars.get(username)
        content = cached[1] if cached and cached[0] > time.monotonic() else None
        return _data_uri(to_thumbnail(content)) if content else None

    try:
        mtime = stored.stat().st_mtime
    except OSError:
        return None
    with _thumbs_lock:
        cached_thumb = _thumbs.get(username)
    if cached_thumb is not None and cached_thumb[0] == mtime:
        return cached_thumb[1]
    try:
        uri: str | None = _data_uri(to_thumbnail(stored.read_bytes()))
    except Exception as e:
        logger.warning("Could not build avatar thumbnail for %s: %s", username, e)
        uri = None
    with _thumbs_lock:
        _thumbs[username] = (mtime, uri)
    return uri


@get("/members/avatar/{username}")
def member_avatar(request: Request, username: str) -> Response:
    """Profile photo of a known user, as the member dialog shows it.

    The browser cannot load it from Nextcloud directly, since Nextcloud's
    avatar endpoint needs a login. Only users the bot knows resolve, so the
    endpoint cannot be used to probe arbitrary names.
    """
    if NCUserList().get_user_by_uid(username) is None:
        return _not_found()
    content = _avatar_jpeg(username)
    if content is None:
        return _not_found()
    return Response(content=content, media_type="image/jpeg", headers=AVATAR_HEADERS)


@get("/members/role/{role}")
def role_detail(request: Request, role: str, group: str = "") -> Template:
    activate(request)
    current, past = ([], []) if role not in ROLES else role_holders(role, group)

    return Template(
        name="partials/role_detail.html",
        context=template_context(
            request,
            role=role,
            role_label=role_label(role) if role in ROLES else role,
            group_name=group,
            group_emoji=group_emoji(group),
            hue=group_hue(group),
            current_holders=current,
            past_holders=past,
        ),
    )
