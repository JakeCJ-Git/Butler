"""A voice file must be fetched through our own WAHA address, whatever host WAHA wrote into the link."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from butler.app import load_app_settings
from butler.voice import LocalWhisperSTT, QwenSTT, TranscriptResult, keep_recording
from butler.waha_adapter import WahaClient, _whatsapp_format


class TestVoiceDownload(unittest.TestCase):
    def test_link_with_an_unreachable_host_still_downloads(self) -> None:
        paths: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                paths.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"voice")

            def log_message(self, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = WahaClient(base_url=f"http://127.0.0.1:{server.server_port}", api_key="k")
            for link in ("http://127.0.0.1:1/api/files/default/a.oga", "/api/files/default/a.oga"):
                self.assertEqual(client.download_media(link), b"voice")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        self.assertEqual(paths, ["/api/files/default/a.oga"] * 2)

    def test_time_zone_code_is_not_shown(self) -> None:
        self.assertEqual(_whatsapp_format("明天 15:00 - 16:00 (+08:00)"), "明天 15:00 - 16:00")

    def test_markdown_becomes_whatsapp_format(self) -> None:
        self.assertEqual(
            _whatsapp_format("可以：\n\n*   **设置提醒**：好\n- 2*3\n## 标题"),
            "可以：\n\n- *设置提醒*：好\n- 2*3\n标题",
        )

    def test_device_setting(self) -> None:
        settings = load_app_settings({"BUTLER_WHISPER_DEVICE": "cuda"}, env_file="missing.env")
        self.assertEqual(settings.whisper_device, "cuda")
        self.assertEqual(LocalWhisperSTT(device="cuda").compute_type, "int8_float16")
        self.assertEqual(LocalWhisperSTT().compute_type, "int8")
        with self.assertRaises(ValueError):
            load_app_settings({"BUTLER_WHISPER_DEVICE": "gpu"}, env_file="missing.env")


class SpokenLanguageTests(unittest.TestCase):
    """Whisper knows 100 languages; the family speaks three."""

    def _heard_as(self, chances: list[tuple[str, float]]) -> str:
        class Model:
            def detect_language(self, audio):
                return chances[0][0], chances[0][1], chances

        with mock.patch("faster_whisper.audio.decode_audio", return_value=None):
            return LocalWhisperSTT()._spoken_language(Model(), Path("a.ogg"))

    def test_short_chinese_taken_for_korean_is_chinese(self) -> None:
        self.assertEqual(self._heard_as([("ko", 0.71), ("zh", 0.14), ("en", 0.04), ("ms", 0.0)]), "zh")

    def test_malay_taken_for_indonesian_is_malay(self) -> None:
        self.assertEqual(self._heard_as([("id", 0.6), ("ms", 0.3), ("en", 0.05), ("zh", 0.01)]), "ms")

    def test_english_stays_english(self) -> None:
        self.assertEqual(self._heard_as([("en", 0.97), ("zh", 0.01), ("ms", 0.0)]), "en")


def _half_second_of_silence() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"\0\0" * 8000)
    return buf.getvalue()


class QwenTests(unittest.TestCase):
    def test_text_and_language_are_read_and_home_words_are_sent(self) -> None:
        asked: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                asked.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                answer = {"choices": [{"message": {"content": "language Chinese<asr_text>关风扇。"}}]}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(answer).encode())

            def log_message(self, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        stt = QwenSTT(f"http://127.0.0.1:{server.server_port}", backup=mock.Mock())
        stt.household_words = lambda: (["琴房"], [], [])
        heard = stt.transcribe_bytes(_half_second_of_silence(), suffix=".wav")
        self.assertEqual((heard.language, heard.text, heard.duration_s), ("Chinese", "关风扇。", 0.5))
        self.assertIn("琴房", asked[0]["messages"][0]["content"])
        stt.backup.transcribe_bytes.assert_not_called()

    def test_whisper_listens_when_qwen_is_down(self) -> None:
        backup = mock.Mock()
        stt = QwenSTT("http://127.0.0.1:9", backup=backup, timeout_s=2)
        with self.assertLogs("butler.voice", "WARNING"):
            heard = stt.transcribe_bytes(_half_second_of_silence(), suffix=".wav")
        self.assertIs(heard, backup.transcribe_bytes.return_value)


class KeepRecordingTests(unittest.TestCase):
    def test_sound_and_what_was_heard_are_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "voice"
            keep_recording(folder, "a_1", b"sound", ".ogg", TranscriptResult("关灯", "zh", 1.0, 1.0, 5.0, "m"))
            keep_recording(folder, "a_2", b"sound", ".ogg", None)
            self.assertEqual((folder / "a_1.ogg").read_bytes(), b"sound")
            self.assertEqual(json.loads((folder / "a_1.json").read_text(encoding="utf-8"))["text"], "关灯")
            self.assertEqual((folder / "a_2.json").read_text(encoding="utf-8"), "{}")


if __name__ == "__main__":
    unittest.main()
