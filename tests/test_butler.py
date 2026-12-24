"""Webhook messages, names, chat history and voice messages."""

from __future__ import annotations

import unittest

from butler.backend import LiveBackend
from butler.controller import ButlerConfig


class TestMessagesNamesHistoryVoice(unittest.TestCase):
    def test_private_and_group_messages_are_told_apart(self) -> None:
        from butler.waha_adapter import parse_waha_webhook

        self.assertIsNone(parse_waha_webhook({"event": "message", "payload": {"from": "1@c.us", "fromMe": True, "body": "hi"}}))
        self.assertIsNone(parse_waha_webhook({"event": "message", "payload": {"from": "g1@g.us", "body": "随便聊聊"}}))
        grp = parse_waha_webhook(
            {"event": "message", "payload": {"id": "m1", "from": "g1@g.us", "participant": "6012@c.us", "body": "@管家 开灯"}},
            sender_map={"6012@c.us": "少爷"},
        )
        self.assertEqual(grp["caller"], "少爷")
        self.assertEqual(grp["chat_type"], "group")

    def test_names_are_read_from_the_speakers_side(self) -> None:
        import tempfile
        from pathlib import Path
        from butler.identity import PersonRecord, PersonRegistry

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "id.db"
            reg = PersonRegistry.default_household(sqlite_path=db_path)

            # Asymmetric kinship: 少爷's "妈" -> 夫人; 夫人's "妈" -> unknown (NOT herself!)
            r_son_mom = reg.resolve_mention("少爷", "我妈")
            self.assertEqual(r_son_mom.status, "resolved")
            self.assertEqual(r_son_mom.person.canonical_name, "夫人")

            r_mom_mom = reg.resolve_mention("夫人", "妈")
            self.assertEqual(r_mom_mom.status, "unknown")

            # Self pronoun + possessive stripping
            r_self = reg.resolve_mention("少爷", "我")
            self.assertEqual(r_self.status, "resolved")
            self.assertEqual(r_self.person.canonical_name, "少爷")

            r_dad = reg.resolve_mention("少爷", "我爸")
            self.assertEqual(r_dad.status, "resolved")
            self.assertEqual(r_dad.person.canonical_name, "老爷")

            # Caller-scoped prompt view NEVER leaks other callers' private nicknames
            son_view = reg.render_caller_view("少爷")
            self.assertIn("妈", son_view)
            self.assertNotIn("阿伟", son_view)
            self.assertNotIn("阿姨", son_view)

            # Unknown/ambiguous candidate list stays caller-scoped
            r_unk = reg.resolve_mention("少爷", "隔壁老王")
            self.assertEqual(r_unk.status, "unknown")
            self.assertTrue(any("夫人" in c for c in r_unk.candidates))
            self.assertFalse(any("阿伟" in c for c in r_unk.candidates))

            # config_propose dynamically sets and persists alias across reload
            sb = LiveBackend(caller="少爷", chat_type="dm", person_registry=reg)
            cp = sb.execute("config_propose", {"action": "set", "table": "person_aliases", "scope": "self", "key": "宝贝", "value": "少奶奶"})
            self.assertTrue(cp["ok"])
            reg2 = PersonRegistry.default_household(sqlite_path=db_path)
            self.assertEqual(reg2.resolve_mention("少爷", "宝贝").person.canonical_name, "少奶奶")
            reg2.close()
            reg.close()

    def test_history_search_isolation_trigram_time_and_context(self) -> None:
        from butler.history_store import ChatHistoryStore, redact_sensitive_text

        masked, did_redact = redact_sensitive_text("token BUTLER_RUN_TOKEN=supersecret123 phone 012-3456789 WXY 1234")
        self.assertTrue(did_redact)
        self.assertNotIn("supersecret123", masked)
        self.assertIn("012-3456789", masked)
        self.assertIn("WXY 1234", masked)

        hs = ChatHistoryStore(db_path=":memory:")
        hs.append("chat_A", "明天下午去看牙医，记得带卡", sender_name="夫人", ts_iso="2026-12-20T10:00:00+08:00", wa_msg_id="a1")
        hs.append("chat_A", "牙医诊所电话是 03-88881234", sender_name="少爷", ts_iso="2026-12-20T10:01:00+08:00", wa_msg_id="a2")
        hs.append("chat_A", "家里WiFi密码是 88886666", sender_name="少爷", ts_iso="2026-12-21T09:00:00+08:00", wa_msg_id="a3")
        hs.append("chat_A", "绝密银行密码999999", sender_name="少爷", ts_iso="2026-12-21T09:05:00+08:00", sensitive=True, wa_msg_id="a4")
        # Duplicate wa_msg_id ignored
        id1 = hs.append("chat_A", "duplicate test", sender_name="少爷", wa_msg_id="a_dup")
        id2 = hs.append("chat_A", "duplicate test", sender_name="少爷", wa_msg_id="a_dup")
        self.assertEqual(id1, id2)

        # Different chat B must NEVER leak into chat A (or vice versa)
        hs.append("chat_B", "明天去看牙医的秘密安排在chat_B", sender_name="外人", ts_iso="2026-12-20T10:00:00+08:00", wa_msg_id="b1")

        # 1) FTS5 trigram Chinese search + ±1 neighbor context
        r_tri = hs.search("chat_A", query="看牙医", limit=5, context_window=1)
        self.assertEqual(r_tri["total_matches"], 1)
        self.assertIn("看牙医", r_tri["matches"][0]["body"])
        self.assertNotIn("chat_B", r_tri["matches"][0]["body"])
        self.assertIn("03-88881234", r_tri["matches"][0]["context_after"])

        # 2) Short 2-char Chinese search ("密码") via LIKE fallback + sensitive excluded
        r_short = hs.search("chat_A", query="密码", limit=5)
        self.assertEqual(r_short["total_matches"], 1)
        self.assertIn("WiFi", r_short["matches"][0]["body"])
        self.assertFalse(any("999999" in m["body"] for m in r_short["matches"]))

        # 3) Time-range browse without query
        r_rng = hs.search("chat_A", query="", after="2026-12-21", before="2026-12-21", limit=10)
        self.assertTrue(all(m["ts"].startswith("2026-12-21") for m in r_rng["matches"]))
        self.assertTrue(any("[SENSITIVE_REDACTED]" in m["body"] for m in r_rng["matches"]))

        hs.close()

    def test_voice_stt_wrapper_and_waha_voice_wiring(self) -> None:
        import json as _json
        import threading
        import urllib.request
        from butler.controller import RunTrace
        from butler.history_store import ChatHistoryStore
        from butler.voice import (
            DEFAULT_WHISPER_MODEL,
            TranscriptResult,
            build_domain_vocab_prompt,
            resolve_cached_whisper_snapshot,
        )
        from butler.waha_adapter import create_waha_server, parse_waha_webhook

        prompt = build_domain_vocab_prompt(device_names=["阳台灯"], room_names=["书房"], person_names=["阿伟"])
        self.assertIn("阳台灯", prompt)
        self.assertIn("书房", prompt)
        self.assertIn("阿伟", prompt)
        self.assertTrue(callable(resolve_cached_whisper_snapshot))
        snap = resolve_cached_whisper_snapshot(DEFAULT_WHISPER_MODEL)
        if snap is not None:
            self.assertTrue((snap / "model.bin").is_file())

        # Voice payload detection even when body is empty
        voice_payload = {
            "event": "message",
            "payload": {
                "id": "v_msg_1",
                "from": "601900000099@c.us",
                "fromMe": False,
                "body": "",
                "type": "ptt",
                "hasMedia": True,
                "media": {"url": "/api/files/v1.ogg", "mimetype": "audio/ogg; codecs=opus"},
            },
        }
        parsed = parse_waha_webhook(voice_payload)
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["is_voice"])
        self.assertEqual(parsed["media_url"], "/api/files/v1.ogg")

        # End-to-end WAHA voice -> stub STT -> history_store(source="voice") -> controller
        class _StubSTT:
            def transcribe_bytes(self, data: bytes, suffix: str = ".ogg") -> TranscriptResult:
                assert data == b"OGG_FAKE" and suffix == ".ogg"
                return TranscriptResult(
                    text="开客厅大灯",
                    language="zh",
                    language_probability=0.99,
                    duration_s=1.2,
                    latency_ms=42.0,
                    model_name="stub",
                )

        class _FakeWaha:
            def __init__(self) -> None:
                self.sent: list[tuple[str, str]] = []
            def download_media(self, url: str) -> bytes:
                assert url == "/api/files/v1.ogg"
                return b"OGG_FAKE"
            def send_text(self, chat_id: str, text: str) -> dict:
                self.sent.append((chat_id, text))
                return {"ok": True}

        class _EchoCtrl:
            def __init__(self) -> None:
                self.sandbox = LiveBackend()
                self.config = ButlerConfig(model="stub-model")
            def run(self, text: str, **kwargs):
                sample = {"intent": "home", "tools": [], "messages": [{"role": "user", "content": f"{text} api_key=abc"}]}
                return RunTrace(mode="native", goal=text, status="final_answer", final_output=f"已执行:{text}", sample=sample)

        from butler.identity import PersonRecord, PersonRegistry

        hs = ChatHistoryStore(db_path=":memory:")
        reg = PersonRegistry(
            people=[
                PersonRecord(
                    person_id="p_owner",
                    canonical_name="测试主人",
                    role="owner",
                    wa_jids=("601900000099@c.us",),
                )
            ]
        )
        fw_waha = _FakeWaha()
        srv = create_waha_server(
            host="127.0.0.1",
            port=0,
            waha_client=fw_waha,
            controller=_EchoCtrl(),
            person_registry=reg,
            history_store=hs,
            stt=_StubSTT(),
        )
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/waha/webhook",
                data=_json.dumps(voice_payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = _json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["queued"])
            self.assertTrue(srv.wait_until_idle(timeout=5.0))
            self.assertEqual(fw_waha.sent, [("601900000099@c.us", "已执行:开客厅大灯")])
            res = hs.search("601900000099@c.us", query="客厅大灯")
            user_hits = [m for m in res["matches"] if m["role"] == "user"]
            self.assertEqual(len(user_hits), 1)
            self.assertEqual(user_hits[0]["source"], "voice")
            kept = dict(hs._conn.execute("SELECT * FROM model_turns").fetchone())
            self.assertEqual(
                [kept[k] for k in ("speaker", "source", "said", "model", "intent")],
                ["测试主人", "voice", "开客厅大灯", "stub-model", "home"],
            )
            self.assertIn("开客厅大灯", kept["messages_json"])
            self.assertNotIn("abc", kept["messages_json"])
        finally:
            srv.shutdown()
            srv.server_close()
            reg.close()
            hs.close()


if __name__ == "__main__":
    unittest.main()
