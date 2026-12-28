# HomeControl update

Files (same paths as in your project):
  api/house_cost.py        NEW     whole-house cost over time (smart meter)
  api/alarm_rules.py       NEW     automation: Verisure alarm -> distress
  api/heatpump_rules.py    NEW     automation: heat pump set point follows the electricity price
  api/main.py              edited  endpoints, rule registration, 403 on wrong PIN, rule control endpoint
  devices/reolink_ha.py    NEW     Reolink hub + cameras, distress ("panic") with PIN
  devices/melcloud_ha.py   NEW     Mitsubishi MELCloud heat pump via Home Assistant
  devices/verisure.py      edited  adds "recent_events" (event log) to the snapshot
  static/index.html        edited  house cost card, Cameras, DISTRESS button, Heating section
  static/ui-compact.js     edited  collapsible sections / glance tiles

## Heat pump (config.json)

1. Device (in "devices"):

  "stairs_hp": {
    "type": "melcloud_ha",
    "host": "http://192.168.1.175:8123",
    "token": "<same long-lived token as your other HA devices>",
    "name": "Stairs",
    "poll_interval": 30
  }

   (optional "climate_entity": "climate.stairs" if auto-detection ever picks the wrong one)

2. Rule (in "automation" -> "rules", AFTER the miner rule):

  {
    "type": "heatpump_price_rule",
    "climate_device": "stairs_hp",
    "base_temp": 22.0,
    "max_offset": 1.0,
    "step": 0.5,
    "min_change_minutes": 30,
    "manual_hold_minutes": 120,
    "room_sensor": "living_room_sensor"     <- NEW: living room feedback (optional, see api/heatpump_rules.py)
  }

The comfort temperature and the on/off switch are changed on the dashboard and stored in heatpump_state.json
(add it to .gitignore, like panic_state.json).

## Reolink + alarm (see earlier notes)
  devices -> "reolink": { "type": "reolink_ha", ..., "panic_pin": "1234" }
  automation.rules (last): { "type": "alarm_panic_rule", "verisure_device": "verisure", "camera_device": "reolink",
                             "categories": ["INTRUSION", "SOS"], "dry_run": true }   (see api/alarm_rules.py for how to test and find the real names)

## E-mail (the iCloud mailbox Verisure notifies)

New: api/mailwatch.py (IMAP IDLE watcher), api/mail_reactions.py (where reactions will go), "Mail" section on the dashboard,
GET /api/mail. No extra Python packages needed.

config.json (new top-level section):

  "mail": {
    "enabled": true,
    "host": "imap.mail.me.com",
    "port": 993,
    "username": "yourname@icloud.com",
    "password": "abcd-efgh-ijkl-mnop",
    "folder": "INBOX",
    "allowed_senders": [],
    "max_age_minutes": 30
  }

- password = an iCloud APP-SPECIFIC password: appleid.apple.com -> Sign-In and Security -> App-Specific Passwords
  (the normal Apple ID password does not work for IMAP).
- The first start only notes where the mailbox is: existing mail is ignored. After that every new mail is shown on the
  dashboard (click a row to read it) and passed to react() in api/mail_reactions.py, which does nothing yet.
- Mail that arrives while HomeControl is down is handled when it starts again (if younger than max_age_minutes).
- allowed_senders: once you know the sender address Verisure uses, add it (or a part of it, e.g. "verisure").
  Anybody who knows the mailbox address can send to it, so reactions that do something physical must check mail["trusted"].
- mail_state.json (project root) remembers the last handled mail and the recent list: add it to .gitignore.

## Mail reactions (api/mail_reactions.py)
  Subject "Pålarmat" -> siren-on-event ENABLED on every camera after a delay (mail.arm_delay_seconds, default 180 = 3 min,
  so you can drive away); "Avlarmat" -> DISABLED at once (and cancels a waiting arming).
  Only from a trusted sender: set "allowed_senders" in the "mail" section (e.g. ["verisure"]); until then the mails are
  recorded and the dashboard says "ignored (no sender is trusted yet ...)". Optional: "camera_device": "reolink".
  The Cameras panel shows the current state as a "SIREN ON DETECTION" badge.

Quiet mode was removed (button, logic, config key quiet_max_hours). If it happened to be ON when you update, the first
start puts its switches / the hub alarm volume back to their original values, once.
