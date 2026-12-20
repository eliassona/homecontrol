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

Cost-aware (plan_mode "contiguous"): the planner compares the TOTAL cost of every possible block (spot + markup +
grid fee + energy tax, + VAT) and accounts for the cold battery: charging a battery that is still warm from driving
(or that is already charging) needs less wall energy than charging one that has cooled overnight in cold weather.
So waiting for a cheaper hour only wins if it saves at least min_saving_sek after that extra energy.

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
  stickiness_ore             3      ("cheapest" mode only) keep a running slot if within this of the plan
  min_saving_sek             1.0    only wait for a later block if it saves at least this much (else charge now)
  cold_charge_penalty_pct    30     extra wall energy when charging a fully cooled battery in cold weather
  battery_cooldown_hours     3      hours after driving/charging until the battery counts as fully cooled
  cold_full_below_c          0      at or below this outside temperature the full penalty applies
  cold_none_above_c          15     at or above this there is no penalty
  weather_device             "outside_weather"
  min_switch_minutes         15
  start_cooldown_minutes     5      back-off between start retries (doubles each failure)
  max_start_backoff_minutes  15     upper limit for that back-off, whatever the base is
  limit_tolerance_pct        1      treat battery within this of the target as "done"
                                    (the car stops a percent or so short of its limit)
  comfort_pct                null   comfort floor (e.g. 60). By the deadline the battery only has to reach this.
                                    Charging ABOVE it (up to the target / car limit) happens only when the planned
                                    block is cheap: the extra energy must be at least min_saving_sek cheaper than
                                    charging it at the average price of the window (only > 0 SEK once already
                                    charging, so a running top-up is not cut off). null = old behaviour (always go to target).
  start_gap_pct              0      WINTER ONLY (outside temp below winter_below_c): don't START a charge unless
                                    the battery is at least this far below the target, and when charging only
                                    because of the comfort floor, charge to comfort_pct + start_gap_pct so
                                    sessions are never tiny. 0 = off. Suggested: 10
  cheap_override_pct         25     winter start gap does not apply while the current price is among the cheapest
                                    this % of today's 15-min slots (so a small top-up still happens in the
                                    cheap hours). 0 = off.
  winter_below_c             8      outside temperature (°C) below which "winter" behaviour applies
  fallback_price_hys_ore     20
  timezone                   "Europe/Stockholm"
  interval_seconds           300
"""

import asyncio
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
from api.charge_state import effective_charging
from api.pricing import Pricing

log = logging.getLogger("tesla_smart_charge")

STALE_REFRESH_S = 180   # while power flows, ask Home Assistant to refresh car data older than this
STALE_HOLD_S = 600      # still older than this after refreshing: don't act on battery/limit at all

# Set by main.py to Pricing(config 'pricing'): the planner compares TOTAL cost per kWh, not just spot
PRICING = None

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
        self.min_saving_sek = float(cfg.get("min_saving_sek", 1.0))
        self.cold_pen     = float(cfg.get("cold_charge_penalty_pct", 30)) / 100.0
        self.cooldown_h   = max(float(cfg.get("battery_cooldown_hours", 3)), 0.1)
        self.cold_full_c  = float(cfg.get("cold_full_below_c", 0))
        self.cold_none_c  = float(cfg.get("cold_none_above_c", 15))
        self.weather_id   = cfg.get("weather_device", "outside_weather")
        cp = cfg.get("comfort_pct")
        self.comfort_pct  = float(cp) if cp is not None else None
        self.start_gap    = max(float(cfg.get("start_gap_pct", 0) or 0), 0.0)
        self.winter_below_c = float(cfg.get("winter_below_c", 8))
        self.cheap_pct    = float(cfg.get("cheap_override_pct", 25))
        self._session_below_comfort = False            # this charging session began below the comfort floor
        self._arrival_ts: Optional[float] = None       # when the car was plugged in
        self._last_charging_ts: Optional[float] = None
        self._was_plugged = False
        self.learn        = bool(cfg.get("learn_energy_per_pct", True))
        self._kpp = None
        self._kpp_ts = 0.0
        self.tz_name      = cfg.get("timezone", "Europe/Stockholm")
        self.interval_seconds = int(cfg.get("interval_seconds", 300))
        self._last_switch_ts = 0.0
        self._last_start_ts  = 0.0
        self._start_fails    = 0
        self._last_error: Optional[str] = None
        self._last_refresh_ts = 0.0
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
            wc_charging = bool(ws.get("charging")) or (bool(ws.get("contactor_closed")) and amps >= 1.0)
            power_flowing = wc_charging
            charging, heating = effective_charging(wc_charging, cs)   # preheat is not charging
            return {
                "source": "wall_connector",
                "plugged_in": bool(ws.get("vehicle_connected")),
                "charging": charging,
                "heating_only": heating,
                "power_flowing": power_flowing,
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

    def _track(self, st: dict):
        """Remember when the car arrived / last charged: the battery is warm right after both."""
        now = time.time()
        if st["plugged_in"] and not self._was_plugged:
            self._arrival_ts = now
        if not st["plugged_in"]:
            self._arrival_ts = None
        if st["charging"]:
            self._last_charging_ts = now
        else:
            self._session_below_comfort = False
        self._was_plugged = st["plugged_in"]

    def _outside_temp(self, cs: dict):
        w = self.registry.get(self.weather_id)
        t = w.cached_snapshot().get("temperature_c") if w else None
        return t if t is not None else cs.get("outside_temp_c")

    def _cold_factor(self, temp) -> float:
        if temp is None:
            return 0.0
        span = self.cold_none_c - self.cold_full_c
        return min(max((self.cold_none_c - temp) / span, 0.0), 1.0) if span > 0 else 0.0

    def _plan_cost_aware(self, window: list, energy_ref: float, slot_kwh: float, now_ts: float,
                         charging: bool, ref_ts, pen_full: float):
        """
        Best contiguous block by TOTAL cost. `energy_ref` is the wall energy for a fully cooled battery;
        a block that starts soon after driving/charging needs less. Returns a dict or None.
        """
        pr = PRICING or Pricing({})

        def mult(start_ts: float) -> float:
            frac = 1.0 if ref_ts is None else min(max((start_ts - ref_ts) / 3600.0 / self.cooldown_h, 0.0), 1.0)
            return (1 + pen_full * frac) / (1 + pen_full)

        n, cands = len(window), []
        for j in range(n):
            start_ts = max(window[j]["start"].timestamp(), now_ts)
            energy = energy_ref * mult(start_ts)
            cnt = max(1, math.ceil(energy / slot_kwh))
            if j + cnt > n:
                continue
            blk = window[j:j + cnt]
            if any(blk[k]["end"] != blk[k + 1]["start"] for k in range(cnt - 1)):
                continue
            rem, cost = energy, 0.0
            for sl in blk:
                e = min(slot_kwh, rem)
                cost += e * pr.total_ore(sl["ore"])
                rem -= e
            cands.append({"j": j, "blk": blk, "energy": energy, "cost": cost})
        if not cands:
            return None
        best = min(cands, key=lambda c: (c["cost"], c["j"]))
        now_c = next((c for c in cands if c["j"] == 0), None)
        pick, why_now = best, False
        saving = None
        if now_c is not None:
            saving = (now_c["cost"] - best["cost"]) / 100.0
            if now_c is not best and saving < self.min_saving_sek:
                pick, why_now = now_c, True
        return {"pick": pick, "saving_sek": saving, "start_now_forced": why_now,
                "best_cost_sek": best["cost"] / 100.0,
                "now_cost_sek": (now_c["cost"] / 100.0) if now_c else None}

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

    def _is_winter(self, temp) -> bool:
        return temp is not None and temp < self.winter_below_c

    def _topup_check(self, window: list, battery: float, comfort: float, target: float, kpp: float,
                     slot_kwh: float, now, now_ts: float, charging: bool, ref_ts, pen_full: float) -> dict:
        """
        Is charging ABOVE the comfort floor worth it? Plans a block for the energy up to `target` and compares its
        average total price with the average over the whole window. Saving = extra kWh above the floor x price gap.
        Needs >= min_saving_sek to start; once charging, any saving > 0 keeps it going (hysteresis).
        """
        pr = PRICING or Pricing({})
        energy_full = max((target - battery) * kpp, 0.01)
        extra_kwh = max((target - max(battery, comfort)) * kpp, 0.0)
        res = None
        if self.plan_mode == "contiguous":
            res = self._plan_cost_aware(window, energy_full, slot_kwh, now_ts, charging, ref_ts, pen_full)
        if res:
            pick = res["pick"]
            blk_avg = pick["cost"] / pick["energy"] if pick["energy"] > 0 else None
        else:
            needed = max(1, math.ceil(energy_full / slot_kwh))
            chosen = self._choose(window, needed, now, charging)
            blk_avg = sum(pr.total_ore(x["ore"]) for x in chosen) / len(chosen) if chosen else None
        win_avg = sum(pr.total_ore(x["ore"]) for x in window) / len(window)
        if blk_avg is None:
            return {"worth": False, "saving_sek": None}
        saving = extra_kwh * (win_avg - blk_avg) / 100.0
        threshold = 0.0 if charging else self.min_saving_sek
        worth = saving > threshold if charging else saving >= threshold
        return {"worth": worth, "saving_sek": round(saving, 2), "threshold_sek": threshold,
                "block_avg_ore": round(blk_avg, 1), "window_avg_ore": round(win_avg, 1),
                "extra_kwh": round(extra_kwh, 1)}

    # ── decision ─────────────────────────────────────────────────────────────

    def _decide(self, st: dict):
        """Returns (decision, reason, extra). decision: True/False/None(hold)."""
        cs = st["car"]
        charging = st["charging"]
        age = cs.get("data_age_s")
        src = {"state_source": st["source"], "charging": charging, "heating_only": bool(st.get("heating_only")),
               "car_data_age_s": age}

        if not st["plugged_in"]:
            self._complete_battery = None
            return None, f"not plugged in ({st['source']})", src
        if not st["car_online"]:
            if cs.get("battery_pct") is None:
                return None, "car / Home Assistant offline and no last-known data — holding", src
            src["using_last_known"] = True      # carry on with the last values Home Assistant gave us

        battery = cs.get("battery_pct")
        if battery is None:
            return None, "no battery data — holding", src
        if st.get("power_flowing") and age is not None and age > STALE_HOLD_S:
            return None, (f"car data is {age / 60:.0f} min old while the Wall Connector shows power — "
                          f"not acting on a stale battery/limit"), src

        limit = cs.get("charge_limit_pct")
        if limit is None:
            if not self.target_pct:
                return None, ("charge limit unknown — the 'charge_limit' entity of the tesla_car device is "
                              "missing/unavailable; holding (or set target_pct)"), src
            limit = 100
        target = min(float(self.target_pct), float(limit)) if self.target_pct else float(limit)   # full target
        temp = self._outside_temp(cs)
        winter = self._is_winter(temp)
        gap = self.start_gap if winter else 0.0
        comfort = min(self.comfort_pct, target) if self.comfort_pct is not None else None
        use_comfort = comfort is not None and comfort < target
        base = {**src, "battery": battery, "target": target, "full_target": target, "car_charge_limit": limit,
                "comfort_pct": comfort if use_comfort else None, "winter": winter,
                "start_gap_pct": gap if gap else None}
        if charging and battery < (comfort if use_comfort else target):
            self._session_below_comfort = True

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
        cheap_now = False
        if gap > 0 and self.cheap_pct > 0 and hasattr(price_dev, "get_slots"):
            today = datetime.now(self._tz()).date()
            day = [x["ore"] for x in price_dev.get_slots() if x["start"].astimezone(self._tz()).date() == today]
            if day:
                cheap_now = sum(1 for o in day if o < price_now) / len(day) < self.cheap_pct / 100.0
        base["cheap_now"] = cheap_now
        small_topup = ((not charging) and gap > 0 and (target - battery) < gap and battery >= self.min_battery
                       and not cheap_now)
        if self.always_below is not None and price_now < float(self.always_below) and not small_topup:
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
        slot_kwh = power * 0.25
        kpp, kpp_src = self._kwh_per_pct()
        complete = max(s["end"] for s in window) >= deadline - timedelta(minutes=1)

        # warm battery: right after driving, or while already charging
        pen_full = self.cold_pen * self._cold_factor(temp)
        ref_candidates = [t for t in (self._arrival_ts, self._last_charging_ts) if t]
        ref_ts = max(ref_candidates) if ref_candidates else None
        now_ts = time.time()

        # ── how far do we charge? comfort floor vs. full target ──
        eff = target
        topup = None
        if use_comfort:
            topup = self._topup_check(window, battery, comfort, target, kpp, slot_kwh, now, now_ts,
                                      charging, ref_ts, pen_full)
            base["topup"] = topup
            if topup["worth"]:
                if (not charging) and battery >= comfort and (target - battery) < gap and not cheap_now:
                    return False, (f"top-up of only {target - battery:.0f}% (< {gap:g}% start gap, winter) — "
                                   f"waiting"), {**base, "target": comfort}
                eff = target
            else:
                # Winter: a comfort-triggered session runs a bit past the floor (comfort + gap) so it is never tiny,
                # but only when the price is not worse than the window average (otherwise just reach the floor).
                cheap_enough = (topup.get("saving_sek") or 0) > 0
                eff = min(target, comfort + gap) if (gap and cheap_enough and
                                                     (battery < comfort or (charging and self._session_below_comfort))) \
                    else comfort
                if battery >= eff - self.limit_tol:
                    sv = topup.get("saving_sek")
                    return False, (f"battery {battery:.0f}% is above the comfort floor {comfort:.0f}% and topping "
                                   f"up is not cheap enough"
                                   + (f" (would save {sv:.2f} SEK < {self.min_saving_sek:g})" if sv is not None else "")
                                   ), {**base, "target": eff}
        elif (not charging) and gap > 0 and (target - battery) < gap and battery >= self.min_battery \
                and not cheap_now:
            return False, (f"battery {battery:.0f}% is only {target - battery:.0f}% below target — winter start gap "
                           f"{gap:g}%, waiting"), base
        base["target"] = eff
        energy_ref = (eff - battery) * kpp                    # wall kWh for a fully cooled battery
        frac_now = 1.0 if ref_ts is None else min(max((now_ts - ref_ts) / 3600.0 / self.cooldown_h, 0.0), 1.0)
        energy_now = energy_ref * (1 + pen_full * frac_now) / (1 + pen_full)

        res = None
        if self.plan_mode == "contiguous":
            res = self._plan_cost_aware(window, energy_ref, slot_kwh, now_ts, charging, ref_ts, pen_full)
        if res:
            chosen, energy_kwh = res["pick"]["blk"], res["pick"]["energy"]
            needed = len(chosen)
        else:
            needed = max(1, math.ceil(energy_ref / slot_kwh))
            energy_kwh = energy_ref
            chosen = self._choose(window, needed, now, charging)
        needed_now = max(1, math.ceil(energy_now / slot_kwh))
        extra = {
            **base,
            "plan_mode": self.plan_mode,
            "outside_temp_c": temp,
            "warm_battery_discount_pct": round((1 - (1 / (1 + pen_full))) * 100) if pen_full else 0,
            "waiting_saves_sek": round(res["saving_sek"], 2) if res and res["saving_sek"] is not None else None,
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

        if needed_now >= len(window):
            return True, f"deadline tight: need {needed_now} slots, {len(window)} left — charging now", \
                {**extra, "forced": True}

        chosen_starts = {s["start"] for s in chosen}
        current = next((s for s in window if s["start"] <= now < s["end"]), None)
        if current and current["start"] in chosen_starts:
            if res and res["start_now_forced"]:
                return True, (f"charging now: waiting would save only {res['saving_sek']:.2f} SEK "
                              f"(< {self.min_saving_sek:g}) and a warm battery needs less energy"), extra
            return True, f"in planned block ({price_now:.0f} öre)", extra

        if charging and self.plan_mode != "contiguous":
            cutoff = max(s["ore"] for s in chosen)
            if price_now <= cutoff + self.stickiness:
                return None, f"slightly above plan ({price_now:.0f} vs {cutoff:.0f}) — keep charging", extra
        if res and res["saving_sek"] is not None:
            return False, f"waiting for planned block — saves {res['saving_sek']:.2f} SEK vs charging now", extra
        return False, "waiting for planned block", extra

    async def _freshen(self, st: dict) -> dict:
        """Power is flowing but the car data is old (e.g. still the value from before you drove home): refresh it."""
        age = st["car"].get("data_age_s")
        if not (st["plugged_in"] and st.get("power_flowing") and age is not None and age > STALE_REFRESH_S):
            return st
        if time.time() - self._last_refresh_ts < 60:
            return st
        self._last_refresh_ts = time.time()
        car = self.registry.get(self.car_id)
        try:
            log.info(f"[{self.name}] Car data is {age / 60:.0f} min old while power flows — asking Home Assistant to refresh")
            await car.command("refresh", {})
        except Exception as e:
            log.warning(f"[{self.name}] refresh failed: {e}")
        return self._read_state()

    async def evaluate(self) -> Optional[bool]:
        st = await self._freshen(self._read_state())
        self._track(st)
        if st["charging"]:
            self._start_fails = 0          # a start worked (or car charges on its own)
        decision, reason, extra = self._decide(st)
        if extra.get("using_last_known"):
            reason += " [car data is stale: Home Assistant/car offline]"
        if extra.get("heating_only"):
            reason += " [Wall Connector shows power but the car is not charging: climate/preheat]"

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

    async def _verify(self, wanted_charging: bool):
        """A minute after a command: did the Wall Connector actually follow?"""
        await asyncio.sleep(60)
        try:
            now_charging = self._read_state()["charging"]
        except Exception:
            return
        if now_charging != wanted_charging:
            self._last_error = (f"{'start' if wanted_charging else 'stop'}_charging was accepted but the car is "
                                f"{'not charging' if wanted_charging else 'still charging'} 60 s later")
            log.warning(f"[{self.name}] {self._last_error}")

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
            asyncio.create_task(self._verify(should_run))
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
