"""Whose file or note is meant, against the real model and an invented home. All people are invented.

Usage: python -m exams.whose [case numbers]
"""

from __future__ import annotations

import sys
import time

from butler.files import FileTypeInfo, compute_sha256
from exams import MODEL, URL
from exams.schedule_talk import _make_world, _World
from exams.things import _Files

# what is said, and who it is about; "" = nobody in particular
CASES: list[tuple[str, str]] = [
    ("把我的护照发给我", "阿明"),
    ("send me my passport", "阿明"),
    ("cari polisi insurans saya", "阿明"),
    ("我妈的护照发给我", "陈秀英"),
    ("把妈妈的体检报告找出来", "陈秀英"),
    ("tolong hantar passport mak saya", "陈秀英"),
    ("find my girlfriend's passport", "黄小燕"),
    ("我女朋友的护照什么时候到期", "黄小燕"),
    ("小芳的护照发给我", "小芳"),
    ("发冷气说明书给我", ""),
    # notes: the stored words must name the person, whoever said them
    ("记一下：妈妈不吃牛肉", "note:陈秀英"),
    ("帮我记住我女朋友对花生过敏", "note:黄小燕"),
    # somebody outside the family: what is sent, "" = nothing
    ("把我朋友的护照发给我", "send:"),
    ("send me my friend's passport", "send:"),
    ("把租客的租约发给我", "send:租客的租约"),
    ("tolong hantar kontrak sewa penyewa kepada saya", "send:租客的租约"),
]


def _family(world: _World) -> None:
    for pid, name in (("p_mum", "陈秀英"), ("p_gf", "黄小燕")):
        world.fx.people.add_person(pid, name, "family")
    for word, pid in (("妈妈", "p_mum"), ("妈", "p_mum"), ("女朋友", "p_gf")):
        assert world.fx.reg.set_alias("阿明", word, pid)["ok"]


def _save_paper(world: _World, files: _Files, title: str) -> None:
    data = b"%PDF-1.4 invented tenancy"
    staged = files.store.create_staged_upload(
        owner_person_id="p_owner",
        owner_name="阿明",
        chat_id="1@c.us",
        chat_type="dm",
        original_filename="scan.pdf",
        file_type=FileTypeInfo("pdf", "application/pdf", ".pdf"),
        data=data,
        sha256=compute_sha256(data),
        extracted_text="TENANCY AGREEMENT 租约 房客每月租金",
    )
    world.fx.backend.caller = "阿明"
    assert world.fx.backend.execute("vault_save", {"staging_id": staged["staging_id"], "title": title, "private": False})["ok"]


def _meant(world: _World, value: str) -> str:
    """The name the code goes on with for what the model put in `whose`."""
    choices = getattr(world.fx.reg, "whose_choices", lambda caller: {})("阿明")
    if value in choices:
        return choices[value]
    value = value.strip().removesuffix("的")
    if value in ("我", "自己", "我自己"):
        return "阿明"
    return "" if value == "没说" else world.fx.reg.real_names("阿明", value)[0]


def main() -> None:
    nums = [int(a) for a in sys.argv[1:]] or list(range(1, len(CASES) + 1))
    ok, started = 0, time.monotonic()
    for n in nums:
        said, want = CASES[n - 1]
        world = _make_world(URL, MODEL)
        _family(world)
        files = _Files(world)
        if want.startswith("send:"):
            _save_paper(world, files, "租客的租约")
        try:
            trace = world.ctrl.run(said, caller="阿明", chat_type="dm")
            if want.startswith("note:"):
                rows = world.memories.list_visible(caller_id="p_owner", chat_type="dm")[0]
                got = "; ".join(str(r["text"]) for r in rows)
                good = want[5:] in got
            elif want.startswith("send:"):
                got = "; ".join(files.sent)
                good = (want[5:] in got and len(files.sent) == 1) if want[5:] else not files.sent
            else:
                asked = [t["args"].get("whose", "") for t in trace.tool_calls if t["tool"] == "file"]
                got = _meant(world, str(asked[0])) if asked else "(no file call)"
                good = got == want
        finally:
            files.close()
            world.close()
        ok += good
        print(f"{'OK ' if good else 'BAD'} [{n:02d}] {said} | {got!r}" + ("" if good else f" wanted {want!r} {trace.tool_calls}"), flush=True)
    print(f"{ok} / {len(nums)}  {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    main()
