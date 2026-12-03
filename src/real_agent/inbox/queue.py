"""The approval queue and the outbound sender.

Every processed inquiry is recorded here, whether it was auto-sent, is
waiting for approval, or needed no reply, so there is one audit trail.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

DEFAULT_QUEUE_PATH = Path(".real_agent") / "queue.json"


class Sender(Protocol):
    def send(self, *, channel: str, to: str, body: str, subject: str | None = None) -> str:
        """Send a message; return a provider message id."""


class DryRunSender:
    """Records messages instead of sending them. Swap for Twilio / Gmail senders later."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send(self, *, channel, to, body, subject=None):
        msg_id = f"dryrun_{len(self.sent) + 1}"
        self.sent.append({"id": msg_id, "channel": channel, "to": to, "subject": subject, "body": body})
        return msg_id


class ApprovalQueue:
    def __init__(self, path: str | Path = DEFAULT_QUEUE_PATH):
        self.path = Path(path)
        self.items: dict[str, dict[str, Any]] = {}
        if self.path.exists():
            self.items = json.loads(self.path.read_text(encoding="utf-8"))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.items, indent=2, default=str), encoding="utf-8")

    def record(self, item_id: str, item: dict[str, Any]) -> None:
        item.setdefault("history", []).append({"at": datetime.now().isoformat(), "status": item["status"]})
        self.items[item_id] = item
        self.save()

    def pending(self) -> list[dict[str, Any]]:
        order = {"high": 0, "medium": 1, "low": 2}
        items = [i for i in self.items.values() if i["status"] == "pending"]
        return sorted(items, key=lambda i: (order.get(i["triage"]["urgency"], 3), i["inquiry"]["received_at"]))

    def get(self, item_id: str) -> dict[str, Any]:
        if item_id not in self.items:
            raise KeyError(f"No queue item {item_id}")
        return self.items[item_id]

    def approve(self, item_id: str, sender: Sender, edited_body: str | None = None) -> dict[str, Any]:
        item = self.get(item_id)
        if item["status"] != "pending":
            raise ValueError(f"{item_id} is {item['status']}, not pending")
        draft = item["draft"]
        if edited_body:
            draft["body"] = edited_body
            draft["edited"] = True
        item["message_id"] = sender.send(
            channel=draft["channel"], to=draft["to"], body=draft["body"], subject=draft.get("subject")
        )
        item["status"] = "sent"
        self.record(item_id, item)
        return item

    def reject(self, item_id: str) -> dict[str, Any]:
        item = self.get(item_id)
        item["status"] = "rejected"
        self.record(item_id, item)
        return item
