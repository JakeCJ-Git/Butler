"""Weather and forecast from Home Assistant's weather entity.

Home Assistant returns forecast timestamps in UTC via `weather.get_forecasts?return_response`:
https://www.home-assistant.io/integrations/weather/
https://developers.home-assistant.io/docs/api/rest/
All times shown to the user or matched against a day/part-of-day are in Asia/Kuala_Lumpur.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .ha_client import HAClient, HAError, HANotFoundError

logger = logging.getLogger(__name__)

TIMEZONE = "Asia/Kuala_Lumpur"
TZ_KL = ZoneInfo(TIMEZONE)

_FEATURE_DAILY = 1
_FEATURE_HOURLY = 2
_UNAVAILABLE = frozenset({"", "unknown", "unavailable"})

_CONDITIONS: dict[str, str] = {
    "clear-night": "晴",
    "cloudy": "阴",
    "exceptional": "极端天气",
    "fog": "有雾",
    "hail": "冰雹",
    "lightning": "打雷",
    "lightning-rainy": "雷阵雨",
    "partlycloudy": "多云",
    "pouring": "大雨",
    "rainy": "有雨",
    "snowy": "下雪",
    "snowy-rainy": "雨夹雪",
    "sunny": "晴",
    "windy": "大风",
    "windy-variant": "多云有风",
}


def _fail(error: str) -> dict[str, Any]:
    """Return a customer-safe failure without ASCII Latin letters so LiveBackend keeps it intact."""
    return {"ok": False, "status": "failed", "error": error}


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clean(value: float) -> str:
    rounded = round(value, 1)
    return str(int(rounded)) if rounded.is_integer() else f"{rounded:g}"


def _day_label(day: date, today: date) -> str:
    near = {0: "，今天", 1: "，明天", 2: "，后天"}.get((day - today).days, "")
    year = f"{day.year}年" if day.year != today.year else ""
    return f"{year}{day.month}月{day.day}日（周{'一二三四五六日'[day.weekday()]}{near}）"


def _parse_dt(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ_KL)


def _condition_text(items: list[dict[str, Any]]) -> str:
    seen: list[str] = []
    for item in items:
        raw = str(item.get("condition") or "").strip().lower()
        if not raw or raw in _UNAVAILABLE:
            continue
        label = _CONDITIONS.get(raw, raw)
        if label not in seen:
            seen.append(label)
    return "、".join(seen)


def _summarize(items: list[dict[str, Any]], *, sum_precip: bool) -> str:
    parts: list[str] = []
    cond = _condition_text(items)
    if cond:
        parts.append(cond)

    temps: list[float] = []
    for item in items:
        for key in ("templow", "temperature"):
            if (val := _num(item.get(key))) is not None:
                temps.append(val)
    if temps:
        lo, hi = min(temps), max(temps)
        parts.append(f"{_clean(lo)}°C" if _clean(lo) == _clean(hi) else f"{_clean(lo)}到{_clean(hi)}°C")

    probs = [p for item in items if (p := _num(item.get("precipitation_probability"))) is not None and p > 0]
    if probs:
        top = max(probs)
        word = "降雨概率" if len(items) == 1 else "降雨概率最高"
        parts.append(f"{word}{int(round(top))}%")

    precips = [p for item in items if (p := _num(item.get("precipitation"))) is not None and p > 0]
    if precips:
        amount = sum(precips) if sum_precip else max(precips)
        parts.append(f"雨量约{_clean(amount)}毫米")

    return "，".join(parts)


class WeatherService:
    """Reads current conditions and forecasts from Home Assistant's weather entity."""

    def __init__(
        self,
        *,
        ha_client: HAClient,
        entity_id: str = "",
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.ha_client = ha_client
        self._entity_id = str(entity_id or "").strip()
        self._now_fn = now_fn or (lambda: datetime.now(TZ_KL))

    def _now_kl(self) -> datetime:
        now = self._now_fn()
        return now.replace(tzinfo=TZ_KL) if now.tzinfo is None else now.astimezone(TZ_KL)

    def _current_state(self) -> tuple[str, dict[str, Any]] | dict[str, Any]:
        if self._entity_id:
            try:
                return self._entity_id, self.ha_client.get_state(self._entity_id)
            except HANotFoundError:
                self._entity_id = ""
            except HAError as exc:
                logger.warning("Home Assistant did not return weather state: %s", exc)
                return _fail("现在连不上天气预报，查不到天气。")
        try:
            states = self.ha_client.get_states()
        except HAError as exc:
            logger.warning("Home Assistant did not list states for weather: %s", exc)
            return _fail("现在连不上天气预报，查不到天气。")
        weather_states = [s for s in states if str(s.get("entity_id") or "").startswith("weather.")]
        if not weather_states:
            return _fail("家里还没有接上可用的天气来源，查不到天气。")
        chosen = next(
            (s for s in weather_states if str(s.get("state") or "").strip().lower() not in _UNAVAILABLE),
            weather_states[0],
        )
        self._entity_id = str(chosen["entity_id"])
        return self._entity_id, chosen

    def _get_forecasts(self, entity_id: str, forecast_type: str) -> list[dict[str, Any]] | None:
        resp = self.ha_client.call_service(
            "weather",
            "get_forecasts",
            {"entity_id": entity_id, "type": forecast_type},
            return_response=True,
        )
        if not isinstance(resp, dict):
            return None
        svc_resp = resp.get("service_response")
        if not isinstance(svc_resp, dict):
            return None
        entry = svc_resp.get(entity_id)
        if not isinstance(entry, dict):
            return None
        raw = entry.get("forecast")
        if not isinstance(raw, list):
            return None
        return [item for item in raw if isinstance(item, dict)]

    def _dated_entries(self, forecast: list[dict[str, Any]]) -> list[tuple[datetime, dict[str, Any]]]:
        pairs = [(dt, item) for item in forecast if (dt := _parse_dt(item.get("datetime"))) is not None]
        pairs.sort(key=lambda pair: pair[0])
        return pairs

    def today_facts(self) -> dict[str, Any] | None:
        """The rest of today in numbers: sky, low, high, rain_mm, rain_from. None when it cannot be read."""
        state = self._current_state()
        if isinstance(state, dict):
            return None
        entity_id, current = state
        now = self._now_kl()
        attrs = current.get("attributes") or {}
        features = int(attrs.get("supported_features") or 0)
        slots: list[tuple[datetime, dict[str, Any]]] = []
        try:
            if features & _FEATURE_HOURLY:
                hour = now.replace(minute=0, second=0, microsecond=0)
                hourly = self._dated_entries(self._get_forecasts(entity_id, "hourly") or [])
                slots = [(at, item) for at, item in hourly if hour <= at and at.date() == now.date()]
            by_hour = bool(slots)
            if not slots and features & _FEATURE_DAILY:
                daily = self._dated_entries(self._get_forecasts(entity_id, "daily") or [])
                slots = [(at, item) for at, item in daily if at.date() == now.date()][:1]
        except HAError as exc:
            logger.warning("Home Assistant did not give today's forecast: %s", exc)
            return None
        items = [item for _, item in slots] or [{"condition": current.get("state"), "temperature": attrs.get("temperature")}]
        degrees = [v for item in items for key in ("templow", "temperature") if (v := _num(item.get(key))) is not None]
        rain = [v for item in items if (v := _num(item.get("precipitation"))) is not None]
        wet = [at for at, item in slots if (_num(item.get("precipitation")) or 0) > 0]
        return {
            "sky": _condition_text(items),
            "low": min(degrees, default=None),
            "high": max(degrees, default=None),
            "rain_mm": sum(rain) if rain else None,
            "rain_from": wet[0] if by_hour and wet and wet[0] > now else None,
        }

    def handle(self, args: dict[str, Any]) -> dict[str, Any]:
        now = self._now_kl()
        today = now.date()
        state_or_err = self._current_state()
        if isinstance(state_or_err, dict) and state_or_err.get("ok") is False:
            return state_or_err
        entity_id, state = state_or_err  # type: ignore[misc]
        raw_state = str(state.get("state") or "").strip().lower()
        attrs = state.get("attributes") if isinstance(state.get("attributes"), dict) else {}
        if raw_state in _UNAVAILABLE:
            return _fail("天气来源目前不可用，查不到天气。")

        features = int(attrs.get("supported_features") or 0)
        supports_daily = bool(features & _FEATURE_DAILY)
        supports_hourly = bool(features & _FEATURE_HOURLY)

        whole_days = bool(args.get("whole_days"))
        start = _parse_dt(args.get("start"))
        end = _parse_dt(args.get("end"))
        if start is None or end is None:
            start = now
            end = datetime.combine(today + timedelta(days=1), time(), tzinfo=TZ_KL)
            whole_days = False
        if end <= now:
            return _fail("那段时间已经过去了，查不到过去的天气预报。")

        includes_now = start <= now < end
        now_summary = ""
        if includes_now and raw_state not in _UNAVAILABLE:
            now_item = {"condition": raw_state, "temperature": attrs.get("temperature")}
            now_summary = _summarize([now_item], sum_precip=False)

        now_floor = now.replace(minute=0, second=0, microsecond=0)
        hourly_err = False
        daily_err = False

        def fetch(kind: str) -> list[tuple[datetime, dict[str, Any]]] | None:
            nonlocal hourly_err, daily_err
            try:
                raw = self._get_forecasts(entity_id, kind)
            except HAError as exc:
                logger.warning("weather.get_forecasts (%s) failed: %s", kind, exc)
                if kind == "hourly":
                    hourly_err = True
                else:
                    daily_err = True
                return None
            return self._dated_entries(raw) if raw else []

        # Whole future days: prefer daily forecast, fall back to hourly if daily is missing/unsupported.
        first_day = start.date()
        last_day = (end - timedelta(seconds=1)).date()
        if whole_days and last_day > today:
            daily = fetch("daily") if supports_daily else None
            if daily:
                by_day: dict[date, dict[str, Any]] = {}
                for dt, item in daily:
                    by_day.setdefault(dt.date(), item)
                max_day = max(by_day)
                wanted_start = max(first_day, today)
                if wanted_start > max_day:
                    return _fail(f"天气预报只到{_day_label(max_day, today)}，查不到那天的天气。")
                covered: list[tuple[date, dict[str, Any]]] = []
                cur = wanted_start
                while cur <= last_day:
                    if cur in by_day:
                        covered.append((cur, by_day[cur]))
                    cur += timedelta(days=1)
                if covered:
                    out: dict[str, Any] = {
                        "ok": True,
                        "period": (
                            _day_label(first_day, today)
                            if first_day == last_day
                            else f"{_day_label(first_day, today)} 到 {_day_label(last_day, today)}"
                        ),
                    }
                    if len(covered) == 1 and first_day == last_day:
                        out["weather"] = _summarize([covered[0][1]], sum_precip=True)
                    else:
                        out["days"] = [f"{_day_label(d, today)}：{_summarize([item], sum_precip=True)}" for d, item in covered]
                    if last_day > max_day:
                        out["note"] = f"天气预报只到{_day_label(max_day, today)}，后面的天数还没有预报。"
                    return out
                return _fail("天气预报里没有找到那几天的记录，查不到天气。")
            if first_day == last_day and supports_hourly:
                hourly = fetch("hourly")
                if hourly:
                    slots = [item for dt, item in hourly if start <= dt < end]
                    if slots:
                        return {"ok": True, "period": _day_label(first_day, today), "weather": _summarize(slots, sum_precip=True)}
                    max_h = max(dt for dt, _ in hourly).date()
                    if first_day > max_h:
                        return _fail(f"天气预报只到{_day_label(max_h, today)}，查不到那天的天气。")
            if daily_err or hourly_err:
                return _fail("现在连不上天气预报，查不到天气。")
            return _fail("天气预报现在没有数据，查不到天气。")

        # Now + rest of today, or a specific part of a day.
        hourly = fetch("hourly") if supports_hourly else None
        if hourly:
            lo = now_floor if includes_now else start
            slots = [item for dt, item in hourly if lo <= dt < end]
            if slots:
                period = self._period_label(start, end, today, whole_days, includes_now)
                out = {"ok": True, "period": period, "weather": _summarize(slots, sum_precip=True)}
                if now_summary:
                    out["now"] = now_summary
                return out
            max_hourly_dt = max(dt for dt, _ in hourly)
            if end > max_hourly_dt and supports_daily:
                daily = fetch("daily")
                if daily:
                    by_day = {dt.date(): item for dt, item in daily}
                    max_day = max(by_day)
                    if first_day > max_day:
                        return _fail(f"天气预报只到{_day_label(max_day, today)}，查不到那天的天气。")
                    if first_day in by_day:
                        return {
                            "ok": True,
                            "period": _day_label(first_day, today),
                            "weather": _summarize([by_day[first_day]], sum_precip=True),
                            "note": "还没有那么远的分时段预报，以上是全天预报。",
                        }

        if supports_daily:
            daily = fetch("daily")
            if daily:
                by_day = {dt.date(): item for dt, item in daily}
                max_day = max(by_day)
                if first_day > max_day:
                    return _fail(f"天气预报只到{_day_label(max_day, today)}，查不到那天的天气。")
                if first_day in by_day:
                    out = {
                        "ok": True,
                        "period": _day_label(first_day, today),
                        "weather": _summarize([by_day[first_day]], sum_precip=True),
                    }
                    if now_summary:
                        out["now"] = now_summary
                    if not whole_days and not includes_now:
                        out["note"] = "没有分时段预报，以上是全天预报。"
                    return out

        if now_summary and includes_now and not hourly_err and not daily_err:
            return {"ok": True, "period": "现在", "now": now_summary, "note": "目前没有后续时段预报。"}
        if hourly_err or daily_err:
            return _fail("现在连不上天气预报，查不到天气。")
        return _fail("天气预报现在没有数据，查不到天气。")

    @staticmethod
    def _period_label(start: datetime, end: datetime, today: date, whole_days: bool, includes_now: bool) -> str:
        if whole_days or includes_now and end.date() == today + timedelta(days=1) and end.time() == time():
            return f"{_day_label(today, today)}现在到晚上12点" if includes_now else _day_label(start.date(), today)
        last_dt = end - timedelta(seconds=1)
        part = f"{start:%H:%M}到{end:%H:%M}" if end.date() == start.date() else f"{start:%H:%M}到24:00"
        return f"{_day_label(start.date(), today)}{part}" if last_dt.date() == start.date() else f"{_day_label(start.date(), today)} 到 {_day_label(last_dt.date(), today)}"


def register_weather_tool(backend: Any, service: WeatherService) -> None:
    backend.register("weather_ask", service.handle, mutates=False)
