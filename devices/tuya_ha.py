"""
Tuya devices via Home Assistant: motion-controlled lights and plugs that always run on a timer.

It listens to Home Assistant over a WebSocket (devices/ha_ws.py), so a state change reaches HomeControl within
milliseconds. The REST poll (poll_interval) only keeps the picture in sync and repairs anything that was missed.

MOTION LIGHT  ("motion_lights")
  Motion  -> the light is switched on at once and stays on while there is motion;
  no motion for hold_minutes (default 5) -> it is switched off. New motion cancels the countdown.
  - If the light was already on when the motion started (somebody switched it on by hand) it is left alone.
  - If someone switches the light off by hand the countdown is cancelled; new motion switches it on again.
  - max_on_minutes (default 60): safety net if the motion sensor gets stuck on.
  - One motion light can switch SEVERAL lights together ("extra_light_devices": other lights that follow the same motion
    and the same countdown). Each light is handled on its own: one that was already on by hand is left alone.
  - Multiple motion sensors can also be linked ("extra_motion_devices" / "extra_motion_entities"): if ANY sensor detects
    motion, all linked lights turn on and stay on until ALL sensors report no motion for hold_minutes.
  - The dashboard has an Auto switch per motion light.

TIMED PLUG  ("timed_plugs")   e.g. a drying cabinet
  The plug always runs on a timer:
  - started from the dashboard with a duration (presets_minutes, default 1 / 2 / 3 / 4 / 6 h), can be extended or stopped;
  - if it gets switched on in any other way (Tuya app, button on the plug) a default timer of default_minutes is
    added at once ("adopted");
  - no timer can be longer than max_minutes from now;
  - at the end the plug is switched off; if Home Assistant does not answer it keeps trying until it works.
  Timers and motion-light countdowns are stored in tuya_state.json, so a restart of HomeControl changes nothing.

config.json:

  "tuya": {
    "type": "tuya_ha",
    "host": "http://192.168.1.175:8123",
    "token": "<long-lived access token>",
    "name": "Tuya",
    "poll_interval": 30,
    "motion_lights": [
      { "id": "closet", "name": "Walk-in closet",
        "motion_device": "Motion Sensor Walk In Closet",      // device names as shown in Home Assistant
        "light_device": "Light Walk In Closet",
        "extra_light_devices": ["Light Left", "Light Right"],  // optional: switched together with it
        "hold_minutes": 5 }
    ],
    "timed_plugs": [
      { "id": "torkskap", "name": "Torkskåp", "device": "Torkskåp",
        "default_minutes": 180, "max_minutes": 480, "presets_minutes": [60, 120, 180, 240, 360] }
    ]
  }

Entities are found from the device names. If the wrong one is picked, name it: "motion_entity", "light_entity" (motion
lights; "extra_light_entities": [...] for the extra lights) or "switch_entity" (timed plugs). Every entity of each device is listed under "All values" on the dashboard.

command():
  timer_start    {plug, minutes}    start (or restart) the timer and switch the plug on
  timer_extend   {plug, minutes}    add time to a running timer
  timer_off      {plug}             switch off and clear the timer
  motion_auto    {light, enabled}   switch the motion automation of a light on / off
"""

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from devices.registry import BaseDevice
from devices.home_assistant import _ha_request
from devices.ha_ws import HAWebSocket

log = logging.getLogger("tuya_ha")

BAD = (None, "", "unavailable", "unknown")
MOTION_ON = {"on", "pir", "detected", "motion", "occupied", "true", "active", "1"}
MOTION_OFF = {"off", "none", "clear", "false", "not_detected", "unoccupied", "inactive", "0", "no_motion"}
SKIP_SWITCH = ("child", "lock", "backlight", "led", "indicator", "light_mode")


def _num(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _motion_value(state) -> Optional[bool]:
    s = str(state).lower()
    return True if s in MOTION_ON else False if s in MOTION_OFF else None


def _iso(ts: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(ts).isoformat(timespec="seconds") if ts else None


class TuyaHA(BaseDevice):
    device_type = "tuya"

    def __init__(self, host: str, token: str, name: str = "Tuya", motion_lights: Optional[list] = None,
                 timed_plugs: Optional[list] = None, poll_interval: int = 30, verify_ssl: bool = True, **_extra):
        super().__init__()
        self.host = host.rstrip("/")
        if not self.host.startswith("http"):
            self.host = "http://" + self.host
        self.token = token
        self.display_name = name
        self.poll_interval = poll_interval
        self.verify_ssl = verify_ssl
        self._state_path = Path(__file__).parent.parent / "tuya_state.json"
        saved = self._load()

        self._lights: dict = {}
        for c in motion_lights or []:
            lid = c.get("id") or re.sub(r"\W+", "_", c.get("name", "light").lower())
            s = (saved.get("lights") or {}).get(lid, {})
            self._lights[lid] = {
                "id": lid, "cfg": c, "name": c.get("name", lid),
                "hold_s": float(c.get("hold_minutes", 5)) * 60, "max_on_s": float(c.get("max_on_minutes", 60)) * 60,
                "motion_entity": c.get("motion_entity"), "motions": [], "motion_states": {},
                "light_entity": c.get("light_entity"), "lights": [],
                "battery_entity": None, "power_entity": None, "entities": [],
                "auto": bool(s.get("auto", True)), "owned": set(s["owned"]) if isinstance(s.get("owned"), list) else ({"*"} if s.get("owned") else set()),
                "off_at": s.get("off_at"),
                "motion": None, "motion_since": None, "task": None}
        self._plugs: dict = {}
        for c in timed_plugs or []:
            pid = c.get("id") or re.sub(r"\W+", "_", c.get("name", "plug").lower())
            s = (saved.get("plugs") or {}).get(pid, {})
            default = float(c.get("default_minutes", 180))
            self._plugs[pid] = {
                "id": pid, "cfg": c, "name": c.get("name", pid), "default_min": default,
                "max_min": max(float(c.get("max_minutes", 480)), default),
                "presets": [int(x) for x in c.get("presets_minutes", [60, 120, 180, 240, 360])],
                "entity": c.get("switch_entity"), "entities": [],
                "off_at": s.get("off_at"), "minutes": s.get("minutes"), "adopted": bool(s.get("adopted", False)),
                "task": None}

        self._states: dict = {}                  # entity_id -> {"state", "attributes", "last_changed"}
        self._watched: set = set()
        self._resolved_ts = 0.0
        self._ws: Optional[HAWebSocket] = None
        self._ws_task: Optional[asyncio.Task] = None
        self._bg: set = set()
        self._retry_s = 15.0                     # pause between attempts to switch a plug off

    # ── persistence ──────────────────────────────────────────────────────────

    def _load(self) -> dict:
        try:
            return json.loads(self._state_path.read_text()).get(self.display_name, {})
        except Exception:
            return {}

    def _save(self):
        data = {}
        try:
            data = json.loads(self._state_path.read_text())
        except Exception:
            pass
        data[self.display_name] = {
            "lights": {k: {"auto": v["auto"], "owned": sorted(v["owned"]), "off_at": v["off_at"]} for k, v in self._lights.items()},
            "plugs": {k: {"off_at": v["off_at"], "minutes": v["minutes"], "adopted": v["adopted"]} for k, v in self._plugs.items()}}
        try:
            self._state_path.write_text(json.dumps(data, indent=1))
        except Exception as e:
            log.warning("could not save tuya state: %s", e)

    # ── Home Assistant access ────────────────────────────────────────────────

    def _fetch_states(self) -> dict:
        if self.token.strip() in ("", "xxx", "PASTE_YOUR_HA_TOKEN"):
            raise ConnectionError("No real Home Assistant token set for this device (long-lived access token in config.json)")
        try:
            rows = _ha_request(self.host, self.token, "/api/states")
        except ConnectionError as e:
            if "401" in str(e):
                raise ConnectionError("Home Assistant rejected the token (401 Unauthorized)") from e
            raise
        return {s["entity_id"]: s for s in rows if isinstance(s, dict) and "entity_id" in s} if isinstance(rows, list) else {}

    def _device_entities(self, name: str) -> list:
        arg = (name or "").replace("'", "")
        try:
            res = _ha_request(self.host, self.token, "/api/template", "POST",
                              {"template": "{% set d = device_id('" + arg + "') %}"
                                           "{{ (device_entities(d) | list if d else []) | tojson }}"})
            return res if isinstance(res, list) else []
        except Exception as e:
            log.info("device lookup for '%s' failed: %s", name, e)
            return []

    async def _call(self, entity_id: str, on: bool):
        domain = entity_id.split(".", 1)[0]
        await asyncio.get_event_loop().run_in_executor(
            None, _ha_request, self.host, self.token, f"/api/services/{domain}/{'turn_on' if on else 'turn_off'}",
            "POST", {"entity_id": entity_id})

    def _spawn(self, coro):
        t = asyncio.create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        return t

    # ── entity discovery ─────────────────────────────────────────────────────

    def _state(self, eid) -> str:
        return (self._states.get(eid) or {}).get("state", "unavailable") if eid else "unavailable"

    def _pick_switch(self, ents: list) -> Optional[str]:
        cands = [e for e in ents if e.startswith("switch.") and not any(t in e for t in SKIP_SWITCH)] or \
                [e for e in ents if e.startswith("light.")]
        return sorted(cands)[0] if cands else None

    def _pick_motion(self, ents: list, states: dict) -> Optional[str]:
        bs = [e for e in ents if e.startswith("binary_sensor.")]
        for e in bs:
            if (states.get(e, {}).get("attributes") or {}).get("device_class") in ("motion", "occupancy", "presence"):
                return e
        if bs:
            return sorted(bs)[0]
        for e in ents:                                           # a plain sensor that reports "pir" / "none"
            if e.startswith("sensor.") and _motion_value(states.get(e, {}).get("state")) is not None:
                return e
        return None

    @staticmethod
    def _sensor(ents: list, states: dict, device_class: str, units=()) -> Optional[str]:
        for e in ents:
            if not e.startswith("sensor."):
                continue
            a = states.get(e, {}).get("attributes") or {}
            if a.get("device_class") == device_class or (units and a.get("unit_of_measurement") in units):
                return e
        return None

    def _resolve(self, states: dict):
        """Find the entities of the configured devices (names as shown in Home Assistant)."""
        for lid, m in self._lights.items():
            c = m["cfg"]
            m["entities"] = [e for e in self._device_entities(c.get("motion_device")) if e in states] if c.get("motion_device") else []
            light_ents = [e for e in self._device_entities(c.get("light_device")) if e in states] if c.get("light_device") else []
            m["motion_entity"] = c.get("motion_entity") or self._pick_motion(m["entities"], states)
            m["light_entity"] = c.get("light_entity") or self._pick_switch(light_ents)
            m["battery_entity"] = self._sensor(m["entities"], states, "battery")
            m["power_entity"] = self._sensor(light_ents, states, "power", ("W", "kW"))

            extra_motion_ents = []
            extra_motions = list(c.get("extra_motion_entities") or [])
            for name in c.get("extra_motion_devices") or []:
                ents = [e for e in self._device_entities(name) if e in states]
                extra_motion_ents += ents
                pick = self._pick_motion(ents, states)
                if pick:
                    extra_motions.append(pick)
                else:
                    log.warning("motion light '%s': no motion sensor found in device '%s'", m["name"], name)
            m["motions"] = [e for e in dict.fromkeys([m["motion_entity"]] + extra_motions) if e]

            extra_ents = []
            extras = list(c.get("extra_light_entities") or [])
            for name in c.get("extra_light_devices") or []:
                ents = [e for e in self._device_entities(name) if e in states]
                extra_ents += ents
                pick = self._pick_switch(ents)
                if pick:
                    extras.append(pick)
                else:
                    log.warning("motion light '%s': no light found in device '%s'", m["name"], name)
            m["lights"] = [e for e in dict.fromkeys([m["light_entity"]] + extras) if e]
            m["entities"] = sorted(set(m["entities"]) | set(light_ents) | set(extra_motion_ents) | set(extra_motions) | set(extra_ents) | set(extras))
            if "*" in m["owned"]:                                  # state file from the single-light version
                m["owned"].discard("*")
                if m["light_entity"]:
                    m["owned"].add(m["light_entity"])
            log.info("motion light '%s': motions=%s lights=%s", m["name"], m["motions"], m["lights"])

        # Cross-link only Entry and Stairs so they turn on together without affecting Closet / Light Left & Right
        pair = [m for lid, m in self._lights.items()
                if any(k in f"{lid} {m['name']}".lower() for k in ("entry", "stairs"))
                and "closet" not in f"{lid} {m['name']}".lower()]
        if len(pair) > 1:
            pair_motions = list(dict.fromkeys(e for m in pair for e in m["motions"]))
            pair_lights = list(dict.fromkeys(e for m in pair for e in m["lights"]))
            for m in pair:
                m["motions"] = list(dict.fromkeys(m["motions"] + pair_motions))
                m["lights"] = list(dict.fromkeys(m["lights"] + pair_lights))
                m["entities"] = sorted(set(m["entities"]) | set(m["motions"]) | set(m["lights"]))

        for pid, p in self._plugs.items():
            c = p["cfg"]
            ents = [e for e in self._device_entities(c.get("device")) if e in states] if c.get("device") else []
            p["entity"] = c.get("switch_entity") or self._pick_switch(ents)
            p["entities"] = ents
            log.info("timed plug '%s': switch=%s", p["name"], p["entity"])
        w = set()
        for m in self._lights.values():
            w |= set(m["motions"]) | {m["battery_entity"], m["power_entity"]} | set(m["lights"])
        for p in self._plugs.values():
            w |= set(p["entities"]) | {p["entity"]}
        self._watched = {e for e in w if e}

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self):
        await super().start()
        self._ws = HAWebSocket(self.host, self.token, self._on_state, self._on_connected, self.verify_ssl)
        self._ws_task = asyncio.create_task(self._ws.run())

    async def stop(self):
        if self._ws_task:
            self._ws_task.cancel()
        for t in self._bg:
            t.cancel()
        for x in list(self._lights.values()) + list(self._plugs.values()):
            if x.get("task"):
                x["task"].cancel()
        await super().stop()

    async def _on_connected(self):
        """(Re)connected: events during the outage were missed, so read everything and catch up."""
        try:
            await self._refresh()
        except Exception as e:
            log.warning("state refresh after reconnect failed: %s", e)

    async def _refresh(self):
        loop = asyncio.get_event_loop()
        states = await loop.run_in_executor(None, self._fetch_states)
        if time.time() - self._resolved_ts > 3600 or not self._watched:
            await loop.run_in_executor(None, self._resolve, states)
            self._resolved_ts = time.time()
        self._states = {e: {"state": s.get("state"), "attributes": s.get("attributes") or {}} for e, s in states.items()
                        if e in self._watched}
        await self._reconcile()
        self._publish()

    async def snapshot(self) -> dict:
        await self._refresh()
        return self._build()

    def _publish(self):
        self._last_snapshot = self._build()
        self._last_error = None

    # ── events ───────────────────────────────────────────────────────────────

    async def _on_state(self, eid: str, new: Optional[dict], old: Optional[dict]):
        if eid not in self._watched or not new:
            return
        self._states[eid] = {"state": new.get("state"), "attributes": new.get("attributes") or {}}
        st = new.get("state")
        for lid, m in self._lights.items():
            if eid in m["motions"]:
                v = _motion_value(st)
                if v is not None:
                    await self._motion_sensor_event(lid, eid, v)
            elif eid in m["lights"] and st in ("on", "off"):
                await self._light_event(lid, eid, st == "on")
        for pid, p in self._plugs.items():
            if eid == p["entity"] and st in ("on", "off"):
                await self._plug_event(pid, st == "on")
        self._publish()

    # ── motion lights ────────────────────────────────────────────────────────

    async def _motion_sensor_event(self, lid: str, eid: str, sensor_motion: bool):
        m = self._lights[lid]
        m["motion_states"][eid] = sensor_motion
        combined = any(m["motion_states"].get(e, False) for e in m["motions"])
        if combined != m["motion"] or sensor_motion:
            await self._motion_event(lid, combined)

    async def _motion_event(self, lid: str, motion: bool):
        m = self._lights[lid]
        was, m["motion"] = m["motion"], motion
        if motion and was is not True:
            m["motion_since"] = time.time()
        if not m["auto"] or not m["lights"]:
            return
        if motion:
            self._cancel_light_timer(m)
            todo = [e for e in m["lights"] if self._state(e) != "on"]
            m["owned"] |= set(todo)                              # lights we switch on: we switch them off again later
            if todo:
                self._save()
                self._spawn(self._lights_on(m, todo))
            by_hand = [e for e in m["lights"] if self._state(e) == "on" and e not in m["owned"]]
            if by_hand:
                log.info("[%s] already on (by hand), leaving alone: %s", m["name"], ", ".join(by_hand))
        elif m["owned"]:
            m["off_at"] = time.time() + m["hold_s"]
            self._save()
            self._schedule_light(m)

    async def _lights_on(self, m: dict, eids: list):
        results = await asyncio.gather(*[self._call(e, True) for e in eids], return_exceptions=True)
        failed = [e for e, r in zip(eids, results) if isinstance(r, Exception)]
        for e, r in zip(eids, results):
            if isinstance(r, Exception):
                log.warning("[%s] could not switch %s on: %s", m["name"], e, r)
        if failed:
            m["owned"] -= set(failed)
            self._save()
        if len(failed) < len(eids):
            log.info("[%s] motion → %d light(s) ON", m["name"], len(eids) - len(failed))

    async def _light_event(self, lid: str, eid: str, on: bool):
        m = self._lights[lid]
        if on:
            return
        changed = eid in m["owned"]
        m["owned"].discard(eid)                                  # switched off (by us or by hand): nothing left to do for it
        if not m["owned"] and m["off_at"] is not None:
            self._cancel_light_timer(m)
            changed = True
        if changed:
            self._save()

    def _cancel_light_timer(self, m: dict):
        had = m["off_at"] is not None
        m["off_at"] = None
        if m["task"] and not m["task"].done() and m["task"] is not asyncio.current_task():
            m["task"].cancel()
        m["task"] = None
        if had:
            self._save()

    def _schedule_light(self, m: dict):
        if m["task"] and not m["task"].done():
            m["task"].cancel()
        m["task"] = asyncio.create_task(self._light_timer(m))

    async def _light_timer(self, m: dict):
        try:
            while m["off_at"] is not None:
                delay = m["off_at"] - time.time()
                if delay > 0:
                    await asyncio.sleep(min(delay, 30))
                    continue
                if m["motion"]:                                 # motion again (event may have been missed): wait on
                    m["off_at"] = None
                    return
                remaining = [e for e in m["owned"] if self._state(e) == "on"]
                for attempt in range(5):
                    if not remaining:
                        break
                    results = await asyncio.gather(*[self._call(e, False) for e in remaining], return_exceptions=True)
                    for e, r in zip(remaining, results):
                        if isinstance(r, Exception):
                            log.warning("[%s] could not switch %s off (attempt %d): %s", m["name"], e, attempt + 1, r)
                    done = len(remaining) - sum(isinstance(r, Exception) for r in results)
                    if done:
                        log.info("[%s] no motion for %d min → %d light(s) OFF", m["name"], m["hold_s"] / 60, done)
                    remaining = [e for e, r in zip(remaining, results) if isinstance(r, Exception)]
                    if remaining:
                        await asyncio.sleep(5)
                m["owned"].clear()
                m["off_at"], m["task"] = None, None
                self._save()
                self._publish()
                return
        except asyncio.CancelledError:
            pass

    # ── timed plugs ──────────────────────────────────────────────────────────

    async def _plug_event(self, pid: str, on: bool):
        p = self._plugs[pid]
        if on and p["off_at"] is None:                          # switched on some other way: always on a timer
            self._set_timer(p, p["default_min"], adopted=True)
            log.warning("[%s] switched on without a timer → default timer of %d min added", p["name"], p["default_min"])
        elif not on and p["off_at"] is not None:
            self._clear_timer(p)

    def _set_timer(self, p: dict, minutes: float, adopted: bool = False):
        minutes = max(1.0, min(float(minutes), p["max_min"]))
        p["off_at"], p["minutes"], p["adopted"] = time.time() + minutes * 60, minutes, adopted
        self._save()
        if p["task"] and not p["task"].done():
            p["task"].cancel()
        p["task"] = asyncio.create_task(self._plug_timer(p))

    def _clear_timer(self, p: dict):
        p["off_at"], p["minutes"], p["adopted"] = None, None, False
        if p["task"] and not p["task"].done() and p["task"] is not asyncio.current_task():
            p["task"].cancel()
        p["task"] = None
        self._save()

    async def _plug_timer(self, p: dict):
        """Sleep until the timer is due, then switch the plug off — and keep trying until it is really off."""
        try:
            while p["off_at"] is not None:
                delay = p["off_at"] - time.time()
                if delay > 0:
                    await asyncio.sleep(min(delay, 30))        # re-checked every 30 s: an extension is picked up
                    continue
                try:
                    await self._call(p["entity"], False)
                    state = await asyncio.get_event_loop().run_in_executor(
                        None, _ha_request, self.host, self.token, "/api/states/" + p["entity"])
                    if isinstance(state, dict) and state.get("state") == "off":
                        log.warning("[%s] timer finished → switched OFF", p["name"])
                        self._states[p["entity"]] = {"state": "off", "attributes": state.get("attributes") or {}}
                        p["task"] = None
                        self._clear_timer(p)
                        self._publish()
                        return
                    log.warning("[%s] switch-off sent but the plug still reports '%s' — retrying", p["name"],
                                (state or {}).get("state") if isinstance(state, dict) else state)
                except Exception as e:
                    log.warning("[%s] could not switch the plug off (%s) — retrying", p["name"], e)
                await asyncio.sleep(self._retry_s)
        except asyncio.CancelledError:
            pass

    # ── reconcile (after every poll / reconnect) ─────────────────────────────

    async def _reconcile(self):
        now = time.time()
        for lid, m in self._lights.items():
            for e in m["motions"]:
                v = _motion_value(self._state(e))
                if v is not None:
                    m["motion_states"][e] = v
            combined = any(m["motion_states"].get(e, False) for e in m["motions"]) if m["motion_states"] else None
            if combined is not None and combined != m["motion"]: # a change we did not hear about
                await self._motion_event(lid, combined)
            for e in [e for e in m["owned"] if self._state(e) == "off"]:
                m["owned"].discard(e)
            if not m["owned"] and m["off_at"] is not None:
                self._cancel_light_timer(m)
            if m["owned"] and m["off_at"] is None and not m["motion"] and any(self._state(e) == "on" for e in m["owned"]):
                m["off_at"] = now + m["hold_s"]                  # e.g. after a restart: never leave them on forever
                self._save()
            if m["owned"] and m["motion"] and m["motion_since"] and now - m["motion_since"] > m["max_on_s"]:
                log.warning("[%s] motion sensor has been 'on' for over %d min: treating it as stuck", m["name"], m["max_on_s"] / 60)
                m["motion"], m["off_at"] = False, now
            if m["off_at"] is not None and not (m["task"] and not m["task"].done()):
                self._schedule_light(m)
        for pid, p in self._plugs.items():
            st = self._state(p["entity"])
            if st == "on" and p["off_at"] is None:
                await self._plug_event(pid, True)
            elif st == "off" and p["off_at"] is not None:
                self._clear_timer(p)
            if p["off_at"] is not None and not (p["task"] and not p["task"].done()):
                p["task"] = asyncio.create_task(self._plug_timer(p))

    # ── snapshot ─────────────────────────────────────────────────────────────

    def _entry(self, ents: list) -> list:
        out = []
        for e in ents:
            s = self._states.get(e) or {}
            a = s.get("attributes") or {}
            out.append({"entity_id": e, "name": a.get("friendly_name") or e, "state": s.get("state", "unavailable"),
                        "unit": a.get("unit_of_measurement") or ""})
        return out

    def _measure(self, ents: list, device_class: str, units: tuple, scale: dict):
        for e in ents:
            s = self._states.get(e) or {}
            a = s.get("attributes") or {}
            if e.startswith("sensor.") and (a.get("device_class") == device_class or a.get("unit_of_measurement") in units):
                v = _num(s.get("state"))
                if v is not None:
                    return v * scale.get(a.get("unit_of_measurement"), 1.0)
        return None

    def _build(self) -> dict:
        now = time.time()
        lights = []
        for m in self._lights.values():
            bat = _num(self._state(m["battery_entity"])) if m["battery_entity"] else None
            lights.append({
                "id": m["id"], "name": m["name"], "auto": m["auto"], "hold_minutes": m["hold_s"] / 60,
                "motion": m["motion"], "light_on": (any(self._state(e) == "on" for e in m["lights"])
                                                    if any(self._state(e) in ("on", "off") for e in m["lights"]) else None),
                "lights": [{"entity_id": e, "name": ((self._states.get(e) or {}).get("attributes") or {}).get("friendly_name") or e,
                            "on": {"on": True, "off": False}.get(self._state(e))} for e in m["lights"]],
                "owned": bool(m["owned"]), "off_at": _iso(m["off_at"]), "battery_pct": bat,
                "available": any(self._state(e) != "unavailable" for e in m["lights"]),
                "motion_entity": m["motion_entity"], "light_entity": m["light_entity"],
                "power_w": self._measure(m["entities"], "power", ("W", "kW"), {"kW": 1000.0}),
                "discovered": self._entry(m["entities"])})
        plugs = []
        for p in self._plugs.values():
            st = self._state(p["entity"])
            plugs.append({
                "id": p["id"], "name": p["name"], "entity": p["entity"], "available": st != "unavailable",
                "on": {"on": True, "off": False}.get(st), "off_at": _iso(p["off_at"]),
                "remaining_s": max(0, int(p["off_at"] - now)) if p["off_at"] else None,
                "minutes": p["minutes"], "adopted": p["adopted"], "presets": p["presets"],
                "default_minutes": p["default_min"], "max_minutes": p["max_min"],
                "power_w": self._measure(p["entities"], "power", ("W", "kW"), {"kW": 1000.0}),
                "current_a": self._measure(p["entities"], "current", ("A", "mA"), {"mA": 0.001}),
                "voltage_v": self._measure(p["entities"], "voltage", ("V",), {}),
                "energy_kwh": self._measure(p["entities"], "energy", ("kWh", "Wh"), {"Wh": 0.001}),
                "discovered": self._entry(p["entities"])})
        return {"name": self.display_name, "ws_connected": bool(self._ws and self._ws.connected),
                "motion_lights": lights, "timed_plugs": plugs}

    # ── commands ─────────────────────────────────────────────────────────────

    async def command(self, cmd: str, params: dict) -> dict:
        params = params or {}
        if cmd == "motion_auto":
            m = self._lights.get(params.get("light"))
            if not m:
                raise ValueError(f"unknown motion light '{params.get('light')}'")
            m["auto"] = bool(params.get("enabled"))
            if not m["auto"]:
                self._cancel_light_timer(m)
            self._save()
            self._publish()
            return {"ok": True, "auto": m["auto"]}

        p = self._plugs.get(params.get("plug"))
        if cmd in ("timer_start", "timer_extend", "timer_off"):
            if not p or not p["entity"]:
                raise ValueError(f"unknown plug '{params.get('plug')}'")
        if cmd == "timer_start":
            minutes = _num(params.get("minutes"))
            if not minutes or minutes <= 0:
                raise ValueError("'minutes' must be a positive number")
            self._set_timer(p, minutes)                       # timer first: if the switch-on call is slow, it is still safe
            try:
                await self._call(p["entity"], True)
            except Exception:
                self._clear_timer(p)
                raise
            self._states.setdefault(p["entity"], {})["state"] = "on"
            self._publish()
            return {"ok": True, "off_at": _iso(p["off_at"]), "minutes": p["minutes"]}
        if cmd == "timer_extend":
            if p["off_at"] is None:
                raise ValueError("no timer is running")
            minutes = _num(params.get("minutes")) or 30
            p["off_at"] = min(p["off_at"] + minutes * 60, time.time() + p["max_min"] * 60)
            p["adopted"] = False
            self._save()
            self._publish()
            return {"ok": True, "off_at": _iso(p["off_at"])}
        if cmd == "timer_off":
            self._clear_timer(p)
            await self._call(p["entity"], False)
            self._states.setdefault(p["entity"], {})["state"] = "off"
            self._publish()
            return {"ok": True}
        raise NotImplementedError(f"Unknown command '{cmd}'")
