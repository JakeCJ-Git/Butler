"""The family's own data: full name, nicknames, telephone number, birthday, room and role, read only when somebody asks for them.

As with Agent Skills only the one line that says what is in here is always there; the rest is loaded when it is asked
for. https://platform.claude.com/docs/en/agents-and-tools/agent-skills/overview#how-skills-work
"""

from __future__ import annotations

from typing import Any

from .backend import LiveBackend

_ROLES = {"owner": "主人", "family": "家人", "security": "保安"}


def register_profiles(backend: LiveBackend) -> None:
    def handle(args: dict[str, Any]) -> dict[str, Any]:
        """{"person_ids": [...]} -> what is known of each; what is not known is left out."""
        people, found = backend.person_registry, []
        for person_id in args.get("person_ids") or []:
            if (person := people.find_person(person_id)) is None:
                continue
            phones = [jid.partition("@")[0] for jid in person.wa_jids if jid.endswith("@c.us")]  # @lid is no number
            found.append({
                "person_id": person.person_id,
                "全名": person.canonical_name,
                "小名": "、".join(person.global_aliases),
                "电话": "、".join(f"+{phone}" for phone in phones),
                "生日": "{}月{}日".format(*map(int, person.birthday.split("-"))) if person.birthday else "",
                "房间": person.default_room,
                "身份": _ROLES.get(person.role, ""),
            })
        return {"ok": bool(found), "people": found}

    backend.register("profile_ask", handle, mutates=False)
