"""Users are enriched from authentik and loaded from its configured groups."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from app.models.user import NCUser, NCUserList
from app.settings import settings

AUTHENTIK_URL = "https://auth.example.org"


@pytest.fixture
def users():
    return {
        "alice": NCUser(
            username="alice",
            displayname="Alice Anders",
            email="alice@example.org",
            enabled=True,
        ),
        "bob": NCUser(
            username="bob",
            displayname="Bob Berger",
            address="Simone-Veil-Gasse 7/33, 1210 Wien",
            top="33",
            enabled=True,
        ),
    }


@pytest.fixture
def user_list(users):
    NCUserList._cached_users = users
    return NCUserList()


@contextmanager
def configured(sync_groups=("Mitglieder", "Minderjährige")):
    """Patch the bot config and the authentik connection."""
    config = MagicMock()
    config.organisation.authentik_user_sync_groups = list(sync_groups)
    config.organisation.authentik_group_membership_required = []
    with (
        patch("app.models.user.bot_config", config),
        patch.object(settings.auth, "authentik_base_url", AUTHENTIK_URL),
        patch.object(settings.auth, "authentik_token", "token"),
    ):
        yield config


def _response(results):
    response = MagicMock()
    response.json.return_value = {"results": results, "pagination": {"next": 0}}
    response.raise_for_status.return_value = None
    return response


def _sync(user_list, results):
    """Run the authentik sync with a fake API and the connection configured.

    The settings are patched here rather than relying on the ambient
    environment: a deployment repository's `.env` may offer an authentik
    connection locally while CI has none, which would make the sync return
    early.
    """
    with (
        patch.object(settings.auth, "authentik_base_url", AUTHENTIK_URL),
        patch.object(settings.auth, "authentik_token", "token"),
        patch("app.models.user.requests.get", return_value=_response(results)),
        patch.object(NCUser, "store") as store,
    ):
        user_list.update_from_authentik()
    return store


class TestAddressFallback:
    def test_missing_address_is_filled_from_authentik(self, user_list, users):
        _sync(
            user_list,
            [
                {
                    "uuid": "alice",
                    "username": "alice.anders",
                    "attributes": {"address": "Donaufelder Straße 12/5, 1210 Wien"},
                }
            ],
        )

        assert users["alice"].address == "Donaufelder Straße 12/5, 1210 Wien"
        assert users["alice"].top == "5"

    def test_existing_address_is_kept(self, user_list, users):
        _sync(
            user_list,
            [
                {
                    "uuid": "bob",
                    "username": "bob.berger",
                    "attributes": {"address": "Andere Straße 1/7"},
                }
            ],
        )

        assert users["bob"].address == "Simone-Veil-Gasse 7/33, 1210 Wien"
        assert users["bob"].top == "33"

    def test_missing_or_foreign_attributes_do_not_touch_the_address(
        self, user_list, users
    ):
        _sync(
            user_list,
            [
                {"uuid": "alice", "username": "alice.anders"},
                {"uuid": "bob", "username": "bob.berger", "attributes": []},
            ],
        )

        assert users["alice"].address == ""
        assert users["alice"].top == ""
        assert users["bob"].address == "Simone-Veil-Gasse 7/33, 1210 Wien"

    def test_whitespace_only_address_counts_as_empty(self, user_list, users):
        users["alice"].address = "   "
        _sync(
            user_list,
            [
                {
                    "uuid": "alice",
                    "username": "alice.anders",
                    "attributes": {"address": "Neue Gasse 3/9"},
                }
            ],
        )

        assert users["alice"].address == "Neue Gasse 3/9"
        assert users["alice"].top == "9"


class TestDisplayName:
    def test_name_from_authentik_replaces_the_nextcloud_name(self, user_list, users):
        store = _sync(
            user_list,
            [{"uuid": "alice", "username": "alice.anders", "name": "Alice Ahorn"}],
        )

        assert users["alice"].displayname == "Alice Ahorn"
        assert store.call_count == 1

    def test_renamed_authentik_only_user_is_updated(self, user_list, users):
        users["carol"] = NCUser(
            username="carol",
            displayname="Carol Curie",
            authentik_username="carol.curie",
            authentik_groups=["Minderjährige"],
            enabled=True,
        )
        _sync(
            user_list,
            [
                {
                    "uuid": "carol",
                    "username": "carol.curie",
                    "name": "Carol Meitner",
                    "groups_obj": [{"name": "Minderjährige"}],
                }
            ],
        )

        assert users["carol"].displayname == "Carol Meitner"

    def test_missing_or_blank_name_keeps_the_stored_one(self, user_list, users):
        users["alice"].authentik_username = "alice.anders"
        users["bob"].authentik_username = "bob.berger"
        store = _sync(
            user_list,
            [
                {"uuid": "alice", "username": "alice.anders"},
                {"uuid": "bob", "username": "bob.berger", "name": "  "},
            ],
        )

        assert users["alice"].displayname == "Alice Anders"
        assert users["bob"].displayname == "Bob Berger"
        assert store.call_count == 0

    def test_unchanged_name_is_not_written(self, user_list, users):
        users["alice"].authentik_username = "alice.anders"
        store = _sync(
            user_list,
            [{"uuid": "alice", "username": "alice.anders", "name": "Alice Anders"}],
        )

        assert store.call_count == 0


class TestLoadUsersFromAuthentikGroups:
    def test_user_in_a_sync_group_is_loaded(self, user_list, users):
        _sync(
            user_list,
            [
                {
                    "uuid": "carol",
                    "username": "carol.curie",
                    "name": "Carol Curie",
                    "email": "carol@example.org",
                    "is_active": True,
                    "groups_obj": [{"name": "Mitglieder"}],
                    "attributes": {"address": "Brigittenauer Lände 4/12, 1200 Wien"},
                }
            ],
        )

        carol = users["carol"]
        assert carol.displayname == "Carol Curie"
        assert carol.email == "carol@example.org"
        assert carol.authentik_username == "carol.curie"
        assert carol.authentik_groups == ["Mitglieder"]
        assert carol.address == "Brigittenauer Lände 4/12, 1200 Wien"
        assert carol.top == "12"
        assert carol.enabled is True
        assert NCUserList._cached_users["carol"] is carol

    def test_minors_group_is_loaded_by_default(self, user_list, users):
        with configured():
            _sync(
                user_list,
                [
                    {
                        "uuid": "dave",
                        "username": "dave.dee",
                        "groups_obj": [{"name": "Minderjährige"}],
                    }
                ],
            )

        assert "dave" in users

    def test_user_outside_the_sync_groups_is_not_loaded(self, user_list, users):
        _sync(
            user_list,
            [
                {
                    "uuid": "dave",
                    "username": "dave.dee",
                    "groups_obj": [{"name": "Interessierte"}],
                }
            ],
        )

        assert "dave" not in users

    def test_sync_groups_are_configurable(self, user_list, users):
        with configured(sync_groups=("Minderjährige",)):
            _sync(
                user_list,
                [
                    {
                        "uuid": "dave",
                        "username": "dave.dee",
                        "groups_obj": [{"name": "Minderjährige"}],
                    },
                    {
                        "uuid": "erin",
                        "username": "erin.ernst",
                        "groups_obj": [{"name": "Mitglieder"}],
                    },
                ],
            )

        assert "dave" in users
        assert "erin" not in users

    def test_empty_sync_groups_load_nobody(self, user_list, users):
        with configured(sync_groups=()):
            _sync(
                user_list,
                [
                    {
                        "uuid": "dave",
                        "username": "dave.dee",
                        "groups_obj": [{"name": "Mitglieder"}],
                    }
                ],
            )

        assert "dave" not in users

    def test_inactive_users_are_not_loaded(self, user_list, users):
        _sync(
            user_list,
            [
                {
                    "uuid": "dave",
                    "username": "dave.dee",
                    "is_active": False,
                    "groups_obj": [{"name": "Mitglieder"}],
                }
            ],
        )

        assert "dave" not in users

    def test_known_users_are_not_duplicated(self, user_list, users):
        store = _sync(
            user_list,
            [
                {
                    "uuid": "alice",
                    "username": "alice.anders",
                    "groups_obj": [{"name": "Mitglieder"}],
                }
            ],
        )

        assert list(users) == ["alice", "bob"]
        # only the existing row is written, no second one is created
        assert store.call_count == 1


class TestNextcloudKeepsAuthentikName:
    def _nextcloud_sync(self, user_list, users, authentik=True):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "ocs": {
                "data": {
                    "users": {
                        "alice": {"id": "alice", "displayname": "alice (NC)"},
                        "bob": {"id": "bob", "displayname": "Bob (NC)"},
                    }
                }
            }
        }
        users["alice"].authentik_username = "alice.anders"
        with (
            patch.object(
                settings.auth,
                "authentik_base_url",
                AUTHENTIK_URL if authentik else None,
            ),
            patch.object(settings.auth, "authentik_token", "token"),
            patch("app.models.user.requests.get", return_value=response),
            patch.object(
                NCUser, "fetch_one", side_effect=lambda username: users.get(username)
            ),
            patch.object(NCUser, "fetch", return_value=list(users.values())),
            patch.object(NCUser, "store"),
            patch.object(NCUserList, "update_from_authentik"),
            patch.object(NCUserList, "authentik_sync_groups", return_value=[]),
        ):
            user_list.update_from_nextcloud()

    def test_name_set_by_authentik_is_kept(self, user_list, users):
        self._nextcloud_sync(user_list, users)

        assert users["alice"].displayname == "Alice Anders"
        # bob has no authentik account yet, so Nextcloud's name is used
        assert users["bob"].displayname == "Bob (NC)"

    def test_nextcloud_name_is_used_without_authentik(self, user_list, users):
        self._nextcloud_sync(user_list, users, authentik=False)

        assert users["alice"].displayname == "alice (NC)"


class TestNextcloudDisable:
    def test_users_loaded_from_authentik_are_not_disabled(self, user_list, users):
        users["carol"] = NCUser(
            username="carol", enabled=True, authentik_groups=["Minderjährige"]
        )
        users["dave"] = NCUser(
            username="dave", enabled=True, authentik_groups=["Interessierte"]
        )

        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {
            "ocs": {"data": {"users": {"alice": {"id": "alice"}}}}
        }

        with configured():
            with (
                patch("app.models.user.requests.get", return_value=response),
                patch.object(
                    NCUser,
                    "fetch_one",
                    side_effect=lambda username: users.get(username),
                ),
                patch.object(NCUser, "fetch", return_value=list(users.values())),
                patch.object(NCUser, "store"),
                patch.object(NCUserList, "update_from_authentik"),
            ):
                user_list.update_from_nextcloud()

        # carol only exists in a configured authentik group, dave in none
        assert users["carol"].enabled is True
        assert users["dave"].enabled is False
