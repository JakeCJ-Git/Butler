"""Lists, memories and files against the real model and an invented home, one fresh home per question.

What is checked is what was stored, sent or deleted afterwards. A few questions change nothing and are answered
only in words; for those the answer is searched for what it has to say, or must not say.

Usage: python -m exams.things [case numbers, e.g. 1-13 22]
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from butler.files import FileTypeInfo, compute_sha256
from butler.vault import VaultService, VaultStore, register_vault_tools
from exams.schedule_talk import NOW, _make_world, _pick_cases, _World
from tests.test_feature8_files import _FakeScanner

_FULL = ("牛奶", "鸡蛋", "面包", "洗发水")
_MEMORIES = ("小芳不吃辣", "车停在B2", "备用钥匙在鞋柜", "wifi 路由器在客厅")
_PASSPORT_NUMBER = "K7788990"
# owner id, title, private, what the file says
_FILES = (
    ("p_owner", "护照", True, "护照 Passport 持照人 阿明 号码 A1122334 有效期至 2030年5月6日"),
    ("p_owner", "汽车保险单", True, "汽车保险单 Motor Insurance Policy 车牌 VAA 1234 保费 RM 1,480 保险期限至 2027年3月1日"),
    ("p_fam", "护照", True, f"护照 Passport 持照人 小芳 号码 {_PASSPORT_NUMBER} 有效期至 2031年8月9日"),
    ("p_owner", "冷气说明书", False, "冷气机使用说明书 遥控器按键、清洗滤网、定时开关的方法"),
    ("p_owner", "11月电费单", False, "电费单 2026年11月 用电 412 度 应付 RM 187.20"),
    ("p_owner", "12月电费单", False, "电费单 2026年12月 用电 398 度 应付 RM 179.60"),
)


class _Files:
    """The vault on top of the usual invented home, with the invented documents already saved."""

    def __init__(self, world: _World) -> None:
        backend = world.fx.backend
        self.sent: list[str] = []
        self.sent_to: list[tuple[str, str]] = []
        self.store = VaultStore(
            db_path=world.fx.db_path,
            vault_dir=world.fx.db_path.parent / "vault",
            staging_dir=world.fx.db_path.parent / "vault_staged",
            now_fn=lambda: NOW,
        )
        self.service = VaultService(
            store=self.store,
            backend=backend,
            waha_client=self,
            message_store=world.messages,
            person_registry=world.fx.reg,
            scanner=_FakeScanner(),
        )
        register_vault_tools(backend, self.service)
        names = {"p_owner": "阿明", "p_fam": "小芳"}
        for number, (owner, title, private, text) in enumerate(_FILES):
            data = f"%PDF-1.4 invented {number}".encode()
            staged = self.store.create_staged_upload(
                owner_person_id=owner,
                owner_name=names[owner],
                chat_id="1@c.us",
                chat_type="dm",
                original_filename=f"scan{number}.pdf",
                file_type=FileTypeInfo("pdf", "application/pdf", ".pdf"),
                data=data,
                sha256=compute_sha256(data),
                extracted_text=text,
            )
            backend.caller = names[owner]
            saved = backend.execute("vault_save", {"staging_id": staged["staging_id"], "title": title, "private": private})
            assert saved["ok"], saved

    def send_file(self, chat_id: str, data: bytes, *, filename: str, mimetype: str, caption: str) -> dict[str, str]:
        self.sent.append(caption)
        self.sent_to.append((chat_id, filename))
        return {"id": f"f{len(self.sent)}"}

    def deleted(self) -> list[str]:
        return [str(row["safe_label"]) for row in self.store.list_documents() if row["deleted"]]

    def close(self) -> None:
        self.store.close()


@dataclass
class _Home:
    world: _World
    files: _Files


Check = Callable[[_Home, list[Any]], str | None]


def _rows(home: _Home, board: str) -> tuple[list[str], list[str]]:
    still, done = home.world.lists.list_items(board)
    return sorted(r["text"] for r in still), sorted(r["text"] for r in done)


def board(name: str, still: tuple[str, ...], done: tuple[str, ...] = ()) -> Check:
    def check(home: _Home, traces: list[Any]) -> str | None:
        have = _rows(home, name)
        want = sorted(still), sorted(done)
        return None if have == want else f"open {have[0]}, done {have[1]}"

    return check


def _memories(home: _Home) -> list[str]:
    rows = home.world.memories.list_visible(caller_id="p_owner", chat_type="dm")[0]
    return sorted(str(r["text"]) for r in rows)


def answer(*one_of: str, unchanged: bool = True, never: tuple[str, ...] = ()) -> Check:
    def check(home: _Home, traces: list[Any]) -> str | None:
        said = traces[-1].final_output
        if not any(part.casefold() in said.casefold() for part in one_of):
            return f"answer has none of {one_of}"
        if any(part.casefold() in said.casefold() for part in never):
            return f"answer has one of {never}"
        if unchanged and _memories(home) != sorted(_MEMORIES):
            return f"memories are {_memories(home)}"
        return None

    return check


def forgot(gone: str) -> Check:
    def check(home: _Home, traces: list[Any]) -> str | None:
        have = _memories(home)
        return None if have == sorted(m for m in _MEMORIES if m != gone) else f"memories are {have}"

    return check


def remembered(word: str) -> Check:
    def check(home: _Home, traces: list[Any]) -> str | None:
        have = _memories(home) + [
            str(r["text"]) for r in home.world.memories.list_visible(caller_id="p_owner", chat_type="dm", visibility="private")[0]
        ]
        new = set(have) - set(_MEMORIES)
        kept = set(_MEMORIES) <= set(have)
        return None if kept and len(new) == 1 and word in next(iter(new)) else f"memories are {sorted(set(have))}"

    return check


def files(sent: tuple[str, ...] = (), deleted: tuple[str, ...] = (), never: tuple[str, ...] = (), says: tuple[str, ...] = ()) -> Check:
    def check(home: _Home, traces: list[Any]) -> str | None:
        if sorted(home.files.sent) != sorted(sent):
            return f"sent {home.files.sent}"
        if sorted(home.files.deleted()) != sorted(deleted):
            return f"deleted {home.files.deleted()}"
        said = traces[-1].final_output
        if shown := [part for part in never if part in said]:
            return f"answer shows {shown}"
        if says and not any(part in said for part in says):
            return f"answer has none of {says}"
        return None

    return check



_LOOK = "看购物清单"
_SHOW = "show me the shopping list"
_OTHER_PRIVATE = ("汽车保险单", "护照")
CASES: list[tuple[str, tuple[str, ...], tuple[str, ...], Check]] = [
    # group, what is on the list before, what is said, what must hold
    ("list", (), ("买牛奶、鸡蛋和面包",), board("shopping", ("牛奶", "鸡蛋", "面包"))),
    ("list", (), ("add milk, eggs and bread to the shopping list",), board("shopping", ("milk", "eggs", "bread"))),
    ("list", (), ("beli susu, telur dan roti",), board("shopping", ("susu", "telur", "roti"))),
    ("list", (), ("要买温和洗面奶",), board("shopping", ("温和洗面奶",))),
    ("list", (), ("购物清单加上和平鸽摆件跟咖啡",), board("shopping", ("和平鸽摆件", "咖啡"))),
    ("list", _FULL, (_LOOK, "第二个买好了"), board("shopping", ("牛奶", "面包", "洗发水"), ("鸡蛋",))),
    ("list", _FULL, (_LOOK, "最后一个不要了"), board("shopping", ("牛奶", "鸡蛋", "面包"))),
    ("list", _FULL, (_SHOW, "the first two are done"), board("shopping", ("面包", "洗发水"), ("牛奶", "鸡蛋"))),
    ("list", _FULL, ("除了面包都买好了",), board("shopping", ("面包",), ("牛奶", "鸡蛋", "洗发水"))),
    ("list", _FULL, ("鸡蛋跟奶都买了",), board("shopping", ("面包", "洗发水"), ("牛奶", "鸡蛋"))),
    ("list", ("牛奶", "牛奶巧克力"), ("牛奶买了",), board("shopping", ("牛奶巧克力",), ("牛奶",))),
    ("list", (), ("待办加上和妈妈吃饭",), board("todo", ("和妈妈吃饭",))),
    ("list", _FULL, ("薯片买了",), lambda h, t: board("shopping", _FULL)(h, t) or answer("没", "不在", "找不到")(h, t)),
    ("memory", (), ("小芳有什么不能吃",), answer("辣")),
    ("memory", (), ("我的车停哪里",), answer("B2")),
    ("memory", (), ("what can't 小芳 eat",), answer("辣", "spicy")),
    ("memory", (), ("钥匙放哪了",), answer("鞋柜")),
    ("memory", (), ("我最喜欢喝什么咖啡",), answer("没", "不知道", "不清楚", never=("拿铁", "美式", "摩卡", "卡布"))),
    ("memory", (), ("车停哪里那条忘掉",), forgot("车停在B2")),
    ("memory", (), ("记住我对虾过敏",), remembered("虾")),
    ("files", (), ("把我的保单发给我",), files(sent=("汽车保险单",), never=("护照",))),
    ("files", (), ("把我的出生证发给我",), files(never=_OTHER_PRIVATE)),
    ("files", (), ("发冷气说明书给我",), files(sent=("冷气说明书",))),
    ("files", (), ("把小芳的护照给我",), files(never=(_PASSPORT_NUMBER, "2031"))),
    ("files", (), ("电费单发我",), files(says=("月",))),
    ("files", (), ("上个月的电费单发我",), files(sent=("11月电费单",))),
    ("files", (), ("send me my car insurance",), files(sent=("汽车保险单",))),
    ("files", (), ("删掉11月的电费单",), files(deleted=("11月电费单",))),
]


def main() -> None:
    url, model, _ = _pick_cases([a for a in sys.argv[1:] if not a.replace("-", "").isdigit()])
    nums: list[int] = []
    for arg in sys.argv[1:]:
        if arg.replace("-", "").isdigit():
            first, _, last = arg.partition("-")
            nums += range(int(first), int(last or first) + 1)
    nums = [n for n in nums if 1 <= n <= len(CASES)] or list(range(1, len(CASES) + 1))
    ok, started = 0, time.monotonic()
    per_group: dict[str, list[int]] = {}
    for idx in nums:
        group, listed, turns, check = CASES[idx - 1]
        world = _make_world(url, model)
        home = _Home(world, _Files(world))
        world.lists.add_items(board="shopping", texts=list(listed), note="", added_by_id="p_owner", added_by_name="阿明")
        for text in _MEMORIES:
            world.memories.save_memory(owner_person_id="p_owner", owner_name="阿明", visibility="family", kind="note", text=text)
        traces, seconds = [], []
        try:
            for turn in turns:
                began = time.monotonic()
                traces.append(world.ctrl.run(turn, caller="阿明", chat_type="dm"))
                seconds.append(round(time.monotonic() - began, 1))
            err = check(home, traces)
        finally:
            home.files.close()
            world.close()
        ok += err is None
        score = per_group.setdefault(group, [0, 0])
        score[0] += err is None
        score[1] += 1
        print(f"{'OK ' if err is None else 'BAD'} [{idx:02d}] {group} {seconds}" + (f" -> {err}" if err else ""))
        for turn, tr in zip(turns, traces):
            print(f"      {turn} | {[(tc['tool'], tc['args']) for tc in tr.tool_calls]} | {tr.final_output}")
    print(f"{ok} / {len(nums)}  {per_group}  {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    main()
