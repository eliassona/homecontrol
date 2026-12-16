"""
Swedish electricity spot price plugin — SE1/SE2/SE3/SE4.

Data source: elprisetjustnu.se (free, no API key, no rate limit stated)
Since 1 Oct 2025 Sweden uses 15-minute resolution: 96 prices/day.

The plugin:
  - Fetches today's full price schedule once, caches it in memory
  - Fetches tomorrow's prices once published (usually ~13:00 local time)
  - Derives the current 15-min price from the cached schedule
  - Exposes cheapest/most expensive periods and get_slots() for automation rules

Timezone: all "local" times use Europe/Stockholm (handles CET/CEST correctly).
Install `tzdata` (pip install tzdata) if zoneinfo can't find the zone.
"""

import asyncio
import json
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

from devices.registry import BaseDevice


def _local_tz():
    if ZoneInfo is not None:
        try:
            return ZoneInfo("Europe/Stockholm")
        except Exception:
            pass
    return timezone(timedelta(hours=1))   # last-resort fallback (CET)


LOCAL_TZ = _local_tz()


def _sweden_now() -> datetime:
    return datetime.now(timezone.utc).astimezone(LOCAL_TZ)


def _fetch_json(url: str) -> Optional[list]:
    """Synchronous fetch — run in a thread executor to avoid blocking the event loop."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "HomeControl/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None


class ElectricityPrice(BaseDevice):
    """
    snapshot() returns:
      price_now_sek / price_now_ore, period_start, period_end,
      today_min_ore, today_max_ore, today_avg_ore,
      cheapest_periods, schedule_hourly (today, local HH:MM labels),
      tomorrow_available, schedule_tomorrow (+ tomorrow_min/avg/max_ore, tomorrow_cheapest_hour),
      known_hours_ahead, price_area, source

    get_slots() returns today's + tomorrow's slots as
      [{"start": aware datetime, "end": aware datetime, "ore": float}, ...]
    """

    device_type = "electricity_price"
    poll_interval = 60

    def __init__(self, price_area: str = "SE3", poll_interval: int = 60):
        super().__init__()
        self.price_area = price_area.upper()
        self.poll_interval = poll_interval
        self._schedule: list = []
        self._schedule_date: Optional[str] = None
        self._tomorrow: list = []
        self._tomorrow_date: Optional[str] = None
        self._tomorrow_last_try: float = float("-inf")      # never tried yet (monotonic() can be small after boot)
        self._fetch_lock = asyncio.Lock()

    # ── Internal ──────────────────────────────────────────────────────────

    def _api_url(self, dt: datetime) -> str:
        return (
            f"https://www.elprisetjustnu.se/api/v1/prices"
            f"/{dt.year}/{dt.strftime('%m-%d')}_{self.price_area}.json"
        )

    async def _ensure_schedule(self, today: datetime):
        date_str = today.strftime("%Y-%m-%d")
        if self._schedule_date == date_str and self._schedule:
            return

        async with self._fetch_lock:
            if self._schedule_date == date_str and self._schedule:
                return

            # Midnight rollover: yesterday's "tomorrow" is today's schedule
            if self._tomorrow_date == date_str and self._tomorrow:
                self._schedule, self._schedule_date = self._tomorrow, date_str
                self._tomorrow, self._tomorrow_date = [], None
                return

            loop = asyncio.get_event_loop()
            data = await loop.run_in_executor(None, _fetch_json, self._api_url(today))
            if data:
                self._schedule = data
                self._schedule_date = date_str

    async def _ensure_tomorrow(self, now: datetime):
        """Tomorrow's prices are published around 13:00 local time."""
        if now.hour < 13:
            return
        tomorrow = now + timedelta(days=1)
        t_str = tomorrow.strftime("%Y-%m-%d")
        if self._tomorrow_date == t_str and self._tomorrow:
            return
        if time.monotonic() - self._tomorrow_last_try < 600:   # retry every 10 min
            return
        self._tomorrow_last_try = time.monotonic()
        loop = asyncio.get_event_loop()
        data = await loop.run_in_executor(None, _fetch_json, self._api_url(tomorrow))
        if data:
            self._tomorrow = data
            self._tomorrow_date = t_str

    def _current_slot(self, now: datetime) -> Optional[dict]:
        for slot in self._schedule:
            try:
                start = datetime.fromisoformat(slot["time_start"])
                end   = datetime.fromisoformat(slot["time_end"])
                if start <= now < end:
                    return slot
            except (KeyError, ValueError):
                continue
        return None

    def _sek_per_kwh(self, slot: dict) -> float:
        return round(slot.get("SEK_per_kWh", 0), 4)

    def get_slots(self) -> list:
        """All known 15-min slots (today + tomorrow if published), time-ordered."""
        out = []
        for s in list(self._schedule) + list(self._tomorrow):
            try:
                out.append({
                    "start": datetime.fromisoformat(s["time_start"]),
                    "end":   datetime.fromisoformat(s["time_end"]),
                    "ore":   round(s.get("SEK_per_kWh", 0) * 100, 2),
                })
            except (KeyError, ValueError):
                continue
        out.sort(key=lambda x: x["start"])
        return out

    # ── BaseDevice ────────────────────────────────────────────────────────

    async def snapshot(self) -> dict:
        now = _sweden_now()
        await self._ensure_schedule(now)
        try:
            await self._ensure_tomorrow(now)
        except Exception:
            pass

        if not self._schedule:
            raise ConnectionError("Could not fetch price schedule from elprisetjustnu.se")

        slot = self._current_slot(now)
        if not slot:
            raise ValueError(f"No price slot found for current time {now.isoformat()}")

        price_sek = self._sek_per_kwh(slot)
        price_ore = round(price_sek * 100, 2)

        all_ore = [s.get("SEK_per_kWh", 0) * 100 for s in self._schedule]
        today_min = round(min(all_ore), 2)
        today_max = round(max(all_ore), 2)
        today_avg = round(sum(all_ore) / len(all_ore), 2)

        sorted_slots = sorted(self._schedule, key=lambda s: s.get("SEK_per_kWh", 0))
        cheapest = [
            {"start": s["time_start"], "ore": round(s.get("SEK_per_kWh", 0) * 100, 2)}
            for s in sorted_slots[:8]
        ]

        def label(raw: list) -> list:
            out = []
            for s_ in raw:
                try:
                    local = datetime.fromisoformat(s_["time_start"]).astimezone(LOCAL_TZ)
                    out.append({
                        "time":      local.strftime("%H:%M"),
                        "ore":       round(s_.get("SEK_per_kWh", 0) * 100, 2),
                        "full_hour": local.minute == 0,
                    })
                except Exception:
                    continue
            return out

        schedule_15min = label(self._schedule)

        # Tomorrow (published ~13:00): same format, plus statistics and the cheapest hour
        schedule_tomorrow = label(self._tomorrow)
        tomorrow = {"tomorrow_date": self._tomorrow_date if schedule_tomorrow else None}
        if schedule_tomorrow:
            t_ore = [x["ore"] for x in schedule_tomorrow]
            tomorrow.update({
                "tomorrow_min_ore": round(min(t_ore), 2),
                "tomorrow_max_ore": round(max(t_ore), 2),
                "tomorrow_avg_ore": round(sum(t_ore) / len(t_ore), 2),
            })
            if len(t_ore) >= 4:                       # cheapest 1-hour window (4 consecutive slots)
                best_i = min(range(len(t_ore) - 3), key=lambda i: sum(t_ore[i:i + 4]))
                tomorrow["tomorrow_cheapest_hour"] = {
                    "start": schedule_tomorrow[best_i]["time"],
                    "end": (datetime.strptime(schedule_tomorrow[best_i]["time"], "%H:%M") + timedelta(hours=1)).strftime("%H:%M"),
                    "avg_ore": round(sum(t_ore[best_i:best_i + 4]) / 4, 2),
                }
        slots = self.get_slots()
        hours_ahead = round((slots[-1]["end"] - now).total_seconds() / 3600, 1) if slots else None

        return {
            "price_now_sek":      price_sek,
            "price_now_ore":      price_ore,
            "period_start":       slot["time_start"],
            "period_end":         slot["time_end"],
            "today_min_ore":      today_min,
            "today_max_ore":      today_max,
            "today_avg_ore":      today_avg,
            "cheapest_periods":   cheapest,
            "schedule_hourly":    schedule_15min,
            "schedule_tomorrow":  schedule_tomorrow,
            "known_hours_ahead":  hours_ahead,
            "tomorrow_available": bool(self._tomorrow),
            **tomorrow,
            "price_area":         self.price_area,
            "source":             "elprisetjustnu.se",
        }
