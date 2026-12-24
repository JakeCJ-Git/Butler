"""Group B (#06) — Local faster-whisper STT wrapper (offline-first, on the CPU or an NVIDIA card)."""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import site
import tempfile
import time
import urllib.request
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_WHISPER_MODEL = "deepdml/faster-whisper-large-v3-turbo-ct2"
ALT_MY_WHISPER_MODEL = "KeemOnHFace/malaysian-whisper-medium-v2-ct2"


@dataclass(frozen=True)
class TranscriptResult:
    text: str
    language: str
    language_probability: float
    duration_s: float
    latency_ms: float
    model_name: str
    segments: list[dict[str, Any]] = field(default_factory=list)


def resolve_cached_whisper_snapshot(repo_id: str) -> Path | None:
    """Locate an offline HuggingFace snapshot directory containing model.bin."""
    raw = str(repo_id or "").strip()
    if not raw:
        return None
    direct = Path(raw)
    if direct.is_dir() and (direct / "model.bin").is_file():
        return direct

    hf_cache = Path.home() / ".cache" / "huggingface" / "hub"
    slug = "models--" + raw.replace("/", "--")
    snaps_dir = hf_cache / slug / "snapshots"
    if not snaps_dir.is_dir():
        return None
    candidates = [
        snap
        for snap in snaps_dir.iterdir()
        if snap.is_dir() and (snap / "model.bin").is_file()
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def _add_cuda_dll_dirs() -> None:
    """Windows only: let CTranslate2 find the CUDA libraries that pip installed."""
    if os.name != "nt":
        return
    for base in {*site.getsitepackages(), site.getusersitepackages()}:
        for folder in Path(base).glob("nvidia/*/bin"):
            if str(folder) not in os.environ["PATH"]:
                os.environ["PATH"] = f"{folder}{os.pathsep}{os.environ['PATH']}"


HOME_LANGUAGES = ("zh", "en", "ms")  # what the family speaks


def build_domain_vocab_prompt(
    device_names: list[str] | tuple[str, ...] | None = None,
    room_names: list[str] | tuple[str, ...] | None = None,
    person_names: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Compact factual household vocabulary hint for Whisper initial_prompt."""
    base = (
        "以下是马来西亚华语家庭智能管家语音指令，常见词："
        "客厅、主卧、少爷房间、冷气、风扇、窗帘、温度、风速、"
        "扇叶摆动、扇叶固定、防霉、提醒、日历、购物清单、待办清单、文件、文件夹、保修单、护照、"
        "夫人、少爷、少奶奶、老爷、管家"
    )
    extras: list[str] = []
    for group in (room_names, device_names, person_names):
        if not group:
            continue
        for item in group:
            tok = str(item or "").strip()
            if tok and tok not in base and tok not in extras:
                extras.append(tok)
    if extras:
        return f"{base}、{'、'.join(extras[:30])}。"
    return f"{base}。"


class LocalWhisperSTT:
    """Lazy-loading offline faster-whisper transcriber."""

    def __init__(
        self,
        model_id: str | None = None,
        device: str = "cpu",
        compute_type: str = "",
        cpu_threads: int = 4,
        beam_size: int = 1,
        vad_filter: bool = True,
    ) -> None:
        self.model_id = model_id or os.environ.get("BUTLER_WHISPER_MODEL") or DEFAULT_WHISPER_MODEL
        self.device = device
        self.compute_type = compute_type or ("int8_float16" if device == "cuda" else "int8")
        self.cpu_threads = cpu_threads
        self.beam_size = beam_size
        self.household_words: Callable[[], tuple[list[str], ...]] = tuple  # names to listen for: rooms, devices, people
        self.vad_filter = vad_filter
        self._model: Any = None
        self._resolved_path: Path | None = None

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        snapshot = resolve_cached_whisper_snapshot(self.model_id)
        if snapshot is None:
            raise FileNotFoundError(
                f"Offline Whisper snapshot not found in HF cache for {self.model_id!r}"
            )
        if self.device == "cuda":
            _add_cuda_dll_dirs()
        from faster_whisper import WhisperModel

        self._resolved_path = snapshot
        self._model = WhisperModel(
            str(snapshot),
            device=self.device,
            compute_type=self.compute_type,
            cpu_threads=self.cpu_threads,
            local_files_only=True,
        )
        return self._model

    def warm_up(self) -> None:
        """Load the model and run it once on silence, so the first voice message is not the slow one."""
        import numpy as np

        model = self._ensure_model()
        list(model.transcribe(np.zeros(16000, dtype=np.float32), language="zh", beam_size=1)[0])

    def _spoken_language(self, model: Any, path: Path) -> str:
        """The likeliest of the family's languages. Left alone, Whisper picks among 100: a short 关风扇 became Korean."""
        from faster_whisper.audio import decode_audio

        chances = dict(model.detect_language(decode_audio(str(path)))[2])
        return max(HOME_LANGUAGES, key=lambda code: chances.get(code, 0.0))

    def transcribe_file(
        self,
        audio_path: str | Path,
        language: str | None = None,
        initial_prompt: str | None = None,
    ) -> TranscriptResult:
        p = Path(audio_path)
        if not p.is_file():
            raise FileNotFoundError(f"Audio file not found: {p}")
        model = self._ensure_model()
        prompt = initial_prompt if initial_prompt is not None else build_domain_vocab_prompt(*self.household_words())

        t0 = time.perf_counter()
        raw_segments, info = model.transcribe(
            str(p),
            language=language or self._spoken_language(model, p),
            beam_size=self.beam_size,
            vad_filter=self.vad_filter,
            initial_prompt=prompt,
        )
        segs: list[dict[str, Any]] = []
        texts: list[str] = []
        for seg in raw_segments:
            st = str(getattr(seg, "text", "") or "").strip()
            if st:
                texts.append(st)
            segs.append(
                {
                    "start": round(float(getattr(seg, "start", 0.0)), 3),
                    "end": round(float(getattr(seg, "end", 0.0)), 3),
                    "text": st,
                }
            )
        lat_ms = (time.perf_counter() - t0) * 1000.0
        return TranscriptResult(
            text=" ".join(texts).strip(),
            language=str(getattr(info, "language", "") or ""),
            language_probability=float(getattr(info, "language_probability", 0.0) or 0.0),
            duration_s=float(getattr(info, "duration", 0.0) or 0.0),
            latency_ms=round(lat_ms, 2),
            model_name=self.model_id,
            segments=segs,
        )

    def transcribe_bytes(
        self,
        data: bytes,
        suffix: str = ".ogg",
        language: str | None = None,
        initial_prompt: str | None = None,
    ) -> TranscriptResult:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
                tf.write(data)
                tmp_path = Path(tf.name)
            return self.transcribe_file(
                tmp_path,
                language=language,
                initial_prompt=initial_prompt,
            )
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


class QwenSTT:
    """Qwen3-ASR served by llama-server from ordinary memory; Whisper listens when that server does not answer."""

    def __init__(self, base_url: str, backup: LocalWhisperSTT, timeout_s: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.backup = backup
        self.timeout_s = timeout_s
        self.household_words: Callable[[], tuple[list[str], ...]] = tuple

    def warm_up(self) -> None:
        import numpy as np

        self._listen(np.zeros(16000, dtype=np.float32), build_domain_vocab_prompt(*self.household_words()))

    def _listen(self, audio: Any, words: str) -> tuple[str, str]:
        """(language, text) of 16 kHz mono sound."""
        import numpy as np

        buf = io.BytesIO()
        with wave.open(buf, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            out.writeframes((np.clip(audio, -1.0, 1.0) * 32767).astype("<i2").tobytes())
        sound = {"data": base64.b64encode(buf.getvalue()).decode(), "format": "wav"}
        body = {
            "temperature": 0,
            "max_tokens": 512,
            "messages": [
                {"role": "system", "content": words},
                {"role": "user", "content": [{"type": "input_audio", "input_audio": sound}]},
            ],
        }
        request = urllib.request.Request(
            f"{self.base_url}/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=self.timeout_s) as resp:
            said = str(json.load(resp)["choices"][0]["message"]["content"] or "")
        head, tag, text = said.partition("<asr_text>")  # "language Chinese<asr_text>关风扇。"
        return (head.replace("language", "").strip(), text.strip()) if tag else ("", said.strip())

    def transcribe_bytes(self, data: bytes, suffix: str = ".ogg") -> TranscriptResult:
        words = build_domain_vocab_prompt(*self.household_words())
        t0 = time.perf_counter()
        try:
            from faster_whisper.audio import decode_audio

            audio = decode_audio(io.BytesIO(data))
            language, text = self._listen(audio, words)
        except Exception as exc:
            logger.warning("Qwen3-ASR failed, Whisper listens instead: %s", exc)
            return self.backup.transcribe_bytes(data, suffix=suffix, initial_prompt=words)
        return TranscriptResult(
            text=text,
            language=language,
            language_probability=0.0,
            duration_s=round(len(audio) / 16000, 3),
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            model_name="Qwen3-ASR",
        )


def keep_recording(folder: Path, name: str, data: bytes, suffix: str, heard: TranscriptResult | None) -> None:
    """Keep a voice message and what was heard, to compare and train speech models later. Never stops a reply."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}{suffix}").write_bytes(data)
        note = {"text": heard.text, "language": heard.language, "model": heard.model_name, "ms": heard.latency_ms} if heard else {}
        (folder / f"{name}.json").write_text(json.dumps(note, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        logger.warning("Voice message not kept: %s", exc)
