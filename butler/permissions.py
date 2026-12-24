"""Role x tool x action permission table stored in SQLite for Butler."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

# Every tool the permission table knows, with its actions; an empty tuple means the tool has only one.
TOOL_ACTIONS: dict[str, tuple[str, ...]] = {
    "home_lookup": (),
    "home_control": (),
    "vault_find": (),
    "vault_send": (),
    "vault_manage": ("delete", "restore", "update"),
    "calendar_manage": ("list", "create", "update", "delete", "restore"),
    "reminder_manage": ("list", "create", "update", "cancel", "restore"),
    "relay_message": (),
    "pending_answer": ("confirm", "decline", "undo", "repoll"),
    "feedback_save": (),
    "automation_manage": ("list", "enable", "disable", "update", "delete"),
    "automation_propose": (),
    "vault_save": (),
    "weather_ask": (),
    "location_ask": (),
    "profile_ask": (),
    "list_manage": ("list", "add", "done", "remove"),
    "memory_manage": ("search", "list", "save", "update", "delete", "restore"),
    "history_search": (),
    "visitor_pass_manage": ("list", "issue", "change", "revoke"),
    "access_manage": ("list", "grant_request", "grant_revoke", "set_role", "set_location_policy", "set_house_notice"),
    "config_propose": ("list", "set", "delete", "restore"),
    "owner_alert": (),
    "visitor_manage": ("reply", "block", "unblock"),
    "camera_ask": (),
    "settings_manage": ("list", "access", "notice", "location", "room"),
    "consent_answer": (),
}

# Actions a tool got after it was first seeded.
_ADDED_ACTIONS = (("visitor_pass_manage", "change"), ("access_manage", "set_house_notice"), ("settings_manage", "access"))

_OWNER_ONLY = frozenset({("visitor_manage", "block"), ("visitor_manage", "unblock")})


def extract_tool_action(tool_name: str, args: dict[str, Any] | None) -> str:
    """Return the normalized action argument for tools that define one, else empty string."""
    if tool_name in TOOL_ACTIONS and not TOOL_ACTIONS[tool_name]:
        return ""
    return str((args if isinstance(args, dict) else {}).get("action") or "").strip()


def default_permission_rows() -> list[tuple[str, str, str, int]]:
    """Build default (role, tool, action, allowed) rows for all currently known tools."""
    rows: list[tuple[str, str, str, int]] = []
    for tool_name, actions in TOOL_ACTIONS.items():
        for act in actions or ("",):
            rows.append(("owner", tool_name, act, 1))
            if tool_name != "access_manage" and (tool_name, act) not in _OWNER_ONLY:
                rows.append(("family", tool_name, act, 1))
    # security gets no allowed entries by default.
    return rows


_DEFAULT_ALLOWED_SET: frozenset[tuple[str, str, str]] = frozenset(
    (role, tool, action) for role, tool, action, allowed in default_permission_rows() if allowed == 1
)


def is_default_allowed(role: str, tool_name: str, action: str = "") -> bool:
    """Check against in-memory default rules when no PermissionStore is attached."""
    norm_role = str(role or "").strip().lower()
    norm_tool = str(tool_name or "").strip()
    norm_action = str(action or "").strip()
    return (norm_role, norm_tool, norm_action) in _DEFAULT_ALLOWED_SET


class PermissionStore:
    """Thread-safe SQLite store for role x tool x action permissions."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        assert self._conn is not None
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS role_permissions (
                role TEXT NOT NULL,
                tool TEXT NOT NULL,
                action TEXT NOT NULL,
                allowed INTEGER NOT NULL CHECK(allowed IN (0, 1)),
                PRIMARY KEY (role, tool, action)
            );
            CREATE TABLE IF NOT EXISTS permission_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        # A tool that came with a later version gets its defaults too; permissions taken away stay away.
        known = {row["key"] for row in self._conn.execute("SELECT key FROM permission_meta")}
        had = {row["tool"] for row in self._conn.execute("SELECT DISTINCT tool FROM role_permissions")}
        new = {tool for tool in TOOL_ACTIONS if f"seeded:{tool}" not in known and not ("defaults_seeded" in known and tool in had)}
        self._conn.executemany(
            "INSERT OR IGNORE INTO role_permissions (role, tool, action, allowed) VALUES (?, ?, ?, ?)",
            [
                row
                for row in default_permission_rows()
                if row[1] in new or (row[1:3] in _ADDED_ACTIONS and f"seeded:{row[1]}.{row[2]}" not in known)
            ],
        )
        self._conn.executemany(
            "INSERT OR REPLACE INTO permission_meta (key, value) VALUES (?, '1')",
            [("defaults_seeded",), *((f"seeded:{tool}",) for tool in TOOL_ACTIONS), *((f"seeded:{t}.{a}",) for t, a in _ADDED_ACTIONS)],
        )
        self._conn.commit()

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("权限数据库已经关闭。")
        return self._conn

    def is_allowed(self, role: str, tool: str, action: str = "") -> bool:
        """Return True only when an explicit allowed=1 row matches; missing means deny."""
        norm_role = str(role or "").strip().lower()
        norm_tool = str(tool or "").strip()
        norm_action = str(action or "").strip()
        if not norm_role or not norm_tool:
            return False
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                """
                SELECT allowed FROM role_permissions
                WHERE role = ? AND tool = ? AND action = ?
                """,
                (norm_role, norm_tool, norm_action),
            ).fetchone()
            return bool(row is not None and int(row["allowed"]) == 1)

    def set_permission(self, role: str, tool: str, action: str, allowed: bool) -> None:
        norm_role = str(role or "").strip().lower()
        norm_tool = str(tool or "").strip()
        norm_action = str(action or "").strip()
        if not norm_role or not norm_tool:
            raise ValueError("role 和 tool 不能为空。")
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                """
                INSERT OR REPLACE INTO role_permissions (role, tool, action, allowed)
                VALUES (?, ?, ?, ?)
                """,
                (norm_role, norm_tool, norm_action, 1 if allowed else 0),
            )
            conn.commit()

    def remove_permission(self, role: str, tool: str, action: str) -> bool:
        norm_role = str(role or "").strip().lower()
        norm_tool = str(tool or "").strip()
        norm_action = str(action or "").strip()
        with self._lock:
            conn = self._conn_or_raise()
            cur = conn.execute(
                "DELETE FROM role_permissions WHERE role = ? AND tool = ? AND action = ?",
                (norm_role, norm_tool, norm_action),
            )
            conn.commit()
            return cur.rowcount > 0

    def list_permissions(self, role: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_raise()
            if role is not None:
                norm_role = str(role or "").strip().lower()
                rows = conn.execute(
                    """
                    SELECT role, tool, action, allowed
                    FROM role_permissions
                    WHERE role = ?
                    ORDER BY tool ASC, action ASC
                    """,
                    (norm_role,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT role, tool, action, allowed
                    FROM role_permissions
                    ORDER BY role ASC, tool ASC, action ASC
                    """
                ).fetchall()
            return [
                {
                    "role": str(r["role"]),
                    "tool": str(r["tool"]),
                    "action": str(r["action"]),
                    "allowed": bool(int(r["allowed"]) == 1),
                }
                for r in rows
            ]

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> PermissionStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
