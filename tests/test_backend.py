"""Tests for ToolBackend, LiveBackend, and WAHA bridge serialisation."""

from __future__ import annotations

import json
import re
import threading
import time
import unittest
import urllib.request
from typing import Any

from butler.backend import LiveBackend, ToolBackend
from butler.controller import RunTrace
from butler.history_store import ChatHistoryStore
from butler.identity import PersonRecord, PersonRegistry
from butler.permissions import TOOL_ACTIONS
from butler.waha_adapter import create_waha_server

_LATIN_RE = re.compile(r"[A-Za-z]")


class _FakeWahaClient:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def send_text(self, chat_id: str, text: str) -> dict[str, Any]:
        with self._lock:
            self.sent.append((chat_id, text))
        return {"ok": True}


def _post_webhook(port: int, payload: dict[str, Any], timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/waha/webhook",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestToolBackendProtocolAndLiveDefaults(unittest.TestCase):
    def test_protocol_satisfied_by_live(self) -> None:
        live = LiveBackend()
        self.assertIsInstance(live, ToolBackend)
        self.assertEqual(live.visible_pending(), [])
        self.assertEqual(live.visible_staged_uploads(), [])
        self.assertEqual(live.caller_people_view(), "")
        self.assertEqual(live.default_room(), "")

    def test_all_tools_unavailable_with_chinese_only_error(self) -> None:
        backend = LiveBackend()
        for tool_name in TOOL_ACTIONS:
            with self.subTest(tool=tool_name):
                res = backend.execute(tool_name, {})
                self.assertIs(res.get("ok"), False)
                self.assertEqual(res.get("status"), "not_available")
                err = str(res.get("error") or "")
                self.assertTrue(err)
                self.assertIsNone(_LATIN_RE.search(err), f"error contains Latin letters: {err!r}")

        extra_calls = [
            {"action": "list", "table": "person_aliases", "scope": "self"},
            {"action": "set", "table": "person_aliases", "scope": "self", "key": "宝贝", "value": "少奶奶"},
            {"action": "list", "table": "room_defaults", "scope": "self"},
            {"action": "set", "table": "device_aliases", "scope": "family", "key": "light.a", "value": "灯"},
        ]
        for args in extra_calls:
            with self.subTest(config_args=args):
                res = backend.execute("config_propose", args)
                self.assertIs(res.get("ok"), False)
                self.assertEqual(res.get("status"), "not_available")
                err = str(res.get("error") or "")
                self.assertTrue(err)
                self.assertIsNone(_LATIN_RE.search(err), f"error contains Latin letters: {err!r}")


class TestLiveBackendRegistrationAndReadback(unittest.TestCase):
    def test_register_mutating_tool_without_readback_raises(self) -> None:
        backend = LiveBackend()
        with self.assertRaises(ValueError):
            backend.register("custom_write", lambda args: {"ok": True}, mutates=True)
        with self.assertRaises(ValueError):
            backend.register("home_control", lambda args: {"ok": True})
        with self.assertRaises(ValueError):
            backend.register("reminder_manage", lambda args: {"ok": True})
        with self.assertRaises(ValueError):
            backend.register("custom_mixed", lambda args: {"ok": True}, read_actions=("list",))

    def test_readback_confirmed_unconfirmed_and_raising(self) -> None:
        backend = LiveBackend()
        state = {"on": False}

        def turn_on_real(args: dict[str, Any]) -> dict[str, Any]:
            state["on"] = True
            return {"ok": True, "state": "on"}

        def turn_on_fake(args: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "state": "on"}

        backend.register("home_control", turn_on_real, readback=lambda a, r: state["on"] is True)
        ok_res = backend.execute("home_control", {"targets": []})
        self.assertIs(ok_res.get("ok"), True)
        self.assertEqual(ok_res.get("state"), "on")

        state["on"] = False
        backend.register("home_control", turn_on_fake, readback=lambda a, r: state["on"] is True)
        unconf_res = backend.execute("home_control", {"targets": []})
        self.assertIs(unconf_res.get("ok"), False)
        self.assertEqual(unconf_res.get("status"), "unconfirmed")
        self.assertIsNone(_LATIN_RE.search(str(unconf_res.get("error") or "")))

        def raising_readback(args: dict[str, Any], result: dict[str, Any]) -> bool:
            raise RuntimeError("ha_readback_secret_boom")

        backend.register("home_control", turn_on_real, readback=raising_readback)
        with self.assertLogs("butler.backend", level="ERROR") as log_ctx:
            raise_res = backend.execute("home_control", {"targets": []})
        self.assertIs(raise_res.get("ok"), False)
        self.assertEqual(raise_res.get("status"), "unconfirmed")
        self.assertNotIn("ha_readback_secret_boom", json.dumps(raise_res, ensure_ascii=False))
        self.assertIsNone(_LATIN_RE.search(str(raise_res.get("error") or "")))
        self.assertTrue(any("ha_readback_secret_boom" in m for m in log_ctx.output))

    def test_mixed_tool_skips_readback_on_read_and_checks_on_write(self) -> None:
        backend = LiveBackend()
        readback_calls = 0
        items: list[str] = []

        def handler(args: dict[str, Any]) -> dict[str, Any]:
            if args.get("action") == "list":
                return {"ok": True, "reminders": list(items)}
            if args.get("persist", True):
                items.append(str(args.get("text") or ""))
            return {"ok": True, "created": True}

        def readback(args: dict[str, Any], result: dict[str, Any]) -> bool:
            nonlocal readback_calls
            readback_calls += 1
            return str(args.get("text") or "") in items

        backend.register("reminder_manage", handler, read_actions=("list",), readback=readback)

        list_res = backend.execute("reminder_manage", {"action": "list"})
        self.assertIs(list_res.get("ok"), True)
        self.assertEqual(readback_calls, 0)

        create_ok = backend.execute("reminder_manage", {"action": "create", "text": "交电费", "persist": True})
        self.assertIs(create_ok.get("ok"), True)
        self.assertEqual(readback_calls, 1)

        create_unconf = backend.execute("reminder_manage", {"action": "create", "text": "没存进去", "persist": False})
        self.assertIs(create_unconf.get("ok"), False)
        self.assertEqual(create_unconf.get("status"), "unconfirmed")
        self.assertEqual(readback_calls, 2)
        self.assertIsNone(_LATIN_RE.search(str(create_unconf.get("error") or "")))

    def test_handler_exception_returns_failed_without_leaking_details(self) -> None:
        backend = LiveBackend()

        def boom(args: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("secret_token_xyz_fail")

        backend.register("weather_ask", boom, mutates=False)
        with self.assertLogs("butler.backend", level="ERROR") as log_ctx:
            res = backend.execute("weather_ask", {})
        self.assertIs(res.get("ok"), False)
        self.assertEqual(res.get("status"), "failed")
        self.assertNotIn("secret_token_xyz_fail", json.dumps(res, ensure_ascii=False))
        self.assertIsNone(_LATIN_RE.search(str(res.get("error") or "")))
        self.assertTrue(any("secret_token_xyz_fail" in m for m in log_ctx.output))

    def test_error_with_latin_letters_from_handler_is_sanitized(self) -> None:
        backend = LiveBackend()
        backend.register(
            "weather_ask",
            lambda args: {"ok": False, "status": "failed", "error": "timeout contacting api.example.com"},
            mutates=False,
        )
        with self.assertLogs("butler.backend", level="WARNING"):
            res = backend.execute("weather_ask", {})
        self.assertIs(res.get("ok"), False)
        self.assertEqual(res.get("status"), "failed")
        self.assertIsNone(_LATIN_RE.search(str(res.get("error") or "")))


class TestLiveBackendWiredStores(unittest.TestCase):
    def test_history_search_scoped_to_chat_id(self) -> None:
        hs = ChatHistoryStore(db_path=":memory:")
        self.addCleanup(hs.close)
        hs.append("chat_a", "明天要带雨伞", sender_name="少爷", ts_iso="2026-12-20T09:00:00+08:00")
        hs.append("chat_b", "别的聊天的雨伞消息", sender_name="夫人", ts_iso="2026-12-20T09:05:00+08:00")

        backend = LiveBackend(caller="少爷", chat_id="chat_a", history_store=hs)
        res = backend.execute("history_search", {"query": "雨伞"})
        self.assertIs(res.get("ok"), True)
        self.assertEqual(res["total_matches"], 1)
        self.assertIn("明天要带雨伞", res["matches"][0]["body"])
        self.assertNotIn("别的聊天", res["matches"][0]["body"])

        no_chat_backend = LiveBackend(caller="少爷", chat_id="", history_store=hs)
        res_empty = no_chat_backend.execute("history_search", {"query": "雨伞"})
        self.assertIs(res_empty.get("ok"), False)
        self.assertEqual(res_empty.get("status"), "not_available")
        self.assertIsNone(_LATIN_RE.search(str(res_empty.get("error") or "")))

    def test_config_propose_person_aliases_and_unsupported_tables(self) -> None:
        reg = PersonRegistry.default_household()
        self.addCleanup(reg.close)
        backend = LiveBackend(caller="少爷", person_registry=reg)

        self.assertEqual(backend.default_room(), "少爷房间")
        self.assertIn("妈", backend.caller_people_view())

        listed = backend.execute("config_propose", {"action": "list", "table": "person_aliases", "scope": "self"})
        self.assertIs(listed.get("ok"), True)
        self.assertIn("妈", listed.get("view", ""))

        set_self = backend.execute(
            "config_propose",
            {"action": "set", "table": "person_aliases", "scope": "self", "key": "宝贝", "value": "少奶奶"},
        )
        self.assertIs(set_self.get("ok"), True)
        self.assertEqual(reg.resolve_mention("少爷", "宝贝").person.canonical_name, "少奶奶")

        del_self = backend.execute(
            "config_propose",
            {"action": "delete", "table": "person_aliases", "scope": "self", "key": "宝贝"},
        )
        self.assertIs(del_self.get("ok"), True)
        self.assertEqual(reg.resolve_mention("少爷", "宝贝").status, "unknown")

        set_fam = backend.execute(
            "config_propose",
            {"action": "set", "table": "person_aliases", "scope": "family", "key": "阿宝", "value": "少奶奶"},
        )
        self.assertIs(set_fam.get("ok"), True)
        self.assertEqual(reg.resolve_mention("夫人", "阿宝").person.canonical_name, "少奶奶")

        del_fam = backend.execute(
            "config_propose",
            {"action": "delete", "table": "person_aliases", "scope": "family", "key": "阿宝"},
        )
        self.assertIs(del_fam.get("ok"), True)
        self.assertEqual(reg.resolve_mention("夫人", "阿宝").status, "unknown")

        bad_target = backend.execute(
            "config_propose",
            {"action": "set", "table": "person_aliases", "scope": "self", "key": "小王", "value": "不存在的人"},
        )
        self.assertIs(bad_target.get("ok"), False)
        self.assertEqual(bad_target.get("status"), "failed")
        self.assertIsNone(_LATIN_RE.search(str(bad_target.get("error") or "")))

        restore_res = backend.execute(
            "config_propose",
            {"action": "restore", "table": "person_aliases", "scope": "self", "history_id": "h1"},
        )
        self.assertIs(restore_res.get("ok"), False)
        self.assertEqual(restore_res.get("status"), "not_available")
        self.assertIsNone(_LATIN_RE.search(str(restore_res.get("error") or "")))

        for table in ("device_aliases", "room_defaults", "reminder_rules", "family_rules"):
            res = backend.execute("config_propose", {"action": "list", "table": table, "scope": "self"})
            self.assertIs(res.get("ok"), False)
            self.assertEqual(res.get("status"), "not_available")
            self.assertIsNone(_LATIN_RE.search(str(res.get("error") or "")))


class TestWahaBridgeBackendAndSerialisation(unittest.TestCase):
    def test_the_server_runs_the_controller_it_is_given(self) -> None:
        with self.assertRaises(ValueError):
            create_waha_server(host="127.0.0.1", port=0, waha_client=_FakeWahaClient())

        class _CustomCtrl:
            def __init__(self) -> None:
                self.sandbox = LiveBackend()

            def run(self, goal: str, **kwargs: Any) -> RunTrace:
                return RunTrace(mode="native", goal=goal, status="final_answer", final_output="ok")

        custom = _CustomCtrl()
        srv_custom = create_waha_server(
            host="127.0.0.1",
            port=0,
            waha_client=_FakeWahaClient(),
            controller=custom,
        )
        self.addCleanup(srv_custom.server_close)
        self.assertIs(srv_custom.controller, custom)

    def test_concurrent_webhooks_are_serialised_with_own_caller_and_chat_id(self) -> None:
        son_jid = "601111111111@c.us"
        mom_jid = "601222222222@c.us"
        reg = PersonRegistry(
            people=[
                PersonRecord(person_id="p_son", canonical_name="少爷", role="owner", wa_jids=(son_jid,)),
                PersonRecord(person_id="p_mom", canonical_name="夫人", role="family", wa_jids=(mom_jid,)),
            ]
        )
        self.addCleanup(reg.close)

        records_lock = threading.Lock()
        active = 0
        max_concurrent = 0
        records: dict[str, tuple[tuple[str, str], tuple[str, str]]] = {}

        class _SlowCtrl:
            def __init__(self) -> None:
                self.sandbox = LiveBackend()

            def run(
                self,
                goal: str,
                *,
                now_str: str | None = None,
                caller: str | None = None,
                chat_type: str | None = None,
            ) -> RunTrace:
                nonlocal active, max_concurrent
                with records_lock:
                    active += 1
                    if active > max_concurrent:
                        max_concurrent = active
                start_state = (self.sandbox.caller, self.sandbox.chat_id)
                time.sleep(0.25)
                end_state = (self.sandbox.caller, self.sandbox.chat_id)
                with records_lock:
                    active -= 1
                    records[goal] = (start_state, end_state)
                return RunTrace(
                    mode="native",
                    goal=goal,
                    status="final_answer",
                    final_output=f"{start_state[0]}|{start_state[1]}|{end_state[0]}|{end_state[1]}",
                )

        waha = _FakeWahaClient()
        srv = create_waha_server(
            host="127.0.0.1",
            port=0,
            waha_client=waha,
            controller=_SlowCtrl(),
            person_registry=reg,
        )
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        barrier = threading.Barrier(2)
        results: dict[str, tuple[int, dict[str, Any]]] = {}
        errors: list[BaseException] = []

        def worker(key: str, jid: str, delay: float) -> None:
            payload = {
                "event": "message",
                "payload": {"id": f"m_{key}", "from": jid, "fromMe": False, "body": key},
            }
            try:
                barrier.wait(timeout=3.0)
                if delay:
                    time.sleep(delay)
                results[key] = _post_webhook(port, payload, timeout=5.0)
            except BaseException as exc:  # pragma: no cover - surfaced by assertion
                errors.append(exc)

        t1 = threading.Thread(target=worker, args=("msg_son", son_jid, 0.0))
        t2 = threading.Thread(target=worker, args=("msg_mom", mom_jid, 0.05))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(results["msg_son"][0], 200)
        self.assertEqual(results["msg_mom"][0], 200)
        self.assertIs(results["msg_son"][1].get("queued"), True)
        self.assertIs(results["msg_mom"][1].get("queued"), True)
        self.assertTrue(srv.wait_until_idle(timeout=5.0))
        self.assertEqual(max_concurrent, 1)
        self.assertEqual(records["msg_son"], (("少爷", son_jid), ("少爷", son_jid)))
        self.assertEqual(records["msg_mom"], (("夫人", mom_jid), ("夫人", mom_jid)))
        sent_map = dict(waha.sent)
        self.assertEqual(sent_map[son_jid], f"少爷|{son_jid}|少爷|{son_jid}")
        self.assertEqual(sent_map[mom_jid], f"夫人|{mom_jid}|夫人|{mom_jid}")

    def test_ignored_and_outsider_requests_do_not_wait_for_controller_lock(self) -> None:
        son_jid = "601111111111@c.us"
        outsider_jid = "601999999999@c.us"
        reg = PersonRegistry(
            people=[PersonRecord(person_id="p_son", canonical_name="少爷", role="owner", wa_jids=(son_jid,))]
        )
        self.addCleanup(reg.close)

        started = threading.Event()
        release = threading.Event()

        class _BlockingCtrl:
            def __init__(self) -> None:
                self.sandbox = LiveBackend()

            def run(self, goal: str, **kwargs: Any) -> RunTrace:
                started.set()
                release.wait(timeout=5.0)
                return RunTrace(mode="native", goal=goal, status="final_answer", final_output="done")

        waha = _FakeWahaClient()
        srv = create_waha_server(
            host="127.0.0.1",
            port=0,
            waha_client=waha,
            controller=_BlockingCtrl(),
            person_registry=reg,
        )
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        son_code, son_body = _post_webhook(
            port,
            {"event": "message", "payload": {"id": "m_son", "from": son_jid, "fromMe": False, "body": "你好"}},
            timeout=1.5,
        )
        self.assertEqual(son_code, 200)
        self.assertIs(son_body.get("queued"), True)
        try:
            self.assertTrue(started.wait(timeout=3.0), "blocking controller did not start")

            code_ign, body_ign = _post_webhook(
                port,
                {"event": "message", "payload": {"id": "m_ign", "from": son_jid, "fromMe": True, "body": "ignored"}},
                timeout=1.5,
            )
            self.assertEqual(code_ign, 200)
            self.assertIs(body_ign.get("ignored"), True)

            code_out, body_out = _post_webhook(
                port,
                {
                    "event": "message",
                    "payload": {
                        "id": "m_out",
                        "from": outsider_jid,
                        "fromMe": False,
                        "body": "我是快递送货的，包裹放门口了",
                    },
                },
                timeout=1.5,
            )
            self.assertEqual(code_out, 200)
            self.assertIs(body_out.get("ignored"), True)
        finally:
            release.set()

        self.assertTrue(srv.wait_until_idle(timeout=5.0))
        self.assertIn((son_jid, "done"), waha.sent)


if __name__ == "__main__":
    unittest.main()
