"""Devices that switch by themselves at a set time, kept and carried out by Home Assistant.

What is asked for becomes an automation there, so it also runs while the butler is off. When it ends is a condition
inside the automation; the butler only clears it away afterwards. The table here says who asked for which one: the
butler never touches an automation that is not in it.
https://www.home-assistant.io/docs/automation/trigger/#time-trigger
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .backend import LiveBackend
from .ha_client import HAClient, HAError
from .home_devices import HomeDeviceService, can_access_device, resolve_caller_person
from .time_reader import Schedule, say_schedule

logger = logging.getLogger(__name__)

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_MONTHS = {"monthly": 1, "yearly": 12}
_NO_ANSWER = "暂时连不上家里的智能家居系统，请稍后再试。"


class ScheduleStore:
    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._lock, self._conn:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS schedules (id TEXT PRIMARY KEY, person_id TEXT NOT NULL, what TEXT NOT NULL,"
                " targets TEXT NOT NULL, first TEXT NOT NULL, repeat TEXT, last TEXT, no_right INTEGER NOT NULL DEFAULT 0)"
            )

    def save(self, row: dict[str, Any]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO schedules (id, person_id, what, targets, first, repeat, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (row["id"], row["person_id"], row["what"], json.dumps(row["targets"]), row["first"], json.dumps(row["repeat"]), row["last"]),
            )

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM schedules ORDER BY rowid").fetchall()
        return [{**dict(r), "targets": json.loads(r["targets"]), "repeat": json.loads(r["repeat"])} for r in rows]

    def mark_no_right(self, schedule_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE schedules SET no_right = 1 WHERE id = ?", (schedule_id,))

    def remove(self, schedule_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def schedule_of(row: dict[str, Any]) -> Schedule:
    last = datetime.fromisoformat(row["last"]) if row["last"] else None
    return Schedule(datetime.fromisoformat(row["first"]), row["repeat"], last)


def as_automation(row: dict[str, Any], alias: str) -> dict[str, Any]:
    """The same as one would click together in Home Assistant's own editor."""
    when = schedule_of(row)
    actions: list[dict[str, Any]] = []
    for target in row["targets"]:
        same = next((a for a in actions if (a["action"], a.get("data", {})) == (target["service"], target.get("data") or {})), None)
        if same:
            same["target"]["entity_id"].append(target["entity_id"])
            continue
        actions.append({
            "action": target["service"],
            "target": {"entity_id": [target["entity_id"]]},
            **({"data": target["data"]} if target.get("data") else {}),
            "continue_on_error": True,  # one lamp without power must not keep the others on
        })
    return {
        "alias": alias,
        "description": "管家建的。要改或取消，跟管家说。",
        "triggers": [{"trigger": "time", "at": f"{when.first:%H:%M:%S}"}],
        "conditions": _on_which_days(when),
        "actions": actions,
        "mode": "single",
    }


def _on_which_days(when: Schedule) -> list[dict[str, Any]]:
    first, repeat = when.first.date(), when.repeat
    today = "now().date().isoformat()"
    if repeat is None:
        return [_template(f"{today} == '{first}'")]
    conditions: list[dict[str, Any]] = []
    interval = repeat["interval"]
    if repeat["freq"] in _MONTHS:
        months = interval * _MONTHS[repeat["freq"]]
        end_of_month = "((now().replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)).day"
        conditions.append(_template(
            f"now().day == [{first.day}, {end_of_month}] | min"
            f" and (now().year * 12 + now().month - {first.year * 12 + first.month}) % {months} == 0"
        ))
    elif repeat["freq"] == "weekly" and interval == 1:
        conditions.append({"condition": "time", "weekday": [_WEEKDAYS[d] for d in repeat.get("days") or [first.weekday()]]})
    elif (days := interval * (7 if repeat["freq"] == "weekly" else 1)) > 1:
        conditions.append(_template(f"(now().date() - strptime('{first}', '%Y-%m-%d').date()).days % {days} == 0"))
    conditions.append(_template(f"{today} >= '{first}'"))
    if when.last:
        conditions.append(_template(f"{today} <= '{when.last.date()}'"))
    return conditions


def _template(expression: str) -> dict[str, Any]:
    return {"condition": "template", "value_template": f"{{{{ {expression} }}}}"}


class ScheduleService:
    def __init__(
        self,
        *,
        store: ScheduleStore,
        backend: LiveBackend,
        home: HomeDeviceService,
        ha_client: HAClient,
        now_fn: Callable[[], datetime] = datetime.now,
        confirm_timeout_seconds: float = 8.0,
    ) -> None:
        self.store = store
        self.backend = backend
        self.home = home
        self.ha_client = ha_client
        self.now_fn = now_fn
        self.confirm_timeout_seconds = confirm_timeout_seconds

    def check(self, targets: list[dict[str, Any]]) -> dict[str, Any]:
        """Whether this person may have this done, before it is read back to them."""
        return self.home.handle_home_control({"targets": targets}, check_only=True)

    def mine(self) -> list[dict[str, Any]]:
        """What this person set up; the owner sees everybody's."""
        person = resolve_caller_person(self.backend.person_registry, self.backend.caller)
        if person is None:
            return []
        return [row for row in self.store.all() if person.role == "owner" or row["person_id"] == person.person_id]

    def create(self, args: dict[str, Any]) -> dict[str, Any]:
        person = resolve_caller_person(self.backend.person_registry, self.backend.caller)
        checked = self.check(args["targets"])
        if person is None or not checked.get("ok"):
            return checked
        row = {
            "id": f"butler_{uuid.uuid4().hex[:12]}",
            "person_id": person.person_id,
            **{key: args[key] for key in ("what", "targets", "first", "repeat", "last")},
        }
        return self._write(row)

    def manage(self, args: dict[str, Any]) -> dict[str, Any]:
        action = args.get("action")
        if action == "list":
            return self._list()
        row = next((r for r in self.mine() if r["id"] == args.get("id")), None)
        if row is None:
            return {"ok": False, "error": "没有这个定时。"}
        if action == "update":
            return self._write({**row, **{key: args[key] for key in ("first", "repeat", "last")}}, old=row)
        try:
            if action == "delete":
                self._delete(row["id"])
            else:
                if action == "enable" and not self.check(row["targets"]).get("ok"):
                    return {"ok": False, "error": "这里面有对方不能用的设备，没有恢复。"}
                entity = self._entities().get(row["id"])
                if entity is None:
                    return {"ok": False, "error": "智能家居系统里已经没有这个定时。"}
                self.ha_client.call_service("automation", "turn_on" if action == "enable" else "turn_off", {"entity_id": entity["entity_id"]})
        except HAError as exc:
            logger.warning("Home Assistant did not %s a schedule: %s", action, exc)
            return {"ok": False, "error": _NO_ANSWER}
        return {"ok": True, "id": row["id"], "row": row}

    def _write(self, row: dict[str, Any], old: dict[str, Any] | None = None) -> dict[str, Any]:
        now = self.now_fn().replace(tzinfo=None)
        if schedule_of(row).first <= now:
            return {"ok": False, "error": "那个时间已经过了，没有存，要一个将来的时间。"}
        when = re.sub("，(今天|明天|后天)", "", say_schedule(schedule_of(row), now))  # tomorrow it is read again
        alias = f"管家：{when} {row['what']}"
        self.store.save(row)  # first here: an automation nobody knows of could never be cancelled
        try:
            self.ha_client.save_automation(row["id"], as_automation(row, alias))
        except HAError as exc:
            logger.warning("Home Assistant did not take a schedule: %s", exc)
            if old:
                self.store.save(old)
            return {"ok": False, "error": "智能家居系统没有收下这个定时，没有存成。"}
        return {"ok": True, "id": row["id"], "row": row}

    def _delete(self, schedule_id: str) -> None:
        if self.ha_client.get_automation(schedule_id) is not None:
            self.ha_client.delete_automation(schedule_id)
        self.store.remove(schedule_id)

    def _entities(self) -> dict[str, dict[str, Any]]:
        states = [s for s in self.ha_client.get_states() if str(s.get("entity_id")).startswith("automation.")]
        return {str((s.get("attributes") or {}).get("id")): s for s in states}

    def _list(self) -> dict[str, Any]:
        rows = self.mine()
        if not rows:
            return {"ok": True, "schedules": []}
        try:
            entities = self._entities()
        except HAError as exc:
            logger.warning("Home Assistant did not list its automations: %s", exc)
            return {"ok": False, "error": _NO_ANSWER}
        there = [{**row, "on": entities[row["id"]].get("state") == "on"} for row in rows if row["id"] in entities]
        return {"ok": True, "schedules": there}

    def is_done(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        """Ask Home Assistant itself; it takes a moment to load what was written."""
        wanted = {"delete": None, "disable": "off", "enable": "on"}.get(args.get("action"), "there")
        deadline = time.monotonic() + self.confirm_timeout_seconds
        while True:
            try:
                entity = self._entities().get(result["id"])
                state = entity.get("state") if entity else None
                if state == wanted or (wanted == "there" and state in ("on", "off") and self._is_written(result["row"])):
                    return True
            except HAError as exc:
                logger.warning("Home Assistant did not say whether a schedule is there: %s", exc)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.3)

    def _is_written(self, row: dict[str, Any]) -> bool:
        written = self.ha_client.get_automation(row["id"]) or {}
        wanted = as_automation(row, "")
        return all(written.get(part) == wanted[part] for part in ("triggers", "conditions", "actions"))

    def tidy(self) -> None:
        """Every minute: clear away what has ended, and stop what its maker is no longer allowed to do."""
        now = self.now_fn().replace(tzinfo=None)
        for row in self.store.all():
            when = schedule_of(row)
            end = when.last if when.repeat else when.first
            try:
                if end and end.date() < now.date():  # not at once, it may still be running
                    self._delete(row["id"])
                elif not row["no_right"] and not self._still_allowed(row):
                    if entity := self._entities().get(row["id"]):
                        self.ha_client.call_service("automation", "turn_off", {"entity_id": entity["entity_id"]})
                    self.store.mark_no_right(row["id"])
            except HAError as exc:
                logger.warning("A schedule could not be tidied up, trying again in a minute: %s", exc)

    def _still_allowed(self, row: dict[str, Any]) -> bool:
        people = self.backend.person_registry
        person = people.find_person(row["person_id"]) if people is not None else None
        devices = [self.home.device_store.get_device(target["entity_id"]) for target in row["targets"]]
        return all(device is not None and can_access_device(person, device) for device in devices)


def register_schedule_tools(backend: LiveBackend, service: ScheduleService) -> None:
    backend.schedules = service
    backend.register("automation_propose", service.create, mutates=True, readback=service.is_done)
    backend.register("automation_manage", service.manage, read_actions=("list",), readback=service.is_done)
