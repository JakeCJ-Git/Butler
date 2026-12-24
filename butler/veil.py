"""The model never sees a real name: on the way to it every name is the title, on the way back it is what was written.

Names, nicknames and telephone numbers of the family stand in the people table only, and come out of it through the
profile tool. What the model has not read it cannot say: with the names in its forms it said them in 4 of 8 answers.

The two directions are those of Microsoft Presidio, whose operators can be reversed (Anonymizer and Deanonymizer
engine), here with one table instead of recognisers. https://data-privacy-stack.github.io/presidio/anonymizer/
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any


def _each(value: Any, change: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {key: _each(item, change) for key, item in value.items()}
    return [_each(item, change) for item in value] if isinstance(value, (list, tuple)) else value


def _choices(form: Any) -> list[str]:
    if isinstance(form, dict):
        own = [c for c in form.get("enum") or [] if isinstance(c, str)] if isinstance(form.get("enum"), list) else []
        return own + [c for item in form.values() for c in _choices(item)]
    return [c for item in form for c in _choices(item)] if isinstance(form, list) else []


class Veil:
    def __init__(self, names: dict[str, str] | None = None, said: str = "") -> None:
        """`names`: every name and nickname -> the title. `said`: the message, for the words to put back."""
        self.titles = sorted(set((names or {}).values()), key=len, reverse=True)
        self._names = {name.lower(): title for name, title in (names or {}).items()}
        latin = [n for n in names or {} if n.isascii()]
        words = lambda some: "|".join(map(re.escape, sorted(some, key=len, reverse=True))) or "(?!)"
        self._written = re.compile(words(n for n in names or {} if not n.isascii()))
        # Jan is also a month: 5 Jan and Jan 2026 are no person.
        self._typed = re.compile(rf"(?<![A-Za-z0-9])(?<!\d )(?:{words(latin)})(?![A-Za-z0-9])(?! ?\d)", re.IGNORECASE)
        self._title = re.compile(words(self.titles))  # the longest first: 少爷 is also the end of 二少爷
        self._said: dict[str, str] = {}
        for found in [*self._written.finditer(said), *self._typed.finditer(said)]:
            self._said.setdefault(self._names[found[0].lower()], found[0])

    def over(self, text: str) -> str:
        """For the person: a name in Latin letters may be any word there, and the model has none to say."""
        return self._written.sub(lambda m: self._names[m[0].lower()], text)

    def mostly_chinese(self, text: str) -> bool:
        """Whether the sentence is Chinese, names aside: beritahu 小芳 saya balik lambat is Malay. Counted by script, as
        language detectors begin; asked for the language, the model took 7 of 28 mixed sentences for the wrong one."""
        left = self._title.sub(" ", self._over_all(text)) if self.titles else text
        words = len(re.findall("[A-Za-z]{2,}", left))
        return 2 * len(re.findall("[\u4e00-\u9fff]", left)) >= max(1, words) or not words  # half in Chinese is Chinese

    def _over_all(self, text: str) -> str:
        return self._typed.sub(lambda m: self._names[m[0].lower()], self.over(text))

    def _request(self, request: dict[str, Any]) -> tuple[dict[str, Any], Callable[[str], str]]:
        hidden = {key: _each(request[key], self._over_all) for key in ("messages", "tools", "format") if request.get(key)}
        choices = [c for key in ("tools", "format") for c in _choices(request.get(key))]
        real = {self._over_all(choice): choice for choice in reversed(choices)}

        def back(text: str) -> str:
            if text in real:
                return real[text]
            return self._title.sub(lambda m: self._said.get(m[0], m[0]), text)

        return {**request, **hidden}, back

    @staticmethod
    def _answer(answer: Any, request: dict[str, Any], back: Callable[[str], str]) -> Any:
        message = answer.message
        for call in message.tool_calls or []:
            call.function.arguments = _each(call.function.arguments, back)
        if request.get("format") and message.content:
            try:
                message.content = json.dumps(_each(json.loads(message.content), back), ensure_ascii=False)
            except json.JSONDecodeError:  # cut off at the token limit
                pass
        return answer

    async def ask(self, client: Any, **request: Any) -> Any:
        if not self._names:
            return await client.chat(**request)
        hidden, back = self._request(request)
        return self._answer(await client.chat(**hidden), request, back)

    def ask_now(self, client: Any, **request: Any) -> Any:
        if not self._names:
            return client.chat(**request)
        hidden, back = self._request(request)
        return self._answer(client.chat(**hidden), request, back)
