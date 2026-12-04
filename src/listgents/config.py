from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_MODEL = "claude-sonnet-5-5"


@dataclass
class Settings:
    api_key: str | None = None
    model: str = DEFAULT_MODEL
    max_tokens: int = 4096
    max_turns: int = 12  # model round-trips per question, guards against runaway loops

    @classmethod
    def from_env(cls) -> "Settings":
        try:
            from dotenv import load_dotenv

            load_dotenv()
        except ImportError:
            pass
        return cls(
            api_key=os.environ.get("ANTHROPIC_API_KEY"),
            model=os.environ.get("LISTGENTS_MODEL") or os.environ.get("REAL_AGENT_MODEL", DEFAULT_MODEL),
            max_tokens=int(os.environ.get("LISTGENTS_MAX_TOKENS") or os.environ.get("REAL_AGENT_MAX_TOKENS", 4096)),
            max_turns=int(os.environ.get("LISTGENTS_MAX_TURNS") or os.environ.get("REAL_AGENT_MAX_TURNS", 12)),
        )
