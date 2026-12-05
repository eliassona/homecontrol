"""
Tesla Wall Connector Gen 3 device plugin.

Local REST API — no authentication required.
Endpoint: http://<host>/api/1/vitals

config.json keys:
  host          IP address of the Wall Connector
  poll_interval Seconds between polls (default: 10)

Charging state is derived from contactor_closed + phase currents rather than
the raw evse_state code, because the code table is not reliably documented
(an idle, plugged-in charger was observed reporting evse_state 9).
The raw evse_state is still returned so you can build a proper table later.
"""

import asyncio
import json
import urllib.request
import urllib.error
from devices.registry import BaseDevice


# Only codes seen/confirmed should go here. Add new ones as you observe them
# (e.g. log evse_state during a real charge session).
EVSE_STATES = {}


def _fetch(host: str) -> dict:
    url = f"http://{host}/api/1/vitals"
    req = urllib.request.Request(url, headers={"User-Agent": "HomeControl/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.URLError as e:
        raise ConnectionError(f"Cannot reach Tesla Wall Connector at {url}: {e}")


class TeslaWallConnector(BaseDevice):
    device_type = "ev_charger"

    def __init__(self, host: str, poll_interval: int = 10):
        super().__init__()
        self.host          = host
        self.poll_interval = poll_interval

    async def snapshot(self) -> dict:
        loop = asyncio.get_event_loop()
        raw  = await loop.run_in_executor(None, _fetch, self.host)

        def f(key):
            return raw.get(key)

        evse_state = f("evse_state") or 0

        i_a = f("currentA_a") or 0
        i_b = f("currentB_a") or 0
        i_c = f("currentC_a") or 0
        grid_v = f("grid_v") or 0
        total_current = i_a + i_b + i_c

        contactor_closed  = bool(f("contactor_closed"))
        vehicle_connected = bool(f("vehicle_connected"))

        # Charging = contactor closed AND current actually flowing
        charging = contactor_closed and total_current > 0.5
        power_w  = round(total_current * grid_v) if charging else 0

        # State label that doesn't depend on the evse_state code table
        if charging:
            state_str = "Charging"
        elif vehicle_connected:
            state_str = "Connected"
        else:
            state_str = "Ready"

        # Session duration
        session_s = f("session_s") or 0
        h = session_s // 3600
        m = (session_s % 3600) // 60
        session_str = f"{h}h {m}m" if h else (f"{m}m" if m else "—")

        return {
            # Status
            "evse_state":        evse_state,
            "evse_state_str":    state_str,
            "evse_state_known":  EVSE_STATES.get(evse_state),
            "vehicle_connected": vehicle_connected,
            "contactor_closed":  contactor_closed,
            "charging":          charging,
            "current_alerts":    f("current_alerts") or [],

            # Power
            "power_w":           power_w,
            "vehicle_current_a": f("vehicle_current_a") or 0,
            "current_a_a":       i_a,
            "current_b_a":       i_b,
            "current_c_a":       i_c,
            "grid_v":            grid_v,
            "grid_hz":           f("grid_hz"),

            # Session
            "session_energy_wh": f("session_energy_wh") or 0,
            "session_s":         session_s,
            "session_str":       session_str,

            # Temperatures
            "pcba_temp_c":       f("pcba_temp_c"),
            "handle_temp_c":     f("handle_temp_c"),
            "mcu_temp_c":        f("mcu_temp_c"),

            # Uptime
            "uptime_s":          f("uptime_s"),
        }
