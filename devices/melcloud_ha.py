"""
Mitsubishi Electric heat pump (MELCloud Home) via Home Assistant.

Auto-detected: the plugin finds the climate entity (the only climate.* entity, or the one whose device manufacturer is
Mitsubishi) and asks Home Assistant (template API: device_entities) which other entities belong to the same device
(standby switch, energy / room-temperature sensors, overheat / frost protection ...).

snapshot() returns:
  hvac_mode, hvac_modes, hvac_action, current_temp_c, target_temp_c, min_temp_c, max_temp_c, temp_step,
  fan_mode, preset_mode, standby {entity_id, on} | None, energy [{label, value, unit}],
  protections [{label, state}], discovered [...]  (every entity of the device)

command() supports:
  set_temperature   params: {temperature}        (clamped to the unit's min/max, rounded to its step)
  set_hvac_mode     params: {mode}               (one of hvac_modes)
  set_standby       params: {on: bool}

config.json:

  "stairs_hp": {
    "type": "melcloud_ha",
    "host": "http://192.168.1.175:8123",
    "token": "<long-lived access token>",
    "name": "Stairs",
    "poll_interval": 30,

    // all optional:
    "climate_entity": "climate.stairs",         // needed only if several climate entities exist
    "entities": { "standby": "switch.stairs_standby", "energy": "sensor.stairs_energy_consumed_monthly" }
  }

The price-based set point automation lives in api/heatpump_rules.py (rule type "heatpump_price_rule").
"""

import asyncio
import logging
import re
from typing import Optional

from devices.registry import BaseDevice
from devices.home_assistant import _ha_request

log = logging.getLogger("melcloud_ha")

BAD = (None, "", "unavailable", "unknown")


def _num(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class MelcloudHA(BaseDevice):
    device_type = "heatpump"

    def __init__(self, host: str, token: str, name: str = "Heat pump", climate_entity: Optional[str] = None,
                 entities: Optional[dict] = None, poll_interval: int = 30, **_extra):
        super().__init__()
        self.host = host.rstrip("/")
        if not self.host.startswith("http"):
            self.host = "http://" + self.host
        self.token = token
        self.display_name = name
        self.climate_entity = climate_entity
        self.overrides = {k: v for k, v in (entities or {}).items() if v}
        self.poll_interval = poll_interval
        self._group: Optional[list] = None
        self._climate: Optional[str] = None
        self._group_ts = 0.0
        self._attrs: dict = {}          # last climate attributes (for validating commands)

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

    def _manufacturer(self, eid: str) -> str:
        try:
            r = self._template("{{ (device_attr('" + eid + "', 'manufacturer') or '') | tojson }}")
            return r if isinstance(r, str) else ""
        except Exception:
            return ""

    def _resolve(self, by_id: dict):
        climate = self.climate_entity
        if climate:
            if climate not in by_id:
                raise ConnectionError(f"Climate entity '{climate}' not found in Home Assistant")
        else:
            cands = sorted(e for e in by_id if e.startswith("climate."))
            if not cands:
                raise ConnectionError("No climate.* entity found in Home Assistant (is the MELCloud integration set up?)")
            if len(cands) == 1:
                climate = cands[0]
            else:
                mit = [e for e in cands if "mitsubishi" in self._manufacturer(e).lower()]
                if len(mit) != 1:
                    raise ConnectionError(f"Several climate entities found {cands}: set 'climate_entity' in the config")
                climate = mit[0]
        group = []
        if re.fullmatch(r"climate\.[a-z0-9_]+", climate):
            try:
                res = self._template("{% set d = device_id('" + climate + "') %}"
                                     "{{ (device_entities(d) | list if d else []) | tojson }}")
                group = [e for e in res if e in by_id] if isinstance(res, list) else []
            except Exception as e:
                log.info("device lookup via template API failed (%s) — falling back to name prefix", e)
        if not group:                                           # fallback: entities that start with the climate name
            pre = climate.split(".", 1)[1] + "_"
            group = [e for e in by_id if e == climate or e.split(".", 1)[1].startswith(pre)]
        if climate not in group:
            group.append(climate)
        return climate, sorted(group)

    # ── Snapshot ─────────────────────────────────────────────────────────────

    async def snapshot(self) -> dict:
        import time
        loop = asyncio.get_event_loop()
        by_id = await loop.run_in_executor(None, self._fetch_states)
        if self._group is None or time.time() - self._group_ts > 3600 or self._climate not in by_id:
            self._climate, self._group = await loop.run_in_executor(None, self._resolve, by_id)
            self._group_ts = time.time()
            log.info("MELCloud: climate=%s, %d entities", self._climate, len(self._group))

        cs = by_id.get(self._climate) or {}
        a = cs.get("attributes") or {}
        self._attrs = a
        state = cs.get("state")

        standby = None
        energy, protections, room_temp = [], [], None
        discovered = []
        for eid in self._group:
            s = by_id.get(eid) or {}
            at = s.get("attributes") or {}
            st = s.get("state", "unavailable")
            dom, obj = eid.split(".", 1)
            fname = at.get("friendly_name") or eid
            discovered.append({"entity_id": eid, "name": fname, "state": st, "unit": at.get("unit_of_measurement") or ""})
            ok = st not in BAD
            low = (obj + " " + fname).lower()
            if dom == "switch" and ("standby" in low or eid == self.overrides.get("standby")):
                standby = {"entity_id": eid, "on": (st == "on") if ok else None}
            elif dom == "sensor" and ok:
                unit = at.get("unit_of_measurement") or ""
                if at.get("device_class") == "energy" or unit.lower() in ("kwh", "wh", "mwh") or eid == self.overrides.get("energy"):
                    energy.append({"label": fname, "value": _num(st) if _num(st) is not None else st, "unit": unit})
                elif at.get("device_class") == "temperature" and "room" in low:
                    room_temp = _num(st)
            elif dom == "binary_sensor" and ("overheat" in low or "frost" in low):
                protections.append({"label": fname, "state": st if ok else "unknown"})
        if self.overrides.get("standby") and standby is None and self.overrides["standby"] in by_id:
            s = by_id[self.overrides["standby"]]
            standby = {"entity_id": self.overrides["standby"], "on": s.get("state") == "on"}

        cur = _num(a.get("current_temperature"))
        return {
            "name":           self.display_name,
            "climate_entity": self._climate,
            "available":      state not in BAD,
            "hvac_mode":      state if state not in BAD else None,
            "hvac_modes":     list(a.get("hvac_modes") or []),
            "hvac_action":    a.get("hvac_action"),
            "current_temp_c": cur if cur is not None else room_temp,
            "target_temp_c":  _num(a.get("temperature")),
            "min_temp_c":     _num(a.get("min_temp")),
            "max_temp_c":     _num(a.get("max_temp")),
            "temp_step":      _num(a.get("target_temp_step")) or 0.5,
            "fan_mode":       a.get("fan_mode"),
            "preset_mode":    a.get("preset_mode"),
            "standby":        standby,
            "energy":         energy,
            "protections":    protections,
            "discovered":     discovered[:100],
        }

    # ── Commands ─────────────────────────────────────────────────────────────

    async def _call(self, domain: str, service: str, data: dict) -> None:
        await asyncio.get_event_loop().run_in_executor(
            None, _ha_request, self.host, self.token, f"/api/services/{domain}/{service}", "POST", data)

    async def command(self, cmd: str, params: dict) -> dict:
        params = params or {}
        if not self._climate:
            raise ConnectionError("Heat pump not discovered yet — try again in a few seconds")
        a = self._attrs

        if cmd == "set_temperature":
            t = _num(params.get("temperature"))
            if t is None:
                raise ValueError("set_temperature requires 'temperature'")
            step = _num(a.get("target_temp_step")) or 0.5
            lo, hi = _num(a.get("min_temp")), _num(a.get("max_temp"))
            t = round(round(t / step) * step, 2)
            if lo is not None:
                t = max(t, lo)
            if hi is not None:
                t = min(t, hi)
            await self._call("climate", "set_temperature", {"entity_id": self._climate, "temperature": t})
            return {"ok": True, "temperature": t}

        if cmd == "set_hvac_mode":
            mode = params.get("mode")
            if mode not in (a.get("hvac_modes") or []):
                raise ValueError(f"mode must be one of {a.get('hvac_modes')}")
            await self._call("climate", "set_hvac_mode", {"entity_id": self._climate, "hvac_mode": mode})
            return {"ok": True, "mode": mode}

        if cmd == "set_standby":
            eid = (self._last_snapshot.get("standby") or {}).get("entity_id") or self.overrides.get("standby")
            if not eid:
                raise ValueError("No standby switch found for this heat pump")
            await self._call("switch", "turn_on" if params.get("on") else "turn_off", {"entity_id": eid})
            return {"ok": True}

        raise NotImplementedError(f"Unknown command '{cmd}'")
