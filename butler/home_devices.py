"""Home Assistant device allowlist, CSV import/export, permissions, and live handlers."""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import re
import sqlite3
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .backend import LiveBackend
from .ha_client import HAClient, HAConnectionError, HAError, HANotFoundError
from .identity import PeopleStore, PersonRecord

logger = logging.getLogger(__name__)

ALLOWED_DOMAINS = frozenset({"light", "climate", "switch", "fan", "cover"})

WHITELISTED_SERVICES = frozenset(
    {
        "light.turn_on",
        "light.turn_off",
        "light.toggle",
        "fan.turn_on",
        "fan.turn_off",
        "switch.turn_on",
        "switch.turn_off",
        "cover.open_cover",
        "cover.close_cover",
        "cover.set_cover_position",
        "climate.turn_on",
        "climate.turn_off",
        "climate.set_temperature",
        "climate.set_hvac_mode",
        "climate.set_fan_mode",
        "climate.set_swing_mode",
        "climate.set_preset_mode",
    }
)

# Provisional wait timeout — NOT yet measured against real household devices.
# Actual per-device reaction times are logged on every home_control call so this can be tuned later.
DEFAULT_CONFIRM_TIMEOUT_SECONDS = 5.0
DEFAULT_POLL_INTERVAL_SECONDS = 0.25

_ENTITY_ID_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
_BRIGHTNESS_COLOR_MODES = frozenset({"brightness", "color_temp", "hs", "xy", "rgb", "rgbw", "rgbww"})
_OFFLINE_STATES = frozenset({"unavailable", "unknown", ""})
_CJK_NOISE = set("的了是在我你他她它这那有什么把给帮请让和跟到去吧吗呢啊呀就还个份张条")
_LATIN_WORD_RE = re.compile(r"[a-z0-9]{2,}")

_CSV_COLUMNS = ("entity_id", "name", "aliases", "room", "room_aliases", "kind", "state", "allowed", "owner")
_HEADER_ALIAS_MAP: dict[str, str] = {
    "entity_id": "entity_id",
    "设备id": "entity_id",
    "实体id": "entity_id",
    "name": "name",
    "名称": "name",
    "设备名": "name",
    "aliases": "aliases",
    "further_names": "aliases",
    "别名": "aliases",
    "别称": "aliases",
    "room": "room",
    "area": "room",
    "房间": "room",
    "区域": "room",
    "room_aliases": "room_aliases",
    "房间别名": "room_aliases",
    "kind": "kind",
    "种类": "kind",
    "state": "state",
    "状态": "state",
    "allowed": "allowed",
    "启用": "allowed",
    "允许": "allowed",
    "owner": "owner",
    "scope": "owner",
    "归属": "owner",
    "所属": "owner",
}
_REQUIRED_CSV_COLUMNS = ("entity_id", "name", "room", "allowed", "owner")
_TRUTHY_ALLOWED = frozenset({"yes", "y", "true", "1", "是", "允许", "启用", "√", "✓", "ok"})
_FALSY_ALLOWED = frozenset({"", "no", "n", "false", "0", "否", "不", "不允许", "禁用", "停用"})
_SHARED_OWNER_TOKENS = frozenset({"shared", "共享", "共用", "公共", "全家"})

_DEFAULT_KIND_ALIASES: dict[str, tuple[str, ...]] = {
    "climate": ("空调", "冷气"),
    "light": ("灯",),
    "fan": ("风扇", "电扇"),
    "cover": ("窗帘",),
    "switch": ("开关",),
}
_CLIMATE_ATTR_LABELS: dict[str, str] = {
    "temperature": "温度",
    "fan_mode": "风速",
    "swing_mode": "扇叶摆风",
    "preset_mode": "特别功能",
    "hvac_mode": "运行模式",
}
_KIND_QUERY_ALIASES: dict[str, str] = {
    "air_conditioner": "climate",
    "ac": "climate",
    "aircon": "climate",
    "冷气": "climate",
    "空调": "climate",
    "lamp": "light",
    "灯": "light",
    "风扇": "fan",
    "电扇": "fan",
    "开关": "switch",
    "插座": "switch",
    "窗帘": "cover",
    "device": "",
    "all": "",
    "any": "",
}
_ROOM_SELF_ALIASES = frozenset({"我房间", "我的房间", "我", "my room"})
_LIGHT_ON_ALLOWED_KEYS = frozenset({"brightness_pct", "color_temp_kelvin", "effect"})
_CLIMATE_ATTR_KEYS = frozenset({"temperature", "hvac_mode", "fan_mode", "swing_mode", "preset_mode"})


class DeviceImportError(ValueError):
    """Raised when one or more rows in a device CSV fail validation."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors: list[str] = [str(e) for e in errors]
        super().__init__("\n".join(self.errors))


@dataclass(frozen=True)
class HomeDeviceRecord:
    entity_id: str
    domain: str
    name: str
    aliases: tuple[str, ...] = ()
    room: str = ""
    scope: str = "shared"  # "shared" | "personal"
    owner_person_id: str = ""
    room_aliases: tuple[str, ...] = ()
    shown_as: str = ""  # a fan behind a wall switch is a switch to Home Assistant and a fan to people

    @property
    def kind(self) -> str:
        return self.shown_as or self.domain


def _validate_record(record: HomeDeviceRecord) -> HomeDeviceRecord:
    eid = str(record.entity_id or "").strip().lower()
    if not _ENTITY_ID_RE.fullmatch(eid):
        raise ValueError(f"设备编号格式不对：{record.entity_id}")
    domain = eid.split(".", 1)[0]
    if domain not in ALLOWED_DOMAINS:
        raise ValueError(f"不支持的设备类型 {domain}，只允许 light、climate、switch、fan、cover。")
    if record.domain and str(record.domain).strip().lower() != domain:
        raise ValueError(f"设备类型和编号不一致：{eid}")
    name = str(record.name or "").strip()
    if not name:
        raise ValueError(f"设备 {eid} 的名称不能为空。")
    room = str(record.room or "").strip()
    if not room:
        raise ValueError(f"设备 {eid} 的房间不能为空。")
    scope = str(record.scope or "").strip().lower()
    if scope not in ("shared", "personal"):
        raise ValueError(f"设备 {eid} 的归属类型必须是 shared 或 personal。")
    owner_pid = str(record.owner_person_id or "").strip()
    if scope == "shared":
        owner_pid = ""
    elif not owner_pid:
        raise ValueError(f"个人设备 {eid} 必须指定所属成员编号。")

    aliases_clean: list[str] = []
    seen: set[str] = {name.lower()}
    for raw_a in record.aliases or ():
        a = str(raw_a or "").strip()
        if a and a.lower() not in seen:
            seen.add(a.lower())
            aliases_clean.append(a)
    return HomeDeviceRecord(
        entity_id=eid,
        domain=domain,
        name=name,
        aliases=tuple(aliases_clean),
        room=room,
        scope=scope,
        owner_person_id=owner_pid,
        room_aliases=tuple(record.room_aliases),
        shown_as=record.shown_as if record.shown_as != domain else "",
    )


class HomeDeviceStore:
    """SQLite allowlist of Home Assistant devices stored in data/butler.db."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        assert self._conn is not None
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS home_devices (
                entity_id TEXT PRIMARY KEY,
                domain TEXT NOT NULL CHECK(domain IN ('light', 'climate', 'switch', 'fan', 'cover')),
                name TEXT NOT NULL,
                aliases_json TEXT NOT NULL DEFAULT '[]',
                room TEXT NOT NULL,
                scope TEXT NOT NULL CHECK(scope IN ('shared', 'personal')),
                owner_person_id TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_home_devices_room ON home_devices(room);
            CREATE TABLE IF NOT EXISTS device_nicknames (
                person_id TEXT NOT NULL,
                name TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                PRIMARY KEY (person_id, name)
            );
            """
        )
        have = {row["name"] for row in self._conn.execute("PRAGMA table_info(home_devices)")}
        for column in ("room_aliases_json", "shown_as"):
            if column not in have:
                self._conn.execute(f"ALTER TABLE home_devices ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        self._conn.commit()

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("设备数据库已经关闭。")
        return self._conn

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> HomeDeviceRecord:
        try:
            raw_aliases = json.loads(str(row["aliases_json"] or "[]"))
        except json.JSONDecodeError:
            raw_aliases = []
        aliases = tuple(str(a).strip() for a in raw_aliases if isinstance(a, str) and a.strip())
        return HomeDeviceRecord(
            entity_id=str(row["entity_id"]),
            domain=str(row["domain"]),
            name=str(row["name"]),
            aliases=aliases,
            room=str(row["room"]),
            scope=str(row["scope"]),
            owner_person_id=str(row["owner_person_id"] or ""),
            room_aliases=tuple(json.loads(row["room_aliases_json"] or "[]")),
            shown_as=str(row["shown_as"]),
        )

    def nicknames(self, person_id: str) -> dict[str, str]:
        """One person's own words for devices, beside the names that are there: word -> entity_id."""
        with self._lock:
            rows = self._conn_or_raise().execute("SELECT name, entity_id FROM device_nicknames WHERE person_id = ? ORDER BY rowid", (person_id,))
            return {str(r["name"]): str(r["entity_id"]) for r in rows}

    def set_nickname(self, person_id: str, name: str, entity_id: str) -> None:
        """An empty entity_id forgets the word."""
        with self._lock:
            conn = self._conn_or_raise()
            with conn:
                conn.execute("DELETE FROM device_nicknames WHERE person_id = ? AND name = ?", (person_id, name))
                if entity_id:
                    conn.execute("INSERT INTO device_nicknames VALUES (?, ?, ?)", (person_id, name, entity_id))

    def get_device(self, entity_id: str) -> HomeDeviceRecord | None:
        eid = str(entity_id or "").strip().lower()
        if not eid:
            return None
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute("SELECT * FROM home_devices WHERE entity_id = ?", (eid,)).fetchone()
            return self._row_to_record(row) if row is not None else None

    def list_devices(self) -> list[HomeDeviceRecord]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                "SELECT * FROM home_devices ORDER BY room ASC, domain ASC, entity_id ASC"
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def upsert_device(self, record: HomeDeviceRecord) -> HomeDeviceRecord:
        clean = _validate_record(record)
        now = time.time()
        aliases_json = json.dumps(list(clean.aliases), ensure_ascii=False)
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                """
                INSERT INTO home_devices (
                    entity_id, domain, name, aliases_json, room, scope, owner_person_id, room_aliases_json, shown_as, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(entity_id) DO UPDATE SET
                    domain = excluded.domain,
                    name = excluded.name,
                    aliases_json = excluded.aliases_json,
                    room = excluded.room,
                    scope = excluded.scope,
                    owner_person_id = excluded.owner_person_id,
                    room_aliases_json = excluded.room_aliases_json,
                    shown_as = excluded.shown_as,
                    updated_at = excluded.updated_at
                """,
                (
                    clean.entity_id,
                    clean.domain,
                    clean.name,
                    aliases_json,
                    clean.room,
                    clean.scope,
                    clean.owner_person_id,
                    json.dumps(list(clean.room_aliases), ensure_ascii=False),
                    clean.shown_as,
                    now,
                    now,
                ),
            )
            conn.commit()
        return clean

    def replace_all(self, records: Sequence[HomeDeviceRecord]) -> int:
        validated: list[HomeDeviceRecord] = []
        seen: set[str] = set()
        for rec in records:
            clean = _validate_record(rec)
            if clean.entity_id in seen:
                raise ValueError(f"设备编号重复：{clean.entity_id}")
            seen.add(clean.entity_id)
            validated.append(clean)

        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            try:
                conn.execute("DELETE FROM home_devices")
                conn.executemany(
                    """
                    INSERT INTO home_devices (
                        entity_id, domain, name, aliases_json, room, scope, owner_person_id, room_aliases_json, shown_as, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            r.entity_id,
                            r.domain,
                            r.name,
                            json.dumps(list(r.aliases), ensure_ascii=False),
                            r.room,
                            r.scope,
                            r.owner_person_id,
                            json.dumps(list(r.room_aliases), ensure_ascii=False),
                            r.shown_as,
                            now,
                            now,
                        )
                        for r in validated
                    ],
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return len(validated)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


# ---------------------------------------------------------------------------
# Permissions (Feature 6 device-level access rules)
# ---------------------------------------------------------------------------


def resolve_caller_person(person_registry: Any, caller: str) -> PersonRecord | None:
    if person_registry is None:
        return None
    find = getattr(person_registry, "find_person", None)
    if not callable(find):
        return None
    rec = find(caller)
    return rec if isinstance(rec, PersonRecord) else None


def can_access_device(person: PersonRecord | None, device: HomeDeviceRecord) -> bool:
    """Shared: owner+family. Personal: owner role, its own owner, who lives in that room
    or who was given access to that owner's rooms. Security/unknown: none."""
    if person is None:
        return False
    if person.role == "owner":
        return True
    if person.role == "family":
        if device.scope == "shared":
            return True
        if device.scope == "personal":
            return (
                device.owner_person_id == person.person_id
                or person.default_room == device.room
                or device.owner_person_id in person.room_access
            )
        return False
    return False


# ---------------------------------------------------------------------------
# CSV export / import (UTF-8 BOM for Excel; also accepts GB18030 Excel saves)
# ---------------------------------------------------------------------------


def _decode_csv_bytes(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return raw.decode("gb18030")
        except UnicodeDecodeError:
            raise DeviceImportError(
                ["第 1 行：文件编码无法识别，请用 UTF-8 或 Excel 常见的 CSV 格式保存。"]
            ) from None


def _detect_csv_delimiter(first_line: str) -> str:
    if "," in first_line:
        return ","
    if ";" in first_line:
        return ";"
    if "\t" in first_line:
        return "\t"
    return ","


def _parse_aliases(raw: str, primary_name: str) -> tuple[str, ...]:
    if not raw.strip():
        return ()
    parts = re.split(r"[,，、;/|]+", raw)
    out: list[str] = []
    seen: set[str] = {primary_name.strip().lower()}
    for part in parts:
        val = part.strip()
        if val and val.lower() not in seen:
            seen.add(val.lower())
            out.append(val)
    return tuple(out)


def export_devices_csv(
    ha_client: HAClient,
    device_store: HomeDeviceStore,
    output_path: str | Path,
    people_store: PeopleStore | None = None,
) -> int:
    """Export every candidate HA device in allowed domains as UTF-8 BOM CSV."""
    _ = people_store  # Reserved for caller symmetry with import_devices_csv.
    states = ha_client.get_states()
    areas = ha_client.get_entity_areas()
    existing = {d.entity_id: d for d in device_store.list_devices()}

    rows: list[dict[str, str]] = []
    for st in states:
        eid = str(st.get("entity_id") or "").strip().lower()
        if not _ENTITY_ID_RE.fullmatch(eid):
            continue
        domain = eid.split(".", 1)[0]
        if domain not in ALLOWED_DOMAINS:
            continue
        attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
        cur_state = str(st.get("state") or "")
        friendly_name = str(attrs.get("friendly_name") or eid).strip()
        area = areas.get(eid, "")

        rec = existing.get(eid)
        if rec is not None:
            owner_val = "shared" if rec.scope == "shared" else rec.owner_person_id
            rows.append(
                {
                    "entity_id": eid,
                    "name": rec.name,
                    "aliases": "/".join(rec.aliases),
                    "room": rec.room,
                    "room_aliases": "/".join(rec.room_aliases),
                    "kind": rec.shown_as,
                    "state": cur_state,
                    "allowed": "yes",
                    "owner": owner_val,
                }
            )
        else:
            rows.append(
                {
                    "entity_id": eid,
                    "name": friendly_name,
                    "aliases": "",
                    "room": area,
                    "state": cur_state,
                    "allowed": "",
                    "owner": "",
                }
            )

    rows.sort(key=lambda r: (r["room"], r["entity_id"].split(".", 1)[0], r["entity_id"]))
    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with out_file.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(_CSV_COLUMNS))
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def import_devices_csv(
    csv_path: str | Path,
    device_store: HomeDeviceStore,
    people_store: PeopleStore,
) -> list[HomeDeviceRecord]:
    """Validate entire CSV first; replace DB atomically only when every row is valid."""
    path = Path(csv_path)
    raw = path.read_bytes()
    if not raw.strip():
        raise DeviceImportError(["第 1 行：文件是空的，没有读到表头。"])
    text = _decode_csv_bytes(raw)
    lines = text.splitlines()
    first_non_empty = next((ln for ln in lines if ln.strip()), "")
    delimiter = _detect_csv_delimiter(first_non_empty)

    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    raw_rows = list(reader)
    if not raw_rows:
        raise DeviceImportError(["第 1 行：文件是空的，没有读到表头。"])

    header_raw = raw_rows[0]
    col_index: dict[str, int] = {}
    for idx, cell in enumerate(header_raw):
        key = str(cell or "").lstrip("\ufeff").strip().lower()
        canonical = _HEADER_ALIAS_MAP.get(key)
        if canonical and canonical not in col_index:
            col_index[canonical] = idx

    missing_cols = [c for c in _REQUIRED_CSV_COLUMNS if c not in col_index]
    if missing_cols:
        raise DeviceImportError(
            [f"第 1 行：表头缺少必要列：{', '.join(missing_cols)}。请保留 entity_id、name、room、allowed、owner。"]
        )

    people = people_store.list_people()
    by_pid = {p.person_id: p for p in people}
    by_name: dict[str, list[PersonRecord]] = {}
    for p in people:
        by_name.setdefault(p.canonical_name.strip().lower(), []).append(p)

    def _cell(row: list[str], col: str) -> str:
        idx = col_index.get(col)
        if idx is None or idx >= len(row):
            return ""
        return str(row[idx] or "").strip()

    errors: list[str] = []
    seen_eids: dict[str, int] = {}
    accepted: list[HomeDeviceRecord] = []

    for line_no, row in enumerate(raw_rows[1:], start=2):
        if not any(str(c or "").strip() for c in row):
            continue
        eid_raw = _cell(row, "entity_id")
        eid = eid_raw.lower()
        if not eid:
            errors.append(f"第 {line_no} 行：设备编号（entity_id）不能为空。")
            continue
        if not _ENTITY_ID_RE.fullmatch(eid):
            errors.append(f"第 {line_no} 行：设备编号格式不对（{eid_raw}）。")
            continue
        domain = eid.split(".", 1)[0]
        if domain not in ALLOWED_DOMAINS:
            errors.append(
                f"第 {line_no} 行：不支持的设备类型 {domain}（{eid_raw}），只允许 light、climate、switch、fan、cover。"
            )
            continue
        if eid in seen_eids:
            errors.append(f"第 {line_no} 行：设备编号重复（{eid}，与第 {seen_eids[eid]} 行重复）。")
            continue
        seen_eids[eid] = line_no

        allowed_raw = _cell(row, "allowed")
        allowed_norm = allowed_raw.lower()
        if allowed_norm in _FALSY_ALLOWED:
            continue
        if allowed_norm not in _TRUTHY_ALLOWED:
            errors.append(
                f"第 {line_no} 行：allowed 列的值看不懂（{allowed_raw}），请填 是/yes 或留空。"
            )
            continue

        name = _cell(row, "name")
        room = _cell(row, "room")
        owner_raw = _cell(row, "owner")
        aliases_raw = _cell(row, "aliases")

        row_has_err = False
        if not name:
            errors.append(f"第 {line_no} 行：启用设备时，名称（name）不能为空。")
            row_has_err = True
        if not room:
            errors.append(f"第 {line_no} 行：启用设备时，房间（room）不能为空。")
            row_has_err = True

        kind_raw = _cell(row, "kind").lower()
        shown_as = _KIND_QUERY_ALIASES.get(kind_raw, kind_raw)
        if shown_as and shown_as not in ALLOWED_DOMAINS:
            errors.append(f"第 {line_no} 行：种类（kind）看不懂（{kind_raw}），可留空，或填 灯、冷气、风扇、窗帘、开关。")
            row_has_err = True

        scope = "shared"
        owner_pid = ""
        if not owner_raw:
            errors.append(
                f"第 {line_no} 行：启用设备时，归属（owner）不能为空，请填 shared（共享）或已登记成员编号/名字。"
            )
            row_has_err = True
        elif owner_raw.lower() in _SHARED_OWNER_TOKENS:
            scope = "shared"
            owner_pid = ""
        elif owner_raw in by_pid:
            scope = "personal"
            owner_pid = owner_raw
        else:
            matches = by_name.get(owner_raw.lower(), [])
            if len(matches) == 1:
                scope = "personal"
                owner_pid = matches[0].person_id
            elif len(matches) > 1:
                errors.append(
                    f"第 {line_no} 行：名字“{owner_raw}”对应多位成员，请改填成员编号（person_id）。"
                )
                row_has_err = True
            else:
                errors.append(
                    f"第 {line_no} 行：找不到名为“{owner_raw}”的已登记成员，请填 shared 或已添加成员的编号/名字。"
                )
                row_has_err = True

        if not row_has_err:
            accepted.append(
                HomeDeviceRecord(
                    entity_id=eid,
                    domain=domain,
                    name=name,
                    aliases=_parse_aliases(aliases_raw, name),
                    room=room,
                    scope=scope,
                    owner_person_id=owner_pid,
                    room_aliases=_parse_aliases(_cell(row, "room_aliases"), room),
                    shown_as=shown_as,
                )
            )

    if errors:
        raise DeviceImportError(errors)

    device_store.replace_all(accepted)
    return accepted


# ---------------------------------------------------------------------------
# HA state inspection, normalization, and formatting
# ---------------------------------------------------------------------------


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _clean_number(val: Any) -> int | float:
    f = float(val)
    return int(f) if f.is_integer() else round(f, 2)


def _is_offline_state(ha_state_obj: dict[str, Any] | None) -> bool:
    if not isinstance(ha_state_obj, dict):
        return True
    st = str(ha_state_obj.get("state") or "").strip().lower()
    return st in _OFFLINE_STATES


def _get_attrs(ha_state_obj: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(ha_state_obj, dict):
        return {}
    attrs = ha_state_obj.get("attributes")
    return attrs if isinstance(attrs, dict) else {}


def _light_supports_brightness(attrs: dict[str, Any]) -> bool:
    modes = attrs.get("supported_color_modes")
    if isinstance(modes, list) and modes:
        norm = {str(m).strip().lower() for m in modes}
        return bool(norm & _BRIGHTNESS_COLOR_MODES)
    return _is_number(attrs.get("brightness"))


def _light_supports_color_temp(attrs: dict[str, Any]) -> bool:
    modes = attrs.get("supported_color_modes")
    if isinstance(modes, list) and any(str(m).strip().lower() == "color_temp" for m in modes):
        return True
    return _is_number(attrs.get("color_temp_kelvin"))


def _brightness_to_pct(brightness: Any) -> int:
    b = max(0.0, min(255.0, float(brightness)))
    return int(round(b * 100.0 / 255.0))


def _keywords_match(query: str, hay: str) -> bool:
    q = query.strip().lower()
    h = hay.lower()
    if not q or q in h:
        return True
    tokens = [t for t in re.split(r"[\s,，。；;、/|]+", q) if t]
    if any(t in h for t in tokens):
        return True
    latin_tokens = _LATIN_WORD_RE.findall(q)
    if any(t in h for t in latin_tokens):
        return True
    cleaned = "".join(ch for ch in q if ch not in _CJK_NOISE and ch not in "/|")
    if cleaned and cleaned in h:
        return True
    if len(cleaned) >= 2:
        bigrams = [cleaned[i : i + 2] for i in range(len(cleaned) - 1)]
        hits = sum(1 for bg in bigrams if bg in h)
        if hits >= max(1, len(bigrams) // 2):
            return True
    return False


def _cosine_vec(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _format_device_item(
    record: HomeDeviceRecord,
    ha_state_obj: dict[str, Any] | None,
    *,
    owner_name: str = "",
) -> dict[str, Any]:
    offline = _is_offline_state(ha_state_obj)
    attrs = _get_attrs(ha_state_obj)
    state_str = "offline" if offline else str(ha_state_obj.get("state") or "")  # type: ignore[union-attr]

    item: dict[str, Any] = {
        "entity_id": record.entity_id,
        "name": record.name,
        "room": record.room,
        "kind": record.kind,
        "state": state_str,
        "recent_changes": [],
    }
    if record.room_aliases:
        item["room_aliases"] = list(record.room_aliases)
    if offline:
        item["available"] = False
    if record.scope == "personal" and owner_name:
        item["owner"] = owner_name

    aliases: list[str] = []
    seen_aliases: set[str] = set()
    for a in (*record.aliases, *_DEFAULT_KIND_ALIASES.get(record.kind, ())):
        al = str(a).strip()
        if al and al.lower() not in seen_aliases:
            seen_aliases.add(al.lower())
            aliases.append(al)
    if aliases:
        item["aliases"] = aliases

    if record.domain == "light":
        svcs: dict[str, Any] = {"light.turn_on": {}, "light.turn_off": {}}
        if not offline:
            if _is_number(attrs.get("brightness")):
                item["brightness_pct"] = _brightness_to_pct(attrs["brightness"])
            if _is_number(attrs.get("color_temp_kelvin")):
                item["color_temp_kelvin"] = int(round(float(attrs["color_temp_kelvin"])))
            if isinstance(attrs.get("effect"), str) and attrs["effect"]:
                item["effect"] = attrs["effect"]
        if _light_supports_brightness(attrs):
            svcs["light.turn_on"]["brightness_pct"] = "0..100"
        if _light_supports_color_temp(attrs):
            svcs["light.turn_on"]["color_temp_kelvin"] = "integer"
            if _is_number(attrs.get("min_color_temp_kelvin")) and _is_number(attrs.get("max_color_temp_kelvin")):
                item["kelvin_range"] = [int(attrs["min_color_temp_kelvin"]), int(attrs["max_color_temp_kelvin"])]
        if isinstance(attrs.get("effect_list"), list) and attrs["effect_list"]:
            item["effects"] = [str(e) for e in attrs["effect_list"]]
            svcs["light.turn_on"]["effect"] = "one of effects"
        item["supported_services"] = svcs

    elif record.domain == "climate":
        hvac_modes = [str(m) for m in attrs["hvac_modes"]] if isinstance(attrs.get("hvac_modes"), list) else None
        fan_modes = [str(m) for m in attrs["fan_modes"]] if isinstance(attrs.get("fan_modes"), list) else None
        swing_modes = [str(m) for m in attrs["swing_modes"]] if isinstance(attrs.get("swing_modes"), list) else None
        preset_modes = [str(m) for m in attrs["preset_modes"]] if isinstance(attrs.get("preset_modes"), list) else None
        if hvac_modes is not None:
            item["hvac_modes"] = hvac_modes
        if fan_modes is not None:
            item["fan_modes"] = fan_modes
        if swing_modes is not None:
            item["swing_modes"] = swing_modes
        if preset_modes is not None:
            item["preset_modes"] = preset_modes
        if _is_number(attrs.get("min_temp")):
            item["min_temp"] = _clean_number(attrs["min_temp"])
        if _is_number(attrs.get("max_temp")):
            item["max_temp"] = _clean_number(attrs["max_temp"])
        if _is_number(attrs.get("target_temp_step")):
            item["target_temp_step"] = _clean_number(attrs["target_temp_step"])

        if not offline:
            item["hvac_mode"] = state_str
            if _is_number(attrs.get("temperature")):
                item["temperature"] = _clean_number(attrs["temperature"])
            if _is_number(attrs.get("current_temperature")):
                item["current_temperature"] = _clean_number(attrs["current_temperature"])
            if attrs.get("fan_mode") is not None:
                item["fan_mode"] = str(attrs["fan_mode"])
            if attrs.get("swing_mode") is not None:
                item["swing_mode"] = str(attrs["swing_mode"])
            if attrs.get("preset_mode") is not None:
                item["preset_mode"] = str(attrs["preset_mode"])

        attr_labels: dict[str, str] = {}
        if hvac_modes is not None:
            attr_labels["hvac_mode"] = _CLIMATE_ATTR_LABELS["hvac_mode"]
        if fan_modes is not None:
            attr_labels["fan_mode"] = _CLIMATE_ATTR_LABELS["fan_mode"]
        if swing_modes is not None:
            attr_labels["swing_mode"] = _CLIMATE_ATTR_LABELS["swing_mode"]
        if preset_modes is not None:
            attr_labels["preset_mode"] = _CLIMATE_ATTR_LABELS["preset_mode"]
        if "temperature" in item or "min_temp" in item:
            attr_labels["temperature"] = _CLIMATE_ATTR_LABELS["temperature"]
        if attr_labels:
            item["attribute_labels"] = attr_labels

        svcs = {"climate.turn_on": {}, "climate.turn_off": {}}
        if "temperature" in item or "min_temp" in item or "max_temp" in item or not offline:
            svcs["climate.set_temperature"] = {"temperature": "number"}
        if hvac_modes is not None:
            svcs["climate.set_hvac_mode"] = {"hvac_mode": list(hvac_modes)}
        if fan_modes is not None:
            svcs["climate.set_fan_mode"] = {"fan_mode": list(fan_modes)}
        if swing_modes is not None:
            svcs["climate.set_swing_mode"] = {"swing_mode": list(swing_modes)}
        if preset_modes is not None:
            svcs["climate.set_preset_mode"] = {"preset_mode": list(preset_modes)}
        item["supported_services"] = svcs
        item["service_note"] = (
            "climate.set_fan_mode adjusts AC blower speed (low/medium/high/auto); "
            "standalone fan.* entities control room fans."
        )

    elif record.domain == "fan":
        item["supported_services"] = {"fan.turn_on": {}, "fan.turn_off": {}}

    elif record.domain == "switch":
        item["supported_services"] = {"switch.turn_on": {}, "switch.turn_off": {}}

    elif record.domain == "cover":
        if not offline:
            pos = attrs.get("current_position", attrs.get("position"))
            if _is_number(pos):
                item["position"] = int(round(float(pos)))
        item["supported_services"] = {
            "cover.open_cover": {},
            "cover.close_cover": {},
            "cover.set_cover_position": {"position": "0..100"},
        }

    return item


# ---------------------------------------------------------------------------
# Target validation & state matching
# ---------------------------------------------------------------------------


def _validate_target_data(
    record: HomeDeviceRecord,
    service: str,
    data: dict[str, Any],
    ha_state_obj: dict[str, Any] | None,
) -> tuple[str, str] | None:
    """Return (outcome, customer_safe_zh_message) if invalid, else None."""
    attrs = _get_attrs(ha_state_obj)
    online = not _is_offline_state(ha_state_obj)

    if service == "light.turn_on":
        extra = [k for k in data if k not in _LIGHT_ON_ALLOWED_KEYS]
        if extra:
            return ("failed", f"{record.name}不支持这个调节参数")
        if "brightness_pct" in data:
            bp = data["brightness_pct"]
            if not _is_number(bp) or float(bp) < 0 or float(bp) > 100:
                return ("failed", f"{record.name}的亮度必须在 0 到 100 之间")
            if online and not _light_supports_brightness(attrs):
                return ("failed", f"{record.name}只支持开关，不支持调亮度")
        if "color_temp_kelvin" in data:
            ct = data["color_temp_kelvin"]
            if not _is_number(ct) or float(ct) <= 0:
                return ("failed", f"{record.name}的色温数值不对")
            if online:
                if not _light_supports_color_temp(attrs):
                    return ("failed", f"{record.name}不支持调色温")
                lo = attrs.get("min_color_temp_kelvin")
                hi = attrs.get("max_color_temp_kelvin")
                if _is_number(lo) and float(ct) < float(lo):
                    return ("failed", f"{record.name}的色温超出支持范围")
                if _is_number(hi) and float(ct) > float(hi):
                    return ("failed", f"{record.name}的色温超出支持范围")
        if "effect" in data and online and data["effect"] not in (attrs.get("effect_list") or []):
            return ("failed", f"{record.name}没有这个情景")
        return None

    if service in ("light.turn_off", "light.toggle", "fan.turn_on", "fan.turn_off", "switch.turn_on", "switch.turn_off", "cover.open_cover", "cover.close_cover", "climate.turn_on", "climate.turn_off"):
        if data:
            return ("failed", f"{record.name}这项操作不接受额外参数")
        return None

    if service == "cover.set_cover_position":
        if "position" not in data:
            return ("failed", f"设置{record.name}位置需要给出 0 到 100 的数值")
        pos = data["position"]
        if not _is_number(pos) or float(pos) < 0 or float(pos) > 100:
            return ("failed", f"{record.name}的位置必须在 0 到 100 之间")
        return None

    if service == "climate.set_temperature":
        if "temperature" not in data:
            return ("failed", f"调节{record.name}温度需要给出目标温度")
        extras = [k for k in data if k in _CLIMATE_ATTR_KEYS and k != "temperature"]
        if extras:
            return ("failed", f"调节{record.name}时请把不同参数分开下发")
        temp = data["temperature"]
        if not _is_number(temp):
            return ("failed", f"{record.name}的温度必须是数字")
        tval = float(temp)
        lo = float(attrs["min_temp"]) if _is_number(attrs.get("min_temp")) else 10.0
        hi = float(attrs["max_temp"]) if _is_number(attrs.get("max_temp")) else 40.0
        if tval < lo or tval > hi:
            return ("failed", f"{record.name}的温度超出范围，只能在 {_clean_number(lo)} 到 {_clean_number(hi)} 度之间")
        step = attrs.get("target_temp_step")
        if online and _is_number(step) and float(step) > 0:
            sval = float(step)
            steps = (tval - lo) / sval
            if abs(steps - round(steps)) > 1e-6:
                return ("failed", f"{record.name}的温度只能按 {_clean_number(sval)} 度一格来调")
        return None

    if service == "climate.set_hvac_mode":
        mode = data.get("hvac_mode")
        if not isinstance(mode, str) or not mode.strip():
            return ("failed", f"设置{record.name}模式需要说明要调到哪种模式")
        allowed = attrs.get("hvac_modes")
        if online and isinstance(allowed, list) and mode not in [str(m) for m in allowed]:
            return ("failed", f"{record.name}不支持这个运行模式")
        return None

    if service == "climate.set_fan_mode":
        mode = data.get("fan_mode")
        if not isinstance(mode, str) or not mode.strip():
            return ("failed", f"设置{record.name}风速需要说明要调到哪一档")
        allowed = attrs.get("fan_modes")
        if online and isinstance(allowed, list) and mode not in [str(m) for m in allowed]:
            return ("failed", f"{record.name}不支持这个风速档位")
        return None

    if service == "climate.set_swing_mode":
        mode = data.get("swing_mode")
        if not isinstance(mode, str) or not mode.strip():
            return ("failed", f"设置{record.name}摆风需要说明开关状态")
        allowed = attrs.get("swing_modes")
        if online and isinstance(allowed, list) and mode not in [str(m) for m in allowed]:
            return ("failed", f"{record.name}不支持这个摆风模式")
        return None

    if service == "climate.set_preset_mode":
        mode = data.get("preset_mode")
        allowed = attrs.get("preset_modes")
        if not isinstance(mode, str) or not mode.strip() or (online and mode not in [str(m) for m in allowed or []]):
            return ("failed", f"{record.name}没有这个功能")
        return None

    return ("failed", f"{record.name}不支持这项操作")


def _state_matches_target(
    service: str,
    data: dict[str, Any],
    ha_state_obj: dict[str, Any] | None,
    *,
    expected_state: str | None = None,
) -> bool:
    if _is_offline_state(ha_state_obj):
        return False
    assert ha_state_obj is not None
    state_str = str(ha_state_obj.get("state") or "").strip()
    state_low = state_str.lower()
    attrs = _get_attrs(ha_state_obj)

    if service == "light.toggle":
        if expected_state is None:
            return False
        return state_low == expected_state.lower()

    if service == "light.turn_on":
        if "brightness_pct" in data and float(data["brightness_pct"]) == 0:
            return state_low == "off" or (_is_number(attrs.get("brightness")) and float(attrs["brightness"]) == 0)
        if state_low != "on":
            return False
        if "brightness_pct" in data:
            if not _is_number(attrs.get("brightness")):
                return False
            actual_pct = _brightness_to_pct(attrs["brightness"])
            target_pct = int(round(float(data["brightness_pct"])))
            if abs(actual_pct - target_pct) > 1:
                return False
        if "color_temp_kelvin" in data:
            if not _is_number(attrs.get("color_temp_kelvin")):
                return False
            if abs(float(attrs["color_temp_kelvin"]) - float(data["color_temp_kelvin"])) > 50:
                return False
        if "effect" in data and str(attrs.get("effect") or "") != str(data["effect"]):
            return False
        return True

    if service in ("light.turn_off", "fan.turn_off", "switch.turn_off", "climate.turn_off"):
        return state_low == "off"

    if service in ("fan.turn_on", "switch.turn_on"):
        return state_low == "on"

    if service == "climate.turn_on":
        return state_low not in _OFFLINE_STATES and state_low != "off"

    if service == "cover.open_cover":
        pos = attrs.get("current_position", attrs.get("position"))
        return state_low == "open" or (_is_number(pos) and int(round(float(pos))) == 100)

    if service == "cover.close_cover":
        pos = attrs.get("current_position", attrs.get("position"))
        return state_low == "closed" or (_is_number(pos) and int(round(float(pos))) == 0)

    if service == "cover.set_cover_position":
        target_pos = float(data["position"])
        pos = attrs.get("current_position", attrs.get("position"))
        if _is_number(pos):
            return abs(float(pos) - target_pos) <= 1.0
        if target_pos == 0:
            return state_low == "closed"
        return False

    if service == "climate.set_temperature":
        actual = attrs.get("temperature")
        if not _is_number(actual):
            return False
        return abs(float(actual) - float(data["temperature"])) <= 0.1

    if service == "climate.set_hvac_mode":
        return state_low == str(data["hvac_mode"]).strip().lower()

    if service == "climate.set_fan_mode":
        actual = attrs.get("fan_mode")
        return actual is not None and str(actual) == str(data["fan_mode"])

    if service == "climate.set_swing_mode":
        actual = attrs.get("swing_mode")
        return actual is not None and str(actual) == str(data["swing_mode"])

    if service == "climate.set_preset_mode":
        actual = attrs.get("preset_mode")
        return actual is not None and str(actual) == str(data["preset_mode"])

    return False


def _build_partial_summary(controlled: list[dict[str, Any]], failed: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    if controlled:
        ok_names = [str(c.get("name") or "").strip() for c in controlled if c.get("name")]
        if ok_names:
            parts.append(f"已完成：{'、'.join(ok_names)}")
        else:
            parts.append(f"已完成 {len(controlled)} 项")
    fail_msgs = [str(f.get("message") or "").strip() for f in failed if f.get("message")]
    if fail_msgs:
        parts.append("；".join(fail_msgs))
    return "。".join(parts) + "。" if parts else "操作没有全部完成，请检查设备状态。"


# ---------------------------------------------------------------------------
# Live tool service
# ---------------------------------------------------------------------------


def _drying(entity_id: str, state_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Daikin's mould-proof option: after it is switched off the unit goes on blowing until it is dry inside."""
    own = entity_id.split(".", 1)[1]
    option = str((state_map.get(f"switch.{own}_mold_proof") or {}).get("state") or "")
    left = str((state_map.get(f"sensor.{own}_mold_proof_remaining") or {}).get("state") or "")
    minutes = round(float(left)) if left.replace(".", "", 1).isdigit() else 0
    return {
        **({"mold_proof": option} if option in ("on", "off") else {}),
        **({"dries_after_off": True} if option == "on" else {}),
        **({"drying_minutes": minutes} if minutes else {}),
    }


class HomeDeviceService:
    """Connects Butler's home_lookup and home_control tools to Home Assistant."""

    def __init__(
        self,
        *,
        ha_client: HAClient,
        device_store: HomeDeviceStore,
        backend: LiveBackend,
        confirm_timeout_seconds: float = DEFAULT_CONFIRM_TIMEOUT_SECONDS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        max_lookup_devices: int = 8,
    ) -> None:
        if confirm_timeout_seconds <= 0:
            raise ValueError("confirm_timeout_seconds must be positive")
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be positive")
        self.ha_client = ha_client
        self.device_store = device_store
        self.backend = backend
        self.confirm_timeout_seconds = float(confirm_timeout_seconds)
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.max_lookup_devices = max(1, int(max_lookup_devices))

    def _owner_names(self) -> dict[str, str]:
        reg = self.backend.person_registry
        people = getattr(reg, "people", None)
        if isinstance(people, dict):
            return {
                str(pid): str(rec.canonical_name)
                for pid, rec in people.items()
                if isinstance(rec, PersonRecord)
            }
        return {}

    def _fetch_single_state(self, entity_id: str) -> dict[str, Any] | None:
        try:
            return self.ha_client.get_state(entity_id)
        except HANotFoundError:
            return None

    def handle_home_lookup(self, args: dict[str, Any]) -> dict[str, Any]:
        person = resolve_caller_person(self.backend.person_registry, self.backend.caller)
        if person is None or person.role not in ("owner", "family"):
            return {
                "ok": False,
                "status": "denied",
                "error": "您没有权限查看家里的设备。",
            }

        room_q = str(args.get("room") or "").strip().lower()
        kind_q = str(args.get("kind") or "").strip().lower()
        name_q = str(args.get("name") or "").strip().lower()
        eid_q = str(args.get("entity_id") or "").strip().lower()

        def_room = str(self.backend.default_room() or "").strip()
        if room_q in _ROOM_SELF_ALIASES and def_room:
            room_q = def_room.lower()
        if kind_q in _KIND_QUERY_ALIASES:
            kind_q = _KIND_QUERY_ALIASES[kind_q]

        has_filter = any((room_q, kind_q, name_q, eid_q))

        try:
            raw_states = self.ha_client.get_states()
        except HAError as exc:
            logger.warning("home_lookup failed reading HA states: %s", exc)
            return {
                "ok": False,
                "status": "failed",
                "error": "暂时连不上家里的智能家居系统，查不到设备状态，请稍后再试。",
            }

        state_map = {
            str(s.get("entity_id") or "").strip().lower(): s
            for s in raw_states
            if isinstance(s, dict) and s.get("entity_id")
        }
        owner_names = self._owner_names()
        all_devices = self.device_store.list_devices()

        accessible: list[HomeDeviceRecord] = []
        matched_pairs: list[tuple[HomeDeviceRecord, dict[str, Any] | None]] = []
        unauthorized_hit = False

        for rec in all_devices:
            allowed = can_access_device(person, rec)
            if allowed:
                accessible.append(rec)

            rec_room_low = rec.room.lower()
            rec_name_low = rec.name.lower()
            aliases_text = " ".join(rec.aliases).lower()
            owner_text = owner_names.get(rec.owner_person_id, "").lower()
            kind_aliases_text = " ".join(_DEFAULT_KIND_ALIASES.get(rec.kind, ())).lower()

            room_match = (
                not room_q
                or room_q in rec_room_low
                or (bool(rec_room_low) and rec_room_low in room_q)
                or room_q in rec_name_low
                or (bool(owner_text) and room_q in owner_text)
            )
            kind_match = (
                not kind_q
                or kind_q in rec.kind
                or kind_q in rec.entity_id
                or kind_q in rec_name_low
                or kind_q in aliases_text
                or kind_q in kind_aliases_text
            )
            name_hay = f"{rec.name} {aliases_text} {rec.room} {rec.entity_id} {owner_text}"
            name_match = not name_q or _keywords_match(name_q, name_hay)
            eid_match = not eid_q or eid_q == rec.entity_id

            if room_match and kind_match and name_match and eid_match:
                if not allowed:
                    if has_filter:
                        unauthorized_hit = True
                    continue
                matched_pairs.append((rec, state_map.get(rec.entity_id)))

        res: dict[str, Any] = {"ok": True, "devices": []}
        if args.get("with_closed_rooms"):  # for the code, so a room that may not be used is not called unknown
            res["closed_rooms"] = [
                {"entity_id": r.entity_id, "name": r.name, "room": r.room, "room_aliases": list(r.room_aliases)}
                for r in all_devices
                if r.room and not can_access_device(person, r)
            ]
        if matched_pairs:
            def_room_low = def_room.lower()
            most = int(args.get("limit") or self.max_lookup_devices)
            if len(matched_pairs) > most:
                matched_pairs.sort(
                    key=lambda pair: (
                        0 if def_room_low and pair[0].room.lower() == def_room_low else 1,
                        pair[0].entity_id,
                    )
                )
                matched_pairs = matched_pairs[:most]
                res["truncated"] = True
                res["total_accessible"] = len(accessible)

            res["devices"] = [
                _format_device_item(
                    rec,
                    st,
                    owner_name=owner_names.get(rec.owner_person_id, ""),
                )
                for rec, st in matched_pairs
            ]
            for item in res["devices"]:
                if str(item.get("entity_id") or "").startswith("climate."):
                    item.update(_drying(item["entity_id"], state_map))

            if kind_q:
                matched_eids = {rec.entity_id for rec, _ in matched_pairs}
                matched_rooms = {rec.room for rec, _ in matched_pairs if rec.room}
                if 1 <= len(matched_rooms) <= 2:
                    companions = [
                        _format_device_item(
                            rec,
                            state_map.get(rec.entity_id),
                            owner_name=owner_names.get(rec.owner_person_id, ""),
                        )
                        for rec in accessible
                        if rec.entity_id not in matched_eids and rec.room in matched_rooms
                    ][:4]
                    if companions:
                        res["room_other_devices"] = companions

        elif unauthorized_hit:
            res["note"] = "您没有权限查看这个房间或设备（no access permission）。"

        elif has_filter and accessible:
            q_text = " ".join(p for p in (room_q, kind_q, name_q, eid_q) if p).strip()
            doc_texts = [
                f"{r.entity_id} {r.name} {' '.join(r.aliases)} {r.room} {r.domain} {' '.join(_DEFAULT_KIND_ALIASES.get(r.domain, ()))}"
                for r in accessible
            ]
            cos_scores: list[float] = [0.0] * len(accessible)
            embed_fn = self.backend.embed_fn
            if embed_fn is not None:
                try:
                    vecs = embed_fn([q_text, *doc_texts])
                    if len(vecs) == len(doc_texts) + 1:
                        qv = vecs[0]
                        cos_scores = [_cosine_vec(qv, dv) for dv in vecs[1:]]
                except Exception:
                    pass

            q_clean = "".join(ch for ch in q_text if ch not in _CJK_NOISE and ch not in " /|")
            q_bigrams = [q_clean[i : i + 2] for i in range(len(q_clean) - 1)] if len(q_clean) >= 2 else []
            scored: list[tuple[float, int, HomeDeviceRecord]] = []
            for idx, (rec, doc_t, cos_s) in enumerate(zip(accessible, doc_texts, cos_scores)):
                doc_low = doc_t.lower()
                lex_ratio = (
                    sum(1 for bg in q_bigrams if bg in doc_low) / len(q_bigrams)
                    if q_bigrams
                    else (1.0 if q_text in doc_low else 0.0)
                )
                if lex_ratio >= 0.2 or cos_s > 0.35:
                    scored.append((lex_ratio * 0.6 + cos_s, idx, rec))

            if scored:
                scored.sort(key=lambda x: x[0], reverse=True)
                res["devices"] = [
                    _format_device_item(
                        rec,
                        state_map.get(rec.entity_id),
                        owner_name=owner_names.get(rec.owner_person_id, ""),
                    )
                    for _, _, rec in scored[:5]
                ]
                res["retrieval_mode"] = "semantic_fallback"
            else:
                res["note"] = "没有找到符合条件的设备。"
                res["available_rooms"] = sorted({r.room for r in accessible if r.room})
                res["available_kinds"] = sorted({r.kind for r in accessible})

        if unauthorized_hit and res["devices"]:
            res["note"] = "部分匹配的设备因为没有权限，没有显示。"
        return res

    def _mold_switch(self, eid: str) -> HomeDeviceRecord | None:
        """The mould-proof switch belongs to its air conditioner: same room and same rights, in no list of devices."""
        if not (eid.startswith("switch.") and eid.endswith("_mold_proof")):
            return None
        unit = self.device_store.get_device(f"climate.{eid[len('switch.'):-len('_mold_proof')]}")
        return replace(unit, entity_id=eid, domain="switch", name=f"{unit.name}防霉", aliases=(), shown_as="") if unit else None

    def handle_home_control(self, args: dict[str, Any], check_only: bool = False) -> dict[str, Any]:
        """`check_only`: may this person do this, and can the devices? For orders that are carried out later."""
        targets = args.get("targets")
        if not isinstance(targets, list) or not targets:
            return {
                "ok": False,
                "status": "failed",
                "error": "没有指定要控制的设备。",
                "controlled": [],
                "failed": [{"outcome": "failed", "message": "没有指定要控制的设备"}],
            }

        person = resolve_caller_person(self.backend.person_registry, self.backend.caller)
        if person is None or person.role not in ("owner", "family"):
            return {
                "ok": False,
                "status": "failed",
                "error": "您没有权限控制家里的设备。",
                "controlled": [],
                "failed": [{"outcome": "denied", "message": "您没有权限控制家里的设备"}],
            }

        # Phase 1a: check allowlist, caller permission, and service whitelist for EVERY target.
        parsed_targets: list[tuple[int, HomeDeviceRecord, str, dict[str, Any]]] = []
        preflight_errors: list[dict[str, str]] = []
        for idx, raw_t in enumerate(targets):
            if not isinstance(raw_t, dict):
                preflight_errors.append({"outcome": "failed", "message": "设备控制参数格式不对"})
                continue
            eid = str(raw_t.get("entity_id") or "").strip().lower()
            service = str(raw_t.get("service") or "").strip().lower()
            raw_data = raw_t.get("data")
            if raw_data is None:
                data: dict[str, Any] = {}
            elif isinstance(raw_data, dict):
                data = dict(raw_data)
            else:
                preflight_errors.append({"outcome": "failed", "message": "设备控制参数格式不对"})
                continue

            rec = self.device_store.get_device(eid) or self._mold_switch(eid)
            if rec is None:
                preflight_errors.append({"outcome": "failed", "message": "没有找到这个设备，无法控制"})
                continue
            if not can_access_device(person, rec):
                preflight_errors.append(
                    {"outcome": "denied", "message": "没有权限控制这个房间或设备"}
                )
                continue
            if service not in WHITELISTED_SERVICES or service.split(".", 1)[0] != rec.domain:
                preflight_errors.append(
                    {"name": rec.name, "room": rec.room, "outcome": "failed", "message": f"{rec.name}不支持这项操作"}
                )
                continue
            parsed_targets.append((idx, rec, service, data))

        if preflight_errors:
            summary = _build_partial_summary([], preflight_errors)
            return {
                "ok": False,
                "status": "failed",
                "error": f"为了安全，本次没有执行任何操作。{summary}",
                "controlled": [],
                "failed": preflight_errors,
            }

        # Phase 1b: read initial state of each unique target entity (in parallel if multiple).
        unique_eids = list(dict.fromkeys(rec.entity_id for _, rec, _, _ in parsed_targets))
        initial_states: dict[str, dict[str, Any] | None] = {}
        try:
            if len(unique_eids) == 1:
                eid0 = unique_eids[0]
                initial_states[eid0] = self._fetch_single_state(eid0)
            else:
                with ThreadPoolExecutor(max_workers=min(len(unique_eids), 10)) as pool:
                    futures = {eid: pool.submit(self._fetch_single_state, eid) for eid in unique_eids}
                    for eid, fut in futures.items():
                        initial_states[eid] = fut.result()
        except HAError as exc:
            logger.warning("home_control preflight state read failed: %s", exc)
            return {
                "ok": False,
                "status": "failed",
                "error": "暂时连不上家里的智能家居系统，没有执行任何操作，请稍后再试。",
                "controlled": [],
                "failed": [{"outcome": "failed", "message": "连不上智能家居系统，未执行任何操作"}],
            }

        # Phase 1c: validate parameter types, supported capabilities, and value ranges for EVERY target.
        for _, rec, service, data in parsed_targets:
            err = _validate_target_data(rec, service, data, initial_states.get(rec.entity_id))
            if err is not None:
                outcome, msg = err
                preflight_errors.append({"name": rec.name, "room": rec.room, "outcome": outcome, "message": msg})

        if preflight_errors:
            summary = _build_partial_summary([], preflight_errors)
            return {
                "ok": False,
                "status": "failed",
                "error": f"参数检查未通过，本次没有执行任何操作。{summary}",
                "controlled": [],
                "failed": preflight_errors,
            }

        if check_only:
            return {"ok": True}

        # Phase 2: execute distinct entities concurrently; same entity stays sequential in order.
        grouped: dict[str, list[tuple[int, HomeDeviceRecord, str, dict[str, Any]]]] = {}
        for item in parsed_targets:
            grouped.setdefault(item[1].entity_id, []).append(item)

        def _run_entity_group(
            eid: str,
            items: list[tuple[int, HomeDeviceRecord, str, dict[str, Any]]],
        ) -> list[tuple[int, bool, dict[str, Any]]]:
            group_results: list[tuple[int, bool, dict[str, Any]]] = []
            for pos, (orig_idx, rec, service, data) in enumerate(items):
                if pos == 0:
                    cur_state = initial_states.get(eid)
                else:
                    try:
                        cur_state = self._fetch_single_state(eid)
                    except HAError as exc:
                        logger.warning("home_control follow-up state read failed for %s: %s", eid, exc)
                        group_results.append(
                            (
                                orig_idx,
                                False,
                                {
                                    "name": rec.name,
                                    "room": rec.room,
                                    "outcome": "failed",
                                    "message": f"{rec.name}状态读取失败",
                                },
                            )
                        )
                        continue

                if _is_offline_state(cur_state):
                    group_results.append(
                        (
                            orig_idx,
                            False,
                            {
                                "name": rec.name,
                                "room": rec.room,
                                "outcome": "offline",
                                "message": f"{rec.name}目前离线，无法控制",
                            },
                        )
                    )
                    continue

                assert cur_state is not None
                cur_state_str = str(cur_state.get("state") or "")
                expected_toggle = (
                    ("off" if cur_state_str.lower() == "on" else "on")
                    if service == "light.toggle"
                    else None
                )

                if service != "light.toggle" and _state_matches_target(service, data, cur_state):
                    group_results.append(
                        (
                            orig_idx,
                            True,
                            {
                                "entity_id": rec.entity_id,
                                "name": rec.name,
                                "room": rec.room,
                                "service": service,
                                "state": cur_state_str,
                                "data": data,
                                "outcome": "already",
                                "message": f"{rec.name}本来就已经是这个状态",
                            },
                        )
                    )
                    continue

                domain, svc_name = service.split(".", 1)
                svc_payload = dict(data)
                svc_payload["entity_id"] = rec.entity_id
                t0 = time.monotonic()
                try:
                    self.ha_client.call_service(domain, svc_name, svc_payload)
                except HAConnectionError as exc:
                    # The command may have arrived although the answer did not: let the device state decide.
                    logger.warning("home_control got no answer for %s %s: %s", eid, service, exc)
                except HAError as exc:
                    logger.warning("home_control call_service failed for %s %s: %s", eid, service, exc)
                    group_results.append(
                        (
                            orig_idx,
                            False,
                            {
                                "name": rec.name,
                                "room": rec.room,
                                "outcome": "failed",
                                "message": f"{rec.name}操作失败",
                            },
                        )
                    )
                    continue

                deadline = t0 + self.confirm_timeout_seconds
                matched_state: dict[str, Any] | None = None
                last_saw_offline = False
                while True:
                    try:
                        polled = self._fetch_single_state(eid)
                        last_saw_offline = _is_offline_state(polled)
                        if _state_matches_target(service, data, polled, expected_state=expected_toggle):
                            matched_state = polled
                            break
                    except HAError as exc:
                        logger.warning("home_control poll failed for %s: %s", eid, exc)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(self.poll_interval_seconds, remaining))

                elapsed = time.monotonic() - t0
                if matched_state is not None:
                    logger.info(
                        "home_control confirmed: entity_id=%s service=%s elapsed=%.3fs",
                        rec.entity_id,
                        service,
                        elapsed,
                    )
                    group_results.append(
                        (
                            orig_idx,
                            True,
                            {
                                "entity_id": rec.entity_id,
                                "name": rec.name,
                                "room": rec.room,
                                "service": service,
                                "state": str(matched_state.get("state") or ""),
                                "data": data,
                                "outcome": "done",
                                "message": f"{rec.name}已操作完成",
                                "elapsed_seconds": round(elapsed, 3),
                            },
                        )
                    )
                elif last_saw_offline:
                    logger.warning(
                        "home_control offline after %.3fs: entity_id=%s service=%s",
                        elapsed,
                        rec.entity_id,
                        service,
                    )
                    group_results.append(
                        (
                            orig_idx,
                            False,
                            {
                                "name": rec.name,
                                "room": rec.room,
                                "outcome": "offline",
                                "message": f"{rec.name}目前离线，无法确认是否生效",
                            },
                        )
                    )
                else:
                    logger.warning(
                        "home_control unconfirmed after %.3fs: entity_id=%s service=%s",
                        elapsed,
                        rec.entity_id,
                        service,
                    )
                    group_results.append(
                        (
                            orig_idx,
                            False,
                            {
                                "name": rec.name,
                                "room": rec.room,
                                "outcome": "unconfirmed",
                                "message": f"{rec.name}指令已发出，但没有反应，不确定是否生效",
                            },
                        )
                    )
            return group_results

        collected: list[tuple[int, bool, dict[str, Any]]] = []
        if len(grouped) == 1:
            eid0, grp0 = next(iter(grouped.items()))
            collected.extend(_run_entity_group(eid0, grp0))
        else:
            with ThreadPoolExecutor(max_workers=min(len(grouped), 10)) as pool:
                futs = [pool.submit(_run_entity_group, eid, items) for eid, items in grouped.items()]
                for fut in futs:
                    collected.extend(fut.result())

        collected.sort(key=lambda triple: triple[0])
        controlled = [entry for _, ok_flag, entry in collected if ok_flag]
        failed = [entry for _, ok_flag, entry in collected if not ok_flag]

        if not failed:
            return {"ok": True, "controlled": controlled}

        if controlled:
            status = "partial"
        elif all(f.get("outcome") == "unconfirmed" for f in failed):
            status = "unconfirmed"
        else:
            status = "failed"

        return {
            "ok": False,
            "status": status,
            "error": _build_partial_summary(controlled, failed),
            "controlled": controlled,
            "failed": failed,
        }

    def readback_home_control(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        _ = args
        controlled = result.get("controlled")
        if not isinstance(controlled, list) or not controlled:
            return False
        for entry in controlled:
            if not isinstance(entry, dict):
                return False
            if entry.get("outcome") not in ("done", "already"):
                return False
        unique_eids = list(
            dict.fromkeys(str(e.get("entity_id") or "").strip().lower() for e in controlled if e.get("entity_id"))
        )
        if not unique_eids:
            return False

        # For multi-target commands on the same entity, check the last target per field/state.
        latest_states: dict[str, dict[str, Any] | None] = {}
        try:
            for eid in unique_eids:
                latest_states[eid] = self._fetch_single_state(eid)
        except HAError:
            return False

        last_by_eid: dict[str, dict[str, Any]] = {}
        for entry in controlled:
            eid = str(entry.get("entity_id") or "").strip().lower()
            if eid:
                last_by_eid[eid] = entry

        for eid, entry in last_by_eid.items():
            svc = str(entry.get("service") or "").strip().lower()
            data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
            expected_state = str(entry.get("state") or "") if svc == "light.toggle" else None
            if not _state_matches_target(svc, data, latest_states.get(eid), expected_state=expected_state):
                return False
        return True


def register_home_device_tools(backend: LiveBackend, service: HomeDeviceService) -> None:
    """Register live home_lookup and home_control handlers on LiveBackend."""
    backend.device_store = service.device_store  # for each person's own words for devices
    backend.register("home_lookup", service.handle_home_lookup, mutates=False)
    backend.register(
        "home_control",
        service.handle_home_control,
        mutates=True,
        readback=service.readback_home_control,
    )
