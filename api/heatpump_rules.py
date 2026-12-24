"""
Price-controlled heat pump set point.

Idea: the house stores heat. When electricity is cheap the set point is raised a little (pre-heating), when it is
expensive it is lowered a little (coasting). The comfort temperature ("base") stays the reference.

How the offset is chosen (all prices known today + tomorrow once published):
  1. Every 15-minute slot gets a smoothed price: the average of that slot and the next (smoothing_slots - 1) slots.
  2. The current slot's smoothed price is ranked against all others: p = 0 (cheapest) ... 1 (most expensive).
  3. offset = (0.5 - p) * 2 * max_offset, rounded to `step` (cheap -> +, expensive -> -).
     Example with max_offset 1.0 and step 0.5:  p<12 %: +1.0 | <37 %: +0.5 | <62 %: 0 | <87 %: -0.5 | else -1.0
  4. If the whole day is nearly flat (spread < min_spread_ore) nothing is changed.
  set point = base + offset, clamped to the unit's min/max.

Protections (the MELCloud cloud is slow and rate limited):
  - at most one change per min_change_minutes (default 30)
  - if somebody changes the set point somewhere else (MELCloud app, remote), the rule backs off for
    manual_hold_minutes (default 120) and the dashboard offers "Resume" / "Use as comfort temperature"
  - only acts while the unit is in one of `modes` (default heat / auto / heat_cool)
  - pauses while the dashboard's global MANUAL mode is on
  - switching the rule OFF on the dashboard puts the set point back to the comfort temperature

The comfort temperature and on/off switch are stored in heatpump_state.json (project root), so they survive restarts
and can be changed from the dashboard. "base_temp" / "enabled" in config.json are only the initial values.

config.json -> automation.rules (put it AFTER the miner rule: the dashboard treats the first rule as the miner rule):

  {
    "type": "heatpump_price_rule",
    "climate_device": "stairs_hp",         // id of the melcloud_ha device
    "price_device": "electricity_price",
    "base_temp": 22.0,                     // optional, otherwise the current set point is adopted at first start
    "max_offset": 1.0,                     // or max_offset_up / max_offset_down
    "step": 0.5,
    "min_change_minutes": 30,
    "manual_hold_minutes": 120,
    "min_spread_ore": 20,
    "smoothing_slots": 4,
    "modes": ["heat", "auto", "heat_cool"],
    "check_seconds": 60
  }
"""

import asyncio
import json
import logging
import math
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

from api.automator import BaseRule

log = logging.getLogger("heatpump_rule")

GRACE_S = 180          # after our own command, don't mistake the (late) state update for a manual change


class HeatPumpPriceRule(BaseRule):
    name = "heatpump_price_rule"

    def __init__(self, registry, cfg: dict):
        super().__init__(registry, cfg)
        self.climate_id = cfg.get("climate_device", "heatpump")
        self.name = f"heatpump_{self.climate_id}"                 # key in /api/automation/status
        self.price_id = cfg.get("price_device", "electricity_price")
        self.max_up = float(cfg.get("max_offset_up", cfg.get("max_offset", 1.0)))
        self.max_down = float(cfg.get("max_offset_down", cfg.get("max_offset", 1.0)))
        self.step = float(cfg.get("step", 0.5))
        self.min_change_s = float(cfg.get("min_change_minutes", 30)) * 60
        self.hold_s = float(cfg.get("manual_hold_minutes", 120)) * 60
        self.min_spread = float(cfg.get("min_spread_ore", 20))
        self.smooth = max(1, int(cfg.get("smoothing_slots", 4)))
        self.modes = {str(m).lower() for m in cfg.get("modes", ["heat", "auto", "heat_cool"])}
        self.check_s = float(cfg.get("check_seconds", 60))
        self.tz_name = cfg.get("timezone", "Europe/Stockholm")
        self._path = Path(__file__).parent.parent / "heatpump_state.json"
        saved = self._load()
        self.enabled: bool = bool(saved.get("enabled", cfg.get("enabled", True)))
        self.base: Optional[float] = saved.get("base", cfg.get("base_temp"))
        self._last_set: Optional[float] = None
        self._last_set_ts = 0.0
        self._last_change_ts = 0.0
        self._hold_until = 0.0
        self._flat = True
        self._status = {"state": "starting", "reason": "not evaluated yet"}

    # ── persistence ──────────────────────────────────────────────────────────

    def _load(self) -> dict:
        try:
            return json.loads(self._path.read_text()).get(self.name, {})
        except Exception:
            return {}

    def _save(self):
        try:
            try:
                data = json.loads(self._path.read_text())
            except Exception:
                data = {}
            data[self.name] = {"enabled": self.enabled, "base": self.base}
            self._path.write_text(json.dumps(data, indent=2))
        except Exception as e:
            log.warning("could not save heat pump state: %s", e)

    # ── BaseRule API (this rule has its own loop) ────────────────────────────

    async def evaluate(self) -> Optional[bool]:
        return None

    async def apply(self, should_run: bool):
        pass

    def status(self) -> dict:
        return self._status

    def _tz(self):
        if ZoneInfo is not None:
            try:
                return ZoneInfo(self.tz_name)
            except Exception:
                pass
        return datetime.now().astimezone().tzinfo

    async def _loop(self):
        await asyncio.sleep(30)                    # let the devices finish their first poll
        while True:
            try:
                await self._check()
            except Exception as e:
                log.error("[%s] check failed: %s", self.name, e)
                self._status.update(state="error", reason=str(e))
            await asyncio.sleep(self.check_s)

    # ── planning ─────────────────────────────────────────────────────────────

    def _offset_for(self, p: float) -> float:
        x = (0.5 - p) * 2
        off = x * (self.max_up if x > 0 else self.max_down)
        return round(math.floor(off / self.step + 0.5) * self.step, 2) + 0.0

    def _plan(self, slots: list) -> list:
        """[(slot, p, offset)] for every slot (rank of the smoothed price among all known slots)."""
        n = len(slots)
        self._flat = True
        if n == 0:
            return []
        ores = [s["ore"] for s in slots]
        avg = [sum(ores[i:i + self.smooth]) / len(ores[i:i + self.smooth]) for i in range(n)]
        flat = self._flat = n < 8 or (max(avg) - min(avg)) < self.min_spread
        out = []
        for i in range(n):
            if flat:
                out.append((slots[i], 0.5, 0.0))
                continue
            less = sum(1 for x in avg if x < avg[i] - 1e-9)
            eq = sum(1 for x in avg if abs(x - avg[i]) <= 1e-9)
            p = (less + (eq - 1) / 2.0) / (n - 1)
            out.append((slots[i], p, self._offset_for(p)))
        return out

    def _quantize(self, t: float, hp: dict) -> float:
        step = hp.get("temp_step") or self.step
        t = round(round(t / step) * step, 2)
        lo, hi = hp.get("min_temp_c"), hp.get("max_temp_c")
        if lo is not None:
            t = max(t, lo)
        if hi is not None:
            t = min(t, hi)
        return t

    # ── main check ───────────────────────────────────────────────────────────

    async def _check(self, force: bool = False):
        dev = self.registry.get(self.climate_id)
        hp = dev.cached_snapshot() if dev else {}
        now = time.time()
        st = self._status
        st["ts"] = datetime.now(self._tz()).isoformat(timespec="seconds")
        st.update(enabled=self.enabled, base=self.base, max_up=self.max_up, max_down=self.max_down, step=self.step,
                  min_change_minutes=self.min_change_s / 60, hold_until=None)
        if not dev:
            st.update(state="error", reason=f"device '{self.climate_id}' not found")
            return
        if not hp.get("online") or not hp.get("available"):
            st.update(state="offline", reason="heat pump unreachable / unavailable in Home Assistant")
            return
        target, mode = hp.get("target_temp_c"), str(hp.get("hvac_mode") or "").lower()
        if self.base is None and target is not None:
            self.base = target
            self._save()
            st["base"] = self.base

        # price plan (also shown while the rule is off)
        price = self.registry.get(self.price_id)
        slots = price.get_slots() if price and hasattr(price, "get_slots") else []
        tz = self._tz()
        local_now = datetime.now(tz)
        midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        window = [s for s in slots if s["start"] >= midnight]
        plan = self._plan(window)
        cur = next(((s, p, o) for s, p, o in plan if s["start"] <= local_now < s["end"]), None)
        st["plan"] = [{"s": int(s["start"].timestamp()), "o": o} for s, _, o in plan]
        st["price_now"] = cur[0]["ore"] if cur else None
        st["rank_pct"] = round(cur[1] * 100) if cur else None
        st["offset"] = cur[2] if cur else None
        st["target_now"], st["current_temp"] = target, hp.get("current_temp_c")

        if not self.enabled:
            if force and self.base is not None and target is not None and abs(target - self.base) >= 0.25:
                await self._set(dev, self._quantize(self.base, hp), now)
            st.update(state="off", reason="price control is switched off", offset=0.0)
            return
        if getattr(self, "_manual", False):
            st.update(state="paused", reason="dashboard is in MANUAL mode — automation paused")
            return
        if mode not in self.modes:
            st.update(state="idle", reason=f"unit mode is '{mode or 'off'}' — only acts in {sorted(self.modes)}")
            return

        # somebody changed the set point elsewhere (MELCloud app / remote)?
        if (self._last_set is not None and target is not None and now - self._last_set_ts > GRACE_S
                and abs(target - self._last_set) >= 0.25):
            self._hold_until = now + self.hold_s
            self._last_set = None
            log.info("[%s] set point changed outside HomeControl (%.1f) — holding for %d min",
                     self.name, target, self.hold_s / 60)
        if self._hold_until > now:
            until = datetime.fromtimestamp(self._hold_until, tz)
            st.update(state="hold", hold_until=until.isoformat(timespec="minutes"),
                      reason=f"set point was changed manually ({target} °C) — price control resumes at {until:%H:%M}")
            return

        if cur is None or self.base is None:
            st.update(state="no data", reason="no price slot for the current time yet" if cur is None else "no comfort temperature")
            return
        _, p, off = cur
        label = "cheap" if p < 0.375 else "expensive" if p > 0.625 else "average"
        if self._flat:
            label = "flat (no big price differences today)"
        desired = self._quantize(self.base + off, hp)
        why = f"price {cur[0]['ore']:.0f} öre is {label} (cheaper than {100 - round(p * 100)} % of slots) → {(f"{off:+g} °C" if off else "no offset")}"
        if target is not None and abs(desired - target) < 0.25:
            self._last_set = target
            st.update(state="active", reason=why + f" — set point already {target:g} °C", target_wanted=desired)
            return
        if not force and now - self._last_change_ts < self.min_change_s:
            wait = int((self.min_change_s - (now - self._last_change_ts)) / 60) + 1
            st.update(state="waiting", reason=why + f" — next change allowed in ~{wait} min", target_wanted=desired)
            return
        await self._set(dev, desired, now)
        st.update(state="active", reason=why + f" — set point {target if target is not None else '?'} → {desired:g} °C",
                  target_wanted=desired)

    async def _set(self, dev, value: float, now: float):
        log.info("[%s] set point → %.1f °C", self.name, value)
        await dev.command("set_temperature", {"temperature": value})
        self._last_set, self._last_set_ts, self._last_change_ts = value, now, now

    # ── dashboard control ────────────────────────────────────────────────────

    async def control(self, p: dict) -> dict:
        force = False
        if "base" in p:
            b = float(p["base"])
            if not 5 <= b <= 35:
                raise ValueError("comfort temperature must be between 5 and 35 °C")
            self.base, force = round(b, 1), True
            self._hold_until = 0.0
        if p.get("adopt"):
            t = self._status.get("target_now")
            if t is None:
                raise ValueError("no set point to adopt")
            self.base, self._hold_until, self._last_set, force = t, 0.0, t, True
        if p.get("resume"):
            self._hold_until, force = 0.0, True
        if "enabled" in p:
            new = bool(p["enabled"])
            if new != self.enabled:
                self.enabled, self._hold_until, self._last_set = new, 0.0, None
                force = True                   # off: restore the comfort temperature; on: apply the plan now
        self._save()
        await self._check(force=force)
        return self._status
