"""Tests for the room directory and the Top parsed from a Nextcloud address."""

from unittest.mock import patch

import pytest

from app.models.group import Group
from app.models.user import NCUser, NCUserList, extract_top
from app.services import rooms as rooms_service
from app.services.config import BotConfig, split_room_emoji


class TestTopFromAddress:
    def test_reads_the_part_after_the_first_slash(self):
        assert extract_top("Simone-Veil-Gasse 7/33") == "33"

    def test_ignores_the_postal_code_and_city(self):
        assert extract_top("Simone-Veil-Gasse 7/33, 1210 Wien") == "33"

    def test_keeps_a_more_specific_top(self):
        assert extract_top("Simone-Veil-Gasse 7/33/2, 1210 Wien") == "33/2"

    def test_drops_a_written_top_prefix(self):
        assert extract_top("Simone-Veil-Gasse 7/Top 12") == "12"

    def test_address_without_a_top_is_empty(self):
        assert extract_top("Simone-Veil-Gasse 7") == ""
        assert extract_top("") == ""

    def test_apply_ocs_stores_address_and_top(self):
        from app.models.user import OCSUser

        user = NCUser(username="alice")
        user.apply_ocs(
            OCSUser(
                id="alice",
                displayname="Alice",
                address="Simone-Veil-Gasse 7/33, 1210 Wien",
                phone="+43 660 1234567",
                email="alice@example.org",
            )
        )

        assert user.address == "Simone-Veil-Gasse 7/33, 1210 Wien"
        assert user.top == "33"
        assert user.top_display == "Top 33"
        assert user.phone == "+43 660 1234567"
        assert user.email == "alice@example.org"


class TestFloorConfig:
    def test_accepts_compact_comma_separated_rooms(self):
        config = BotConfig(
            floor_config={
                "-1": "Bewegungsraum, Waschküche",
                0: "Viertelküche,Viertelsaal",
                1: "1,2,3,4,5,6,7,8",
            }
        )

        assert config.floor_config == {
            -1: ["Bewegungsraum", "Waschküche"],
            0: ["Viertelküche", "Viertelsaal"],
            1: ["1", "2", "3", "4", "5", "6", "7", "8"],
        }

    def test_accepts_a_yaml_list_per_floor(self):
        config = BotConfig(floor_config={2: ["Gemeinschaftsküche", 9, 10]})

        assert config.floor_config == {2: ["Gemeinschaftsküche", "9", "10"]}

    def test_rejects_non_numeric_floors(self):
        with pytest.raises(ValueError):
            BotConfig(floor_config={"EG": "Viertelsaal"})


class TestRoomEmojis:
    def test_splits_a_trailing_emoji_off_the_room_name(self):
        assert split_room_emoji("Viertelsaal 🗣️") == ("Viertelsaal", "🗣️")
        assert split_room_emoji("WC 2. OG 🚻") == ("WC 2. OG", "🚻")

    def test_plain_names_with_spaces_and_numbers_have_no_emoji(self):
        assert split_room_emoji("WC 2. OG") == ("WC 2. OG", "")
        assert split_room_emoji("Top 33") == ("Top 33", "")
        assert split_room_emoji(0) == ("0", "")
        assert split_room_emoji("") == ("", "")

    def test_accepts_emoji_in_compact_and_list_forms(self):
        config = BotConfig(
            floor_config={
                0: "Viertelsaal 🗣️, WC 🚻",
                1: ["1 🏠", "Gästezimmer 🛏️"],
            }
        )

        assert config.floor_config == {
            0: ["Viertelsaal", "WC"],
            1: ["1", "Gästezimmer"],
        }
        assert config.room_emojis == {
            "viertelsaal": "🗣️",
            "wc": "🚻",
            "1": "🏠",
            "gästezimmer": "🛏️",
        }

    def test_an_explicit_emoji_map_wins_over_the_inline_one(self):
        config = BotConfig(
            floor_config={0: "Viertelsaal 🗣️"},
            room_emojis={"Viertelsaal": "🎤"},
        )

        assert config.room_emojis == {"viertelsaal": "🎤"}


class TestRoomMatching:
    def test_room_key_ignores_case_and_a_top_prefix(self):
        assert rooms_service.room_key("ViertelSAAL") == "viertelsaal"
        assert rooms_service.room_key("Top 33") == "33"

    def test_top_rooms_are_labelled_as_tops(self):
        assert rooms_service.room_label("33") == "Top 33"
        assert rooms_service.room_label("Top 33") == "Top 33"
        assert rooms_service.room_label("Viertelsaal") == "Viertelsaal"

    def test_the_same_room_gets_the_same_anchor_in_both_spellings(self):
        assert rooms_service.room_anchor("33") == rooms_service.room_anchor("Top 33")

    def test_room_emoji_lookup_drops_a_top_prefix(self):
        config = BotConfig(floor_config={3: "33 🏠"})
        with patch.object(rooms_service, "bot_config", config):
            assert rooms_service.room_emoji("Top 33") == "🏠"
            assert rooms_service.room_emoji("33") == "🏠"

    def test_rooms_without_an_emoji_fall_back_to_a_house(self):
        config = BotConfig(floor_config={0: "Viertelsaal"})
        with patch.object(rooms_service, "bot_config", config):
            assert rooms_service.room_emoji("34") == "🏠"
            assert rooms_service.room_emoji("Viertelsaal") == "🏠"


class TestFloorRows:
    @pytest.fixture
    def config(self):
        return BotConfig(
            floor_config={
                -1: "Bewegungsraum",
                0: "Viertelsaal 🗣️",
                3: "33 🏠, 34",
            }
        )

    @pytest.fixture
    def users(self):
        return [
            NCUser(username="alice", displayname="Alice", top="33"),
            NCUser(username="bob", displayname="Bob", top="34"),
        ]

    @pytest.fixture
    def groups(self):
        return [
            Group(name="AG Viertel", page_id=1, rooms=["Viertelsaal", "33"]),
            Group(name="UG Treppe", page_id=2, rooms=["Top 33"]),
        ]

    def test_joins_residents_and_groups_per_room(self, config, users, groups):
        NCUserList._cached_users = {user.username: user for user in users}
        with (
            patch.object(rooms_service, "bot_config", config),
            patch.object(Group, "active_cached", return_value=groups),
            patch.object(NCUserList, "get_enabled_users", return_value=users),
        ):
            floors = rooms_service.floor_rows()

        by_floor = {floor["floor"]: floor for floor in floors}
        assert [floor["floor"] for floor in floors] == [-1, 0, 3]

        top_33 = by_floor[3]["rooms"][0]
        assert top_33["label"] == "Top 33"
        assert top_33["emoji"] == "🏠"
        assert [user.username for user in top_33["residents"]] == ["alice"]
        assert [group.name for group in top_33["groups"]] == [
            "AG Viertel",
            "UG Treppe",
        ]

        top_34 = by_floor[3]["rooms"][1]
        assert [user.username for user in top_34["residents"]] == ["bob"]
        assert top_34["emoji"] == "🏠"
        assert top_34["groups"] == []

        assert by_floor[0]["rooms"][0]["emoji"] == "🗣️"

    def test_named_rooms_have_no_residents(self, config, users, groups):
        NCUserList._cached_users = {user.username: user for user in users}
        with (
            patch.object(rooms_service, "bot_config", config),
            patch.object(Group, "active_cached", return_value=groups),
            patch.object(NCUserList, "get_enabled_users", return_value=users),
        ):
            floors = rooms_service.floor_rows()

        shared = floors[1]["rooms"][0]
        assert shared["is_top"] is False
        assert shared["residents"] == []
        assert [group.name for group in shared["groups"]] == ["AG Viertel"]

    def test_residents_are_not_limited_to_members(self, config, users, groups):
        # A minor who lives in Top 33 is not a "member" (the members page
        # filters them out) but is still a resident.
        minor = NCUser(
            username="mila",
            displayname="Mila Beispiel",
            top="33",
            authentik_groups=["Minderjährige"],
        )
        NCUserList._cached_users = {user.username: user for user in users + [minor]}
        with (
            patch.object(rooms_service, "bot_config", config),
            patch.object(Group, "active_cached", return_value=groups),
            patch.object(NCUserList, "get_enabled_users", return_value=users + [minor]),
            patch.object(NCUserList, "get_member_users", return_value=users),
        ):
            floors = rooms_service.floor_rows()

        top_33 = next(floor for floor in floors if floor["floor"] == 3)["rooms"][0]
        assert [user.username for user in top_33["residents"]] == ["alice", "mila"]

    def test_only_private_rooms(self, config, users, groups):
        NCUserList._cached_users = {user.username: user for user in users}
        with (
            patch.object(rooms_service, "bot_config", config),
            patch.object(Group, "active_cached", return_value=groups),
            patch.object(NCUserList, "get_enabled_users", return_value=users),
        ):
            floors = rooms_service.floor_rows(include_shared=False)

        labels = [room["label"] for floor in floors for room in floor["rooms"]]
        assert labels == ["Top 33", "Top 34"]
        assert [floor["floor"] for floor in floors] == [3]

    def test_only_shared_rooms(self, config, users, groups):
        NCUserList._cached_users = {user.username: user for user in users}
        with (
            patch.object(rooms_service, "bot_config", config),
            patch.object(Group, "active_cached", return_value=groups),
            patch.object(NCUserList, "get_enabled_users", return_value=users),
        ):
            floors = rooms_service.floor_rows(include_private=False)

        labels = [room["label"] for floor in floors for room in floor["rooms"]]
        assert labels == ["Bewegungsraum", "Viertelsaal"]
        assert [floor["floor"] for floor in floors] == [-1, 0]

    def test_no_room_type_selected(self, config, users, groups):
        NCUserList._cached_users = {user.username: user for user in users}
        with (
            patch.object(rooms_service, "bot_config", config),
            patch.object(Group, "active_cached", return_value=groups),
            patch.object(NCUserList, "get_enabled_users", return_value=users),
        ):
            floors = rooms_service.floor_rows(
                include_shared=False, include_private=False
            )

        assert floors == []

    def test_empty_configuration_has_no_floors(self):
        with patch.object(rooms_service, "bot_config", BotConfig()):
            assert rooms_service.floor_rows() == []
