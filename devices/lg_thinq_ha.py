"""
LG ThinQ washer / dryer via Home Assistant's LG ThinQ integration.

Read-only: state, remaining time, progress, course, settings, door/child lock, errors and every other value the
integration exposes. Works for washers and dryers (add one device per appliance).

config.json:

  "washer": {
    "type": "lg_thinq_ha",
    "host": "http://192.168.1.175:8123",
    "token": "<long-lived access token>",
    "name": "Washer",                  // label on the dashboard
    "poll_interval": 30,

    // all optional:
    "device_name": "Washer",           // the device's name in Home Assistant (Settings -> Devices)
    "entity_prefix": "washer",         // alternative: entities whose id starts with sensor.<prefix>_ ...
    "search_terms": ["washer"],        // used for auto-detection when neither of the above is set
    "entities": { "status": "sensor.my_status" },              // override a detected role
    "extras": [ { "label": "Detergent", "entity": "sensor.x" } ]
  }

Detection order: entity_prefix -> device_name (via Home Assistant's template API: device_entities) -> entities whose
id/name contains a search term (their device is looked up the same way). Everything found is listed under
"All values" on the dashboard, so missing roles can be added via `entities` / `extras`.
"""

import asyncio
import logging
import os
import re
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
from typing import Optional

from devices.registry import BaseDevice
from devices.home_assistant import _ha_request

log = logging.getLogger("lg_thinq_ha")

BAD = (None, "", "unavailable", "unknown")

# role -> (allowed domains, patterns tried against the entity-id suffix: exact match first, then "contains", exclusions)
ROLES = {
    "status":       (("sensor",), ["current_status", "run_state", "operation_state", "status", "state"], ["error", "remote"]),
    "remaining":    (("sensor",), ["remaining_time", "remain_time", "time_remaining", "remaining"], []),
    "total":        (("sensor",), ["total_time", "cycle_time"], []),
    "delay_start":  (("sensor",), ["delay_starts_in", "delayed_start", "delay_start", "start_in", "starts_in"], []),
    "delay_end":    (("sensor",), ["delay_ends_in", "delayed_end", "delay_end", "finish_in", "ends_in", "end_in"], []),
    "course":       (("sensor", "select"), ["current_course", "course", "program", "cycle", "wash_mode"],
                     ["count", "cycles", "completed", "remaining", "total", "time"]),
    "temperature":  (("sensor", "select"), ["temperature", "water_temp"], []),
    "spin":         (("sensor", "select"), ["spin_speed", "spin"], []),
    "rinse":        (("sensor", "select"), ["rinse"], []),
    "soil":         (("sensor", "select"), ["soil_level", "soil"], []),
    "error":        (("sensor",), ["error"], []),
    "cycle_count":  (("sensor",), ["cycle_count", "total_cycles", "cycles"], []),
    "door":         (("binary_sensor", "sensor"), ["door_lock", "door"], []),
    "child_lock":   (("binary_sensor", "switch", "sensor"), ["child_lock"], []),
    "remote_start": (("binary_sensor", "sensor"), ["remote_start"], []),
    "power":        (("switch",), ["power"], []),
    "operation":    (("select",), ["operation"], []),
    "delay_setting": (("number",), ["delayed_end", "delayed_start", "delay"], []),
    "last_notification": (("event",), ["notification"], []),
    "last_error_event":  (("event",), ["error"], []),
    "energy_today":      (("sensor",), ["energy_today"], []),
    "energy_yesterday":  (("sensor",), ["energy_yesterday"], []),
    "energy_month":      (("sensor",), ["energy_this_month", "energy_month"], []),
    "energy_last_month": (("sensor",), ["energy_last_month"], []),
}
RUNNING = {"running", "washing", "prewash", "soaking", "detecting", "detergent_amount", "dispensing", "rinsing", "rinse_hold",
           "add_drain", "spinning", "drying", "steam_softening", "refreshing", "frozen_prevent_running", "cooling", "steam",
           "preparing"}
PAUSED = {"pause", "paused", "frozen_prevent_pause"}
NO_ERROR = ("none", "no_error", "ok", "normal", "off", "false")


def _num(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _minutes(state, unit: Optional[str], now: datetime, default: str = "min") -> Optional[float]:
    """Duration in minutes from a number (with unit) or from a future timestamp."""
    if state in BAD:
        return None
    s = str(state)
    if re.match(r"^\d{4}-\d{2}-\d{2}T", s):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max((dt - now).total_seconds() / 60.0, 0.0)
        except ValueError:
            return None
    x = _num(s)
    if x is None:
        return None
    return {"s": x / 60, "sec": x / 60, "min": x, "h": x * 60, "d": x * 1440}.get((unit or default).lower(), x)


def _kwh(state, unit: Optional[str]) -> Optional[float]:
    x = _num(state)
    if x is None:
        return None
    return {"wh": x / 1000, "kwh": x, "mwh": x * 1000}.get((unit or "wh").lower(), x / 1000)


def _wh(state, unit: Optional[str]) -> Optional[float]:
    x = _num(state)
    if x is None:
        return None
    return {"wh": x, "kwh": x * 1000, "mwh": x * 1_000_000}.get((unit or "wh").lower(), x)


class LgThinqHA(BaseDevice):
    device_type = "laundry"

    def __init__(self, host: str, token: str, name: str = "Washer", device_name: Optional[str] = None,
                 entity_prefix: Optional[str] = None, search_terms: Optional[list] = None,
                 entities: Optional[dict] = None, extras: Optional[list] = None,
                 poll_interval: int = 30, **_extra):
        super().__init__()
        self.host = host.rstrip("/")
        if not self.host.startswith("http"):
            self.host = "http://" + self.host
        self.token = token
        self.display_name = name
        self.device_name = device_name
        self.entity_prefix = entity_prefix
        terms = [" ".join(t.lower().split()) for t in (search_terms or [])] or \
            [t for t in (" ".join(name.lower().split()), " ".join((device_name or "").lower().split()),
                         "washer", "washing") if t]
        self.search_terms = sorted({v for t in terms for v in (t, t.replace(" ", "_"))})
        self.overrides = {k: v for k, v in (entities or {}).items() if v}
        self.extras_cfg = extras or []
        self.poll_interval = poll_interval
        self._group: Optional[list] = None
        self._group_ts = 0.0
        self._hist: list = []              # [(datetime, state)] of the status entity
        self._hist_ts = 0.0

    # ── Home Assistant access ────────────────────────────────────────────────

    def _fetch_states(self) -> dict:
        if self.token.strip() in ("", "xxx", "PASTE_YOUR_HA_TOKEN"):
            raise ConnectionError("No real Home Assistant token set for this device: put your long-lived access "
                                  "token in config.json (the same one the 'home_assistant' device uses)")
        try:
            all_states = _ha_request(self.host, self.token, "/api/states")
        except ConnectionError as e:
            if "401" in str(e):
                raise ConnectionError("Home Assistant rejected the token (401 Unauthorized): check the long-lived "
                                      "access token in config.json") from e
            raise
        return {s["entity_id"]: s for s in all_states if isinstance(s, dict) and "entity_id" in s} \
            if isinstance(all_states, list) else {}

    def _template(self, tpl: str):
        return _ha_request(self.host, self.token, "/api/template", "POST", {"template": tpl})

    def _device_entities(self, device_name_or_entity: str) -> list:
        arg = device_name_or_entity.replace("'", "")
        try:
            res = self._template("{% set d = device_id('" + arg + "') %}"
                                 "{{ (device_entities(d) | list if d else []) | tojson }}")
            return res if isinstance(res, list) else []
        except Exception as e:
            log.info("device lookup via template API failed (%s)", e)
            return []

    # ── Which entities belong to the appliance? ──────────────────────────────

    def _has_term(self, text: str) -> bool:
        """Whole-word match: 'washer' must NOT match 'dishwasher'."""
        return any(re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", text) for t in self.search_terms)

    def _resolve_group(self, by_id: dict) -> list:
        if self.entity_prefix:
            p = "_" + self.entity_prefix.lower() + "_"
            return sorted(e for e in by_id if ("_" + e.split(".", 1)[1].lower() + "_").startswith(p)
                          or e.split(".", 1)[1].lower().startswith(self.entity_prefix.lower() + "_"))
        if self.device_name:
            ents = [e for e in self._device_entities(self.device_name) if e in by_id]
            if ents:
                return sorted(ents)
        sig = self._signature_groups(by_id)           # the typical LG entity set, found by structure not by name
        if len(sig) == 1:
            return next(iter(sig.values()))
        if len(sig) > 1:
            pick = [p for p in sig if self._has_term(p)]
            if len(pick) == 1:
                return sig[pick[0]]
            raise ConnectionError("Found several LG appliances in Home Assistant: "
                                  + ", ".join(sorted(p.rstrip("_") for p in sig))
                                  + ". Set 'entity_prefix' to the one you want.")
        seeds = []
        for eid, s in sorted(by_id.items()):
            dom, obj = eid.split(".", 1)
            if dom not in ("sensor", "binary_sensor", "switch", "select"):
                continue
            hay = (obj + " " + str((s.get("attributes") or {}).get("friendly_name", ""))).lower()
            if self._has_term(hay):
                seeds.append(eid)
        for seed in seeds[:6]:
            ents = [e for e in self._device_entities(seed) if e in by_id]
            if len(ents) >= 3:
                return sorted(ents)
        if seeds:                         # template API unavailable: group by the first word of the entity id
            first = seeds[0].split(".", 1)[1].split("_")[0] + "_"
            return sorted(e for e in by_id if e.split(".", 1)[1].startswith(first))
        return self._signature_group(by_id)

    @staticmethod
    def _signature_groups(by_id: dict) -> dict:
        groups = {}
        for eid in by_id:
            dom, obj = eid.split(".", 1)
            if dom == "sensor" and obj.endswith("_current_status"):
                pre = obj[: -len("current_status")]
                if any(f"sensor.{pre}{x}" in by_id for x in ("remaining_time", "cycles", "total_time")):
                    groups[pre] = sorted(e for e in by_id if e.split(".", 1)[1].startswith(pre))
        return groups

    def _signature_group(self, by_id: dict) -> list:
        raise ConnectionError(
            f"Could not find the appliance in Home Assistant (searched for {self.search_terms}, and for the usual "
            "LG entities). Set 'device_name' (as shown in Settings > Devices) or 'entity_prefix' in the config.")

    @staticmethod
    def _suffixes(group: list) -> dict:
        objs = [e.split(".", 1)[1] for e in group]
        common = os.path.commonprefix(objs) if len(objs) > 1 else ""
        cut = common.rfind("_") + 1 if common else 0
        return {e: e.split(".", 1)[1][cut:] for e in group}

    def _match_roles(self, group: list) -> dict:
        suf = self._suffixes(group)
        roles = {}
        for role, (domains, patterns, excl) in ROLES.items():
            cands = [e for e in group if e.split(".", 1)[0] in domains
                     and not any(x in suf[e] for x in excl)]
            found = None
            for pat in patterns:                                   # exact match first
                found = next((e for e in cands if suf[e] == pat), None)
                if found:
                    break
            if not found:
                for pat in patterns:                               # then "contains"
                    found = next((e for e in cands if pat in suf[e]), None)
                    if found:
                        break
            if found:
                roles[role] = found
        roles.update({k: v for k, v in self.overrides.items() if v})
        return roles

    def _fetch_history(self, eid: str) -> list:
        """State changes of the status entity over the last 48 h (what Home Assistant shows as 'Activity')."""
        start = (datetime.now(timezone.utc) - timedelta(hours=48)).replace(microsecond=0).isoformat()
        path = (f"/api/history/period/{urllib.parse.quote(start)}"
                f"?filter_entity_id={urllib.parse.quote(eid)}&minimal_response&no_attributes")
        res = _ha_request(self.host, self.token, path)
        out = []
        for row in (res[0] if isinstance(res, list) and res else []):
            ts = row.get("last_changed") or row.get("last_updated")
            if ts and row.get("state") not in (None, "unknown", "unavailable"):
                try:
                    out.append((datetime.fromisoformat(ts.replace("Z", "+00:00")), str(row["state"])))
                except ValueError:
                    pass
        return out

    # ── Snapshot ─────────────────────────────────────────────────────────────

    async def snapshot(self) -> dict:
        loop = asyncio.get_event_loop()
        by_id = await loop.run_in_executor(None, self._fetch_states)
        if self._group is None or time.time() - self._group_ts > 3600 or \
                any(e not in by_id for e in self._group[:3]):
            self._group = await loop.run_in_executor(None, self._resolve_group, by_id)
            self._group_ts = time.time()
        group = self._group
        roles = self._match_roles(group)
        now = datetime.now(timezone.utc)

        def st(role):
            return by_id.get(roles.get(role)) if role in roles else None

        def val(role):
            s = st(role)
            return None if not s or s.get("state") in BAD else s.get("state")

        def unit(role):
            return ((st(role) or {}).get("attributes") or {}).get("unit_of_measurement")

        def attr(role, key):
            return ((st(role) or {}).get("attributes") or {}).get(key)

        state = val("status")
        running_now = str(state or "").lower() in RUNNING

        # status history (refreshed every 2 min while running, else every 10 min)
        if roles.get("status") and time.time() - self._hist_ts > (120 if running_now else 600):
            try:
                self._hist = await loop.run_in_executor(None, self._fetch_history, roles["status"])
            except Exception as e:
                log.info("history fetch failed: %s", e)
            self._hist_ts = time.time()
        runs, cur = [], None
        for t, hs in self._hist:
            hs = hs.lower()
            if hs in RUNNING:
                cur = cur or [t, None]
            elif hs in PAUSED:
                pass
            elif cur is not None:
                cur[1] = t
                runs.append(cur)
                cur = None
        if cur is not None:
            runs.append(cur)
        last_run = None
        if runs:
            a, b = runs[-1]
            last_run = {"start": a.isoformat(), "end": b.isoformat() if b else None,
                        "minutes": round(((b or now) - a).total_seconds() / 60)}
        run_started = runs[-1][0] if (running_now and runs and runs[-1][1] is None) else None
        recent = [{"t": t.isoformat(), "state": hs} for t, hs in reversed(self._hist[-8:])]

        remaining = _minutes(val("remaining"), unit("remaining"), now)
        total = _minutes(val("total"), unit("total"), now)
        progress = None
        if remaining is not None and total and total > 0:
            progress = round(min(max((total - remaining) / total, 0.0), 1.0) * 100)
        elif remaining and run_started:               # no total-time sensor: elapsed / (elapsed + remaining)
            elapsed = (now - run_started).total_seconds() / 60
            progress = round(elapsed / (elapsed + remaining) * 100) if elapsed >= 0 else None
        finishes_at = (now + timedelta(minutes=remaining)).isoformat() if remaining else None

        err = val("error")
        error = None if (err is None or str(err).lower() in NO_ERROR) else str(err).replace("_", " ")

        def flag(role):
            v = val(role)
            return None if v is None else v in ("on", "true", "locked", "open")

        extras = []
        for ex in self.extras_cfg:
            s = by_id.get(ex.get("entity"))
            if s and s.get("state") not in BAD:
                extras.append({"label": ex.get("label") or ex["entity"], "value": s["state"],
                               "unit": (s.get("attributes") or {}).get("unit_of_measurement") or ""})

        suf = self._suffixes(group)
        discovered = []
        for e in group:
            s = by_id.get(e) or {}
            a = s.get("attributes") or {}
            discovered.append({"entity_id": e, "name": a.get("friendly_name") or e,
                               "state": s.get("state", "unavailable"), "unit": a.get("unit_of_measurement") or ""})

        def withunit(role):
            v = val(role)
            return None if v is None else (f"{v} {unit(role)}" if unit(role) and _num(v) is not None else v)

        def last_event(role):
            s_ = st(role)
            if not s_ or s_.get("state") in BAD:
                return None
            return {"type": str((s_.get("attributes") or {}).get("event_type") or "").replace("_", " ") or None,
                    "at": s_.get("state")}

        return {
            "name":            self.display_name,
            "available":       any((by_id.get(e) or {}).get("state") not in BAD for e in group),
            "state":           state,
            "remaining_min":   round(remaining) if remaining is not None else None,
            "total_min":       round(total) if total is not None else None,
            "progress_pct":    progress,
            "finishes_at":     finishes_at,
            "course":          val("course"),
            "temperature":     withunit("temperature"),
            "spin":            withunit("spin"),
            "rinse":           val("rinse"),
            "soil":            val("soil"),
            "delay_start_min": (round(m) if (m := _minutes(val("delay_start"), unit("delay_start"), now)) else None),
            "delay_end_min":   (round(m) if (m := _minutes(val("delay_end"), unit("delay_end"), now)) else None),
            "appliance_error": error,
            "cycle_count":     (int(c) if (c := _num(val("cycle_count"))) is not None else None),
            "door_open":       flag("door") if attr("door", "device_class") == "door" else None,
            "door":            val("door") if attr("door", "device_class") != "door" else None,
            "child_lock":      flag("child_lock"),
            "remote_start":    flag("remote_start"),
            "powered":         flag("power"),
            "last_notification": last_event("last_notification"),
            "last_error_event": last_event("last_error_event"),
            "energy_wh":       {k: _wh(val(r), unit(r)) for k, r in (
                                   ("today", "energy_today"), ("yesterday", "energy_yesterday"),
                                   ("month", "energy_month"), ("last_month", "energy_last_month"))},
            "operation":       val("operation"),
            "delay_setting_h": _num(val("delay_setting")),
            "energy_kwh":      {k: (round(x, 2) if (x := _kwh(val(r), unit(r))) is not None else None)
                                for k, r in (("today", "energy_today"), ("yesterday", "energy_yesterday"),
                                             ("month", "energy_month"), ("last_month", "energy_last_month"))},
            "last_run":        last_run,
            "recent":          recent,
            "extras":          extras,
            "discovered":      discovered[:100],
            "detected_roles":  roles,
        }
