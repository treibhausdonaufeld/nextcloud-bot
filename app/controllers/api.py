"""Read-only API for other tools, plus its browsable documentation.

The organisation endpoints and the docs use the normal web UI access: the
whole deployment sits behind the single-sign-on proxy, so no additional token
is required there. The dashboard endpoints (`/api/v1/decisions`,
`/api/v1/protocols`) are different: they are called by the dashboard backend on
the bot's internal address and require the dedicated bearer token
`DASHBOARD_API_TOKEN`. Only the machine-readable data lives below `/api/v1/`.
"""

import hmac
from typing import Any

from pydantic import BaseModel
from ravyn import Request, Template, get
from ravyn.responses import JSONResponse

from app.i18n import activate, template_context
from app.services.external_api import (
    API_LIMIT_DEFAULT,
    API_LIMIT_MAX,
    API_LIMIT_MIN,
    DecisionsResponse,
    GroupsResponse,
    ROOM_FILTERS,
    MembersResponse,
    ProtocolsResponse,
    RoomsResponse,
    decisions_payload,
    groups_payload,
    members_payload,
    protocols_payload,
    rooms_payload,
)
from app.settings import _, settings


@get(
    "/api/v1/groups",
    summary="List all groups with their current members",
    tags=["External API"],
)
def api_groups(request: Request) -> JSONResponse:
    """Current groups with their emoji, their primary Matrix room and the role
    each member holds right now."""
    return JSONResponse(groups_payload(), headers={"Cache-Control": "no-store"})


@get(
    "/api/v1/members",
    summary="List all members with their current groups",
    tags=["External API"],
)
def api_members(
    request: Request,
    authentik_group: str = "",
    authentik_groups: str = "",
) -> JSONResponse:
    """Association users with the groups and roles they hold right now.

    `?authentik_group=Mitglieder` keeps only users in that authentik group
    (e.g. to list full members without minors); `Minderjährige` lists the
    minors. `authentik_groups` is accepted as an alias for the parameter.
    """
    return JSONResponse(
        members_payload(authentik_group or authentik_groups),
        headers={"Cache-Control": "no-store"},
    )


@get(
    "/api/v1/rooms",
    summary="List all rooms with floor, residents and responsible groups",
    tags=["External API"],
)
def api_rooms(request: Request, kind: str = "all") -> JSONResponse:
    """Configured rooms; `?kind=community` keeps the shared rooms only."""
    kind = (kind or "all").strip().lower()
    if kind not in ROOM_FILTERS:
        return JSONResponse(
            {
                "detail": f"Invalid kind {kind!r}, expected one of: "
                + ", ".join(ROOM_FILTERS)
            },
            status_code=400,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(rooms_payload(kind), headers={"Cache-Control": "no-store"})


NO_STORE = {"Cache-Control": "no-store"}
TRUE_VALUES = {"1", "true", "yes", "on"}
FALSE_VALUES = {"", "0", "false", "no", "off"}


def _dashboard_auth_error(request: Request) -> JSONResponse | None:
    """None when the request carries the dashboard bearer token.

    The token is compared in constant time. Without a configured token the
    endpoints are disabled (503) rather than open, so forgetting the secret
    can never expose them on the internal network.
    """
    expected = settings.dashboard_api_token
    if not expected:
        return JSONResponse(
            {"detail": "Dashboard API is not configured"},
            status_code=503,
            headers=NO_STORE,
        )
    header = request.headers.get("authorization", "") or ""
    scheme, _sep, token = header.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        token.strip().encode(), expected.encode()
    ):
        return JSONResponse(
            {"detail": "Invalid or missing bearer token"},
            status_code=401,
            headers={**NO_STORE, "WWW-Authenticate": "Bearer"},
        )
    return None


def _parse_limit(limit: str) -> int | None:
    if limit in ("", None):
        return API_LIMIT_DEFAULT
    try:
        value = int(limit)
    except TypeError, ValueError:
        return None
    return value if API_LIMIT_MIN <= value <= API_LIMIT_MAX else None


def _parse_flag(value: str) -> bool | None:
    normalized = (value or "").strip().lower()
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    return None


def _bad_request(detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=400, headers=NO_STORE)


@get(
    "/api/v1/decisions",
    summary="List the newest decisions (dashboard token required)",
    tags=["Dashboard API"],
)
def api_decisions(
    request: Request,
    limit: str = "",
    group: str = "",
    active_only: str = "",
) -> JSONResponse:
    """Newest decisions by decision date, as plain text."""
    error = _dashboard_auth_error(request)
    if error:
        return error
    parsed_limit = _parse_limit(limit)
    if parsed_limit is None:
        return _bad_request(
            f"limit must be between {API_LIMIT_MIN} and {API_LIMIT_MAX}"
        )
    flag = _parse_flag(active_only)
    if flag is None:
        return _bad_request("active_only must be true or false")
    return JSONResponse(
        decisions_payload(limit=parsed_limit, group=group, active_only=flag),
        headers=NO_STORE,
    )


@get(
    "/api/v1/protocols",
    summary="List the newest protocols (dashboard token required)",
    tags=["Dashboard API"],
)
def api_protocols(
    request: Request,
    limit: str = "",
    group: str = "",
    include_future: str = "",
) -> JSONResponse:
    """Newest protocols by meeting date, as plain text."""
    error = _dashboard_auth_error(request)
    if error:
        return error
    parsed_limit = _parse_limit(limit)
    if parsed_limit is None:
        return _bad_request(
            f"limit must be between {API_LIMIT_MIN} and {API_LIMIT_MAX}"
        )
    flag = _parse_flag(include_future)
    if flag is None:
        return _bad_request("include_future must be true or false")
    return JSONResponse(
        protocols_payload(limit=parsed_limit, group=group, include_future=flag),
        headers=NO_STORE,
    )


def _model_schema(model: type[BaseModel], components: dict[str, Any]) -> dict[str, str]:
    """Register `model` (and nested models) in `components`, return a $ref."""
    schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
    for name, definition in schema.pop("$defs", {}).items():
        components.setdefault(name, definition)
    components[model.__name__] = schema
    return {"$ref": f"#/components/schemas/{model.__name__}"}


def openapi_spec() -> dict[str, Any]:
    """The OpenAPI 3.1 document for the API endpoints."""
    components: dict[str, Any] = {}
    groups_schema = _model_schema(GroupsResponse, components)
    members_schema = _model_schema(MembersResponse, components)
    rooms_schema = _model_schema(RoomsResponse, components)
    decisions_schema = _model_schema(DecisionsResponse, components)
    protocols_schema = _model_schema(ProtocolsResponse, components)
    limit_parameter = {
        "name": "limit",
        "in": "query",
        "required": False,
        "description": _("Number of entries to return"),
        "schema": {
            "type": "integer",
            "minimum": API_LIMIT_MIN,
            "maximum": API_LIMIT_MAX,
            "default": API_LIMIT_DEFAULT,
        },
    }
    group_parameter = {
        "name": "group",
        "in": "query",
        "required": False,
        "description": _("Only entries of this group (exact name)"),
        "schema": {"type": "string"},
    }
    dashboard_responses = {
        "400": {"description": _("Invalid query parameter")},
        "401": {"description": _("Missing or invalid bearer token")},
        "503": {"description": _("The dashboard token is not configured")},
    }

    return {
        "openapi": "3.1.0",
        "info": {
            "title": _("%(name)s external API") % {"name": settings.name},
            "version": "1.0.0",
            "description": _(
                "Read-only access to the current group and member assignments "
                "and the room directory. "
                "Access is controlled by the deployment's single sign-on; "
                "historical data (past roles and leaves) is not exposed."
            ),
        },
        "servers": [{"url": "/"}],
        "tags": [
            {
                "name": "External API",
                "description": _("Available to anyone who can access this deployment."),
            },
            {
                "name": "Dashboard API",
                "description": _(
                    "For the dashboard backend only: requires the bearer token "
                    "configured as DASHBOARD_API_TOKEN."
                ),
            },
        ],
        "paths": {
            "/api/v1/groups": {
                "get": {
                    "tags": ["External API"],
                    "summary": _("List all groups with their current members"),
                    "description": _(
                        "Every active group with its emoji from the Collectives "
                        "page, its parent group, its primary Matrix room and the "
                        "members that currently hold a role in it. Retired groups "
                        "are not included."
                    ),
                    "operationId": "list_external_groups",
                    "responses": {
                        "200": {
                            "description": _("Current groups and their members"),
                            "content": {"application/json": {"schema": groups_schema}},
                        },
                    },
                }
            },
            "/api/v1/members": {
                "get": {
                    "tags": ["External API"],
                    "summary": _("List all members with their current groups"),
                    "description": _(
                        "Every user who belongs to the association with the groups "
                        "and roles they hold right now, including each group's emoji "
                        "and the member's authentik groups. This also covers minors "
                        "who are not listed on the members page. Users without a "
                        "current group are included with an empty list. Use "
                        "authentik_group=Mitglieder to list full members only, or "
                        "authentik_group=Minderjährige for the minors."
                    ),
                    "operationId": "list_external_members",
                    "parameters": [
                        {
                            "name": "authentik_group",
                            "in": "query",
                            "required": False,
                            "description": _(
                                "Only list users who belong to this authentik "
                                "group (case-insensitive), e.g. Mitglieder; "
                                "authentik_groups works as an alias"
                            ),
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": _("Current members and their groups"),
                            "content": {"application/json": {"schema": members_schema}},
                        },
                    },
                }
            },
            "/api/v1/rooms": {
                "get": {
                    "tags": ["External API"],
                    "summary": _(
                        "List all rooms with floor, residents and responsible groups"
                    ),
                    "description": _(
                        "Every room configured in the floor configuration with its "
                        "emoji, its floor, the members living there (Tops only) and "
                        "the active groups that name the room on their page, with "
                        "their coordinators as contact persons. Use kind=community "
                        "to get the shared rooms only, e.g. for a cleaning schedule."
                    ),
                    "operationId": "list_external_rooms",
                    "parameters": [
                        {
                            "name": "kind",
                            "in": "query",
                            "required": False,
                            "description": _(
                                "Which rooms to list: all (default), community "
                                "(shared rooms only) or private (Tops only)"
                            ),
                            "schema": {
                                "type": "string",
                                "enum": list(ROOM_FILTERS),
                                "default": "all",
                            },
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": _("Configured rooms"),
                            "content": {"application/json": {"schema": rooms_schema}},
                        },
                        "400": {"description": _("Unknown value for kind")},
                    },
                }
            },
            "/api/v1/decisions": {
                "get": {
                    "tags": ["Dashboard API"],
                    "summary": _("List the newest decisions"),
                    "description": _(
                        "Decisions ordered by decision date (newest first, then "
                        "by id), as plain text without markdown. "
                        "active_only=true leaves out decisions whose valid-until "
                        "date has passed."
                    ),
                    "operationId": "list_dashboard_decisions",
                    "security": [{"dashboardToken": []}],
                    "parameters": [
                        limit_parameter,
                        group_parameter,
                        {
                            "name": "active_only",
                            "in": "query",
                            "required": False,
                            "description": _("Leave out expired decisions"),
                            "schema": {"type": "boolean", "default": False},
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": _("Newest decisions"),
                            "content": {
                                "application/json": {"schema": decisions_schema}
                            },
                        },
                        **dashboard_responses,
                    },
                }
            },
            "/api/v1/protocols": {
                "get": {
                    "tags": ["Dashboard API"],
                    "summary": _("List the newest protocols"),
                    "description": _(
                        "Protocols ordered by meeting date (newest first, then "
                        "by page id). Future meetings are left out unless "
                        "include_future=true, with or without a group filter."
                    ),
                    "operationId": "list_dashboard_protocols",
                    "security": [{"dashboardToken": []}],
                    "parameters": [
                        limit_parameter,
                        group_parameter,
                        {
                            "name": "include_future",
                            "in": "query",
                            "required": False,
                            "description": _("Include protocols of future meetings"),
                            "schema": {"type": "boolean", "default": False},
                        },
                    ],
                    "responses": {
                        "200": {
                            "description": _("Newest protocols"),
                            "content": {
                                "application/json": {"schema": protocols_schema}
                            },
                        },
                        **dashboard_responses,
                    },
                }
            },
        },
        "components": {
            "schemas": components,
            "securitySchemes": {
                "dashboardToken": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": _("The DASHBOARD_API_TOKEN of this deployment"),
                }
            },
        },
    }


@get("/api/openapi.json", tags=["External API"])
def api_openapi(request: Request) -> JSONResponse:
    """The OpenAPI document consumed by the browsable documentation."""
    activate(request)
    return JSONResponse(openapi_spec())


@get("/api/docs")
def api_docs(request: Request) -> Template:
    """Browsable documentation for the API."""
    activate(request)
    return Template(
        name="api_docs.html",
        context=template_context(
            request,
            spec=openapi_spec(),
            base_url=str(request.base_url).rstrip("/"),
        ),
    )
