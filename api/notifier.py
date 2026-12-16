"""
Email notifications for Tesla charging sessions.

Watches the Tesla Wall Connector (the real, live state — not the commands we
send) and emails when charging STARTS and STOPS. Because it watches actual
state, it also reports charging that was not started by the rule (manual start,
the car's own schedule, ...).

Each email includes the likely reason (from the smart charge rule's last
decision). The stop email adds duration, energy added and an estimated spot cost.

config.json:

  "notifications": {
    "email": {
      "enabled": true,
      "smtp_host": "smtp.gmail.com",
      "smtp_port": 587,
      "security": "starttls",          // "starttls" | "ssl" | "none"
      "username": "you@gmail.com",
      "password": "app-password",      // use an app password, not your login password
      "from": "HomeControl <you@gmail.com>",
      "to": ["you@gmail.com"]
    },
    "charging": {                          // optional: on by default once "email" is set up
      "enabled": true,
      "wall_connector_device": "tesla_charger",
      "car_device": "tesla_car",
      "price_device": "electricity_price",
      "rule_name": "tesla_smart_charge_rule",
      "debounce_seconds": 30,          // state must persist this long before an email
      "poll_seconds": 10,
      "notify_start": true,
      "notify_stop": true,
      "timezone": "Europe/Stockholm"
    }
  }

Notes:
  - Restarting HomeControl mid-session does not send a false "started" email.
  - Cost is spot price only (no grid fees, energy tax or VAT).
"""

import asyncio
import logging
import smtplib
import ssl
import time
from datetime import datetime
from email.message import EmailMessage
from typing import Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

from api.pricing import Pricing
from api.charge_state import effective_charging

log = logging.getLogger("notifier")


class EmailSender:
    def __init__(self, cfg: dict):
        cfg = cfg or {}
        self.enabled   = bool(cfg.get("enabled", False))
        self.host      = cfg.get("smtp_host", "")
        self.security  = str(cfg.get("security", "starttls")).lower()
        self.port      = int(cfg.get("smtp_port", 465 if self.security == "ssl" else 587))
        self.username  = cfg.get("username", "")
        self.password  = cfg.get("password", "")
        self.sender    = cfg.get("from") or self.username
        to = cfg.get("to", [])
        self.to = [to] if isinstance(to, str) else list(to)

    @property
    def ready(self) -> bool:
        return self.enabled and bool(self.host) and bool(self.to) and bool(self.sender)

    def send_sync(self, subject: str, body: str) -> None:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"]    = self.sender
        msg["To"]      = ", ".join(self.to)
        msg.set_content(body)

        ctx = ssl.create_default_context()
        if self.security == "ssl":
            smtp = smtplib.SMTP_SSL(self.host, self.port, timeout=20, context=ctx)
        else:
            smtp = smtplib.SMTP(self.host, self.port, timeout=20)
        try:
            if self.security == "starttls":
                smtp.starttls(context=ctx)
            if self.username:
                smtp.login(self.username, self.password)
            smtp.send_message(msg)
        finally:
            try:
                smtp.quit()
            except Exception:
                pass

    async def send(self, subject: str, body: str) -> bool:
        if not self.ready:
            log.warning("Email not configured/enabled — not sending: %s", subject)
            return False
        loop = asyncio.get_event_loop()
        try:
            await loop.run_in_executor(None, self.send_sync, subject, body)
            log.info("Email sent: %s", subject)
            return True
        except Exception as e:
            log.error("Email failed (%s): %s", subject, e)
            return False


def _fmt_duration(seconds: float) -> str:
    m = int(round(seconds / 60))
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


class ChargeNotifier:
    def __init__(self, registry, get_automator, notif_cfg: dict, pricing_cfg: dict = None):
        notif_cfg = notif_cfg or {}
        self.pricing       = Pricing(pricing_cfg)
        c = notif_cfg.get("charging", {}) or {}
        self.registry      = registry
        self.get_automator = get_automator
        self.email         = EmailSender(notif_cfg.get("email", {}))
        self.enabled       = bool(c.get("enabled", True))   # on by default; only the email block is required
        self.wc_id         = c.get("wall_connector_device", "tesla_charger")
        self.car_id        = c.get("car_device", "tesla_car")
        self.price_id      = c.get("price_device", "electricity_price")
        self.rule_name     = c.get("rule_name", "tesla_smart_charge_rule")
        self.debounce_s    = float(c.get("debounce_seconds", 30))
        self.poll_s        = float(c.get("poll_seconds", 10))
        self.notify_start  = bool(c.get("notify_start", True))
        self.notify_stop   = bool(c.get("notify_stop", True))
        self.tz_name       = c.get("timezone", "Europe/Stockholm")
        self.alert_after_s = float(c.get("start_failure_alert_minutes", 10)) * 60   # 0 = off
        self._want_since: Optional[float] = None
        self._alerted = False

        self._task: Optional[asyncio.Task] = None
        self._state: Optional[bool] = None      # confirmed charging state
        self._cand: Optional[bool] = None       # candidate new state
        self._cand_since = 0.0
        self._last_tick  = 0.0
        # current session accumulators
        self._s_start_ts = 0.0
        self._s_kwh = 0.0
        self._s_cost_ore = 0.0                  # sum(kWh * öre/kWh)
        self._s_wc_wh = 0.0                     # last session_energy_wh seen on the Wall Connector

    # ── lifecycle ────────────────────────────────────────────────────────────

    async def start(self):
        if not self.enabled:
            log.info("Charging notifications disabled (notifications.charging.enabled = false)")
            return
        if not self.email.ready:
            log.warning("Charging notifications: email is not configured/enabled — no emails will be sent")
        self._task = asyncio.create_task(self._loop())
        log.info("Charging notifications active (poll %.0fs, debounce %.0fs)", self.poll_s, self.debounce_s)

    async def stop(self):
        if self._task:
            self._task.cancel()

    # ── helpers ──────────────────────────────────────────────────────────────

    def _tz(self):
        if ZoneInfo is not None:
            try:
                return ZoneInfo(self.tz_name)
            except Exception:
                pass
        return datetime.now().astimezone().tzinfo

    def _now_str(self) -> str:
        return datetime.now(self._tz()).strftime("%a %H:%M")

    def _rule_status(self) -> dict:
        a = self.get_automator()
        if not a:
            return {}
        for r in getattr(a, "_rules", []):
            if getattr(r, "name", "") == self.rule_name and hasattr(r, "status"):
                return r.status() or {}
        return {}

    def _price(self) -> dict:
        p = self.registry.get(self.price_id)
        return p.cached_snapshot() if p else {}

    def _wc(self) -> dict:
        w = self.registry.get(self.wc_id)
        return w.cached_snapshot() if w else {}

    def _car(self) -> dict:
        c = self.registry.get(self.car_id)
        return c.cached_snapshot() if c else {}

    # ── main loop ────────────────────────────────────────────────────────────

    async def _loop(self):
        await asyncio.sleep(20)   # let devices complete their first poll
        while True:
            try:
                await self._tick()
            except Exception as e:
                log.error("notifier tick error: %s", e)
            await asyncio.sleep(self.poll_s)

    async def _tick(self):
        wc = self._wc()
        if not wc.get("online") or "charging" not in wc:
            return                                  # no reliable data: change nothing
        now = time.time()
        charging, _heating = effective_charging(bool(wc.get("charging")), self._car())   # preheat is not charging

        # accumulate energy + spot cost while a session is running
        if self._state and self._last_tick:
            dt_h = (now - self._last_tick) / 3600.0
            kwh = (wc.get("power_w") or 0) / 1000.0 * dt_h
            price = self._price().get("price_now_ore")
            self._s_kwh += kwh
            if price is not None:
                self._s_cost_ore += kwh * float(price)
        if charging and wc.get("session_energy_wh"):
            self._s_wc_wh = float(wc["session_energy_wh"])
        self._last_tick = now

        await self._check_start_failure(wc, charging, now)

        # first observation: adopt state silently (no false "started" email after a restart)
        if self._state is None:
            self._state = charging
            if charging:
                self._begin_session(now, from_restart=True)
            return

        if charging == self._state:
            self._cand = None
            return

        # debounce
        if self._cand != charging:
            self._cand, self._cand_since = charging, now
            return
        if now - self._cand_since < self.debounce_s:
            return

        since = self._cand_since          # when the new state first appeared (before debounce)
        self._state, self._cand = charging, None
        if charging:
            self._begin_session(since)
            if self.notify_start:
                await self._send_start()
        else:
            if self.notify_stop:
                await self._send_stop(since)

    async def _check_start_failure(self, wc: dict, charging: bool, now: float):
        """Alert once if the rule wants to charge, the car is plugged in, but it is not charging."""
        if self.alert_after_s <= 0:
            return
        rule = self._rule_status()
        if rule.get("decision") is True and wc.get("vehicle_connected") and not charging:
            if self._want_since is None:
                self._want_since = now
            elif not self._alerted and now - self._want_since >= self.alert_after_s:
                self._alerted = True
                lines = [
                    f"Time:            {self._now_str()}",
                    f"Rule decision:   {rule.get('reason', '')}",
                    f"Start command:   {rule.get('last_start_command_ts') or 'not sent yet'}",
                    f"Attempts so far: {rule.get('start_attempts_without_charging', 0)}",
                ]
                if rule.get("last_command_error"):
                    lines.append(f"Last error:      {rule['last_command_error']}")
                lines += ["",
                    "The Wall Connector is plugged in but the car is not charging. Things to check:",
                    "  - Scheduled charging / Scheduled departure enabled in the car (a solid BLUE light",
                    "    bar on the Wall Connector means the car is not requesting charge)",
                    "  - The Tesla integration in Home Assistant (is the charge switch available?)",
                    "  - The charge cable is fully seated"]
                await self.email.send("Tesla did not start charging as planned", "\n".join(lines) + "\n")
        else:
            self._want_since = None
            self._alerted = False

    def _begin_session(self, now: float, from_restart: bool = False):
        self._s_start_ts = now
        self._s_kwh = 0.0
        self._s_cost_ore = 0.0
        self._s_wc_wh = 0.0
        if from_restart:
            log.info("Charging already in progress at startup — session adopted silently")

    # ── emails ───────────────────────────────────────────────────────────────

    async def _send_start(self):
        wc, car, price, rule = self._wc(), self._car(), self._price(), self._rule_status()
        lines = [f"Time:        {self._now_str()}"]
        if price.get("price_now_ore") is not None:
            avg = price.get("today_avg_ore")
            lines.append(f"Spot price:  {price['price_now_ore']:.0f} öre/kWh"
                         + (f" (day average {avg:.0f})" if avg is not None else ""))
        if wc.get("power_w"):
            lines.append(f"Power:       {wc['power_w'] / 1000:.1f} kW")
        if car.get("battery_pct") is not None:
            lim = car.get("charge_limit_pct")
            age = car.get("data_age_s")
            old = f" — data {age / 60:.0f} min old, may be wrong" if age and age > 300 else ""
            lines.append(f"Battery:     {car['battery_pct']:.0f}% (last known{old})"
                         + (f", limit {lim:.0f}%" if lim else ""))

        if rule.get("decision") is True:
            lines.append(f"Why:         smart charge rule — {rule.get('reason', '')}")
        elif rule.get("decision") is False:
            lines.append("Why:         started by the car itself (normal right after plugging in), "
                         "not by the smart charge rule")
            lines.append(f"Rule says:   {rule.get('reason', '')} — it will pause this at its next check (within 5 min)")
        else:
            lines.append("Why:         NOT started by the smart charge rule "
                         "(manual start, the car's own schedule, or the rule is off/in manual mode)")
            if rule.get("reason"):
                lines.append(f"Rule says:   {rule['reason']}")
        if rule.get("plan"):
            lines.append(f"Plan:        {', '.join(rule['plan'])}")

        price_txt = f" at {price['price_now_ore']:.0f} öre" if price.get("price_now_ore") is not None else ""
        await self.email.send(f"Tesla charging started {self._now_str()}{price_txt}",
                              "Tesla charging STARTED\n\n" + "\n".join(lines) + "\n")

    async def _send_stop(self, stopped_at: float):
        wc, car, rule = self._wc(), self._car(), self._rule_status()
        duration = stopped_at - self._s_start_ts if self._s_start_ts else 0
        wc_kwh = self._s_wc_wh / 1000.0
        kwh = wc_kwh if wc_kwh > 0 else self._s_kwh

        lines = [f"Time:          {self._now_str()}"]
        if duration > 0:
            lines.append(f"Duration:      {_fmt_duration(duration)}")
        lines.append(f"Energy added:  {kwh:.1f} kWh")
        if self._s_kwh > 0.05 and self._s_cost_ore > 0:
            avg_ore = self._s_cost_ore / self._s_kwh
            total_ore = self.pricing.total_from_sum(self._s_cost_ore, self._s_kwh)
            lines.append(f"Total cost:    ~{total_ore / 100:.2f} SEK incl. energy tax and VAT"
                         + (" (add supplier markup + grid fee under 'pricing' in config.json for an exact figure)"
                            if self.pricing.incomplete else " (spot + markup + grid fee + energy tax + VAT)"))
            lines.append(f"  of which spot price only: {self._s_cost_ore / 100:.2f} SEK (avg {avg_ore:.0f} öre/kWh, excl. VAT)")
        if car.get("battery_pct") is not None:
            lines.append(f"Battery:       {car['battery_pct']:.0f}% (last known, may lag a few minutes)")

        # why did it stop?
        if not wc.get("vehicle_connected"):
            why = "car was unplugged"
        elif str(car.get("charge_state", "")).lower() == "complete" or (
                car.get("battery_pct") is not None and car.get("charge_limit_pct")
                and car["battery_pct"] >= car["charge_limit_pct"]):
            why = "charge limit reached"
        elif rule.get("decision") is False:
            why = f"smart charge rule — {rule.get('reason', '')}"
        else:
            why = "stopped by the car, manually, or the rule is off/in manual mode"
        lines.append(f"Why:           {why}")

        subj_kwh = f", {kwh:.1f} kWh" if kwh else ""
        await self.email.send(f"Tesla charging stopped {self._now_str()}{subj_kwh}",
                              "Tesla charging STOPPED\n\n" + "\n".join(lines) + "\n")
