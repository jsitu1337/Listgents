"""Read-only tools the agent can call, and the executor that runs them against a connector.

Every tool is read-only by design. Write actions (logging a call, sending a
follow-up, updating a stage) will be added later behind an explicit
human-approval step.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any, Callable

from real_agent.connectors.base import CRMConnector

CONTACT_TYPES = ["buyer", "seller", "both", "past_client", "referral_partner"]
CONTACT_STAGES = ["new", "nurture", "active", "under_contract", "closed", "lost"]
LISTING_STATUSES = ["coming_soon", "active", "pending", "sold", "withdrawn"]
DEAL_STAGES = ["lead", "showing", "offer", "under_contract", "closed", "lost"]

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "search_contacts",
        "description": (
            "Find contacts in the realtor's CRM. All filters are optional and combine with AND. "
            "Use `query` to match a name, email, tag, neighborhood or note text. Use "
            "`not_contacted_in_days` to find leads that have gone quiet. Returns a compact list; "
            "call get_contact_details for the full picture on one person."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Free-text match, e.g. a name or 'Alameda'."},
                "type": {"type": "string", "enum": CONTACT_TYPES},
                "stage": {"type": "string", "enum": CONTACT_STAGES},
                "not_contacted_in_days": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Only contacts with no touch in at least this many days.",
                },
            },
        },
    },
    {
        "name": "get_contact_details",
        "description": (
            "Everything about one contact: profile, notes, their deals, and their most recent "
            "activities (calls, emails, texts, showings, notes), newest first."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "contact_id": {"type": "string"},
                "activity_limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 15},
            },
            "required": ["contact_id"],
        },
    },
    {
        "name": "list_recent_activity",
        "description": "Activity across all contacts in the last N days, newest first.",
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "minimum": 1, "maximum": 365, "default": 7},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 40},
            },
        },
    },
    {
        "name": "list_listings",
        "description": "The realtor's listings, optionally filtered by status.",
        "input_schema": {
            "type": "object",
            "properties": {"status": {"type": "string", "enum": LISTING_STATUSES}},
        },
    },
    {
        "name": "list_deals",
        "description": (
            "Deals in the pipeline with stage, value, expected close date and next step. "
            "Each deal includes the contact's name."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"stage": {"type": "string", "enum": DEAL_STAGES}},
        },
    },
]


class ToolExecutor:
    """Runs tool calls from the model against a CRM connector and returns JSON strings."""

    def __init__(self, connector: CRMConnector, today: date | None = None):
        self.connector = connector
        self.today = today or date.today()
        self._handlers: dict[str, Callable[..., Any]] = {
            "search_contacts": self._search_contacts,
            "get_contact_details": self._get_contact_details,
            "list_recent_activity": self._list_recent_activity,
            "list_listings": self._list_listings,
            "list_deals": self._list_deals,
        }

    def run(self, name: str, tool_input: dict[str, Any]) -> tuple[str, bool]:
        """Returns (json_result, is_error)."""
        handler = self._handlers.get(name)
        if handler is None:
            return json.dumps({"error": f"Unknown tool: {name}"}), True
        try:
            return json.dumps(handler(**(tool_input or {})), default=str), False
        except TypeError as e:
            return json.dumps({"error": f"Bad arguments for {name}: {e}"}), True
        except Exception as e:  # surface connector failures to the model rather than crash
            return json.dumps({"error": f"{type(e).__name__}: {e}"}), True

    # --- handlers -------------------------------------------------------

    def _days_since(self, d: date | None) -> int | None:
        return (self.today - d).days if d else None

    def _search_contacts(self, query=None, type=None, stage=None, not_contacted_in_days=None):
        cutoff = self.today - timedelta(days=not_contacted_in_days) if not_contacted_in_days else None
        contacts = self.connector.list_contacts(
            type=type, stage=stage, query=query, not_contacted_since=cutoff
        )
        return {
            "count": len(contacts),
            "contacts": [
                {
                    "id": c.id,
                    "name": c.name,
                    "type": c.type,
                    "stage": c.stage,
                    "areas": c.areas,
                    "last_contacted_on": c.last_contacted_on.isoformat() if c.last_contacted_on else None,
                    "days_since_contact": self._days_since(c.last_contacted_on),
                }
                for c in contacts
            ],
        }

    def _get_contact_details(self, contact_id, activity_limit=15):
        contact = self.connector.get_contact(contact_id)
        if contact is None:
            return {"error": f"No contact with id {contact_id}"}
        activities = self.connector.list_activities(contact_id=contact_id, limit=activity_limit)
        deals = self.connector.list_deals(contact_id=contact_id)
        return {
            "contact": {**contact.to_dict(), "days_since_contact": self._days_since(contact.last_contacted_on)},
            "deals": [d.to_dict() for d in deals],
            "recent_activities": [a.to_dict() for a in activities],
        }

    def _list_recent_activity(self, days=7, limit=40):
        since = self.today - timedelta(days=days)
        activities = self.connector.list_activities(since=since, limit=limit)
        names = {c.id: c.name for c in self.connector.list_contacts()}
        return {
            "since": since.isoformat(),
            "count": len(activities),
            "activities": [
                {**a.to_dict(), "contact_name": names.get(a.contact_id)} for a in activities
            ],
        }

    def _list_listings(self, status=None):
        listings = self.connector.list_listings(status=status)
        return {
            "count": len(listings),
            "listings": [
                {**l.to_dict(), "days_on_market": self._days_since(l.listed_on)}
                for l in listings
            ],
        }

    def _list_deals(self, stage=None):
        deals = self.connector.list_deals(stage=stage)
        names = {c.id: c.name for c in self.connector.list_contacts()}
        return {
            "count": len(deals),
            "total_value": sum(d.value or 0 for d in deals),
            "deals": [{**d.to_dict(), "contact_name": names.get(d.contact_id)} for d in deals],
        }
