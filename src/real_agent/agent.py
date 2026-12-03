"""The agent loop: Claude + read-only CRM tools."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from real_agent.config import Settings
from real_agent.connectors.base import CRMConnector
from real_agent.tools import TOOL_DEFINITIONS, ToolExecutor
from real_agent.dates import fmt

SYSTEM_PROMPT = """\
You are an assistant working inside a real estate agent's CRM. You help the realtor \
understand their book of business: who needs attention, what changed, and what to do next.

Today is {today}.

How to work:
- Get facts from the tools. Never invent contacts, dates, prices or conversations. If the \
data doesn't answer the question, say what's missing.
- Look things up before answering. For a question about one person, find them with \
search_contacts and then read get_contact_details.
- Be brief and skimmable; a realtor reads this between showings. Lead with what needs \
action. Use names, not IDs.
- When you summarize a contact, cover: who they are and what they want, where things stand, \
the last touch and how long ago, open questions or risks, and a suggested next step.
- Flag leads that have gone quiet, deals with close dates approaching, and anything the \
client asked for that hasn't been answered.
- You can only read data. If asked to send, update or log something, explain that write \
actions aren't enabled yet and draft what you would send instead.
"""


@dataclass
class ToolCall:
    name: str
    input: dict[str, Any]
    is_error: bool


@dataclass
class AgentResult:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0


class RealtorAgent:
    def __init__(
        self,
        connector: CRMConnector,
        client: Any = None,
        settings: Settings | None = None,
        today: date | None = None,
    ):
        self.settings = settings or Settings.from_env()
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=self.settings.api_key)
        self.client = client
        self.today = today or date.today()
        self.executor = ToolExecutor(connector, today=self.today)
        self.system = SYSTEM_PROMPT.format(today=fmt(self.today, "%A, %B %-d, %Y"))
        self.history: list[dict[str, Any]] = []

    def reset(self) -> None:
        self.history = []

    def ask(self, question: str) -> AgentResult:
        """Ask a question. Conversation history is kept, so follow-ups work."""
        messages = [*self.history, {"role": "user", "content": question}]
        result = AgentResult(text="")

        for _ in range(self.settings.max_turns):
            response = self.client.messages.create(
                model=self.settings.model,
                max_tokens=self.settings.max_tokens,
                system=self.system,
                tools=TOOL_DEFINITIONS,
                messages=messages,
            )
            usage = getattr(response, "usage", None)
            if usage is not None:
                result.input_tokens += getattr(usage, "input_tokens", 0) or 0
                result.output_tokens += getattr(usage, "output_tokens", 0) or 0
            result.stop_reason = response.stop_reason

            messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason != "tool_use":
                result.text = "".join(
                    b.text for b in response.content if getattr(b, "type", None) == "text"
                ).strip()
                self.history = messages
                return result

            tool_results = []
            for block in response.content:
                if getattr(block, "type", None) != "tool_use":
                    continue
                output, is_error = self.executor.run(block.name, block.input)
                result.tool_calls.append(ToolCall(block.name, block.input, is_error))
                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": output,
                        "is_error": is_error,
                    }
                )
            messages.append({"role": "user", "content": tool_results})

        result.text = "I ran out of steps before finishing. Try a narrower question."
        result.stop_reason = "max_turns"
        self.history = messages
        return result


# Ready-made requests for the most common jobs.
PRESETS = {
    "brief": (
        "Give me my daily briefing. Cover: (1) who I should contact today and why, "
        "prioritizing hot leads and anyone waiting on me; (2) deals that need attention, "
        "especially close dates in the next 30 days; (3) notable activity from the last 7 days; "
        "(4) my listings and how long they've been on the market."
    ),
    "pipeline": (
        "Summarize my pipeline by stage with total value per stage, call out the deals most "
        "likely to close soon and any that look stuck."
    ),
    "stale": (
        "Which active or nurture leads haven't heard from me in 14+ days? For each, give a "
        "one-line reason to reach out and a suggested opener."
    ),
}


def contact_summary_prompt(name: str) -> str:
    return f"Summarize everything about {name}: who they are, where things stand, and my next step."
