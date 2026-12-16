"""
Telling real charging apart from climate/preheat.

The Wall Connector only sees current flowing through the cable. When the car preheats the cabin or battery
while plugged in (e.g. 15 min before leaving), that draw looks exactly like charging. The car itself knows
better: at its charge limit it reports charging_state "Complete" (or "Stopped") during preheating.

effective_charging() therefore combines both: Wall Connector power AND the car not saying "not charging".
"""

from typing import Tuple

FRESH_S = 120   # car data older than this is not used to second-guess the Wall Connector


def car_says_not_charging(cs: dict) -> bool:
    """True when fresh car data says the battery is NOT being charged."""
    if not cs.get("online"):
        return False                      # offline: trust the Wall Connector
    age = cs.get("data_age_s")
    if age is None or age > FRESH_S:
        return False                      # unknown or old data (e.g. last seen before you drove home): trust the Wall Connector
    state = str(cs.get("charge_state", "")).lower()
    if state == "complete":
        return True
    if state == "stopped":
        bat, lim = cs.get("battery_pct"), cs.get("charge_limit_pct")
        return bat is not None and lim is not None and bat >= lim - 1
    return False


def effective_charging(wc_charging: bool, cs: dict) -> Tuple[bool, bool]:
    """Returns (charging, heating_only)."""
    if wc_charging and car_says_not_charging(cs):
        return False, True
    return bool(wc_charging), False
