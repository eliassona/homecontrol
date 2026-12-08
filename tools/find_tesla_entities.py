#!/usr/bin/env python3
"""
Find your Tesla's Home Assistant entities and print the config block for
HomeControl's "tesla_car" device.

Usage (from the project root, same Python/venv as HomeControl):
  python3 tools/find_tesla_entities.py
  python3 tools/find_tesla_entities.py --prefix model_y        # force the car name
  python3 tools/find_tesla_entities.py --host http://192.168.1.175:8123 --token XXXX

By default host/token are read from config.json (the "home_assistant" device).
Writes ha_tesla_entities.txt (no token inside) that you can send for help.
"""
import argparse
import json
import sys
import urllib.error
import urllib.request

# role -> entity id pattern ({p} = car prefix)
ROLES = {
    "battery_level":  "sensor.{p}_battery_level",
    "charge_state":   "sensor.{p}_charging",
    "charge_switch":  "switch.{p}_charge",
    "charge_cable":   "binary_sensor.{p}_charge_cable",
    "charge_limit":   "number.{p}_charge_limit",
    "charge_current": "number.{p}_charge_current",
    "charger_power":  "sensor.{p}_charger_power",
    "time_to_full":   "sensor.{p}_time_to_full_charge",
    "battery_range":  "sensor.{p}_battery_range",
    "status":         "binary_sensor.{p}_status",
    "wake":           "button.{p}_wake",
    "inside_temp":    "sensor.{p}_inside_temperature",
    "outside_temp":   "sensor.{p}_outside_temperature",
}

# keywords used to suggest similarly named entities when an expected one is missing
HINTS = {
    "inside_temp":   ("inside", "cabin", "temperature"),
    "outside_temp":  ("outside", "temperature"),
    "time_to_full":  ("full", "time_to"),
    "charger_power": ("power",),
    "charge_cable":  ("cable", "plug"),
    "charge_state":  ("charging",),
}
REQUIRED = ("battery_level", "charge_state", "charge_switch")


def fetch_states(host: str, token: str) -> list:
    req = urllib.request.Request(
        host.rstrip("/") + "/api/states",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())


def find_prefixes(ids: set) -> list:
    """A car prefix has BOTH sensor.<p>_battery_level and switch.<p>_charge."""
    out = []
    for eid in ids:
        if eid.startswith("sensor.") and eid.endswith("_battery_level"):
            p = eid[len("sensor."):-len("_battery_level")]
            if f"switch.{p}_charge" in ids:
                out.append(p)
    return sorted(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--host")
    ap.add_argument("--token")
    ap.add_argument("--prefix", help="car name prefix, e.g. model_y")
    a = ap.parse_args()

    host, token = a.host, a.token
    if not (host and token):
        try:
            cfg = json.load(open(a.config))
            ha = cfg["devices"]["home_assistant"]
            host, token = host or ha["host"], token or ha["token"]
        except Exception as e:
            sys.exit(f"Could not read host/token from {a.config}: {e}\nUse --host and --token.")

    try:
        states = fetch_states(host, token)
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"Cannot reach Home Assistant at {host}: {e}")

    by_id = {s["entity_id"]: s for s in states}
    ids = set(by_id)

    prefixes = [a.prefix] if a.prefix else find_prefixes(ids)
    if not prefixes:
        print("No car found automatically (looked for sensor.<name>_battery_level + switch.<name>_charge).")
        print("Writing a list of everything that looks Tesla-related instead.\n")

    lines = []
    for p in prefixes:
        print(f"=== Car prefix: {p} ===")
        found, missing = {}, []
        for role, pat in ROLES.items():
            eid = pat.format(p=p)
            if eid in by_id:
                s = by_id[eid]
                unit = (s.get("attributes") or {}).get("unit_of_measurement") or ""
                print(f"  OK       {role:<15} {eid}  = {s['state']} {unit}")
                found[role] = eid
            else:
                missing.append(role)
                print(f"  missing  {role:<15} {eid}")
                keys = HINTS.get(role, ())
                similar = sorted(e for e in ids
                                 if e.split(".", 1)[1].startswith(p + "_")
                                 and any(k in e for k in keys))
                for e in similar[:5]:
                    print(f"             maybe: {e}  = {by_id[e]['state']}")
        bad = [r for r in REQUIRED if r not in found]
        if bad:
            print(f"\n  !! Required roles not found: {bad}. See the entity list in ha_tesla_entities.txt")
        print("\nPaste into config.json -> devices -> tesla_car -> entities:\n")
        print(json.dumps(found, indent=2))
        print()

    # Dump for sharing: everything whose id/name smells like a Tesla or the prefixes
    keys = [p for p in prefixes] + ["tesla"]
    for eid in sorted(ids):
        if any(k and k in eid for k in keys):
            s = by_id[eid]
            attrs = s.get("attributes") or {}
            lines.append(f"{eid} | {s['state']} | {attrs.get('unit_of_measurement') or ''} | {attrs.get('friendly_name') or ''}")
    with open("ha_tesla_entities.txt", "w") as f:
        f.write("\n".join(lines) + "\n")
    print(f"Wrote {len(lines)} entities to ha_tesla_entities.txt (contains no token).")


if __name__ == "__main__":
    main()
