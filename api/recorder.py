"""
Charging history recorder.

Samples the Tesla Wall Connector (live, local — never wakes the car) every few
seconds and stores it in a small SQLite file, so the dashboard can show what was
charged since midnight: sessions, energy, spot cost, and a power-over-time chart.

Only samples where the car is plugged in or charging are stored (plus one
"unplugged" marker), which keeps the database tiny and SD-card friendly.
Samples are buffered and written once a minute.

config.json (optional — works with defaults, no config needed):
  "history": {
    "enabled": true,
    "db_path": "charge_history.db",     // relative to the project root
    "interval_seconds": 15,
    "retention_days": 90,
    "wall_connector_device": "tesla_charger",
    "car_device": "tesla_car",
    "price_device": "electricity_price",
    "timezone": "Europe/Stockholm"
  }

History only exists from the moment recording starts; earlier charging is not included.
Raw samples are kept for retention_days (90); a small per-day summary (kWh, cost, sessions, savings) is kept forever
and feeds the month/year cost views.
Add charge_history.db to .gitignore.
"""

import asyncio
import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

from api.pricing import Pricing
from api.charge_state import effective_charging

log = logging.getLogger("recorder")

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  ts REAL PRIMARY KEY, power_w REAL, charging INTEGER, plugged INTEGER,
  price_ore REAL, battery REAL
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS prices (start_ts INTEGER PRIMARY KEY, ore REAL);
CREATE TABLE IF NOT EXISTS appliance_energy (
  ts REAL, device TEXT, wh REAL, cost_ore REAL, PRIMARY KEY (ts, device)
);
CREATE TABLE IF NOT EXISTS daily (
  date TEXT PRIMARY KEY, kwh REAL, cost_spot_sek REAL, cost_total_sek REAL, sessions INTEGER, minutes INTEGER,
  saved_sek REAL, baseline_sek REAL, updated REAL
);
CREATE TABLE IF NOT EXISTS decisions (
  ts REAL PRIMARY KEY, decision INTEGER, reason TEXT, battery REAL, price REAL
);
"""


class ChargeRecorder:
    def __init__(self, registry, cfg: dict, pricing_cfg: dict = None):
        c = cfg or {}
        self.pricing    = Pricing(pricing_cfg)
        self.registry   = registry
        self.enabled    = bool(c.get("enabled", True))
        default_db      = Path(__file__).parent.parent / "charge_history.db"
        p               = Path(c.get("db_path") or default_db)
        self.db_path    = str(p if p.is_absolute() else Path(__file__).parent.parent / p)
        self.interval   = float(c.get("interval_seconds", 15))
        self.retention  = int(c.get("retention_days", 90))
        self.wc_id      = c.get("wall_connector_device", "tesla_charger")
        self.car_id     = c.get("car_device", "tesla_car")
        self.price_id   = c.get("price_device", "electricity_price")
        self.tz_name    = c.get("timezone", "Europe/Stockholm")
        self.flush_s    = 60.0
        self._buf: list = []
        self._was_active = False
        self._task: Optional[asyncio.Task] = None
        self.get_rule_status = None            # set by main.py: () -> status dict of the smart charge rule
        self._dec_buf: list = []
        self._price_buf: list = []
        self._app_buf: list = []               # (ts, device, wh, cost_ore) of appliances with an energy counter
        self._app_last: dict = {}              # device -> (date, today_wh) at the previous sample
        self._last_dec_ts = None
        self._last_price_store = 0.0
        self._last_daily = 0.0

    # ── lifecycle ────────────────────────────────────────────────────────────

    def _tz(self):
        if ZoneInfo is not None:
            try:
                return ZoneInfo(self.tz_name)
            except Exception:
                pass
        return datetime.now().astimezone().tzinfo

    def _conn(self):
        return sqlite3.connect(self.db_path, timeout=10)

    def _init_db(self):
        with self._conn() as con:
            con.executescript(SCHEMA)
            con.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('recording_started', ?)", (str(time.time()),))
            old = time.time() - self.retention * 86400
            con.execute("DELETE FROM samples WHERE ts < ?", (old,))
            con.execute("DELETE FROM decisions WHERE ts < ?", (old,))
            con.execute("DELETE FROM prices WHERE start_ts < ?", (old,))
            con.execute("DELETE FROM appliance_energy WHERE ts < ?", (old,))

    async def start(self):
        if not self.enabled:
            log.info("Charging history disabled")
            return
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self._init_db)
        try:
            n = await loop.run_in_executor(None, self._update_daily_sync)
            log.info("Daily cost summaries up to date (%d day(s) written)", n)
        except Exception as e:
            log.warning("daily summary failed: %s", e)
        self._task = asyncio.create_task(self._loop())
        log.info("Charging history recording to %s", self.db_path)

    async def stop(self):
        if self._task:
            self._task.cancel()
        if self.enabled and (self._buf or self._dec_buf or self._price_buf or self._app_buf):
            try:
                await asyncio.get_event_loop().run_in_executor(
                    None, self._flush_sync, list(self._buf), list(self._dec_buf), list(self._price_buf),
                    list(self._app_buf))
            except Exception:
                pass

    # ── sampling ─────────────────────────────────────────────────────────────

    async def _loop(self):
        await asyncio.sleep(20)   # let devices finish their first poll
        last_flush = time.time()
        while True:
            try:
                self._sample()
                self._record_decision()
                self._store_prices()
                self._sample_appliances()
                if time.time() - self._last_daily > 600:
                    self._last_daily = time.time()
                    await asyncio.get_event_loop().run_in_executor(None, self._update_daily_sync)
                if (self._buf or self._dec_buf or self._price_buf or self._app_buf) and time.time() - last_flush >= self.flush_s:
                    rows, decs, prices, apps = self._buf, self._dec_buf, self._price_buf, self._app_buf
                    self._buf, self._dec_buf, self._price_buf, self._app_buf = [], [], [], []
                    last_flush = time.time()
                    try:
                        await asyncio.get_event_loop().run_in_executor(None, self._flush_sync, rows, decs, prices, apps)
                    except Exception as e:
                        log.error("history flush failed: %s", e)
                        self._buf = rows + self._buf       # keep and retry
                        self._dec_buf = decs + self._dec_buf
                        self._price_buf = prices + self._price_buf
                        self._app_buf = apps + self._app_buf
            except Exception as e:
                log.error("recorder error: %s", e)
            await asyncio.sleep(self.interval)

    def _sample(self):
        wc = self.registry.get(self.wc_id)
        ws = wc.cached_snapshot() if wc else {}
        if not ws.get("online") or "charging" not in ws:
            return
        car_dev = self.registry.get(self.car_id)
        charging, _heating = effective_charging(bool(ws.get("charging")),
                                                car_dev.cached_snapshot() if car_dev else {})
        plugged = bool(ws.get("vehicle_connected")) or charging
        if not plugged and not self._was_active:
            return                                   # idle: store nothing
        self._was_active = plugged                   # first unplugged sample is stored as an end marker

        price_dev = self.registry.get(self.price_id)
        price = price_dev.cached_snapshot().get("price_now_ore") if price_dev else None
        car = self.registry.get(self.car_id)
        csnap = car.cached_snapshot() if car else {}
        battery = csnap.get("battery_pct")
        age = csnap.get("data_age_s")
        if age is not None and age > 300:
            battery = None          # stale car data (e.g. value from before you drove home): don't record it
        self._buf.append((time.time(), float(ws.get("power_w") or 0) if charging else 0.0,
                          int(charging), int(plugged), price, battery))

    def _record_decision(self):
        """Remember each evaluation of the smart charge rule (while the car is plugged in)."""
        if not self.get_rule_status:
            return
        st = self.get_rule_status() or {}
        ts_iso, reason = st.get("ts"), st.get("reason")
        if not ts_iso or ts_iso == self._last_dec_ts or not reason:
            return
        self._last_dec_ts = ts_iso
        if str(reason).startswith("not plugged in"):
            return
        try:
            ts = datetime.fromisoformat(ts_iso).timestamp()
        except ValueError:
            ts = time.time()
        d = st.get("decision")
        self._dec_buf.append((ts, None if d is None else int(bool(d)), str(reason),
                              st.get("battery"), st.get("price_now")))

    def _store_prices(self):
        """Keep the day's price schedule so savings can be computed afterwards."""
        if time.time() - self._last_price_store < 600:
            return
        pd = self.registry.get(self.price_id)
        if not pd or not hasattr(pd, "get_slots"):
            return
        self._last_price_store = time.time()
        self._price_buf += [(int(sl["start"].timestamp()), sl["ore"]) for sl in pd.get_slots()]

    def _sample_appliances(self):
        """Price the energy an appliance used, at the price valid when it was used (counter deltas x current price)."""
        price_dev = self.registry.get(self.price_id)
        spot = price_dev.cached_snapshot().get("price_now_ore") if price_dev else None
        tz = self._tz()
        for item in self.registry.list_devices():
            if item.get("type") != "laundry":
                continue
            dev = self.registry.get(item["id"])
            snap = dev.cached_snapshot() if dev else {}
            today_wh = (snap.get("energy_wh") or {}).get("today")
            if not snap.get("online") or today_wh is None:
                continue
            date = datetime.now(tz).date().isoformat()
            last = self._app_last.get(item["id"])
            self._app_last[item["id"]] = (date, today_wh)
            if last is None:
                continue                                   # first reading: baseline only
            ldate, lwh = last
            delta = today_wh - lwh if (ldate == date and today_wh >= lwh) else today_wh   # counter reset at midnight
            if delta < 0.5 or spot is None:
                continue
            self._app_buf.append((time.time(), item["id"], delta,
                                  delta / 1000.0 * self.pricing.total_ore(spot)))

    async def appliance_costs(self, device_id: str, snap: dict) -> dict:
        pending = list(self._app_buf)
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._appliance_costs_sync, device_id, snap, pending)

    def _appliance_costs_sync(self, device_id: str, snap: dict, pending: list) -> dict:
        """
        Cost of an appliance's energy for today / yesterday / this month / last month.
        Energy that HomeControl saw being used is priced exactly (spot at that moment + fees + VAT). Energy the
        appliance reported but HomeControl did not see (before recording started, or while it was down) is estimated
        at the average price of that period and the result is marked as estimated.
        """
        tz = self._tz()
        now = datetime.now(tz)
        d0 = datetime(now.year, now.month, now.day, tzinfo=tz)
        m0 = d0.replace(day=1)
        lm0 = (m0 - timedelta(days=1)).replace(day=1)
        periods = {"today": (d0, now), "yesterday": (d0 - timedelta(days=1), d0),
                   "month": (m0, now), "last_month": (lm0, m0)}
        reported_wh = snap.get("energy_wh") or {}

        out = {"pricing": self.pricing.describe()}
        with self._conn() as con:
            all_avg = con.execute("SELECT AVG(ore) FROM prices").fetchone()[0]

            def window(a, b):
                r = con.execute("SELECT COALESCE(SUM(wh),0), COALESCE(SUM(cost_ore),0) FROM appliance_energy "
                                "WHERE device=? AND ts>=? AND ts<?", (device_id, a, b)).fetchone()
                pw = [p for p in pending if p[1] == device_id and a <= p[0] < b]
                return r[0] + sum(p[2] for p in pw), r[1] + sum(p[3] for p in pw)

            for key, (a, b) in periods.items():
                rep_wh = reported_wh.get(key)
                if rep_wh is None:
                    continue
                at, bt = a.timestamp(), b.timestamp()
                rec_wh, rec_cost = window(at, bt)
                unrec = max(rep_wh - rec_wh, 0.0)
                avg = con.execute("SELECT AVG(ore) FROM prices WHERE start_ts>=? AND start_ts<?", (int(at), int(bt))).fetchone()[0]
                basis = "period" if avg is not None else "recorded average" if all_avg is not None else None
                avg = avg if avg is not None else all_avg
                if unrec > 5 and avg is None:              # nothing to price the unseen part with
                    out[key] = {"kwh": round(rep_wh / 1000, 2), "cost_sek": None, "exact": False}
                    continue
                est = unrec / 1000.0 * self.pricing.total_ore(avg) if unrec > 5 else 0.0
                out[key] = {"kwh": round(rep_wh / 1000, 2),
                            "cost_sek": round((rec_cost + est) / 100.0, 2),
                            "exact": unrec <= max(5.0, 0.02 * rep_wh),
                            "estimated_kwh": round(unrec / 1000, 2) if unrec > 5 else 0.0,
                            "price_basis": basis if unrec > 5 else "recorded"}
            # last run
            lr = snap.get("last_run")
            if lr and lr.get("start"):
                try:
                    a = datetime.fromisoformat(lr["start"]).timestamp()
                    b = datetime.fromisoformat(lr["end"]).timestamp() if lr.get("end") else time.time()
                    wh, cost = window(a - 60, b + 120)
                    if wh > 5:
                        out["last_run"] = {"kwh": round(wh / 1000, 2), "cost_sek": round(cost / 100.0, 2)}
                except ValueError:
                    pass
        return out

    def _flush_sync(self, rows: list, decs=(), prices=(), apps=()):
        with self._conn() as con:
            if apps:
                con.executemany("INSERT OR REPLACE INTO appliance_energy VALUES (?,?,?,?)", apps)
            if rows:
                con.executemany("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?)", rows)
            if decs:
                con.executemany("INSERT OR REPLACE INTO decisions VALUES (?,?,?,?,?)", decs)
            if prices:
                con.executemany("INSERT OR REPLACE INTO prices VALUES (?,?)", prices)

    # ── learning ─────────────────────────────────────────────────────────────

    def learned_kwh_per_pct(self, days: int = 14, min_pct: float = 4.0):
        """
        Wall energy (kWh) needed per 1 % of battery, learned from recent sessions:
        total wall kWh / total battery-% gained. Includes charging losses and battery
        heating, so it adapts to cold weather. Only sessions that gained >= min_pct
        and drew >= 2 kWh count. Returns (kwh_per_pct, n_sessions) or None.
        """
        max_gap = self.interval * 3
        with self._conn() as con:
            rows = con.execute(
                "SELECT ts, power_w, charging, battery FROM samples WHERE ts >= ? ORDER BY ts",
                (time.time() - days * 86400,)).fetchall()
        tot_kwh = tot_pct = 0.0
        n = 0
        cur = None            # [kwh, first_bat, last_bat]

        def close():
            nonlocal tot_kwh, tot_pct, n, cur
            if cur and cur[1] is not None and cur[2] is not None:
                dpct = cur[2] - cur[1]
                if dpct >= min_pct and cur[0] >= 2.0:
                    tot_kwh += cur[0]; tot_pct += dpct; n += 1
            cur = None

        prev_ts = None
        for i, (ts, pw, ch, bat) in enumerate(rows):
            if cur is not None and prev_ts is not None and ts - prev_ts > max_gap:
                close()
            if ch:
                if cur is None:
                    cur = [0.0, None, None]
                nxt = rows[i + 1][0] if i + 1 < len(rows) else ts + self.interval
                cur[0] += (pw or 0) / 1000.0 * max(0.0, min(nxt - ts, max_gap)) / 3600.0
                if bat is not None:
                    if cur[1] is None:
                        cur[1] = bat
                    cur[2] = bat
            else:
                close()
            prev_ts = ts
        close()
        if tot_pct < min_pct or n == 0:
            return None
        kpp = tot_kwh / tot_pct
        return (min(max(kpp, 0.5), 2.0), n)

    # ── query ────────────────────────────────────────────────────────────────

    async def query(self, date_str: Optional[str] = None) -> dict:
        # include samples not yet flushed
        pending = {"samples": list(self._buf), "decs": list(self._dec_buf), "prices": list(self._price_buf)}
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._query_sync, date_str, pending)

    def _query_sync(self, date_str: Optional[str], pending=None) -> dict:
        if isinstance(pending, list):
            pending = {"samples": pending}
        pending = pending or {}
        tz = self._tz()
        d = datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else datetime.now(tz).date()
        start = datetime(d.year, d.month, d.day, tzinfo=tz)
        end = start + timedelta(days=1)
        t0, t1, now = start.timestamp(), end.timestamp(), time.time()
        is_today = t0 <= now < t1
        horizon = min(now, t1)
        max_gap = self.interval * 3

        with self._conn() as con:
            rows = con.execute(
                "SELECT ts, power_w, charging, plugged, price_ore, battery FROM samples "
                "WHERE ts >= ? AND ts < ? ORDER BY ts", (t0, t1)).fetchall()
            r = con.execute("SELECT v FROM meta WHERE k='recording_started'").fetchone()
            prow = con.execute("SELECT start_ts, ore FROM prices WHERE start_ts >= ? AND start_ts < ? ORDER BY start_ts",
                               (t0, t1)).fetchall()
            drow = con.execute("SELECT ts, decision, reason, battery, price FROM decisions WHERE ts >= ? AND ts < ? ORDER BY ts",
                               (t0, t1)).fetchall()
        rec_started = float(r[0]) if r else None
        known = {x[0] for x in rows}
        rows += [p for p in pending.get("samples", []) if t0 <= p[0] < t1 and p[0] not in known]
        rows.sort(key=lambda x: x[0])
        pm = dict(prow)
        pm.update({k: v for k, v in pending.get("prices", []) if t0 <= k < t1})
        prow = sorted(pm.items())
        kd = {x[0] for x in drow}
        drow = sorted(list(drow) + [p for p in pending.get("decs", []) if t0 <= p[0] < t1 and p[0] not in kd])

        def minute(ts: float) -> float:
            if ts >= t1:
                return 1440.0
            dt = datetime.fromtimestamp(ts, tz)
            return dt.hour * 60 + dt.minute + dt.second / 60.0

        def hhmm(ts: float) -> str:
            return datetime.fromtimestamp(ts, tz).strftime("%H:%M")

        def next_ts(i: int) -> float:
            return rows[i + 1][0] if i + 1 < len(rows) else horizon

        def seg_end(i: int) -> float:
            return min(next_ts(i), rows[i][0] + max_gap)

        def segments(col: int) -> list:
            """Runs of consecutive samples where column `col` is set; broken by gaps."""
            segs, cur = [], None
            for i, row in enumerate(rows):
                if row[col]:
                    if cur and row[0] - rows[cur["last"]][0] > max_gap:
                        cur["end"] = seg_end(cur["last"]); segs.append(cur); cur = None
                    if cur is None:
                        cur = {"start": row[0], "idx": []}
                    cur["idx"].append(i); cur["last"] = i
                elif cur:
                    cur["end"] = min(row[0], rows[cur["last"]][0] + max_gap)
                    segs.append(cur); cur = None
            if cur:
                cur["end"] = seg_end(cur["last"]); segs.append(cur)
            return segs

        # energy per sample (kWh) and cost
        buckets = [0.0] * 96
        sess_list = []
        for seg in segments(2):
            kwh = cost_ore = cost_total_ore = peak = 0.0
            bats = []
            for i in seg["idx"]:
                ts, pw, _, _, price, bat = rows[i]
                dt = max(0.0, min(next_ts(i) - ts, max_gap))
                e = (pw or 0) / 1000.0 * dt / 3600.0
                kwh += e
                if price is not None:
                    cost_ore += e * price
                    cost_total_ore += e * self.pricing.total_ore(price)
                peak = max(peak, (pw or 0) / 1000.0)
                if bat is not None:
                    bats.append(bat)
                buckets[min(95, int(minute(ts) // 15))] += e
            ongoing = is_today and seg["end"] >= horizon - max_gap and (now - rows[seg["idx"][-1]][0]) <= max_gap
            sess_list.append({
                "start": hhmm(seg["start"]), "start_min": round(minute(seg["start"]), 1),
                "end": None if ongoing else hhmm(seg["end"]),
                "end_min": round(minute(horizon if ongoing else seg["end"]), 1),
                "minutes": round((seg["end"] - seg["start"]) / 60.0),
                "kwh": round(kwh, 2),
                "cost_sek": round(cost_ore / 100.0, 2),
                "avg_ore": round(cost_ore / kwh, 1) if kwh > 0.01 else None,
                "cost_total_sek": round(cost_total_ore / 100.0, 2),
                "avg_total_ore": round(cost_total_ore / kwh, 1) if kwh > 0.01 else None,
                "peak_kw": round(peak, 1),
                "battery_start": bats[0] if bats else None,
                "battery_end": bats[-1] if bats else None,
                "ongoing": ongoing,
            })
        sess_list = [s for s in sess_list if s["kwh"] > 0.02 or s["ongoing"] or s["minutes"] >= 2]

        plugged = [[round(minute(s["start"]), 1), round(minute(s["end"]), 1)] for s in segments(3)]
        charging = [[s["start_min"], s["end_min"]] for s in sess_list]

        tot_kwh = sum(s["kwh"] for s in sess_list)
        tot_cost = sum(s["cost_sek"] for s in sess_list)
        tot_total = sum(s["cost_total_sek"] for s in sess_list)

        # What the same energy would have cost if charged from 00:00 at the same average power
        vs_midnight = None
        charging_h = sum(x["minutes"] for x in sess_list) / 60.0
        if tot_kwh > 0.2 and charging_h > 0 and prow and abs(prow[0][0] - t0) <= 900:
            power = max(tot_kwh / charging_h, 1.0)
            remaining, base_spot_ore = tot_kwh, 0.0
            for _, ore in prow:
                if remaining <= 1e-9:
                    break
                e = min(remaining, power * 0.25)
                base_spot_ore += e * ore
                remaining -= e
            if remaining <= 1e-6:
                base_total = self.pricing.total_from_sum(base_spot_ore, tot_kwh) / 100.0
                saved = base_total - tot_total
                vs_midnight = {
                    "baseline_total_sek": round(base_total, 2),
                    "baseline_spot_sek": round(base_spot_ore / 100.0, 2),
                    "saved_sek": round(saved, 2),
                    "saved_pct": round(saved / base_total * 100, 1) if base_total > 0 else None,
                    "power_kw": round(power, 1),
                }

        decisions = [{"time": hhmm(ts), "decision": (None if dc is None else bool(dc)), "reason": rs,
                      "battery": bt, "price": pr} for ts, dc, rs, bt, pr in drow][-200:]

        state = "idle"
        if is_today:
            wc = self.registry.get(self.wc_id)
            ws = wc.cached_snapshot() if wc else {}
            state = "charging" if ws.get("charging") else ("plugged" if ws.get("vehicle_connected") else "idle")

        return {
            "date": d.isoformat(),
            "is_today": is_today,
            "now_min": round(minute(now), 1) if is_today else 1440,
            "state": state,
            "recording_started": datetime.fromtimestamp(rec_started, tz).strftime("%a %H:%M") if rec_started else None,
            "recording_started_today": bool(rec_started and t0 <= rec_started < t1),
            "totals": {
                "kwh": round(tot_kwh, 2),
                "cost_sek": round(tot_cost, 2),
                "avg_ore": round(tot_cost * 100 / tot_kwh, 1) if tot_kwh > 0.01 else None,
                "cost_total_sek": round(tot_total, 2),
                "avg_total_ore": round(tot_total * 100 / tot_kwh, 1) if tot_kwh > 0.01 else None,
                "charging_minutes": sum(s["minutes"] for s in sess_list),
                "sessions": len(sess_list),
            },
            "pricing": self.pricing.describe(),
            "vs_midnight": vs_midnight,
            "decisions": decisions,
            "buckets_kwh": [round(b, 3) for b in buckets],
            "plugged": plugged,
            "charging": charging,
            "sessions": sess_list,
        }

    # ── daily summaries (kept forever) and the cost-over-time views ──────────

    def _day_row(self, q: dict):
        t, vs = q["totals"], q.get("vs_midnight")
        if t["kwh"] <= 0.02 and t["sessions"] == 0:
            return None
        return (q["date"], t["kwh"], t["cost_sek"], t["cost_total_sek"], t["sessions"], t["charging_minutes"],
                vs["saved_sek"] if vs else None, vs["baseline_total_sek"] if vs else None, time.time())

    def _update_daily_sync(self, rebuild: bool = False):
        """Summarise every day that has raw samples. Finished days are computed once; today/yesterday are refreshed."""
        tz = self._tz()
        with self._conn() as con:
            first = con.execute("SELECT MIN(ts) FROM samples").fetchone()[0]
            have = dict(con.execute("SELECT date, updated FROM daily").fetchall())
        if first is None:
            return 0
        d = datetime.fromtimestamp(first, tz).date()
        today = datetime.now(tz).date()
        rows = []
        while d <= today:
            ds = d.isoformat()
            end_ts = (datetime(d.year, d.month, d.day, tzinfo=tz) + timedelta(days=1)).timestamp()
            final = ds in have and have[ds] > end_ts + 3600       # computed after the day was over
            if rebuild or not final:
                row = self._day_row(self._query_sync(ds, None))
                if row:
                    rows.append(row)
            d += timedelta(days=1)
        if rows:
            with self._conn() as con:
                con.executemany("INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?,?,?,?,?)", rows)
        return len(rows)

    async def rebuild_daily(self) -> int:
        """Recompute every day that still has raw samples (e.g. after changing the 'pricing' config)."""
        return await asyncio.get_event_loop().run_in_executor(None, self._update_daily_sync, True)

    async def costs_overview(self, days: int = 60) -> dict:
        pending = {"samples": list(self._buf), "decs": list(self._dec_buf), "prices": list(self._price_buf)}
        return await asyncio.get_event_loop().run_in_executor(None, self._costs_overview_sync, days, pending)

    def _costs_overview_sync(self, days: int, pending: dict) -> dict:
        tz = self._tz()
        today = datetime.now(tz).date()
        with self._conn() as con:
            rows = con.execute("SELECT date, kwh, cost_spot_sek, cost_total_sek, sessions, minutes, saved_sek, baseline_sek "
                               "FROM daily ORDER BY date").fetchall()
        byday = {r[0]: {"date": r[0], "kwh": r[1], "cost_spot_sek": r[2], "cost_total_sek": r[3],
                        "sessions": r[4], "minutes": r[5], "saved_sek": r[6], "baseline_sek": r[7]} for r in rows}
        live = self._day_row(self._query_sync(None, pending))            # today, including not-yet-flushed samples
        if live:
            byday[live[0]] = {"date": live[0], "kwh": live[1], "cost_spot_sek": live[2], "cost_total_sek": live[3],
                              "sessions": live[4], "minutes": live[5], "saved_sek": live[6], "baseline_sek": live[7]}
        daily = [byday[k] for k in sorted(byday)]

        def agg(items: list) -> dict:
            kwh = sum(x["kwh"] for x in items)
            cost = sum(x["cost_total_sek"] for x in items)
            sv = [x["saved_sek"] for x in items if x["saved_sek"] is not None]
            return {"kwh": round(kwh, 2), "cost_total_sek": round(cost, 2),
                    "cost_spot_sek": round(sum(x["cost_spot_sek"] for x in items), 2),
                    "sessions": sum(x["sessions"] for x in items), "days": len(items),
                    "avg_total_ore": round(cost * 100 / kwh, 1) if kwh > 0.01 else None,
                    "saved_sek": round(sum(sv), 2) if sv else None, "saved_days": len(sv)}

        def group(keylen: int, key: str) -> list:
            out, cur = [], {}
            for x in daily:
                cur.setdefault(x["date"][:keylen], []).append(x)
            for k in sorted(cur):
                out.append({key: k, **agg(cur[k])})
            return out

        this_m = today.isoformat()[:7]
        last_m = (today.replace(day=1) - timedelta(days=1)).isoformat()[:7]
        this_y = today.isoformat()[:4]
        sel = lambda f: [x for x in daily if f(x["date"])]
        cutoff = (today - timedelta(days=days - 1)).isoformat()
        return {
            "today": today.isoformat(),
            "pricing": self.pricing.describe(),
            "since": daily[0]["date"] if daily else None,
            "daily": [x for x in daily if x["date"] >= cutoff],
            "monthly": group(7, "month"),
            "yearly": group(4, "year"),
            "totals": {
                "this_month": agg(sel(lambda d: d[:7] == this_m)),
                "last_month": agg(sel(lambda d: d[:7] == last_m)),
                "this_year": agg(sel(lambda d: d[:4] == this_y)),
                "all_time": agg(daily),
            },
        }
