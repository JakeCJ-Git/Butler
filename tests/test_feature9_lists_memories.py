"""Tests for Feature 9: family lists, private/family memories, and verbatim feedback."""

from __future__ import annotations

import io
import json
import re
import sqlite3
import tempfile
import threading
import unittest
from types import SimpleNamespace
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from butler import admin, app
from butler.backend import LiveBackend
from butler.feedback import FeedbackStore, register_feedback_tool
from butler.identity import PeopleStore, PersonRegistry
from butler.agent_tools import ButlerTools
from butler.lists import VALID_BOARDS, ListStore, register_list_tool
from butler.memories import (
    MemoryStore,
    detect_secret_reason,
    is_secret_value,
    nearest,
    register_memory_tool,
)
from butler.permissions import PermissionStore
from butler.reminders import TZ_PLUS8
from butler.voice import TranscriptResult

_LATIN_RE = re.compile(r"[A-Za-z]")


def _dt(y: int, m: int, d: int, hh: int = 10, mm: int = 30) -> datetime:
    return datetime(y, m, d, hh, mm, 0, tzinfo=TZ_PLUS8)


class _FakeClock:
    def __init__(self, start: datetime) -> None:
        self._lock = threading.Lock()
        self._now = start.astimezone(TZ_PLUS8)

    def __call__(self) -> datetime:
        with self._lock:
            return self._now

    def set(self, dt: datetime) -> None:
        with self._lock:
            self._now = dt.astimezone(TZ_PLUS8)

    def advance(self, **kwargs: Any) -> datetime:
        with self._lock:
            self._now = self._now + timedelta(**kwargs)
            return self._now


class _FakeWahaClient:
    def send_text(self, chat_id: str, text: str) -> dict[str, Any]:
        return {"ok": True}

    def start_typing(self, chat_id: str) -> None:
        return None

    def stop_typing(self, chat_id: str) -> None:
        return None


class _StubSTT:
    def transcribe_bytes(self, data: bytes, suffix: str = ".ogg") -> TranscriptResult:
        return TranscriptResult(
            text="测试",
            language="zh",
            language_probability=1.0,
            duration_s=0.5,
            latency_ms=1.0,
            model_name="stub",
        )


def _setup_household(db_path: Path) -> tuple[PeopleStore, PersonRegistry, PermissionStore]:
    people = PeopleStore(db_path)
    people.add_person("p_owner", "屋主甲", "owner")
    people.bind("601000000001@c.us", "p_owner")
    people.add_person("p_fam", "家人乙", "family")
    people.bind("601000000002@c.us", "p_fam")
    people.add_person("p_sec", "保安丙", "security")
    people.bind("601000000003@c.us", "p_sec")
    registry = PersonRegistry(people_store=people, sqlite_path=db_path)
    perms = PermissionStore(db_path)
    return people, registry, perms


def _run_admin(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = admin.main(argv)
    return code, out.getvalue(), err.getvalue()


class TestFamilyLists(unittest.TestCase):
    def _make_env(self, start: datetime | None = None) -> dict[str, Any]:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db_path = Path(td.name) / "butler.db"
        clock = _FakeClock(start or _dt(2026, 6, 15, 9, 15))
        people, registry, perms = _setup_household(db_path)
        self.addCleanup(people.close)
        self.addCleanup(registry.close)
        self.addCleanup(perms.close)
        store = ListStore(db_path, now_fn=clock)
        self.addCleanup(store.close)
        backend = LiveBackend(
            caller="屋主甲",
            chat_type="dm",
            chat_id="601000000001@c.us",
            person_registry=registry,
            permission_store=perms,
        )
        register_list_tool(backend, store)
        return {
            "db_path": db_path,
            "clock": clock,
            "registry": registry,
            "perms": perms,
            "store": store,
            "backend": backend,
        }

    def test_all_six_boards_shared_between_owner_and_family_with_who_and_when(self) -> None:
        env = self._make_env(_dt(2026, 6, 15, 9, 15))
        backend: LiveBackend = env["backend"]
        clock: _FakeClock = env["clock"]

        for idx, board in enumerate(VALID_BOARDS, 1):
            res_add = backend.execute("list_manage", {"board": board, "action": "add", "text": f"测试项目{idx}"})
            self.assertIs(res_add["ok"], True, board)
            self.assertEqual(res_add["added"][0]["added_by"], "屋主甲")
            self.assertEqual(res_add["added"][0]["when"], "今天 09:15")
            self.assertRegex(res_add["added"][0]["item_id"], r"^l\d+$")

        # Next day, family member sees owner's entries with spoken Chinese date "昨天 09:15"
        clock.set(_dt(2026, 6, 16, 10, 0))
        backend.caller = "家人乙"
        backend.chat_id = "601000000002@c.us"
        for idx, board in enumerate(VALID_BOARDS, 1):
            listed = backend.execute("list_manage", {"board": board, "action": "list"})
            self.assertIs(listed["ok"], True)
            self.assertEqual(len(listed["items"]), 1)
            self.assertEqual(listed["items"][0]["text"], f"测试项目{idx}")
            self.assertEqual(listed["items"][0]["added_by"], "屋主甲")
            self.assertEqual(listed["items"][0]["when"], "6月15日（周一） 09:15")

        # Family member adds item -> owner sees it
        res_fam = backend.execute("list_manage", {"board": "shopping", "action": "add", "text": ["牛奶", "鸡蛋", "面包"]})
        self.assertIs(res_fam["ok"], True)
        self.assertEqual([x["text"] for x in res_fam["added"]], ["牛奶", "鸡蛋", "面包"])
        self.assertEqual(len(res_fam["items"]), 3)
        self.assertIn("牛奶", res_fam["message"])
        self.assertIn("鸡蛋", res_fam["message"])
        self.assertIn("面包", res_fam["message"])

        backend.caller = "屋主甲"
        backend.chat_id = "601000000001@c.us"
        listed_shop = backend.execute("list_manage", {"board": "shopping", "action": "list"})
        self.assertEqual([x["text"] for x in listed_shop["items"]], ["测试项目2", "牛奶", "鸡蛋", "面包"])

    def test_duplicate_open_entry_and_readd_after_done(self) -> None:
        env = self._make_env()
        backend: LiveBackend = env["backend"]

        first = backend.execute("list_manage", {"board": "shopping", "action": "add", "text": "全脂牛奶"})
        self.assertIs(first["ok"], True)
        self.assertIs(first["already_exists"], False)
        first_id = first["item"]["item_id"]

        dup = backend.execute("list_manage", {"board": "shopping", "action": "add", "text": "  全脂牛奶。 "})
        self.assertIs(dup["ok"], True)
        self.assertIs(dup["already_exists"], True)
        self.assertEqual(dup["added"], [])
        self.assertEqual(len(dup["existing"]), 1)
        self.assertEqual(dup["existing"][0]["item_id"], first_id)
        self.assertIn("没有重复添加", dup["message"])

        # Mark done -> re-adding creates a new open entry
        done_res = backend.execute("list_manage", {"board": "shopping", "action": "done", "item_id": first_id})
        self.assertIs(done_res["ok"], True)
        again = backend.execute("list_manage", {"board": "shopping", "action": "add", "text": "全脂牛奶"})
        self.assertIs(again["ok"], True)
        self.assertIs(again["already_exists"], False)
        self.assertNotEqual(again["item"]["item_id"], first_id)

        listed = backend.execute("list_manage", {"board": "shopping", "action": "list"})
        self.assertEqual(len(listed["items"]), 1)
        self.assertEqual(len(listed["done_items"]), 1)

    def test_only_an_id_or_the_whole_name_picks_an_entry(self) -> None:
        env = self._make_env()
        backend: LiveBackend = env["backend"]

        backend.execute("list_manage", {"board": "shopping", "action": "add", "text": ["苹果", "香蕉", "苹果醋"]})
        listed = backend.execute("list_manage", {"board": "shopping", "action": "list"})
        ids = [x["item_id"] for x in listed["items"]]
        self.assertEqual(len(ids), 3)

        # Missing item_id or words -> not_found
        miss_id = backend.execute("list_manage", {"board": "shopping", "action": "done", "item_id": "l999"})
        self.assertIs(miss_id["ok"], False)
        self.assertEqual(miss_id["status"], "not_found")
        self.assertIsNone(_LATIN_RE.search(miss_id["error"]))

        miss_word = backend.execute("list_manage", {"board": "shopping", "action": "remove", "text": "不存在的东西"})
        self.assertIs(miss_word["ok"], False)
        self.assertEqual(miss_word["status"], "not_found")

        part = backend.execute("list_manage", {"board": "shopping", "action": "done", "text": "果"})
        self.assertEqual(part["status"], "not_found")
        self.assertEqual(len(env["store"].list_items("shopping")[0]), 3)

        rm1 = backend.execute("list_manage", {"board": "shopping", "action": "remove", "item_id": ids[0]})
        self.assertIs(rm1["ok"], True)
        done = backend.execute("list_manage", {"board": "shopping", "action": "done", "text": "香蕉"})
        self.assertEqual((done["item_id"], done["item"]["text"]), (ids[1], "香蕉"))
        gone = backend.execute("list_manage", {"board": "shopping", "action": "remove", "text": "香蕉"})
        self.assertEqual(gone["removed"]["text"], "香蕉")

    def test_one_entry_per_thing_is_never_taken_apart(self) -> None:
        backend: LiveBackend = self._make_env()["backend"]
        things = ["和妈妈吃饭", "温和洗面奶", "bread and butter pudding", " 和妈妈吃饭。 "]
        added = backend.execute("list_manage", {"board": "todo", "action": "add", "text": things})
        self.assertEqual([x["text"] for x in added["added"]], ["和妈妈吃饭", "温和洗面奶", "bread and butter pudding"])

    def test_the_model_chooses_from_the_numbered_entries(self) -> None:
        env = self._make_env()
        tools = ButlerTools(env["backend"], env["clock"])
        tools.run("list", {"action": "add", "board": "shopping", "things": ["牛奶", "鸡蛋", "面包"]}, {})

        def offered(slot: str) -> list[str]:
            tool = next(t for t in tools.available() if t["name"] == "list")
            return tool["input_schema"]["properties"][slot]["items"]["enum"]

        numbered = ["购物清单第1项：牛奶", "购物清单第2项：鸡蛋", "购物清单第3项：面包"]
        self.assertEqual(offered("keep"), numbered)
        self.assertEqual(offered("which"), [*numbered, "全部", "没有这一样"])
        missing = tools.run("list", {"action": "done", "which": ["没有这一样"]}, {})
        self.assertIs(missing["ok"], False)
        self.assertEqual(len(env["store"].list_items("shopping")[0]), 3)
        rest = tools.run("list", {"action": "done", "board": "shopping", "which": ["全部"], "keep": [numbered[2]]}, {})
        self.assertEqual(rest["things"], ["牛奶", "鸡蛋"])
        self.assertEqual([r["text"] for r in env["store"].list_items("shopping")[0]], ["面包"])

    def test_restart_persistence_and_readback_unconfirmed(self) -> None:
        env = self._make_env(_dt(2026, 6, 15, 8, 0))
        db_path: Path = env["db_path"]
        backend: LiveBackend = env["backend"]

        res = backend.execute("list_manage", {"board": "todo", "action": "add", "text": "修阳台水龙头"})
        self.assertIs(res["ok"], True)
        iid = res["item"]["item_id"]

        # Simulate restart by opening a new ListStore on the same SQLite file
        store2 = ListStore(db_path, now_fn=env["clock"])
        self.addCleanup(store2.close)
        open_rows, _ = store2.list_items("todo")
        self.assertEqual(len(open_rows), 1)
        self.assertEqual(open_rows[0]["item_id"], iid)
        self.assertEqual(open_rows[0]["text"], "修阳台水龙头")

        # Tamper readback: return fake ok without inserting row -> LiveBackend returns unconfirmed
        def _fake_add(args: dict[str, Any]) -> dict[str, Any]:
            return {
                "ok": True,
                "board": "todo",
                "action": "add",
                "added": [{"item_id": "l999", "text": "假数据"}],
                "existing": [],
            }

        handler = register_list_tool(backend, store2)
        backend.register("list_manage", _fake_add, read_actions=("list",), readback=handler.readback)
        unconf = backend.execute("list_manage", {"board": "todo", "action": "add", "text": "假数据"})
        self.assertIs(unconf["ok"], False)
        self.assertEqual(unconf["status"], "unconfirmed")
        self.assertIsNone(_LATIN_RE.search(unconf["error"]))

    def test_concurrent_writers_lose_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "butler.db"
            s1 = ListStore(db_path, now_fn=_FakeClock(_dt(2026, 6, 15, 9, 0)))
            s2 = ListStore(db_path, now_fn=_FakeClock(_dt(2026, 6, 15, 9, 0)))
            try:
                barrier = threading.Barrier(2)
                errors: list[BaseException] = []

                def writer(store: ListStore, prefix: str, pid: str, name: str) -> None:
                    try:
                        barrier.wait(timeout=3.0)
                        for i in range(20):
                            store.add_items(
                                board="shopping",
                                texts=[f"{prefix}{i}"],
                                note="",
                                added_by_id=pid,
                                added_by_name=name,
                            )
                    except BaseException as exc:
                        errors.append(exc)

                t1 = threading.Thread(target=writer, args=(s1, "甲项", "p_owner", "屋主甲"))
                t2 = threading.Thread(target=writer, args=(s2, "乙项", "p_fam", "家人乙"))
                t1.start()
                t2.start()
                t1.join(timeout=10.0)
                t2.join(timeout=10.0)
                self.assertEqual(errors, [])

                open_rows, _ = s1.list_items("shopping")
                self.assertEqual(len(open_rows), 40)
            finally:
                s1.close()
                s2.close()


class TestMemories(unittest.TestCase):
    def _make_env(self, start: datetime | None = None) -> dict[str, Any]:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db_path = Path(td.name) / "butler.db"
        clock = _FakeClock(start or _dt(2026, 6, 15, 14, 20))
        people, registry, perms = _setup_household(db_path)
        self.addCleanup(people.close)
        self.addCleanup(registry.close)
        self.addCleanup(perms.close)
        store = MemoryStore(db_path, now_fn=clock)
        self.addCleanup(store.close)
        backend = LiveBackend(
            caller="屋主甲",
            chat_type="dm",
            chat_id="601000000001@c.us",
            person_registry=registry,
            permission_store=perms,
        )
        register_memory_tool(backend, store)
        return {
            "db_path": db_path,
            "clock": clock,
            "registry": registry,
            "perms": perms,
            "store": store,
            "backend": backend,
        }

    def test_private_default_and_strict_isolation_even_from_house_owner(self) -> None:
        env = self._make_env()
        backend: LiveBackend = env["backend"]

        # Family member saves without stated visibility -> private by default
        backend.caller = "家人乙"
        backend.chat_id = "601000000002@c.us"
        saved_fam = backend.execute("memory_manage", {"action": "save", "text": "蓝色笔记本放在书架第二层"})
        self.assertIs(saved_fam["ok"], True)
        self.assertEqual(saved_fam["visibility"], "private")
        mid_fam = saved_fam["memory_id"]
        self.assertEqual(saved_fam["memory"]["when"], "今天 14:20")

        # Family member saves a family memory
        saved_shared = backend.execute(
            "memory_manage",
            {"action": "save", "visibility": "family", "text": "客厅备用钥匙在鞋柜抽屉"},
        )
        self.assertIs(saved_shared["ok"], True)
        self.assertEqual(saved_shared["visibility"], "family")

        # House owner in DM cannot see, search, update, delete, or restore family member's private memory!
        backend.caller = "屋主甲"
        backend.chat_id = "601000000001@c.us"
        owner_list = backend.execute("memory_manage", {"action": "list"})
        self.assertEqual([m["text"] for m in owner_list["memories"]], ["客厅备用钥匙在鞋柜抽屉"])
        owner_search = backend.execute("memory_manage", {"action": "search", "query": "笔记本 书架"})
        self.assertNotIn(mid_fam, [m["memory_id"] for m in owner_search["memories"]])
        for act in ("update", "delete", "restore"):
            kwargs: dict[str, Any] = {"action": act, "memory_id": mid_fam}
            if act == "update":
                kwargs["text"] = "想偷改"
            res = backend.execute("memory_manage", kwargs)
            self.assertIs(res["ok"], False)
            self.assertEqual(res["status"], "not_found")
            self.assertIsNone(_LATIN_RE.search(res["error"]))

    def test_group_chat_uses_only_family_memories_and_says_so(self) -> None:
        env = self._make_env()
        backend: LiveBackend = env["backend"]

        # Owner saves a private memory and a family memory in DM
        priv = backend.execute("memory_manage", {"action": "save", "text": "我的私人备忘是周三去看牙医"})
        self.assertIs(priv["ok"], True)
        priv_id = priv["memory_id"]
        fam = backend.execute(
            "memory_manage",
            {"action": "save", "visibility": "family", "text": "周五晚上全家一起吃火锅"},
        )
        self.assertIs(fam["ok"], True)

        # In group chat, even the owner does NOT see their own private memory
        backend.chat_type = "group"
        backend.chat_id = "120363000000000001@g.us"
        grp_list = backend.execute("memory_manage", {"action": "list"})
        self.assertIs(grp_list["ok"], True)
        self.assertEqual(grp_list["scope"], "family_only")
        self.assertIn("群聊", grp_list["note"])
        self.assertEqual([m["text"] for m in grp_list["memories"]], ["周五晚上全家一起吃火锅"])

        grp_search = backend.execute("memory_manage", {"action": "search", "query": "牙医"})
        self.assertNotIn(priv_id, [m["memory_id"] for m in grp_search["memories"]])
        self.assertEqual(grp_search["scope"], "family_only")
        self.assertIn("群聊", grp_search["note"])

        # Explicit visibility="private" in group is refused
        grp_priv_save = backend.execute(
            "memory_manage",
            {"action": "save", "visibility": "private", "text": "私密内容"},
        )
        self.assertIs(grp_priv_save["ok"], False)
        self.assertEqual(grp_priv_save["status"], "no_permission")

        # Save without visibility in group saves as family and explicitly notes it
        grp_default_save = backend.execute("memory_manage", {"action": "save", "text": "周末记得给花浇水"})
        self.assertIs(grp_default_save["ok"], True)
        self.assertEqual(grp_default_save["visibility"], "family")
        self.assertEqual(grp_default_save["scope"], "family_only")
        self.assertIn("家庭共享", grp_default_save["note"])

        # Deleting/updating own private memory by ID in group is refused
        grp_del_priv = backend.execute("memory_manage", {"action": "delete", "memory_id": priv_id})
        self.assertIs(grp_del_priv["ok"], False)
        self.assertEqual(grp_del_priv["status"], "no_permission")

    def test_search_gives_the_entries_to_read_and_only_a_long_list_is_narrowed(self) -> None:
        env = self._make_env()
        backend: LiveBackend = env["backend"]
        for i in range(20):
            backend.execute("memory_manage", {"action": "save", "text": f"第{i}件事"})
        asked = {"action": "search", "query": "第3件事"}
        self.assertEqual(len(backend.execute("memory_manage", asked)["memories"]), 20)

        backend.embed_fn = lambda texts: [[1.0, 0.0] if "3" in t else [0.0, 1.0] for t in texts]
        near = [m["text"] for m in backend.execute("memory_manage", asked)["memories"]]
        self.assertEqual(len(near), 15)
        self.assertLessEqual({"第3件事", "第13件事"}, set(near))
        self.assertEqual(nearest("第3件事", ["甲", "乙"], backend.embed_fn), [0, 1])

    def test_secret_value_form_refusal_and_benign_allowed(self) -> None:
        env = self._make_env()
        backend: LiveBackend = env["backend"]

        secrets = [
            "4111 1111 1111 1111",
            "4222-3333-4444-5555",
            "Ab3$xY9!q",
            "pass!234",
            "Abc12def34",
            "0123456789abcdef0123456789abcdef",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123456",
            "sk-1234567890abcdefghijklmnop",
            "-----BEGIN RSA PRIVATE KEY-----",
            "https://user:secretpass@example.com/api",
        ]
        for val in secrets:
            with self.subTest(secret=val):
                self.assertIsNotNone(detect_secret_reason(val))
                res = backend.execute("memory_manage", {"action": "save", "text": f"记一下 {val}"})
                self.assertIs(res["ok"], False)
                self.assertEqual(res["status"], "failed")
                self.assertIsNone(_LATIN_RE.search(res["error"]))
                self.assertIn("安全", res["error"])

        # Updating an existing safe memory into a secret must also be refused
        safe = backend.execute("memory_manage", {"action": "save", "text": "银行卡账单每月十号出"})
        self.assertIs(safe["ok"], True)
        mid = safe["memory_id"]
        upd_bad = backend.execute("memory_manage", {"action": "update", "memory_id": mid, "text": "4111 1111 1111 1111"})
        self.assertIs(upd_bad["ok"], False)
        self.assertIn("安全", upd_bad["error"])

        # Benign non-secrets must be allowed
        benign = [
            "银行卡账单每月十号提醒检查",
            "邮箱是 example.user@domain.com",
            "网站 https://example.com/docs/help",
            "家里买了 iPhone15Pro",
            "路由器型号是 Home5G",
            "电话 012-3456789",
            "租金 RM1200.50",
            "预约 2026-06-20T14:00:00+08:00",
        ]
        for val in benign:
            with self.subTest(benign=val):
                self.assertIs(is_secret_value(val), False)
                res = backend.execute("memory_manage", {"action": "save", "text": val})
                self.assertIs(res["ok"], True)

    def test_soft_delete_restore_restart_and_concurrent_writes(self) -> None:
        env = self._make_env(_dt(2026, 6, 15, 11, 0))
        backend: LiveBackend = env["backend"]
        db_path: Path = env["db_path"]

        saved = backend.execute("memory_manage", {"action": "save", "text": "猫粮买三文鱼口味"})
        mid = saved["memory_id"]

        # Update
        upd = backend.execute("memory_manage", {"action": "update", "memory_id": mid, "text": "猫粮买鸡肉口味"})
        self.assertIs(upd["ok"], True)
        self.assertEqual(upd["memory"]["text"], "猫粮买鸡肉口味")

        # Soft delete keeps the DB row with deleted=1
        deleted = backend.execute("memory_manage", {"action": "delete", "memory_id": mid})
        self.assertIs(deleted["ok"], True)
        row = env["store"].get_memory(mid)
        self.assertIsNotNone(row)
        self.assertEqual(int(row["deleted"]), 1)

        listed_after_del = backend.execute("memory_manage", {"action": "list"})
        self.assertEqual(listed_after_del["memories"], [])
        self.assertEqual(len(listed_after_del["deleted"]), 1)

        # Restore brings it back
        restored = backend.execute("memory_manage", {"action": "restore", "memory_id": mid})
        self.assertIs(restored["ok"], True)
        self.assertEqual(int(env["store"].get_memory(mid)["deleted"]), 0)

        # Restart persistence
        store2 = MemoryStore(db_path, now_fn=env["clock"])
        self.addCleanup(store2.close)
        active, _ = store2.list_visible(caller_id="p_owner", chat_type="dm")
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["text"], "猫粮买鸡肉口味")

        # Concurrent writes from two separate connections lose nothing
        store3 = MemoryStore(db_path, now_fn=env["clock"])
        self.addCleanup(store3.close)
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def writer(st: MemoryStore, prefix: str, pid: str, name: str) -> None:
            try:
                barrier.wait(timeout=3.0)
                for i in range(15):
                    st.save_memory(
                        owner_person_id=pid,
                        owner_name=name,
                        visibility="family",
                        kind="note",
                        text=f"{prefix}{i}",
                    )
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=writer, args=(store2, "共享甲", "p_owner", "屋主甲"))
        t2 = threading.Thread(target=writer, args=(store3, "共享乙", "p_fam", "家人乙"))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)
        self.assertEqual(errors, [])

        fam_rows, _ = store2.list_visible(caller_id="p_owner", chat_type="group")
        self.assertEqual(len(fam_rows), 30)


class TestFeedbackAndAdmin(unittest.TestCase):
    def test_the_owner_is_not_told_that_the_owner_will_see_it(self) -> None:
        for role, did in (("family", "原话已存下，主人会看到"), ("owner", "原话已存下")):
            tools = ButlerTools.__new__(ButlerTools)
            tools.backend = SimpleNamespace(
                caller="x", person_registry=SimpleNamespace(find_person=lambda _: SimpleNamespace(role=role)),
                execute=lambda *_: {"ok": True, "saved_verbatim": "慢"},
            )
            self.assertEqual(tools._feedback({}, {})["did"], did)

    def test_verbatim_save_admin_list_and_concurrency(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db_path = Path(td.name) / "butler.db"
        clock = _FakeClock(_dt(2026, 6, 15, 16, 45))
        people, registry, perms = _setup_household(db_path)
        self.addCleanup(people.close)
        self.addCleanup(registry.close)
        self.addCleanup(perms.close)
        fb_store = FeedbackStore(db_path, now_fn=clock)
        self.addCleanup(fb_store.close)
        backend = LiveBackend(
            caller="家人乙",
            chat_type="group",
            chat_id="120363000000000009@g.us",
            person_registry=registry,
            permission_store=perms,
        )
        register_feedback_tool(backend, fb_store)

        # Empty admin list
        code, out, err = _run_admin(["feedback", "list", "--db", str(db_path)])
        self.assertEqual(code, 0)
        self.assertIn("还没有收到任何反馈", out)
        self.assertEqual(err, "")

        # Reject extra args
        backend.current_goal = "刚才回复太慢了！"
        bad = backend.execute("feedback_save", {"extra": "no"})
        self.assertIs(bad["ok"], False)
        self.assertIsNone(_LATIN_RE.search(bad["error"]))

        # Save verbatim including leading/trailing spaces and punctuation
        verbatim = "  你刚才把购物清单记错了，真烦人！  "
        backend.current_goal = verbatim
        res = backend.execute("feedback_save", {})
        self.assertIs(res["ok"], True)
        self.assertEqual(res["saved_verbatim"], verbatim)
        self.assertEqual(res["who"], "家人乙")
        self.assertEqual(res["when"], "今天 16:45")
        self.assertEqual(res["total"], 1)

        # Restart & verify admin list output
        fb_store2 = FeedbackStore(db_path, now_fn=clock)
        self.addCleanup(fb_store2.close)
        rows = fb_store2.list_feedback()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["message"], verbatim)
        self.assertEqual(rows[0]["chat_id"], "120363000000000009@g.us")
        self.assertEqual(rows[0]["chat_type"], "group")

        code, out, err = _run_admin(["feedback", "list", "--db", str(db_path)])
        self.assertEqual(code, 0)
        self.assertIn("家人乙", out)
        self.assertIn("群聊(120363000000000009@g.us)", out)
        self.assertIn(verbatim, out)

        # Concurrent feedback saves lose nothing
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def writer(st: FeedbackStore, tag: str) -> None:
            try:
                barrier.wait(timeout=3.0)
                for i in range(10):
                    st.save_feedback(
                        speaker_person_id="p_owner",
                        speaker_name="屋主甲",
                        chat_id="601000000001@c.us",
                        chat_type="dm",
                        message=f"{tag}-{i}",
                    )
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=writer, args=(fb_store, "A"))
        t2 = threading.Thread(target=writer, args=(fb_store2, "B"))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)
        self.assertEqual(errors, [])
        self.assertEqual(fb_store.count_feedback(), 21)

        # Bad subcommand exits 2
        bad_code, _, _ = _run_admin(["feedback", "delete", "--db", str(db_path)])
        self.assertEqual(bad_code, 2)


class TestRolesPermissionsAndAppWiring(unittest.TestCase):
    def test_security_unknown_and_unlisted_action_refused(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db_path = Path(td.name) / "butler.db"
        people, registry, perms = _setup_household(db_path)
        self.addCleanup(people.close)
        self.addCleanup(registry.close)
        self.addCleanup(perms.close)
        ls = ListStore(db_path)
        ms = MemoryStore(db_path)
        fs = FeedbackStore(db_path)
        self.addCleanup(ls.close)
        self.addCleanup(ms.close)
        self.addCleanup(fs.close)
        backend = LiveBackend(
            caller="保安丙",
            chat_type="dm",
            chat_id="601000000003@c.us",
            person_registry=registry,
            permission_store=perms,
        )
        register_list_tool(backend, ls)
        register_memory_tool(backend, ms)
        register_feedback_tool(backend, fs)

        for caller, chat_type in (("保安丙", "dm"), ("保安丙", "group"), ("陌生人丁", "dm"), ("陌生人丁", "group")):
            backend.caller = caller
            backend.chat_type = chat_type
            backend.current_goal = "测试意见"
            for tname, args in (
                ("list_manage", {"board": "shopping", "action": "list"}),
                ("memory_manage", {"action": "list"}),
                ("feedback_save", {}),
            ):
                res = backend.execute(tname, args)
                self.assertIs(res["ok"], False)
                self.assertEqual(res["status"], "no_permission")
                self.assertIsNone(_LATIN_RE.search(res["error"]))

        # Unlisted action is refused for owner too
        backend.caller = "屋主甲"
        backend.chat_type = "dm"
        bad_act = backend.execute("list_manage", {"board": "shopping", "action": "clear_all"})
        self.assertIs(bad_act["ok"], False)
        self.assertEqual(bad_act["status"], "no_permission")

    def test_app_runtime_wires_and_closes_stores(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            db_path = data_dir / "butler.db"
            ps = PeopleStore(db_path)
            ps.add_person("p_owner", "屋主甲", "owner")
            ps.bind("601000000001@c.us", "p_owner")
            ps.close()

            env_file = Path(td) / "empty.env"
            env_file.write_text("", encoding="utf-8")
            settings = app.load_app_settings(
                env={
                    "BUTLER_DATA_DIR": str(data_dir),
                    "BUTLER_WEBHOOK_PORT": "0",
                    "WHATSAPP_HOOK_HMAC_KEY": "test-hmac-key",
                },
                env_file=env_file,
            )
            rt = app.build_app_runtime(settings, waha_client=_FakeWahaClient(), stt=_StubSTT())
            try:
                sandbox = rt.server.controller.sandbox
                self.assertIsInstance(sandbox, LiveBackend)
                avail = sandbox.available_tools()
                self.assertIn("list_manage", avail)
                self.assertIn("memory_manage", avail)
                self.assertIn("feedback_save", avail)
                self.assertIsNotNone(rt.list_store)
                self.assertIsNotNone(rt.memory_store)
                self.assertIsNotNone(rt.feedback_store)

                sandbox.caller = "屋主甲"
                sandbox.chat_type = "dm"
                sandbox.chat_id = "601000000001@c.us"
                sandbox.current_goal = "帮我把牙刷加到购物清单"
                self.assertIs(sandbox.execute("list_manage", {"board": "shopping", "action": "add", "text": "牙刷"})["ok"], True)
                self.assertIs(sandbox.execute("memory_manage", {"action": "save", "text": "备忘测试内容"})["ok"], True)
                self.assertIs(sandbox.execute("feedback_save", {})["ok"], True)
            finally:
                rt.close()

            # Ensure all three tables actually persisted into the shared butler.db
            conn = sqlite3.connect(str(db_path))
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM list_items").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM feedback_entries").fetchone()[0], 1)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
