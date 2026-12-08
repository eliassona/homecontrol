"""
Smart Tesla charging rule — wake-aware, uses the Tesla Wall Connector.

STATE comes from the Wall Connector (local, live, never wakes the car):
  plugged in  <- vehicle_connected
  charging    <- contactor closed + current flowing
The car (via Home Assistant) is only used for battery % / charge limit, which
Home Assistant polls WITHOUT waking the car (values stay "last known" while asleep).

The Gen3 Wall Connector has no local start/stop API, so start/stop commands go
to the car through Home Assistant. To keep wake-ups to a minimum:
  - STOP is only sent while the Wall Connector shows charging (car is awake anyway)
  - START is only sent at the beginning of a planned block, and plan_mode
    "contiguous" (default) picks ONE cheapest block -> normally one wake per night
  - a start that doesn't result in charging is retried with exponential back-off
  - no command is ever sent if the Wall Connector already shows the desired state

Planning: needed kWh -> needed 15-min slots -> cheapest block before ready_by.

Safety nets:
  battery < min_battery_pct           -> charge regardless of price
  not enough slots before deadline    -> charge now
  price < always_charge_below_ore     -> charge now
  price > max_price_ore (if set)      -> don't charge (except forced cases)

Config (config.json -> automation.rules[]):
  type                       "tesla_smart_charge_rule"
  car_device                 "tesla_car"
  wall_connector_device      "tesla_charger"   (id of your tesla_wall_connector device)
  price_device               "electricity_price"
  ready_by                   "07:00"
  plan_mode                  "contiguous" | "cheapest"
  battery_kwh                75
  charge_power_kw            11     (used until the Wall Connector reports real power)
  charging_efficiency        0.90   fallback only: used until enough sessions have been recorded
  learn_energy_per_pct       true   learn real wall-kWh per battery-% from recent sessions (cold weather!)
  min_battery_pct            20
  target_pct                 null
  always_charge_below_ore    null
  max_price_ore              null
  stickiness_ore             3      keep an already running block if within this of best
  min_switch_minutes         15
  start_cooldown_minutes     5      back-off between start retries (doubles each failure)
  max_start_backoff_minutes  15     upper limit for that back-off, whatever the base is
  limit_tolerance_pct        1      treat battery within this of the target as "done"
                                    (the car stops a percent or so short of its limit)
  fallback_price_hys_ore     20
  timezone                   "Europe/Stockholm"
  interval_seconds           300
"""

import logging
import math
import time
from datetime import datetime, timedelta
from typing import Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

from api.automator import BaseRule

log = logging.getLogger("tesla_smart_charge")

# Set by main.py to ChargeRecorder.learned_kwh_per_pct (returns (kwh_per_pct, n_sessions) or None)
KWH_PER_PCT_PROVIDER = None


class TeslaSmartChargeRule(BaseRule):
    name = "tesla_smart_charge_rule"

    def __init__(self, registry, cfg: dict):
        super().__init__(registry, cfg)
        self.car_id      = cfg.get("car_device", "tesla_car")
        self.wc_id       = cfg.get("wall_connector_device", "tesla_charger")
        self.price_id    = cfg.get("price_device", "electricity_price")
        ready = str(cfg.get("ready_by", "07:00"))
        h, _, m = ready.partition(":")
        self.ready_h, self.ready_m = int(h), int(m or 0)
        self.plan_mode   = cfg.get("plan_mode", "contiguous")
        self.battery_kwh = float(cfg.get("battery_kwh", 75))
        self.power_kw    = float(cfg.get("charge_power_kw", 11))
        self.efficiency  = float(cfg.get("charging_efficiency", 0.90))
        self.min_battery = float(cfg.get("min_battery_pct", 20))
        self.target_pct  = cfg.get("target_pct")
        self.always_below = cfg.get("always_charge_below_ore")
        self.max_price    = cfg.get("max_price_ore")
        self.stickiness   = float(cfg.get("stickiness_ore", 3))
        self.min_switch_s = int(float(cfg.get("min_switch_minutes", 15)) * 60)
        self.start_cooldown_s = int(float(cfg.get("start_cooldown_minutes", 5)) * 60)
        self.max_backoff_s    = int(float(cfg.get("max_start_backoff_minutes", 15)) * 60)
        self.fallback_hys = float(cfg.get("fallback_price_hys_ore", 20))
        self.limit_tol    = float(cfg.get("limit_tolerance_pct", 1))
        self.learn        = bool(cfg.get("learn_energy_per_pct", True))
        self._kpp = None
        self._kpp_ts = 0.0
        self.tz_name      = cfg.get("timezone", "Europe/Stockholm")
        self.interval_seconds = int(cfg.get("interval_seconds", 300))
        self._last_switch_ts = 0.0
        self._last_start_ts  = 0.0
        self._start_fails    = 0
        self._last_error: Optional[str] = None
        # set when the car answers a start with 'complete' (it thinks it is at its charge limit)
        self._complete_battery: Optional[float] = None
        self._complete_limit: Optional[float] = None
        self._status = {"decision": None, "reason": "not evaluated yet"}

    # ── helpers ──────────────────────────────────────────────────────────────

    def _tz(self):
        if ZoneInfo is not None:
            try:
                return ZoneInfo(self.tz_name)
            except Exception:
                pass
        return datetime.now().astimezone().tzinfo

    def status(self) -> dict:
        return self._status

    def _kwh_per_pct(self):
        """Wall kWh needed per 1 % battery: learned from recent sessions, else configured."""
        fallback = self.battery_kwh / 100.0 / self.efficiency
        if not self.learn or KWH_PER_PCT_PROVIDER is None:
            return fallback, "configured"
        if time.time() - self._kpp_ts > 600:               # refresh every 10 min
            try:
                self._kpp = KWH_PER_PCT_PROVIDER()
            except Exception as e:
                log.warning(f"[{self.name}] could not learn energy per %: {e}")
                self._kpp = None
            self._kpp_ts = time.time()
        if self._kpp:
            return self._kpp[0], f"learned from {self._kpp[1]} recent session(s)"
        return fallback, "configured (no usable sessions recorded yet)"

    @staticmethod
    def _ranges(slots: list, tz) -> list:
        out, run = [], None
        for s in sorted(slots, key=lambda x: x["start"]):
            if run and run["end"] == s["start"]:
                run["end"] = s["end"]
            else:
                if run:
                    out.append(run)
                run = {"start": s["start"], "end": s["end"]}
        if run:
            out.append(run)
        return [
            f'{r["start"].astimezone(tz):%a %H:%M}–{r["end"].astimezone(tz):%H:%M}'
            for r in out
        ]

    def _read_state(self) -> dict:
        """Plugged-in / charging from the Wall Connector (preferred), else from the car."""
        car = self.registry.get(self.car_id)
        cs = car.cached_snapshot() if car else {}
        wc = self.registry.get(self.wc_id) if self.wc_id else None
        ws = wc.cached_snapshot() if wc else {}

        if wc and ws.get("online") and "vehicle_connected" in ws:
            amps = sum((ws.get(k) or 0) for k in ("current_a_a", "current_b_a", "current_c_a"))
            charging = bool(ws.get("charging")) or (bool(ws.get("contactor_closed")) and amps >= 1.0)
            return {
                "source": "wall_connector",
                "plugged_in": bool(ws.get("vehicle_connected")),
                "charging": charging,
                "power_kw": ((ws.get("power_w") or 0) / 1000.0) if charging else 0.0,
                "car": cs, "car_online": bool(cs.get("online")),
            }
        return {
            "source": "car",
            "plugged_in": bool(cs.get("plugged_in")),
            "charging": bool(cs.get("charging")),
            "power_kw": float(cs.get("charge_rate_kw") or 0),
            "car": cs, "car_online": bool(cs.get("online")),
        }

    # ── planning ─────────────────────────────────────────────────────────────

    def _choose(self, window: list, needed: int, now, charging: bool) -> list:
        """Return the list of slots to charge in."""
        cheapest = sorted(window, key=lambda s: (s["ore"], s["start"]))[:needed]
        if self.plan_mode != "contiguous":
            return cheapest

        # all windows of `needed` back-to-back slots
        cands = []
        for i in range(0, len(window) - needed + 1):
            blk = window[i:i + needed]
            if all(blk[j]["end"] == blk[j + 1]["start"] for j in range(needed - 1)):
                cands.append(blk)
        if not cands:
            return cheapest

        best = min(cands, key=lambda b: (sum(s["ore"] for s in b), b[0]["start"]))
        if charging:  # prefer to keep the running block (avoids stop + new wake)
            cont = next((b for b in cands if b[0]["start"] <= now < b[0]["end"]), None)
            if cont:
                diff = (sum(s["ore"] for s in cont) - sum(s["ore"] for s in best)) / needed
                if diff <= self.stickiness:
                    return cont
        return best

    # ── decision ─────────────────────────────────────────────────────────────

    def _decide(self, st: dict):
        """Returns (decision, reason, extra). decision: True/False/None(hold)."""
        cs = st["car"]
        charging = st["charging"]
        src = {"state_source": st["source"], "charging": charging}

        if not st["plugged_in"]:
            self._complete_battery = None
            return None, f"not plugged in ({st['source']})", src
        if not st["car_online"]:
            return None, "car / Home Assistant offline — holding", src

        battery = cs.get("battery_pct")
        if battery is None:
            return None, "no battery data — holding", src

        limit = cs.get("charge_limit_pct")
        if limit is None:
            if not self.target_pct:
                return None, ("charge limit unknown — the 'charge_limit' entity of the tesla_car device is "
                              "missing/unavailable; holding (or set target_pct)"), src
            limit = 100
        target = min(float(self.target_pct), float(limit)) if self.target_pct else float(limit)
        base = {**src, "battery": battery, "target": target, "car_charge_limit": limit}

        if battery >= target - self.limit_tol:
            return False, f"battery {battery:.0f}% is at target {target:.0f}% (tolerance {self.limit_tol:g}%)", base
        if str(cs.get("charge_state", "")).lower() == "complete" and battery >= target - 3:
            return False, f"car reports charging complete at {battery:.0f}%", base
        if self._complete_battery is not None:
            if self._complete_limit != limit or battery <= self._complete_battery - 3:
                self._complete_battery = None          # limit changed or battery dropped: allow again
            else:
                return False, (f"car answered 'charging complete' at {self._complete_battery:.0f}% "
                               f"(its limit {limit:.0f}%) — not retrying"), base
        if battery < self.min_battery:
            return True, f"battery {battery:.0f}% < min {self.min_battery:.0f}% — forcing charge", \
                {**base, "forced": True}

        price_dev = self.registry.get(self.price_id)
        if not price_dev or not price_dev.cached_snapshot().get("online"):
            return None, "price device offline — holding", base
        ps = price_dev.cached_snapshot()
        price_now = ps.get("price_now_ore")
        if price_now is None:
            return None, "no current price — holding", base
        base["price_now"] = price_now

        if self.max_price is not None and price_now > float(self.max_price):
            return False, f"price {price_now:.0f} öre > max {float(self.max_price):.0f}", base
        if self.always_below is not None and price_now < float(self.always_below):
            return True, f"price {price_now:.0f} öre < always-charge {float(self.always_below):.0f}", base

        tz  = self._tz()
        now = datetime.now(tz)
        slots = price_dev.get_slots() if hasattr(price_dev, "get_slots") else []
        deadline = now.replace(hour=self.ready_h, minute=self.ready_m, second=0, microsecond=0)
        if deadline <= now:
            deadline += timedelta(days=1)
        window = [s for s in slots if s["end"] > now and s["start"] < deadline]

        if not window:  # fallback: average ± hysteresis
            avg = ps.get("today_avg_ore")
            if avg is None:
                return None, "no price schedule — holding", base
            if price_now < avg - self.fallback_hys:
                return True, f"(fallback) {price_now:.0f} öre well below avg {avg:.0f}", base
            if price_now > avg + self.fallback_hys:
                return False, f"(fallback) {price_now:.0f} öre well above avg {avg:.0f}", base
            return None, "(fallback) price near average — holding", base

        power = st["power_kw"] if (charging and st["power_kw"] > 1) else self.power_kw
        kpp, kpp_src = self._kwh_per_pct()
        energy_kwh = (target - battery) * kpp
        needed = max(1, math.ceil(energy_kwh / (power * 0.25)))
        complete = max(s["end"] for s in window) >= deadline - timedelta(minutes=1)

        chosen = self._choose(window, needed, now, charging)
        extra = {
            **base,
            "plan_mode": self.plan_mode,
            "needed_kwh": round(energy_kwh, 1),
            "kwh_per_pct": round(kpp, 3),
            "kwh_per_pct_source": kpp_src,
            "needed_slots": needed,
            "slots_in_window": len(window),
            "deadline": deadline.isoformat(timespec="minutes"),
            "data_reaches_deadline": complete,
            "plan": self._ranges(chosen, tz),
            "plan_slots": [x["start"].isoformat() for x in sorted(chosen, key=lambda x: x["start"])],
        }

        if needed >= len(window):
            return True, f"deadline tight: need {needed} slots, {len(window)} left — charging now", \
                {**extra, "forced": True}

        chosen_starts = {s["start"] for s in chosen}
        current = next((s for s in window if s["start"] <= now < s["end"]), None)
        if current and current["start"] in chosen_starts:
            return True, f"in planned block ({price_now:.0f} öre)", extra

        if charging and self.plan_mode != "contiguous":
            cutoff = max(s["ore"] for s in chosen)
            if price_now <= cutoff + self.stickiness:
                return None, f"slightly above plan ({price_now:.0f} vs {cutoff:.0f}) — keep charging", extra
        return False, "waiting for planned block", extra

    async def evaluate(self) -> Optional[bool]:
        st = self._read_state()
        if st["charging"]:
            self._start_fails = 0          # a start worked (or car charges on its own)
        decision, reason, extra = self._decide(st)

        if (decision is not None and decision != st["charging"] and not extra.get("forced")
                and time.time() - self._last_switch_ts < self.min_switch_s):
            reason += " [switch delayed: min switch interval]"
            decision = None

        self._status = {
            "decision": decision,
            "reason": reason,
            "ts": datetime.now(self._tz()).isoformat(timespec="seconds"),
            "start_attempts_without_charging": self._start_fails,
            "last_start_command_ts": (datetime.fromtimestamp(self._last_start_ts, self._tz()).isoformat(timespec="seconds")
                                      if self._last_start_ts else None),
            "last_command_error": self._last_error,
            **extra,
        }
        log.info(f"[{self.name}] {reason}"
                 + (f"  plan={extra['plan']}" if extra.get("plan") else ""))
        return decision

    async def apply(self, should_run: bool):
        car = self.registry.get(self.car_id)
        if not car:
            return
        st = self._read_state()
        if should_run == st["charging"]:
            log.info(f"[{self.name}] Already {'charging' if should_run else 'not charging'} "
                     f"({st['source']}) — no command, car not disturbed")
            return

        if should_run:
            cooldown = min(self.start_cooldown_s * (2 ** max(min(self._start_fails, 4) - 1, 0)),
                           self.max_backoff_s)
            since = time.time() - self._last_start_ts
            if self._last_start_ts and since < cooldown:
                log.info(f"[{self.name}] Start back-off: {int(cooldown - since)}s left "
                         f"(avoids repeatedly waking the car)")
                return

        cmd = "start_charging" if should_run else "stop_charging"
        try:
            log.info(f"[{self.name}] {'▶ Starting (this may wake the car)' if should_run else '⏸ Stopping'}")
            await car.command(cmd, {})
            self._last_error = None
            self._last_switch_ts = time.time()
            if should_run:
                self._last_start_ts = time.time()
                self._start_fails += 1
        except Exception as e:
            if should_run and "complete" in str(e).lower():
                cs = car.cached_snapshot()
                self._complete_battery = cs.get("battery_pct")
                self._complete_limit = cs.get("charge_limit_pct")
                self._last_error = "car says charging is complete (it thinks it is at its charge limit)"
                log.info(f"[{self.name}] Car answered 'complete' at battery={self._complete_battery}% "
                         f"limit={self._complete_limit}% — will not retry until the battery drops or the limit changes")
                return
            self._last_error = f"{cmd} failed: {e}"
            if should_run:
                self._last_start_ts = time.time()
                if "timed out" not in str(e).lower():   # a timeout usually means the car is still waking
                    self._start_fails += 1
            log.error(f"[{self.name}] Failed to send '{cmd}': {e}")
