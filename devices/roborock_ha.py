"""
Roborock robot vacuum (e.g. Saros 20) via Home Assistant's Roborock integration.

Read-only: shows state, battery, the current/last clean, consumables, mop/dock status and anything else the
integration exposes. Entities are auto-detected from the vacuum's name, so usually no entity IDs are needed.

config.json:

  "saros20": {
    "type": "roborock_ha",
    "host": "http://192.168.1.175:8123",
    "token": "<long-lived access token>",
    "name": "Saros 20",                    // label on the dashboard
    "poll_interval": 30,

    // all optional:
    "vacuum_entity": "vacuum.saros_20",    // needed only if you have several vacuums
    "dock_device_name": "Saros 20 Dock",   // default: "<vacuum device name> Dock"
    "entities": { "battery": "sensor.my_custom_battery" },     // override a detected role
    "extras": [ { "label": "Clean water", "entity": "sensor.saros_20_clean_water" } ]
  }

The vacuum and its dock are separate devices in Home Assistant. The plugin asks Home Assistant (template API,
device_entities) which entities belong to each, and shows ALL dock values in a "Dock" section, so no entity names have to
be known in advance. If that lookup fails it falls back to entities whose id starts with the vacuum's name.

snapshot() also returns `discovered`: every entity belonging to this vacuum (id, name, state, unit), which the
dashboard shows under "All values" so missing ones can be promoted via `entities` / `extras`.
"""

import asyncio
import logging
import os
import re
import time
from typing import Optional

from devices.registry import BaseDevice
from devices.home_assistant import _ha_request

log = logging.getLogger("roborock_ha")

BAD = (None, "", "unavailable", "unknown")
NO_ERROR = ("none", "no_error", "ok", "no error")

# role -> candidate entity ids ({p} = vacuum name prefix, e.g. "saros_20")
CANDIDATES = {
    "battery":        ["sensor.{p}_battery"],
    "status":         ["sensor.{p}_status"],
    "error":          ["sensor.{p}_vacuum_error", "sensor.{p}_error"],
    "cleaning_area":  ["sensor.{p}_cleaning_area"],
    "cleaning_time":  ["sensor.{p}_cleaning_time"],
    "total_area":     ["sensor.{p}_total_cleaning_area"],
    "total_time":     ["sensor.{p}_total_cleaning_time"],
    "cleaning_count": ["sensor.{p}_cleaning_count"],
    "last_begin":     ["sensor.{p}_last_clean_begin"],
    "last_end":       ["sensor.{p}_last_clean_end"],
    "current_room":   ["sensor.{p}_current_room"],
    "main_brush":     ["sensor.{p}_main_brush_time_left"],
    "side_brush":     ["sensor.{p}_side_brush_time_left"],
    "filter":         ["sensor.{p}_filter_time_left"],
    "sensor_dirty":   ["sensor.{p}_sensor_time_left", "sensor.{p}_sensor_dirty_time_left"],
    "mop_drying":     ["sensor.{p}_mop_drying_remaining_time"],
    "dock_status":    ["sensor.{p}_dock_error", "sensor.{p}_dock_status"],
    "mop_attached":   ["binary_sensor.{p}_mop_attached"],
    "water_box":      ["binary_sensor.{p}_water_box_attached"],
    "water_shortage": ["binary_sensor.{p}_water_shortage"],
    "mop_intensity":  ["select.{p}_mop_intensity"],
    "mop_mode":       ["select.{p}_mop_mode"],
}

CONSUMABLES = [("main_brush", "Main brush"), ("side_brush", "Side brush"),
               ("filter", "Filter"), ("sensor_dirty", "Sensors")]


def _num(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _to_hours(x: Optional[float], unit: Optional[str], default: str = "h") -> Optional[float]:
    if x is None:
        return None
    u = (unit or default).lower()
    return {"s": x / 3600, "sec": x / 3600, "min": x / 60, "h": x, "d": x * 24}.get(u, x)


def _to_minutes(x: Optional[float], unit: Optional[str], default: str = "s") -> Optional[float]:
    h = _to_hours(x, unit, default)
    return None if h is None else h * 60


def _on(state) -> Optional[bool]:
    if state in BAD:
        return None
    return state == "on"


class RoborockHA(BaseDevice):
    device_type = "vacuum"

    def __init__(self, host: str, token: str, name: str = "Robot vacuum",
                 vacuum_entity: Optional[str] = None, entities: Optional[dict] = None,
                 extras: Optional[list] = None, dock_device_name: Optional[str] = None,
                 poll_interval: int = 30, **_extra):
        super().__init__()
        self.host = host.rstrip("/")
        if not self.host.startswith("http"):
            self.host = "http://" + self.host
        self.token = token
        self.display_name = name
        self.vacuum_entity = vacuum_entity
        self.overrides = {k: v for k, v in (entities or {}).items() if v}
        self.extras_cfg = extras or []
        self.dock_device_name = dock_device_name
        self._groups = None            # {'vacuum': [...], 'dock': [...]} from Home Assistant's device registry
        self._groups_ts = 0.0
        self.poll_interval = poll_interval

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

    def _lookup_groups(self, veid: str) -> Optional[dict]:
        """Which entities belong to the vacuum device and to its dock device (via HA's template API)."""
        if not re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", veid):
            return None
        dock_name = (self.dock_device_name or "").replace("'", "")
        tpl = ("{% set d = device_id('" + veid + "') %}"
               "{% set n = (device_attr(d, 'name_by_user') or device_attr(d, 'name')) if d else none %}"
               "{% set dn = '" + dock_name + "' if '" + dock_name + "' else ((n ~ ' Dock') if n else none) %}"
               "{% set k = device_id(dn) if dn else none %}"
               "{{ {'vacuum': (device_entities(d) | list) if d else [], "
               "'dock': (device_entities(k) | list) if k else []} | tojson }}")
        try:
            res = _ha_request(self.host, self.token, "/api/template", "POST", {"template": tpl})
            if isinstance(res, dict) and isinstance(res.get("vacuum"), list):
                return res
        except Exception as e:
            log.info("device lookup via template API failed (%s) — falling back to name matching", e)
        return None

    def _resolve_vacuum(self, by_id: dict) -> str:
        if self.vacuum_entity:
            if self.vacuum_entity not in by_id:
                raise ConnectionError(f"Vacuum entity '{self.vacuum_entity}' not found in Home Assistant")
            return self.vacuum_entity
        vacs = sorted(e for e in by_id if e.startswith("vacuum."))
        if len(vacs) == 1:
            return vacs[0]
        if not vacs:
            raise ConnectionError("No vacuum.* entity found in Home Assistant (is the Roborock integration set up?)")
        raise ConnectionError(f"Several vacuums found {vacs}: set 'vacuum_entity' in the config")

    async def snapshot(self) -> dict:
        loop = asyncio.get_event_loop()
        by_id = await loop.run_in_executor(None, self._fetch_states)
        veid = self._resolve_vacuum(by_id)
        vac = by_id[veid]
        vattrs = vac.get("attributes") or {}
        prefix = veid.split(".", 1)[1]

        # resolve roles: config override > first existing candidate
        roles = {}
        for role, pats in CANDIDATES.items():
            eid = self.overrides.get(role)
            if not eid:
                eid = next((p.format(p=prefix) for p in pats if p.format(p=prefix) in by_id), None)
            if eid and eid in by_id:
                roles[role] = eid

        def st(role) -> Optional[dict]:
            return by_id.get(roles.get(role)) if role in roles else None

        def val(role):
            s = st(role)
            return None if not s or s.get("state") in BAD else s.get("state")

        def unit(role):
            s = st(role)
            return ((s or {}).get("attributes") or {}).get("unit_of_measurement")

        def fnum(role):
            return _num(val(role))

        state = vac.get("state")
        battery = fnum("battery")
        if battery is None:
            battery = _num(vattrs.get("battery_level"))

        err = val("error")
        error = None if (err is None or str(err).lower() in NO_ERROR) else str(err).replace("_", " ")

        consumables = []
        for key, label in CONSUMABLES:
            h = _to_hours(fnum(key), unit(key), "h")
            if h is not None:
                consumables.append({"key": key, "label": label, "hours_left": round(h, 1)})

        extras = []
        for ex in self.extras_cfg:
            s = by_id.get(ex.get("entity"))
            if s and s.get("state") not in BAD:
                extras.append({"label": ex.get("label") or ex["entity"], "value": s["state"],
                               "unit": (s.get("attributes") or {}).get("unit_of_measurement") or ""})

        # which entities belong to the vacuum device and to its dock device (refreshed hourly)
        if self._groups is None or time.time() - self._groups_ts > 3600:
            grp = await loop.run_in_executor(None, self._lookup_groups, veid)
            if grp is not None or self._groups is None:
                self._groups = grp or {}
            self._groups_ts = time.time()
        grp = self._groups or {}
        vac_set, dock_set = set(grp.get("vacuum", [])), set(grp.get("dock", []))
        if not vac_set:      # fallback: by name prefix
            vac_set = {e for e in by_id if e == veid or e.split(".", 1)[1].startswith(prefix + "_")} - dock_set
            dock_set = dock_set or {e for e in vac_set if e.split(".", 1)[1].startswith(prefix + "_dock")}
            vac_set -= dock_set

        def entry(eid):
            s_ = by_id.get(eid) or {}
            a = s_.get("attributes") or {}
            return {"entity_id": eid, "name": a.get("friendly_name") or eid, "state": s_.get("state", "unavailable"),
                    "unit": a.get("unit_of_measurement") or ""}

        discovered = [dict(entry(e), group="vacuum") for e in sorted(vac_set) if e in by_id] + \
                     [dict(entry(e), group="dock") for e in sorted(dock_set) if e in by_id]

        # dock section: every value of the dock device (buttons/images/updates are not values)
        dock_entities = [entry(e) for e in sorted(dock_set)
                         if e in by_id and e.split(".", 1)[0] in ("sensor", "binary_sensor", "select", "switch", "number")]
        if dock_entities:
            common = os.path.commonprefix([d["name"] for d in dock_entities]) if len(dock_entities) > 1 else ""
            cut = common.rfind(" ") + 1 if common else 0
            for d in dock_entities:
                d["short"] = (d["name"][cut:] or d["name"]) if cut > 3 else d["name"]

        return {
            "name":            self.display_name,
            "vacuum_entity":   veid,
            "available":       state not in ("unavailable", None),
            "state":           state,
            "fan_speed":       vattrs.get("fan_speed"),
            "battery_pct":     battery,
            "status":          val("status"),
            "vacuum_error":   error,
            "dock_status":     val("dock_status"),
            "current_room":    val("current_room"),
            "cleaning_area":   fnum("cleaning_area"),
            "cleaning_area_unit": unit("cleaning_area") or "m²",
            "cleaning_minutes": (round(m) if (m := _to_minutes(fnum("cleaning_time"), unit("cleaning_time"), "s")) is not None else None),
            "total_area":      fnum("total_area"),
            "total_hours":     (round(h, 1) if (h := _to_hours(fnum("total_time"), unit("total_time"), "h")) is not None else None),
            "cleaning_count":  (int(c) if (c := fnum("cleaning_count")) is not None else None),
            "last_clean_begin": val("last_begin"),
            "last_clean_end":  val("last_end"),
            "consumables":     consumables,
            "mop": {
                "attached":       _on(val("mop_attached")),
                "water_box":      _on(val("water_box")),
                "water_shortage": _on(val("water_shortage")),
                "drying_minutes": (round(m) if (m := _to_minutes(fnum("mop_drying"), unit("mop_drying"), "min")) is not None else None),
                "intensity":      val("mop_intensity"),
                "mode":           val("mop_mode"),
            },
            "extras":          extras,
            "dock_entities":   dock_entities[:30],
            "discovered":      discovered[:100],
            "detected_roles":  sorted(roles),
        }
