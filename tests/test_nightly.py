"""Tests for weekly owner reports and read-only nightly tidy-up (`butler/nightly.py` + `NoticeService`)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from butler.feedback import FeedbackStore
from butler.files import FileTypeInfo, compute_sha256
from butler.history_store import ChatHistoryStore
from butler.identity import PeopleStore, PersonRegistry
from butler.memories import MemoryStore
from butler.message_store import MessageStore
from butler.nightly import find_tidy_suggestions, weekly_counts
from butler.notices import NoticeService, NoticeStore
from butler.reminders import TZ_PLUS8
from butler.vault import VaultStore


class _FakeClock:
    def __init__(self, dt: datetime) -> None:
        self.now = dt if dt.tzinfo is not None else dt.replace(tzinfo=TZ_PLUS8)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: Any) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


class _FakeWaha:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail_chats: set[str] = set()
        self.timeout_chats: set[str] = set()
        self._seq = 0

    def send_text(self, chat_id: str, text: str) -> dict[str, Any]:
        if chat_id in self.timeout_chats:
            raise TimeoutError("waha timed out")
        if chat_id in self.fail_chats:
            raise RuntimeError(f"send failed for {chat_id}")
        self._seq += 1
        self.sent.append((chat_id, text))
        return {"id": f"wamid_n_{self._seq}"}


class TestNightly(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "butler.db"
        self.clock = _FakeClock(datetime(2026, 12, 23, 6, 55, tzinfo=TZ_PLUS8))
        self.waha = _FakeWaha()

        self.people_store = PeopleStore(self.db_path)
        self.people_store.add_person("p_owner", "阿伟", "owner", default_room="主卧")
        self.people_store.add_person("p_mei", "阿美", "family", default_room="次卧")
        self.people_store.add_person("p_guard", "老王", "security")
        self.people_store.bind("60110000001@c.us", "p_owner")
        self.people_store.bind("60110000002@c.us", "p_mei")
        self.people_store.bind("60110000009@c.us", "p_guard")

        self.registry = PersonRegistry(people_store=self.people_store, sqlite_path=self.db_path)
        self.history = ChatHistoryStore(self.db_path)
        self.msg_store = MessageStore(self.db_path)
        self.feedback = FeedbackStore(self.db_path, now_fn=self.clock)
        self.memories = MemoryStore(self.db_path, now_fn=self.clock)
        self.vault = VaultStore(
            self.db_path,
            vault_dir=self.root / "vault",
            staging_dir=self.root / "vault_staged",
            now_fn=self.clock,
        )
        self.notice_store = NoticeStore(self.db_path, now_fn=self.clock)

        for store in (
            self.notice_store,
            self.vault,
            self.memories,
            self.feedback,
            self.msg_store,
            self.history,
            self.registry,
            self.people_store,
        ):
            self.addCleanup(store.close)

        self._history_by_chat: dict[str, list[dict[str, str]]] = {}
        self._turn_seq = 0

    def _service(self, store: NoticeStore | None = None) -> NoticeService:
        return NoticeService(
            store=store or self.notice_store,
            people_store=self.people_store,
            person_registry=self.registry,
            waha_client=self.waha,
            message_store=self.msg_store,
            vault_store=self.vault,
            history_store=self.history,
            feedback_store=self.feedback,
            memory_store=self.memories,
            now_fn=self.clock,
        )

    def _append_live_turn(
        self,
        at: datetime,
        said: str,
        *calls: tuple[str, str, str],
        chat_id: str = "60110000001@c.us",
        chat_type: str = "dm",
        speaker: str = "阿伟",
        intent: str = "home",
    ) -> None:
        buf = self._history_by_chat.setdefault(chat_id, [])
        buf.append({"role": "user", "content": said})
        for tool, action, resp in calls:
            buf.append({"role": "tool_call", "content": json.dumps({"name": tool, "arguments": {"action": action}}, ensure_ascii=False)})
            buf.append({"role": "tool_response", "content": resp})
        buf.append({"role": "assistant", "content": "好的。"})
        self._turn_seq += 1
        wid = f"n_m{self._turn_seq}"
        self.history.append_turn(
            chat_id=chat_id,
            chat_type=chat_type,
            wa_msg_id=wid,
            speaker=speaker,
            source="text",
            said=said,
            model="butler-text:4b",
            sample={"intent": intent, "tools": [], "messages": [{"role": "system", "content": "你是 Butler"}, *buf]},
        )
        with self.history._lock, self.history._conn:
            self.history._conn.execute("UPDATE model_turns SET ts_iso = ? WHERE wa_msg_id = ?", (at.isoformat(timespec="seconds"), wid))

    def test_weekly_report_real_samples_and_timeout_dedup(self) -> None:
        svc = self._service()
        self.notice_store.weekly_report_at = (6, 20, 0)
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="weekly_report", enabled=True)

        self._append_live_turn(datetime(2026, 12, 22, 10, 0, tzinfo=TZ_PLUS8), "开冷气", ("home", "on", '{"ok": true}'))
        self._append_live_turn(
            datetime(2026, 12, 23, 11, 0, tzinfo=TZ_PLUS8),
            "开灯，再关风扇",
            ("home", "on", '{"ok": true}'),
            ("home", "off", '{"ok": false}'),
            ("home", "off", '{"ok": true}'),
        )
        self._append_live_turn(datetime(2026, 12, 24, 12, 0, tzinfo=TZ_PLUS8), "在吗", intent="")
        self._append_live_turn(
            datetime(2026, 12, 25, 13, 0, tzinfo=TZ_PLUS8),
            "帮我订机票",
            ("cannot", "", '{"ok": true}'),
            chat_id="60110000002@c.us",
            speaker="阿美",
            intent="cannot",
        )
        counts = weekly_counts(
            self.history,
            since=datetime(2026, 12, 20, 20, 0, tzinfo=TZ_PLUS8),
            until=datetime(2026, 12, 27, 20, 0, tzinfo=TZ_PLUS8),
        )
        self.assertEqual(counts, {"total": 4, "done": 2, "not_done": 0, "cannot": 1, "asked": 0, "talk": 1})

        # Timeout on Sunday -> unconfirmed, never sent again after restart on Monday
        self.waha.timeout_chats.add("60110000001@c.us")
        self.clock.now = datetime(2026, 12, 27, 20, 0, tzinfo=TZ_PLUS8)
        self.assertEqual(svc.tick(), 0)

        self.waha.timeout_chats.clear()
        self.notice_store.close()
        self.notice_store = NoticeStore(self.db_path, now_fn=self.clock)
        self.addCleanup(self.notice_store.close)
        svc = self._service(self.notice_store)
        self.clock.now = datetime(2026, 12, 28, 9, 0, tzinfo=TZ_PLUS8)
        self.assertEqual(svc.tick(), 0)

    def test_nightly_tidy_vault_unreadable_docs_and_privacy(self) -> None:
        pdf_type = FileTypeInfo(kind="pdf", mime_type="application/pdf", ext=".pdf")
        raw = b"%PDF-1.4\n%test\n"
        for label, vis, oid, oname, txt in (
            ("模糊收据", "shared", "p_mei", "阿美", ""),
            ("阿美私密体检单SECRET", "private", "p_mei", "阿美", ""),
            ("水电账单", "shared", "p_owner", "阿伟", "RM 45.00"),
        ):
            st = self.vault.create_staged_upload(
                owner_person_id=oid,
                owner_name=oname,
                chat_id="60110000001@c.us",
                chat_type="dm",
                original_filename=f"{label}.pdf",
                file_type=pdf_type,
                data=raw,
                sha256=compute_sha256(raw),
                extracted_text=txt,
                is_identity_doc=False,
                suggested_label=label,
                detected_expiry_iso="",
            )
            self.vault.save_from_staged(
                staging_id=st["staging_id"],
                owner_person_id=oid,
                title=label,
                safe_label=label,
                visibility=vis,
                sensitive=False,
                tags=[],
            )
        self.vault.create_staged_upload(
            owner_person_id="p_mei",
            owner_name="阿美",
            chat_id="60110000002@c.us",
            chat_type="dm",
            original_filename="LOCKED_PRIVATE.pdf",
            file_type=pdf_type,
            data=raw,
            sha256=compute_sha256(raw),
            extracted_text="",
            locked_pdf=True,
            is_identity_doc=False,
            suggested_label="LOCKED_PRIVATE",
            detected_expiry_iso="",
        )

        items = find_tidy_suggestions(
            memory_store=self.memories,
            vault_store=self.vault,
            owners=[next(p for p in self.people_store.list_people() if p.role == "owner")],
            now=datetime(2026, 12, 23, 22, 0, tzinfo=TZ_PLUS8),
        )
        self.assertEqual(len(items), 3)
        svc = self._service()
        self.notice_store.nightly_tidy_at = (22, 0)
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="nightly_tidy", enabled=True)
        self.clock.now = datetime(2026, 12, 23, 22, 0, tzinfo=TZ_PLUS8)
        self.assertEqual(svc.tick(), 1)
        msg = self.waha.sent[0][1]
        self.assertIn("模糊收据", msg)
        self.assertNotIn("SECRET", msg)
        self.assertNotIn("LOCKED_PRIVATE", msg)

        # Next night -> not repeated
        self.clock.now = datetime(2026, 12, 24, 22, 0, tzinfo=TZ_PLUS8)
        self.assertEqual(svc.tick(), 0)

    def test_switching_off_for_one_person_keeps_others_pending_row(self) -> None:
        svc = self._service()
        self.notice_store.weekly_report_at = (6, 20, 0)
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="doorbell", enabled=True)
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_mei", kind="doorbell", enabled=True)
        self.notice_store.enqueue_delivery(
            "doorbell:1", kind="doorbell", person_id="p_owner", chat_id="60110000001@c.us", text="有人按门铃了。"
        )
        self.notice_store.enqueue_delivery(
            "doorbell:1", kind="doorbell", person_id="p_mei", chat_id="60110000002@c.us", text="有人按门铃了。"
        )
        # Turn off only for p_owner directly in DB and verify flush keeps p_mei's row intact
        with self.notice_store._lock, self.notice_store._write_tx() as conn:
            conn.execute(
                "UPDATE notice_person_prefs SET enabled = 0 WHERE person_id = 'p_owner' AND kind = 'doorbell'"
            )
        sent = svc._flush_outbox(self.clock.now)
        self.assertEqual(sent, 1)
        self.assertEqual([c for c, _ in self.waha.sent], ["60110000002@c.us"])


if __name__ == "__main__":
    unittest.main()
