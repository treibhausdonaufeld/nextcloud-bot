"""Rendering of the decision cards on /logbook."""

from unittest.mock import patch

from jinja2 import Environment, FileSystemLoader
from ravyn import Request

from app.controllers import logbook
from app.models import Decision


def _page(decision: Decision) -> str:
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/logbook",
            "query_string": b"",
            "headers": [],
        }
    )
    with (
        patch.object(logbook, "find_decisions", return_value=[decision]),
        patch.object(logbook.Group, "fetch", return_value=[]),
    ):
        context = logbook.logbook_context(request, "", "", "fulltext", 1, 20)
    env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
    return env.get_template("logbook.html").render(context)


def test_context_is_always_visible_between_date_and_text():
    html = _page(
        Decision(
            title="T",
            text="Beschlusstext",
            date="2026-01-02",
            context="3. **Kontext1**",
        )
    )
    assert "3. Kontext1" in html
    assert html.index("2026-01-02") < html.index("Kontext1")
    assert html.index("Kontext1") < html.index("Beschlusstext")
    # context alone leaves nothing to expand
    assert "decision-toggle" not in html


def test_long_text_and_objections_are_expandable():
    html = _page(
        Decision(
            title="T",
            text="Wort " * 200,
            date="2026-01-02",
            context="Kontext1",
            objections="Einwand1",
        )
    )
    details = html.index("<details>")
    assert html.index("Kontext1") < html.index("decision-preview")
    assert html.index("decision-preview") < html.index("decision-full") < details
    assert details < html.index("Einwand1")
