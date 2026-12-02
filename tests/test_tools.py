import json
from datetime import date

import pytest

from real_agent.connectors import JsonCRMConnector
from real_agent.tools import TOOL_DEFINITIONS, ToolExecutor

TODAY = date(2026, 12, 1)


@pytest.fixture
def executor():
    return ToolExecutor(JsonCRMConnector(), today=TODAY)


def run(executor, name, **kwargs):
    out, is_error = executor.run(name, kwargs)
    return json.loads(out), is_error


def test_every_defined_tool_has_a_handler(executor):
    for tool in TOOL_DEFINITIONS:
        result, is_error = run(executor, tool["name"]) if tool["name"] != "get_contact_details" else run(executor, tool["name"], contact_id="c1")
        assert not is_error, (tool["name"], result)


def test_search_by_name_and_area(executor):
    result, _ = run(executor, "search_contacts", query="maria")
    assert [c["name"] for c in result["contacts"]] == ["Maria Gonzalez"]

    result, _ = run(executor, "search_contacts", query="San Leandro")
    assert {c["id"] for c in result["contacts"]} == {"c1", "c5", "c8"}


def test_stale_leads_include_never_contacted(executor):
    result, _ = run(executor, "search_contacts", not_contacted_in_days=14)
    ids = {c["id"] for c in result["contacts"]}
    assert "c5" in ids  # new lead with no reply yet
    assert "c3" in ids and "c7" in ids and "c8" in ids
    assert "c1" not in ids and "c4" not in ids


def test_contact_details_bundle(executor):
    result, _ = run(executor, "get_contact_details", contact_id="c4")
    assert result["contact"]["name"] == "Linda Park"
    assert result["contact"]["days_since_contact"] == 2
    assert {d["id"] for d in result["deals"]} == {"d2", "d3"}
    dates = [a["occurred_on"] for a in result["recent_activities"]]
    assert dates == sorted(dates, reverse=True)


def test_unknown_contact_and_tool(executor):
    result, _ = run(executor, "get_contact_details", contact_id="nope")
    assert "error" in result
    _, is_error = run(executor, "delete_everything")
    assert is_error


def test_bad_arguments_are_reported_not_raised(executor):
    _, is_error = run(executor, "list_listings", colour="red")
    assert is_error


def test_recent_activity_window(executor):
    result, _ = run(executor, "list_recent_activity", days=7)
    assert all(a["occurred_on"] >= "2026-11-24" for a in result["activities"])
    assert all(a["contact_name"] for a in result["activities"])


def test_deals_totals(executor):
    result, _ = run(executor, "list_deals", stage="under_contract")
    assert result["count"] == 1
    assert result["total_value"] == 1525000
    assert result["deals"][0]["contact_name"] == "Linda Park"
