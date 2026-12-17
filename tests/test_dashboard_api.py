"""Tests for the dashboard decisions/protocols API (bearer token protected)."""

import json
from datetime import date
from unittest.mock import Mock, patch

import pytest

from app.controllers import api as api_controller
from app.models.collective_page import CollectivePage
from app.models.decision import Decision
from app.models.group import Group
from app.models.protocol import Protocol
from app.services import external_api
from app.settings import settings

TOKEN = "s3cr3t-dashboard-token-with-enough-entropy"
TODAY = date(2026, 12, 17)


def request_with(headers: dict[str, str] | None = None) -> Mock:
    request = Mock()
    request.headers = {k.lower(): v for k, v in (headers or {}).items()}
    request.cookies = {}
    return request


def authorized() -> Mock:
    return request_with({"Authorization": f"Bearer {TOKEN}"})


def decision(id: int, date: str, **kwargs) -> Decision:
    fields = {"title": f"Decision {id}", "text": "Text", "page_id": None}
    fields.update(kwargs)
    item = Decision(date=date, **fields)
    item.id = id
    return item


@pytest.fixture
def decisions():
    return [
        decision(1, "2026-12-01", group_name="AG Struktur", page_id=100),
        # Same date as #1: the higher id comes first.
        decision(2, "2026-12-01", group_name="UG IT", page_id=12),
        decision(
            3,
            "2026-11-15 (Plenum)",
            group_name="AG Struktur",
            valid_until="2026-12-01",
            title="**Bold** title @alice",
            text="See mention://user/alice for *details*",
        ),
        decision(4, "15.12.2026", group_name="UG IT", valid_until="unbefristet"),
        decision(
            5,
            "",
            group_name="AG Struktur",
            external_link="javascript:alert(1)",
        ),
        decision(
            6,
            "2026-10-01",
            group_name="UG IT",
            external_link="https://example.com/decision",
        ),
    ]


@pytest.fixture
def protocols():
    return [
        Protocol(page_id=100, group_page_id=1, date="2026-12-10", time="18:00"),
        Protocol(page_id=101, group_page_id=2, date="2026-12-10"),
        Protocol(page_id=102, group_page_id=1, date="2026-12-24"),  # future
        Protocol(page_id=103, group_page_id=2, date="2026-11-01 Nachtrag"),
        Protocol(page_id=104, group_page_id=None, date=""),
    ]


@pytest.fixture(autouse=True)
def environment(decisions, protocols):
    groups = [Group(name="AG Struktur", page_id=1), Group(name="UG IT", page_id=2)]

    def fetch_decisions(limit=100, **filters):
        group = filters.get("group_name")
        return [d for d in decisions if not group or d.group_name == group]

    def count_decisions(**filters):
        return sum(1 for d in decisions if d.page_id == filters.get("page_id"))

    def page_for(page_id):
        if page_id == 104:
            return None
        return CollectivePage(page_id=page_id, title=f"Protokoll {page_id}")

    with (
        patch.object(settings, "dashboard_api_token", TOKEN),
        patch.object(settings, "public_url", "https://log.example.com/"),
        patch.object(external_api, "_today", return_value=TODAY),
        patch.object(external_api, "last_sync_time", return_value=None),
        patch.object(Decision, "fetch", side_effect=fetch_decisions),
        patch.object(Decision, "count", side_effect=count_decisions),
        patch.object(Protocol, "fetch", return_value=protocols),
        patch.object(Group, "all_cached", return_value=groups),
        patch.object(CollectivePage, "get_from_page_id_or_none", side_effect=page_for),
    ):
        yield


class TestAuthentication:
    @pytest.mark.parametrize(
        "handler", [api_controller.api_decisions, api_controller.api_protocols]
    )
    def test_missing_token_is_rejected(self, handler):
        response = handler.fn(request_with())

        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert response.headers["cache-control"] == "no-store"

    @pytest.mark.parametrize(
        "header",
        [f"Bearer {TOKEN}x", f"Basic {TOKEN}", TOKEN, "Bearer ", f"Bearer{TOKEN}"],
    )
    def test_wrong_token_is_rejected(self, header):
        response = api_controller.api_decisions.fn(
            request_with({"Authorization": header})
        )

        assert response.status_code == 401

    def test_token_in_query_string_is_not_accepted(self):
        # Only the header counts; a `token` query parameter is not even a
        # parameter of the handler.
        with pytest.raises(TypeError):
            api_controller.api_decisions.fn(request_with(), token=TOKEN)

    def test_unconfigured_token_disables_the_endpoints(self):
        with patch.object(settings, "dashboard_api_token", ""):
            response = api_controller.api_protocols.fn(
                request_with({"Authorization": "Bearer "})
            )

        assert response.status_code == 503

    def test_scheme_is_case_insensitive(self):
        response = api_controller.api_decisions.fn(
            request_with({"Authorization": f"bearer {TOKEN}"})
        )

        assert response.status_code == 200


class TestDecisions:
    def test_ordered_by_decision_date_then_id(self):
        payload = external_api.decisions_payload(limit=50)

        assert [d["id"] for d in payload["decisions"]] == [4, 2, 1, 3, 6, 5]

    def test_dates_are_normalised(self):
        by_id = {d["id"]: d for d in external_api.decisions_payload(50)["decisions"]}

        assert by_id[3]["date"] == "2026-11-15"
        assert by_id[4]["date"] == "2026-12-15"
        assert by_id[5]["date"] is None

    def test_limit_is_applied_after_sorting(self):
        payload = external_api.decisions_payload(limit=2)

        assert [d["id"] for d in payload["decisions"]] == [4, 2]

    def test_group_filter_is_exact(self):
        payload = external_api.decisions_payload(limit=50, group="UG IT")

        assert {d["group_name"] for d in payload["decisions"]} == {"UG IT"}
        assert external_api.decisions_payload(50, group="ug it")["decisions"] == []

    def test_active_only_drops_expired_decisions(self):
        ids = [
            d["id"]
            for d in external_api.decisions_payload(50, active_only=True)["decisions"]
        ]

        assert 3 not in ids
        # Unparseable validity ("unbefristet") counts as still valid.
        assert 4 in ids

    def test_text_is_plain(self):
        by_id = {d["id"]: d for d in external_api.decisions_payload(50)["decisions"]}

        assert "**" not in by_id[3]["title"]
        assert "mention://" not in by_id[3]["text"]
        assert "*" not in by_id[3]["text"]

    def test_long_text_is_truncated(self, decisions):
        decisions[0].text = "wort " * 200
        by_id = {d["id"]: d for d in external_api.decisions_payload(50)["decisions"]}

        assert len(by_id[1]["text"]) <= external_api.PREVIEW_MAX_CHARS + 1
        assert by_id[1]["text"].endswith("…")

    def test_links(self):
        by_id = {d["id"]: d for d in external_api.decisions_payload(50)["decisions"]}

        assert by_id[1]["url"] == "https://log.example.com/protocols/100/view"
        assert by_id[6]["url"] == "https://example.com/decision"
        # Non-https external links are never passed through.
        assert by_id[5]["url"] == "https://log.example.com/logbook"

    def test_relative_links_without_public_url(self):
        with patch.object(settings, "public_url", ""):
            by_id = {
                d["id"]: d for d in external_api.decisions_payload(50)["decisions"]
            }

        assert by_id[1]["url"] == "/protocols/100/view"

    def test_handler_returns_payload(self):
        response = api_controller.api_decisions.fn(authorized(), limit="3")
        payload = json.loads(response.body)

        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert len(payload["decisions"]) == 3
        assert "source_synced_at" in payload
        external_api.DecisionsResponse.model_validate(payload)

    @pytest.mark.parametrize("limit", ["0", "51", "abc", "-1"])
    def test_handler_rejects_invalid_limit(self, limit):
        response = api_controller.api_decisions.fn(authorized(), limit=limit)

        assert response.status_code == 400

    def test_handler_rejects_invalid_flag(self):
        response = api_controller.api_decisions.fn(authorized(), active_only="maybe")

        assert response.status_code == 400

    def test_handler_parses_flag(self):
        response = api_controller.api_decisions.fn(
            authorized(), limit="50", active_only="true"
        )

        assert 3 not in [d["id"] for d in json.loads(response.body)["decisions"]]


class TestProtocols:
    def test_newest_meeting_first_with_page_id_tie_breaker(self):
        payload = external_api.protocols_payload(limit=50)

        assert [p["page_id"] for p in payload["protocols"]] == [101, 100, 103, 104]

    def test_future_protocols_are_excluded_by_default(self):
        ids = [p["page_id"] for p in external_api.protocols_payload(50)["protocols"]]

        assert 102 not in ids

    def test_future_rule_also_applies_with_group_filter(self):
        payload = external_api.protocols_payload(limit=50, group="AG Struktur")

        assert [p["page_id"] for p in payload["protocols"]] == [100]

    def test_include_future(self):
        payload = external_api.protocols_payload(limit=50, include_future=True)

        assert payload["protocols"][0]["page_id"] == 102

    def test_fields(self):
        first = {
            p["page_id"]: p for p in external_api.protocols_payload(50)["protocols"]
        }[100]

        assert first["title"] == "Protokoll 100"
        assert first["group"] == "AG Struktur"
        assert first["date"] == "2026-12-10"
        assert first["time"] == "18:00"
        assert first["decision_count"] == 1
        assert first["url"] == "https://log.example.com/protocols/100/view"

    def test_protocol_without_page_falls_back_to_date(self):
        by_id = {
            p["page_id"]: p for p in external_api.protocols_payload(50)["protocols"]
        }

        assert by_id[104]["title"] == ""
        assert by_id[104]["collectives_url"] is None
        assert by_id[104]["group"] == ""

    def test_handler(self):
        response = api_controller.api_protocols.fn(
            authorized(), limit="1", group="UG IT"
        )
        payload = json.loads(response.body)

        assert response.status_code == 200
        assert [p["page_id"] for p in payload["protocols"]] == [101]
        external_api.ProtocolsResponse.model_validate(payload)


class TestHelpers:
    @pytest.mark.parametrize(
        "value, expected",
        [
            ("2026-02-03", date(2026, 2, 3)),
            ("2026-02-03 18:00", date(2026, 2, 3)),
            ("3.2.2026", date(2026, 2, 3)),
            ("03.02.2026 abends", date(2026, 2, 3)),
            ("2026-02-30", None),
            ("unbefristet", None),
            ("", None),
            (None, None),
        ],
    )
    def test_parse_loose_date(self, value, expected):
        assert external_api.parse_loose_date(value) == expected

    @pytest.mark.parametrize(
        "value, expected", [(None, 5), ("", 5), (0, 1), (100, 50), ("x", 5), (7, 7)]
    )
    def test_clamp_limit(self, value, expected):
        assert external_api.clamp_limit(value) == expected
