"""Unit tests for the members overview and its detail views."""

from unittest.mock import Mock, patch

import pytest

from app.controllers import members as members_controller
from app.models.group import Group
from app.models.group_role import GroupRole
from app.models.member_leave import MemberLeave
from app.models.user import NCUser
from app.services.avatar_fetcher import AvatarResult
from app.settings import settings

JAN = 1735689600  # 2025-01-01


@pytest.fixture(autouse=True)
def avatar_settings(tmp_path_factory):
    """Keep the avatar lookups of every test away from the real bot config
    (which would try to load from the database) and from a real folder."""
    from app.services.config import AvatarConfig

    folder = tmp_path_factory.mktemp("no-avatars")
    with (
        patch.object(members_controller, "bot_config", Mock(avatare=AvatarConfig())),
        patch.object(settings, "avatar_folder", str(folder)),
        patch.dict(members_controller._live_avatars, clear=True),
        patch.dict(members_controller._thumbs, clear=True),
    ):
        yield


FEB = 1738368000  # 2025-02-01
MAR = 1740787200  # 2025-03-01
FAR_FUTURE = 1893456000  # 2030-01-01


@pytest.fixture
def groups():
    return [
        Group(
            name="AG Haus",
            page_id=1,
            coordination=["alice"],
            delegate=[],
            members=["bob"],
        ),
        Group(
            name="AG Garten",
            page_id=2,
            coordination=[],
            delegate=["bob"],
            members=[],
        ),
    ]


@pytest.fixture
def history():
    return [
        GroupRole(
            username="alice",
            group_name="AG Haus",
            page_id=1,
            role="coordination",
            start_date=JAN,
        ),
        GroupRole(
            username="bob",
            group_name="AG Haus",
            page_id=1,
            role="member",
            start_date=FEB,
        ),
        GroupRole(
            username="bob",
            group_name="AG Garten",
            page_id=2,
            role="delegate",
            start_date=FEB,
        ),
        # carol left the coordination of AG Haus before alice took over
        GroupRole(
            username="carol",
            group_name="AG Haus",
            page_id=1,
            role="coordination",
            start_date=JAN,
            end_date=MAR,
        ),
    ]


@pytest.fixture
def leaves():
    return [
        # bob is on leave with no announced end
        MemberLeave(
            username="bob",
            group_name="AG Haus",
            page_id=1,
            start_date=FEB,
        ),
        # carol's leave ran out long ago
        MemberLeave(
            username="carol",
            group_name="AG Haus",
            page_id=1,
            start_date=JAN,
            until_date=MAR,
            end_date=MAR,
        ),
    ]


@pytest.fixture
def users():
    return {
        "alice": NCUser(
            username="alice",
            displayname="Alice Anders",
            enabled=True,
            authentik_groups=["Mitglieder"],
        ),
        "bob": NCUser(
            username="bob",
            displayname="Bob Berger",
            enabled=True,
            authentik_groups=[],
        ),
        # carol is no longer an active Nextcloud user
        "carol": NCUser(username="carol", displayname="Carol Curie", enabled=False),
    }


@pytest.fixture(autouse=True)
def patched_data(groups, history, users, leaves):
    from app.models.user import NCUserList

    NCUserList._cached_users = users
    with (
        patch.object(Group, "all_cached", return_value=groups),
        patch.object(GroupRole, "all_rows", return_value=history),
        patch.object(
            GroupRole,
            "current",
            return_value=[r for r in history if r.end_date is None],
        ),
        patch.object(
            MemberLeave,
            "open_rows",
            return_value=[r for r in leaves if r.end_date is None],
        ),
    ):
        yield


class TestMemberRows:
    def test_lists_current_roles_per_member(self):
        rows = {row["username"]: row for row in members_controller.member_rows()}

        assert set(rows) == {"alice", "bob", "carol"}
        assert [(r["group"], r["role"]) for r in rows["bob"]["roles"]] == [
            ("AG Garten", "delegate"),
            ("AG Haus", "member"),
        ]
        assert rows["alice"]["roles"][0]["role_label"]
        assert rows["alice"]["roles"][0]["start"] == "2025-01-01"

    def test_former_members_are_listed_as_inactive_without_roles(self):
        rows = {row["username"]: row for row in members_controller.member_rows()}

        assert rows["carol"]["active"] is False
        assert rows["carol"]["roles"] == []

    def test_a_retired_group_no_longer_grants_a_current_role(self, groups):
        # The group keeps its last membership, but it does not exist any more
        # — bob's time in it belongs to the history.
        groups[1].end_date = MAR

        rows = {row["username"]: row for row in members_controller.member_rows()}

        assert [r["group"] for r in rows["bob"]["roles"]] == ["AG Haus"]

    def test_role_filter_keeps_only_holders_of_that_role(self):
        rows = members_controller.member_rows(role_filter="coordination")

        assert [row["username"] for row in rows] == ["alice"]

    def test_group_filter_keeps_only_current_members_of_that_group(self):
        rows = members_controller.member_rows(group_filter="AG Garten")

        assert [row["username"] for row in rows] == ["bob"]

    def test_query_matches_the_display_name(self):
        rows = members_controller.member_rows(query="berger")

        assert [row["username"] for row in rows] == ["bob"]

    def test_active_members_are_sorted_before_inactive_ones(self):
        rows = members_controller.member_rows()

        assert [row["username"] for row in rows] == ["alice", "bob", "carol"]

    def test_only_the_configured_authentik_group_is_listed(self):
        # With AUTH__MEMBER_GROUP_NAME set (and authentik connected), the page
        # lists members of that group only — bob and carol drop out even
        # though they hold roles or appear in the history.
        with (
            patch.object(settings.auth, "member_group_name", "Mitglieder"),
            patch.object(settings.auth, "authentik_base_url", "https://auth.test"),
        ):
            rows = members_controller.member_rows()

        assert [row["username"] for row in rows] == ["alice"]
        assert rows[0]["active"] is True


class TestMemberGroupFilter:
    @pytest.fixture(autouse=True)
    def member_groups(self, users):
        from app.models.user import NCUserList

        users["bob"].authentik_groups = ["Minderjährige"]
        users["dora"] = NCUser(
            username="dora",
            displayname="Dora Dorn",
            enabled=True,
            authentik_groups=["Gäste"],
        )
        with (
            patch.object(
                NCUserList,
                "required_authentik_groups",
                return_value=["Mitglieder", "Minderjährige"],
            ),
            patch.object(settings.auth, "authentik_base_url", "https://auth.test"),
        ):
            yield

    def test_every_configured_group_is_selected_by_default(self):
        rows = members_controller.member_rows()

        # dora is in no configured group, carol is disabled
        assert [row["username"] for row in rows] == ["alice", "bob"]

    def test_a_single_group_can_be_selected(self):
        rows = members_controller.member_rows(member_groups=["Minderjährige"])

        assert [row["username"] for row in rows] == ["bob"]

    def test_unselecting_every_group_lists_nobody(self):
        assert members_controller.member_rows(member_groups=[]) == []

    def test_groups_outside_the_configuration_are_ignored(self):
        rows = members_controller.member_rows(member_groups=["Gäste", "mitglieder"])

        assert [row["username"] for row in rows] == ["alice"]

    def test_selection_keeps_the_configured_spelling(self):
        configured = ["Mitglieder", "Minderjährige"]

        assert members_controller.selected_member_groups(None, configured) == (
            configured
        )
        assert members_controller.selected_member_groups(
            ["minderjährige", "Gäste"], configured
        ) == ["Minderjährige"]
        assert members_controller.selected_member_groups([], configured) == []


class TestFloorFilter:
    def test_keeps_only_residents_of_tops_on_that_floor(self, users):
        users["alice"].top = "33"
        users["bob"].top = "7"

        with patch(
            "app.services.rooms.bot_config", Mock(floor_config={1: ["7"], 3: ["33"]})
        ):
            rows = members_controller.member_rows(floor_filter="3")

        assert [row["username"] for row in rows] == ["alice"]

    def test_users_without_a_top_are_on_no_floor(self, users):
        with patch("app.services.rooms.bot_config", Mock(floor_config={1: ["7"]})):
            rows = members_controller.member_rows(floor_filter="1")

        assert rows == []


class TestTopInTheOverview:
    def test_rows_carry_the_members_top(self, users):
        users["alice"].top = "33"

        rows = {row["username"]: row for row in members_controller.member_rows()}

        assert rows["alice"]["top"] == "33"
        assert rows["alice"]["top_display"] == "Top 33"
        # a member without an address has no Top to show
        assert rows["bob"]["top"] == ""
        assert rows["bob"]["top_display"] == ""


class TestLeaveInTheOverview:
    def test_marks_the_member_as_on_leave(self):
        rows = {row["username"]: row for row in members_controller.member_rows()}

        assert rows["bob"]["on_leave"] is True
        assert rows["bob"]["leave_since"] == "2025-02-01"
        # no announced end -> no date to show
        assert rows["bob"]["leave_until"] == ""
        assert rows["bob"]["leave_group"] == "AG Haus"

    def test_the_status_is_not_tied_to_one_group(self):
        # bob holds roles in two groups; the leave is reported once for the
        # member, so it covers both.
        rows = {row["username"]: row for row in members_controller.member_rows()}

        assert {r["group"] for r in rows["bob"]["roles"]} == {"AG Haus", "AG Garten"}
        assert rows["bob"]["on_leave"] is True

    def test_members_without_a_leave_are_untouched(self):
        rows = {row["username"]: row for row in members_controller.member_rows()}

        assert rows["alice"]["on_leave"] is False
        # carol's leave is over
        assert rows["carol"]["on_leave"] is False

    def test_an_announced_end_is_shown(self, leaves):
        running = MemberLeave(
            username="bob",
            group_name="AG Haus",
            page_id=1,
            start_date=FEB,
            until_date=FAR_FUTURE,
        )
        with patch.object(MemberLeave, "open_rows", return_value=[running]):
            rows = {row["username"]: row for row in members_controller.member_rows()}

        assert rows["bob"]["leave_until"] == "2030-01-01"

    def test_role_holders_carry_the_leave(self, history):
        rows = [r for r in history if r.role == "delegate"]
        with patch.object(GroupRole, "for_role", return_value=rows):
            current, _ = members_controller.role_holders("delegate")

        assert current[0]["username"] == "bob"
        assert current[0]["on_leave"] is True


class TestMemberLeaveHistory:
    def test_reports_the_running_leave_with_its_dates(self, leaves):
        with patch.object(MemberLeave, "for_user", return_value=leaves[:1]):
            current, past = members_controller.member_leaves("bob")

        assert current["start"] == "2025-02-01"
        assert current["until"] is None
        # The page the marker stands on, so the dialog can name it.
        assert current["group"] == "AG Haus"
        assert past == []

    def test_past_leaves_keep_their_period(self, leaves):
        with patch.object(MemberLeave, "for_user", return_value=leaves[1:]):
            current, past = members_controller.member_leaves("carol")

        assert current is None
        assert past[0]["start"] == "2025-01-01"
        assert past[0]["until"] == "2025-03-01"
        assert past[0]["end"] == "2025-03-01"

    def test_members_without_a_leave_report_nothing(self):
        with patch.object(MemberLeave, "for_user", return_value=[]):
            assert members_controller.member_leaves("alice") == (None, [])


class TestMemberHistory:
    def test_splits_current_and_past_roles(self, history):
        with patch.object(GroupRole, "for_user", return_value=history[3:]):
            current, past = members_controller.member_history("carol")

        assert current == []
        assert past[0]["group"] == "AG Haus"
        assert past[0]["start"] == "2025-01-01"
        assert past[0]["end"] == "2025-03-01"

    def test_current_roles_have_no_end_date(self, history):
        with patch.object(GroupRole, "for_user", return_value=history[:1]):
            current, past = members_controller.member_history("alice")

        assert past == []
        assert current[0]["end"] is None
        assert current[0]["role"] == "coordination"

    def test_a_leave_keeps_the_group_that_recorded_it_a_current_role(self, history):
        # bob's role in AG Haus was closed when the wiki moved him into its
        # Karenz section; being on leave does not end the role.
        closed = GroupRole(
            username="bob",
            group_name="AG Haus",
            page_id=1,
            role="member",
            start_date=FEB,
            end_date=MAR,
        )
        running = MemberLeave(
            username="bob",
            group_name="AG Haus",
            page_id=1,
            start_date=MAR,
            until_date=FAR_FUTURE,
        )
        with (
            patch.object(GroupRole, "for_user", return_value=[closed]),
            patch.object(MemberLeave, "open_rows", return_value=[running]),
        ):
            current, past = members_controller.member_history("bob")

        assert past[0]["group"] == "AG Haus"
        assert [role["group"] for role in current] == ["AG Haus"]
        assert current[0]["end"] is None
        assert (
            current[0]["start"] == "2025-02-01"
        )  # original role start, not leave start

    def test_a_leave_group_without_prior_role_falls_back_to_member(self, history):
        # dave never held a role in AG Haus, but AG Haus records his leave.
        running = MemberLeave(
            username="dave",
            group_name="AG Haus",
            page_id=1,
            start_date=MAR,
            until_date=FAR_FUTURE,
        )
        with (
            patch.object(GroupRole, "for_user", return_value=[]),
            patch.object(MemberLeave, "open_rows", return_value=[running]),
        ):
            current, past = members_controller.member_history("dave")

        assert past == []
        assert current[0]["group"] == "AG Haus"
        assert current[0]["role"] == "member"
        assert current[0]["start"] == "2025-03-01"

    def test_a_current_role_in_the_leave_group_is_not_duplicated(self, history):
        # bob still holds his AG Haus role; the leave adds nothing.
        running = MemberLeave(
            username="bob",
            group_name="AG Haus",
            page_id=1,
            start_date=FEB,
            until_date=FAR_FUTURE,
        )
        with (
            patch.object(GroupRole, "for_user", return_value=history[1:3]),
            patch.object(MemberLeave, "open_rows", return_value=[running]),
        ):
            current, _ = members_controller.member_history("bob")

        assert [role["group"] for role in current].count("AG Haus") == 1


class TestRoleHolders:
    def test_lists_current_and_previous_holders(self, history):
        rows = [r for r in history if r.role == "coordination"]
        with patch.object(GroupRole, "for_role", return_value=rows):
            current, past = members_controller.role_holders("coordination", "AG Haus")

        assert [h["displayname"] for h in current] == ["Alice Anders"]
        assert [h["displayname"] for h in past] == ["Carol Curie"]
        assert past[0]["end"] == "2025-03-01"

    def test_unknown_users_fall_back_to_the_username(self, history):
        row = GroupRole(
            username="dave",
            group_name="AG Haus",
            page_id=1,
            role="member",
            start_date=JAN,
        )
        with patch.object(GroupRole, "for_role", return_value=[row]):
            current, _ = members_controller.role_holders("member")

        assert current[0]["displayname"] == "dave"


class TestMemberDetail:
    def test_the_dialog_shows_the_authentik_groups(self, users):
        users["alice"].authentik_groups = ["Mitglieder", "Vorstand"]
        request = Mock()
        request.headers = {}
        request.cookies = {}
        request.url.path = "/members/user/alice"

        with (
            patch.object(members_controller, "member_history", return_value=([], [])),
            patch.object(members_controller, "member_leaves", return_value=(None, [])),
            patch.object(members_controller, "floor_for_top", return_value=None),
        ):
            template = members_controller.member_detail.fn(request, "alice")

        assert template.context["authentik_groups"] == ["Mitglieder", "Vorstand"]

    def test_a_user_without_authentik_data_has_an_empty_list(self, users):
        request = Mock()
        request.headers = {}
        request.cookies = {}
        request.url.path = "/members/user/bob"

        with (
            patch.object(members_controller, "member_history", return_value=([], [])),
            patch.object(members_controller, "member_leaves", return_value=(None, [])),
            patch.object(members_controller, "floor_for_top", return_value=None),
        ):
            template = members_controller.member_detail.fn(request, "bob")

        assert template.context["authentik_groups"] == []


class TestMemberAvatar:
    """The profile photo shown in the member dialog."""

    @staticmethod
    def _image(fmt="PNG", mode="RGB", color="red", size=(4, 4), **save) -> bytes:
        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new(mode, size, color).save(buf, fmt, **save)
        return buf.getvalue()

    @staticmethod
    def _open(content):
        from io import BytesIO

        from PIL import Image

        image = Image.open(BytesIO(content))
        image.load()
        return image

    @pytest.fixture
    def avatar_dir(self, tmp_path):
        from app.services.config import AvatarConfig

        config = Mock(avatare=AvatarConfig())
        with (
            patch.object(settings, "avatar_folder", str(tmp_path)),
            patch.object(members_controller, "bot_config", config),
            patch.dict(members_controller._live_avatars, clear=True),
        ):
            yield tmp_path

    @pytest.fixture
    def known_user(self):
        with patch.object(
            members_controller.NCUserList,
            "get_user_by_uid",
            side_effect=lambda uid: NCUser(username=uid) if uid == "alice" else None,
        ):
            yield

    @pytest.fixture
    def nextcloud(self):
        with patch.object(
            members_controller.AvatarFetcher, "_fetch_from_nextcloud", return_value=None
        ) as fetch:
            yield fetch

    def _get(self, username):
        return members_controller.member_avatar.fn(Mock(), username=username)

    def test_serves_the_stored_photo_as_jpeg(self, avatar_dir, known_user, nextcloud):
        (avatar_dir / "alice.jpg").write_bytes(self._image("JPEG"))
        response = self._get("alice")
        assert response.status_code == 200
        assert response.media_type == "image/jpeg"
        assert self._open(response.body).format == "JPEG"
        nextcloud.assert_not_called()

    def test_unknown_users_are_not_resolved(self, avatar_dir, known_user):
        (avatar_dir / "mallory.jpg").write_bytes(self._image("JPEG"))
        assert self._get("mallory").status_code == 404

    def test_a_truncated_file_falls_back_to_nextcloud(
        self, avatar_dir, known_user, nextcloud
    ):
        whole = self._image("JPEG", size=(64, 64))
        (avatar_dir / "alice.jpg").write_bytes(whole[: len(whole) // 2])
        nextcloud.return_value = AvatarResult(
            content=self._image("PNG", size=(64, 64)), extra_names=[]
        )
        response = self._get("alice")
        nextcloud.assert_called_once_with("alice")
        assert response.status_code == 200
        assert self._open(response.body).size == (64, 64)

    def test_nextcloud_pngs_are_converted_to_jpeg(
        self, avatar_dir, known_user, nextcloud
    ):
        nextcloud.return_value = AvatarResult(
            content=self._image("PNG"), extra_names=[]
        )
        response = self._get("alice")
        assert response.media_type == "image/jpeg"
        assert self._open(response.body).format == "JPEG"

    def test_transparency_becomes_white_not_black(
        self, avatar_dir, known_user, nextcloud
    ):
        nextcloud.return_value = AvatarResult(
            content=self._image("PNG", mode="RGBA", color=(0, 0, 0, 0)),
            extra_names=[],
        )
        pixel = self._open(self._get("alice").body).getpixel((1, 1))
        assert min(pixel) > 240

    def test_photos_are_turned_upright(self, avatar_dir, known_user, nextcloud):
        from PIL import Image

        exif = Image.Exif()
        exif[0x0112] = 6  # rotated 90° clockwise
        (avatar_dir / "alice.jpg").write_bytes(
            self._image("JPEG", size=(40, 20), exif=exif.tobytes())
        )
        assert self._open(self._get("alice").body).size == (20, 40)

    def test_non_raster_content_is_refused(self, avatar_dir, known_user, nextcloud):
        nextcloud.return_value = AvatarResult(content=b"<svg></svg>", extra_names=[])
        assert self._get("alice").status_code == 404

    def test_no_photo_anywhere_is_a_404(self, avatar_dir, known_user, nextcloud):
        assert self._get("alice").status_code == 404

    def test_the_dialog_embeds_the_photo_as_data_uri(
        self, avatar_dir, known_user, nextcloud
    ):
        import base64

        (avatar_dir / "alice.jpg").write_bytes(self._image("JPEG"))
        uri = members_controller.avatar_data_uri("alice")
        assert uri.startswith("data:image/jpeg;base64,")
        decoded = base64.b64decode(uri.split(",", 1)[1])
        assert self._open(decoded).format == "JPEG"

    def test_no_photo_embeds_nothing(self, avatar_dir, known_user, nextcloud):
        assert members_controller.avatar_data_uri("alice") is None

    def test_live_fetches_are_cached(self, avatar_dir, known_user, nextcloud):
        nextcloud.return_value = AvatarResult(
            content=self._image("PNG"), extra_names=[]
        )
        first = members_controller.avatar_data_uri("alice")
        second = members_controller.avatar_data_uri("alice")
        assert first and first == second
        nextcloud.assert_called_once_with("alice")

    def test_a_missing_bot_config_falls_back_to_defaults(self, tmp_path, known_user):
        class Broken:
            @property
            def avatare(self):
                raise ValueError("config page not found")

        (tmp_path / "alice.jpg").write_bytes(self._image("JPEG"))
        with (
            patch.object(settings, "avatar_folder", str(tmp_path)),
            patch.object(members_controller, "bot_config", Broken()),
        ):
            assert self._get("alice").status_code == 200

    def test_a_live_placeholder_is_not_shown(self, avatar_dir, known_user, nextcloud):
        nextcloud.return_value = AvatarResult(
            content=self._image("PNG"), extra_names=[], is_placeholder=True
        )
        assert members_controller.avatar_data_uri("alice") is None
        assert self._get("alice").status_code == 404

    def test_a_stored_placeholder_is_not_shown(self, avatar_dir, known_user, nextcloud):
        (avatar_dir / "alice.jpg").write_bytes(self._image("JPEG"))
        (avatar_dir / "originals").mkdir()
        (avatar_dir / "originals" / "alice.placeholder").touch()
        assert members_controller.avatar_data_uri("alice") is None
        # the worker already knows there is nothing better: no live fetch
        nextcloud.assert_not_called()

    def test_the_list_gets_a_tiny_thumbnail(self, avatar_dir, known_user):
        (avatar_dir / "alice.jpg").write_bytes(self._image("JPEG", size=(200, 120)))
        uri = members_controller.avatar_thumb_uri("alice")
        import base64

        thumb = self._open(base64.b64decode(uri.split(",", 1)[1]))
        assert thumb.size == (48, 48)
        assert members_controller.avatar_thumb_uri("bob") is None

    def test_path_separators_never_leave_the_folder(self, avatar_dir):
        from app.services.config import AvatarConfig

        fetcher = members_controller.AvatarFetcher(AvatarConfig())
        (avatar_dir.parent / "secret.jpg").write_bytes(b"x")
        assert fetcher.stored_avatar("../secret") is None
        assert fetcher.stored_avatar("") is None


class TestAvatarFiles:
    def test_written_atomically_without_leftovers(self, tmp_path):
        from app.services.avatar_fetcher import write_atomically

        target = tmp_path / "alice.jpg"
        write_atomically(target, b"one")
        write_atomically(target, b"two")
        assert target.read_bytes() == b"two"
        assert [p.name for p in tmp_path.iterdir()] == ["alice.jpg"]


class TestAvatarPlaceholders:
    """Generated stand-ins (Nextcloud initials, authentik default) are no photo."""

    @staticmethod
    def _fetcher(tmp_path, sources=("nextcloud", "authentik")):
        from app.services.avatar_fetcher import AvatarFetcher
        from app.services.config import AvatarConfig

        return AvatarFetcher(
            AvatarConfig(avatar_folder=str(tmp_path), avatar_sources=list(sources))
        )

    def test_nextcloud_generated_avatar_is_flagged(self, tmp_path):
        fetcher = self._fetcher(tmp_path)
        response = Mock(
            content=b"png",
            headers={"Content-Type": "image/png", "X-NC-IsCustomAvatar": "0"},
        )
        with (
            patch.object(settings.nextcloud, "base_url", "https://nc.test"),
            patch("app.services.avatar_fetcher.requests.get", return_value=response),
        ):
            assert fetcher._fetch_from_nextcloud("alice").is_placeholder is True
            response.headers["X-NC-IsCustomAvatar"] = "1"
            assert fetcher._fetch_from_nextcloud("alice").is_placeholder is False

    def test_a_real_photo_in_a_later_source_beats_a_placeholder(self, tmp_path):
        fetcher = self._fetcher(tmp_path)
        placeholder = AvatarResult(b"initials", [], is_placeholder=True)
        photo = AvatarResult(b"photo", [])
        with (
            patch.object(fetcher, "_fetch_from_nextcloud", return_value=placeholder),
            patch.object(fetcher, "_fetch_from_authentik", return_value=photo),
        ):
            assert fetcher._fetch_raw_avatar("alice") is photo
        with (
            patch.object(fetcher, "_fetch_from_nextcloud", return_value=placeholder),
            patch.object(fetcher, "_fetch_from_authentik", return_value=None),
        ):
            assert fetcher._fetch_raw_avatar("alice") is placeholder

    def test_the_worker_marks_and_unmarks_placeholders(self, tmp_path):
        from io import BytesIO

        from PIL import Image

        def png(color):
            buf = BytesIO()
            Image.new("RGB", (8, 8), color).save(buf, "PNG")
            return buf.getvalue()

        fetcher = self._fetcher(tmp_path)
        user = NCUser(username="alice")
        placeholder = AvatarResult(png("grey"), [], is_placeholder=True)
        with patch.object(settings, "avatar_folder", str(tmp_path)):
            with patch.object(fetcher, "_fetch_raw_avatar", return_value=placeholder):
                fetcher.fetch_avatar(user)
            # still stored for other consumers of the folder, but flagged
            assert (tmp_path / "alice.jpg").exists()
            assert fetcher.is_placeholder("alice")
            assert fetcher.stored_avatar("alice") is None

            photo = AvatarResult(png("red"), [])
            with patch.object(fetcher, "_fetch_raw_avatar", return_value=photo):
                fetcher.fetch_avatar(user)
            assert not fetcher.is_placeholder("alice")
            assert fetcher.stored_avatar("alice") == tmp_path / "alice.jpg"
