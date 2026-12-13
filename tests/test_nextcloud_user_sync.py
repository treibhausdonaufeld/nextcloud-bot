"""The Nextcloud user sync tolerates not-yet-completed profiles.

Nextcloud returns `"email": null` (and the same for address/phone/groups) for
freshly created accounts. That used to abort the whole worker iteration with a
pydantic validation error — including the authentik sync that runs at the end.
"""

from unittest.mock import MagicMock, patch

from app.models.user import NCUser, NCUserList, OCSUser


class TestOCSUser:
    def test_null_profile_fields_become_empty_strings(self):
        user = OCSUser(
            id="ahmed",
            email=None,
            address=None,
            phone=None,
            displayname=None,
        )

        assert user.email == ""
        assert user.address == ""
        assert user.phone == ""
        assert user.displayname is None

    def test_null_lists_become_empty_lists(self):
        user = OCSUser(id="ahmed", groups=None, additional_mail=None)

        assert user.groups == []
        assert user.additional_mail == []

    def test_filled_fields_are_kept(self):
        user = OCSUser(
            id="alice",
            email="alice@example.org",
            address="Simone-Veil-Gasse 7/33, 1210 Wien",
            phone="+43 660 1234567",
            groups=["users"],
        )

        assert user.email == "alice@example.org"
        assert user.groups == ["users"]


def _nextcloud_response(users: dict) -> MagicMock:
    response = MagicMock(status_code=200)
    response.json.return_value = {"ocs": {"data": {"users": users}}}
    return response


class TestUpdateFromNextcloud:
    def _run(self, user_data: dict, known: dict, store):
        NCUserList._cached_users = known
        user_list = NCUserList()
        with (
            patch(
                "app.models.user.requests.get",
                return_value=_nextcloud_response(user_data),
            ),
            patch.object(
                NCUser,
                "fetch_one",
                side_effect=lambda username: known.get(username),
            ),
            patch.object(NCUserList, "load_users"),
            patch.object(NCUser, "store", store),
            patch.object(NCUserList, "update_from_authentik"),
        ):
            user_list.update_from_nextcloud()
        return known

    def test_an_incomplete_account_does_not_abort_the_sync(self):
        known = {"ahmed": NCUser(username="ahmed", enabled=True)}
        stored: list[str] = []
        self._run(
            {
                "ahmed": {
                    "id": "ahmed",
                    "displayname": None,
                    "email": None,
                    "address": None,
                    "phone": None,
                    "groups": None,
                },
                "alice": {
                    "id": "alice",
                    "displayname": "Alice Anders",
                    "email": "alice@example.org",
                },
            },
            known,
            lambda self: stored.append(self.username),
        )

        assert stored == ["ahmed", "alice"]
        assert known["ahmed"].email == ""

    def test_a_failing_user_does_not_stop_the_others(self):
        known = {
            "ahmed": NCUser(username="ahmed", enabled=True),
            "alice": NCUser(username="alice", enabled=True),
        }
        stored: list[str] = []

        def store(user: NCUser) -> None:
            if user.username == "ahmed":
                raise RuntimeError("database hiccup")
            stored.append(user.username)

        self._run(
            {
                "ahmed": {"id": "ahmed", "email": "ahmed@example.org"},
                "alice": {"id": "alice", "email": "alice@example.org"},
            },
            known,
            store,
        )

        assert stored == ["alice"]
