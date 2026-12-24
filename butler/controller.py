"""What a controller is given and what it hands back for one message."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ButlerConfig:
    model: str = "butler-text:4b"
    base_url: str = "http://127.0.0.1:11434"
    max_steps: int = 6
    keep_alive: str | int | None = None
    fallback_url: str = ""  # OpenAI compatible, used only while the local server does not answer
    fallback_key: str = field(default="", repr=False)
    fallback_model: str = ""


@dataclass
class RunTrace:
    mode: str
    goal: str
    status: str
    final_output: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    total_prompt_tokens: int = 0
    total_eval_tokens: int = 0
    total_latency_ms: float = 0.0
    sample: dict[str, Any] = field(default_factory=dict)  # the turn as the model saw it, for training
