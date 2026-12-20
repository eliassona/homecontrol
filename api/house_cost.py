"""
Whole-house electricity cost over time (from the smart meter).

Every few seconds the smart meter's energy counters are read (cached snapshot, no extra
network traffic). The energy used since the previous sample is priced with the spot price
of the 15-minute slot it was used in and added to a per-slot table (96 small rows per day).
A per-day summary is kept forever and feeds the day / month / year views on the dashboard.

Cost = (spot + supplier markup + grid fee + energy tax) x (1 + VAT)   -> see api/pricing.py
Only energy taken FROM the grid is billed. Energy fed back is shown separately, valued at spot.
Not included: fixed monthly fees and any power-peak (effekt) tariff.

The energy comes from the meter's counters (energy_delivered_t1/t2_kwh), so nothing is lost
if HomeControl is restarted or the meter is unreachable for a while: the energy used in the gap
is spread over the gap and priced with the stored prices of those slots. If the meter has no
counters, power (W) is integrated instead.

Uses the same SQLite file as the charging history (history.db_path).

config.json (all optional) under "history":
  "meter_device": "smart_meter",        // id of the smart meter device
  "house_enabled": true,
  "house_retention_days": 400,          // raw 15-min slots; daily summaries are kept forever
  "house_interval_seconds": 10
(price_device, timezone and db_path are shared with the charging history settings)
"""

import asyncio
import json
import logging
import sqlite3
import time
from datetime import date as _date, datetime, timedelta
from pathlib import Path
from typing import Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

from api.pricing import Pricing

log = logging.getLogger("house_cost")

SLOT_S = 900

SCHEMA = """
CREATE TABLE IF NOT EXISTS house_slots (
  slot_ts INTEGER PRIMARY KEY, imp_kwh REAL, imp_spot REAL, exp_kwh REAL, exp_spot REAL
);
CREATE TABLE IF NOT EXISTS house_daily (
  date TEXT PRIMARY KEY, kwh REAL, export_kwh REAL, cost_spot_sek REAL, cost_total_sek REAL,
  export_sek REAL, updated REAL
);
CREATE TABLE IF NOT EXISTS house_meta (k TEXT PRIMARY KEY, v TEXT);
"""
# imp_spot / exp_spot = sum(kWh x spot öre/kWh) over the slot, so the cost can be recomputed
# later with different pricing settings.


def _sum_counters(snap: dict, keys) -> Optional[float]:
    vals = [snap.get(k) for k in keys]
    vals = [v for v in vals if isinstance(v, (int, float))]
    return float(sum(vals)) if vals else None


class HouseCostRecorder:
    def __init__(self, registry, cfg: dict, pricing_cfg: dict = None):
        c = cfg or {}
        self.registry = registry
        self.pricing = Pricing(pricing_cfg)
        self.enabled = bool(c.get("house_enabled", c.get("enabled", True)))
        default_db = Path(__file__).parent.parent / "charge_history.db"
        p = Path(c.get("db_path") or default_db)
        self.db_path = str(p if p.is_absolute() else Path(__file__).parent.parent / p)
        self.meter_id = c.get("meter_device", "smart_meter")
        self.price_id = c.get("price_device", "electricity_price")
        self.tz_name = c.get("timezone", "Europe/Stockholm")
        self.retention = int(c.get("house_retention_days", 400))
        self.interval = float(c.get("house_interval_seconds", 10))
        self.flush_s = 60.0
        self._acc: dict = {}                  # slot_ts -> [imp_kwh, imp_spot, exp_kwh, exp_spot] (not yet flushed)
        self._last = None                     # (ts, import counter kWh, export counter kWh)
        self._pw_last_ts: Optional[float] = None
        self._pm: dict = {}                   # slot_ts -> spot öre
        self._pm_ts = 0.0
        self._last_daily = 0.0
        self._task: Optional[asyncio.Task] = None

    # ── helpers ──────────────────────────────────────────────────────────────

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
            con.execute("DELETE FROM house_slots WHERE slot_ts < ?", (time.time() - self.retention * 86400,))
            r = con.execute("SELECT v FROM house_meta WHERE k='last'").fetchone()
        if r:
            try:
                d = json.loads(r[0])
                if time.time() - d["ts"] < 7 * 86400:
                    self._last = (float(d["ts"]), float(d["imp"]), float(d["exp"]))
            except Exception:
                pass

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self):
        if not self.enabled:
            log.info("House cost recording disabled")
            return
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self._init_db)
        try:
            n = await loop.run_in_executor(None, self._update_daily_sync, False)
            log.info("House daily cost summaries up to date (%d day(s) written)", n)
        except Exception as e:
            log.warning("house daily summary failed: %s", e)
        self._task = asyncio.create_task(self._loop())
        log.info("House cost recording from '%s' to %s", self.meter_id, self.db_path)

    async def stop(self):
        if self._task:
            self._task.cancel()
        if self.enabled and (self._acc or self._last):
            try:
                rows = self._take()
                await asyncio.get_event_loop().run_in_executor(None, self._flush_sync, rows, self._last)
            except Exception:
                pass

    def _take(self) -> list:
        rows = [(k, *v) for k, v in self._acc.items()]
        self._acc = {}
        return rows

    def _merge_back(self, rows: list):
        for k, *v in rows:
            cur = self._acc.setdefault(k, [0.0, 0.0, 0.0, 0.0])
            for i in range(4):
                cur[i] += v[i]

    async def _loop(self):
        await asyncio.sleep(25)    # let devices finish their first poll
        last_flush = time.time()
        loop = asyncio.get_event_loop()
        while True:
            try:
                self._sample()
                if time.time() - self._last_daily > 600:
                    self._last_daily = time.time()
                    await loop.run_in_executor(None, self._update_daily_sync, False)
                if time.time() - last_flush >= self.flush_s:
                    last_flush = time.time()
                    rows = self._take()
                    try:
                        await loop.run_in_executor(None, self._flush_sync, rows, self._last)
                    except Exception as e:
                        log.error("house flush failed: %s", e)
                        self._merge_back(rows)
            except Exception as e:
                log.error("house cost recorder error: %s", e)
            await asyncio.sleep(self.interval)

    def _flush_sync(self, rows: list, last):
        with self._conn() as con:
            if rows:
                con.executemany(
                    "INSERT INTO house_slots VALUES (?,?,?,?,?) ON CONFLICT(slot_ts) DO UPDATE SET "
                    "imp_kwh=imp_kwh+excluded.imp_kwh, imp_spot=imp_spot+excluded.imp_spot, "
                    "exp_kwh=exp_kwh+excluded.exp_kwh, exp_spot=exp_spot+excluded.exp_spot", rows)
            if last:
                con.execute("INSERT OR REPLACE INTO house_meta VALUES ('last', ?)",
                            (json.dumps({"ts": last[0], "imp": last[1], "exp": last[2]}),))

    # ── sampling ─────────────────────────────────────────────────────────────

    def _sample(self):
        dev = self.registry.get(self.meter_id)
        s = dev.cached_snapshot() if dev else {}
        if not s.get("online"):
            return
        now = time.time()
        imp = _sum_counters(s, ("energy_delivered_t1_kwh", "energy_delivered_t2_kwh"))

        if imp is not None:                                   # preferred: exact meter counters
            exp = _sum_counters(s, ("energy_returned_t1_kwh", "energy_returned_t2_kwh")) or 0.0
            last, self._last = self._last, (now, imp, exp)
            if last is None:
                return                                        # first reading: baseline only
            lts, limp, lexp = last
            d_imp, d_exp = imp - limp, exp - lexp
            if d_imp < 0 or d_exp < 0:
                log.info("meter counter went backwards (replaced/reset?) — restarting from here")
                return
            limit = 40.0 * max(now - lts, 1.0) / 3600.0 + 1.0     # >40 kW average is not plausible
            if d_imp > limit or d_exp > limit:
                log.warning("implausible energy jump (%.1f / %.1f kWh) ignored", d_imp, d_exp)
                return
            if d_imp > 0 or d_exp > 0:
                self._spread(lts, now, d_imp, d_exp)
            return

        # fallback: integrate power
        last, self._pw_last_ts = self._pw_last_ts, now
        if last is None:
            return
        dt = min(now - last, 60.0)
        d_imp = (s.get("power_delivered_w") or 0) / 1000.0 * dt / 3600.0
        d_exp = (s.get("power_returned_w") or 0) / 1000.0 * dt / 3600.0
        if d_imp > 0 or d_exp > 0:
            self._spread(now - dt, now, d_imp, d_exp)

    def _spread(self, t0: float, t1: float, d_imp: float, d_exp: float):
        """Distribute energy used between t0 and t1 over the 15-minute slots it falls in."""
        t0 = max(t0, t1 - 48 * 3600)
        span = max(t1 - t0, 1.0)
        s = int(t0 // SLOT_S) * SLOT_S
        while s < t1:
            a, b = max(t0, s), min(t1, s + SLOT_S)
            if b > a:
                f = (b - a) / span
                spot = self._spot_for(s)
                cur = self._acc.setdefault(s, [0.0, 0.0, 0.0, 0.0])
                cur[0] += d_imp * f
                cur[1] += d_imp * f * spot
                cur[2] += d_exp * f
                cur[3] += d_exp * f * spot
            s += SLOT_S

    def _price_map(self) -> dict:
        if time.time() - self._pm_ts > 60:
            self._pm_ts = time.time()
            pd = self.registry.get(self.price_id)
            if pd and hasattr(pd, "get_slots"):
                try:
                    self._pm.update({int(x["start"].timestamp()): x["ore"] for x in pd.get_slots()})
                except Exception:
                    pass
        return self._pm

    def _spot_for(self, slot_ts: int) -> float:
        pm = self._price_map()
        p = pm.get(slot_ts)
        if p is None:
            p = pm.get(slot_ts - slot_ts % 3600)              # hourly price schedule
        if p is None and slot_ts < time.time() - SLOT_S:
            try:                                              # older slot: stored by the charging recorder
                with self._conn() as con:
                    r = con.execute("SELECT ore FROM prices WHERE start_ts=?", (slot_ts,)).fetchone()
                p = r[0] if r else None
            except Exception:
                p = None
        if p is None:
            pd = self.registry.get(self.price_id)
            snap = pd.cached_snapshot() if pd else {}
            p = snap.get("price_now_ore")
            if p is None:
                p = snap.get("today_avg_ore")
        return float(p or 0.0)

    # ── aggregation ──────────────────────────────────────────────────────────

    def _agg(self, vals) -> dict:
        ik = isp = ek = esp = 0.0
        for v in vals:
            ik += v[0]; isp += v[1]; ek += v[2]; esp += v[3]
        return {"kwh": round(ik, 3), "export_kwh": round(ek, 3),
                "cost_spot_sek": round(isp / 100.0, 2),
                "cost_total_sek": round(self.pricing.total_from_sum(isp, ik) / 100.0, 2),
                "export_sek": round(esp / 100.0, 2)}

    def _slots(self, con, t0: float, t1: float, pending: dict) -> dict:
        rows = {r[0]: list(r[1:]) for r in con.execute(
            "SELECT slot_ts, imp_kwh, imp_spot, exp_kwh, exp_spot FROM house_slots "
            "WHERE slot_ts >= ? AND slot_ts < ?", (int(t0), int(t1)))}
        for k, v in pending.items():
            if t0 <= k < t1:
                cur = rows.setdefault(k, [0.0, 0.0, 0.0, 0.0])
                for i in range(4):
                    cur[i] += v[i]
        return rows

    def _update_daily_sync(self, rebuild: bool = False) -> int:
        """Summarise days from the raw slots. Finished days are computed once; recent days are refreshed."""
        tz = self._tz()
        with self._conn() as con:
            rows = con.execute("SELECT slot_ts, imp_kwh, imp_spot, exp_kwh, exp_spot FROM house_slots "
                               "ORDER BY slot_ts").fetchall()
            have = dict(con.execute("SELECT date, updated FROM house_daily").fetchall())
        by: dict = {}
        for r in rows:
            by.setdefault(datetime.fromtimestamp(r[0], tz).date().isoformat(), []).append(r[1:])
        cutoff = time.time() - self.retention * 86400
        out = []
        for ds, vals in by.items():
            d = _date.fromisoformat(ds)
            start = datetime(d.year, d.month, d.day, tzinfo=tz)
            end_ts = (start + timedelta(days=1)).timestamp()
            if ds in have and have[ds] > end_ts + 3600 and not rebuild:
                continue                                       # finished and already summarised
            if rebuild and start.timestamp() < cutoff + 86400:
                continue                                       # partly deleted day: keep the old summary
            a = self._agg(vals)
            out.append((ds, a["kwh"], a["export_kwh"], a["cost_spot_sek"], a["cost_total_sek"],
                        a["export_sek"], time.time()))
        if out:
            with self._conn() as con:
                con.executemany("INSERT OR REPLACE INTO house_daily VALUES (?,?,?,?,?,?,?)", out)
        return len(out)

    async def rebuild_daily(self) -> int:
        """Recompute all days that still have raw slots (e.g. after changing the 'pricing' config)."""
        return await asyncio.get_event_loop().run_in_executor(None, self._update_daily_sync, True)

    # ── query ────────────────────────────────────────────────────────────────

    async def overview(self, days: int = 60) -> dict:
        pending = {k: list(v) for k, v in self._acc.items()}
        return await asyncio.get_event_loop().run_in_executor(None, self._overview_sync, days, pending)

    def _overview_sync(self, days: int, pending: dict) -> dict:
        tz = self._tz()
        now = datetime.now(tz)
        today = now.date()
        t0 = datetime(today.year, today.month, today.day, tzinfo=tz)
        t1 = t0 + timedelta(days=1)

        with self._conn() as con:
            drows = con.execute("SELECT date, kwh, export_kwh, cost_spot_sek, cost_total_sek, export_sek "
                                "FROM house_daily ORDER BY date").fetchall()
            tslots = self._slots(con, t0.timestamp(), t1.timestamp(), pending)

        byday = {r[0]: {"date": r[0], "kwh": r[1], "export_kwh": r[2], "cost_spot_sek": r[3],
                        "cost_total_sek": r[4], "export_sek": r[5]} for r in drows}
        live = self._agg(tslots.values())                      # today incl. not-yet-flushed energy
        if tslots:
            byday[today.isoformat()] = {"date": today.isoformat(), **live}

        hourly = [[0.0, 0.0, 0.0, 0.0] for _ in range(24)]
        for k, v in tslots.items():
            h = datetime.fromtimestamp(k, tz).hour
            for i in range(4):
                hourly[h][i] += v[i]
        hours = []
        for h in hourly:
            a = self._agg([h])
            hours.append({"kwh": a["kwh"], "cost_sek": a["cost_total_sek"]})

        daily = [byday[k] for k in sorted(byday)]
        for x in daily:
            x["avg_total_ore"] = round(x["cost_total_sek"] * 100 / x["kwh"], 1) if x["kwh"] > 0.01 else None

        def agg(items: list) -> dict:
            kwh = sum(x["kwh"] for x in items)
            cost = sum(x["cost_total_sek"] for x in items)
            return {"kwh": round(kwh, 2), "cost_total_sek": round(cost, 2),
                    "cost_spot_sek": round(sum(x["cost_spot_sek"] for x in items), 2),
                    "export_kwh": round(sum(x["export_kwh"] for x in items), 2),
                    "export_sek": round(sum(x["export_sek"] for x in items), 2),
                    "days": len(items),
                    "avg_total_ore": round(cost * 100 / kwh, 1) if kwh > 0.01 else None}

        def group(n: int, key: str) -> list:
            cur: dict = {}
            for x in daily:
                cur.setdefault(x["date"][:n], []).append(x)
            return [{key: k, **agg(cur[k])} for k in sorted(cur)]

        iso = today.isoformat()
        this_m, this_y = iso[:7], iso[:4]
        last_m = (today.replace(day=1) - timedelta(days=1)).isoformat()[:7]
        sel = lambda f: [x for x in daily if f(x["date"])]
        cutoff = (today - timedelta(days=days - 1)).isoformat()
        return {
            "today": iso,
            "pricing": self.pricing.describe(),
            "since": daily[0]["date"] if daily else None,
            "hourly": hours,
            "daily": [x for x in daily if x["date"] >= cutoff],
            "monthly": group(7, "month"),
            "yearly": group(4, "year"),
            "totals": {
                "today": agg(sel(lambda d: d == iso)),
                "this_month": agg(sel(lambda d: d[:7] == this_m)),
                "last_month": agg(sel(lambda d: d[:7] == last_m)),
                "this_year": agg(sel(lambda d: d[:4] == this_y)),
                "all_time": agg(daily),
            },
        }
