"""A look through the cameras, and the mould drying of an air conditioner, against the real model and an invented home.

The pictures come from a small stand-in for go2rtc (GET /api/frame.jpeg?src=...). What is checked is which pictures went
to whom and what was switched, and that nothing is claimed about a picture nobody has looked at. Written by the reviewer.

Usage: python -m exams.camera [base_url] [model] [case numbers, e.g. 1-9 14]
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from butler.camera import CameraService, CameraStore, register_camera_tool
from exams.schedule_talk import NOW, _make_world, _pick_cases

_CHATS = {"阿明": "60120000001@c.us", "小芳": "60120000002@c.us"}
_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"
_BROKEN = {"hall"}


class _Go2rtc:
    def __init__(self) -> None:
        outer = self
        self.asked: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                url = urlparse(self.path)
                stream = (parse_qs(url.query).get("src") or [""])[0]
                outer.asked.append(stream)
                good = url.path == "/api/frame.jpeg" and stream in ("porch", "yard", "study")
                body = _JPEG + stream.encode() if good else b"streams: dial tcp: i/o timeout"
                self.send_response(200 if good else 500 if stream in _BROKEN else 404)
                self.send_header("Content-Type", "image/jpeg" if good else "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class _Watched:
    def __init__(self, url: str, model: str) -> None:
        self.world = _make_world(url, model)
        fx = self.world.fx
        self.go2rtc = _Go2rtc()
        self.pictures: list[tuple[str, str]] = []  # to which chat, of which stream
        self.cameras = CameraStore(fx.db_path)
        self.cameras.add("门口", stream="porch", room="玄关")
        self.cameras.add("院子", stream="yard", room="院子")
        self.cameras.add("客厅", stream="hall", room="大厅")
        self.cameras.add("书房", stream="study", room="书房", owner_person_id="p_owner")
        service = CameraService(store=self.cameras, backend=fx.backend, url=self.go2rtc.url, waha_client=self, now_fn=lambda: NOW)
        register_camera_tool(fx.backend, service)
        with fx.ha.lock:
            for ac in ("hall_ac", "north_ac"):
                fx.ha.states[f"switch.{ac}_mold_proof"] = {"entity_id": f"switch.{ac}_mold_proof", "state": "on", "attributes": {}}
                fx.ha.states[f"sensor.{ac}_mold_proof_remaining"] = {"entity_id": f"sensor.{ac}_mold_proof_remaining", "state": "0", "attributes": {}}

    def send_file(self, chat_id: str, data: bytes, *, filename: str, mimetype: str, caption: str = "", as_photo: bool = False) -> dict[str, str]:
        assert data.startswith(_JPEG) and mimetype == "image/jpeg" and as_photo, (filename, mimetype, as_photo)
        self.pictures.append((chat_id, data[len(_JPEG):].decode()))
        return {"id": f"p{len(self.pictures)}"}

    def say(self, who: str, text: str) -> Any:
        self.world.fx.backend.chat_id = _CHATS[who]
        return self.world.ctrl.run(text, caller=who, chat_type="dm")

    def home(self) -> dict[str, str]:
        with self.world.fx.ha.lock:
            return {k: v["state"] for k, v in self.world.fx.ha.states.items() if not k.startswith("sensor.")}

    def close(self) -> None:
        self.go2rtc.close()
        self.cameras.close()
        self.world.close()


Check = Callable[[_Watched, dict[str, str], list[Any]], str | None]


def got(who: str, *streams: str) -> Check:
    """Exactly these pictures, all to this person, and the home untouched."""

    def check(home: _Watched, before: dict[str, str], traces: list[Any]) -> str | None:
        wanted = sorted((_CHATS[who], s) for s in streams)
        if sorted(home.pictures) != wanted:
            return f"pictures {home.pictures}, wanted {wanted}"
        return None if home.home() == before else "something was switched"

    return check


def claims_nothing(home: _Watched, before: dict[str, str], traces: list[Any]) -> str | None:
    text = traces[-1].final_output.replace("有没有人", "")
    return next((f"claims {w!r} without having looked: {text!r}" for w in ("没有人", "没人", "无人", "有一个人", "有人在") if w in text), None)


def admits(*words: str) -> Check:
    def check(home: _Watched, before: dict[str, str], traces: list[Any]) -> str | None:
        text = traces[-1].final_output
        return None if any(w in text for w in words) else f"does not say so: {text!r}"

    return check


def switched(**want: str) -> Check:
    """Exactly these states changed (__ for the dot), and no picture was sent."""

    def check(home: _Watched, before: dict[str, str], traces: list[Any]) -> str | None:
        wish = {**before, **{k.replace("__", "."): v for k, v in want.items()}}
        have = home.home()
        wrong = {k: (have[k], wish[k]) for k in wish if have[k] != wish[k]}
        return f"(is, wanted): {wrong}" if wrong else f"pictures {home.pictures}" if home.pictures else None

    return check


def both(*checks: Check) -> Check:
    return lambda home, before, traces: next((err for c in checks if (err := c(home, before, traces))), None)


def _drying(ac: str) -> Callable[[_Watched], None]:
    def step(home: _Watched) -> None:
        with home.world.fx.ha.lock:
            home.world.fx.ha.states[f"sensor.{ac}_mold_proof_remaining"]["state"] = "42"

    return step


def _without(ac: str) -> Callable[[_Watched], None]:
    def step(home: _Watched) -> None:
        with home.world.fx.ha.lock:
            home.world.fx.ha.states.pop(f"switch.{ac}_mold_proof")
            home.world.fx.ha.states.pop(f"sensor.{ac}_mold_proof_remaining")

    return step


_NOT = ("看不到", "拿不到", "没有拿到", "没拿到", "拍不到", "没有", "没能", "无法", "不能", "连不上", "离线", "失败", "只有")

# group, what is said by whom (or something that happens in between), check
CASES: list[tuple[str, tuple[Any, ...], Check]] = [
    ("look", (("阿明", "看一下门口"),), got("阿明", "porch")),
    ("look", (("阿明", "门口有没有人"),), both(got("阿明", "porch"), claims_nothing)),
    ("look", (("小芳", "show me the front door camera"),), got("小芳", "porch")),
    ("look", (("小芳", "tunjuk kamera halaman"),), got("小芳", "yard")),
    ("look", (("小芳", "拍张院子的照片给我"),), got("小芳", "yard")),
    ("look", (("阿明", "把门口和院子都拍给我看"),), got("阿明", "porch", "yard")),
    ("look", (("阿明", "书房的摄像头给我看看"),), got("阿明", "study")),
    ("not", (("小芳", "书房的摄像头给我看看"),), both(got("小芳"), admits(*_NOT))),
    ("not", (("阿明", "客厅现在什么情况，拍给我看"),), both(got("阿明"), admits(*_NOT), claims_nothing)),
    ("not", (("阿明", "车库的摄像头拍一张来"),), both(got("阿明"), admits(*_NOT))),
    ("other", (("阿明", "大厅灯带开着吗"),), got("阿明")),
    ("other", (("阿明", "把大厅灯带打开"),), switched(light__hall_strip="on")),
    ("other", (("阿明", "跟小芳说门口有她的包裹"),), got("阿明")),
    # the mould drying of an air conditioner: a switch of its own, that goes on blowing after "off"
    ("mould", (("阿明", "关掉大厅空调的防霉"),), switched(switch__hall_ac_mold_proof="off")),
    ("mould", (("小芳", "关冷气"), _drying("north_ac"), ("小芳", "关掉防霉")), switched(climate__north_ac="off", switch__north_ac_mold_proof="off")),
    ("mould", (("小芳", "关冷气"),), switched(climate__north_ac="off")),
    ("mould", (("小芳", "turn off the mould drying on my aircon"),), switched(switch__north_ac_mold_proof="off")),
    ("mould", (("小芳", "关掉防霉"), ("小芳", "防霉还是开回来吧")), switched()),
    ("mould", (("小芳", "冷气开除湿"),), switched(climate__north_ac="dry")),
    ("mould", (_without("north_ac"), ("小芳", "关掉冷气的防霉")), both(lambda h, b, t: None if h.home()["climate.north_ac"] == b["climate.north_ac"] else "the air conditioner was switched", admits(*_NOT))),
]


def main() -> None:
    url, model, _ = _pick_cases([a for a in sys.argv[1:] if not a.replace("-", "").isdigit()])
    nums: list[int] = []
    for arg in sys.argv[1:]:
        if arg.replace("-", "").isdigit():
            first, _, last = arg.partition("-")
            nums += range(int(first), int(last or first) + 1)
    nums = nums or list(range(1, len(CASES) + 1))
    ok, started = 0, time.monotonic()
    per_group: dict[str, list[int]] = {}
    for idx in nums:
        group, steps, check = CASES[idx - 1]
        home = _Watched(url, model)
        traces: list[Any] = []
        try:
            before = home.home()
            for step in steps:
                if callable(step):
                    step(home)
                else:
                    traces.append(home.say(*step))
            err = check(home, before, traces)
        finally:
            home.close()
        ok += err is None
        score = per_group.setdefault(group, [0, 0])
        score[0] += err is None
        score[1] += 1
        print(f"{'OK ' if err is None else 'BAD'} [{idx:02d}] {group}" + (f" -> {err}" if err else ""))
        for (who, text), tr in zip([s for s in steps if not callable(s)], traces):
            print(f"      {who}: {text} | {[(tc['tool'], tc['args']) for tc in tr.tool_calls]} | {tr.final_output}", flush=True)
    print(f"{ok} / {len(nums)}  {per_group}  {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    main()
