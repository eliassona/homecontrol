"""
Reolink hub (e.g. Atlas Hub) with its cameras, via Home Assistant's Reolink integration.

Auto-detected: the plugin asks Home Assistant (template API: integration_entities('reolink'), device_id,
device_attr) which entities belong to which Reolink device, finds the hub (the device the cameras are
connected "via") and one entry per camera. No entity ids have to be written down.

Per camera:   online / sleeping, battery % + charging state, Wi-Fi signal, active detections
              (motion, person, vehicle, animal, visitor, package ...), detection events in the last 24 h and
              the time of the last one, firmware (+ update available), toggles (record, floodlight,
              privacy mode, push notifications ...) and every other value HA exposes.
Hub:          storage used (SD / HDD), firmware + update available, Wi-Fi/connection values.
Snapshots:    GET /api/cameras/<device id>/<camera id>/snapshot?size=thumb|full  (proxied through HomeControl so
              the browser never needs the Home Assistant token). Snapshots are fetched only when asked for,
              because every request wakes a battery camera. Set "snapshot_refresh_s" to refresh automatically
              while the section is open (0 = manual only).

config.json:

  "reolink": {
    "type": "reolink_ha",
    "host": "http://192.168.1.175:8123",
    "token": "<long-lived access token>",
    "name": "Reolink Atlas",            // label on the dashboard
    "poll_interval": 20,

    // all optional:
    "hub_name": "Atlas Hub",            // only needed if you have several Reolink hubs in Home Assistant
    "names": { "Reolink Cam 1": "Front yard" },   // HA device name -> label on the dashboard
    "snapshot_refresh_s": 0
  }

command() supports:
  set_entity   params: {entity_id, on: bool}   (only switches/lights that belong to this hub or its cameras)
  panic        siren (volume 100 %) + floodlight (brightness 100 %) on ALL cameras, sent at the same moment
  panic_off    params: {pin}  siren off; floodlights go back to what they were before "panic"
               (off, unless they were already on)

While the alarm is active ("panic" was sent and not yet cleared) EVERY change from the dashboard
(panic_off, set_entity) needs the PIN, so nobody can switch the siren / lights / recording off there.
The alarm state is stored in panic_state.json (project root) and survives a restart.

  arm_siren_on_event(delay_s)  (Python methods, used by the mail reactions: NOT reachable over HTTP)
  set_siren_on_event(on)       switch the cameras' "siren on event" & "hub ringtone on event" settings. When Verisure
               reports "Pålarmat" the setting is enabled after a delay (arm_delay_seconds in the mail section,
               default 180 s) so you can leave the house without setting it off; "Avlarmat" disables it at once and
               cancels a pending arming. A pending arming is stored in panic_state.json and survives a restart.

Optional config for it:
  "panic_pin": "1234"          PIN needed to stop the alarm. Without it nothing is locked (a warning is logged).
                               5 wrong PINs in 5 minutes lock the PIN check for 60 seconds.
  "panic_duration_s": 60       how long the siren sounds (default: the camera's own default)
"""

import asyncio
import hmac
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from devices.registry import BaseDevice
from devices.home_assistant import _ha_request

log = logging.getLogger("reolink_ha")

BAD = (None, "", "unavailable", "unknown")

# (token in the entity name, label) — checked in this order, "motion" last
DETECTIONS = [("person", "Person"), ("vehicle", "Vehicle"), ("animal", "Animal"), ("pet", "Animal"),
              ("dog_cat", "Animal"), ("visitor", "Visitor"), ("package", "Package"), ("face", "Face"),
              ("baby_cry", "Baby cry"), ("motion", "Motion")]

# which camera entity to use for a small preview / a full-size picture (first token that matches wins)
THUMB_PREF = ["snapshots_fluent", "snapshots_sub", "fluent", "sub", "snapshots", "clear"]
FULL_PREF = ["snapshots_clear", "snapshots_main", "clear", "main", "snapshots", "fluent"]

TEMPLATE = (
    "{% set ns = namespace(r=[]) %}"
    "{% for e in integration_entities('reolink') %}"
    "{% set d = device_id(e) %}"
    "{% set ns.r = ns.r + [{'e': e, 'd': d, "
    "'n': ((device_attr(d, 'name_by_user') or device_attr(d, 'name')) if d else none), "
    "'via': (device_attr(d, 'via_device_id') if d else none), "
    "'model': (device_attr(d, 'model') if d else none), "
    "'sw': (device_attr(d, 'sw_version') if d else none), "
    "'area': (area_name(d) if d else none)}] %}"
    "{% endfor %}{{ ns.r | tojson }}"
)


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")


def _tok(text: str, key: str) -> bool:
    return re.search(r"(^|_)" + re.escape(key) + r"(_|$)", text) is not None


def _num(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _parse_ts(s) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class ReolinkHA(BaseDevice):
    device_type = "camera_hub"

    def __init__(self, host: str, token: str, name: str = "Reolink", hub_name: Optional[str] = None,
                 names: Optional[dict] = None, snapshot_refresh_s: int = 0, poll_interval: int = 20,
                 panic_duration_s: Optional[int] = None, panic_pin=None, **_extra):
        super().__init__()
        self.host = host.rstrip("/")
        if not self.host.startswith("http"):
            self.host = "http://" + self.host
        self.token = token
        self.display_name = name
        self.hub_name = hub_name
        self.names = {str(k).lower(): v for k, v in (names or {}).items()}
        self.snapshot_refresh_s = int(snapshot_refresh_s or 0)
        self.panic_duration_s = int(panic_duration_s) if panic_duration_s else None
        self._sirens: list = []                   # siren entities of the cameras
        self._panic_lights: list = []             # floodlights of the cameras
        self._light_on: dict = {}                 # entity_id -> on (last poll)
        self._panic_lights_off: Optional[list] = None   # lights that were off before 'panic'
        self.panic_pin = str(panic_pin) if panic_pin not in (None, "") else None
        self._panic_active = False
        self._legacy_quiet: dict = {}              # values of a quiet mode that was active when it was removed
        self._siren_arm_at: Optional[float] = None  # a delayed arming of siren-on-event is pending until then
        self._arm_task: Optional[asyncio.Task] = None
        self._siren_switches: list = []            # siren-on-event & hub-ringtone-on-event switches of the cameras
        self._pin_fails: list = []
        self._lock_until = 0.0
        self._state_path = Path(__file__).parent.parent / "panic_state.json"
        self._load_panic_state()
        if not self.panic_pin:
            log.warning("Reolink '%s': no 'panic_pin' configured — the alarm can be stopped without a PIN", name)
        self.poll_interval = poll_interval
        self._struct: Optional[dict] = None       # {'hub': dev|None, 'cams': [dev,...]}
        self._struct_ts = 0.0
        self._cams: dict = {}                     # camera id -> {'thumb': entity_id, 'full': entity_id}
        self._controllable: set = set()
        self._hist: dict = {}                     # entity_id -> [(datetime, state)]
        self._hist_ts = 0.0

    # ── alarm state (persistent) and PIN ─────────────────────────────────────

    def _load_panic_state(self):
        try:
            d = json.loads(self._state_path.read_text()).get(self.display_name, {})
            self._panic_active = bool(d.get("active"))
            self._panic_lights_off = d.get("lights_off")
            self._siren_arm_at = d.get("siren_arm_at")
            q = d.get("quiet") or {}                    # quiet mode no longer exists: put its values back once
            if q.get("active") and q.get("saved"):
                self._legacy_quiet = dict(q["saved"])
        except Exception:
            pass

    def _save_panic_state(self):
        try:
            try:
                data = json.loads(self._state_path.read_text())
            except Exception:
                data = {}
            data[self.display_name] = {"active": self._panic_active, "lights_off": self._panic_lights_off,
                                       "siren_arm_at": self._siren_arm_at}
            self._state_path.write_text(json.dumps(data, indent=2))
        except Exception as e:
            log.warning("could not save panic state: %s", e)

    def _check_pin(self, pin):
        """Raises PermissionError unless the PIN is right (no PIN configured = no check)."""
        if not self.panic_pin:
            return
        now = time.time()
        if now < self._lock_until:
            raise PermissionError(f"Too many wrong PINs \u2014 try again in {int(self._lock_until - now) + 1} s")
        if pin is not None and hmac.compare_digest(str(pin).encode(), self.panic_pin.encode()):
            self._pin_fails = []
            return
        self._pin_fails = [t for t in self._pin_fails if now - t < 300] + [now]
        if len(self._pin_fails) >= 5:
            self._lock_until, self._pin_fails = now + 60, []
            log.warning("5 wrong PINs — PIN check locked for 60 s")
        raise PermissionError("Wrong PIN")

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

    def _resolve(self, by_id: dict) -> dict:
        """Hub + cameras of the Reolink integration, grouped by Home Assistant device."""
        try:
            rows = _ha_request(self.host, self.token, "/api/template", "POST", {"template": TEMPLATE})
        except Exception as e:
            raise ConnectionError(f"Could not ask Home Assistant which entities belong to the Reolink integration "
                                  f"(template API): {e}") from e
        if not isinstance(rows, list) or not rows:
            raise ConnectionError("No Reolink entities found in Home Assistant (is the Reolink integration set up, "
                                  "and are its entities enabled?)")
        devs: dict = {}
        for r in rows:
            if not r.get("d") or r.get("e") not in by_id:
                continue
            dv = devs.setdefault(r["d"], {"id": r["d"], "name": r.get("n") or r["d"], "via": r.get("via"),
                                          "model": r.get("model"), "sw": r.get("sw"), "area": r.get("area"),
                                          "entities": []})
            dv["entities"].append(r["e"])
        hub_ids = {dv["via"] for dv in devs.values() if dv["via"] in devs}
        hub = None
        if self.hub_name:
            want = self.hub_name.lower()
            hub = next((d for d in devs.values() if want in d["name"].lower()), None)
            if not hub:
                raise ConnectionError(f"Reolink hub '{self.hub_name}' not found. Devices: "
                                      + ", ".join(sorted(d["name"] for d in devs.values())))
        elif hub_ids:
            hub = devs[sorted(hub_ids)[0]]
        cams = [d for d in devs.values()
                if any(e.startswith("camera.") for e in d["entities"])
                and (not hub or d["id"] != hub["id"])
                and (not self.hub_name or d["via"] == hub["id"])]
        cams.sort(key=lambda d: d["name"].lower())
        log.info("Reolink: hub=%s cameras=%s", hub and hub["name"], [c["name"] for c in cams])
        return {"hub": hub, "cams": cams}

    # ── classification of one device's entities ──────────────────────────────

    def _read_device(self, dev: dict, by_id: dict) -> dict:
        slug = _slug(dev["name"])
        out = {"detections": [], "toggles": [], "cam_entities": [], "sirens": [], "panic_lights": [], "siren_switches": [], "wifi": None, "storage": [], "update": None,
               "battery_pct": None, "battery_state": None, "battery_temp": None, "sleeping": None}
        discovered = []
        any_ok = False
        for eid in sorted(dev["entities"]):
            s = by_id.get(eid) or {}
            state = s.get("state", "unavailable")
            a = s.get("attributes") or {}
            dom, obj = eid.split(".", 1)
            fname = a.get("friendly_name") or eid
            label = fname[len(dev["name"]):].strip(" -_") if fname.lower().startswith(dev["name"].lower()) else fname
            label = label or fname
            discovered.append({"entity_id": eid, "name": fname, "state": state, "unit": a.get("unit_of_measurement") or ""})
            ok = state not in BAD
            any_ok = any_ok or (ok and dom != "update")
            rest = obj[len(slug) + 1:] if slug and obj.startswith(slug + "_") else obj
            dc = a.get("device_class")

            if dom == "camera":
                out["cam_entities"].append((eid, rest, ok))
            elif dom == "binary_sensor":
                if _tok(rest, "sleep") or _tok(rest, "sleeping"):
                    out["sleeping"] = (state == "on") if ok else None
                    continue
                for key, lab in DETECTIONS:
                    if _tok(rest, key):
                        out["detections"].append({"entity_id": eid, "label": lab, "on": state == "on", "ok": ok,
                                                  "since": s.get("last_changed")})
                        break
            elif dom == "sensor" and ok:
                v = _num(state)
                if _tok(rest, "battery_state"):
                    out["battery_state"] = state.replace("_", " ")
                elif "battery" in rest and ("temp" in rest or dc == "temperature"):
                    out["battery_temp"] = v
                elif dc == "battery" or _tok(rest, "battery") or _tok(rest, "battery_percentage") or _tok(rest, "battery_level"):
                    out["battery_pct"] = v
                elif "wi_fi" in rest or "wifi" in rest or dc == "signal_strength":
                    out["wifi"] = {"value": v if v is not None else state, "unit": a.get("unit_of_measurement") or ""}
                elif "storage" in rest or "hdd" in rest or "sd_" in rest:
                    out["storage"].append({"label": label, "value": v if v is not None else state,
                                           "unit": a.get("unit_of_measurement") or ""})
            elif dom == "siren":
                out["sirens"].append({"entity_id": eid, "on": state == "on"})
            elif dom in ("switch", "light"):
                if dom == "light" and not _tok(rest, "led") and "status" not in rest:
                    out["panic_lights"].append(eid)      # floodlight / spotlight, not the status LED
                if dom == "switch" and ok and ("siren" in rest or "buzzer" in rest or "hub_ringtone" in rest):
                    out["siren_switches"].append({"entity_id": eid, "on": state == "on"})   # "siren on event" & "hub ringtone on event"
                featured = dom == "light" or (_tok(rest, "record") and "audio" not in rest) \
                    or "privacy" in rest or "push_notifications" in rest
                out["toggles"].append({"entity_id": eid, "label": label, "domain": dom,
                                       "on": (state == "on") if ok else None, "featured": featured})
            elif dom == "update":
                out["update"] = {"available": state == "on", "installed": a.get("installed_version"),
                                 "latest": a.get("latest_version")}
        out["discovered"] = discovered
        out["available"] = any_ok
        return out

    @staticmethod
    def _pick(cam_entities: list, prefs: list) -> Optional[str]:
        usable = [e for e in cam_entities if e[2]] or cam_entities
        for tok in prefs:
            hit = next((e[0] for e in usable if _tok(e[1], tok)), None)
            if hit:
                return hit
        return usable[0][0] if usable else None

    # ── detection history (last 24 h) ────────────────────────────────────────

    def _fetch_history(self, ids: list) -> dict:
        start = (datetime.now(timezone.utc) - timedelta(hours=24)).replace(microsecond=0).isoformat()
        path = (f"/api/history/period/{urllib.parse.quote(start)}"
                f"?filter_entity_id={urllib.parse.quote(','.join(ids), safe=',._')}&minimal_response&no_attributes")
        res = _ha_request(self.host, self.token, path)
        out = {}
        for series in (res if isinstance(res, list) else []):
            if not series:
                continue
            eid = series[0].get("entity_id")
            if not eid:
                continue
            rows = []
            for row in series:
                ts = _parse_ts(row.get("last_changed") or row.get("last_updated"))
                if ts and row.get("state") is not None:
                    rows.append((ts, str(row["state"])))
            out[eid] = rows
        return out

    @staticmethod
    def _rising_edges(rows: list) -> list:
        """Times at which a detection went from not-on to on (the first row is only the starting state)."""
        out, prev = [], None
        for i, (ts, st) in enumerate(rows):
            if i > 0 and st == "on" and prev != "on":
                out.append(ts)
            prev = st
        return out

    # ── snapshot ─────────────────────────────────────────────────────────────

    async def snapshot(self) -> dict:
        loop = asyncio.get_event_loop()
        by_id = await loop.run_in_executor(None, self._fetch_states)

        stale = self._struct is None or time.time() - self._struct_ts > 1800
        if not stale:
            ents = [e for d in ([self._struct["hub"]] if self._struct["hub"] else []) + self._struct["cams"]
                    for e in d["entities"][:2]]
            stale = any(e not in by_id for e in ents)
        if stale:
            self._struct = await loop.run_in_executor(None, self._resolve, by_id)
            self._struct_ts = time.time()
        struct = self._struct

        cams_read = [(c, self._read_device(c, by_id)) for c in struct["cams"]]

        # detection history, refreshed every 2 min
        det_ids = [d["entity_id"] for _, r in cams_read for d in r["detections"]]
        if det_ids and time.time() - self._hist_ts > 120:
            self._hist_ts = time.time()
            try:
                self._hist = await loop.run_in_executor(None, self._fetch_history, det_ids)
            except Exception as e:
                log.info("detection history fetch failed: %s", e)

        now = datetime.now(timezone.utc)
        cameras, cam_map, controllable, used = [], {}, set(), set()
        sirens, plights, light_on, siren_cam = [], [], {}, []
        for dev, r in cams_read:
            cid = _slug(dev["name"]) or dev["id"][:8]
            while cid in used:
                cid += "_"
            used.add(cid)
            thumb = self._pick(r["cam_entities"], THUMB_PREF)
            full = self._pick(r["cam_entities"], FULL_PREF)
            if thumb:
                cam_map[cid] = {"thumb": thumb, "full": full or thumb}
            controllable |= {t["entity_id"] for t in r["toggles"]}
            sirens += [x["entity_id"] for x in r["sirens"]]
            plights += r["panic_lights"]
            siren_cam += r["siren_switches"]
            light_on.update({t["entity_id"]: t["on"] for t in r["toggles"] if t["domain"] == "light"})

            events, last = {}, None
            for d in r["detections"]:
                for ts in self._rising_edges(self._hist.get(d["entity_id"], [])):
                    if now - ts <= timedelta(hours=24):
                        events[d["label"]] = events.get(d["label"], 0) + 1
                        if last is None or ts > last["_t"]:
                            last = {"label": d["label"], "at": ts.isoformat(), "_t": ts}
            if last:
                last.pop("_t")
            active = sorted({d["label"] for d in r["detections"] if d["on"]})

            cameras.append({
                "id": cid,
                "name": self.names.get(dev["name"].lower(), dev["name"]),
                "model": dev.get("model"), "firmware": dev.get("sw"), "area": dev.get("area"),
                "online": r["available"],
                "sleeping": r["sleeping"],
                "battery_pct": r["battery_pct"], "battery_state": r["battery_state"],
                "battery_temp_c": r["battery_temp"],
                "wifi": r["wifi"],
                "active": active,
                "detection_types": sorted({d["label"] for d in r["detections"]}),
                "events_24h": events, "last_event": last,
                "update": r["update"],
                "toggles": r["toggles"],
                "has_snapshot": bool(thumb),
                "discovered": r["discovered"][:100],
            })
        self._cams = cam_map
        self._controllable = controllable
        self._sirens, self._panic_lights, self._light_on = sirens, plights, light_on

        hub = None
        if struct["hub"]:
            h = struct["hub"]
            r = self._read_device(h, by_id)
            controllable |= {t["entity_id"] for t in r["toggles"]}
            self._controllable = controllable
            hub = {"name": self.names.get(h["name"].lower(), h["name"]), "model": h.get("model"),
                   "firmware": h.get("sw"), "area": h.get("area"), "online": r["available"],
                   "storage": r["storage"], "wifi": r["wifi"], "update": r["update"],
                   "toggles": r["toggles"], "discovered": r["discovered"][:100]}

        self._siren_switches = [e["entity_id"] for e in siren_cam]
        if self._legacy_quiet:
            await self._restore_legacy_quiet()
        arming = datetime.fromtimestamp(self._siren_arm_at).isoformat(timespec="seconds") if self._siren_arm_at else None

        return {"name": self.display_name, "hub": hub, "cameras": cameras,
                "siren_on_event": {"count": len(siren_cam), "on": bool(siren_cam) and all(e["on"] for e in siren_cam),
                                   "any": any(e["on"] for e in siren_cam), "arming_at": arming},
                "snapshot_refresh_s": self.snapshot_refresh_s,
                "panic": {"sirens": len(sirens), "lights": len(plights), "active": self._panic_active,
                          "pin_required": bool(self.panic_pin)}}

    # ── picture + commands ───────────────────────────────────────────────────

    def _fetch_image(self, eid: str):
        req = urllib.request.Request(self.host + "/api/camera_proxy/" + eid,
                                     headers={"Authorization": f"Bearer {self.token}", "User-Agent": "HomeControl/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return resp.read(), resp.headers.get_content_type() or "image/jpeg"
        except urllib.error.HTTPError as e:
            raise ConnectionError(f"Home Assistant returned {e.code} for {eid} (camera asleep or unavailable?)") from e
        except urllib.error.URLError as e:
            raise ConnectionError(f"Cannot reach Home Assistant: {e}") from e

    async def get_image(self, camera_id: str, full: bool = False):
        ent = self._cams.get(camera_id)
        if not ent:
            raise LookupError(f"Unknown camera '{camera_id}' (or not discovered yet)")
        eid = ent["full"] if full else ent["thumb"]
        return await asyncio.get_event_loop().run_in_executor(None, self._fetch_image, eid)

    async def _panic(self, on: bool, pin=None) -> dict:
        """Siren + floodlight on every camera, all calls fired at the same moment."""
        if on:
            if not self._sirens and not self._panic_lights:
                raise LookupError("No siren or floodlight entities found on the cameras (are they enabled in Home Assistant?)")
        else:
            self._check_pin(pin)                      # stopping the alarm / restoring the lights needs the PIN
        calls = []
        if on:
            if not self._panic_active or self._panic_lights_off is None:
                self._panic_lights_off = [e for e in self._panic_lights if not self._light_on.get(e)]
            for e in self._sirens:
                data = {"entity_id": e, "volume_level": 1.0}
                if self.panic_duration_s:
                    data["duration"] = self.panic_duration_s
                calls.append(("siren", "turn_on", data))
            for e in self._panic_lights:
                calls.append(("light", "turn_on", {"entity_id": e, "brightness_pct": 100}))
        else:
            for e in self._sirens:
                calls.append(("siren", "turn_off", {"entity_id": e}))
            lights = self._panic_lights if self._panic_lights_off is None else self._panic_lights_off
            for e in lights:
                calls.append(("light", "turn_off", {"entity_id": e}))
        loop = asyncio.get_event_loop()
        results = await asyncio.gather(
            *[loop.run_in_executor(None, _ha_request, self.host, self.token, f"/api/services/{d}/{svc}", "POST", data)
              for d, svc, data in calls], return_exceptions=True)
        errors = [str(r) for r in results if isinstance(r, Exception)]
        log.warning("PANIC %s: %d call(s), %d error(s)", "ON" if on else "OFF", len(calls), len(errors))
        if calls and len(errors) == len(calls):
            raise ConnectionError("; ".join(errors))
        self._panic_active = on
        if not on:
            self._panic_lights_off = None
        self._save_panic_state()
        self._last_snapshot.setdefault("panic", {})["active"] = on      # visible on the dashboard immediately
        return {"ok": True, "sent": len(calls) - len(errors), "errors": errors}

    async def _restore_legacy_quiet(self):
        """Quiet mode was removed. If it was active, put its switches / volumes back to what they were (once)."""
        saved, self._legacy_quiet = self._legacy_quiet, {}
        loop = asyncio.get_event_loop()
        calls = []
        for eid, v in saved.items():
            if eid.startswith("number."):
                calls.append(("/api/services/number/set_value", {"entity_id": eid, "value": v}))
            else:
                calls.append(("/api/services/switch/" + ("turn_on" if v else "turn_off"), {"entity_id": eid}))
        results = await asyncio.gather(*[loop.run_in_executor(None, _ha_request, self.host, self.token, path, "POST", data)
                                         for path, data in calls], return_exceptions=True)
        log.warning("Quiet mode was active when it was removed: restored %d value(s), %d error(s)",
                    len(calls) - sum(isinstance(r, Exception) for r in results), sum(isinstance(r, Exception) for r in results))
        self._save_panic_state()                        # writes the state without the quiet section

    # ── siren-on-event (Verisure armed / disarmed) ───────────────────────────

    async def start(self):
        await super().start()
        if self._siren_arm_at:                          # a delayed arming was pending when HomeControl stopped
            if time.time() - self._siren_arm_at > 1800:
                log.warning("pending siren arming is more than 30 min overdue — dropped")
                self._siren_arm_at = None
                self._save_panic_state()
            else:
                log.info("resuming pending siren arming (due %s)", datetime.fromtimestamp(self._siren_arm_at))
                self._arm_task = asyncio.create_task(self._arm_after())

    def _cancel_arm(self) -> bool:
        pending = self._siren_arm_at is not None
        if self._arm_task and not self._arm_task.done() and self._arm_task is not asyncio.current_task():
            self._arm_task.cancel()
        self._arm_task, self._siren_arm_at = None, None
        if pending:
            self._save_panic_state()
        return pending

    async def _arm_after(self):
        """Wait until the arming is due, then enable siren-on-event (retries a few times if Home Assistant fails)."""
        try:
            await asyncio.sleep(max(0.0, (self._siren_arm_at or 0) - time.time()))
            for attempt in range(5):
                try:
                    await self._set_siren(True)
                    log.warning("Siren on cameras ENABLED (delayed arming)")
                    break
                except Exception as e:
                    log.warning("delayed siren arming failed (attempt %d): %s", attempt + 1, e)
                    await asyncio.sleep(30)
            self._siren_arm_at = None
            self._save_panic_state()
        except asyncio.CancelledError:
            pass

    async def arm_siren_on_event(self, delay_s: float) -> dict:
        """Enable siren-on-event after delay_s seconds (0 = now). A second call while one is pending keeps the first."""
        if not self._siren_switches:
            raise LookupError("No siren-on-event switches found on the cameras (are they enabled in Home Assistant?)")
        snap = self._last_snapshot.get("siren_on_event") or {}
        if snap.get("on"):
            self._cancel_arm()
            return {"ok": True, "already": True}
        if delay_s <= 0:
            self._cancel_arm()
            return {"ok": True, **await self._set_siren(True)}
        if self._siren_arm_at and self._arm_task and not self._arm_task.done():
            return {"ok": True, "pending": True, "existing": True,
                    "at": datetime.fromtimestamp(self._siren_arm_at).isoformat(timespec="seconds")}
        self._siren_arm_at = time.time() + delay_s
        self._save_panic_state()
        self._arm_task = asyncio.create_task(self._arm_after())
        self._last_snapshot.setdefault("siren_on_event", {})["arming_at"] = \
            datetime.fromtimestamp(self._siren_arm_at).isoformat(timespec="seconds")
        log.warning("Siren on cameras will be enabled in %d s", delay_s)
        return {"ok": True, "pending": True, "delay": delay_s,
                "at": datetime.fromtimestamp(self._siren_arm_at).isoformat(timespec="seconds")}

    async def set_siren_on_event(self, on: bool) -> dict:
        """Switch siren-on-event of every camera now (also cancels a pending delayed arming)."""
        cancelled = self._cancel_arm()
        res = await self._set_siren(on)
        return {**res, "cancelled_pending": cancelled}

    async def _set_siren(self, on: bool) -> dict:
        eids = list(self._siren_switches)
        if not eids:
            raise LookupError("No siren-on-event switches found on the cameras (are they enabled in Home Assistant?)")
        loop = asyncio.get_event_loop()
        results = await asyncio.gather(
            *[loop.run_in_executor(None, _ha_request, self.host, self.token,
                                   "/api/services/switch/" + ("turn_on" if on else "turn_off"), "POST", {"entity_id": e})
              for e in eids], return_exceptions=True)
        errors = [str(r) for r in results if isinstance(r, Exception)]
        log.warning("SIREN ON EVENT %s: %d switch(es), %d error(s)", "ON" if on else "OFF", len(eids), len(errors))
        if len(errors) == len(eids):
            raise ConnectionError("; ".join(errors))
        snap = self._last_snapshot.get("siren_on_event")
        if snap is not None:
            snap["on"], snap["any"], snap["arming_at"] = bool(on) and not errors, bool(on), None
        return {"sent": len(eids) - len(errors), "total": len(eids), "errors": errors}

    async def command(self, cmd: str, params: dict) -> dict:
        params = params or {}
        if cmd == "panic":
            return await self._panic(True)
        if cmd == "panic_off":
            return await self._panic(False, params.get("pin"))
        if cmd == "set_entity":
            if self._panic_active:
                self._check_pin(params.get("pin"))    # dashboard is locked while the alarm is active
            eid = params.get("entity_id")
            if eid not in self._controllable:
                raise ValueError(f"'{eid}' is not a switch/light of this Reolink hub")
            domain = eid.split(".", 1)[0]
            svc = "turn_on" if params.get("on") else "turn_off"
            await asyncio.get_event_loop().run_in_executor(
                None, _ha_request, self.host, self.token, f"/api/services/{domain}/{svc}", "POST", {"entity_id": eid})
            return {"ok": True}
        raise NotImplementedError(f"Unknown command '{cmd}'")
