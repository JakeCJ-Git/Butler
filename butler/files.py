"""File type checking, virus scanning, PDF/OCR text extraction, and date/identity helpers."""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import socket
import struct
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .reminders import WEEKDAYS_ORDER, WEEKDAY_ZH

logger = logging.getLogger(__name__)

# Provisional file size limit (25 MB) until measured against real household uploads.
DEFAULT_MAX_FILE_BYTES = 25 * 1024 * 1024
VALID_SCAN_MODES = frozenset({"clamd", "defender", "off"})

# Official doc references:
# - ClamAV clamd INSTREAM protocol: https://docs.clamav.net/manual/Usage/Scanning.html
# - Microsoft Defender MpCmdRun.exe: https://learn.microsoft.com/en-us/defender-endpoint/command-line-arguments-microsoft-defender-antivirus


@dataclass(frozen=True)
class FileTypeInfo:
    kind: str  # "pdf" | "jpeg" | "png" | "webp"
    mime_type: str
    ext: str


@dataclass(frozen=True)
class ScanResult:
    status: str  # "clean" | "infected" | "error"
    detail: str = ""
    engine: str = ""


@dataclass(frozen=True)
class FileCheckOutcome:
    ok: bool
    reason: str
    user_message: str
    file_type: FileTypeInfo | None = None
    sha256: str = ""
    size_bytes: int = 0
    scan_detail: str = ""


@dataclass(frozen=True)
class ExtractionResult:
    text: str
    locked_pdf: bool = False
    wrong_password: bool = False
    ocr_used: bool = False
    ocr_available: bool = True
    page_count: int = 0
    expiry_dates: tuple[str, ...] = ()
    is_identity_doc: bool = False
    suggested_label: str = ""
    warnings: tuple[str, ...] = ()


@runtime_checkable
class VirusScanner(Protocol):
    def scan(self, data: bytes) -> ScanResult: ...


@runtime_checkable
class OcrEngine(Protocol):
    def recognize_image_bytes(self, image_bytes: bytes) -> str: ...


def compute_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def detect_file_type(data: bytes) -> FileTypeInfo | None:
    """Detect real file type from content magic bytes only (never trust filename/mimetype)."""
    if data.startswith(b"%PDF-"):
        return FileTypeInfo(kind="pdf", mime_type="application/pdf", ext=".pdf")
    if data.startswith(b"\xff\xd8\xff"):
        return FileTypeInfo(kind="jpeg", mime_type="image/jpeg", ext=".jpg")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return FileTypeInfo(kind="png", mime_type="image/png", ext=".png")
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return FileTypeInfo(kind="webp", mime_type="image/webp", ext=".webp")
    return None


class ClamdScanner:
    """ClamAV daemon scanner using the documented TCP zINSTREAM protocol (stdlib only)."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 3310,
        timeout: float = 15.0,
        chunk_size: int = 65536,
    ) -> None:
        self.host = str(host or "127.0.0.1").strip()
        self.port = int(port)
        self.timeout = float(timeout)
        self.chunk_size = max(1024, int(chunk_size))

    def scan(self, data: bytes) -> ScanResult:
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.settimeout(self.timeout)
                sock.sendall(b"zINSTREAM\x00")
                view = memoryview(data)
                total = len(view)
                pos = 0
                while pos < total:
                    chunk = view[pos : pos + self.chunk_size]
                    sock.sendall(struct.pack("!I", len(chunk)))
                    sock.sendall(chunk)
                    pos += len(chunk)
                sock.sendall(b"\x00\x00\x00\x00")

                buf = bytearray()
                while True:
                    part = sock.recv(4096)
                    if not part:
                        break
                    nul = part.find(b"\x00")
                    if nul >= 0:
                        buf.extend(part[:nul])
                        break
                    buf.extend(part)
                    if len(buf) >= 65536:
                        break
        except Exception as exc:
            logger.warning("clamd scan failed (%s:%s): %s", self.host, self.port, exc)
            return ScanResult(status="error", detail=f"clamd error: {type(exc).__name__}", engine="clamd")

        reply = buf.decode("utf-8", errors="replace").strip(" \r\n\x00")
        if not reply:
            return ScanResult(status="error", detail="empty clamd response", engine="clamd")
        if reply.endswith("OK"):
            return ScanResult(status="clean", detail=reply, engine="clamd")
        if reply.endswith("FOUND"):
            return ScanResult(status="infected", detail=reply, engine="clamd")
        return ScanResult(status="error", detail=reply, engine="clamd")


def _find_defender_exe(explicit_path: str | Path | None = None) -> Path | None:
    if explicit_path:
        p = Path(explicit_path)
        return p if p.is_file() else None

    env_path = str(os.environ.get("BUTLER_DEFENDER_PATH") or "").strip()
    if env_path:
        p = Path(env_path)
        return p if p.is_file() else None

    program_data = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
    cur_ver = program_data / "Microsoft" / "Windows Defender" / "Platform" / "CurrentVersion" / "MpCmdRun.exe"
    if cur_ver.is_file():
        return cur_ver

    platform_dir = program_data / "Microsoft" / "Windows Defender" / "Platform"
    if platform_dir.is_dir():
        candidates = sorted(platform_dir.glob("*/MpCmdRun.exe"), reverse=True)
        for cand in candidates:
            if cand.is_file():
                return cand

    program_files = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
    legacy = program_files / "Windows Defender" / "MpCmdRun.exe"
    if legacy.is_file():
        return legacy
    return None


class DefenderScanner:
    """Windows Defender scanner using MpCmdRun.exe -ScanType 3 -DisableRemediation."""

    def __init__(self, exe_path: str | Path | None = None, timeout: float = 30.0) -> None:
        self.exe_path = str(exe_path).strip() if exe_path else ""
        self.timeout = float(timeout)

    def scan(self, data: bytes) -> ScanResult:
        exe = _find_defender_exe(self.exe_path or None)
        if exe is None:
            return ScanResult(status="error", detail="MpCmdRun.exe not found", engine="defender")

        try:
            with tempfile.TemporaryDirectory(prefix="butler-scan-") as td:
                tmp_file = Path(td) / "upload.bin"
                try:
                    tmp_file.write_bytes(data)
                except OSError as exc:
                    if getattr(exc, "winerror", None) == 225:
                        return ScanResult(status="infected", detail="blocked by Defender (winerror 225)", engine="defender")
                    logger.warning("Defender temp write failed: %s", exc)
                    return ScanResult(status="error", detail=f"write error: {type(exc).__name__}", engine="defender")

                try:
                    proc = subprocess.run(
                        [
                            str(exe),
                            "-Scan",
                            "-ScanType",
                            "3",
                            "-File",
                            str(tmp_file),
                            "-DisableRemediation",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=self.timeout,
                        check=False,
                    )
                except OSError as exc:
                    if getattr(exc, "winerror", None) == 225:
                        return ScanResult(status="infected", detail="blocked by Defender (winerror 225)", engine="defender")
                    logger.warning("Defender invocation failed: %s", exc)
                    return ScanResult(status="error", detail=f"run error: {type(exc).__name__}", engine="defender")
                except subprocess.TimeoutExpired:
                    logger.warning("Defender scan timed out after %ss", self.timeout)
                    return ScanResult(status="error", detail="defender timeout", engine="defender")
        except Exception as exc:
            logger.warning("Defender scan unexpected error: %s", exc)
            return ScanResult(status="error", detail=f"unexpected: {type(exc).__name__}", engine="defender")

        output = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
        if proc.returncode == 0:
            return ScanResult(status="clean", detail=output[:200], engine="defender")
        if proc.returncode == 2:
            return ScanResult(status="infected", detail=output[:200] or "threat detected", engine="defender")
        logger.warning("Defender returned unexpected exit code %s: %s", proc.returncode, output[:200])
        return ScanResult(status="error", detail=f"exit code {proc.returncode}", engine="defender")


class DisabledScanner:
    """No-op scanner used ONLY when BUTLER_FILE_SCAN=off is explicitly configured."""

    def scan(self, data: bytes) -> ScanResult:
        return ScanResult(status="clean", detail="disabled", engine="off")


def build_scanner_from_settings(
    mode: str,
    *,
    clamd_host: str = "127.0.0.1",
    clamd_port: int = 3310,
    defender_path: str = "",
) -> VirusScanner | None:
    """Create the configured virus scanner; empty mode returns None (refuse uploads)."""
    norm = str(mode or "").strip().lower()
    if not norm:
        return None
    if norm not in VALID_SCAN_MODES:
        raise ValueError(f"BUTLER_FILE_SCAN 必须是 clamd、defender 或 off，当前是：{mode}")
    if norm == "clamd":
        return ClamdScanner(host=clamd_host, port=clamd_port)
    if norm == "defender":
        if os.name != "nt":
            raise ValueError("Defender 只有 Windows 有。这台机器请把 BUTLER_FILE_SCAN 设成 clamd 或 off。")
        return DefenderScanner(exe_path=defender_path or None)
    return DisabledScanner()


def _format_size_limit_mb(max_bytes: int) -> str:
    mb = max_bytes / (1024 * 1024)
    if abs(mb - round(mb)) < 0.05:
        return f"{int(round(mb))} 兆"
    return f"{mb:.1f} 兆"


def check_incoming_file(
    data: bytes,
    *,
    scanner: VirusScanner | None,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> FileCheckOutcome:
    """Validate size, virus scan, and content magic bytes before storing anything."""
    size = len(data)
    if size == 0:
        return FileCheckOutcome(
            ok=False,
            reason="empty",
            user_message="这个文件是空的，没有保存下来。",
            size_bytes=0,
        )
    if size > max_bytes:
        limit_zh = _format_size_limit_mb(max_bytes)
        return FileCheckOutcome(
            ok=False,
            reason="too_large",
            user_message=f"这个文件太大了，目前单个文件最多 {limit_zh}，所以没有保存下来。",
            size_bytes=size,
        )
    if scanner is None:
        return FileCheckOutcome(
            ok=False,
            reason="scanner_unconfigured",
            user_message="目前还没有设置文件安全扫描方式，为了安全起见，暂时不接收也不保存这个文件。",
            size_bytes=size,
        )

    try:
        scan_res = scanner.scan(data)
    except Exception as exc:
        logger.warning("Virus scanner raised exception: %s", type(exc).__name__)
        scan_res = ScanResult(status="error", detail=f"exception: {type(exc).__name__}", engine="unknown")

    if scan_res.status == "infected":
        logger.warning("Rejected infected upload (%s): %s", scan_res.engine, scan_res.detail)
        return FileCheckOutcome(
            ok=False,
            reason="virus_found",
            user_message="安全检查发现这个文件可能带有病毒或恶意内容，已经拦下，没有保存下来。",
            size_bytes=size,
            scan_detail=scan_res.detail,
        )
    if scan_res.status != "clean":
        logger.warning("Rejected upload due to scan failure (%s): %s", scan_res.engine, scan_res.detail)
        return FileCheckOutcome(
            ok=False,
            reason="scan_failed",
            user_message="刚才给这个文件做安全检查时出错了，不是发现了病毒，但为了安全起见没有保存下来，请稍后再试。",
            size_bytes=size,
            scan_detail=scan_res.detail,
        )

    file_type = detect_file_type(data)
    if file_type is None:
        return FileCheckOutcome(
            ok=False,
            reason="unsupported_type",
            user_message="这个文件的真实格式暂时不支持，目前只支持 PDF 和常见图片（JPG、PNG、WebP），没有保存下来。",
            size_bytes=size,
        )

    return FileCheckOutcome(
        ok=True,
        reason="ok",
        user_message="",
        file_type=file_type,
        sha256=compute_sha256(data),
        size_bytes=size,
        scan_detail=scan_res.detail,
    )


class RapidOcrEngine:
    """Lazy-loaded CPU-only RapidOCR wrapper using rapidocr_onnxruntime."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._engine: Any = None
        self._unavailable = False

    def _ensure_engine(self) -> Any:
        if self._unavailable:
            return None
        if self._engine is not None:
            return self._engine
        with self._lock:
            if self._unavailable:
                return None
            if self._engine is not None:
                return self._engine
            try:
                from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
            except ImportError:
                logger.warning("rapidocr_onnxruntime is not installed; OCR disabled")
                self._unavailable = True
                return None
            try:
                # rapidocr-onnxruntime 1.2.3 defaults Det/Cls/Rec use_cuda=False in config.yaml
                # and its UpdateParameters raises KeyError if det_use_cuda is passed without det_model_path.
                self._engine = RapidOCR()
                for sub_name in ("text_detector", "text_cls", "text_recognizer"):
                    sub = getattr(self._engine, sub_name, None)
                    holder = getattr(sub, "infer", None) or getattr(sub, "session", None)
                    sess = getattr(holder, "session", None)
                    if sess is not None and hasattr(sess, "set_providers"):
                        sess.set_providers(["CPUExecutionProvider"])
            except Exception as exc:
                logger.warning("Failed to initialize RapidOCR on CPU: %s", type(exc).__name__)
                self._unavailable = True
                return None
            return self._engine

    def recognize_image_bytes(self, image_bytes: bytes) -> str:
        engine = self._ensure_engine()
        if engine is None:
            return ""
        img_input: Any = image_bytes
        try:
            import numpy as np  # type: ignore[import-not-found]
            from PIL import Image  # type: ignore[import-not-found]

            with Image.open(io.BytesIO(image_bytes)) as pil_img:
                rgb = pil_img.convert("RGB")
                img_input = np.asarray(rgb)
        except Exception:
            # Fallback to raw bytes if Pillow/numpy decoding isn't available.
            img_input = image_bytes

        try:
            result, _elapse = engine(img_input)
        except Exception as exc:
            logger.warning("RapidOCR recognition failed: %s", type(exc).__name__)
            return ""
        if not result:
            return ""
        lines: list[str] = []
        for item in result:
            if item and len(item) >= 2:
                txt = str(item[1] or "").strip()
                if txt:
                    lines.append(txt)
        return "\n".join(lines)


# --- Expiry date & identity document detection (Chinese / English / Malay) ---

_MONTH_NAMES: dict[str, int] = {
    "jan": 1, "january": 1, "januari": 1,
    "feb": 2, "february": 2, "februari": 2,
    "mar": 3, "march": 3, "mac": 3,
    "apr": 4, "april": 4,
    "may": 5, "mei": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7, "julai": 7,
    "aug": 8, "august": 8, "ogos": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "okt": 10, "oktober": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12, "dis": 12, "disember": 12,
}

_EXPIRY_CUE_RE = re.compile(
    r"(有效期至?|到期日?|截止日期?|失效日期?|止期|保期至|保险期限|"
    r"expiry(?:\s+date)?|expires?(?:\s+on)?|exp\.?\s*date|valid\s+(?:until|thru|through|to)|"
    r"tarikh\s+luput|tamat\s+tempoh|sah\s+sehingga)",
    re.IGNORECASE,
)

_YMD_RE = re.compile(r"(?<!\d)(20\d{2})\s*[-/\.年]\s*(0?[1-9]|1[0-2])\s*[-/\.月]\s*(0?[1-9]|[12]\d|3[01])\s*日?(?!\d)")
_DMY_RE = re.compile(r"(?<!\d)(0?[1-9]|[12]\d|3[01])\s*[-/\.]\s*(0?[1-9]|1[0-2])\s*[-/\.]\s*(20\d{2})(?!\d)")
_DMONY_RE = re.compile(
    r"(?<!\d)(0?[1-9]|[12]\d|3[01])\s+([A-Za-z]{3,9})\.?\s+(20\d{2})(?!\d)",
    re.IGNORECASE,
)


def _dates_in_snippet(snippet: str) -> list[str]:
    found: list[tuple[int, str]] = []
    for m in _YMD_RE.finditer(snippet):
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            found.append((m.start(), d.isoformat()))
        except ValueError:
            continue
    for m in _DMY_RE.finditer(snippet):
        try:
            d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            found.append((m.start(), d.isoformat()))
        except ValueError:
            continue
    for m in _DMONY_RE.finditer(snippet):
        mon = _MONTH_NAMES.get(m.group(2).lower())
        if not mon:
            continue
        try:
            d = date(int(m.group(3)), mon, int(m.group(1)))
            found.append((m.start(), d.isoformat()))
        except ValueError:
            continue
    found.sort(key=lambda pair: pair[0])
    out: list[str] = []
    for _, iso in found:
        if iso not in out:
            out.append(iso)
    return out


def detect_expiry_dates(text: str) -> tuple[str, ...]:
    """Return deduplicated ISO YYYY-MM-DD expiry dates found near expiry cues."""
    src = str(text or "")
    if not src:
        return ()
    results: list[str] = []
    for m in _EXPIRY_CUE_RE.finditer(src):
        after = src[m.end() : m.end() + 48]
        # Prefer dates immediately following the cue (handles ranges like "2025-01-01 至 2026-12-31")
        hits = _dates_in_snippet(after)
        if not hits:
            around = src[max(0, m.start() - 24) : m.end() + 48]
            hits = _dates_in_snippet(around)
        if hits:
            picked = hits[-1] if any(sep in after[:32] for sep in ("至", "到", "-", "~", "—", "to")) and len(hits) >= 2 else hits[0]
            if picked not in results:
                results.append(picked)
    return tuple(results)


def spoken_date_zh(iso_date: str) -> str:
    """Format YYYY-MM-DD as plain Chinese date with weekday (e.g. 2027年3月15日（周一）)."""
    s = str(iso_date or "").strip()
    try:
        d = date.fromisoformat(s[:10])
    except ValueError:
        return s
    wd = WEEKDAY_ZH[WEEKDAYS_ORDER[d.weekday()]]
    return f"{d.year}年{d.month}月{d.day}日（{wd}）"


_IDENTITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("护照", re.compile(r"(护照|(?<![A-Za-z])passport(?![A-Za-z])|(?<![A-Za-z])pasport(?![A-Za-z]))", re.IGNORECASE)),
    (
        "身份证",
        re.compile(
            r"(身份证|(?<![A-Za-z])mykad(?![A-Za-z])|(?<![A-Za-z])nric(?![A-Za-z])|"
            r"kad\s+pengenalan|identity\s+card|(?<![A-Za-z])ic(?![A-Za-z]))",
            re.IGNORECASE,
        ),
    ),
    ("驾照", re.compile(r"(驾照|驾驶证|驾驶执照|driving\s+licen[cs]e|lesen\s+memandu)", re.IGNORECASE)),
    ("出生证", re.compile(r"(出生证|出生证明|birth\s+certificate|sijil\s+kelahiran)", re.IGNORECASE)),
    ("签证", re.compile(r"(签证|(?<![A-Za-z])visa(?![A-Za-z]))", re.IGNORECASE)),
    ("居留准证", re.compile(r"(居留准证|工作准证|residence\s+permit|work\s+permit)", re.IGNORECASE)),
)


def detect_identity_document(
    *,
    filename: str = "",
    title: str = "",
    tags: str = "",
    text: str = "",
) -> tuple[bool, str]:
    """Check whether filename/title/tags/content look like a personal identity document."""
    hay = " ".join(part for part in (filename, title, tags, text[:4000]) if part)
    if not hay:
        return False, ""
    for label, pat in _IDENTITY_PATTERNS:
        if pat.search(hay):
            return True, label
    return False, ""


def extract_content(
    data: bytes,
    file_type: FileTypeInfo,
    *,
    filename: str = "",
    password: str | None = None,
    ocr_engine: OcrEngine | None = None,
) -> ExtractionResult:
    """Extract searchable text from PDF or image bytes using lazy optional imports."""
    warnings: list[str] = []
    ocr_used = False
    ocr_available = True
    page_count = 0
    full_text = ""

    if file_type.kind == "pdf":
        try:
            import pypdf  # type: ignore[import-not-found]
        except ImportError:
            warnings.append("pypdf_missing")
            is_id, label = detect_identity_document(filename=filename)
            return ExtractionResult(
                text="",
                page_count=0,
                is_identity_doc=is_id,
                suggested_label=label,
                warnings=tuple(warnings),
            )

        try:
            reader = pypdf.PdfReader(io.BytesIO(data))
            if reader.is_encrypted:
                if password is None:
                    is_id, label = detect_identity_document(filename=filename)
                    return ExtractionResult(
                        text="",
                        locked_pdf=True,
                        is_identity_doc=is_id,
                        suggested_label=label,
                    )
                try:
                    decrypt_status = reader.decrypt(password)
                except Exception as exc:
                    # Never log password or message contents that could include it.
                    logger.warning("PDF decrypt raised %s", type(exc).__name__)
                    warnings.append("decrypt_error")
                    return ExtractionResult(
                        text="",
                        locked_pdf=True,
                        wrong_password=False,
                        warnings=tuple(warnings),
                    )
                if not decrypt_status:
                    return ExtractionResult(
                        text="",
                        locked_pdf=True,
                        wrong_password=True,
                    )

            page_count = len(reader.pages)
            page_texts: list[str] = []
            for page in reader.pages:
                ptxt = ""
                try:
                    ptxt = str(page.extract_text() or "").strip()
                except Exception as exc:
                    logger.warning("PDF page extract_text raised %s", type(exc).__name__)
                if len(ptxt) < 15 and ocr_engine is not None:
                    # Likely a scanned PDF page: OCR embedded images on CPU.
                    ocr_parts: list[str] = []
                    try:
                        images = list(getattr(page, "images", ()) or ())
                    except Exception as exc:
                        logger.warning("PDF page images access raised %s", type(exc).__name__)
                        images = []
                    for img in images:
                        img_data = getattr(img, "data", None)
                        if not img_data:
                            continue
                        recognized = ocr_engine.recognize_image_bytes(bytes(img_data))
                        if recognized:
                            ocr_parts.append(recognized)
                            ocr_used = True
                    if ocr_parts:
                        ptxt = "\n".join([ptxt, *ocr_parts]).strip() if ptxt else "\n".join(ocr_parts)
                if ptxt:
                    page_texts.append(ptxt)
            full_text = "\n\n".join(page_texts).strip()
        except Exception as exc:
            logger.warning("PDF parsing failed: %s", type(exc).__name__)
            warnings.append("pdf_parse_failed")
    else:
        page_count = 1
        if ocr_engine is not None:
            try:
                recognized = ocr_engine.recognize_image_bytes(data)
                if recognized:
                    full_text = recognized.strip()
                    ocr_used = True
            except Exception as exc:
                logger.warning("Image OCR failed: %s", type(exc).__name__)
                ocr_available = False
                warnings.append("ocr_failed")
            if getattr(ocr_engine, "_unavailable", False):
                ocr_available = False
                warnings.append("ocr_unavailable")
        else:
            ocr_available = False

    expiry_dates = detect_expiry_dates(full_text)
    is_id, label = detect_identity_document(filename=filename, text=full_text)
    return ExtractionResult(
        text=full_text,
        locked_pdf=False,
        wrong_password=False,
        ocr_used=ocr_used,
        ocr_available=ocr_available,
        page_count=page_count,
        expiry_dates=expiry_dates,
        is_identity_doc=is_id,
        suggested_label=label,
        warnings=tuple(warnings),
    )
