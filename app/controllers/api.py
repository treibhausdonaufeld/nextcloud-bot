"""Read-only API for other tools, plus its browsable documentation.

Both the endpoints and the docs use the normal web UI access: the whole
deployment sits behind the single-sign-on proxy, so no additional token is
required here. Only the machine-readable data lives below `/api/v1/`.
"""

from typing import Any

from pydantic import BaseModel
from ravyn import Request, Template, get
from ravyn.responses import JSONResponse

from app.i18n import activate, template_context
from app.services.external_api import (
    GroupsResponse,
    ROOM_FILTERS,
    MembersResponse,
    RoomsResponse,
    groups_payload,
    members_payload,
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
            }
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
        },
        "components": {"schemas": components},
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
