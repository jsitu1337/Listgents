"""Structured output from Claude by forcing a single tool call."""

from __future__ import annotations

from typing import Any

from real_agent.config import Settings


def call_structured(
    client: Any,
    settings: Settings,
    *,
    system: str,
    user: str,
    tool: dict[str, Any],
    max_tokens: int = 2048,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Ask Claude to answer by calling `tool`; return the tool input and token usage."""
    response = client.messages.create(
        model=settings.model,
        max_tokens=max_tokens,
        system=system,
        tools=[tool],
        tool_choice={"type": "tool", "name": tool["name"]},
        messages=[{"role": "user", "content": user}],
    )
    usage = getattr(response, "usage", None)
    tokens = {
        "input": getattr(usage, "input_tokens", 0) or 0,
        "output": getattr(usage, "output_tokens", 0) or 0,
    }
    for block in response.content:
        if getattr(block, "type", None) == "tool_use" and block.name == tool["name"]:
            return dict(block.input), tokens
    raise RuntimeError(f"Model did not call {tool['name']}")
