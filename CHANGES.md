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
    "room_sensor": "living_room_sensor"     <- living room feedback (optional, see api/heatpump_rules.py)
    (battery sensors that report seldom: "sensor_max_age_minutes": 720 and "trim_deadband": 0.5 are the defaults now;
     the rule also learns the sensor's longest quiet gap and moves the trim at most one step per fresh reading)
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

## Tuya devices (closet light on motion, Torkskåp on a timer)

New device type "tuya_ha" (devices/tuya_ha.py). Add to "devices" in config.json (use the device names exactly as
Home Assistant shows them):

  "tuya": {
    "type": "tuya_ha",
    "host": "http://192.168.1.175:8123",
    "token": "<same long-lived token as your other HA devices>",
    "name": "Tuya",
    "poll_interval": 30,
    "motion_lights": [
      { "id": "closet", "name": "Walk-in closet",
        "motion_device": "Motion Sensor Walk In Closet", "light_device": "Light Walk In Closet",
        "extra_light_devices": ["Light Left", "Light Right"],        <- these two follow the closet motion
        "hold_minutes": 5 },
      { "id": "entry", "name": "Entry",
        "motion_device": "Motion Sensor Entry", "light_device": "Light Entry", "hold_minutes": 5 },
      { "id": "stairs", "name": "Stairs",
        "motion_device": "Motion Sensor Stairs", "light_device": "Light Stairs", "hold_minutes": 5 }
    ],
    "timed_plugs": [
      { "id": "torkskap", "name": "Torkskåp", "device": "Torkskåp",
        "default_minutes": 180, "max_minutes": 480, "presets_minutes": [60, 120, 180, 240, 360] }
    ]
  }

- One motion light can switch several lights together (extra_light_devices); each light is handled on its own,
  so one that was already on by hand is left alone.
- The light switches on the moment HomeControl is told about the motion (Home Assistant pushes it over a WebSocket,
  no polling) and off "hold_minutes" after the LAST motion. A light that was already on (by hand) is left alone.
- Torkskåp always runs on a timer: start it with a duration on the dashboard; if it is switched on in any other way
  (Tuya app, button) a default timer is added. At the end it is switched off, retrying until it really is off.
- Timers and countdowns are stored in tuya_state.json (project root, add it to .gitignore) and survive a restart.
- No extra Python packages are needed (the WebSocket client is built in).
