"""Group org chart (vis-network) and group/member detail views."""

import logging

from ravyn import JSONResponse, Request, Template, get

from app.controllers.logbook import group_hue
from app.controllers.members import leave_fields, role_label
from app.i18n import activate, template_context
from app.models import (
    CollectivePage,
    Group,
    GroupRole,
    MemberLeave,
    Mention,
    NCUserList,
)
from app.models.base import format_date
from app.models.group_role import ROLE_FIELDS, ROLES
from app.services.rooms import room_anchor, room_emoji
from app.settings import user_regex

logger = logging.getLogger(__name__)


def visible_groups(limit_group: str = "") -> list[Group]:
    """The groups the org chart draws: the active ones.

    A retired group is not part of the current structure, but a link into one
    (from a past role, say) must not land on an empty canvas — so when the
    chart is scoped to a group that no longer exists, that group and its
    equally retired subgroups are added back.
    """
    groups = Group.fetch(limit=1000)
    active = [g for g in groups if g.is_active]

    if not limit_group or any(g.name == limit_group for g in active):
        return active

    retired = [
        g for g in groups if not g.is_active and limit_group in (g.name, g.parent_group)
    ]
    return active + retired


def top_group_name() -> str:
    from app.services.config import bot_config

    try:
        return bot_config.organisation.top_group_name
    except Exception:  # bot config page not available
        return "Koordinationskreis"


def build_group_graph(
    all_groups: list[Group],
    user_list: NCUserList,
    with_members: bool,
    with_subgroups: bool,
    limit_group: str,
    limit_user: str,
) -> tuple[list[dict], list[dict]]:
    nodes: list[dict] = []
    edges: list[dict] = []

    def add_members(group: Group, level: int) -> None:
        members = [m for m in group.all_members if not limit_user or m == limit_user]
        for member_name in members:
            user = user_list.get_user_by_uid(member_name)
            if not user:
                continue

            member_id = f"{group.name}:{member_name}"

            if member_name in group.coordination:
                color = "#FF5733"  # Red for coordination
            elif member_name in group.delegate:
                color = "#33C1FF"  # Blue for delegates
            else:
                color = "#DAA520"  # Goldenrod for regular members

            nodes.append(
                {
                    "id": member_id,
                    "label": str(user),
                    "size": 10,
                    "color": color,
                    "title": member_name,
                    "level": level,
                    "shape": "dot",
                }
            )
            edges.append({"from": group.name, "to": member_id})

    top_group = None
    top_level_groups: list[Group] = []
    if limit_group:
        top_group = next((g for g in all_groups if g.name == limit_group), None)
    else:
        top_group = next(
            (g for g in all_groups if g.name == top_group_name()),
            None,
        )
        top_level_groups = sorted(
            [
                g
                for g in all_groups
                if not g.parent_group and g is not top_group and g.name != "Großgruppe"
            ]
        )

    if not top_group:
        return [], []

    def node_label(group: Group, count: int) -> str:
        """Group node label, with the page's emoji in front when it has one."""
        name = f"{group.abbreviated} ({count})"
        return f"{group.emoji} {name}" if group.emoji else name

    if not limit_user or limit_user in top_group.all_members:
        nodes.append(
            {
                "id": top_group.name,
                "label": node_label(top_group, len(top_group.all_members)),
                "size": 60,
                "color": "#2FA24E",
                "shape": "box",
                "level": 1,
            }
        )
    for g in top_level_groups:
        if limit_user and limit_user not in g.all_members:
            continue
        nodes.append(
            {
                "id": g.name,
                "shape": "box",
                "label": node_label(g, len(g.all_members)),
                "size": 40,
                "color": "#608FFD",
                "level": 2,
            }
        )
    edges.extend({"from": top_group.name, "to": g.name} for g in top_level_groups)

    for group in top_level_groups + [top_group]:
        subgroups = [cg for cg in all_groups if cg.parent_group == group.name]

        # Filter subgroups if limit_user is set
        if limit_user:
            subgroups = [cg for cg in subgroups if limit_user in cg.all_members]

        if with_members:
            add_members(group, level=3)

        if not with_subgroups:
            continue

        for subgroup in subgroups:
            nodes.append(
                {
                    "id": subgroup.name,
                    "label": node_label(subgroup, len(subgroup.all_members)),
                    "size": 20,
                    "color": "#993699",
                    "level": 3,
                    "shape": "dot",
                }
            )
            edges.append({"from": group.name, "to": subgroup.name})

            if with_members:
                add_members(subgroup, level=4)

    return nodes, edges


def user_detail_context(username: str, all_groups: list[Group]) -> dict:
    """Details for one user: roles in groups + pages mentioning them."""
    user_list = NCUserList()
    user = user_list.get_user_by_uid(username)

    member_of_groups = [
        {
            "name": g.name,
            "coordination": username in g.coordination,
            "delegate": username in g.delegate,
        }
        for g in all_groups
        if username in g.all_members
    ]

    mention_pages = []
    for row in Mention.pages_for_user(username):
        try:
            if Group.valid_group_names(row["title"]):
                continue  # filter out group pages
        except Exception:  # bot config unavailable
            pass
        mention_pages.append(row)

    from app.models import CollectivePage

    pages_with_lines = []
    mention_str = f"mention://user/{username}"
    for row in mention_pages:
        page = CollectivePage.get_from_page_id_or_none(row["page_id"])
        if not page or not page.content:
            continue
        lines = [
            line.strip()
            for line in page.content.splitlines()
            if mention_str in line and user_regex.search(line)
        ]
        pages_with_lines.append({"page": page, "lines": lines})

    return {
        "user": user,
        "username": username,
        "member_of_groups": member_of_groups,
        "mention_pages": pages_with_lines,
    }


def group_member_rows(
    group: Group,
    user_list: NCUserList,
    leaves: dict | None = None,
) -> list[dict]:
    """The group's members with the role each of them holds in it.

    One row per person — `Group.members` already excludes coordination and
    delegates, so nobody is listed twice. Rows carry the same fields the
    members overview uses for its badges (role key, translated label, group
    hue, leave status), so both pages render them identically.
    """
    leaves = leaves if leaves is not None else MemberLeave.current_by_user()
    hue = group_hue(group.name)

    rows: list[dict] = []
    for role, field in ROLE_FIELDS.items():
        for username in getattr(group, field, []) or []:
            user = user_list.get_user_by_uid(username)
            rows.append(
                {
                    "username": username,
                    "displayname": (user.displayname if user else "") or username,
                    "role": role,
                    "role_label": role_label(role),
                    "hue": hue,
                }
                | leave_fields(leaves.get(username))
            )

    rows.sort(
        key=lambda row: (list(ROLES).index(row["role"]), row["displayname"].lower())
    )
    return rows


def former_member_rows(
    group: Group, user_list: NCUserList, roles: list[GroupRole] | None = None
) -> list[dict]:
    """Everybody who held a role in this group and does not hold it any more.

    One row per finished period rather than per person, so somebody who left
    and came back — or moved from member to coordination — shows up with each
    of their periods and its dates. Newest departure first.
    """
    hue = group_hue(group.name)
    history = roles if roles is not None else GroupRole.for_group_page(group.page_id)

    rows: list[dict] = []
    for row in history:
        if row.end_date is None:
            continue
        user = user_list.get_user_by_uid(row.username)
        rows.append(
            {
                "username": row.username,
                "displayname": (user.displayname if user else "") or row.username,
                "role": row.role,
                "role_label": role_label(row.role),
                "hue": hue,
                "start": row.start_display,
                "end": row.end_display or "",
            }
        )

    # Two passes: the (stable) sort by name only decides the order within one
    # and the same period.
    rows.sort(key=lambda row: row["displayname"].lower())
    rows.sort(key=lambda row: (row["end"], row["start"]), reverse=True)
    return rows


def group_lifetime(group: Group, roles: list[GroupRole]) -> dict:
    """How long the group has existed, for the dialog's header.

    Groups parsed before the lifecycle was recorded have no start date; the
    oldest role observed in them is the closest thing to one.
    """
    start = group.start_date
    role_starts = [row.start_date for row in roles if row.start_date]
    if role_starts:
        start = min(role_starts) if start is None else min(start, *role_starts)

    return {
        "active": group.is_active,
        "started": format_date(start) or "",
        "ended": group.end_display,
    }


def group_leave_rows(
    group: Group, user_list: NCUserList, leaves: dict | None = None
) -> list[dict]:
    """Everyone currently on leave who belongs to this group.

    That is the group's members who are on leave, plus the people this page
    itself marks as being on leave — a "**Karenz:**" section does not make
    anyone a member of the group, so without this addition the very group
    that records a leave would not list it.
    """
    leaves = leaves if leaves is not None else MemberLeave.current_by_user()
    rows: list[dict] = []
    seen: set[str] = set()

    for row in group_member_rows(group, user_list, leaves):
        if row["on_leave"]:
            rows.append(row)
            seen.add(row["username"])

    for username in group.on_leave or []:
        if username in seen:
            continue
        leave = leaves.get(username)
        if leave is None:
            continue
        user = user_list.get_user_by_uid(username)
        rows.append(
            {
                "username": username,
                "displayname": (user.displayname if user else "") or username,
            }
            | leave_fields(leave)
        )

    rows.sort(key=lambda row: row["displayname"].lower())
    return rows


def _checkbox(request: Request, name: str, default: bool) -> bool:
    """Read a checkbox value; unchecked boxes are absent from the query, so
    defaults only apply before the form was submitted at all."""
    if request.query_params.get("submitted") != "1":
        return default
    return request.query_params.get(name) == "true"


@get("/groups")
def groups_page(
    request: Request,
    limit_group: str = "",
    limit_user: str = "",
    solver: str = "forceAtlas2Based",
    height: int = 500,
) -> Template:
    # The chart shows the groups by default; members are a lot of nodes and
    # are available per group in the detail dialog, so they stay opt-in.
    with_members = _checkbox(request, "with_members", False)
    with_subgroups = _checkbox(request, "with_subgroups", True)
    user_list = NCUserList()
    all_groups = sorted(visible_groups(limit_group))

    # Only association members are offered in the picker (see
    # `NCUserList.is_member`); the graph itself still shows every person a
    # group page lists.
    users = [
        {"username": u.username, "displayname": u.displayname or u.username}
        for u in sorted(user_list.get_member_users(), key=lambda u: u.displayname or "")
    ]

    return Template(
        name="groups.html",
        context=template_context(
            request,
            all_groups=all_groups,
            users=users,
            with_members=with_members,
            with_subgroups=with_subgroups,
            limit_group=limit_group,
            limit_user=limit_user,
            solver=solver,
            height=max(300, min(height, 1200)),
        ),
    )


@get("/groups/graph.json")
def groups_graph(
    request: Request,
    with_members: bool = False,
    with_subgroups: bool = True,
    limit_group: str = "",
    limit_user: str = "",
) -> JSONResponse:
    user_list = NCUserList()
    all_groups = visible_groups(limit_group)
    nodes, edges = build_group_graph(
        all_groups, user_list, with_members, with_subgroups, limit_group, limit_user
    )
    return JSONResponse({"nodes": nodes, "edges": edges})


@get("/groups/detail")
def group_detail(request: Request, node: str = "") -> Template:
    # Role labels are translated while collecting the rows, so the request
    # language has to be active before that.
    activate(request)

    all_groups = Group.fetch(limit=1000)
    context = template_context(request, node=node)

    group = None
    try:
        group = Group.get_by_name(node)
    except ValueError:
        pass

    if group:
        # A retired group keeps its subgroups, which were retired with it.
        subgroups = sorted(
            [
                cg
                for cg in all_groups
                if cg.parent_group == group.name and cg.is_active == group.is_active
            ]
        )
        user_list = NCUserList()

        from app.services.matrix_rooms import group_channel_links

        # The wiki page behind the group, so the dialog can link to the
        # original the way the protocol view does. A retired group whose page
        # was deleted has none left.
        page = CollectivePage.get_from_page_id_or_none(group.page_id)
        roles = GroupRole.for_group_page(group.page_id)

        members = group_member_rows(group, user_list)
        leave_members = group_leave_rows(group, user_list)

        context.update(
            group=group,
            subgroups=subgroups,
            members=members,
            leave_members=leave_members,
            former_members=former_member_rows(group, user_list, roles),
            hue=group_hue(group.name),
            chat_channels=group_channel_links(group) if group.is_active else [],
            rooms=[
                {
                    "name": room,
                    "anchor": room_anchor(room),
                    "emoji": room_emoji(room),
                }
                for room in (getattr(group, "rooms", None) or [])
            ],
            page_url=page.url if page else None,
            **group_lifetime(group, roles),
        )
        return Template(name="partials/group_detail.html", context=context)

    # person selected, show user details; only groups that still exist count
    # as a current membership.
    username = node.split(":")[-1]
    active = [g for g in all_groups if g.is_active]
    context.update(user_detail_context(username, active))
    # A node naming neither a group nor a known user — e.g. the group half of
    # a past-role badge, whose group page has been retired since. Say so
    # instead of rendering an empty user card.
    context["known"] = bool(
        context["user"] or context["member_of_groups"] or context["mention_pages"]
    )
    return Template(name="partials/user_detail.html", context=context)
