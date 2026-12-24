"""Admin CLI for managing Butler household members and WhatsApp id bindings."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

from .camera import CameraStore
from .calendars import CalendarStore, list_available_calendars
from .feedback import FeedbackStore
from .ha_client import HAAuthError, HAClient, HAConnectionError, HAError, resolve_ha_env
from .home_devices import (
    DeviceImportError,
    HomeDeviceStore,
    export_devices_csv,
    import_devices_csv,
)
from .identity import PeopleStore
from .notices import HOUSE_KINDS, NOTICE_LABELS_ZH, NoticeStore
from .waha_adapter import _load_waha_env

_USAGE = (
    "用法：\n"
    "  python -m butler.admin people add <id> <name> <role> [--room ROOM]\n"
    "  python -m butler.admin people list\n"
    "  python -m butler.admin people birthday <成员编号> <月-日，例如 05-03>\n"
    "  python -m butler.admin bind <whatsapp-id> <person-id>\n"
    "  python -m butler.admin unbind <whatsapp-id>\n"
    "  python -m butler.admin unknown\n"
    "  python -m butler.admin devices export <file.csv>\n"
    "  python -m butler.admin devices import <file.csv>\n"
    "  python -m butler.admin devices list\n"
    "  python -m butler.admin calendars available\n"
    "  python -m butler.admin calendars set family <entity>\n"
    "  python -m butler.admin calendars set <person-id> <entity>\n"
    "  python -m butler.admin calendars list\n"
    "  python -m butler.admin cameras add <名字> <go2rtc画面来源> [--room 房间] [--owner 成员编号]\n"
    "  python -m butler.admin cameras remove <名字>\n"
    "  python -m butler.admin cameras list\n"
    "  python -m butler.admin feedback list\n"
    "  python -m butler.admin notices group <群编号@g.us>\n"
    "  python -m butler.admin notices on|off <appliance_done|low_battery|left_home_devices_on|ha_unreachable|drum_clean|lint_filter|shopping_month>\n"
    "  python -m butler.admin notices battery <到几%或更低就告诉> <回到几%才算换好>\n"
    "  python -m butler.admin notices battery all\n"
    "  python -m butler.admin notices away <公里>\n"
    "  python -m butler.admin notices ha-down <分钟>\n"
    "  python -m butler.admin notices appliances <file.json>\n"
    "  python -m butler.admin notices reactions on|off\n"
    "  python -m butler.admin notices empty-room <房间> <binary_sensor.人体传感器> [分钟，默认 20]\n"
    "  python -m butler.admin notices empty-room <房间> off\n"
    "  python -m butler.admin notices drum <洗衣机计数实体> <次数>\n"
    "  python -m butler.admin notices filter <星期 1-7> <时:分>\n"
    "  python -m butler.admin notices filter-runs <烘干机状态实体> <完成时的状态> <次数>\n"
    "  python -m butler.admin notices tomorrow <时:分>\n"
    "  python -m butler.admin notices list\n"
    "说明：role 可选 owner、family、security；可用 --db <路径> 指定数据库文件。"
)


def _repo_default_data_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "data"


def resolve_db_path(
    db_override: str | None = None,
    env: Mapping[str, str] | None = None,
    env_file: str | Path = Path("waha/.env"),
) -> Path:
    if db_override:
        return Path(db_override)
    cur_env = os.environ if env is None else env
    file_env = _load_waha_env(env_file)
    data_dir = str(cur_env.get("BUTLER_DATA_DIR") or file_env.get("BUTLER_DATA_DIR") or "").strip()
    base = Path(data_dir) if data_dir else _repo_default_data_dir()
    return base / "butler.db"


def _extract_db_override(argv: Sequence[str]) -> tuple[str | None, list[str]]:
    db_override: str | None = None
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--db":
            if i + 1 >= len(argv):
                raise ValueError("参数 --db 后面需要填写数据库文件路径。")
            db_override = argv[i + 1]
            i += 2
            continue
        if tok.startswith("--db="):
            val = tok.split("=", 1)[1].strip()
            if not val:
                raise ValueError("参数 --db 后面需要填写数据库文件路径。")
            db_override = val
            i += 1
            continue
        rest.append(tok)
        i += 1
    return db_override, rest


def _parse_people_add(args: Sequence[str]) -> tuple[str, str, str, str]:
    room = ""
    pos: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--room":
            if i + 1 >= len(args):
                raise ValueError("参数 --room 后面需要填写房间名。")
            room = args[i + 1]
            i += 2
            continue
        if tok.startswith("--room="):
            room = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.startswith("-"):
            raise ValueError(f"不认识的参数：{tok}")
        pos.append(tok)
        i += 1
    if len(pos) != 3:
        raise ValueError("参数数量不对。用法：people add <id> <name> <role> [--room ROOM]")
    return pos[0], pos[1], pos[2], room


def _ensure_utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _print_notices(notices: NoticeStore) -> None:
    def number(value: float | None, unit: str) -> str:
        return "未设置" if value is None else f"{value:g}{unit}"

    print(f"群：{notices.house_group or '未设置'}")
    for kind in HOUSE_KINDS:
        print(f"{kind}\t{NOTICE_LABELS_ZH[kind]}\t{'开' if notices.house_enabled(kind) else '关'}")
    batteries = notices.battery_entities
    chosen = "所有带电池的传感器" if batteries == "all" else "、".join(e["entity_id"] for e in batteries) or "未设置"
    print(f"看哪些电量：{chosen}")
    print(f"电量到多少告诉：{number(notices.battery_low_pct, '%')}；回到多少算换好：{number(notices.battery_ok_pct, '%')}")
    print(f"离家多远才问：{number(notices.away_km, ' 公里')}")
    print(f"Home Assistant 断线几分钟处理：{number(notices.ha_down_minutes, ' 分钟')}")
    print(f"回应表情也算收到：{'开' if notices.reactions_heard else '关'}")
    print(f"家电：{json.dumps(notices.appliances, ensure_ascii=False) if notices.appliances else '未设置'}")
    rooms = "；".join(f"{r['room']}（{r['sensor']}，{r['minutes']:g} 分钟）" for r in notices.empty_rooms)
    print(f"看哪些空房间：{rooms or '未设置'}")
    drum = notices.drum_clean
    counted = f"{drum['entity_id']} 到 {drum['at']:g} 次" if drum else "未设置"
    print(f"滚筒清洁：{counted}")
    at, every = notices.lint_filter_at, notices.lint_filter_runs
    when = f"星期 {at[0] + 1} {at[1]:02d}:{at[2]:02d}" if at else f"每烘干 {every['runs']} 次" if every else "未设置"
    print(f"滤网提醒：{when}")
    print("明天安排几点发：{:02d}:{:02d}".format(*notices.tomorrow_at))


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    env_file: str | Path = Path("waha/.env"),
) -> int:
    _ensure_utf8_streams()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    try:
        db_override, args = _extract_db_override(raw_args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if not args or args[0] in ("-h", "--help", "help"):
        print(_USAGE, file=sys.stdout if args else sys.stderr)
        return 0 if args else 2

    db_path = resolve_db_path(db_override=db_override, env=env, env_file=env_file)
    store = PeopleStore(db_path)
    try:
        cmd = args[0]
        if cmd == "people":
            if len(args) < 2:
                print(f"请指定 people 子命令（add 或 list）。\n{_USAGE}", file=sys.stderr)
                return 2
            sub = args[1]
            if sub == "add":
                try:
                    pid, name, role, room = _parse_people_add(args[2:])
                    rec = store.add_person(pid, name, role, default_room=room)
                except ValueError as exc:
                    print(f"添加失败：{exc}", file=sys.stderr)
                    return 1
                room_note = f"，默认房间：{rec.default_room}" if rec.default_room else ""
                print(f"已添加成员：{rec.person_id}（{rec.canonical_name}，角色：{rec.role}{room_note}）")
                return 0
            if sub == "list":
                if len(args) != 2:
                    print("参数太多。用法：people list", file=sys.stderr)
                    return 2
                people = store.list_people()
                if not people:
                    print("还没有登记任何成员。")
                    return 0
                for rec in people:
                    room_str = rec.default_room or "-"
                    wa_str = ", ".join(rec.wa_jids) if rec.wa_jids else "未绑定"
                    print(
                        f"{rec.person_id}\t{rec.canonical_name}\t{rec.role}\t房间:{room_str}\t账号:{wa_str}"
                    )
                return 0
            if sub == "birthday":
                try:
                    _, person_id, day = args[1:]
                    rec = store.update_person(person_id, birthday=f"{datetime.strptime(f'2000-{day}', '%Y-%m-%d'):%m-%d}")
                except ValueError as exc:
                    print(f"没有记下生日：{exc}", file=sys.stderr)
                    return 1
                print(f"{rec.person_id} 的生日：{rec.birthday}")
                return 0
            print(f"不认识的子命令：people {sub}\n{_USAGE}", file=sys.stderr)
            return 2

        if cmd == "bind":
            if len(args) != 3:
                print("参数数量不对。用法：bind <whatsapp-id> <person-id>", file=sys.stderr)
                return 2
            try:
                wa_id = store.bind(args[1], args[2])
            except ValueError as exc:
                print(f"绑定失败：{exc}", file=sys.stderr)
                return 1
            print(f"已绑定：{wa_id} -> {args[2]}")
            return 0

        if cmd == "unbind":
            if len(args) != 2:
                print("参数数量不对。用法：unbind <whatsapp-id>", file=sys.stderr)
                return 2
            try:
                removed = store.unbind(args[1])
            except ValueError as exc:
                print(f"解绑失败：{exc}", file=sys.stderr)
                return 1
            if not removed:
                print(f"这个账号原本就没有绑定：{args[1]}", file=sys.stderr)
                return 1
            print(f"已解绑：{args[1]}")
            return 0

        if cmd == "unknown":
            if len(args) != 1:
                print("参数太多。用法：unknown", file=sys.stderr)
                return 2
            rows = store.list_unknown()
            if not rows:
                print("目前没有未绑定的来信人。")
                return 0
            for r in rows:
                name_str = r["display_name"] or "-"
                print(f"{r['wa_id']}\t{name_str}\t{r['last_seen_iso']}")
            return 0

        if cmd == "devices":
            if len(args) < 2:
                print(f"请指定 devices 子命令（export、import 或 list）。\n{_USAGE}", file=sys.stderr)
                return 2
            sub = args[1]
            if sub == "export":
                if len(args) != 3:
                    print("参数数量不对。用法：devices export <file.csv>", file=sys.stderr)
                    return 2
                ha_url, ha_token = resolve_ha_env(env=env, env_file=env_file)
                if not ha_url or not ha_token:
                    print(
                        "导出失败：缺少 HA_URL 或 HA_TOKEN。请先在环境变量中配置后再导出。",
                        file=sys.stderr,
                    )
                    return 1
                try:
                    ha_client = HAClient(base_url=ha_url, token=ha_token)
                except ValueError as exc:
                    print(f"导出失败：Home Assistant 地址或密钥配置不对（{exc}）。", file=sys.stderr)
                    return 1
                dev_store = HomeDeviceStore(db_path)
                try:
                    count = export_devices_csv(ha_client, dev_store, Path(args[2]), people_store=store)
                except HAAuthError:
                    print("导出失败：Home Assistant 密钥不对或没有权限。", file=sys.stderr)
                    return 1
                except HAConnectionError:
                    print("导出失败：连不上 Home Assistant，请检查 HA_URL 和网络。", file=sys.stderr)
                    return 1
                except HAError:
                    print("导出失败：读取 Home Assistant 设备列表失败，请稍后再试。", file=sys.stderr)
                    return 1
                except OSError:
                    print(f"导出失败：写不了文件 {args[2]}。", file=sys.stderr)
                    return 1
                finally:
                    dev_store.close()
                print(f"已导出 {count} 个候选设备到：{args[2]}")
                return 0

            if sub == "import":
                if len(args) != 3:
                    print("参数数量不对。用法：devices import <file.csv>", file=sys.stderr)
                    return 2
                dev_store = HomeDeviceStore(db_path)
                try:
                    records = import_devices_csv(Path(args[2]), dev_store, people_store=store)
                except DeviceImportError as exc:
                    print("导入失败，数据库未做任何修改：", file=sys.stderr)
                    for err_line in exc.errors:
                        print(f"  - {err_line}", file=sys.stderr)
                    return 1
                except OSError:
                    print(f"导入失败：读不到文件 {args[2]}。", file=sys.stderr)
                    return 1
                finally:
                    dev_store.close()
                print(f"已导入 {len(records)} 个允许控制的设备。")
                return 0

            if sub == "list":
                if len(args) != 2:
                    print("参数太多。用法：devices list", file=sys.stderr)
                    return 2
                dev_store = HomeDeviceStore(db_path)
                try:
                    devices = dev_store.list_devices()
                finally:
                    dev_store.close()
                if not devices:
                    print("还没有导入任何允许控制的设备。")
                    return 0
                people_map = {p.person_id: p.canonical_name for p in store.list_people()}
                for d in devices:
                    aliases_str = "/".join(d.aliases) if d.aliases else "-"
                    if d.scope == "shared":
                        owner_str = "共享"
                    else:
                        owner_name = people_map.get(d.owner_person_id, "")
                        owner_str = f"{owner_name}({d.owner_person_id})" if owner_name else d.owner_person_id
                    print(f"{d.entity_id}\t{d.name}\t别名:{aliases_str}\t房间:{d.room}\t归属:{owner_str}")
                return 0

            print(f"不认识的子命令：devices {sub}\n{_USAGE}", file=sys.stderr)
            return 2

        if cmd == "calendars":
            if len(args) < 2:
                print(f"请指定 calendars 子命令（available、set 或 list）。\n{_USAGE}", file=sys.stderr)
                return 2
            sub = args[1]
            if sub == "available":
                if len(args) != 2:
                    print("参数太多。用法：calendars available", file=sys.stderr)
                    return 2
                ha_url, ha_token = resolve_ha_env(env=env, env_file=env_file)
                if not ha_url or not ha_token:
                    print(
                        "读取失败：缺少 HA_URL 或 HA_TOKEN。请先在环境变量中配置后再查看。",
                        file=sys.stderr,
                    )
                    return 1
                try:
                    ha_client = HAClient(base_url=ha_url, token=ha_token)
                except ValueError as exc:
                    print(f"读取失败：Home Assistant 地址或密钥配置不对（{exc}）。", file=sys.stderr)
                    return 1
                try:
                    cals = list_available_calendars(ha_client)
                except HAAuthError:
                    print("读取失败：Home Assistant 密钥不对或没有权限。", file=sys.stderr)
                    return 1
                except HAConnectionError:
                    print("读取失败：连不上 Home Assistant，请检查 HA_URL 和网络。", file=sys.stderr)
                    return 1
                except HAError:
                    print("读取失败：获取 Home Assistant 日历列表失败，请稍后再试。", file=sys.stderr)
                    return 1
                if not cals:
                    print("Home Assistant 里没有找到任何日历。")
                    return 0
                for c in cals:
                    avail_str = "可用" if c.available else f"不可用({c.state or 'unknown'})"
                    print(f"{c.entity_id}\t{c.name}\t状态:{avail_str}\t权限:{c.capability_label()}")
                return 0

            if sub == "set":
                if len(args) != 4:
                    print(
                        "参数数量不对。用法：calendars set family <entity> 或 calendars set <person-id> <entity>",
                        file=sys.stderr,
                    )
                    return 2
                target, entity = args[2], args[3]
                cal_store = CalendarStore(db_path)
                try:
                    if target == "family":
                        mapping = cal_store.set_family_calendar(entity)
                        print(f"已设置家庭日历：{mapping.entity_id}")
                        return 0
                    person = store.get_person(target)
                    if person is None:
                        print(f"设置失败：找不到成员 {target}，请先添加成员。", file=sys.stderr)
                        return 1
                    mapping = cal_store.set_person_calendar(person.person_id, entity)
                    print(f"已设置 {person.canonical_name}（{person.person_id}）的个人日历：{mapping.entity_id}")
                    return 0
                except ValueError as exc:
                    print(f"设置失败：{exc}", file=sys.stderr)
                    return 1
                finally:
                    cal_store.close()

            if sub == "list":
                if len(args) != 2:
                    print("参数太多。用法：calendars list", file=sys.stderr)
                    return 2
                cal_store = CalendarStore(db_path)
                try:
                    mappings = cal_store.list_mappings()
                finally:
                    cal_store.close()
                if not mappings:
                    print("还没有设置任何日历对应关系。")
                    return 0
                people_map = {p.person_id: p.canonical_name for p in store.list_people()}
                for m in mappings:
                    if m.kind == "family":
                        label = "家庭日历"
                    else:
                        pname = people_map.get(m.person_id, "")
                        label = f"{pname}({m.person_id})" if pname else m.person_id
                    print(f"{label}\t{m.entity_id}")
                return 0

            print(f"不认识的子命令：calendars {sub}\n{_USAGE}", file=sys.stderr)
        if cmd == "notices":
            notices = NoticeStore(db_path)
            try:
                if len(args) == 3 and args[1] == "group":
                    notices.house_group = args[2]
                    print(f"全家通知发到：{notices.house_group}")
                elif len(args) == 3 and args[1] in ("on", "off"):
                    notices.set_house_notice(args[2], args[1] == "on")
                    print(f"全家通知「{NOTICE_LABELS_ZH[args[2]]}」已{'开启' if args[1] == 'on' else '关闭'}。")
                elif args[1:] == ["battery", "all"]:
                    notices.battery_entities = "all"
                    print("电量：看所有带电池的传感器（手机除外）。")
                elif len(args) == 4 and args[1] == "battery":
                    low, ok = float(args[2]), float(args[3])
                    if not 0 <= low < ok <= 100:
                        raise ValueError("要 0 ≤ 告诉的电量 < 换好的电量 ≤ 100。")
                    notices.battery_low_pct, notices.battery_ok_pct = low, ok
                    print(f"电量 {low:g}% 或更低就告诉，回到 {ok:g}% 才算换好。")
                elif len(args) == 3 and args[1] == "away":
                    notices.away_km = float(args[2])
                    print(f"全家离家超过 {notices.away_km:g} 公里才问。")
                elif len(args) == 3 and args[1] == "ha-down":
                    notices.ha_down_minutes = float(args[2])
                    print(f"Home Assistant 连不上 {notices.ha_down_minutes:g} 分钟就处理。")
                elif len(args) == 3 and args[1] == "appliances":
                    items = json.loads(Path(args[2]).read_text(encoding="utf-8-sig"))
                    if not isinstance(items, list):
                        raise ValueError("家电文件要是一个列表。")
                    notices.appliances = items
                    print(f"已设置 {len(notices.appliances)} 台家电。")
                elif len(args) == 3 and args[1] == "reactions" and args[2] in ("on", "off"):
                    notices.reactions_heard = args[2] == "on"
                    print(f"回应表情也算收到：{'开' if notices.reactions_heard else '关'}")
                elif len(args) == 4 and args[1] == "empty-room" and args[3] == "off":
                    notices.empty_rooms = [r for r in notices.empty_rooms if r["room"] != args[2]]
                    print(f"{args[2]}没人时不再提醒。")
                elif len(args) in (4, 5) and args[1] == "empty-room":
                    minutes = args[4] if len(args) == 5 else 20
                    notices.empty_rooms = [*notices.empty_rooms, {"room": args[2], "sensor": args[3], "minutes": minutes}]
                    print(f"{args[2]}没人 {float(minutes):g} 分钟还开着东西就提醒。")
                elif len(args) == 4 and args[1] == "drum":
                    notices.drum_clean = {"entity_id": args[2], "at": args[3]}
                    print(f"洗衣机计数到 {float(args[3]):g} 次就提醒清洗滚筒。")
                elif len(args) == 4 and args[1] == "filter":
                    hour, _, minute = args[3].partition(":")
                    notices.lint_filter_at = (int(args[2]) - 1, int(hour), int(minute))
                    print(f"每个星期 {args[2]} 的 {args[3]} 提醒清滤网。")
                elif len(args) == 5 and args[1] == "filter-runs":
                    notices.lint_filter_runs = {"entity_id": args[2], "state": args[3], "runs": args[4]}
                    print(f"每烘干 {int(args[4])} 次提醒清滤网。")
                elif len(args) == 3 and args[1] == "tomorrow":
                    hour, _, minute = args[2].partition(":")
                    notices.tomorrow_at = (int(hour), int(minute))
                    print(f"每天 {args[2]} 发明天的安排。")
                elif args[1:] == ["list"]:
                    _print_notices(notices)
                else:
                    print(f"notices 的用法不对。\n{_USAGE}", file=sys.stderr)
                    return 2
                return 0
            except (ValueError, OSError) as exc:
                print(f"设置失败：{exc}", file=sys.stderr)
                return 1
            finally:
                notices.close()

        if cmd == "cameras":
            cameras = CameraStore(db_path)
            try:
                sub = args[1] if len(args) > 1 else ""
                if sub == "add" and len(args) >= 4 and len(args) % 2 == 0:
                    options = dict(zip(args[4::2], args[5::2]))
                    owner = options.pop("--owner", "")
                    room = options.pop("--room", "")
                    if options:
                        print(f"不认识的参数：{'、'.join(options)}\n{_USAGE}", file=sys.stderr)
                        return 2
                    if owner and store.get_person(owner) is None:
                        print(f"添加失败：找不到成员 {owner}，请先添加成员。", file=sys.stderr)
                        return 1
                    try:
                        added = cameras.add(args[2], stream=args[3], room=room, owner_person_id=owner)
                    except ValueError as exc:
                        print(f"添加失败：{exc}", file=sys.stderr)
                        return 1
                    print(f"已设置摄像头：{added.name}（画面来源 {added.stream}）")
                    return 0
                if sub == "remove" and len(args) == 3:
                    if not cameras.remove(args[2]):
                        print(f"没有叫 {args[2]} 的摄像头。", file=sys.stderr)
                        return 1
                    print(f"已删除摄像头：{args[2]}")
                    return 0
                if sub == "list" and len(args) == 2:
                    for camera in cameras.list():
                        print(f"{camera.name}\t{camera.stream}\t{camera.room}\t{camera.owner_person_id or '全家'}")
                    return 0
                print(f"cameras 的用法不对。\n{_USAGE}", file=sys.stderr)
                return 2
            finally:
                cameras.close()

        if cmd == "feedback":
            if len(args) < 2:
                print(f"请指定 feedback 子命令（list）。\n{_USAGE}", file=sys.stderr)
                return 2
            sub = args[1]
            if sub == "list":
                if len(args) != 2:
                    print("参数太多。用法：feedback list", file=sys.stderr)
                    return 2
                fb_store = FeedbackStore(db_path)
                try:
                    rows = fb_store.list_feedback()
                finally:
                    fb_store.close()
                if not rows:
                    print("目前还没有收到任何反馈。")
                    return 0
                for r in rows:
                    chat_label = "群聊" if str(r.get("chat_type") or "") != "dm" else "私聊"
                    chat_id = str(r.get("chat_id") or "-")
                    print(
                        f"#{r['id']}\t{r['created_at_iso']}\t{r['speaker_name']}\t"
                        f"{chat_label}({chat_id})\t{r['message']}"
                    )
                return 0
            print(f"不认识的子命令：feedback {sub}\n{_USAGE}", file=sys.stderr)
            return 2

        print(f"不认识的命令：{cmd}\n{_USAGE}", file=sys.stderr)
        return 2
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
