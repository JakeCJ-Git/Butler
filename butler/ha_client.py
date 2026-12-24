"""Pure-stdlib Home Assistant REST client with strict token redaction."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .waha_adapter import _load_waha_env

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_WS_MAX_FRAME_BYTES = 8 * 1024 * 1024

_AREA_TEMPLATE = (
    "{% set ns = namespace(items=[]) %}"
    "{% for s in states %}"
    "{% set a = area_name(s.entity_id) %}"
    "{% if a %}{% set ns.items = ns.items + [[s.entity_id, a]] %}{% endif %}"
    "{% endfor %}"
    "{{ ns.items | tojson }}"
)


class HAError(Exception):
    """Base error for Home Assistant REST client failures."""


class HAAuthError(HAError):
    """Authentication or authorization error (HTTP 401/403)."""


class HANotFoundError(HAError):
    """Requested resource or entity was not found (HTTP 404)."""


class HAConnectionError(HAError):
    """Network, DNS, socket, or timeout failure reaching Home Assistant."""


class HAInvalidResponseError(HAError):
    """Home Assistant returned non-JSON or an unexpected JSON structure."""


class HAServerError(HAError):
    """Home Assistant returned HTTP 5xx or another unexpected error status."""


def resolve_ha_env(
    env: Mapping[str, str] | None = None,
    env_file: str | Path = Path("waha/.env"),
) -> tuple[str, str]:
    """Read HA_URL and HA_TOKEN from process env first, then fallback env file."""
    cur_env = os.environ if env is None else env
    file_env = _load_waha_env(env_file)

    def _get(key: str) -> str:
        val = str(cur_env.get(key) or "").strip()
        if val:
            return val
        return str(file_env.get(key) or "").strip()

    return _get("HA_URL"), _get("HA_TOKEN")


def _automation_path(automation_id: str) -> str:
    return f"/api/config/automation/config/{urllib.parse.quote(automation_id, safe='')}"


class HAClient:
    """Minimal REST client for Home Assistant using a long-lived access token."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 10.0) -> None:
        cleaned_url = str(base_url or "").strip().rstrip("/")
        if not cleaned_url or not (
            cleaned_url.startswith("http://") or cleaned_url.startswith("https://")
        ):
            raise ValueError("HA_URL must start with http:// or https://")
        cleaned_token = str(token or "").strip()
        if not cleaned_token:
            raise ValueError("HA_TOKEN must not be empty")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.base_url = cleaned_url
        self._token = cleaned_token
        self.timeout = float(timeout)

    def __repr__(self) -> str:
        return f"HAClient(base_url={self.base_url!r}, token_set={bool(self._token)})"

    def __str__(self) -> str:
        return repr(self)

    def _scrub(self, text: str) -> str:
        if not text:
            return ""
        if self._token and self._token in text:
            return text.replace(self._token, "***")
        return text

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        expect_json: bool = True,
    ) -> Any:
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json" if expect_json else "text/plain, application/json",
        }
        body_bytes: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            finally:
                exc.close()
            snippet = self._scrub(err_body.strip())[:240]
            detail = f"HTTP {exc.code}" + (f": {snippet}" if snippet else "")
            if exc.code in (401, 403):
                raise HAAuthError(f"Home Assistant authentication failed ({detail})") from None
            if exc.code == 404:
                raise HANotFoundError(f"Home Assistant resource not found ({detail})") from None
            if 500 <= exc.code < 600:
                raise HAServerError(f"Home Assistant server error ({detail})") from None
            raise HAError(f"Home Assistant request failed ({detail})") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = self._scrub(str(exc))
            raise HAConnectionError(f"Failed to connect to Home Assistant: {reason}") from None

        if not expect_json:
            return raw

        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise HAInvalidResponseError("Home Assistant returned non-JSON response") from None

    def get_states(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/api/states", expect_json=True)
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise HAInvalidResponseError("Home Assistant /api/states returned unexpected JSON shape")
        return data

    def get_state(self, entity_id: str) -> dict[str, Any]:
        eid = str(entity_id or "").strip()
        if not eid:
            raise ValueError("entity_id must not be empty")
        quoted = urllib.parse.quote(eid, safe="")
        data = self._request("GET", f"/api/states/{quoted}", expect_json=True)
        if not isinstance(data, dict) or "entity_id" not in data or "state" not in data:
            raise HAInvalidResponseError("Home Assistant /api/states/<id> returned unexpected JSON shape")
        return data

    def get_history(self, entity_ids: Sequence[str], start: datetime, end: datetime) -> dict[str, list[dict[str, Any]]]:
        """Every state these had in that time, first the one at the start: https://developers.home-assistant.io/docs/api/rest/"""
        query = urllib.parse.urlencode({"filter_entity_id": ",".join(entity_ids), "end_time": end.isoformat()})
        since = urllib.parse.quote(start.isoformat(), safe="")
        data = self._request("GET", f"/api/history/period/{since}?{query}&no_attributes")
        if not isinstance(data, list) or not all(isinstance(rows, list) for rows in data):
            raise HAInvalidResponseError("Home Assistant /api/history returned unexpected JSON shape")
        return {str(rows[0].get("entity_id")): rows for rows in data if rows}

    def call_service(
        self,
        domain: str,
        service: str,
        data: dict[str, Any] | None = None,
        *,
        return_response: bool = False,
    ) -> Any:
        dom = str(domain or "").strip()
        svc = str(service or "").strip()
        if not dom or not svc:
            raise ValueError("domain and service must not be empty")
        qdom = urllib.parse.quote(dom, safe="")
        qsvc = urllib.parse.quote(svc, safe="")
        suffix = "?return_response" if return_response else ""
        return self._request(
            "POST",
            f"/api/services/{qdom}/{qsvc}{suffix}",
            payload={} if data is None else dict(data),
            expect_json=True,
        )

    # The three calls of Home Assistant's own automation editor. They need an administrator's token and are in no manual:
    # https://github.com/home-assistant/core/blob/dev/homeassistant/components/config/view.py
    def get_automation(self, automation_id: str) -> dict[str, Any] | None:
        try:
            return self._request("GET", _automation_path(automation_id))
        except HANotFoundError:
            return None

    def save_automation(self, automation_id: str, config: dict[str, Any]) -> None:
        self._request("POST", _automation_path(automation_id), payload=config)

    def delete_automation(self, automation_id: str) -> None:
        self._request("DELETE", _automation_path(automation_id))

    def get_entity_areas(self, entity_ids: Sequence[str] | None = None) -> dict[str, str]:
        rendered = self._request(
            "POST",
            "/api/template",
            payload={"template": _AREA_TEMPLATE},
            expect_json=False,
        )
        text = str(rendered or "").strip()
        if not text:
            raise HAInvalidResponseError("Home Assistant /api/template returned empty response")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            raise HAInvalidResponseError("Home Assistant /api/template returned non-JSON content") from None

        areas: dict[str, str] = {}
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                if isinstance(k, str) and v is not None:
                    area = str(v).strip()
                    if area:
                        areas[k.strip().lower()] = area
        elif isinstance(parsed, list):
            for entry in parsed:
                if (
                    isinstance(entry, (list, tuple))
                    and len(entry) == 2
                    and isinstance(entry[0], str)
                    and entry[1] is not None
                ):
                    area = str(entry[1]).strip()
                    if area:
                        areas[entry[0].strip().lower()] = area
        else:
            raise HAInvalidResponseError("Home Assistant /api/template returned unexpected JSON shape")

        if entity_ids is not None:
            wanted = {str(eid).strip().lower() for eid in entity_ids if str(eid).strip()}
            return {k: v for k, v in areas.items() if k in wanted}
        return areas

    def _ws_endpoint(self) -> tuple[str, int, str, bool]:
        parsed = urllib.parse.urlsplit(self.base_url)
        scheme = parsed.scheme.lower()
        if scheme == "https":
            use_tls = True
            default_port = 443
        elif scheme == "http":
            use_tls = False
            default_port = 80
        else:
            raise ValueError("HA_URL must start with http:// or https://")
        host = parsed.hostname
        if not host:
            raise ValueError("HA_URL is missing a hostname")
        port = parsed.port if parsed.port is not None else default_port
        ws_path = f"{parsed.path.rstrip('/')}/api/websocket"
        return host, port, ws_path, use_tls

    def _ws_command(self, payload: dict[str, Any]) -> Any:
        host, port, ws_path, use_tls = self._ws_endpoint()
        ws = _SimpleWebSocket(
            host=host,
            port=port,
            path=ws_path,
            use_tls=use_tls,
            timeout=self.timeout,
            scrub=self._scrub,
        )
        try:
            ws.connect()
            first = ws.recv_json()
            if not isinstance(first, dict) or first.get("type") != "auth_required":
                raise HAInvalidResponseError(
                    "Home Assistant WebSocket did not send auth_required"
                )
            ws.send_json({"type": "auth", "access_token": self._token})
            auth_reply = ws.recv_json()
            if not isinstance(auth_reply, dict):
                raise HAInvalidResponseError(
                    "Home Assistant WebSocket returned invalid auth response"
                )
            auth_type = auth_reply.get("type")
            if auth_type == "auth_invalid":
                detail = self._scrub(str(auth_reply.get("message") or ""))[:200]
                suffix = f" ({detail})" if detail else ""
                raise HAAuthError(
                    f"Home Assistant WebSocket authentication failed{suffix}"
                )
            if auth_type != "auth_ok":
                raise HAInvalidResponseError(
                    "Home Assistant WebSocket returned unexpected auth response"
                )

            cmd = dict(payload)
            cmd["id"] = 1
            ws.send_json(cmd)
            while True:
                msg = ws.recv_json()
                if not isinstance(msg, dict):
                    raise HAInvalidResponseError(
                        "Home Assistant WebSocket returned non-object message"
                    )
                if msg.get("type") == "result" and msg.get("id") == 1:
                    if msg.get("success") is True:
                        return msg.get("result")
                    err = msg.get("error") if isinstance(msg.get("error"), dict) else {}
                    code = str(err.get("code") or "").strip()
                    emsg = self._scrub(str(err.get("message") or "")).strip()[:240]
                    detail = f"{code}: {emsg}" if (code and emsg) else (code or emsg or "unknown error")
                    if code == "not_found":
                        raise HANotFoundError(
                            f"Home Assistant WebSocket resource not found ({detail})"
                        )
                    if code in ("unauthorized", "auth_invalid"):
                        raise HAAuthError(
                            f"Home Assistant WebSocket authentication failed ({detail})"
                        )
                    raise HAError(
                        f"Home Assistant WebSocket command failed ({detail})"
                    )
        finally:
            ws.close()

    def get_calendar_events(
        self,
        entity_id: str,
        start: str,
        end: str,
    ) -> list[dict[str, Any]]:
        eid = str(entity_id or "").strip()
        start_s = str(start or "").strip()
        end_s = str(end or "").strip()
        if not eid:
            raise ValueError("entity_id must not be empty")
        if not start_s or not end_s:
            raise ValueError("start and end must not be empty")
        quoted = urllib.parse.quote(eid, safe="")
        query = urllib.parse.urlencode({"start": start_s, "end": end_s})
        data = self._request("GET", f"/api/calendars/{quoted}?{query}", expect_json=True)
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise HAInvalidResponseError(
                "Home Assistant /api/calendars/<id> returned unexpected JSON shape"
            )
        return data

    def create_calendar_event(
        self,
        entity_id: str,
        *,
        summary: str,
        start_date_time: str | None = None,
        end_date_time: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        description: str | None = None,
        location: str | None = None,
    ) -> Any:
        eid = str(entity_id or "").strip()
        title = str(summary or "").strip()
        if not eid:
            raise ValueError("entity_id must not be empty")
        if not title:
            raise ValueError("summary must not be empty")
        has_dt = start_date_time is not None or end_date_time is not None
        has_d = start_date is not None or end_date is not None
        if has_dt == has_d:
            raise ValueError(
                "Specify either start_date_time+end_date_time or start_date+end_date"
            )
        payload: dict[str, Any] = {"entity_id": eid, "summary": title}
        if has_dt:
            sdt = str(start_date_time or "").strip()
            edt = str(end_date_time or "").strip()
            if not sdt or not edt:
                raise ValueError("Both start_date_time and end_date_time are required")
            payload["start_date_time"] = sdt
            payload["end_date_time"] = edt
        else:
            sd = str(start_date or "").strip()
            ed = str(end_date or "").strip()
            if not sd or not ed:
                raise ValueError("Both start_date and end_date are required")
            payload["start_date"] = sd
            payload["end_date"] = ed
        if description is not None and str(description).strip():
            payload["description"] = str(description).strip()
        if location is not None and str(location).strip():
            payload["location"] = str(location).strip()
        return self.call_service("calendar", "create_event", payload)

    def delete_calendar_event(
        self,
        entity_id: str,
        *,
        uid: str,
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> Any:
        eid = str(entity_id or "").strip()
        uid_clean = str(uid or "").strip()
        if not eid:
            raise ValueError("entity_id must not be empty")
        if not uid_clean:
            raise ValueError("uid must not be empty")
        cmd: dict[str, Any] = {
            "type": "calendar/event/delete",
            "entity_id": eid,
            "uid": uid_clean,
        }
        if recurrence_id is not None and str(recurrence_id).strip():
            cmd["recurrence_id"] = str(recurrence_id).strip()
        if recurrence_range is not None and str(recurrence_range).strip():
            cmd["recurrence_range"] = str(recurrence_range).strip()
        return self._ws_command(cmd)


class _SimpleWebSocket:
    """Minimal pure-stdlib RFC 6455 client for Home Assistant /api/websocket."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        path: str,
        use_tls: bool,
        timeout: float,
        scrub: Any,
    ) -> None:
        self._host = host
        self._port = port
        self._path = path
        self._use_tls = use_tls
        self._timeout = float(timeout)
        self._scrub = scrub
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._closed = False

    def connect(self) -> None:
        raw_sock: socket.socket | None = None
        try:
            raw_sock = socket.create_connection((self._host, self._port), timeout=self._timeout)
            raw_sock.settimeout(self._timeout)
            if self._use_tls:
                ctx = ssl.create_default_context()
                self._sock = ctx.wrap_socket(raw_sock, server_hostname=self._host)
                raw_sock = None
            else:
                self._sock = raw_sock
                raw_sock = None

            key = base64.b64encode(os.urandom(16)).decode("ascii")
            expected_accept = base64.b64encode(
                hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            host_header = f"[{self._host}]" if ":" in self._host else self._host
            if not ((self._use_tls and self._port == 443) or (not self._use_tls and self._port == 80)):
                host_header = f"{host_header}:{self._port}"
            req = (
                f"GET {self._path} HTTP/1.1\r\n"
                f"Host: {host_header}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "\r\n"
            )
            self._sock.sendall(req.encode("ascii"))

            header_end = -1
            while header_end == -1:
                if len(self._buf) > 65536:
                    raise HAInvalidResponseError("WebSocket handshake headers too large")
                chunk = self._sock.recv(4096)
                if not chunk:
                    raise HAConnectionError("Home Assistant closed connection during WebSocket handshake")
                self._buf.extend(chunk)
                header_end = self._buf.find(b"\r\n\r\n")

            raw_headers = bytes(self._buf[:header_end]).decode("iso-8859-1", errors="replace")
            del self._buf[: header_end + 4]
            lines = raw_headers.split("\r\n")
            status_line = lines[0] if lines else ""
            parts = status_line.split(" ", 2)
            if len(parts) < 2 or parts[1] != "101":
                code = parts[1] if len(parts) >= 2 else "unknown"
                if code in ("401", "403"):
                    raise HAAuthError(f"Home Assistant WebSocket upgrade rejected (HTTP {code})")
                raise HAInvalidResponseError(
                    f"Home Assistant WebSocket upgrade failed (HTTP {self._scrub(code)})"
                )
            hdrs: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()
            accept = hdrs.get("sec-websocket-accept", "")
            if accept != expected_accept:
                raise HAInvalidResponseError(
                    "Home Assistant WebSocket returned invalid Sec-WebSocket-Accept"
                )
        except (OSError, TimeoutError, ssl.SSLError) as exc:
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass
            self.close()
            raise HAConnectionError(
                f"Failed to connect to Home Assistant WebSocket: {self._scrub(str(exc))}"
            ) from None
        except Exception:
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass
            self.close()
            raise

    def _read_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise HAConnectionError(
                    "Home Assistant closed WebSocket connection unexpectedly"
                )
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._sock is None or self._closed:
            raise HAConnectionError("WebSocket connection is closed")
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_json(self, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self._send_frame(0x1, raw)
        except (OSError, TimeoutError, ssl.SSLError) as exc:
            raise HAConnectionError(
                f"Failed writing to Home Assistant WebSocket: {self._scrub(str(exc))}"
            ) from None

    def _recv_frame(self) -> tuple[bool, int, bytes]:
        b0, b1 = self._read_exact(2)
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._read_exact(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._read_exact(8))
        if length > _WS_MAX_FRAME_BYTES:
            raise HAInvalidResponseError("Home Assistant WebSocket frame too large")
        mask = self._read_exact(4) if masked else b""
        data = self._read_exact(length) if length > 0 else b""
        if masked:
            data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        return fin, opcode, data

    def recv_json(self) -> Any:
        try:
            message_chunks: list[bytes] = []
            in_fragment = False
            while True:
                fin, opcode, data = self._recv_frame()
                if opcode == 0x9:  # Ping
                    self._send_frame(0xA, data)
                    continue
                if opcode == 0xA:  # Pong
                    continue
                if opcode == 0x8:  # Close
                    try:
                        self._send_frame(0x8, b"\x03\xe8")
                    except OSError:
                        pass
                    self._closed = True
                    raise HAConnectionError(
                        "Home Assistant closed WebSocket connection"
                    )
                if opcode == 0x0:  # Continuation
                    if not in_fragment:
                        raise HAInvalidResponseError(
                            "Unexpected WebSocket continuation frame"
                        )
                    message_chunks.append(data)
                    if fin:
                        raw = b"".join(message_chunks)
                        break
                    continue
                if opcode == 0x1:  # Text
                    if fin:
                        raw = data
                        break
                    message_chunks = [data]
                    in_fragment = True
                    continue
                raise HAInvalidResponseError(
                    f"Unsupported WebSocket frame opcode: {opcode}"
                )
        except (OSError, TimeoutError, ssl.SSLError) as exc:
            raise HAConnectionError(
                f"Failed reading from Home Assistant WebSocket: {self._scrub(str(exc))}"
            ) from None

        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HAInvalidResponseError(
                "Home Assistant WebSocket returned non-JSON message"
            ) from None

    def close(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is None:
            self._closed = True
            return
        if not self._closed:
            self._closed = True
            try:
                mask = os.urandom(4)
                payload = b"\x03\xe8"
                frame = bytes([0x88, 0x80 | len(payload)]) + mask + bytes(
                    b ^ mask[i & 3] for i, b in enumerate(payload)
                )
                sock.sendall(frame)
            except OSError:
                pass
        try:
            sock.close()
        except OSError:
            pass
