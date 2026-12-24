"""Tests for the AgentScope FILE tool and incoming-file conversation flow."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse, ChatUsage

from butler.agent_core import AgentScopeController, LocalModel, SessionStore
from butler.agent_files import file_arrival_note
from butler.agent_tools import ButlerTools
from butler.backend import LiveBackend
from butler.controller import ButlerConfig
from butler.history_store import ChatHistoryStore
from butler.identity import PeopleStore, PersonRegistry
from butler.message_store import MessageStore
from butler.permissions import PermissionStore
from butler.reminders import TZ_PLUS8
from butler.vault import VaultService, VaultStore, register_vault_tools
from butler.waha_adapter import WahaClient, create_waha_server

from .test_feature8_files import (
    _FakeClock,
    _FakeScanner,
    _FakeWahaFileServer,
    _StubOcr,
    _make_image_bytes,
    _make_pdf_bytes,
    _post_webhook,
)

NOW = datetime(2026, 12, 22, 13, 0, tzinfo=TZ_PLUS8)


class _VaultEnv:
    def __init__(self, root: Path, fake_waha: _FakeWahaFileServer, *, ocr: Any = None, seed: bool = True) -> None:
        self.root = root
        self.db = root / "butler.db"
        self.clock = _FakeClock(NOW)
        self.people = PeopleStore(self.db)
        if seed:
            self.people.add_person("p_owner", "房主甲", "owner", default_room="书房")
            self.people.bind("601000000001@c.us", "p_owner")
            self.people.add_person("p_family", "家人乙", "family", default_room="客厅")
            self.people.bind("601000000002@c.us", "p_family")
            self.people.add_person("p_other", "家人丁", "family", default_room="次卧")
            self.people.bind("601000000004@c.us", "p_other")
        self.registry = PersonRegistry(people_store=self.people, sqlite_path=self.db)
        self.history = ChatHistoryStore(db_path=self.db)
        self.messages = MessageStore(db_path=self.db)
        self.permissions = PermissionStore(db_path=self.db)
        self.vault_store = VaultStore(
            db_path=self.db,
            vault_dir=root / "vault",
            staging_dir=root / "vault_staged",
            now_fn=self.clock.now,
        )
        self.client = WahaClient(base_url=fake_waha.base_url, api_key="fake-key", session="default", timeout=5.0)
        self.backend = LiveBackend(
            caller="房主甲",
            chat_type="dm",
            chat_id="601000000001@c.us",
            person_registry=self.registry,
            history_store=self.history,
            permission_store=self.permissions,
        )
        self.vault = VaultService(
            store=self.vault_store,
            backend=self.backend,
            waha_client=self.client,
            message_store=self.messages,
            person_registry=self.registry,
            scanner=_FakeScanner(mode="clean"),
            ocr_engine=ocr if ocr is not None else _StubOcr(),
        )
        register_vault_tools(self.backend, self.vault)
        self.tools = ButlerTools(self.backend, lambda: NOW)
        self.entries: dict[str, dict[str, Any]] = {}

    def stage(
        self,
        data: bytes,
        *,
        owner_id: str = "p_owner",
        owner_name: str = "房主甲",
        chat_id: str = "601000000001@c.us",
        chat_type: str = "dm",
        filename: str = "doc.pdf",
    ) -> Any:
        return self.vault.stage_incoming_file(
            data=data,
            owner_person_id=owner_id,
            owner_name=owner_name,
            chat_id=chat_id,
            chat_type=chat_type,
            original_filename=filename,
        )

    def as_person(self, caller: str, chat_type: str = "dm", chat_id: str | None = None) -> None:
        self.backend.caller = caller
        self.backend.chat_type = chat_type
        if chat_id is not None:
            self.backend.chat_id = chat_id
        elif chat_type == "group":
            self.backend.chat_id = "1200000001@g.us"
        else:
            self.backend.chat_id = {
                "房主甲": "601000000001@c.us",
                "家人乙": "601000000002@c.us",
                "家人丁": "601000000004@c.us",
            }[caller]

    def run_tool(self, **args: Any) -> dict[str, Any]:
        return self.tools.run("file", args, self.entries)

    def close(self) -> None:
        for obj in (
            self.vault_store,
            self.permissions,
            self.messages,
            self.history,
            self.registry,
            self.people,
        ):
            obj.close()


class _Script:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.seen: list[str] = []

    async def __call__(
        self, model: Any, name: str, messages: list, tools: Any = None, tool_choice: Any = None, **kw: Any
    ) -> ChatResponse:
        self.seen.append("\n".join(m.model_dump_json() for m in messages))
        answer = self.answers.pop(0)
        if isinstance(answer, str):
            content = [TextBlock(text=answer)]
        else:
            content = [ToolCallBlock(id=f"c{len(self.seen)}", name=answer[0], input=answer[1])]
        return ChatResponse(content=content, is_last=True, usage=ChatUsage(input_tokens=100, output_tokens=5, time=0.1))


class TestAgentFileTool(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.waha = _FakeWahaFileServer()
        self.addCleanup(self.waha.close)
        self.env = _VaultEnv(Path(self._td.name), self.waha, ocr=_StubOcr("Insurans kereta"))
        self.addCleanup(self._td.cleanup)
        self.addCleanup(self.env.close)

    def test_file_tool_only_offered_when_vault_registered(self) -> None:
        self.assertIn("file", [t["name"] for t in self.env.tools.available()])
        bare = ButlerTools(LiveBackend(caller="房主甲"), lambda: NOW)
        self.assertNotIn("file", [t["name"] for t in bare.available()])

    def test_save_variants_and_identity_expiry(self) -> None:
        self.assertFalse(self.env.run_tool(action="save", title="空")["ok"])

        self.env.stage(_make_pdf_bytes("Warranty\nValid until 2027-06-30"), filename="ac.pdf")
        unnamed = self.env.run_tool(action="save")
        self.assertEqual((unnamed["ok"], unnamed["file"]["title"]), (True, "ac"))
        self.env.stage(_make_pdf_bytes("Warranty\nValid until 2027-06-30 aircon"), filename="ac.pdf")

        saved = self.env.run_tool(action="save", title="冷气保修单", notes="客厅、保修")
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["file"]["title"], "冷气保修单")
        self.assertEqual(saved["file"]["notes"], "客厅、保修")
        self.assertEqual(saved["file"]["visibility"], "共享")
        self.assertIn("2027年6月30日", saved["expiry"])

        # Multiple staged files -> return candidates, then pick by id or filename
        s1 = self.env.stage(_make_image_bytes("PNG"), filename="front.png")
        self.env.stage(_make_image_bytes("PNG"), filename="back.png")
        amb = self.env.run_tool(action="save", title="收据")
        self.assertFalse(amb["ok"])
        self.assertEqual(len(amb["candidates"]), 2)
        picked = self.env.run_tool(action="save", file=s1.staging_id, title="正面收据")
        self.assertTrue(picked["ok"])
        self.assertEqual(picked["file"]["title"], "正面收据")

        # Remaining back.png can be picked by filename, then identity doc auto-becomes private
        picked2 = self.env.run_tool(action="save", file="back.png", title="背面收据")
        self.assertTrue(picked2["ok"])
        self.env.stage(_make_pdf_bytes("Passport Malaysia"), filename="passport.pdf")
        id_saved = self.env.run_tool(action="save", title="我的护照")
        self.assertTrue(id_saved["ok"])
        self.assertEqual(id_saved["file"]["visibility"], "私密")
        self.assertNotEqual(id_saved["file"]["title"], "[SENSITIVE]")
        self.assertIn("护照", id_saved["file"]["title"])

    def test_private_file_not_visible_to_another_person(self) -> None:
        self.env.as_person("家人乙", "dm")
        self.env.stage(
            _make_pdf_bytes("Passport Malaysia"),
            owner_id="p_family",
            owner_name="家人乙",
            chat_id="601000000002@c.us",
            filename="passport.pdf",
        )
        saved = self.env.run_tool(action="save", title="我的护照")
        priv_id = saved["file"]["file_id"]

        # Another person in DM cannot find it and receives no others_private leak
        self.env.as_person("房主甲", "dm")
        found_dm = self.env.run_tool(action="find", file="护照")
        self.assertTrue(found_dm["ok"])
        self.assertEqual(found_dm["files"], "没有找到")
        self.assertNotIn("others_private", found_dm)

        # In group chat also hidden
        self.env.as_person("房主甲", "group")
        found_grp = self.env.run_tool(action="find", file="护照")
        self.assertEqual(found_grp["files"], "没有找到")
        self.assertNotIn("others_private", found_grp)

        # Even using the exact doc_id directly, backend permission checks block send/change/delete
        self.env.as_person("房主甲", "dm")
        self.assertFalse(self.env.run_tool(action="send", file=priv_id, to="dm")["ok"])
        self.assertFalse(self.env.run_tool(action="change", file=priv_id, title="偷改")["ok"])
        self.assertFalse(self.env.run_tool(action="delete", file=priv_id)["ok"])
        self.assertEqual(self.waha.sent_files, [])

    def test_two_similar_names_and_id_reuse(self) -> None:
        self.env.stage(_make_pdf_bytes("Living room AC"), filename="ac1.pdf")
        f1 = self.env.run_tool(action="save", title="客厅冷气保修单")["file"]["file_id"]
        self.env.stage(_make_pdf_bytes("Master bedroom AC"), filename="ac2.pdf")
        f2 = self.env.run_tool(action="save", title="主卧冷气保修单")["file"]["file_id"]

        # Ambiguous request returns candidates and does not send/delete/change anything
        amb_send = self.env.run_tool(action="send", file="冷气保修单")
        self.assertFalse(amb_send["ok"])
        self.assertEqual({c["file_id"] for c in amb_send["candidates"]}, {f1, f2})
        self.assertEqual(self.waha.sent_files, [])

        amb_chg = self.env.run_tool(action="change", file="冷气保修单", notes="保修")
        self.assertFalse(amb_chg["ok"])
        self.assertEqual(len(amb_chg["candidates"]), 2)

        amb_del = self.env.run_tool(action="delete", file="冷气保修单")
        self.assertFalse(amb_del["ok"])
        self.assertEqual(len(amb_del["candidates"]), 2)

        # Specific name narrows to the right document
        one = self.env.run_tool(action="send", file="客厅的冷气保修单")
        self.assertTrue(one["ok"])
        self.assertEqual(one["file"]["file_id"], f1)
        self.assertEqual(len(self.waha.sent_files), 1)

        # Id from earlier result works directly
        by_id = self.env.run_tool(action="change", file=f2, title="主卧空调保修单")
        self.assertTrue(by_id["ok"])
        self.assertEqual(by_id["file"]["title"], "主卧空调保修单")

    def test_the_model_chooses_from_the_real_files(self) -> None:
        for title, who in (("11月电费单", "共享"), ("12月电费单", "共享"), ("日记", "私密")):
            self.env.stage(_make_pdf_bytes(title), filename="x.pdf")
            self.env.run_tool(action="save", title=title, visibility=who)

        def offered() -> list[str]:
            tool = next(t for t in self.env.tools.available() if t["name"] == "file")
            return tool["input_schema"]["properties"]["which"]["items"]["enum"]

        self.assertEqual(offered(), ["11月电费单", "12月电费单", "日记", "没有这一份"])
        both = self.env.run_tool(action="send", which=["11月电费单", "12月电费单"])
        self.assertEqual((both["ok"], len(both["candidates"])), (False, 2))
        self.assertFalse(self.env.run_tool(action="send", which=["没有这一份"])["ok"])
        self.assertEqual(self.waha.sent_files, [])
        self.assertTrue(self.env.run_tool(action="delete", which=["11月电费单"])["ok"])
        self.assertIn("11月电费单（已删除）", offered())
        self.assertTrue(self.env.run_tool(action="restore", which=["11月电费单（已删除）"])["ok"])
        self.env.as_person("家人乙", "dm")
        self.assertNotIn("日记", offered())
        self.assertFalse(self.env.run_tool(action="send", which=["日记"])["ok"])
        self.assertEqual(self.waha.sent_files, [])

    def test_find_nothing_missing_and_ocr(self) -> None:
        self.assertEqual(self.env.run_tool(action="find")["files"], "没有找到")
        miss = self.env.run_tool(action="find", file="水费单")
        self.assertTrue(miss["ok"])
        self.assertEqual(miss["files"], "没有找到")

        self.env.stage(_make_image_bytes("PNG"), filename="car.png")
        self.env.run_tool(action="save", title="汽车保单")
        found = self.env.run_tool(action="find", file="insurans kereta")
        self.assertTrue(found["ok"])
        self.assertEqual(found["files"][0]["title"], "汽车保单")

    def test_a_list_of_everything_leaves_out_what_others_keep_private(self) -> None:
        for title, words, who in (("家规", "house rules", "共享"), ("日记", "diary", "私密"), ("旧单", "old bill", "共享")):
            self.env.stage(_make_pdf_bytes(words), filename="x.pdf")
            self.env.run_tool(action="save", title=title, visibility=who)
        self.env.run_tool(action="delete", file="旧单")
        self.assertEqual({f["title"] for f in self.env.run_tool(action="find")["files"]}, {"家规", "日记"})
        self.env.as_person("家人乙", "dm")
        self.env.entries = {}
        self.assertEqual([f["title"] for f in self.env.run_tool(action="find")["files"]], ["家规"])

    def test_what_a_document_says(self) -> None:
        for title, words in (("保修单", "Washing machine. Expiry date: 15 March 2028"), ("租约", "Rent RM 1000 " + "x " * 300)):
            self.env.stage(_make_pdf_bytes(words), filename="x.pdf")
            self.env.run_tool(action="save", title=title)
        found = self.env.run_tool(action="find", file="保修单")["files"][0]
        self.assertIn("2028年3月15日", found["expiry"])
        self.assertIn("Washing machine", found["contents"])
        self.assertEqual(self.env.run_tool(action="find", file="租约")["files"][0]["expiry"], "没有写")

        self.env.stage(_make_pdf_bytes("Fridge"), filename="x.pdf")
        self.env.run_tool(action="save", title="冰箱保修单")
        both = {f["title"]: f for f in self.env.run_tool(action="find", file="保修单")["files"]}
        self.assertIn("Washing machine", both["保修单"]["contents"])
        self.assertNotIn("contents", both["冰箱保修单"])
        by_id = self.env.run_tool(action="find", file=both["冰箱保修单"]["file_id"])["files"]
        self.assertEqual([(f["title"], f["contents"]) for f in by_id], [("冰箱保修单", "Fridge")])

        self.env.stage(_make_pdf_bytes("Passport Malaysia A0000000 Date of expiry 01 Feb 2030"), filename="p.pdf")
        self.assertNotIn("A0000000", json.dumps(self.env.run_tool(action="save"), ensure_ascii=False))
        self.env.run_tool(action="save", title="我的护照")
        passport = self.env.run_tool(action="find", file="护照")["files"][0]
        self.assertIn("2030年2月1日", passport["expiry"])
        self.assertNotIn("A0000000", json.dumps(passport, ensure_ascii=False))
        self.env.as_person("房主甲", "group")
        in_group = self.env.run_tool(action="find", file="护照")["files"][0]
        self.assertNotIn("2030", json.dumps(in_group, ensure_ascii=False))
        self.assertIn("不在群里说", in_group["expiry"])

    def test_a_similar_name_is_asked_about_not_acted_on(self) -> None:
        self.env.stage(_make_pdf_bytes("review"), filename="逆变器综述.pdf")
        self.assertTrue(self.env.run_tool(action="save", title="逆变器综述")["ok"])
        for action in ("delete", "send", "change"):
            self.assertFalse(self.env.run_tool(action=action, file="容错逆变器", title="新名字")["ok"])
        self.assertEqual(self.waha.sent_files, [])
        self.assertTrue(self.env.run_tool(action="delete", file="逆变器的综述")["ok"])

    def _name_the_family(self) -> None:
        """The owner's father is 家人乙; 家人乙's own father is not registered."""
        for who, word, target in (("房主甲", "爸爸", "家人乙"), ("房主甲", "爸", "家人乙"), ("房主甲", "妈", "家人丁"), ("家人乙", "儿子", "房主甲")):
            self.assertTrue(self.env.registry.set_alias(who, word, target)["ok"])

    def test_the_same_word_means_a_different_person_for_each_speaker(self) -> None:
        self._name_the_family()
        real = self.env.registry.real_names
        for said, meant in (
            ("我爸爸的护照", "家人乙的护照"),
            ("我爸的护照", "家人乙的护照"),
            ("我的爸爸护照", "家人乙护照"),
            ("我的护照", "房主甲的护照"),
            ("爸妈的结婚证", "家人乙和家人丁的结婚证"),
            ("老干妈的保修单", "老干妈的保修单"),
            ("家人乙的护照", "家人乙的护照"),
        ):
            self.assertEqual(real("房主甲", said), (meant, []))
        self.assertEqual(real("家人乙", "我儿子的护照"), ("房主甲的护照", []))
        self.assertEqual(real("家人乙", "我爸爸的护照"), ("我爸爸的护照", ["爸爸"]))

    def test_the_right_persons_paper_is_opened_when_everybody_has_one(self) -> None:
        people = [p.canonical_name for p in self.env.people.list_people() if p.role != "security"]
        for i, who in enumerate(people):
            self.env.stage(_make_pdf_bytes(f"Report number {i}"), filename=f"r{i}.pdf")
            self.assertTrue(self.env.run_tool(action="save", whose=who, title=f"{who}的报告", visibility="共享")["ok"])
        self.assertGreater(len(people), 1)
        for i, who in enumerate(people):
            files = self.env.run_tool(action="find", whose=who, file="报告")["files"]
            self.assertEqual([f["contents"] for f in files], [f"Report number {i}"])

    def test_relations_are_followed_from_person_to_person(self) -> None:
        P, R = self.env.people, self.env.registry
        for pid, name in (("p_a", "林大山"), ("p_b", "陈秀英"), ("p_c", "林志明"), ("p_d", "林志强"), ("p_e", "黄小燕")):
            P.add_person(pid, name, "family")
            R.set_alias("", name[1:], pid, scope="family")
        direct = {
            "p_a": {"老婆": "p_b", "大儿子": "p_c", "阿强": "p_d"},
            "p_b": {"老公": "p_a", "大儿子": "p_c", "阿强": "p_d"},
            "p_c": {"爸爸": "p_a", "爸": "p_a", "妈妈": "p_b", "妈": "p_b", "弟弟": "p_d", "女朋友": "p_e"},
            "p_d": {"爸爸": "p_a", "妈妈": "p_b", "哥哥": "p_c"},
            "p_e": {"男朋友": "p_c"},
        }
        for who, words in direct.items():
            for word, target in words.items():
                self.assertTrue(R.set_alias(who, word, target)["ok"])
        for parent in ("p_a", "p_b"):
            R.set_shared_word(parent, "儿子", ["p_c", "p_d"])
        for who, said, meant, unknown in (
            ("p_c", "我女朋友的护照", "黄小燕的护照", []),
            ("p_c", "小燕的护照", "黄小燕的护照", []),
            ("p_c", "我爸房间", "林大山房间", []),
            ("p_c", "爸爸妈妈的房间", "林大山和陈秀英的房间", []),
            ("p_c", "爸爸的妈妈的护照", "爸爸的妈妈的护照", ["爸爸的妈妈"]),
            ("p_c", "女朋友爸爸的护照", "女朋友爸爸的护照", ["女朋友爸爸"]),
            ("p_a", "大儿子的女朋友的护照", "黄小燕的护照", []),
            ("p_a", "黄小燕的护照", "黄小燕的护照", []),
            ("p_a", "阿强的护照", "林志强的护照", []),
            ("p_a", "我儿子的护照", "我儿子的护照", ["儿子（林志明或林志强）"]),
            ("p_d", "哥哥的女朋友的护照", "黄小燕的护照", []),
            ("p_d", "女朋友的护照", "女朋友的护照", ["女朋友"]),
            ("p_e", "男朋友的爸爸的护照", "林大山的护照", []),
            ("p_e", "我男朋友弟弟的护照", "林志强的护照", []),
        ):
            with self.subTest(who=who, said=said):
                self.assertEqual(R.real_names(who, said), (meant, unknown))
        self.assertIn("大儿子的女朋友（黄小燕）", R.render_caller_view("p_a"))
        self.assertIn("男朋友的爸爸（林大山）", R.render_caller_view("p_e"))

    def test_a_father_asking_for_his_fathers_papers_does_not_get_his_own(self) -> None:
        self._name_the_family()
        self.env.stage(_make_pdf_bytes("warranty"), filename="a.pdf")
        saved = self.env.run_tool(action="save", title="爸爸的体检报告", visibility="共享")
        self.assertEqual(saved["file"]["title"], "家人乙的体检报告")
        self.env.as_person("家人乙")
        asked = self.env.run_tool(action="delete", file="我爸爸的体检报告")
        self.assertFalse(asked["ok"])
        self.assertIn("爸爸", asked["unknown_person"])
        for action in ("find", "send", "delete"):
            asked = self.env.run_tool(action=action, whose="爸爸", file="体检报告")
            self.assertEqual((asked["ok"], "爸爸" in asked["unknown_person"]), (False, True))
        self.assertEqual(len(self.env.run_tool(action="find", whose="我")["files"]), 1)
        self.assertTrue(self.env.run_tool(action="send", whose="我", file="体检报告")["ok"])
        self.env.as_person("房主甲")
        self.assertFalse(self.env.run_tool(action="send", whose="我", file="体检报告")["ok"])
        self.assertTrue(self.env.run_tool(action="send", whose="爸爸", file="体检报告")["ok"])

    def test_a_passport_is_labelled_with_the_person_it_belongs_to(self) -> None:
        self._name_the_family()
        self.env.stage(_make_pdf_bytes("PASSPORT"), filename="p.pdf")
        self.assertEqual(self.env.run_tool(action="save", whose="爸爸", title="护照")["file"]["title"], "家人乙的护照")

    def _save_own_passport(self) -> None:
        self.env.stage(_make_pdf_bytes("PASSPORT"), filename="p.pdf")
        self.assertTrue(self.env.run_tool(action="save", title="房主甲的护照", visibility="共享")["ok"])
        self.env.stage(_make_pdf_bytes("car policy"), filename="q.pdf")
        self.assertTrue(self.env.run_tool(action="save", title="汽车保险单", visibility="共享")["ok"])

    def test_an_outsiders_paper_that_is_not_here_sends_nothing(self) -> None:
        self._save_own_passport()
        for asked in ({"which": ["房主甲的护照"]}, {"file": "护照"}, {"which": ["汽车保险单"]}, {"file": "汽车保险单"}):
            result = self.env.run_tool(action="send", whose="别的人", **asked)
            self.assertFalse(result["ok"])
            self.assertNotIn("did", result)
        self.assertEqual(self.waha.sent_files, [])

    def test_an_outsiders_paper_that_is_here_is_sent(self) -> None:
        self._save_own_passport()
        self.env.stage(_make_pdf_bytes("tenancy"), filename="t.pdf")
        saved = self.env.run_tool(action="save", whose="别的人", title="租客的租约", visibility="共享")
        self.assertEqual(saved["file"]["title"], "租客的租约")
        self.assertTrue(self.env.run_tool(action="send", whose="别的人", which=["租客的租约"])["ok"])
        self.assertTrue(self.env.run_tool(action="send", whose="别的人", file="租约")["ok"])
        self.assertEqual(len(self.waha.sent_files), 2)

    def test_asking_for_everything_lists_everything(self) -> None:
        for i in range(12):
            self.env.stage(_make_pdf_bytes(f"paper {i}"), filename=f"p{i}.pdf")
            self.assertTrue(self.env.run_tool(action="save", title=f"文件{i}")["ok"])
        self.assertEqual(len(self.env.run_tool(action="find")["files"]), 12)

    def test_a_new_name_shows_everywhere(self) -> None:
        self.env.stage(_make_pdf_bytes("warranty"), filename="a.pdf")
        self.env.run_tool(action="save", title="保修单")
        self.env.people.update_person("p_owner", canonical_name="真名甲", address="先生")
        self.env.backend.caller = "真名甲"
        self.assertEqual(self.env.run_tool(action="find", file="保修单")["files"][0]["whose"], "真名甲，就是对方自己")

    def test_an_arriving_file_shows_how_it_begins(self) -> None:
        bill = self.env.stage(_make_pdf_bytes("Water bill December"), filename="x.pdf")
        self.assertIn("Water bill December", file_arrival_note("x.pdf", beginning=bill.beginning))
        passport = self.env.stage(_make_pdf_bytes("Passport Malaysia A0000000"), filename="p.pdf")
        self.assertEqual(passport.beginning, "护照")

    def test_found_by_meaning_is_only_a_maybe(self) -> None:
        for title, words in (("九级逆变器", "Harmonic suppression"), ("租约", "Tenancy agreement")):
            self.env.stage(_make_pdf_bytes(words), filename="x.pdf")
            self.env.run_tool(action="save", title=title)
        asked: list[int] = []

        def embed(texts: list[str]) -> list[list[float]]:
            asked.append(len(texts))
            return [[1.0, 0.0] if "谐波" in t or "Harmonic" in t else [0.0, 1.0] for t in texts]

        self.assertEqual(self.env.run_tool(action="find", file="谐波")["files"], "没有找到")
        self.env.vault.embed_fn = embed
        found = self.env.run_tool(action="find", file="谐波")
        self.assertEqual([f["title"] for f in found["maybe"]], ["九级逆变器", "租约"])
        self.assertIn("一共 2 份", found["note"])
        self.assertFalse(self.env.run_tool(action="send", file="谐波")["ok"])
        self.assertEqual(self.waha.sent_files, [])
        self.assertEqual(asked, [3, 1])  # each document is read once

    def test_group_chat_send_rules(self) -> None:
        shared_pdf = _make_pdf_bytes("Shared House Insurance")
        priv_pdf = _make_pdf_bytes("Passport Malaysia")
        self.env.as_person("家人乙", "dm")
        self.env.stage(shared_pdf, owner_id="p_family", owner_name="家人乙", chat_id="601000000002@c.us", filename="h.pdf")
        self.env.run_tool(action="save", title="房屋保险单")
        self.env.stage(priv_pdf, owner_id="p_family", owner_name="家人乙", chat_id="601000000002@c.us", filename="p.pdf")
        self.env.run_tool(action="save", title="我的护照")

        # Shared file asked for in group defaults to here (the group chat)
        self.env.as_person("家人乙", "group")
        s_grp = self.env.run_tool(action="send", file="房屋保险单")
        self.assertTrue(s_grp["ok"])
        self.assertEqual(s_grp["sent_to"], "当前群聊")
        self.assertEqual(self.waha.sent_files[-1]["chatId"], "1200000001@g.us")
        self.assertEqual(self.waha.sent_files[-1]["data"], shared_pdf)

        # Private file asked for in group with default 'here' is refused by backend
        denied = self.env.run_tool(action="send", file="我的护照")
        self.assertFalse(denied["ok"])
        self.assertIn("私聊", denied["error"])

        # Explicit to='dm' sends private file to owner's private chat byte-for-byte
        s_dm = self.env.run_tool(action="send", file="我的护照", to="dm")
        self.assertTrue(s_dm["ok"])
        self.assertEqual(s_dm["sent_to"], "私聊")
        self.assertEqual(self.waha.sent_files[-1]["chatId"], "601000000002@c.us")
        self.assertEqual(self.waha.sent_files[-1]["data"], priv_pdf)

        # Non-owner in group cannot delete shared file
        self.env.as_person("家人丁", "group")
        self.assertFalse(self.env.run_tool(action="delete", file="房屋保险单")["ok"])

    def test_change_noop_delete_and_restore(self) -> None:
        self.env.stage(_make_pdf_bytes("Old receipt"), filename="r.pdf")
        saved = self.env.run_tool(action="save", title="旧收据", notes="杂费", visibility="私密")
        fid = saved["file"]["file_id"]

        self.assertIn("missing", self.env.run_tool(action="change", file=fid))
        self.assertIn("本来就是这样", self.env.run_tool(action="change", file=fid, visibility="私密")["did"])
        self.assertIn("本来就是这样", self.env.run_tool(action="change", file=fid, title="旧收据")["did"])

        updated = self.env.run_tool(action="change", file="旧收据", notes="装修、2026", visibility="共享")
        self.assertTrue(updated["ok"])
        self.assertEqual(updated["file"]["notes"], "装修、2026")
        self.assertEqual(updated["file"]["visibility"], "共享")

        # Restore before delete is rejected honestly
        self.assertFalse(self.env.run_tool(action="restore", file=fid)["ok"])

        deleted = self.env.run_tool(action="delete", file="旧收据")
        self.assertTrue(deleted["ok"])
        self.assertFalse(self.env.run_tool(action="delete", file=fid)["ok"])
        self.assertFalse(self.env.run_tool(action="send", file="旧收据")["ok"])

        found_after = self.env.run_tool(action="find", file="旧收据")
        self.assertEqual(found_after["files"], "没有找到")
        self.assertEqual(found_after["deleted"][0]["file_id"], fid)

        restored = self.env.run_tool(action="restore", file="旧收据")
        self.assertTrue(restored["ok"])
        self.assertEqual(self.env.run_tool(action="find", file="旧收据")["files"][0]["file_id"], fid)


class TestWahaArrivalWithAgentScope(unittest.TestCase):
    def _make_server(self, root: Path, waha: _FakeWahaFileServer, *, seed: bool = True) -> tuple[_VaultEnv, AgentScopeController, Any, threading.Thread]:
        env = _VaultEnv(root, waha, ocr=_StubOcr("Insurans kereta"), seed=seed)
        ctrl = AgentScopeController(ButlerConfig(model="scripted"), env.backend, SessionStore(str(env.db)), now_fn=lambda: NOW)
        server = create_waha_server(
            host="127.0.0.1",
            port=0,
            waha_client=env.client,
            controller=ctrl,
            person_registry=env.registry,
            history_store=env.history,
            people_store=env.people,
            message_store=env.messages,
            webhook_hmac_key="test-hmac-secret",
            require_hmac=True,
            vault_service=env.vault,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return env, ctrl, server, thread

    def _stop(self, env: _VaultEnv, ctrl: AgentScopeController, server: Any, thread: threading.Thread) -> None:
        server.shutdown()
        thread.join(timeout=5.0)
        server.server_close()
        ctrl.close()
        env.close()

    def _script(self, *answers: Any) -> _Script:
        script = _Script(*answers)

        async def call(model: Any, *args: Any, **kwargs: Any) -> ChatResponse:
            return await script(model, *args, **kwargs)

        for name, fake in (("_call_api", call), ("intents", AsyncMock(return_value=[])), ("only_heard", AsyncMock(return_value=False)), ("choose_one", AsyncMock(return_value="A"))):
            patcher = patch.object(LocalModel, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        return script

    def _send_media(self, port: int, msg_id: str, url: str, body: str, *, mimetype: str, filename: str, msg_type: str) -> None:
        _post_webhook(
            port,
            {
                "event": "message",
                "payload": {
                    "id": msg_id,
                    "from": "601000000001@c.us",
                    "fromMe": False,
                    "type": msg_type,
                    "hasMedia": True,
                    "body": body,
                    "media": {"url": url, "mimetype": mimetype, "filename": filename},
                },
            },
        )

    def _send_text(self, port: int, msg_id: str, body: str) -> None:
        _post_webhook(
            port,
            {"event": "message", "payload": {"id": msg_id, "from": "601000000001@c.us", "fromMe": False, "body": body}},
        )

    def test_file_without_caption_other_turn_and_restart(self) -> None:
        waha = _FakeWahaFileServer()
        self.addCleanup(waha.close)
        waha.media_map["/api/files/default/ac.png"] = (_make_image_bytes("PNG"), "image/png")

        script = self._script(
            "明天没有安排。",
            ("file", '{"action": "save", "whose": "没说", "title": "冷气保修单"}'),
            "已存好：冷气保修单。",
        )
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td) / "data"
            env, ctrl, server, thread = self._make_server(root, waha, seed=True)
            try:
                self._send_media(server.server_address[1], "m1", "/api/files/default/ac.png", "", mimetype="image/png", filename="ac.png", msg_type="image")
                self.assertTrue(server.wait_until_idle(5.0))
                self.assertIn("要不要帮您存下来", waha.sent_texts[-1]["text"])

                # Unrelated question first
                self._send_text(server.server_address[1], "m2", "明天有什么安排")
                self.assertTrue(server.wait_until_idle(5.0))
                self.assertIn("刚发来一张图片：ac.png", script.seen[0])
            finally:
                self._stop(env, ctrl, server, thread)

            # Restart before saving
            env2, ctrl2, server2, thread2 = self._make_server(root, waha, seed=False)
            try:
                self._send_text(server2.server_address[1], "m3", "存起来，叫冷气保修单")
                self.assertTrue(server2.wait_until_idle(5.0))
                self.assertIn("刚发来一张图片：ac.png", script.seen[1])
                self.assertEqual(env2.vault_store.list_documents(include_deleted=False)[0]["title"], "冷气保修单")
            finally:
                self._stop(env2, ctrl2, server2, thread2)

    def test_file_with_caption_includes_arrival_note(self) -> None:
        waha = _FakeWahaFileServer()
        self.addCleanup(waha.close)
        waha.media_map["/api/files/default/house.pdf"] = (_make_pdf_bytes("House Insurance\nValid until 2027-05-20"), "application/pdf")
        script = self._script(("file", '{"action": "save", "whose": "没说", "title": "房屋保险"}'), "存好了：房屋保险。")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            env, ctrl, server, thread = self._make_server(Path(td) / "data", waha, seed=True)
            try:
                self._send_media(
                    server.server_address[1],
                    "c1",
                    "/api/files/default/house.pdf",
                    "帮我存下来，叫房屋保险",
                    mimetype="application/pdf",
                    filename="house.pdf",
                    msg_type="document",
                )
                self.assertTrue(server.wait_until_idle(5.0))
                self.assertIn("刚发来一份文件：house.pdf", script.seen[0])
                self.assertIn("帮我存下来，叫房屋保险", script.seen[0])
                self.assertEqual(env.vault_store.list_documents(include_deleted=False)[0]["title"], "房屋保险")
                self.assertIn("2027年5月20日", waha.sent_texts[-1]["text"])
            finally:
                self._stop(env, ctrl, server, thread)

    def test_locked_pdf_password_never_enters_session(self) -> None:
        waha = _FakeWahaFileServer()
        self.addCleanup(waha.close)
        secret_pw = "OnlyOncePw!"
        waha.media_map["/api/files/default/med.pdf"] = (_make_pdf_bytes("Medical Checkup", password=secret_pw), "application/pdf")
        waha.media_map["/api/files/default/med2.pdf"] = (_make_pdf_bytes("Blood Test", password=secret_pw), "application/pdf")

        script = self._script(
            ("file", '{"action": "save", "whose": "没说", "title": "体检报告"}'),
            "存好了：体检报告。",
            ("file", '{"action": "save", "whose": "没说", "title": "血检报告"}'),
            "存好了：血检报告。",
        )
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            env, ctrl, server, thread = self._make_server(Path(td) / "data", waha, seed=True)
            try:
                port = server.server_address[1]
                # Case 1: no caption -> wrong password -> right password -> follow-up save
                self._send_media(port, "l1", "/api/files/default/med.pdf", "", mimetype="application/pdf", filename="med.pdf", msg_type="document")
                self.assertTrue(server.wait_until_idle(5.0))
                self._send_text(port, "l2", "BadPw1")
                self.assertTrue(server.wait_until_idle(5.0))
                self.assertIn("密码不对", waha.sent_texts[-1]["text"])
                self._send_text(port, "l3", secret_pw)
                self.assertTrue(server.wait_until_idle(5.0))
                self.assertIn("解锁并读出文字", waha.sent_texts[-1]["text"])
                self._send_text(port, "l4", "存成体检报告")
                self.assertTrue(server.wait_until_idle(5.0))

                # Case 2: with pending caption -> right password -> auto-runs controller without password
                self._send_media(port, "l5", "/api/files/default/med2.pdf", "存成血检报告", mimetype="application/pdf", filename="med2.pdf", msg_type="document")
                self.assertTrue(server.wait_until_idle(5.0))
                self._send_text(port, "l6", secret_pw)
                self.assertTrue(server.wait_until_idle(5.0))

                session_dump = ctrl.sessions.load("601000000001@c.us", "房主甲").state.model_dump_json()
                self.assertNotIn(secret_pw, session_dump)
                self.assertNotIn("BadPw1", session_dump)
                self.assertIn("已解锁刚才的加密文件：med.pdf", script.seen[0])
                self.assertIn("已解锁刚才的加密文件：med2.pdf", script.seen[2])
                titles = {d["title"] for d in env.vault_store.list_documents(include_deleted=False)}
                self.assertEqual(titles, {"体检报告", "血检报告"})
            finally:
                self._stop(env, ctrl, server, thread)

    def test_letters_match_whole_words_only(self) -> None:
        from butler.vault import _match_score

        self.assertEqual(_match_score("ic", "graduation certificate electrical"), 0.0)
        self.assertGreater(_match_score("IC", "陈先生ic正面"), 0.0)
        self.assertGreater(_match_score("passport", "malaysia passport 护照"), 0.0)


if __name__ == "__main__":
    unittest.main()
