"""
Reactions to incoming e-mail (the Verisure notifications).

react() is called by api/mailwatch.py for every NEW message, normally within a few seconds of its arrival. Mail that
is older than max_age_minutes (e.g. arrived while HomeControl was down) is recorded but does not reach this function.

`mail` (dict): uid, received, subject, from, from_addr, to, date, body, message_id, trusted, auth, stale
`ctx`:         ctx.registry  (devices: ctx.registry.get("reolink") ...),
               ctx.automator (rules), ctx.cfg (config.json)

Return a short text describing what was done: it is shown next to the mail on the dashboard.

Reactions implemented

  Subject "Pålarmat" (alarm armed)    -> siren-on-event ENABLED on every camera, after a delay (default 3 minutes,
                                         "mail.arm_delay_seconds") so you can leave the house without setting it off
  Subject "Avlarmat" (alarm disarmed) -> siren-on-event DISABLED on every camera at once; this also cancels an
                                         arming that is still waiting for its delay

  - Only mail from a TRUSTED sender counts: mail["trusted"] must be True, i.e. the sender address contains one of
    "mail.allowed_senders" in config.json. With an empty list nothing is done (the dashboard says why).
  - The subject is compared ignoring upper/lower case and accents ("Pålarmat" = "PÅLARMAT" = "Palarmat"), as a whole
    word, so "Verisure: Pålarmat (Hemma)" matches too. A subject with both words does nothing.
  - "siren-on-event" is the camera setting that lets the camera sound its siren when it detects something (the same
    switch of the cameras). It is NOT the siren itself: the DISTRESS button does that.
  - The camera device is "mail.camera_device" in config.json (default "reolink").
  - A second "Pålarmat" while one is waiting does not restart the delay. If the siren is already enabled nothing is
    delayed. A waiting arming is remembered across a restart of HomeControl.
"""

import logging
import re
import unicodedata
from datetime import datetime

log = logging.getLogger("mail_reactions")

_ARM = re.compile(r"\bpalarmat\b")
_DISARM = re.compile(r"\bavlarmat\b")


def _norm(text: str) -> str:
    """Lower case, accents removed (å -> a), so 'Pålarmat' also matches when the mail uses a decomposed å."""
    t = unicodedata.normalize("NFKD", text or "").casefold()
    return "".join(c for c in t if not unicodedata.combining(c))


def classify(subject: str):
    """'arm' / 'disarm' / None"""
    s = _norm(subject)
    arm, disarm = bool(_ARM.search(s)), bool(_DISARM.search(s))
    if arm == disarm:                      # neither word, or both: ambiguous -> do nothing
        return None
    return "arm" if arm else "disarm"


async def react(mail: dict, ctx) -> str:
    log.info("e-mail: %r from %s (trusted=%s)", mail["subject"], mail["from_addr"], mail["trusted"])
    action = classify(mail["subject"])
    if action is None:
        return ""

    if mail.get("trusted") is not True:
        why = ("no sender is trusted yet: set mail.allowed_senders in config.json" if mail.get("trusted") is None
               else f"sender {mail['from_addr']} is not in mail.allowed_senders")
        log.warning("'%s' mail ignored: %s", mail["subject"], why)
        return f"ignored ({why})"

    cam_id = (ctx.cfg.get("mail") or {}).get("camera_device", "reolink")
    cam = ctx.registry.get(cam_id)
    if cam is None or not hasattr(cam, "set_siren_on_event"):
        return f"ERROR: camera device '{cam_id}' not found"
    arm = action == "arm"
    delay = float((ctx.cfg.get("mail") or {}).get("arm_delay_seconds", 180))
    try:
        res = await (cam.arm_siren_on_event(delay) if arm else cam.set_siren_on_event(False))
    except Exception as e:
        log.error("could not switch the camera sirens (%s): %s", action, e)
        return f"ERROR: {e}"
    if arm and res.get("already"):
        text = "Siren on cameras is already ENABLED"
    elif arm and res.get("pending"):
        at = datetime.fromisoformat(res["at"])
        text = (f"Siren on cameras already waiting to be ENABLED at {at:%H:%M:%S}" if res.get("existing")
                else f"Siren on cameras will be ENABLED at {at:%H:%M:%S} (in {delay / 60:g} min)")
    else:
        text = (("Waiting arming cancelled; " if res.get("cancelled_pending") else "") +
                f"Siren on cameras {'ENABLED' if arm else 'DISABLED'} ({res['sent']} of {res['total']} switches)")
        if res.get("errors"):
            text += " — errors: " + "; ".join(res["errors"])
    log.warning("%s", text)
    return text
