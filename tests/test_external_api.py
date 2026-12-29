"""Tests for the read-only external group/member API."""

import json
from datetime import datetime
from unittest.mock import Mock, patch

import pytest

from app.controllers import api as api_controller
from app.models.group import Group
from app.models.user import NCUser, NCUserList
from app.services import rooms as rooms_service
from app.services.config import BotConfig


@pytest.fixture
def active_groups():
    return [
        Group(
            name="AG Struktur",
            page_id=1,
            parent_group="Koordinationskreis",
            emoji="🏢",
            coordination=["alice"],
            delegate=["bob"],
            members=[],
        ),
        Group(
            name="UG IT",
            page_id=2,
            parent_group="AG Struktur",
            emoji="💻",
            coordination=[],
            delegate=[],
            members=["bob", "dave"],
        ),
    ]


@pytest.fixture
def retired_group():
    # Kept in the database for history, but nobody holds a current role there.
    return Group(
        name="Archivierte AG",
        page_id=3,
        members=["carol"],
        end_date=1735689600,
    )


@pytest.fixture(autouse=True)
def data(active_groups, retired_group):
    NCUserList._cached_users = {
        "alice": NCUser(
            username="alice",
            displayname="Alice Anders",
            enabled=True,
            authentik_username="alice.anders",
            authentik_groups=["Mitglieder"],
        ),
        "bob": NCUser(
            username="bob",
            displayname="Bob Berger",
            enabled=True,
            authentik_username="bob.berger",
            authentik_groups=["Mitglieder", "Vorstand"],
        ),
        "carol": NCUser(username="carol", displayname="Carol Curie", enabled=True),
        # dave is a current member without any group
        "dave": NCUser(
            username="dave",
            displayname="Dave Dorn",
            enabled=True,
            authentik_groups=["Minderjährige"],
        ),
        "erin": NCUser(
            username="erin",
            displayname="Erin Eder",
            enabled=True,
            authentik_groups=["Mitglieder"],
        ),
    }
    with (
        patch.object(Group, "active_cached", return_value=active_groups),
        # Keep the authentik member filter off so the fixtures' group data
        # (used by the authentik_groups field/filter) cannot hide users and
        # the tests stay independent of the deployment's .env.
        patch.object(NCUserList, "member_filter_configured", return_value=False),
        # Without this the lookup would go to the (unreachable) bot-config
        # page; the groups are the documented defaults.
        patch.object(
            NCUserList,
            "authentik_sync_groups",
            return_value=["Mitglieder", "Minderjährige"],
        ),
    ):
        yield


def request_with(headers: dict[str, str] | None = None) -> Mock:
    request = Mock()
    request.headers = headers or {}
    request.cookies = {}
    request.url.path = "/api/docs"
    request.base_url = "https://nc-bot.example.com/"
    return request


class TestGroupsPayload:
    def test_lists_active_groups_with_parent_and_members(self):
        payload = api_controller.groups_payload()

        assert [group["name"] for group in payload["groups"]] == [
            "AG Struktur",
            "UG IT",
        ]
        assert payload["groups"][0]["parent_group"] == "Koordinationskreis"
        assert payload["groups"][1]["parent_group"] == "AG Struktur"
        assert datetime.fromisoformat(payload["generated_at"])

    def test_each_member_carries_the_current_role_and_identity(self):
        group = api_controller.groups_payload()["groups"][0]
        by_user = {member["username"]: member for member in group["members"]}

        assert by_user["alice"]["role"] == "coordination"
        assert by_user["alice"]["displayname"] == "Alice Anders"
        assert by_user["alice"]["authentik_username"] == "alice.anders"
        assert by_user["bob"]["role"] == "delegate"

    def test_members_are_ordered_by_seniority_then_name(self):
        group = api_controller.groups_payload()["groups"][0]

        assert [member["username"] for member in group["members"]] == ["alice", "bob"]

    def test_retired_groups_are_not_exported(self):
        names = {group["name"] for group in api_controller.groups_payload()["groups"]}

        assert "Archivierte AG" not in names

    def test_a_user_named_twice_keeps_the_more_senior_role(self):
        group = Group(
            name="AG Doppelt",
            page_id=9,
            coordination=["eve"],
            members=["eve"],
        )
        with patch.object(Group, "active_cached", return_value=[group]):
            members = api_controller.groups_payload()["groups"][0]["members"]

        assert [member["role"] for member in members] == ["coordination"]

    def test_groups_carry_their_primary_matrix_room(self):
        with (
            patch("app.services.external_api.matrix_enabled", return_value=True),
            patch(
                "app.services.matrix_rooms.settings.matrix.server_name", "example.com"
            ),
        ):
            rooms = {
                group["name"]: group["matrix_room"]
                for group in api_controller.groups_payload()["groups"]
            }

        assert rooms["AG Struktur"] == "#ag-struktur:example.com"
        assert rooms["UG IT"] == "#ug-it:example.com"

    def test_matrix_room_does_not_name_an_extra_channel(self):
        group = Group(
            name="AG Struktur",
            page_id=1,
            chat_channels=["Fragen an AG Struktur"],
        )
        with (
            patch("app.services.external_api.matrix_enabled", return_value=True),
            patch(
                "app.services.matrix_rooms.settings.matrix.server_name", "example.com"
            ),
            patch.object(Group, "active_cached", return_value=[group]),
        ):
            payload = api_controller.groups_payload()

        assert payload["groups"][0]["matrix_room"] == "#ag-struktur:example.com"

    def test_matrix_room_is_empty_without_a_homeserver(self):
        with patch("app.services.external_api.matrix_enabled", return_value=False):
            rooms = [
                group["matrix_room"]
                for group in api_controller.groups_payload()["groups"]
            ]

        assert rooms == ["", ""]

    def test_groups_carry_the_emoji_from_their_page(self):
        emojis = {
            group["name"]: group["emoji"]
            for group in api_controller.groups_payload()["groups"]
        }

        assert emojis == {"AG Struktur": "🏢", "UG IT": "💻"}


class TestMembersPayload:
    def test_groups_the_assignments_by_member(self):
        members = {
            member["username"]: member
            for member in api_controller.members_payload()["members"]
        }

        assert [group["name"] for group in members["alice"]["groups"]] == [
            "AG Struktur"
        ]
        assert [group["role"] for group in members["bob"]["groups"]] == [
            "delegate",
            "member",
        ]
        assert [group["name"] for group in members["bob"]["groups"]] == [
            "AG Struktur",
            "UG IT",
        ]

    def test_members_without_a_group_are_included(self):
        members = {
            member["username"]: member
            for member in api_controller.members_payload()["members"]
        }

        assert members["erin"]["groups"] == []

    def test_members_of_retired_groups_have_no_current_group(self):
        members = {
            member["username"]: member
            for member in api_controller.members_payload()["members"]
        }

        assert members["carol"]["groups"] == []

    def test_members_carry_their_top(self):
        NCUserList._cached_users["alice"].top = "33"

        members = {
            member["username"]: member
            for member in api_controller.members_payload()["members"]
        }

        assert members["alice"]["top"] == "33"
        assert members["bob"]["top"] == ""

    def test_group_members_carry_their_top(self):
        NCUserList._cached_users["alice"].top = "33"

        group = api_controller.groups_payload()["groups"][0]
        by_user = {member["username"]: member for member in group["members"]}

        assert by_user["alice"]["top"] == "33"

    def test_both_views_describe_the_same_membership(self):
        by_group = {
            (group["name"], member["username"])
            for group in api_controller.groups_payload()["groups"]
            for member in group["members"]
        }
        by_member = {
            (group["name"], member["username"])
            for member in api_controller.members_payload()["members"]
            for group in member["groups"]
        }

        assert by_group == by_member

    def test_group_entries_carry_the_group_emoji(self):
        members = {
            member["username"]: member
            for member in api_controller.members_payload()["members"]
        }

        assert members["alice"]["groups"][0]["emoji"] == "🏢"
        assert [group["emoji"] for group in members["bob"]["groups"]] == [
            "🏢",
            "💻",
        ]

    def test_members_carry_their_authentik_groups(self):
        members = {
            member["username"]: member
            for member in api_controller.members_payload()["members"]
        }

        assert members["alice"]["authentik_groups"] == ["Mitglieder"]
        assert members["bob"]["authentik_groups"] == ["Mitglieder", "Vorstand"]
        assert members["carol"]["authentik_groups"] == []

    def test_minors_are_listed_even_when_the_member_filter_excludes_them(self):
        # /members shows full members only, but the API also lists everybody
        # from the groups the user sync loads (e.g. Minderjährige).
        only_members = [
            NCUserList._cached_users[name] for name in ("alice", "bob", "erin")
        ]
        with patch.object(NCUserList, "get_member_users", return_value=only_members):
            rows = api_controller.members_payload()["members"]

        usernames = {row["username"] for row in rows}
        assert "dave" in usernames
        assert "carol" not in usernames

    def test_authentik_group_filter_keeps_only_that_group(self):
        members = api_controller.members_payload("Mitglieder")["members"]

        assert {member["username"] for member in members} == {
            "alice",
            "bob",
            "erin",
        }

    def test_authentik_group_filter_leaves_out_minors(self):
        members = api_controller.members_payload("Minderjährige")["members"]

        assert [member["username"] for member in members] == ["dave"]

    def test_authentik_group_filter_is_case_insensitive(self):
        members = api_controller.members_payload("mitglieder")["members"]

        assert {member["username"] for member in members} == {
            "alice",
            "bob",
            "erin",
        }

    def test_unknown_authentik_group_lists_nobody(self):
        assert api_controller.members_payload("Interessierte")["members"] == []

    def test_empty_authentik_group_filter_lists_everybody(self):
        members = api_controller.members_payload("  ")["members"]

        assert len(members) == 5


class TestHandlers:
    def test_groups_endpoint_returns_the_payload(self):
        response = api_controller.api_groups.fn(request_with())
        payload = json.loads(response.body)

        assert response.status_code == 200
        assert payload["groups"][0]["name"] == "AG Struktur"
        assert response.headers["cache-control"] == "no-store"

    def test_members_endpoint_is_open_to_callers_with_access(self):
        response = api_controller.api_members.fn(request_with())

        assert response.status_code == 200
        assert json.loads(response.body)["members"]

    def test_members_endpoint_applies_the_authentik_group_filter(self):
        response = api_controller.api_members.fn(
            request_with(), authentik_group="Mitglieder"
        )
        payload = json.loads(response.body)

        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert {member["username"] for member in payload["members"]} == {
            "alice",
            "bob",
            "erin",
        }

    def test_members_endpoint_accepts_the_plural_spelling_as_alias(self):
        response = api_controller.api_members.fn(
            request_with(), authentik_groups="Minderjährige"
        )

        assert [
            member["username"] for member in json.loads(response.body)["members"]
        ] == ["dave"]

    def test_dashboard_responses_do_not_share_their_content_length(self):
        """Regression: a shared headers dict leaked the first response's length."""
        request = request_with({"authorization": "Bearer token"})
        with (
            patch.object(api_controller.settings, "dashboard_api_token", "token"),
            patch.object(
                api_controller, "decisions_payload", return_value={"decisions": []}
            ),
            patch.object(
                api_controller,
                "protocols_payload",
                return_value={"protocols": [{"title": "a longer body"}]},
            ),
        ):
            responses = [
                api_controller.api_decisions.fn(request),
                api_controller.api_protocols.fn(request),
                api_controller.api_decisions.fn(request, limit="invalid"),
            ]

        assert [r.status_code for r in responses] == [200, 200, 400]
        for response in responses:
            assert response.headers["content-length"] == str(len(response.body))
        assert api_controller.NO_STORE == {"Cache-Control": "no-store"}

    def test_openapi_document_describes_the_member_filter(self):
        spec = json.loads(api_controller.api_openapi.fn(request_with()).body)
        parameters = spec["paths"]["/api/v1/members"]["get"]["parameters"]

        assert [parameter["name"] for parameter in parameters] == ["authentik_group"]
        assert (
            "authentik_groups"
            in (spec["components"]["schemas"]["MemberWithGroups"]["properties"])
        )

    def test_openapi_document_describes_both_endpoints(self):
        spec = json.loads(api_controller.api_openapi.fn(request_with()).body)

        assert spec["openapi"] == "3.1.0"
        assert set(spec["paths"]) == {
            "/auth/me",
            "/api/v1/groups",
            "/api/v1/members",
            "/api/v1/rooms",
            "/api/v1/decisions",
            "/api/v1/protocols",
        }
        # The organisation views take a login or the API token; the
        # dashboard endpoints always need one of the two tokens.
        assert set(spec["components"]["securitySchemes"]) == {
            "dashboardToken",
            "apiToken",
        }
        for path in ("/api/v1/groups", "/api/v1/members", "/api/v1/rooms"):
            operation = spec["paths"][path]["get"]
            assert operation["security"] == [{}, {"apiToken": []}]
            assert not operation.get("x-token-only")
        for path in ("/api/v1/decisions", "/api/v1/protocols"):
            operation = spec["paths"][path]["get"]
            assert operation["security"] == [{"dashboardToken": []}, {"apiToken": []}]
            assert operation["x-token-only"] is True
        assert "GroupsResponse" in spec["components"]["schemas"]
        assert "MembersResponse" in spec["components"]["schemas"]
        assert "RoomsResponse" in spec["components"]["schemas"]
        for model in ("GroupWithMembers", "MemberGroup", "Room", "ResponsibleGroup"):
            assert "emoji" in spec["components"]["schemas"][model]["properties"]

    def test_docs_page_gets_the_spec(self):
        template = api_controller.api_docs.fn(request_with())

        assert template.name == "api_docs.html"
        assert template.context["spec"]["openapi"] == "3.1.0"
        assert template.context["base_url"] == "https://nc-bot.example.com"


@pytest.fixture
def room_directory(active_groups):
    NCUserList._cached_users["alice"].top = "33"
    NCUserList._cached_users["dave"].top = "33"
    NCUserList._cached_users["bob"].top = "34"
    active_groups[0].rooms = ["Viertelsaal", "Waschküche"]
    active_groups[1].rooms = ["Top 33"]
    config = BotConfig(
        floor_config={
            -1: "Waschküche 🧺",
            0: "Viertelsaal 🗣️",
            3: "33 🏠, 34",
        }
    )
    members = [NCUserList._cached_users[name] for name in ("alice", "bob", "dave")]
    with (
        patch.object(rooms_service, "bot_config", config),
        patch.object(NCUserList, "get_member_users", return_value=members),
    ):
        yield


@pytest.mark.usefixtures("room_directory")
class TestRoomsPayload:
    def test_lists_every_room_with_floor_and_kind(self):
        rooms = api_controller.rooms_payload()["rooms"]

        assert [(room["label"], room["floor"], room["kind"]) for room in rooms] == [
            ("Waschküche", -1, "community"),
            ("Viertelsaal", 0, "community"),
            ("Top 33", 3, "private"),
            ("Top 34", 3, "private"),
        ]

    def test_rooms_carry_the_emoji_from_the_floor_config(self):
        rooms = {
            room["label"]: room for room in api_controller.rooms_payload()["rooms"]
        }

        assert rooms["Waschküche"]["emoji"] == "🧺"
        assert rooms["Viertelsaal"]["emoji"] == "🗣️"
        assert rooms["Top 33"]["emoji"] == "🏠"
        assert rooms["Top 34"]["emoji"] == "🏠"

    def test_tops_list_their_residents(self):
        rooms = {
            room["label"]: room for room in api_controller.rooms_payload()["rooms"]
        }

        assert [person["username"] for person in rooms["Top 33"]["residents"]] == [
            "alice",
            "dave",
        ]
        assert rooms["Top 33"]["residents"][0] == {
            "username": "alice",
            "authentik_username": "alice.anders",
            "displayname": "Alice Anders",
        }
        assert rooms["Viertelsaal"]["residents"] == []

    def test_rooms_name_the_responsible_groups_and_their_coordinators(self):
        rooms = {
            room["label"]: room for room in api_controller.rooms_payload()["rooms"]
        }

        (group,) = rooms["Viertelsaal"]["groups"]
        assert group["name"] == "AG Struktur"
        assert group["emoji"] == "🏢"
        assert group["parent_group"] == "Koordinationskreis"
        assert [person["username"] for person in group["coordination"]] == ["alice"]
        assert [group["name"] for group in rooms["Top 33"]["groups"]] == ["UG IT"]
        assert [group["emoji"] for group in rooms["Top 33"]["groups"]] == ["💻"]
        assert rooms["Top 34"]["groups"] == []

    def test_community_filter_drops_private_rooms(self):
        rooms = api_controller.rooms_payload("community")["rooms"]

        assert [room["label"] for room in rooms] == ["Waschküche", "Viertelsaal"]
        assert all(room["residents"] == [] for room in rooms)

    def test_private_filter_keeps_tops_only(self):
        rooms = api_controller.rooms_payload("private")["rooms"]

        assert [room["label"] for room in rooms] == ["Top 33", "Top 34"]

    def test_unknown_filter_is_rejected(self):
        with pytest.raises(ValueError):
            api_controller.rooms_payload("everything")

    def test_endpoint_applies_the_filter(self):
        response = api_controller.api_rooms.fn(request_with(), kind="Community")
        payload = json.loads(response.body)

        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert {room["kind"] for room in payload["rooms"]} == {"community"}

    def test_endpoint_rejects_an_unknown_filter(self):
        response = api_controller.api_rooms.fn(request_with(), kind="garage")

        assert response.status_code == 400
