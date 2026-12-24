"""Where the family is, read from Home Assistant's person entities.

Home Assistant names the zone a person is in, "home" or "not_home" when in none:
https://www.home-assistant.io/integrations/person/
Only people who have agreed to it can be looked up; for the others the butler says so.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .backend import LiveBackend
from .ha_client import HAClient, HAError
from .reminders import now_plus8

logger = logging.getLogger(__name__)


def km_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance (haversine) on the mean Earth radius."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def position(state: dict[str, Any] | None) -> tuple[float, float] | None:
    attributes = (state or {}).get("attributes") or {}
    try:
        return float(attributes["latitude"]), float(attributes["longitude"])
    except (KeyError, TypeError, ValueError):
        return None


def _far(km: float) -> str:
    return f"{round(km * 10) * 100} 米" if km < 0.95 else f"{km:.1f} 公里" if km < 10 else f"{km:.0f} 公里"


# Two family phones that work, over ten days: 99 of 100 times the next report came within 65 minutes, moving or not.
_STILL_NOW = 60 * 60
# Kilometres. The phone looks its address up every 15 minutes; on the road it was found one to three behind the position.
_AREA_BEHIND = 3.0


def map_link(at: tuple[float, float]) -> str:
    """https://developers.google.com/maps/documentation/urls/get-started#search-action"""
    return f"https://www.google.com/maps/search/?api=1&query={round(at[0], 5)}%2C{round(at[1], 5)}"  # to a metre


def _long(seconds: float) -> str:
    minutes = max(1, int(seconds // 60))
    return f"{minutes} 分钟" if minutes < 60 else f"{minutes // 60} 小时" if minutes < 48 * 60 else f"{minutes // (24 * 60)} 天"


class LocationStore:
    """Which Home Assistant person each family member is, and whether the family may ask where they are."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._lock, self._conn:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS person_location"
                " (person_id TEXT PRIMARY KEY, entity_id TEXT NOT NULL, shared INTEGER NOT NULL DEFAULT 0)"
            )

    def set(self, person_id: str, entity_id: str, shared: bool) -> None:
        with self._lock, self._conn:
            self._conn.execute("INSERT OR REPLACE INTO person_location VALUES (?, ?, ?)", (person_id, entity_id, int(shared)))

    def set_shared(self, person_id: str, shared: bool) -> bool:
        """False when this person has no location to share yet."""
        with self._lock, self._conn:
            return bool(self._conn.execute("UPDATE person_location SET shared = ? WHERE person_id = ?", (int(shared), person_id)).rowcount)

    def shared_entity(self, person_id: str) -> str:
        """Empty unless this person has agreed."""
        with self._lock:
            row = self._conn.execute(
                "SELECT entity_id FROM person_location WHERE person_id = ? AND shared = 1", (person_id,)
            ).fetchone()
        return row[0] if row else ""

    def entity(self, person_id: str) -> str:
        """Shared or not: only for what names nobody's place, such as whether everybody is far from home."""
        with self._lock:
            row = self._conn.execute("SELECT entity_id FROM person_location WHERE person_id = ?", (person_id,)).fetchone()
        return row[0] if row else ""

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class LocationService:
    def __init__(
        self, *, store: LocationStore, backend: LiveBackend, ha_client: HAClient, now_fn: Callable[[], datetime] | None = None
    ) -> None:
        self._now_fn = now_fn
        self.store = store
        self.backend = backend
        self.ha_client = ha_client

    def handle(self, args: dict[str, Any]) -> dict[str, Any]:
        """{"person_ids": [...]} → for each of them what the phone last said, or why that is `unknown`."""
        people = self.backend.person_registry
        found = []
        for person_id in args.get("person_ids") or []:
            person = people.find_person(person_id) if people is not None else None
            if person is not None:
                found.append({"person_id": person.person_id, **self._where(person.person_id)})
        return {"ok": bool(found), "people": found} if found else {"ok": False, "error": "没有说要看谁在哪里。"}

    def _where(self, person_id: str) -> dict[str, Any]:
        caller = self.backend.person_registry.find_person(self.backend.caller)
        alone = self.backend.chat_type == "dm" and caller is not None and caller.person_id == person_id
        entity_id = self.store.entity(person_id) if alone else self.store.shared_entity(person_id)
        if not entity_id:
            return {"unknown": "没有开放位置"}
        try:
            state = self.ha_client.get_state(entity_id)
        except HAError as exc:
            logger.warning("Home Assistant did not say where %s is: %s", person_id, exc)
            return {"unknown": "现在查不到位置"}
        place, at = str(state.get("state") or ""), position(state)
        if place in ("", "unknown", "unavailable"):
            return {"unknown": "现在查不到位置"}
        home = self._home() if place != "home" and at else None
        # When the phone last reported, not when the person came or went: that time starts again with Home Assistant.
        silent = (now_plus8(self._now_fn) - datetime.fromisoformat(str(state["last_updated"]))).total_seconds()
        return {
            "where": {"home": "在家", "not_home": "在外面"}.get(place, f"在「{place}」这一带"), "home": place == "home",
            "area": self._area(state, at) if place == "not_home" and at else "",
            "far": f"，离家 {_far(km_between(home, at))}" if home else "",
            "link": f"🗺️ {map_link(at)}" if place != "home" and at else "",
            "ago": _long(silent),
            "old": silent > _STILL_NOW,  # with only the time beside it, where a phone had been yesterday was told as now
        }

    def _area(self, state: dict[str, Any], at: tuple[float, float]) -> str:
        """The part of town, or else the town: the phone's own word, so that no service is told where anybody is.

        https://companion.home-assistant.io/docs/core/sensors#geocoded-location-sensor
        """
        tracker = str((state.get("attributes") or {}).get("source") or "").partition(".")[2]
        try:
            about = (self.ha_client.get_state(f"sensor.{tracker}_geocoded_location") if tracker else {}).get("attributes") or {}
            of = tuple(map(float, about.get("location") or ()))
        except (HAError, TypeError, ValueError):
            return ""
        if len(of) != 2 or km_between(of, at) > _AREA_BEHIND:
            return ""
        names = (str(about.get(key) or "").strip() for key in ("sub_locality", "locality"))
        return next((name for name in names if name.lower() not in ("", "null", "unknown")), "")

    def _home(self) -> tuple[float, float] | None:
        try:
            return position(self.ha_client.get_state("zone.home"))
        except HAError as exc:
            logger.warning("Home Assistant did not say where home is: %s", exc)
            return None


def register_location_tool(backend: LiveBackend, service: LocationService) -> None:
    backend.register("location_ask", service.handle, mutates=False)
