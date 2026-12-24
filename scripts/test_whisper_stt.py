"""Local CPU faster-whisper STT verification & model comparison (0 MB GPU VRAM)."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from butler.voice import (  # noqa: E402
    ALT_MY_WHISPER_MODEL,
    DEFAULT_WHISPER_MODEL,
    LocalWhisperSTT,
    resolve_cached_whisper_snapshot,
)


def _synthesize_test_audio(work_dir: Path) -> tuple[Path, str, str]:
    """Synthesize a real household voice command via Windows System.Speech (+ ffmpeg Opus .ogg)."""
    wav_path = work_dir / "butler_stt_test.wav"
    zh_text = "帮我把客厅冷气调到二十三度，然后风速调到最小。"
    en_text = "Please turn on the living room air conditioner, set it to 23 degrees, and remind me to take medicine at 8 AM tomorrow."

    ps_script = f"""
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voices = $synth.GetInstalledVoices() | Where-Object {{ $_.Enabled }}
$zhVoice = $voices | Where-Object {{ $_.VoiceInfo.Culture.Name -like 'zh*' }} | Select-Object -First 1
if ($zhVoice) {{
    $synth.SelectVoice($zhVoice.VoiceInfo.Name)
    $text = '{zh_text}'
    $lang = 'zh'
}} else {{
    $enVoice = $voices | Where-Object {{ $_.VoiceInfo.Culture.Name -like 'en*' }} | Select-Object -First 1
    if ($enVoice) {{ $synth.SelectVoice($enVoice.VoiceInfo.Name) }}
    $text = '{en_text}'
    $lang = 'en'
}}
$synth.SetOutputToWaveFile('{str(wav_path).replace("'", "''")}')
$synth.Speak($text)
$synth.Dispose()
Write-Output ("LANG=" + $lang)
Write-Output ("VOICE=" + ($(if ($zhVoice) {{ $zhVoice.VoiceInfo.Name }} else {{ ($enVoice.VoiceInfo.Name) }})))
"""
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    lang = "en"
    voice_name = "default"
    for line in proc.stdout.splitlines():
        if line.startswith("LANG="):
            lang = line.split("=", 1)[1].strip()
        elif line.startswith("VOICE="):
            voice_name = line.split("=", 1)[1].strip()
    expected = zh_text if lang == "zh" else en_text

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        ogg_path = work_dir / "butler_stt_test.ogg"
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", str(wav_path), "-c:a", "libopus", "-b:a", "24k", str(ogg_path)],
            check=True,
        )
        return ogg_path, expected, f"System.Speech ({voice_name}) -> Opus .ogg"
    return wav_path, expected, f"System.Speech ({voice_name}) -> .wav"


def main() -> int:
    parser = argparse.ArgumentParser(description="Test local CPU faster-whisper STT models offline.")
    parser.add_argument("audio", nargs="?", help="Optional audio file path (.ogg/.wav/.mp3/.m4a)")
    parser.add_argument("--model", action="append", dest="models", help="Override model repo ID (repeatable)")
    parser.add_argument("--language", default=None, help="Optional forced language code (e.g. zh, en)")
    args = parser.parse_args()

    models = args.models or [DEFAULT_WHISPER_MODEL, ALT_MY_WHISPER_MODEL]
    tmp_dir: Path | None = None
    try:
        if args.audio:
            audio_path = Path(args.audio)
            expected = "(user supplied file)"
            source_desc = str(audio_path)
        else:
            tmp_dir = Path(tempfile.mkdtemp(prefix="butler_stt_"))
            audio_path, expected, source_desc = _synthesize_test_audio(tmp_dir)

        print(f"AUDIO: {source_desc}")
        print(f"FORMAT: {audio_path.suffix} ({audio_path.stat().st_size} bytes)")
        print(f"EXPECTED: {expected}")
        print("-" * 72)

        any_ok = False
        for mid in models:
            snap = resolve_cached_whisper_snapshot(mid)
            if snap is None:
                print(f"[SKIP] {mid}: snapshot not found in HF cache")
                continue
            stt = LocalWhisperSTT(model_id=mid, device="cpu", compute_type="int8", cpu_threads=4, beam_size=1)
            res = stt.transcribe_file(audio_path, language=args.language)
            rtf = (res.latency_ms / 1000.0) / max(res.duration_s, 0.001)
            any_ok = True
            print(f"MODEL: {mid}")
            print(f"  LANG: {res.language} (p={res.language_probability:.2f}) | DUR: {res.duration_s:.2f}s | LAT: {res.latency_ms:.0f}ms | RTF: {rtf:.2f}x")
            print(f"  TEXT: {res.text}")
        return 0 if any_ok else 1
    finally:
        if tmp_dir is not None and tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
