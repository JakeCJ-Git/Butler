"""Ollama: embeddings on the processor (so the graphics memory stays free) and small forms filled by the chat model."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any


def parse_keep_alive(raw: str | int | None) -> str | int | None:
    """Normalize Ollama keep_alive value (e.g. '-1' -> -1, '0' -> 0, '30m' -> '30m')."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    text = str(raw).strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return text


class OllamaClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        timeout: int = 60,
        keep_alive: str | int | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.keep_alive = parse_keep_alive(keep_alive)

    def _apply_keep_alive(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.keep_alive is not None:
            payload["keep_alive"] = self.keep_alive
        return payload

    def embed(
        self,
        texts: list[str],
        model: str = "qwen3-embedding:0.6b",
        num_gpu: int = 0,
    ) -> list[list[float]]:
        """Call Ollama /api/embed strictly on CPU (num_gpu=0) to preserve GPU VRAM."""
        payload: dict[str, Any] = self._apply_keep_alive({
            "model": model,
            "input": texts,
            "options": {"num_gpu": num_gpu},
        })
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/embed",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw_text = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Ollama embed HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Cannot reach Ollama embed at {self.base_url}: {exc}") from exc

        obj = json.loads(raw_text)
        embeddings = obj.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(texts):
            raise RuntimeError(f"Unexpected embed response shape from {model}")
        return embeddings

    def fill(self, model: str, messages: list[dict[str, str]], form: dict[str, Any]) -> dict[str, Any]:
        """Have the model fill one form (a JSON schema)."""
        payload = {
            "model": model,
            "messages": messages,
            "format": form,
            "stream": False,
            "think": False,
            # the same context size as the live butler's, or the server would load the model a second time
            "options": {"num_ctx": 8192, "num_predict": 150, "temperature": 0.0, "repeat_penalty": 1.0,
                        "presence_penalty": 0.0},
            # never shorten how long the server keeps the live butler's model
            "keep_alive": -1 if self.keep_alive is None else self.keep_alive,
        }
        req = urllib.request.Request(
            f"{self.base_url}/api/chat",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                answer = json.loads(resp.read().decode("utf-8"))["message"]["content"]
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Ollama chat at {self.base_url} failed: {exc}") from exc
        filled = json.loads(answer)
        if not isinstance(filled, dict):
            raise ValueError("the model did not fill the form")
        return filled
