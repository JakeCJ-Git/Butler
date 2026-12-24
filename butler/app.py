"""Start command (`python -m butler.app`) for the Butler WhatsApp assistant."""

from __future__ import annotations

import logging
import os
import shlex
import signal
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .backend import LiveBackend
from .bills import BillReader, BillStore, BillWatcher, GmailClient
from .camera import CameraService, CameraStore, register_camera_tool
from .calendars import CalendarService, CalendarStore, register_calendar_tools
from .consent import ConsentService, ConsentStore, register_consent
from .controller import ButlerConfig
from .feedback import FeedbackStore, register_feedback_tool
from .files import DEFAULT_MAX_FILE_BYTES, VALID_SCAN_MODES, build_scanner_from_settings
from .ha_client import HAClient
from .history_store import ChatHistoryStore
from .home_devices import (
    DEFAULT_CONFIRM_TIMEOUT_SECONDS,
    HomeDeviceService,
    HomeDeviceStore,
    register_home_device_tools,
)
from .identity import PeopleStore, PersonRegistry
from .lists import ListStore, register_list_tool
from .location import LocationService, LocationStore, register_location_tool
from .llm import OllamaClient, parse_keep_alive
from .memories import MemoryStore, register_memory_tool
from .message_store import MessageStore
from .notices import NoticeScheduler, NoticeService, NoticeStore
from .own_settings import OwnSettings, register_own_settings
from .profiles import register_profiles
from .agent_core import AgentScopeController, SessionStore
from .permissions import PermissionStore
from .relay import RelayService, RelayStore, register_relay_tool, remember_in_chat
from .reminders import ReminderScheduler, ReminderStore, register_reminder_tool
from .schedules import ScheduleService, ScheduleStore, register_schedule_tools
from .vault import VaultService, VaultStore, register_vault_tools
from .visitors import (
    VisitorDesk,
    VisitorPassService,
    VisitorPassStore,
    VisitorStore,
    register_visitor_pass_tool,
    register_visitor_tool,
    why_not_let_in,
)
from .weather import WeatherService, register_weather_tool
from .voice import DEFAULT_WHISPER_MODEL, LocalWhisperSTT, QwenSTT
from .waha_adapter import WahaClient, _load_waha_env, create_waha_server

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AppSettings:
    waha_base_url: str
    waha_api_key: str
    waha_session: str
    webhook_hmac_key: str
    webhook_host: str
    webhook_port: int
    data_dir: Path
    db_path: Path
    bot_mention: str
    ollama_base_url: str
    ollama_model: str
    whisper_model: str
    whisper_device: str = "cpu"
    qwen_asr_url: str = ""
    ha_url: str = ""
    ha_token: str = field(default="", repr=False)
    ha_confirm_timeout_seconds: float = DEFAULT_CONFIRM_TIMEOUT_SECONDS
    ollama_keep_alive: str = "-1"
    file_scan_mode: str = ""
    file_max_bytes: int = DEFAULT_MAX_FILE_BYTES
    clamd_host: str = "127.0.0.1"
    clamd_port: int = 3310
    defender_path: str = ""
    bill_senders: tuple[str, ...] = ()
    bill_days_before: tuple[int, ...] = ()
    bill_people: tuple[str, ...] = ()
    fallback_url: str = ""
    fallback_key: str = field(default="", repr=False)
    fallback_model: str = ""
    ha_restart_cmd: str = ""
    go2rtc_url: str = ""  # empty: there are no cameras


def _pick(env: Mapping[str, str], file_env: Mapping[str, str], *keys: str, default: str = "") -> str:
    for key in keys:
        val = str(env.get(key) or "").strip()
        if val:
            return val
        fval = str(file_env.get(key) or "").strip()
        if fval:
            return fval
    return default


def load_app_settings(
    env: Mapping[str, str] | None = None,
    env_file: str | Path = Path("waha/.env"),
) -> AppSettings:
    cur_env = os.environ if env is None else env
    file_env = _load_waha_env(env_file)
    default_data_dir = Path(__file__).resolve().parent.parent / "data"
    raw_data_dir = _pick(cur_env, file_env, "BUTLER_DATA_DIR", default="")
    data_dir = Path(raw_data_dir) if raw_data_dir else default_data_dir
    raw_port = _pick(cur_env, file_env, "BUTLER_WEBHOOK_PORT", default="8765")
    try:
        webhook_port = int(raw_port)
    except ValueError as exc:
        raise ValueError(f"BUTLER_WEBHOOK_PORT 必须是数字，当前是：{raw_port}") from exc

    raw_ha_timeout = _pick(cur_env, file_env, "HA_CONFIRM_TIMEOUT_SECONDS", default="")
    if raw_ha_timeout:
        try:
            ha_confirm_timeout = float(raw_ha_timeout)
        except ValueError as exc:
            raise ValueError(f"HA_CONFIRM_TIMEOUT_SECONDS 必须是数字，当前是：{raw_ha_timeout}") from exc
        if ha_confirm_timeout <= 0:
            raise ValueError("HA_CONFIRM_TIMEOUT_SECONDS 必须大于 0。")
    else:
        ha_confirm_timeout = DEFAULT_CONFIRM_TIMEOUT_SECONDS


    whisper_device = _pick(cur_env, file_env, "BUTLER_WHISPER_DEVICE", default="cpu")
    if whisper_device not in ("cpu", "cuda"):
        raise ValueError(f"BUTLER_WHISPER_DEVICE 必须是 cpu 或 cuda，当前是：{whisper_device}")

    file_scan_mode = _pick(cur_env, file_env, "BUTLER_FILE_SCAN", default="").lower()
    if file_scan_mode and file_scan_mode not in VALID_SCAN_MODES:
        raise ValueError(f"BUTLER_FILE_SCAN 必须是 clamd、defender 或 off，当前是：{file_scan_mode}")

    raw_max_mb = _pick(cur_env, file_env, "BUTLER_FILE_MAX_MB", default="")
    if raw_max_mb:
        try:
            max_mb = float(raw_max_mb)
        except ValueError as exc:
            raise ValueError(f"BUTLER_FILE_MAX_MB 必须是数字，当前是：{raw_max_mb}") from exc
        if max_mb <= 0:
            raise ValueError("BUTLER_FILE_MAX_MB 必须大于 0。")
        file_max_bytes = max(1, int(max_mb * 1024 * 1024))
    else:
        file_max_bytes = DEFAULT_MAX_FILE_BYTES

    raw_clamd_port = _pick(cur_env, file_env, "BUTLER_CLAMD_PORT", default="3310")
    try:
        clamd_port = int(raw_clamd_port)
    except ValueError as exc:
        raise ValueError(f"BUTLER_CLAMD_PORT 必须是数字，当前是：{raw_clamd_port}") from exc

    def listed(key: str) -> tuple[str, ...]:
        return tuple(x.strip() for x in _pick(cur_env, file_env, key).split(",") if x.strip())

    raw_days = listed("BUTLER_BILL_DAYS_BEFORE")
    if not all(x.isdecimal() for x in raw_days):
        raise ValueError(f"BUTLER_BILL_DAYS_BEFORE 必须是用逗号分开的天数，当前是：{','.join(raw_days)}")

    return AppSettings(
        waha_base_url=_pick(cur_env, file_env, "WAHA_BASE_URL", default="http://127.0.0.1:3000"),
        waha_api_key=_pick(cur_env, file_env, "WAHA_API_KEY_PLAIN", "WAHA_API_KEY", default=""),
        waha_session=_pick(cur_env, file_env, "WAHA_SESSION", default="default"),
        webhook_hmac_key=_pick(cur_env, file_env, "WHATSAPP_HOOK_HMAC_KEY", default=""),
        webhook_host=_pick(cur_env, file_env, "BUTLER_WEBHOOK_HOST", default="127.0.0.1"),
        webhook_port=webhook_port,
        data_dir=data_dir,
        db_path=data_dir / "butler.db",
        bot_mention=_pick(cur_env, file_env, "BUTLER_BOT_MENTION", default="@管家"),
        ollama_base_url=_pick(cur_env, file_env, "OLLAMA_BASE_URL", default="http://127.0.0.1:11434"),
        ollama_model=_pick(cur_env, file_env, "BUTLER_OLLAMA_MODEL", default="qwen3.5:4b"),
        whisper_model=_pick(cur_env, file_env, "BUTLER_WHISPER_MODEL", default=DEFAULT_WHISPER_MODEL),
        whisper_device=whisper_device,
        qwen_asr_url=_pick(cur_env, file_env, "BUTLER_QWEN_ASR_URL"),
        ha_url=_pick(cur_env, file_env, "HA_URL", default=""),
        ha_token=_pick(cur_env, file_env, "HA_TOKEN", default=""),
        ha_confirm_timeout_seconds=ha_confirm_timeout,
        ollama_keep_alive=_pick(cur_env, file_env, "BUTLER_OLLAMA_KEEP_ALIVE", default="-1"),
        file_scan_mode=file_scan_mode,
        file_max_bytes=file_max_bytes,
        clamd_host=_pick(cur_env, file_env, "BUTLER_CLAMD_HOST", default="127.0.0.1"),
        clamd_port=clamd_port,
        defender_path=_pick(cur_env, file_env, "BUTLER_DEFENDER_PATH", default=""),
        bill_senders=listed("BUTLER_BILL_SENDERS"),
        bill_days_before=tuple(int(x) for x in raw_days),
        bill_people=listed("BUTLER_BILL_PEOPLE"),
        fallback_url=_pick(cur_env, file_env, "BUTLER_FALLBACK_URL"),
        fallback_key=_pick(cur_env, file_env, "BUTLER_FALLBACK_KEY"),
        fallback_model=_pick(cur_env, file_env, "BUTLER_FALLBACK_MODEL"),
        ha_restart_cmd=_pick(cur_env, file_env, "BUTLER_HA_RESTART_CMD"),
        go2rtc_url=_pick(cur_env, file_env, "BUTLER_GO2RTC_URL"),
    )


# A normal start of Home Assistant takes up to 2 minutes; a command that has not returned by then is stuck.
_RESTART_TIMEOUT_S = 120.0


def ha_restarter(command: str, timeout: float = _RESTART_TIMEOUT_S) -> Callable[[], bool] | None:
    """Runs the owner's restart command without a shell; None when there is none."""
    args = shlex.split(command)
    if not args:
        return None

    def restart() -> bool:
        try:
            return subprocess.run(args, timeout=timeout, capture_output=True).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            logger.exception("The command to restart Home Assistant did not run through")
            return False

    return restart


def ha_supervisor_alive(ha_url: str) -> bool:
    """Whether the observer on port 4357 answers, which it also does while Home Assistant is being updated.

    https://developers.home-assistant.io/docs/supervisor/
    """
    try:
        with urllib.request.urlopen(f"http://{urllib.parse.urlsplit(ha_url).hostname}:4357", timeout=5):
            return True
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError):
        return False


class AppRuntime:
    """Owns all SQLite stores, controller, and HTTP server for clean shutdown."""

    def __init__(
        self,
        *,
        settings: AppSettings,
        people_store: PeopleStore,
        person_registry: PersonRegistry,
        history_store: ChatHistoryStore,
        message_store: MessageStore,
        server: Any,
        permission_store: PermissionStore | None = None,
        consent_store: ConsentStore | None = None,
        camera_store: CameraStore | None = None,
        reminder_store: ReminderStore | None = None,
        reminder_scheduler: ReminderScheduler | None = None,
        notice_store: NoticeStore | None = None,
        notice_scheduler: NoticeScheduler | None = None,
        home_device_store: HomeDeviceStore | None = None,
        calendar_store: CalendarStore | None = None,
        location_store: LocationStore | None = None,
        schedule_store: ScheduleStore | None = None,
        list_store: ListStore | None = None,
        memory_store: MemoryStore | None = None,
        feedback_store: FeedbackStore | None = None,
        vault_store: VaultStore | None = None,
        relay_store: RelayStore | None = None,
        visitor_store: VisitorStore | None = None,
        pass_store: VisitorPassStore | None = None,
        controller: Any = None,
        bill_watcher: BillWatcher | None = None,
    ) -> None:
        self.settings = settings
        self.people_store = people_store
        self.person_registry = person_registry
        self.history_store = history_store
        self.message_store = message_store
        self.home_device_store = home_device_store
        self.calendar_store = calendar_store
        self.location_store = location_store
        self.schedule_store = schedule_store
        self.list_store = list_store
        self.memory_store = memory_store
        self.feedback_store = feedback_store
        self.vault_store = vault_store
        self.relay_store = relay_store
        self.visitor_store = visitor_store
        self.pass_store = pass_store
        self.controller = controller
        self.server = server
        self.permission_store = permission_store
        self.consent_store = consent_store
        self.camera_store = camera_store
        self.reminder_store = reminder_store
        self.reminder_scheduler = reminder_scheduler
        self.notice_store = notice_store
        self.notice_scheduler = notice_scheduler
        self.bill_watcher = bill_watcher
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.reminder_scheduler is not None:
                self.reminder_scheduler.stop()
            if self.notice_scheduler is not None:
                self.notice_scheduler.stop()
            if self.bill_watcher is not None:
                self.bill_watcher.stop()
                self.bill_watcher.store.close()
        finally:
            try:
                self.server.server_close()
            finally:
                close_core = getattr(self.controller, "close", None)
                if callable(close_core):
                    close_core()
                for store in (
                    self.calendar_store,
                    self.location_store,
                    self.schedule_store,
                    self.visitor_store,
                    self.pass_store,
                    self.relay_store,
                    self.vault_store,
                    self.home_device_store,
                    self.feedback_store,
                    self.memory_store,
                    self.list_store,
                    self.notice_store,
                    self.reminder_store,
                    self.permission_store,
                    self.consent_store,
                    self.camera_store,
                    self.message_store,
                    self.history_store,
                    self.person_registry,
                    self.people_store,
                ):
                    if store is None:
                        continue
                    try:
                        store.close()
                    except Exception:
                        pass


def build_app_runtime(
    settings: AppSettings,
    *,
    waha_client: Any = None,
    controller: Any = None,
    stt: Any = None,
) -> AppRuntime:
    if not settings.webhook_hmac_key:
        raise RuntimeError(
            "不能启动：缺少 WHATSAPP_HOOK_HMAC_KEY。"
            "请先在环境变量或 waha/.env 中设置一个随机密钥，并保持和 WAHA 一致后再启动。"
        )

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    people_store = PeopleStore(settings.db_path)
    try:
        if people_store.count_people() == 0:
            raise RuntimeError(
                "不能启动：数据库里还没有任何成员。"
                "请先运行 python -m butler.admin people add <id> <name> <role> 添加成员，"
                "再运行 python -m butler.admin bind <whatsapp-id> <person-id> 绑定 WhatsApp 账号。"
            )
    except Exception:
        people_store.close()
        raise

    person_registry = PersonRegistry(people_store=people_store, sqlite_path=settings.db_path)
    history_store = ChatHistoryStore(db_path=settings.db_path)
    message_store = MessageStore(db_path=settings.db_path)
    permission_store = PermissionStore(db_path=settings.db_path)
    reminder_store = ReminderStore(db_path=settings.db_path)
    notice_store = NoticeStore(db_path=settings.db_path)
    list_store = ListStore(db_path=settings.db_path)
    memory_store = MemoryStore(db_path=settings.db_path)
    feedback_store = FeedbackStore(db_path=settings.db_path)
    vault_store = VaultStore(
        db_path=settings.db_path,
        vault_dir=settings.data_dir / "vault",
        staging_dir=settings.data_dir / "vault_staged",
    )
    vault_store.cleanup_expired_staged()
    relay_store = RelayStore(settings.db_path)
    visitor_store = VisitorStore(settings.db_path)
    pass_store = VisitorPassStore(settings.db_path)
    pass_service = VisitorPassService(pass_store, people_store=people_store)

    client = waha_client or WahaClient(
        base_url=settings.waha_base_url,
        api_key=settings.waha_api_key,
        session=settings.waha_session,
    )
    stt_obj = stt
    if stt_obj is None:
        stt_obj = LocalWhisperSTT(model_id=settings.whisper_model, device=settings.whisper_device)
        if settings.qwen_asr_url:
            stt_obj = QwenSTT(settings.qwen_asr_url, backup=stt_obj)
    home_device_store: HomeDeviceStore | None = None
    calendar_store: CalendarStore | None = None
    location_store: LocationStore | None = None
    schedule_store: ScheduleStore | None = None
    ha_client_ref: HAClient | None = None
    tidy_schedules: Callable[[], None] | None = None
    ctrl = controller
    if ctrl is None:
        backend = LiveBackend(
            person_registry=person_registry,
            history_store=history_store,
            permission_store=permission_store,
        )
        if settings.ha_url and settings.ha_token:
            try:
                home_device_store = HomeDeviceStore(settings.db_path)
                calendar_store = CalendarStore(settings.db_path)
                ha_client = HAClient(base_url=settings.ha_url, token=settings.ha_token)
                ha_client_ref = ha_client
                home_service = HomeDeviceService(
                    ha_client=ha_client,
                    device_store=home_device_store,
                    backend=backend,
                    confirm_timeout_seconds=settings.ha_confirm_timeout_seconds,
                )
                if home_device_store.list_devices():  # nothing to control until the owner has chosen devices
                    register_home_device_tools(backend, home_service)
                    schedule_store = ScheduleStore(settings.db_path)
                    schedules = ScheduleService(
                        store=schedule_store,
                        backend=backend,
                        home=home_service,
                        ha_client=ha_client,
                        confirm_timeout_seconds=settings.ha_confirm_timeout_seconds,
                    )
                    register_schedule_tools(backend, schedules)
                    tidy_schedules = schedules.tidy
                calendar_service = CalendarService(
                    ha_client=ha_client,
                    calendar_store=calendar_store,
                    backend=backend,
                    confirm_timeout_seconds=settings.ha_confirm_timeout_seconds,
                )
                register_calendar_tools(backend, calendar_service)
                location_store = LocationStore(settings.db_path)
                register_location_tool(backend, LocationService(store=location_store, backend=backend, ha_client=ha_client))
                register_weather_tool(backend, WeatherService(ha_client=ha_client))
            except Exception:
                if location_store is not None:
                    location_store.close()
                if schedule_store is not None:
                    schedule_store.close()
                if calendar_store is not None:
                    calendar_store.close()
                if home_device_store is not None:
                    home_device_store.close()
                for store in (visitor_store, pass_store, relay_store, vault_store, feedback_store, memory_store, list_store, notice_store, reminder_store, permission_store, message_store, history_store, person_registry, people_store):
                    try:
                        store.close()
                    except Exception:
                        pass
                raise
        ctrl = AgentScopeController(
            config=ButlerConfig(
                model=settings.ollama_model,
                base_url=settings.ollama_base_url,
                keep_alive=parse_keep_alive(settings.ollama_keep_alive),
                fallback_url=settings.fallback_url,
                fallback_key=settings.fallback_key,
                fallback_model=settings.fallback_model,
            ),
            sandbox=backend,
            sessions=SessionStore(str(settings.db_path)),
        )
    scanner = build_scanner_from_settings(
        settings.file_scan_mode,
        clamd_host=settings.clamd_host,
        clamd_port=settings.clamd_port,
        defender_path=settings.defender_path,
    )
    sandbox = getattr(ctrl, "sandbox", None)
    bill_watcher: BillWatcher | None = None
    consent_store: ConsentStore | None = None
    camera_store: CameraStore | None = None
    embed = OllamaClient(base_url=settings.ollama_base_url, keep_alive=parse_keep_alive(settings.ollama_keep_alive)).embed
    if isinstance(sandbox, LiveBackend):
        sandbox.history_embed_fn = embed
    vault_service = VaultService(
        store=vault_store,
        backend=sandbox if isinstance(sandbox, LiveBackend) else None,
        waha_client=client,
        message_store=message_store,
        person_registry=person_registry,
        scanner=scanner,
        max_bytes=settings.file_max_bytes,
        embed_fn=embed,
    )
    visitors = VisitorDesk(
        store=visitor_store,
        family_group=lambda: relay_store.family_group,
        waha_client=client,
        message_store=message_store,
        check_file=lambda data: why_not_let_in(scanner, data),
        guard_note=pass_service.guard_note,
    )
    if isinstance(sandbox, LiveBackend):
        if sandbox.permission_store is None:
            sandbox.permission_store = permission_store
        if "reminder_manage" not in sandbox._handlers:
            register_reminder_tool(sandbox, reminder_store)
        if "list_manage" not in sandbox._handlers:
            register_list_tool(sandbox, list_store)
        if "memory_manage" not in sandbox._handlers:
            register_memory_tool(sandbox, memory_store)
        if "feedback_save" not in sandbox._handlers:
            register_feedback_tool(sandbox, feedback_store)
        if "vault_find" not in sandbox._handlers:
            register_vault_tools(sandbox, vault_service)
        register_profiles(sandbox)
        if "visitor_manage" not in sandbox._handlers:
            register_visitor_tool(sandbox, visitors)
        if "visitor_pass_manage" not in sandbox._handlers:
            register_visitor_pass_tool(sandbox, pass_service)
        if "relay_message" not in sandbox._handlers:
            register_relay_tool(
                sandbox,
                RelayService(
                    store=relay_store,
                    backend=sandbox,
                    waha_client=client,
                    message_store=message_store,
                    on_sent=lambda chat_id, person, text: remember_in_chat(ctrl, history_store, chat_id, person, text),
                ),
            )
        location_store = location_store or LocationStore(settings.db_path)
        register_own_settings(sandbox, OwnSettings(backend=sandbox, people=people_store, notices=notice_store, locations=location_store))
        consent_store = ConsentStore(settings.db_path)
        consent = ConsentService(store=consent_store, backend=sandbox, vault=vault_service, relay=sandbox.relay)
        register_consent(sandbox, consent)
        if settings.go2rtc_url:
            camera_store = CameraStore(settings.db_path)
            register_camera_tool(sandbox, CameraService(store=camera_store, backend=sandbox, url=settings.go2rtc_url, waha_client=client))
        every_minute = tidy_schedules

        def tidy_schedules() -> None:
            consent.expire()
            if every_minute is not None:
                every_minute()


    gmail = GmailClient.from_folder(settings.data_dir) if settings.bill_senders else None
    if gmail is not None and isinstance(sandbox, LiveBackend):
        chats = RelayService(store=relay_store, backend=sandbox, waha_client=client, message_store=message_store)
        bill_watcher = BillWatcher(
            gmail=gmail,
            reader=BillReader(
                OllamaClient(
                    base_url=settings.ollama_base_url,
                    timeout=180,
                    keep_alive=parse_keep_alive(settings.ollama_keep_alive),
                ),
                model=settings.ollama_model,
            ),
            store=BillStore(settings.db_path),
            list_store=list_store,
            senders=settings.bill_senders,
            days_before=settings.bill_days_before,
            people=settings.bill_people,
            chat_of=chats.chat_of,
            owners=lambda: [p.person_id for p in people_store.list_people() if p.role == "owner"],
            waha_client=client,
            message_store=message_store,
        )

    reminder_scheduler = ReminderScheduler(
        reminder_store=reminder_store,
        waha_client=client,
        message_store=message_store,
        every_minute=tidy_schedules,
    )
    notice_scheduler = NoticeScheduler(
        service=NoticeService(
            store=notice_store,
            people_store=people_store,
            person_registry=person_registry,
            waha_client=client,
            message_store=message_store,
            ha_client=ha_client_ref,
            calendar_store=calendar_store,
            reminder_store=reminder_store,
            list_store=list_store,
            vault_store=vault_store,
            location_store=location_store,
            history_store=history_store,
            feedback_store=feedback_store,
            memory_store=memory_store,
        )
    )
    notices = notice_scheduler.service
    if home_device_store is not None:
        # Curtains are open or shut, not left on.
        notices.known_devices = lambda: [
            {"entity_id": d.entity_id, "name": d.name if d.name.startswith(d.room) else f"{d.room}{d.name}", "kind": d.kind,
             "room": d.room, "scope": d.scope, "owner_person_id": d.owner_person_id}
            for d in home_device_store.list_devices()
            if d.kind != "cover"
        ]
    notices.restart_home_assistant = ha_restarter(settings.ha_restart_cmd)
    if settings.ha_url:
        notices.supervisor_alive = lambda: ha_supervisor_alive(settings.ha_url)

    try:
        server = create_waha_server(
            host=settings.webhook_host,
            port=settings.webhook_port,
            waha_client=client,
            controller=ctrl,
            person_registry=person_registry,
            history_store=history_store,
            stt=stt_obj,
            voice_folder=settings.data_dir / "training" / "voice",
            bot_mention=settings.bot_mention,
            people_store=people_store,
            message_store=message_store,
            webhook_hmac_key=settings.webhook_hmac_key,
            require_hmac=True,
            typing_delay=1.0,
            vault_service=vault_service,
            visitors=visitors,
            notices=notices,
        )
        server.stt = stt_obj
        server.vault_service = vault_service
        if isinstance(stt_obj, (LocalWhisperSTT, QwenSTT)):
            stt_obj.household_words = lambda: (
                [name for d in (home_device_store.list_devices() if home_device_store else []) for name in (*d.room_aliases, d.room)],
                [],
                person_registry.spoken_names(),
            )
    except Exception:
        for store in (
            visitor_store,
            pass_store,
            relay_store,
            calendar_store,
            location_store,
            schedule_store,
            vault_store,
            home_device_store,
            feedback_store,
            memory_store,
            list_store,
            notice_store,
            reminder_store,
            permission_store,
            message_store,
            history_store,
            person_registry,
            people_store,
        ):
            if store is None:
                continue
            try:
                store.close()
            except Exception:
                pass
        raise

    return AppRuntime(
        settings=settings,
        people_store=people_store,
        person_registry=person_registry,
        history_store=history_store,
        message_store=message_store,
        home_device_store=home_device_store,
        calendar_store=calendar_store,
        location_store=location_store,
        schedule_store=schedule_store,
        list_store=list_store,
        memory_store=memory_store,
        feedback_store=feedback_store,
        vault_store=vault_store,
        relay_store=relay_store,
        visitor_store=visitor_store,
        pass_store=pass_store,
        server=server,
        permission_store=permission_store,
        consent_store=consent_store,
        camera_store=camera_store,
        reminder_store=reminder_store,
        reminder_scheduler=reminder_scheduler,
        notice_store=notice_store,
        notice_scheduler=notice_scheduler,
        controller=ctrl if controller is None else None,
        bill_watcher=bill_watcher,
    )


def _ensure_utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def run_app(
    settings: AppSettings,
    *,
    waha_client: Any = None,
    controller: Any = None,
    stt: Any = None,
    stop_event: threading.Event | None = None,
) -> int:
    try:
        runtime = build_app_runtime(
            settings,
            waha_client=waha_client,
            controller=controller,
            stt=stt,
        )
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    warm_up = getattr(runtime.server.controller, "warm_up", None)
    if callable(warm_up):
        try:
            warm_status = warm_up()
            logger.info("Controller warm-up finished: %s", warm_status)
        except Exception as exc:
            logger.warning("Controller warm-up failed: %s", exc)
    if callable(getattr(getattr(runtime.server, "stt", None), "warm_up", None)):
        try:
            runtime.server.stt.warm_up()
        except Exception as exc:
            logger.warning("Voice warm-up failed: %s", exc)

    vault = getattr(runtime.server, "vault_service", None)
    if vault is not None:
        threading.Thread(target=vault.warm_up, name="vault-warm-up", daemon=True).start()
        threading.Thread(target=runtime.history_store.read_meaning, args=(vault.embed_fn,), name="history-warm-up", daemon=True).start()

    stopper = stop_event if stop_event is not None else threading.Event()
    prev_handlers: dict[int, Any] = {}

    def _handle_signal(signum: int, frame: Any) -> None:
        stopper.set()

    can_install_signals = threading.current_thread() is threading.main_thread()
    if can_install_signals:
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_signal)

    serve_thread = threading.Thread(
        target=runtime.server.serve_forever,
        kwargs={"poll_interval": 0.2},
        name="butler-http-server",
        daemon=True,
    )
    serve_thread.start()
    if runtime.reminder_scheduler is not None:
        runtime.reminder_scheduler.start()
    if runtime.notice_scheduler is not None:
        runtime.notice_scheduler.start()
    if runtime.bill_watcher is not None:
        runtime.bill_watcher.start()
    host, port = runtime.server.server_address[:2]
    print(f"Butler 已启动，监听地址：http://{host}:{port}/waha/webhook", flush=True)
    try:
        while not stopper.is_set():
            stopper.wait(timeout=0.2)
    except KeyboardInterrupt:
        stopper.set()
    finally:
        if runtime.reminder_scheduler is not None:
            runtime.reminder_scheduler.stop()
        if runtime.notice_scheduler is not None:
            runtime.notice_scheduler.stop()
        runtime.server.shutdown()
        serve_thread.join(timeout=5.0)
        runtime.close()
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)
        print("Butler 已安全停止。", flush=True)
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    env_file: str | Path = Path("waha/.env"),
) -> int:
    _ensure_utf8_streams()
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        print("python -m butler.app 不接受额外参数，请通过环境变量或 waha/.env 配置。", file=sys.stderr)
        return 2
    try:
        settings = load_app_settings(env=env, env_file=env_file)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return run_app(settings)


if __name__ == "__main__":
    raise SystemExit(main())
