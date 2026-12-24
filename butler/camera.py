"""A picture of this moment from a camera, sent to the person who asked.

The pictures come from go2rtc, the restreamer Home Assistant uses itself: GET /api/frame.jpeg?src={stream}
https://go2rtc.org/internal/mjpeg/
The local model cannot look at pictures, so nothing here says what is on one, and none is kept on disk.
"""

from __future__ import annotations

import http.client
import logging
import sqlite3
import threading
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# The longest a device order waits for Home Assistant (home_devices.DEFAULT_CONFIRM_TIMEOUT_SECONDS).
# Several cameras are asked at once, so an answer waits this long for all of them together.
FRAME_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class Camera:
    name: str
    stream: str
    room: str = ""
    owner_person_id: str = ""  # empty: the whole family's


class CameraStore:
    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS cameras (name TEXT PRIMARY KEY, stream TEXT NOT NULL,"
            " room TEXT NOT NULL DEFAULT '', owner_person_id TEXT NOT NULL DEFAULT '')"
        )
        self._conn.commit()

    def add(self, name: str, *, stream: str, room: str = "", owner_person_id: str = "") -> Camera:
        camera = Camera(name.strip(), stream.strip(), room.strip(), owner_person_id.strip())
        if not camera.name or not camera.stream:
            raise ValueError("摄像头的名字和画面来源不能为空。")
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO cameras VALUES (?, ?, ?, ?)",
                (camera.name, camera.stream, camera.room, camera.owner_person_id),
            )
            self._conn.commit()
        return camera

    def remove(self, name: str) -> bool:
        with self._lock:
            found = self._conn.execute("DELETE FROM cameras WHERE name = ?", (name.strip(),)).rowcount > 0
            self._conn.commit()
        return found

    def list(self) -> list[Camera]:
        with self._lock:
            rows = self._conn.execute("SELECT name, stream, room, owner_person_id FROM cameras ORDER BY rowid").fetchall()
        return [Camera(*row) for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class CameraService:
    def __init__(
        self,
        *,
        store: CameraStore,
        backend: Any,
        url: str,
        waha_client: Any,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.backend = backend
        self.url = str(url or "").strip().rstrip("/")
        self.waha_client = waha_client
        self._now_fn = now_fn or datetime.now

    def visible(self) -> list[Camera]:
        """The cameras the person speaking may see: the owner all, family the shared ones and their own."""
        cameras = self.store.list() if self.url else []
        people = self.backend.person_registry
        if people is None:
            return cameras
        person = people.find_person(self.backend.caller)
        if person is None or person.role not in ("owner", "family"):
            return []
        return [c for c in cameras if person.role == "owner" or c.owner_person_id in ("", person.person_id)]

    def _frame(self, camera: Camera) -> bytes | None:
        address = f"{self.url}/api/frame.jpeg?{urllib.parse.urlencode({'src': camera.stream})}"
        try:
            with urllib.request.urlopen(address, timeout=FRAME_TIMEOUT_SECONDS) as response:
                data = response.read()
        except (OSError, ValueError, http.client.HTTPException) as exc:
            logger.warning("go2rtc gave no picture of %s: %s", camera.stream, exc)
            return None
        return data if data.startswith(b"\xff\xd8\xff") else None

    def handle(self, args: dict[str, Any]) -> dict[str, Any]:
        cameras = {c.name: c for c in self.visible()}
        asked = list(dict.fromkeys(str(n) for n in args.get("names") or []))
        chosen, sent, not_sent = [], [], []
        if any(n not in cameras for n in asked) or not asked:
            not_sent.append(f"对方说的那个摄像头这里没有，能看的只有：{'、'.join(cameras) or '没有'}")
        for camera in (cameras[n] for n in asked if n in cameras):
            if camera.owner_person_id and self.backend.chat_type != "dm":
                not_sent.append(f"{camera.name}是私人的摄像头，画面只能在私聊里发，群里不发")
            else:
                chosen.append(camera)
        chat_id = str(self.backend.chat_id or "").strip()
        with ThreadPoolExecutor(max_workers=max(len(chosen), 1)) as pool:
            frames = list(pool.map(self._frame, chosen))
        for camera, frame in zip(chosen, frames):
            if frame is None or not chat_id:
                not_sent.append(f"{camera.name}的摄像头现在拿不到画面，没有发照片")
                continue
            now = self._now_fn()
            try:
                self.waha_client.send_file(
                    chat_id, frame, filename="camera.jpg", mimetype="image/jpeg",
                    caption=f"{camera.name} · {now:%m-%d %H:%M}", as_photo=True,
                )
            except Exception:
                logger.exception("Sending the picture of %s failed", camera.stream)
                not_sent.append(f"{camera.name}的照片没有发出去")
                continue
            sent.append(f"{camera.name} {now:%H:%M} 拍的照片")
        return {"ok": True, "sent": sent, "not_sent": not_sent}


def register_camera_tool(backend: Any, service: CameraService) -> None:
    backend.register("camera_ask", service.handle, mutates=False)
    backend.cameras = service
