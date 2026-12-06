"""Structured output from Claude through a single tool call."""

from __future__ import annotations

import logging
from typing import Any

from listgents.config import Settings

log = logging.getLogger(__name__)


def call_structured(
    client: Any,
    settings: Settings,
    *,
    system: str,
    user: str,
    tool: dict[str, Any],
    max_tokens: int = 2048,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Ask Claude to answer by calling `tool`; return the tool input and token usage.

    Claude Sonnet 5.5 (and the other 5.5 models) reject forced tool use (tool_choice "tool" or "any") with a
    400, so the tool is offered with tool_choice "auto" and the instructions say to answer only through it.
    If Claude still answers in plain text, it is asked once more.
    """
    name = tool["name"]
    system = (f"{system}\n\nAnswer only by calling the `{name}` tool, exactly once. "
              "Don't reply in plain text.")
    messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
    tokens = {"input": 0, "output": 0}
    for attempt in range(2):
        try:
            response = client.messages.create(
                model=settings.model,
                max_tokens=max_tokens,
                system=system,
                tools=[tool],
                tool_choice={"type": "auto"},
                messages=messages,
            )
        except Exception as e:  # keep Anthropic's own reason in the logs: the callers only show a generic note
            log.warning("Claude request for %s failed: %s", name, e)
            raise
        usage = getattr(response, "usage", None)
        tokens["input"] += getattr(usage, "input_tokens", 0) or 0
        tokens["output"] += getattr(usage, "output_tokens", 0) or 0
        for block in response.content:
            if getattr(block, "type", None) == "tool_use" and block.name == name:
                return dict(block.input), tokens
        if attempt == 0:
            messages += [{"role": "assistant", "content": response.content},
                         {"role": "user", "content": f"Please answer by calling the `{name}` tool."}]
    raise RuntimeError(f"Model did not call {name}")
