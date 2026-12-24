"""Pure-stdlib WAHA Core (NOWEB) HTTP client and reliable webhook bridge for Butler."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .agent_files import file_arrival_note, record_file_turn
from .history_store import ChatHistoryStore
from .identity import PeopleStore, PersonRegistry, _norm_jid
from .message_store import MessageStore
from .voice import LocalWhisperSTT, QwenSTT, keep_recording

logger = logging.getLogger(__name__)

# Kinds of inbox rows that go between a visitor and the family and never to the butler itself.
VISITOR_CHAT = "visitor"
VISITOR_ANSWER = "visitor_answer"

_MSG_VOICE_FAILED = "这条语音我没听清。您再说一遍，或者打字给我。"
_MSG_FILE_ONLY = "图片和文件，我眼下还看不了。要办什么，您打字告诉我。"
_MSG_FILE_WITH_TEXT_NOTE = "图片和文件我眼下还看不了，上面只回了您的文字。"
_MSG_FILE_DOWNLOAD_FAILED = "这个文件没能取下来，劳您再发一次。"
_MSG_EMPTY_REPLY = "我一时没想好怎么回您。您再说一次。"
_MSG_INTERNAL_ERROR = "我这边出了点状况，这条没能办。您过一会儿再说一次。"
_MSG_INTERRUPTED = "您刚才那条，我办到一半中断了，没有重复去办。劳您再说一次。"


class WahaTimeoutError(TimeoutError):
    """Raised when a WAHA HTTP request times out (delivery state is unconfirmed)."""


def _is_timeout_exc(exc: BaseException) -> bool:
    if isinstance(exc, (WahaTimeoutError, TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, (TimeoutError, socket.timeout))
    return False


def verify_webhook_hmac(raw_body: bytes, signature: str | None, secret_key: str) -> bool:
    """Verify WAHA X-Webhook-Hmac (HMAC-SHA512 hex) over raw body in constant time."""
    if not secret_key or not signature:
        return False
    expected = hmac.new(
        secret_key.encode("utf-8"),
        raw_body,
        hashlib.sha512,
    ).hexdigest()
    provided = str(signature).strip().lower()
    return hmac.compare_digest(expected, provided)


def _extract_wa_msg_id(resp: Any) -> str:
    if not isinstance(resp, dict):
        return ""
    raw_id = resp.get("id")
    if isinstance(raw_id, str):
        return raw_id.strip()
    if isinstance(raw_id, dict):
        for k in ("_serialized", "id"):
            val = raw_id.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
    key = resp.get("key")
    if isinstance(key, dict) and isinstance(key.get("id"), str):
        return key["id"].strip()
    data = resp.get("data")
    if isinstance(data, dict):
        return _extract_wa_msg_id(data)
    return ""


def _load_waha_env(env_path: str | Path = Path("waha/.env")) -> dict[str, str]:
    out: dict[str, str] = {}
    p = Path(env_path)
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip()
    return out


class WahaClient:
    """Minimal HTTP client for local WAHA Core REST API (X-Api-Key authenticated)."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:3000",
        api_key: str = "",
        session: str = "default",
        timeout: float = 15,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.session = session
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        req_timeout = self.timeout if timeout is None else timeout
        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {"ok": True}
        except (TimeoutError, socket.timeout) as exc:
            raise WahaTimeoutError(f"WAHA request timed out: {self.base_url}{path}") from exc
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            finally:
                exc.close()
            raise RuntimeError(f"WAHA HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            if _is_timeout_exc(exc):
                raise WahaTimeoutError(f"WAHA request timed out: {self.base_url}{path}") from exc
            raise RuntimeError(f"Cannot reach WAHA at {self.base_url}: {exc}") from exc

    def version(self) -> dict[str, Any]:
        return self._request("GET", "/api/version")

    def session_status(self) -> dict[str, Any]:
        sess = urllib.parse.quote(self.session, safe="")
        return self._request("GET", f"/api/sessions/{sess}")

    def start_session(self) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/sessions/start",
            {
                "name": self.session,
                "config": {
                    "noweb": {
                        "store": {
                            "enabled": True,
                            "fullSync": False,
                        }
                    }
                },
            },
        )

    def send_text(self, chat_id: str, text: str) -> dict[str, Any]:
        clean = str(text or "").strip()
        if not clean:
            raise ValueError("Cannot send empty or whitespace-only text")
        return self._request(
            "POST",
            "/api/sendText",
            {"session": self.session, "chatId": chat_id, "text": clean},
        )

    def send_file(
        self,
        chat_id: str,
        data: bytes,
        *,
        filename: str,
        mimetype: str,
        caption: str = "",
        as_photo: bool = False,
    ) -> dict[str, Any]:
        """`as_photo` shows a picture in the chat instead of a file to open; anything else stays a file."""
        # Official WAHA doc: https://waha.devlike.pro/docs/how-to/send-messages/
        if not data:
            raise ValueError("Cannot send empty file data")
        payload: dict[str, Any] = {
            "session": self.session,
            "chatId": chat_id,
            "file": {
                "data": base64.b64encode(data).decode("ascii"),
                "filename": str(filename or "file"),
                "mimetype": str(mimetype or "application/octet-stream"),
            },
        }
        clean_caption = str(caption or "").strip()
        if clean_caption:
            payload["caption"] = clean_caption
        photo = as_photo and str(mimetype).lower().startswith("image/")
        return self._request("POST", "/api/sendImage" if photo else "/api/sendFile", payload)

    def react(self, message_id: str, emoji: str) -> dict[str, Any]:
        """https://waha.devlike.pro/docs/how-to/send-messages/#add-a-reaction"""
        return self._request(
            "PUT", "/api/reaction", {"session": self.session, "messageId": message_id, "reaction": emoji}
        )

    def send_seen(self, chat_id: str, message_id: str, participant: str = "", voice: bool = False) -> None:
        """Blue ticks for this message, and the blue microphone of a voice message.

        Without the message's id WAHA looks it up in its store, which is off. The one who wrote it is needed in a group.
        https://waha.devlike.pro/docs/how-to/send-messages/#send-seen
        """
        payload = {"session": self.session, "chatId": chat_id, "messageIds": [message_id]}
        if chat_id.endswith("@g.us"):
            payload["participant"] = participant
        for kind in ("read", "played") if voice else ("read",):
            self._request("POST", "/api/sendSeen", {**payload, "type": kind}, timeout=5.0)

    def start_typing(self, chat_id: str) -> dict[str, Any]:
        return self._request(
            "POST", "/api/startTyping", {"session": self.session, "chatId": chat_id}, timeout=5.0
        )

    def stop_typing(self, chat_id: str) -> dict[str, Any]:
        return self._request(
            "POST", "/api/stopTyping", {"session": self.session, "chatId": chat_id}, timeout=5.0
        )

    def lookup_lid(self, lid: str) -> str | None:
        raw_lid = str(lid or "").strip()
        if not raw_lid:
            return None
        sess_enc = urllib.parse.quote(self.session, safe="")
        lid_enc = urllib.parse.quote(raw_lid, safe="")
        try:
            resp = self._request(
                "GET",
                f"/api/{sess_enc}/lids/{lid_enc}",
                timeout=min(float(self.timeout), 5.0),
            )
        except Exception as exc:
            logger.warning("WAHA LID lookup failed for %s: %s", raw_lid, exc)
            return None
        if not isinstance(resp, dict):
            return None
        pn = resp.get("pn")
        if not isinstance(pn, str) or not pn.strip():
            return None
        return _norm_jid(pn)

    def lookup_phone(self, phone_id: str) -> str:
        """The hidden @lid chat of a phone number, which is where that person's own messages come from."""
        path = f"/api/{urllib.parse.quote(self.session, safe='')}/lids/pn/{urllib.parse.quote(phone_id, safe='')}"
        try:
            return str(self._request("GET", path, timeout=min(float(self.timeout), 5.0)).get("lid") or "")
        except Exception as exc:
            logger.warning("WAHA phone lookup failed: %s", exc)
            return ""

    def delete_message(self, chat_id: str, message_id: str) -> None:
        """Delete a message of ours for everyone: https://waha.devlike.pro/docs/how-to/chats/#delete-message

        Sending returns the bare number, deleting wants {fromMe}_{chat}_{number}:
        https://github.com/devlikeapro/waha/blob/core/src/core/utils/ids.ts
        """
        full_id = f"true_{chat_id}_{message_id}"
        session, chat, message = (urllib.parse.quote(part, safe="") for part in (self.session, chat_id, full_id))
        self._request("DELETE", f"/api/{session}/chats/{chat}/messages/{message}")

    def download_media(self, url: str) -> bytes:
        parts = urllib.parse.urlsplit(url)
        if not parts.netloc or parts.path.startswith("/api/files/"):
            # WAHA writes its own local address into the link; it may be another machine than ours.
            query = f"?{parts.query}" if parts.query else ""
            full_url = f"{self.base_url}/{parts.path.lstrip('/')}{query}"
        else:
            full_url = url
        headers: dict[str, str] = {}
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        req = urllib.request.Request(full_url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except (TimeoutError, socket.timeout) as exc:
            raise WahaTimeoutError(f"WAHA media download timed out: {full_url}") from exc
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            finally:
                exc.close()
            raise RuntimeError(f"WAHA media HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            if _is_timeout_exc(exc):
                raise WahaTimeoutError(f"WAHA media download timed out: {full_url}") from exc
            raise RuntimeError(f"Cannot download WAHA media {full_url}: {exc}") from exc


def _whatsapp_format(text: str) -> str:
    """WhatsApp shows Markdown as raw signs: its bold is *one star* and lists use a dash."""
    text = re.sub(r"(?m)^[ \t]*[*•][ \t]+", "- ", text)
    text = re.sub(r"(?m)^#{1,6}[ \t]+", "", text)
    text = re.sub(r"[ \t]*(?:[（(]\s*\+08:00\s*[)）]|\+08:00)", "", text)
    return re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)


def _audio_suffix_from_mime(mimetype: str) -> str:
    mt = str(mimetype or "").lower()
    if "mp4" in mt or "m4a" in mt:
        return ".m4a"
    if "mpeg" in mt or "mp3" in mt:
        return ".mp3"
    if "wav" in mt:
        return ".wav"
    if "webm" in mt:
        return ".webm"
    return ".ogg"


def _calls_the_bot(text: str, bot_mention: str) -> bool:
    """Its name said, with or without the @: nobody speaks an @ into a voice message."""
    return bool(bot_mention) and bot_mention.lstrip("@") in text


def _name_for_tag(body: str, me: Any, bot_mention: str) -> str:
    """Picked from WhatsApp's own list, a mention arrives as @<number> or @<hidden id> instead of the name.

    WAHA names both with every event ("me"). https://waha.devlike.pro/docs/how-to/events/
    """
    me = me if isinstance(me, dict) else {}
    ids = {str(me.get(k) or "").partition("@")[0].partition(":")[0] for k in ("id", "lid")} - {""}
    return re.sub(r"@(\d+)", lambda m: bot_mention if m[1] in ids else m[0], body) if bot_mention and ids else body


def parse_waha_webhook(
    payload: dict[str, Any],
    sender_map: dict[str, str] | None = None,
    bot_mention: str = "@管家",
    allow_voice: bool = True,
) -> dict[str, Any] | None:
    """Normalize a WAHA message webhook event; return None if event should be ignored."""
    if not isinstance(payload, dict) or payload.get("event") != "message":
        return None
    msg = payload.get("payload")
    if not isinstance(msg, dict):
        return None
    if msg.get("fromMe") is True:
        return None
    body = str(msg.get("body") or msg.get("caption") or "").strip()
    media = msg.get("media") if isinstance(msg.get("media"), dict) else {}
    has_media = bool(msg.get("hasMedia"))
    media_url = str(media.get("url") or msg.get("mediaUrl") or "").strip()
    media_mimetype = str(media.get("mimetype") or msg.get("mimetype") or "").strip()
    media_filename = str(media.get("filename") or msg.get("filename") or "").strip()
    msg_type = str(msg.get("type") or "").strip().lower()
    is_voice = has_media and (msg_type in ("ptt", "audio") or media_mimetype.lower().startswith("audio/"))
    is_file_or_image = (has_media and not is_voice) or msg_type in ("image", "document", "video")
    if not body and not (allow_voice and is_voice) and not is_file_or_image:
        return None
    chat_id = str(msg.get("from") or "").strip()
    if not chat_id:
        return None
    chat_type = "group" if chat_id.endswith("@g.us") else "dm"
    if chat_type == "group":
        body = _name_for_tag(body, payload.get("me"), bot_mention)
    quoted = msg.get("replyTo") if isinstance(msg.get("replyTo"), dict) else {}
    reply_to_id = str(quoted.get("id") or "").strip()
    # Whether a voice message is for the bot is known only after listening to it.
    for_bot = chat_type == "dm" or not bot_mention or is_voice or _calls_the_bot(body, bot_mention)
    if not for_bot and not reply_to_id:
        if "@" in body:
            logger.warning("Group message with a mention that is not the butler's (own number known: %s)", bool(payload.get("me")))
        return None
    sender_id = str(msg.get("participant") or chat_id).strip()
    caller = (sender_map or {}).get(sender_id, "")
    raw = msg.get("_data") if isinstance(msg.get("_data"), dict) else {}
    raw_key = raw.get("key") if isinstance(raw.get("key"), dict) else {}
    # NOWEB puts the phone number behind a hidden @lid sender here.
    sender_phone = str(raw_key.get("participantAlt" if msg.get("participant") else "remoteJidAlt") or "").strip()
    push_name = str(msg.get("notifyName") or msg.get("pushName") or raw.get("pushName") or "").strip()
    return {
        "chat_id": chat_id,
        "chat_type": chat_type,
        "caller": caller,
        "sender_id": sender_id,
        "sender_phone": sender_phone,
        "push_name": push_name,
        "text": body,
        "has_media": has_media,
        "media_url": media_url,
        "media_mimetype": media_mimetype,
        "media_filename": media_filename,
        "msg_type": msg_type,
        "is_voice": is_voice,
        "is_file_or_image": is_file_or_image,
        "message_id": msg.get("id"),
        "reply_to_id": reply_to_id,
        "for_bot": for_bot,
    }


@dataclass(frozen=True)
class Attachment:
    data: bytes
    filename: str
    mimetype: str


def deliver(
    waha_client: Any, message_store: MessageStore, chat_id: str, text: str, *, file: Attachment | None = None, inbox_seq: int | None = None
) -> tuple[str, str]:
    """Send and keep a record of it: ("sent" | "failed" | "unconfirmed", WhatsApp's number for the message)."""
    outbox_id = message_store.begin_outbox(chat_id, text, inbox_seq=inbox_seq)
    try:
        if file is None:
            response = waha_client.send_text(chat_id, text)
        else:
            response = waha_client.send_file(
                chat_id, file.data, filename=file.filename, mimetype=file.mimetype, caption=text, as_photo=True
            )
    except Exception as exc:
        status = "unconfirmed" if _is_timeout_exc(exc) else "failed"
        logger.warning("Message to %s %s: %s", chat_id, status, exc)
        message_store.finish_outbox(outbox_id, status, error_detail=str(exc))
        return status, ""
    wa_msg_id = _extract_wa_msg_id(response)
    message_store.finish_outbox(outbox_id, "sent", wa_msg_id=wa_msg_id)
    return "sent", wa_msg_id


class _TypingIndicator:
    """Shows "typing" from `delay` seconds after the start until the reply goes out.

    WhatsApp drops the status by itself after a while, so it is sent again every `refresh` seconds.
    Requests run in their own thread: a slow or broken WAHA never holds up the reply.
    """

    def __init__(self, client: Any, chat_id: str, delay: float, refresh: float = 8.0) -> None:
        self._client = client
        self._chat_id = chat_id
        self._delay = delay
        self._refresh = refresh
        self._visible_at = time.monotonic() + delay
        self._done = threading.Event()
        threading.Thread(target=self._run, name="butler-typing", daemon=True).start()

    def _run(self) -> None:
        wait = self._delay
        try:
            while not self._done.wait(wait):
                self._client.start_typing(self._chat_id)
                wait = self._refresh
            self._client.stop_typing(self._chat_id)
        except Exception as exc:
            logger.warning("Typing status failed for %s: %s", self._chat_id, exc)

    def finish(self, will_reply: bool = True) -> None:
        """Even an instant reply is preceded by a visible typing status."""
        if will_reply and not self._done.is_set():
            time.sleep(max(0.0, self._visible_at + self._delay - time.monotonic()))
        self._done.set()


class _ButlerWahaServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that owns and cleanly stops the single inbox worker thread."""

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        *,
        controller: Any,
        message_store: MessageStore,
        people_store: PeopleStore | None,
        person_registry: PersonRegistry,
        stop_event: threading.Event,
        worker_cond: threading.Condition,
        worker_thread: threading.Thread,
        busy_flag: list[bool],
        owned_closables: list[Any],
    ) -> None:
        self.controller = controller
        self.message_store = message_store
        self.people_store = people_store
        self.person_registry = person_registry
        self._stop_event = stop_event
        self._worker_cond = worker_cond
        self._worker_thread = worker_thread
        self._busy_flag = busy_flag
        self._owned_closables = owned_closables
        self._worker_stopped = False
        super().__init__(server_address, request_handler_class)

    def wait_until_idle(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._worker_cond:
                idle = not self._busy_flag[0] and self.message_store.pending_or_processing_count() == 0
            if idle:
                return True
            time.sleep(0.01)
        return False

    def _stop_worker(self) -> None:
        if self._worker_stopped:
            return
        self._worker_stopped = True
        self._stop_event.set()
        with self._worker_cond:
            self._worker_cond.notify_all()
        if self._worker_thread.is_alive() and threading.current_thread() is not self._worker_thread:
            self._worker_thread.join(timeout=5.0)

    def server_close(self) -> None:
        self._stop_worker()
        for obj in self._owned_closables:
            try:
                obj.close()
            except Exception:
                pass
        self._owned_closables.clear()
        super().server_close()


def create_waha_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    waha_client: WahaClient | None = None,
    controller: Any = None,
    sender_map: dict[str, str] | None = None,
    person_registry: PersonRegistry | None = None,
    history_store: ChatHistoryStore | None = None,
    stt: LocalWhisperSTT | QwenSTT | None = None,
    voice_folder: Path | None = None,
    bot_mention: str = "@管家",
    people_store: PeopleStore | None = None,
    message_store: MessageStore | None = None,
    webhook_hmac_key: str = "",
    require_hmac: bool = False,
    typing_delay: float | None = None,
    vault_service: Any = None,
    visitors: Any = None,
    notices: Any = None,
) -> ThreadingHTTPServer:
    """Build a threaded HTTP webhook server wiring WAHA -> SQLite inbox/outbox -> Butler."""
    if require_hmac and not webhook_hmac_key:
        raise ValueError("缺少 webhook 签名密钥 WHATSAPP_HOOK_HMAC_KEY。")

    owned_closables: list[Any] = []
    if waha_client is None:
        env_vals = _load_waha_env()
        api_key = (
            os.environ.get("WAHA_API_KEY_PLAIN")
            or env_vals.get("WAHA_API_KEY_PLAIN")
            or os.environ.get("WAHA_API_KEY")
            or env_vals.get("WAHA_API_KEY", "")
        )
        base_url = os.environ.get("WAHA_BASE_URL", "http://127.0.0.1:3000")
        waha_client = WahaClient(base_url=base_url, api_key=api_key)

    if person_registry is None:
        if people_store is not None:
            person_registry = PersonRegistry(people_store=people_store)
        else:
            person_registry = PersonRegistry()
        owned_closables.append(person_registry)
    elif people_store is None and getattr(person_registry, "_people_store", None) is not None:
        people_store = person_registry._people_store

    if controller is None:
        raise ValueError("create_waha_server needs a controller")
    ctrl = controller
    if message_store is None:
        msg_store = MessageStore(":memory:")
        owned_closables.append(msg_store)
    else:
        msg_store = message_store

    hmac_key = str(webhook_hmac_key or "")
    must_verify_hmac = bool(require_hmac or hmac_key)

    stop_event = threading.Event()
    worker_cond = threading.Condition()
    busy_flag = [True]  # True until startup recovery finishes and queue is empty

    typing_now: list[_TypingIndicator] = []

    def _start_typing(chat_id: str) -> None:
        if typing_delay is not None and not typing_now:
            typing_now.append(_TypingIndicator(waha_client, chat_id, typing_delay))

    def _send_seen(row: dict[str, Any]) -> None:
        """The butler has taken the message up. Beside the work: a tick that fails or takes long holds up no answer."""
        message_id = str(row["wa_msg_id"] or "")
        if not message_id or message_id.startswith("auto:"):
            return

        def send() -> None:
            try:
                waha_client.send_seen(str(row["chat_id"]), message_id, str(row["sender_id"]), bool(row["is_voice"]))
            except Exception as exc:
                logger.warning("No blue ticks for seq=%s: %s", row["seq"], exc)

        threading.Thread(target=send, name="butler-seen", daemon=True).start()

    def _finish_typing(will_reply: bool = True) -> None:
        while typing_now:
            typing_now.pop().finish(will_reply)

    def _send_reply(chat_id: str, text: str, inbox_seq: int | None = None) -> None:
        clean = str(text or "").strip()
        if not clean:
            return
        _finish_typing()
        try:
            deliver(waha_client, msg_store, chat_id, clean, inbox_seq=inbox_seq)
        except Exception:
            logger.exception("Failed to keep a record of the reply to %s", chat_id)

    def _carry(row: dict[str, Any]) -> None:
        """Between a visitor and the family. Neither the model nor any tool has a part in this."""
        seq, chat_id = int(row["seq"]), str(row["chat_id"])
        text, file, spoken = str(row["text"] or "").strip(), None, bool(row["is_voice"])
        try:
            if row["media_url"] and (spoken or row["is_file_or_image"]):
                mimetype = str(row["media_mimetype"] or "application/octet-stream")
                suffix = _audio_suffix_from_mime(mimetype) if spoken else mimetypes.guess_extension(mimetype.split(";")[0]) or ""
                name = str(row["media_filename"] or "") or f"{'语音' if spoken else '文件'}{suffix}"
                file = Attachment(waha_client.download_media(str(row["media_url"])), name, mimetype)
        except Exception as exc:
            logger.warning("Download failed for seq=%s: %s", seq, exc)
        if spoken and file is not None and stt is not None:
            try:
                text = str(stt.transcribe_bytes(file.data, suffix=_audio_suffix_from_mime(file.mimetype)).text or "").strip()
            except Exception as exc:
                logger.warning("Voice STT failed for seq=%s: %s", seq, exc)
        if row["chat_type"] == VISITOR_CHAT:
            if spoken:
                text, file = (f"（语音）{text}", None) if text else ("（一段我听不清的语音）", file)
            elif file is None and row["is_file_or_image"]:
                text = f"{text}\n（还发来一个文件，我没能打开）".strip()
            visitors.arrived(
                wa_id=str(row["sender_id"]),
                chat_id=chat_id,
                name=str(row["caller_name"] or row["push_name"] or ""),
                text=text,
                file=file,
                seq=seq,
            )
            return
        visitor = visitors.quoted(chat_id, str(row["reply_to_id"]))
        if visitor is None:
            return
        if (spoken and not text) or (row["is_file_or_image"] and file is None):
            _send_reply(chat_id, f"{'这段语音我没听清' if spoken else '这个文件没能下载下来'}，没有转给 {visitor.number} 号，请再发一次。", inbox_seq=seq)
            return
        visitors.answer(
            visitor,
            person_id=str(row["person_id"]),
            message_id=str(row["wa_msg_id"]),
            text=text,
            file=None if spoken else file,
            spoken=spoken,
            seq=seq,
        )

    def _process_row(row: dict[str, Any]) -> None:
        _send_seen(row)
        if row["chat_type"] in (VISITOR_CHAT, VISITOR_ANSWER):
            seq = int(row["seq"])
            try:
                _carry(row)
                msg_store.mark_inbox_status(seq, "done")
            except Exception as exc:
                logger.exception("Visitor message seq=%s was not passed on", seq)
                msg_store.mark_inbox_status(seq, "failed", error_detail=str(exc))
                _send_reply(str(row["chat_id"]), _MSG_INTERNAL_ERROR, inbox_seq=seq)
            return
        seq = int(row["seq"])
        chat_id = str(row["chat_id"])
        chat_type = str(row["chat_type"])
        sender_id = str(row["sender_id"])
        person_id = str(row["person_id"] or "")
        live_person = person_registry.find_person(person_id) if person_id else None
        caller = live_person.canonical_name if live_person is not None else str(row["caller_name"] or "")
        is_voice = bool(row["is_voice"])
        is_file_or_image = bool(row["is_file_or_image"])
        media_url = str(row["media_url"] or "")
        media_mimetype = str(row["media_mimetype"] or "")
        media_filename = str(row.get("media_filename") or "")
        text = str(row["text"] or "").strip()
        wa_msg_id = str(row["wa_msg_id"] or "")
        source = "text"
        file_handled_by_vault = False
        file_note_override = ""
        arrival_note = ""
        skip_user_history = False
        quoted_visitor = visitors.quoted(chat_id, str(row["reply_to_id"])) if visitors is not None else None
        # An answer to the question about devices left on is a word to the butler without naming it.
        asked = notices.asked_about(chat_id, str(row["reply_to_id"])) if notices is not None else []
        answers_us = msg_store.is_ours(chat_id, str(row["reply_to_id"]))

        # A voice message in a group may not be meant for the bot; that is known only after listening.
        if not (is_voice and chat_type == "group"):
            _start_typing(chat_id)
        try:
            if is_voice:
                # In a group, nobody knows yet whether an unheard voice message was meant for the bot.
                voice_failed_reply = _MSG_VOICE_FAILED if chat_type == "dm" else ""
                if stt is None or not media_url:
                    _send_reply(chat_id, voice_failed_reply, inbox_seq=seq)
                    msg_store.mark_inbox_status(seq, "done")
                    return
                audio_bytes, tr = b"", None
                try:
                    audio_bytes = waha_client.download_media(media_url)
                    tr = stt.transcribe_bytes(
                        audio_bytes,
                        suffix=_audio_suffix_from_mime(media_mimetype),
                    )
                    text = str(tr.text or "").strip()
                    source = "voice"
                except Exception as exc:
                    logger.warning("Voice STT failed for seq=%s: %s", seq, exc)
                    _send_reply(chat_id, voice_failed_reply, inbox_seq=seq)
                    msg_store.mark_inbox_status(seq, "done")
                    return
                finally:
                    # Family talk in a group that is not for the bot is not kept.
                    for_bot = chat_type == "dm" or bool(asked) or answers_us or (tr is not None and _calls_the_bot(tr.text, bot_mention))
                    if voice_folder is not None and audio_bytes and for_bot:
                        name = f"{time.strftime('%Y%m%d-%H%M%S')}_{seq}"
                        keep_recording(voice_folder, name, audio_bytes, _audio_suffix_from_mime(media_mimetype), tr)
                if not text:
                    _send_reply(chat_id, voice_failed_reply, inbox_seq=seq)
                    msg_store.mark_inbox_status(seq, "done")
                    return
                if chat_type == "group" and bot_mention and not (asked or answers_us or _calls_the_bot(text, bot_mention)):
                    msg_store.mark_inbox_status(seq, "done")
                    return

            _start_typing(chat_id)
            if is_file_or_image and vault_service is not None:
                if not media_url:
                    _send_reply(chat_id, _MSG_FILE_DOWNLOAD_FAILED, inbox_seq=seq)
                    msg_store.mark_inbox_status(seq, "done")
                    return
                try:
                    file_bytes = waha_client.download_media(media_url)
                except Exception as exc:
                    logger.warning("File download failed for seq=%s: %s", seq, exc)
                    _send_reply(chat_id, _MSG_FILE_DOWNLOAD_FAILED, inbox_seq=seq)
                    msg_store.mark_inbox_status(seq, "done")
                    return

                clean_caption = text
                if chat_type == "group" and bot_mention and clean_caption:
                    stripped = clean_caption.replace(bot_mention, "").strip()
                    clean_caption = stripped

                if not person_id and live_person is not None:
                    person_id = live_person.person_id
                outcome = vault_service.stage_incoming_file(
                    data=file_bytes,
                    owner_person_id=person_id or caller,
                    owner_name=caller,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    original_filename=media_filename,
                    pending_caption=clean_caption,
                )
                if not outcome.ok:
                    _send_reply(chat_id, outcome.user_message, inbox_seq=seq)
                    msg_store.mark_inbox_status(seq, "done")
                    return
                arrival_note = file_arrival_note(outcome.filename or media_filename, beginning=outcome.beginning, is_image=outcome.is_image, locked=outcome.locked_pdf)
                if outcome.locked_pdf:
                    record_file_turn(ctrl, chat_id, caller, arrival_note, outcome.user_message)
                    _send_reply(chat_id, outcome.user_message, inbox_seq=seq)
                    msg_store.mark_inbox_status(seq, "done")
                    return
                if not clean_caption:
                    record_file_turn(ctrl, chat_id, caller, arrival_note, outcome.user_message)
                    _send_reply(chat_id, outcome.user_message, inbox_seq=seq)
                    msg_store.mark_inbox_status(seq, "done")
                    return
                file_handled_by_vault = True
                text = clean_caption
                if outcome.expiry_when:
                    file_note_override = f"另外，我在里面看到一个到期日（{outcome.expiry_when}），需要我帮您记下提醒吗？"

            elif is_file_or_image and not text:
                _send_reply(chat_id, _MSG_FILE_ONLY, inbox_seq=seq)
                msg_store.mark_inbox_status(seq, "done")
                return

            if not is_file_or_image and text and vault_service is not None:
                unlock_owner = person_id or (live_person.person_id if live_person is not None else caller)
                if unlock_owner and vault_service.has_locked_staged(unlock_owner):
                    unlock_res = vault_service.try_unlock_locked_staged(unlock_owner, text)
                    if unlock_res.attempted:
                        # Never store the password in inbox_messages or chat_messages.
                        try:
                            msg_store.mask_inbox_text(seq, "[已隐藏密码]")
                        except Exception:
                            logger.exception("Failed to mask password in inbox seq=%s", seq)
                        if history_store is not None:
                            history_store.append(
                                chat_id=chat_id,
                                body="",
                                sender_name=caller,
                                sender_id=sender_id,
                                role="user",
                                chat_type=chat_type,
                                source=source,
                                wa_msg_id=wa_msg_id,
                                sensitive=True,
                            )
                        skip_user_history = True
                        if not unlock_res.unlocked or not unlock_res.pending_caption:
                            if unlock_res.unlocked:
                                record_file_turn(
                                    ctrl,
                                    chat_id,
                                    caller,
                                    file_arrival_note(unlock_res.filename, beginning=unlock_res.beginning, unlocked=True),
                                    unlock_res.user_message,
                                )
                            _send_reply(chat_id, unlock_res.user_message, inbox_seq=seq)
                            msg_store.mark_inbox_status(seq, "done")
                            return
                        text = unlock_res.pending_caption
                        file_handled_by_vault = True
                        arrival_note = file_arrival_note(unlock_res.filename, beginning=unlock_res.beginning, unlocked=True)
                        if unlock_res.expiry_when:
                            file_note_override = (
                                f"另外，我在里面看到一个到期日（{unlock_res.expiry_when}），需要我帮您记下提醒吗？"
                            )

            if not text:
                _send_reply(chat_id, _MSG_EMPTY_REPLY, inbox_seq=seq)
                msg_store.mark_inbox_status(seq, "done")
                return

            if hasattr(ctrl, "sandbox"):
                ctrl.sandbox.caller = caller
                ctrl.sandbox.chat_type = chat_type
                ctrl.sandbox.chat_id = chat_id
                ctrl.sandbox.person_registry = person_registry
                ctrl.sandbox.visitor = quoted_visitor
                ctrl.sandbox.asked_devices = asked
                if history_store is not None:
                    ctrl.sandbox.history_store = history_store

            if history_store is not None and not skip_user_history:
                history_store.append(
                    chat_id=chat_id,
                    body=text,
                    sender_name=caller,
                    sender_id=sender_id,
                    role="user",
                    chat_type=chat_type,
                    source=source,
                    wa_msg_id=wa_msg_id,
                )

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if chat_type == "group" and bot_mention:  # the tag says who is spoken to, as in an envelope: 说话 was a message to pass on with it
                text = text.replace(bot_mention, "").strip(" ,，:：") or text
            goal = f"{arrival_note}\n{text}" if file_handled_by_vault and arrival_note else text
            if quoted_visitor is not None:  # only who it is: a stranger's own words are not for the model
                who = f"外人 {quoted_visitor.number} 号"
                goal = f"（对方引用了{who}的留言，在说{who}）\n{goal}"
            trace = ctrl.run(
                goal,
                now_str=now_str,
                caller=caller,
                chat_type=chat_type,
            )
            raw_reply = str(getattr(trace, "final_output", "") or "").strip()
            reply = _whatsapp_format(raw_reply) if raw_reply else _MSG_EMPTY_REPLY
            if file_note_override and file_note_override not in reply:
                reply = f"{reply}\n{file_note_override}"
            elif is_file_or_image and not file_handled_by_vault:
                reply = f"{reply}\n{_MSG_FILE_WITH_TEXT_NOTE}"

            if history_store is not None:
                history_store.append(
                    chat_id=chat_id,
                    body=reply,
                    sender_name="管家",
                    sender_id="butler",
                    role="assistant",
                    chat_type=chat_type,
                    source="text",
                )

            _send_reply(chat_id, reply, inbox_seq=seq)
            msg_store.mark_inbox_status(seq, "done")
            sample = getattr(trace, "sample", None)
            if history_store is not None and sample:
                try:
                    history_store.append_turn(
                        chat_id=chat_id,
                        chat_type=chat_type,
                        wa_msg_id=wa_msg_id,
                        speaker=caller,
                        source=source,
                        said=text,
                        model=ctrl.config.model,
                        sample=sample,
                    )
                except Exception:  # the person already has the answer
                    logger.exception("Failed to keep the turn of inbox seq=%s", seq)
        except Exception as exc:
            logger.exception("Unhandled error while processing inbox seq=%s", seq)
            try:
                msg_store.mark_inbox_status(seq, "failed", error_detail=str(exc))
            except Exception:
                logger.exception("Failed to mark inbox seq=%s as failed", seq)
            _send_reply(chat_id, _MSG_INTERNAL_ERROR, inbox_seq=seq)

    def _worker_loop() -> None:
        try:
            interrupted = msg_store.recover_on_startup()
            for row in interrupted:
                try:
                    _send_reply(str(row["chat_id"]), _MSG_INTERRUPTED, inbox_seq=int(row["seq"]))
                except Exception:
                    logger.exception("Failed to send interrupted notice for seq=%s", row.get("seq"))
        except Exception:
            logger.exception("Startup inbox recovery failed")

        while not stop_event.is_set():
            try:
                row = msg_store.claim_next_pending()
            except Exception:
                logger.exception("Failed to claim next pending inbox row")
                with worker_cond:
                    busy_flag[0] = False
                    worker_cond.wait(timeout=0.2)
                continue

            if row is None:
                with worker_cond:
                    busy_flag[0] = False
                    if stop_event.is_set():
                        break
                    worker_cond.wait(timeout=0.2)
                    busy_flag[0] = True
                continue

            with worker_cond:
                busy_flag[0] = True
            try:
                _process_row(row)
            finally:
                _finish_typing(will_reply=False)

        with worker_cond:
            busy_flag[0] = False

    def _resolve_sender(sender_id: str, sender_phone: str) -> tuple[Any, str]:
        """The person, if known, and the best number for whoever it is."""
        person = person_registry.identify_jid(sender_id)
        if person is not None:
            return person, sender_id
        if sender_id.lower().endswith("@lid"):
            pn = sender_phone or waha_client.lookup_lid(sender_id)
            if pn:
                matched = person_registry.identify_jid(pn)
                if matched is not None:
                    try:
                        person_registry.bind_jid(sender_id, matched.person_id)
                    except Exception:
                        logger.exception("Failed to remember LID %s for %s", sender_id, matched.person_id)
                    return person_registry.identify_jid(sender_id) or matched, pn
                return None, _norm_jid(pn)
        return None, sender_id

    class _Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send_json(200, {"ok": True, "service": "butler-waha-bridge"})
                return
            self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/waha/webhook":
                self._send_json(404, {"ok": False, "error": "not found"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length)

            if must_verify_hmac:
                sig = self.headers.get("X-Webhook-Hmac")
                if not verify_webhook_hmac(raw_body, sig, hmac_key):
                    self._send_json(401, {"ok": False, "error": "invalid signature"})
                    return

            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "invalid json"})
                return

            # A reaction to a house notice says it was seen. https://waha.devlike.pro/docs/how-to/events/
            if notices is not None and isinstance(payload, dict) and payload.get("event") == "message.reaction":
                event = payload.get("payload") or {}
                reaction = event.get("reaction") or {}
                if not event.get("fromMe") and reaction.get("text"):  # an empty one takes a reaction back
                    notices.acknowledge(str(event.get("from") or ""), str(reaction.get("messageId") or ""))
                self._send_json(200, {"ok": True})
                return

            parsed = parse_waha_webhook(payload, sender_map=sender_map, bot_mention=bot_mention)
            if parsed is None:
                self._send_json(200, {"ok": True, "ignored": True})
                return

            sender_id = parsed["sender_id"]
            person, number = _resolve_sender(sender_id, parsed["sender_phone"])
            chat_type = parsed["chat_type"]
            outsider = person is None or person.role == "security"
            # Status updates and channels arrive as messages too, but nobody is writing to the butler there.
            writes_to_us = chat_type == "dm" and parsed["chat_id"].endswith(("@c.us", "@lid"))
            if outsider and writes_to_us and visitors is not None and visitors.family_group():
                chat_type = VISITOR_CHAT
            elif not outsider and visitors is not None and visitors.quoted(parsed["chat_id"], parsed["reply_to_id"]):
                # Naming the butler in it makes it a word to the butler about the visitor.
                if not _calls_the_bot(parsed["text"], bot_mention):
                    chat_type = VISITOR_ANSWER
            if chat_type != VISITOR_CHAT and outsider:
                if person is None and people_store is not None:
                    try:
                        people_store.record_unknown_sender(number, parsed["push_name"])
                    except Exception:
                        logger.exception("Failed to record unknown sender %s", sender_id)
                        self._send_json(500, {"ok": False, "error": "storage failed"})
                        return
                reason = "unknown_sender" if person is None else "security_ignored"
                self._send_json(200, {"ok": True, "ignored": True, "reason": reason})
                return

            asked = noted = False
            if notices is not None and chat_type == "group" and not outsider:
                noted = notices.acknowledge(parsed["chat_id"], parsed["reply_to_id"])
                asked = bool(notices.asked_about(parsed["chat_id"], parsed["reply_to_id"]))
            # Quoting a house notice says it was seen; quoting anything else the butler wrote goes on talking with it.
            goes_on = not noted and msg_store.is_ours(parsed["chat_id"], parsed["reply_to_id"])
            if chat_type == "group" and not parsed["for_bot"] and not asked and not goes_on:
                self._send_json(200, {"ok": True, "ignored": True})
                return

            raw_msg_id = str(parsed.get("message_id") or "").strip()
            wa_msg_id = raw_msg_id or f"auto:{uuid.uuid4().hex}"
            inbox_item = {
                "wa_msg_id": wa_msg_id,
                "chat_id": parsed["chat_id"],
                "chat_type": chat_type,
                "sender_id": number if chat_type == VISITOR_CHAT else sender_id,
                "person_id": person.person_id if person is not None else "",
                "caller_name": person.canonical_name if person is not None else "",
                "push_name": parsed["push_name"],
                "text": parsed["text"],
                "has_media": parsed["has_media"],
                "media_url": parsed["media_url"],
                "media_mimetype": parsed["media_mimetype"],
                "media_filename": parsed["media_filename"],
                "msg_type": parsed["msg_type"],
                "is_voice": parsed["is_voice"],
                "is_file_or_image": parsed["is_file_or_image"],
                "reply_to_id": parsed["reply_to_id"],
            }
            try:
                inserted, seq = msg_store.enqueue_inbox(inbox_item)
            except Exception:
                logger.exception("Failed to store incoming webhook %s", wa_msg_id)
                self._send_json(500, {"ok": False, "error": "storage failed"})
                return

            if not inserted:
                self._send_json(200, {"ok": True, "duplicate": True})
                return

            with worker_cond:
                busy_flag[0] = True
                worker_cond.notify()
            self._send_json(200, {"ok": True, "queued": True, "seq": seq})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    worker_thread = threading.Thread(target=_worker_loop, name="butler-inbox-worker", daemon=True)
    server = _ButlerWahaServer(
        (host, port),
        _Handler,
        controller=ctrl,
        message_store=msg_store,
        people_store=people_store,
        person_registry=person_registry,
        stop_event=stop_event,
        worker_cond=worker_cond,
        worker_thread=worker_thread,
        busy_flag=busy_flag,
        owned_closables=owned_closables,
    )
    worker_thread.start()
    return server


if __name__ == "__main__":
    from .app import main as app_main

    raise SystemExit(app_main())
