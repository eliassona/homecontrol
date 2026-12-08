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
Add charge_history.db to .gitignore.
"""

import asyncio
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

log = logging.getLogger("recorder")

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  ts REAL PRIMARY KEY, power_w REAL, charging INTEGER, plugged INTEGER,
  price_ore REAL, battery REAL
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


class ChargeRecorder:
    def __init__(self, registry, cfg: dict):
        c = cfg or {}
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
            con.execute("DELETE FROM samples WHERE ts < ?", (time.time() - self.retention * 86400,))

    async def start(self):
        if not self.enabled:
            log.info("Charging history disabled")
            return
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self._init_db)
        self._task = asyncio.create_task(self._loop())
        log.info("Charging history recording to %s", self.db_path)

    async def stop(self):
        if self._task:
            self._task.cancel()
        if self.enabled and self._buf:
            try:
                await asyncio.get_event_loop().run_in_executor(None, self._flush_sync, list(self._buf))
            except Exception:
                pass

    # ── sampling ─────────────────────────────────────────────────────────────

    async def _loop(self):
        await asyncio.sleep(20)   # let devices finish their first poll
        last_flush = time.time()
        while True:
            try:
                self._sample()
                if self._buf and time.time() - last_flush >= self.flush_s:
                    rows, self._buf = self._buf, []
                    last_flush = time.time()
                    try:
                        await asyncio.get_event_loop().run_in_executor(None, self._flush_sync, rows)
                    except Exception as e:
                        log.error("history flush failed: %s", e)
                        self._buf = rows + self._buf       # keep and retry
            except Exception as e:
                log.error("recorder error: %s", e)
            await asyncio.sleep(self.interval)

    def _sample(self):
        wc = self.registry.get(self.wc_id)
        ws = wc.cached_snapshot() if wc else {}
        if not ws.get("online") or "charging" not in ws:
            return
        charging = bool(ws.get("charging"))
        plugged = bool(ws.get("vehicle_connected")) or charging
        if not plugged and not self._was_active:
            return                                   # idle: store nothing
        self._was_active = plugged                   # first unplugged sample is stored as an end marker

        price_dev = self.registry.get(self.price_id)
        price = price_dev.cached_snapshot().get("price_now_ore") if price_dev else None
        car = self.registry.get(self.car_id)
        battery = car.cached_snapshot().get("battery_pct") if car else None
        self._buf.append((time.time(), float(ws.get("power_w") or 0) if charging else 0.0,
                          int(charging), int(plugged), price, battery))

    def _flush_sync(self, rows: list):
        with self._conn() as con:
            con.executemany("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?)", rows)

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
        pending = list(self._buf)
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._query_sync, date_str, pending)

    def _query_sync(self, date_str: Optional[str], pending: Optional[list] = None) -> dict:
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
        rec_started = float(r[0]) if r else None
        if pending:
            known = {x[0] for x in rows}
            rows += [p for p in pending if t0 <= p[0] < t1 and p[0] not in known]
            rows.sort(key=lambda x: x[0])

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
            kwh = cost_ore = peak = 0.0
            bats = []
            for i in seg["idx"]:
                ts, pw, _, _, price, bat = rows[i]
                dt = max(0.0, min(next_ts(i) - ts, max_gap))
                e = (pw or 0) / 1000.0 * dt / 3600.0
                kwh += e
                if price is not None:
                    cost_ore += e * price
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
                "charging_minutes": sum(s["minutes"] for s in sess_list),
                "sessions": len(sess_list),
            },
            "buckets_kwh": [round(b, 3) for b in buckets],
            "plugged": plugged,
            "charging": charging,
            "sessions": sess_list,
        }
