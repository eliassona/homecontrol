"""
Tesla car via Home Assistant (Tesla Fleet integration).

Reads and controls the car through the entities that Home Assistant's
"Tesla Fleet" (or Teslemetry) integration creates, so HomeControl needs no
Tesla OAuth of its own. Home Assistant wakes the car automatically when a
command is sent.

The snapshot has the same keys as the old devices/tesla_car.py, so the
dashboard car card and the automation rules work unchanged.

config.json example (device id MUST be "tesla_car" for the dashboard/rules):

  "tesla_car": {
    "type": "tesla_car_ha",
    "host": "http://localhost:8123",
    "token": "<long-lived access token>",
    "vehicle_name": "Model Y",
    "poll_interval": 30,
    "entities": {
      "battery_level":  "sensor.model_y_battery_level",
      "charge_state":   "sensor.model_y_charging",
      "charge_switch":  "switch.model_y_charge",
      "charge_cable":   "binary_sensor.model_y_charge_cable",
      "charge_limit":   "number.model_y_charge_limit",
      "charge_current": "number.model_y_charge_current",
      "charger_power":  "sensor.model_y_charger_power",
      "time_to_full":   "sensor.model_y_time_to_full_charge",
      "battery_range":  "sensor.model_y_battery_range"
    }
  }

Required roles: battery_level, charge_state, charge_switch.
Optional roles: charge_cable, charge_limit, charge_current, charger_power,
  charger_voltage, time_to_full, energy_added, battery_range, inside_temp,
  outside_temp, climate, locked, odometer, status, wake (button entity).

command() supports:
  start_charging
  stop_charging
  set_charge_limit    params: {percent}
  set_charge_current  params: {amps}
  wake
"""

import asyncio
import logging
from typing import Optional

from devices.registry import BaseDevice
from devices.home_assistant import _ha_request

log = logging.getLogger("tesla_ha")

BAD = (None, "", "unavailable", "unknown")
REQUIRED = ("battery_level", "charge_state", "charge_switch")

CHARGE_STATE_LABELS = {
    "charging":     "Charging",
    "starting":     "Starting",
    "stopped":      "Stopped",
    "complete":     "Complete",
    "disconnected": "Disconnected",
    "no_power":     "NoPower",
}


class TeslaCarHA(BaseDevice):
    device_type = "tesla_car"

    def __init__(
        self,
        host: str,
        token: str,
        entities: dict,
        vehicle_name: str = "Tesla",
        poll_interval: int = 30,
        **_extra,
    ):
        super().__init__()
        self.host = host.rstrip("/")
        if not self.host.startswith("http"):
            self.host = "http://" + self.host
        self.token = token
        self.vehicle_name = vehicle_name
        self.poll_interval = poll_interval
        self.entities = {k: v for k, v in (entities or {}).items() if v}
        missing = [r for r in REQUIRED if r not in self.entities]
        if missing:
            raise ValueError(f"tesla_car_ha: missing required entities: {missing}")
        self._wanted = set(self.entities.values())

    # ── Polling ──────────────────────────────────────────────────────────────

    def _fetch_states(self) -> dict:
        all_states = _ha_request(self.host, self.token, "/api/states")
        if not isinstance(all_states, list):
            return {}
        return {s["entity_id"]: s for s in all_states if s.get("entity_id") in self._wanted}

    async def snapshot(self) -> dict:
        loop = asyncio.get_event_loop()
        by_id = await loop.run_in_executor(None, self._fetch_states)
        ents = self.entities

        def raw(role) -> Optional[dict]:
            eid = ents.get(role)
            return by_id.get(eid) if eid else None

        def val(role) -> Optional[str]:
            st = raw(role)
            if not st:
                return None
            s = st.get("state")
            return None if s in BAD else s

        def unit(role) -> Optional[str]:
            st = raw(role)
            return ((st or {}).get("attributes") or {}).get("unit_of_measurement")

        def fnum(role) -> Optional[float]:
            v = val(role)
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None

        def on(role) -> Optional[bool]:
            v = val(role)
            return None if v is None else v in ("on", "true", "open", "locked")

        battery = fnum("battery_level")
        if battery is None:
            raise ConnectionError(
                f"Tesla battery entity '{ents['battery_level']}' unavailable in Home Assistant")

        cs_raw = (val("charge_state") or "unknown").lower()
        charging = cs_raw in ("charging", "starting")

        cable = on("charge_cable")
        plugged_in = cable if cable is not None else cs_raw not in ("disconnected", "unknown")

        # Range → km
        rng = fnum("battery_range")
        if rng is not None and unit("battery_range") == "mi":
            rng *= 1.60934

        # Time to full → minutes
        ttf = fnum("time_to_full")
        if ttf is not None:
            u = unit("time_to_full")
            if u == "min":
                minutes = int(round(ttf))
            elif u == "s":
                minutes = int(round(ttf / 60))
            else:                      # hours (default for the HA Tesla integrations)
                minutes = int(round(ttf * 60))
        else:
            minutes = 0

        power = fnum("charger_power")
        if power is not None and unit("charger_power") == "W":
            power /= 1000.0

        status = on("status")   # binary_sensor "Status": on = awake/online

        return {
            "vehicle_name":     self.vehicle_name,
            "battery_pct":      battery,
            "battery_range_km": round(rng, 1) if rng is not None else None,
            "charge_state":     CHARGE_STATE_LABELS.get(cs_raw, cs_raw.capitalize()),
            "charging":         charging,
            "charge_rate_kw":   round(power, 2) if power is not None else 0,
            "charge_limit_pct": fnum("charge_limit"),
            "charge_current_a": fnum("charge_current"),
            "charger_voltage":  fnum("charger_voltage"),
            "energy_added_kwh": fnum("energy_added"),
            "minutes_to_full":  minutes,
            "plugged_in":       bool(plugged_in),
            "inside_temp_c":    fnum("inside_temp"),
            "outside_temp_c":   fnum("outside_temp"),
            "climate_on":       bool(on("climate")),
            "locked":           on("locked"),
            "odometer_km":      fnum("odometer"),
            "asleep":           (status is False) if status is not None else None,
        }

    # ── Commands ─────────────────────────────────────────────────────────────

    async def _call(self, domain: str, service: str, data: dict) -> None:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            None, _ha_request, self.host, self.token,
            f"/api/services/{domain}/{service}", "POST", data)

    async def command(self, cmd: str, params: dict) -> dict:
        params = params or {}
        ents = self.entities

        if cmd == "start_charging":
            await self._call("switch", "turn_on", {"entity_id": ents["charge_switch"]})
            return {"ok": True}

        if cmd == "stop_charging":
            await self._call("switch", "turn_off", {"entity_id": ents["charge_switch"]})
            return {"ok": True}

        if cmd == "set_charge_limit":
            eid = ents.get("charge_limit")
            if not eid:
                raise ValueError("No 'charge_limit' entity configured")
            pct = int(params.get("percent", 80))
            await self._call("number", "set_value", {"entity_id": eid, "value": pct})
            return {"ok": True, "limit": pct}

        if cmd == "set_charge_current":
            eid = ents.get("charge_current")
            if not eid:
                raise ValueError("No 'charge_current' entity configured")
            amps = int(params.get("amps", 16))
            await self._call("number", "set_value", {"entity_id": eid, "value": amps})
            return {"ok": True, "amps": amps}

        if cmd == "wake":
            eid = ents.get("wake")
            if not eid:
                raise ValueError("No 'wake' button entity configured")
            await self._call("button", "press", {"entity_id": eid})
            return {"ok": True}

        raise NotImplementedError(f"Unknown command '{cmd}'")
