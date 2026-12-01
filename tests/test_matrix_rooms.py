"""Unit tests for the Matrix group chat room sync."""

from unittest.mock import MagicMock, Mock, patch

import pytest

from app.models.collective_page import CollectivePage
from app.models.group import Group
from app.services.config import ChatConfig, OrganisationConfig
from app.services.matrix import MatrixError
from app.services.matrix_rooms import (
    MatrixRoomSync,
    channel_slug,
    group_channels,
    space_channel,
    sync_chat_structure,
    sync_group_rooms,
)

SERVER = "example.com"


class FakeClient:
    """In-memory stand-in for `MatrixClient`, recording what was called."""

    def __init__(
        self,
        rooms=None,
        members=None,
        invite_errors=(),
        published=(),
        power_levels=None,
        spaces=(),
        join_rules=None,
    ):
        # alias -> room id
        self.rooms = dict(rooms or {})
        # room id -> {user id: membership}
        self.members = {room: dict(m) for room, m in (members or {}).items()}
        self.invite_errors = set(invite_errors)
        # room ids listed in the server's public room directory
        self.published = set(published)
        # room id -> m.room.power_levels content
        self.power_levels = {
            room: dict(content) for room, content in (power_levels or {}).items()
        }
        # room id -> m.room.join_rules content
        self.join_rules = {
            room: dict(content) for room, content in (join_rules or {}).items()
        }
        self.spaces = set(spaces)
        self.create_content = {
            room: {"m.federate": False, "type": "m.space"} for room in self.spaces
        }
        self.encryption: dict[str, dict] = {}

        self.server_name = SERVER
        self.user_domain = SERVER

        self.created: list[tuple[str, str]] = []
        self.created_spaces: list[tuple[str, str]] = []
        self.invites: list[tuple[str, str]] = []
        self.joined: list[str] = []
        self.space_children: list[tuple[str, str, str]] = []
        self.space_parents: list[tuple[str, str]] = []

    def room_alias(self, localpart: str) -> str:
        return f"#{localpart}:{self.server_name}"

    def user_id(self, localpart: str) -> str:
        return f"@{localpart}:{self.user_domain}"

    def whoami(self) -> str:
        return "@bot:example.com"

    def resolve_alias(self, alias: str):
        return self.rooms.get(alias)

    def create_public_room(self, localpart: str, name: str, topic: str = ""):
        alias = self.room_alias(localpart)
        room_id = f"!{localpart}:{self.server_name}"
        self.rooms[alias] = room_id
        self.members.setdefault(room_id, {"@bot:example.com": "join"})
        self.create_content[room_id] = {"m.federate": False}
        self.join_rules[room_id] = {"join_rule": "public"}
        self.created.append((localpart, name))
        self.published.add(room_id)
        return room_id

    def create_space(self, localpart: str, name: str, topic: str = ""):
        alias = self.room_alias(localpart)
        room_id = f"!{localpart}:{self.server_name}"
        self.rooms[alias] = room_id
        self.members.setdefault(room_id, {"@bot:example.com": "join"})
        self.create_content[room_id] = {"m.federate": False, "type": "m.space"}
        self.join_rules[room_id] = {"join_rule": "public"}
        self.spaces.add(room_id)
        self.created_spaces.append((localpart, name))
        self.published.add(room_id)
        return room_id

    def room_is_space(self, room_id: str) -> bool:
        return room_id in self.spaces

    def room_policy_violations(self, room_id: str):
        problems = []
        if (
            self.create_content.get(room_id, {"m.federate": False}).get(
                "m.federate", True
            )
            is not False
        ):
            problems.append("room is federated")
        if self.encryption.get(room_id):
            problems.append("room is encrypted")
        return problems

    def add_space_child(self, space_id: str, child_id: str, order: str = "") -> None:
        if (space_id, child_id, order) in self.space_children:
            return
        self.space_children.append((space_id, child_id, order))

    def add_space_parent(self, child_id: str, parent_id: str) -> None:
        if (child_id, parent_id) in self.space_parents:
            return
        self.space_parents.append((child_id, parent_id))

    def directory_visibility(self, room_id: str) -> str:
        return "public" if room_id in self.published else "private"

    def publish_room(self, room_id: str) -> None:
        self.published.add(room_id)

    def join_room(self, room_id_or_alias: str):
        self.joined.append(room_id_or_alias)
        return self.rooms.get(room_id_or_alias, room_id_or_alias)

    def room_members(self, room_id: str):
        return dict(self.members.get(room_id, {}))

    def get_state_event(self, room_id: str, event_type: str, state_key: str = ""):
        if event_type == "m.room.power_levels":
            return dict(self.power_levels.get(room_id, {}))
        if event_type == "m.room.join_rules":
            return dict(self.join_rules.get(room_id, {}))
        if event_type == "m.room.create":
            return dict(self.create_content.get(room_id, {"m.federate": False}))
        if event_type == "m.room.encryption":
            return dict(self.encryption.get(room_id, {}))
        if event_type == "m.space.child":
            for parent, child, order in self.space_children:
                if parent == room_id and child == state_key:
                    content: dict[str, object] = {"via": [self.server_name]}
                    if order:
                        content["order"] = order
                    return content
            return {}
        if event_type == "m.space.parent":
            for child, parent in self.space_parents:
                if child == room_id and parent == state_key:
                    return {"via": [self.server_name]}
            return {}
        return {}

    def put_state_event(self, room_id: str, event_type: str, content) -> None:
        if event_type == "m.room.power_levels":
            self.power_levels[room_id] = dict(content)
        elif event_type == "m.room.join_rules":
            self.join_rules[room_id] = dict(content)
        elif event_type == "m.room.create":
            self.create_content[room_id] = dict(content)
        elif event_type == "m.room.encryption":
            self.encryption[room_id] = dict(content)

    def invite(self, room_id: str, user_id: str) -> None:
        if user_id in self.invite_errors:
            raise MatrixError(f"cannot invite {user_id}", status=403)
        self.invites.append((room_id, user_id))
        self.members.setdefault(room_id, {})[user_id] = "invite"


@pytest.fixture
def userlist():
    """User list that maps a Nextcloud uuid to its authentik username."""
    users = MagicMock()
    users.chat_username.side_effect = lambda username: {
        "uuid-alice": "alice",
        "uuid-bob": "bob.builder",
    }.get(username, username)
    users.get_member_users.return_value = [
        Mock(username="uuid-alice"),
        Mock(username="uuid-bob"),
    ]
    users.filter_members.side_effect = lambda usernames: list(usernames)
    return users


def make_sync(client, userlist):
    return MatrixRoomSync(client=client, userlist=userlist)


def make_group(**kwargs):
    defaults = dict(
        name="AG Struktur",
        page_id=42,
        coordination=["uuid-alice"],
        delegate=[],
        members=["uuid-bob"],
        chat_channels=[],
    )
    defaults.update(kwargs)
    return Group(**defaults)


class TestChannelNaming:
    def test_group_name_becomes_slug(self):
        assert channel_slug("AG Struktur") == "ag-struktur"

    def test_extra_channel_name_becomes_slug(self):
        assert channel_slug("Fragen an AG Struktur") == "fragen-an-ag-struktur"

    def test_umlauts_are_transliterated(self):
        assert channel_slug("AG Öffentlichkeit & Räume") == "ag-oeffentlichkeit-raeume"

    def test_punctuation_is_collapsed(self):
        assert channel_slug("  UG IT / Infra  ") == "ug-it-infra"

    def test_group_channels_include_extras_without_duplicates(self):
        group = make_group(chat_channels=["Fragen an AG Struktur", "ag struktur"])

        assert [c.slug for c in group_channels(group)] == [
            "ag-struktur",
            "fragen-an-ag-struktur",
        ]

    def test_room_prefix_is_applied(self):
        with patch("app.services.matrix_rooms.settings") as fake_settings:
            fake_settings.matrix.room_prefix = "thd-"
            assert group_channels(make_group())[0].slug == "thd-ag-struktur"


class TestMemberMapping:
    def test_uses_authentik_username_as_localpart(self, userlist):
        sync = make_sync(FakeClient(), userlist)

        assert sync.matrix_ids(["uuid-alice", "uuid-bob"]) == [
            "@alice:example.com",
            "@bob.builder:example.com",
        ]

    def test_invalid_characters_are_dropped(self, userlist):
        userlist.chat_username.side_effect = lambda username: "Ann@ Smith"
        sync = make_sync(FakeClient(), userlist)

        assert sync.matrix_ids(["uuid-x"]) == ["@annsmith:example.com"]

    def test_full_matrix_id_is_kept_as_is(self, userlist):
        userlist.chat_username.side_effect = lambda username: "@alice:other.example"
        sync = make_sync(FakeClient(), userlist)

        assert sync.matrix_ids(["uuid-x"]) == ["@alice:other.example"]

    def test_leading_at_without_domain_gets_the_default_domain(self, userlist):
        userlist.chat_username.side_effect = lambda username: "@alice"
        sync = make_sync(FakeClient(), userlist)

        assert sync.matrix_ids(["uuid-x"]) == ["@alice:example.com"]


class TestRoomSync:
    def test_creates_public_room_and_invites_members(self, userlist):
        client = FakeClient()
        make_sync(client, userlist).sync_group(make_group())

        assert client.created == [("ag-struktur", "AG Struktur")]
        assert client.invites == [
            ("!ag-struktur:example.com", "@alice:example.com"),
            ("!ag-struktur:example.com", "@bob.builder:example.com"),
        ]

    def test_existing_room_is_reused(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={"!room:example.com": {}},
        )
        make_sync(client, userlist).sync_group(make_group())

        assert client.created == []
        assert [user for _, user in client.invites] == [
            "@alice:example.com",
            "@bob.builder:example.com",
        ]

    def test_members_are_never_removed_or_re_invited(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={
                "!room:example.com": {
                    "@alice:example.com": "join",
                    # someone who is no longer named on the page stays
                    "@carol:example.com": "join",
                }
            },
        )
        make_sync(client, userlist).sync_group(make_group())

        assert [user for _, user in client.invites] == ["@bob.builder:example.com"]
        assert client.members["!room:example.com"]["@carol:example.com"] == "join"

    def test_users_who_left_are_not_invited_again(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={"!room:example.com": {"@alice:example.com": "leave"}},
        )
        make_sync(client, userlist).sync_group(make_group())

        assert [user for _, user in client.invites] == ["@bob.builder:example.com"]

    def test_only_required_authentik_group_members_are_invited(self, userlist):
        userlist.filter_members.side_effect = lambda usernames: [
            name for name in usernames if name == "uuid-alice"
        ]
        client = FakeClient()

        make_sync(client, userlist).sync_group(make_group())

        assert userlist.filter_members.call_args.args[0] == [
            "uuid-alice",
            "uuid-bob",
        ]
        assert [user for _, user in client.invites] == ["@alice:example.com"]

    def test_extra_channels_get_the_same_members(self, userlist):
        client = FakeClient()
        group = make_group(chat_channels=["Fragen an AG Struktur"])

        make_sync(client, userlist).sync_group(group)

        assert [slug for slug, _ in client.created] == [
            "ag-struktur",
            "fragen-an-ag-struktur",
        ]
        assert [user for _, user in client.invites] == [
            "@alice:example.com",
            "@bob.builder:example.com",
            "@alice:example.com",
            "@bob.builder:example.com",
        ]

    def test_failing_invite_does_not_stop_the_others(self, userlist):
        client = FakeClient(invite_errors={"@alice:example.com"})
        make_sync(client, userlist).sync_group(make_group())

        assert [user for _, user in client.invites] == ["@bob.builder:example.com"]

    def test_bot_joins_a_room_it_cannot_read(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={"!room:example.com": {}},
        )
        forbidden = [MatrixError("forbidden", status=403)]
        original = client.room_members

        def room_members(room_id):
            if forbidden:
                raise forbidden.pop()
            return original(room_id)

        client.room_members = room_members  # type: ignore[method-assign]

        make_sync(client, userlist).sync_group(make_group())

        assert client.joined == ["#ag-struktur:example.com"]
        assert len(client.invites) == 2

    def test_failing_channel_does_not_break_the_next_one(self, userlist):
        client = FakeClient()
        group = make_group(chat_channels=["Fragen an AG Struktur"])

        def resolve_alias(alias):
            if alias == "#ag-struktur:example.com":
                raise MatrixError("boom", status=500)
            return None

        client.resolve_alias = resolve_alias  # type: ignore[method-assign]

        make_sync(client, userlist).sync_group(group)

        assert [slug for slug, _ in client.created] == ["fragen-an-ag-struktur"]


class TestMemberRights:
    """Bot-managed rooms share one permissive but address-safe policy."""

    def test_new_rooms_get_the_permissive_policy(self, userlist):
        client = FakeClient()

        make_sync(client, userlist).sync_group(make_group())

        levels = client.power_levels["!ag-struktur:example.com"]
        assert levels["users_default"] == 50
        assert levels["invite"] == 0
        assert levels["events"]["m.room.name"] == 0
        assert levels["events"]["m.room.topic"] == 0
        assert levels["events"]["m.room.canonical_alias"] == 100
        assert levels["events"]["m.room.power_levels"] == 100
        # newer room versions reject the creator inside `users`
        assert "@bot:example.com" not in levels.get("users", {})

    def test_new_rooms_are_open_to_members(self, userlist):
        client = FakeClient()

        make_sync(client, userlist).sync_group(make_group())

        assert client.join_rules["!ag-struktur:example.com"] == {"join_rule": "public"}

    def test_existing_invite_only_room_is_reopened(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={"!room:example.com": {"@bot:example.com": "join"}},
            join_rules={"!room:example.com": {"join_rule": "invite"}},
        )

        make_sync(client, userlist).sync_group(make_group())

        assert client.join_rules["!room:example.com"] == {"join_rule": "public"}

    def test_existing_restricted_room_is_reopened(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={"!room:example.com": {"@bot:example.com": "join"}},
            join_rules={
                "!room:example.com": {
                    "join_rule": "restricted",
                    "allow": [
                        {"type": "m.room_membership", "room_id": "!x:example.com"}
                    ],
                }
            },
        )

        make_sync(client, userlist).sync_group(make_group())

        assert client.join_rules["!room:example.com"] == {"join_rule": "public"}

    def test_members_may_not_change_the_join_rule(self, userlist):
        client = FakeClient()

        make_sync(client, userlist).sync_group(make_group())

        levels = client.power_levels["!ag-struktur:example.com"]
        assert levels["events"]["m.room.join_rules"] == 100
        assert levels["events"]["m.room.guest_access"] == 100

    def test_existing_rooms_are_upgraded_to_the_policy(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={"!room:example.com": {"@bot:example.com": "join"}},
            power_levels={
                "!room:example.com": {
                    "users_default": 0,
                    "users": {"@bot:example.com": 100, "@carol:example.com": 100},
                }
            },
        )

        make_sync(client, userlist).sync_group(make_group())

        levels = client.power_levels["!room:example.com"]
        assert levels["users_default"] == 50
        assert levels["invite"] == 0
        assert levels["events"]["m.room.canonical_alias"] == 100
        # explicit per-user levels are kept
        assert levels["users"]["@carol:example.com"] == 100

    def test_rooms_that_already_have_the_policy_are_left_alone(self, userlist):
        client = FakeClient()
        sync = make_sync(client, userlist)
        sync.sync_group(make_group())

        calls = []
        client.put_state_event = lambda *args: calls.append(args)

        sync.sync_group(make_group())

        assert calls == []

    def test_event_levels_above_the_bots_own_are_kept(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={"!room:example.com": {"@bot:example.com": "join"}},
            power_levels={
                "!room:example.com": {
                    "users_default": 0,
                    "users": {"@bot:example.com": 100},
                    "events": {"m.room.tombstone": 150, "m.room.name": 50},
                }
            },
        )

        make_sync(client, userlist).sync_group(make_group())

        levels = client.power_levels["!room:example.com"]
        assert levels["events"]["m.room.tombstone"] == 150
        assert levels["events"]["m.room.name"] == 0
        assert levels["events"]["m.room.canonical_alias"] == 100

    def test_failing_power_level_update_does_not_stop_invites(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={"!room:example.com": {"@bot:example.com": "join"}},
        )

        def refuse(room_id, event_type, content):
            raise MatrixError("not allowed", status=403)

        client.put_state_event = refuse

        make_sync(client, userlist).sync_group(make_group())

        assert len(client.invites) == 2


class TestRoomDirectory:
    """Channels stay findable in the local server's room directory."""

    def test_new_rooms_are_published(self, userlist):
        client = FakeClient()
        make_sync(client, userlist).sync_group(make_group())

        assert client.published == {"!ag-struktur:example.com"}

    def test_unlisted_existing_room_is_published(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={"!room:example.com": {}},
        )
        make_sync(client, userlist).sync_group(make_group())

        assert client.published == {"!room:example.com"}

    def test_listed_room_is_not_published_again(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={"!room:example.com": {}},
            published=["!room:example.com"],
        )
        calls = []
        client.publish_room = lambda room_id: calls.append(room_id)

        make_sync(client, userlist).sync_group(make_group())

        assert calls == []

    def test_refused_publication_does_not_stop_invites(self, userlist):
        client = FakeClient(
            rooms={"#ag-struktur:example.com": "!room:example.com"},
            members={"!room:example.com": {}},
        )

        def refuse(room_id):
            raise MatrixError("not allowed", status=403)

        client.publish_room = refuse

        make_sync(client, userlist).sync_group(make_group())

        assert len(client.invites) == 2


class TestChatStructure:
    """The `chat` block: root space, root channels, group and custom spaces."""

    def _config(self, **kwargs):
        config = MagicMock()
        config.chat = ChatConfig(**kwargs)
        config.organisation = OrganisationConfig()
        return patch("app.services.config.bot_config", config)

    def _groups(self):
        return [
            Group(name="Koordinationskreis", page_id=1),
            Group(name="AG Haus", page_id=2),
            Group(name="AG Struktur", page_id=3),
            Group(name="UG IT", page_id=4, parent_group="AG Struktur"),
            Group(name="Vorstand", page_id=5),
            Group(name="Großgruppe", page_id=6),
        ]

    def _run(self, client, userlist, groups=None, **config):
        with self._config(**config):
            with patch.object(Group, "fetch_active", return_value=groups or []):
                make_sync(client, userlist).sync_chat_structure()
        return client

    def test_root_space_and_channels_are_created_and_linked(self, userlist):
        client = FakeClient()

        self._run(
            client,
            userlist,
            root_space="Alle",
            root_channels=["Treibhaus Allgemein", "Wichtigstes"],
        )

        assert client.created_spaces == [("alle", "Alle")]
        assert client.created == [
            ("treibhaus-allgemein", "Treibhaus Allgemein"),
            ("wichtigstes", "Wichtigstes"),
        ]
        assert client.space_children == [
            ("!alle:example.com", "!treibhaus-allgemein:example.com", "01"),
            ("!alle:example.com", "!wichtigstes:example.com", "02"),
        ]
        assert client.space_parents == [
            ("!treibhaus-allgemein:example.com", "!alle:example.com"),
            ("!wichtigstes:example.com", "!alle:example.com"),
        ]

    def test_autojoin_invites_members_to_the_space_and_root_channels(self, userlist):
        client = FakeClient()

        self._run(
            client,
            userlist,
            root_space="Alle",
            root_channels=["Allgemein", "Tratsch"],
            root_channels_autojoin=True,
        )

        rooms = {"!alle:example.com", "!allgemein:example.com", "!tratsch:example.com"}
        assert {(room, user) for room, user in client.invites} == {
            (room, user)
            for room in rooms
            for user in ("@alice:example.com", "@bob.builder:example.com")
        }

    def test_autojoin_is_off_by_default(self, userlist):
        client = FakeClient()

        self._run(client, userlist, root_space="Alle", root_channels=["Allgemein"])

        assert client.invites == []

    def test_autojoin_respects_existing_membership(self, userlist):
        client = FakeClient(
            rooms={
                "#alle:example.com": "!alle:example.com",
                "#allgemein:example.com": "!allgemein:example.com",
            },
            spaces={"!alle:example.com"},
            members={
                "!alle:example.com": {
                    "@bot:example.com": "join",
                    # alice left the space earlier and must stay out
                    "@alice:example.com": "leave",
                },
                "!allgemein:example.com": {"@bot:example.com": "join"},
            },
        )

        self._run(
            client,
            userlist,
            root_space="Alle",
            root_channels=["Allgemein"],
            root_channels_autojoin=True,
        )

        assert [
            invite for invite in client.invites if invite[0] == "!alle:example.com"
        ] == [("!alle:example.com", "@bob.builder:example.com")]
        assert [
            invite for invite in client.invites if invite[0] == "!allgemein:example.com"
        ] == [
            ("!allgemein:example.com", "@alice:example.com"),
            ("!allgemein:example.com", "@bob.builder:example.com"),
        ]

    def test_autojoin_only_invites_configured_members(self, userlist):
        userlist.get_member_users.return_value = [Mock(username="uuid-alice")]
        client = FakeClient()

        self._run(
            client,
            userlist,
            root_space="Alle",
            root_channels=["Allgemein"],
            root_channels_autojoin=True,
        )

        assert {user for _, user in client.invites} == {"@alice:example.com"}

    def test_autojoin_invites_group_space_members_but_not_extra_spaces(self, userlist):
        groups = self._groups()
        # AG Haus is a top-level group; only its members belong in its space.
        groups[1].members = ["uuid-alice"]
        client = FakeClient()

        self._run(
            client,
            userlist,
            groups=groups,
            root_space="Alle",
            root_channels=["Allgemein"],
            root_channels_autojoin=True,
            space_per_toplevel_group=True,
            extra_spaces={"Sonstiges-Space": ["Katzen"]},
        )

        assert {room for room, _ in client.invites} == {
            "!alle:example.com",
            "!allgemein:example.com",
            "!ag-haus-space:example.com",
        }
        assert [
            invite
            for invite in client.invites
            if invite[0] == "!ag-haus-space:example.com"
        ] == [("!ag-haus-space:example.com", "@alice:example.com")]

    def test_group_space_autojoin_invites_all_roles_of_the_group(self, userlist):
        groups = [
            Group(name="AG Haus", page_id=1, coordination=["uuid-alice"]),
            Group(name="UG Mobilität", page_id=2, parent_group="AG Haus"),
        ]
        groups[1].members = ["uuid-bob"]
        client = FakeClient()

        self._run(
            client,
            userlist,
            groups=groups,
            root_space="Alle",
            space_per_toplevel_group=True,
        )

        # The coordinator of AG Haus is invited to its space; the member of
        # the subgroup is not, because "UG Mobilität" has no space of its own.
        assert client.invites == [("!ag-haus-space:example.com", "@alice:example.com")]

    def test_group_space_autojoin_can_be_disabled(self, userlist):
        groups = [Group(name="AG Haus", page_id=1, members=["uuid-alice"])]
        client = FakeClient()

        self._run(
            client,
            userlist,
            groups=groups,
            root_space="Alle",
            space_per_toplevel_group=True,
            group_space_autojoin=False,
        )

        assert client.invites == []

    def test_group_space_autojoin_respects_existing_membership(self, userlist):
        groups = [Group(name="AG Haus", page_id=1, members=["uuid-alice"])]
        client = FakeClient(
            rooms={"#ag-haus-space:example.com": "!ag-haus-space:example.com"},
            spaces={"!ag-haus-space:example.com"},
            members={
                "!ag-haus-space:example.com": {
                    "@bot:example.com": "join",
                    "@alice:example.com": "leave",
                }
            },
        )

        self._run(
            client,
            userlist,
            groups=groups,
            root_space="Alle",
            space_per_toplevel_group=True,
        )

        assert client.invites == []

    def test_root_space_gets_the_permissive_policy(self, userlist):
        client = FakeClient()

        self._run(client, userlist, root_space="Alle")

        levels = client.power_levels["!alle:example.com"]
        assert levels["users_default"] == 50
        assert levels["invite"] == 0
        assert levels["events"]["m.room.canonical_alias"] == 100

    def test_existing_private_space_is_opened(self, userlist):
        client = FakeClient(
            rooms={"#alle:example.com": "!alle:example.com"},
            spaces={"!alle:example.com"},
            members={"!alle:example.com": {"@bot:example.com": "join"}},
            join_rules={"!alle:example.com": {"join_rule": "invite"}},
        )

        self._run(client, userlist, root_space="Alle")

        assert client.join_rules["!alle:example.com"] == {"join_rule": "public"}

    def test_extra_spaces_become_spaces_with_regular_rooms(self, userlist):
        client = FakeClient()

        self._run(
            client,
            userlist,
            root_space="Alle",
            extra_spaces={"Sonstiges-Space": ["Katzen", "Musik"]},
        )

        spaces = {name for _, name in client.created_spaces}
        rooms = {name for _, name in client.created}
        assert spaces == {"Alle", "Sonstiges-Space"}
        assert rooms == {"Katzen", "Musik"}

        extra_id = "!sonstiges-space:example.com"
        assert ("!alle:example.com", extra_id, "01") in client.space_children
        assert (extra_id, "!katzen:example.com", "01") in client.space_children
        assert (extra_id, "!musik:example.com", "02") in client.space_children

    def test_toplevel_groups_get_spaces_unless_listed_in_extra_spaces(self, userlist):
        client = FakeClient()
        groups = self._groups()

        self._run(
            client,
            userlist,
            groups=groups,
            root_space="Alle",
            space_per_toplevel_group=True,
            extra_spaces={"Koordinations-Space": ["Koordinationskreis", "Vorstand"]},
        )

        spaces = {name for _, name in client.created_spaces}
        # Koordinationskreis and Vorstand are covered by the custom space;
        # Großgruppe is not a top-level organigram group.
        assert spaces == {
            "Alle",
            "AG Haus-space",
            "AG Struktur-space",
            "Koordinations-Space",
        }
        # The group's own room goes into its automatic space.
        assert (
            "!ag-haus-space:example.com",
            "!ag-haus:example.com",
            "01",
        ) in client.space_children
        # Custom space children are regular rooms, not spaces.
        assert (
            "!koordinations-space:example.com",
            "!koordinationskreis:example.com",
            "01",
        ) in client.space_children

    def test_no_group_spaces_when_disabled(self, userlist):
        client = FakeClient()

        self._run(
            client,
            userlist,
            groups=self._groups(),
            root_space="Alle",
            space_per_toplevel_group=False,
        )

        assert client.created_spaces == [("alle", "Alle")]

    def test_room_per_group_nests_subgroup_rooms_in_parent_spaces(self, userlist):
        client = FakeClient()
        groups = [
            Group(name="Koordinationskreis", page_id=1),
            Group(name="AG Haus", page_id=2),
            Group(name="UG Mobilität", page_id=3, parent_group="AG Haus"),
            Group(name="RT Bücher", page_id=4, parent_group="UG Mobilität"),
            Group(name="UAG Test", page_id=5, parent_group="Koordinationskreis"),
        ]

        self._run(
            client,
            userlist,
            groups=groups,
            root_space="Alle",
            space_per_toplevel_group=True,
            room_per_group=True,
            extra_spaces={"Koordinations-Space": ["Koordinationskreis"]},
        )

        created = {name for _, name in client.created}
        assert {"AG Haus", "UG Mobilität", "RT Bücher", "UAG Test"} <= created

        links = set(client.space_children)
        assert (
            "!ag-haus-space:example.com",
            "!ug-mobilitaet:example.com",
            "",
        ) in links
        # deeper levels use the nearest ancestor that has a space
        assert (
            "!ag-haus-space:example.com",
            "!rt-buecher:example.com",
            "",
        ) in links
        # a parent covered by extra_spaces uses that custom space
        assert (
            "!koordinations-space:example.com",
            "!uag-test:example.com",
            "",
        ) in links

    def test_room_per_group_disabled_leaves_subgroup_rooms_alone(self, userlist):
        client = FakeClient()
        groups = [
            Group(name="Koordinationskreis", page_id=1),
            Group(name="AG Haus", page_id=2),
            Group(name="UG Mobilität", page_id=3, parent_group="AG Haus"),
        ]

        self._run(
            client,
            userlist,
            groups=groups,
            root_space="Alle",
            space_per_toplevel_group=True,
            room_per_group=False,
        )

        assert "UG Mobilität" not in {name for _, name in client.created}

    def test_parent_space_walks_up_to_the_nearest_space(self):
        from app.services.matrix_rooms import parent_space_id

        groups = {
            "ag haus": Group(name="AG Haus", page_id=1),
            "ug mobilität": Group(
                name="UG Mobilität", page_id=2, parent_group="AG Haus"
            ),
        }

        assert (
            parent_space_id("UG Mobilität", {"ag haus": "!space"}, {}, groups)
            == "!space"
        )

    def test_existing_root_space_is_reused(self, userlist):
        client = FakeClient(
            rooms={"#alle:example.com": "!existing-root:example.com"},
            members={"!existing-root:example.com": {"@bot:example.com": "join"}},
            spaces={"!existing-root:example.com"},
            power_levels={"!existing-root:example.com": {"users_default": 0}},
        )

        self._run(client, userlist, root_space="Alle")

        assert client.created_spaces == []
        assert client.power_levels["!existing-root:example.com"]["users_default"] == 50

    def test_existing_regular_room_with_the_root_alias_is_left_alone(self, userlist):
        client = FakeClient(
            rooms={"#alle:example.com": "!not-a-space:example.com"},
            members={"!not-a-space:example.com": {"@bot:example.com": "join"}},
        )

        self._run(client, userlist, root_space="Alle", root_channels=["Tratsch"])

        assert client.created_spaces == []
        assert client.created == []

    def test_no_root_space_means_no_structure(self, userlist):
        client = FakeClient()

        self._run(client, userlist, root_space="", root_channels=["Tratsch"])

        assert client.created == []
        assert client.created_spaces == []

    def test_entry_point_never_raises(self, userlist):
        sync = make_sync(FakeClient(), userlist)
        with patch.object(
            sync, "sync_chat_structure", side_effect=RuntimeError("boom")
        ):
            sync_chat_structure(sync=sync)

    def test_space_channel_uses_the_room_prefix(self):
        with patch("app.services.matrix_rooms.settings.matrix.room_prefix", "thd-"):
            assert space_channel("AG Haus-space").slug == "thd-ag-haus-space"


class TestSyncEntryPoint:
    def test_disabled_without_matrix_settings(self):
        with patch("app.services.matrix_rooms.matrix_enabled", return_value=False):
            with patch("app.services.matrix_rooms.MatrixRoomSync") as factory:
                sync_group_rooms(make_group())

        factory.assert_not_called()

    def test_errors_never_propagate_to_the_parser(self, userlist):
        sync = make_sync(FakeClient(), userlist)
        with patch.object(sync, "sync_group", side_effect=RuntimeError("boom")):
            sync_group_rooms(make_group(), sync=sync)


class TestChatChannelParsing:
    """`Chat-Gruppen:` on a group page adds extra channels."""

    @pytest.fixture
    def mock_bot_config(self):
        config = MagicMock()
        config.organisation = OrganisationConfig()
        return config

    def parse(self, content, mock_bot_config):
        page = Mock(spec=CollectivePage)
        page.content = content
        page.full_path = "AG Struktur"
        page.file_path = "AG Struktur/README.md"
        page.page_id = 42
        page.emoji = "🏢"
        page.timestamp = 1735689600

        group = Group(name="AG Struktur", page_id=42)
        with patch("app.models.group.bot_config", mock_bot_config):
            with patch.object(CollectivePage, "get_from_page_id", return_value=page):
                with patch.object(Group, "store"):
                    group.update_from_page()
        return group

    def test_single_channel(self, mock_bot_config):
        group = self.parse(
            "# AG Struktur\n\n**Chat-Kanäle:** Fragen an AG Struktur\n",
            mock_bot_config,
        )

        assert group.chat_channels == ["Fragen an AG Struktur"]

    @pytest.mark.parametrize(
        "keyword",
        [
            "Chat-Gruppen",
            "Chat-Gruppe",
            "Chatgruppen",
            "Chat-Rooms",
            "Chat-Räume",
            "Chat-Raeume",
            "Chat-Kanäle",  # legacy spelling still works
        ],
    )
    def test_recognised_keywords(self, mock_bot_config, keyword):
        group = self.parse(f"{keyword}: Fragen an AG Struktur\n", mock_bot_config)

        assert group.chat_channels == ["Fragen an AG Struktur"]
        assert mock_bot_config.organisation.group_chat_channel_keywords[0] == (
            "chat-gruppen"
        )

    def test_markdown_link_keeps_only_the_name(self, mock_bot_config):
        group = self.parse(
            "**Chat-Kanäle:** "
            "[AG Struktur](https://chat.treibhausdonaufeld.at/channel/AG-Struktur)\n",
            mock_bot_config,
        )

        assert group.chat_channels == ["AG Struktur"]

    def test_markdown_is_stripped_from_every_entry(self, mock_bot_config):
        group = self.parse(
            "Chat-Kanäle: **Termine**, `Bau`, [Fragen](https://chat.example/x)\n",
            mock_bot_config,
        )

        assert group.chat_channels == ["Termine", "Bau", "Fragen"]

    def test_entry_that_is_only_a_link_is_dropped(self, mock_bot_config):
        group = self.parse(
            "Chat-Kanäle: https://chat.example/channel/x, Termine\n", mock_bot_config
        )

        assert group.chat_channels == ["Termine"]

    def test_multiple_channels(self, mock_bot_config):
        group = self.parse(
            "Chat-Kanäle: Fragen an AG Struktur, Termine\n", mock_bot_config
        )

        assert group.chat_channels == ["Fragen an AG Struktur", "Termine"]

    def test_no_keyword_means_no_extra_channels(self, mock_bot_config):
        group = self.parse("# AG Struktur\n\nmention://user/alice\n", mock_bot_config)

        assert group.chat_channels == []

    def test_channels_are_replaced_on_reparse(self, mock_bot_config):
        group = self.parse("Chat-Kanäle: Termine\n", mock_bot_config)
        assert group.chat_channels == ["Termine"]

        page = Mock(spec=CollectivePage)
        page.content = "Chat-Kanäle: Termine\n"
        page.full_path = "AG Struktur"
        page.file_path = "AG Struktur/README.md"
        page.page_id = 42
        page.emoji = ""
        page.timestamp = 1735689600
        with patch("app.models.group.bot_config", mock_bot_config):
            with patch.object(CollectivePage, "get_from_page_id", return_value=page):
                with patch.object(Group, "store"):
                    group.update_from_page()

        assert group.chat_channels == ["Termine"]

    def test_members_are_still_parsed_after_the_keyword(self, mock_bot_config):
        group = self.parse(
            "Chat-Kanäle: Termine\n\n**Mitglieder:**\nmention://user/alice\n",
            mock_bot_config,
        )

        assert group.chat_channels == ["Termine"]
        assert group.members == ["alice"]
