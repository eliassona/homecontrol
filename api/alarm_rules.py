"""
Alarm automation: when the Verisure alarm goes off, do exactly what the dashboard's distress button does
(siren + floodlight at 100 % on all cameras of the Reolink device).

The Verisure device exposes its event log as snapshot["recent_events"]. This rule notices NEW events of the
configured categories and sends the "panic" command to the camera device(s). It stays active until somebody enters
the PIN on the dashboard (same as for the button).

Safety rule, so it deliberately:
  - runs every few seconds on its own loop (not the 5-minute loop of the other rules)
  - ignores the dashboard's AUTO/MANUAL switch
  - does not react to events that already existed when HomeControl started, or that are older than max_age_minutes

Reaction time = Verisure poll_interval (devices.verisure.poll_interval, default 60 s) + check_seconds.

config.json -> automation.rules (put it LAST in the list: the dashboard takes the first rule as the miner rule):

  {
    "type": "alarm_panic_rule",
    "verisure_device": "verisure",
    "camera_device": "reolink",            // or a list: ["reolink", "reolink2"]
    "categories": ["INTRUSION", "SOS"],    // event categories (or parts of the event type) that count as "alarm"
    "max_age_minutes": 15,
    "check_seconds": 5,
    "dry_run": false                       // true = only log what it would do (for testing)
  }

To check which category names your system uses, open /api/devices/verisure and look at "recent_events".
The names are long and specific (e.g. DOORWINDOW_STATE_OPENED / DOORWINDOW_STATE_CHANGE_OPENED); a category matches if
it equals the event's category OR is part of its type. The rule's status (/api/automation/status -> alarm_panic_rule ->
"event_types_seen") lists every category / type seen so far, so you can pick the right names.

HOW TO TEST THE WHOLE CHAIN WITHOUT A REAL ALARM: set "categories": ["DOORWINDOW_STATE_OPENED"] and "dry_run": true,
open a door, and within about one Verisure poll interval the log shows "ALARM EVENT ... DRY RUN". With dry_run false the
cameras really sound (stop them with the PIN). Put the real alarm names back afterwards!
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from api.automator import BaseRule

log = logging.getLogger("alarm_panic")


def _age_s(ts: str) -> Optional[float]:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except ValueError:
        return None


class AlarmPanicRule(BaseRule):
    name = "alarm_panic_rule"

    def __init__(self, registry, cfg: dict):
        super().__init__(registry, cfg)
        self.verisure_id = cfg.get("verisure_device", "verisure")
        cams = cfg.get("camera_device", "reolink")
        self.camera_ids = [cams] if isinstance(cams, str) else list(cams)
        self.categories = {str(c).upper() for c in cfg.get("categories", ["INTRUSION"])}
        self.max_age_s = float(cfg.get("max_age_minutes", 15)) * 60
        self.check_s = float(cfg.get("check_seconds", 5))
        self.dry_run = bool(cfg.get("dry_run", False))
        self._seen: Optional[set] = None          # event ids already known (None until the first read)
        self._status = {"state": "starting", "last_trigger": None, "last_event": None, "error": None}

    # BaseRule API (unused: this rule has its own loop)
    async def evaluate(self) -> Optional[bool]:
        return None

    async def apply(self, should_run: bool):
        pass

    def status(self) -> dict:
        return self._status

    def _is_alarm(self, ev: dict) -> bool:
        cat, typ = str(ev.get("category", "")).upper(), str(ev.get("type", "")).upper()
        return cat in self.categories or any(c in typ for c in self.categories)

    async def _loop(self):
        await asyncio.sleep(20)                   # let the devices finish their first poll
        while True:
            try:
                await self._check()
            except Exception as e:
                log.error("[%s] check failed: %s", self.name, e)
            await asyncio.sleep(self.check_s)

    async def _check(self):
        dev = self.registry.get(self.verisure_id)
        snap = dev.cached_snapshot() if dev else {}
        events = snap.get("recent_events")
        if events is None:
            self._status.update(state="no event data",
                                error=snap.get("recent_events_error") or snap.get("error") or "Verisure not read yet")
            return
        self._status["error"] = None
        self._status["event_types_seen"] = sorted({f"{e.get('category')} / {e.get('type')}" for e in events})[:30]
        ids = {e["id"] for e in events}
        if self._seen is None:                    # first read: everything that exists now is old news
            self._seen = ids
            self._status["state"] = "watching"
            log.info("[%s] watching Verisure events (%d existing ignored)", self.name, len(ids))
            return
        new = [e for e in events if e["id"] not in self._seen]
        self._seen = ids
        self._status["state"] = "watching"

        for ev in sorted(new, key=lambda e: e.get("time", "")):
            age = _age_s(ev.get("time"))
            if not self._is_alarm(ev) or (age is not None and age > self.max_age_s):
                continue
            await self._trigger(ev)
            break                                 # one reaction per check is enough

    async def _trigger(self, ev: dict):
        log.warning("[%s] ALARM EVENT %s / %s in '%s' at %s — %s", self.name, ev.get("category"), ev.get("type"),
                    ev.get("area"), ev.get("time"), "DRY RUN, not acting" if self.dry_run else "triggering distress")
        results = []
        for cid in self.camera_ids:
            cam = self.registry.get(cid)
            if not cam:
                results.append(f"{cid}: device not found")
                continue
            if self.dry_run:
                results.append(f"{cid}: dry run")
                continue
            try:
                results.append(f"{cid}: {await cam.command('panic', {})}")
            except Exception as e:
                log.error("[%s] panic on %s failed: %s", self.name, cid, e)
                results.append(f"{cid}: ERROR {e}")
        self._status.update(state="TRIGGERED" if not self.dry_run else "watching",
                            last_trigger=datetime.now().isoformat(timespec="seconds"),
                            last_event=ev, result=results)
