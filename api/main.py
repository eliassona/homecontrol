"""
HomeControl API — Raspberry Pi Home Automation
FastAPI backend. Each device is a plugin in devices/.
Config is loaded from config.json at the project root.
"""

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response
from datetime import datetime

from devices.registry import DeviceRegistry
from devices.s9_miner import S9Miner
from devices.electricity_price import ElectricityPrice
from devices.outside_weather import OutsideWeather
from devices.verisure import VerisureSystem
from devices.smart_meter import SmartMeterGateway
from devices.shelly_ht import ShellyHT
from devices.tesla_wall_connector import TeslaWallConnector
from devices.tesla_car import TeslaCar
from devices.tesla_ha import TeslaCarHA
from devices.bitcoin_market import BitcoinMarket
from devices.shelly_bulb import ShellyBulb
from devices.home_assistant import HomeAssistant
from devices.roborock_ha import RoborockHA
from devices.lg_thinq_ha import LgThinqHA
from devices.reolink_ha import ReolinkHA
from devices.melcloud_ha import MelcloudHA
from devices.tuya_ha import TuyaHA
from api.automator import Automator, RULE_CLASSES
from api.tesla_rules import TeslaSmartChargeRule
from api.alarm_rules import AlarmPanicRule
from api.heatpump_rules import HeatPumpPriceRule
from api.mailwatch import MailWatcher
import api.mail_reactions as mail_reactions
import api.tesla_rules as tesla_rules_module
from api.pricing import Pricing
from api.notifier import ChargeNotifier, EmailSender
from api.recorder import ChargeRecorder
from api.house_cost import HouseCostRecorder

# Register the smart charging rule with the automator
RULE_CLASSES["tesla_smart_charge_rule"] = TeslaSmartChargeRule
RULE_CLASSES["alarm_panic_rule"] = AlarmPanicRule
RULE_CLASSES["heatpump_price_rule"] = HeatPumpPriceRule

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)

# ── Config ───────────────────────────────────────────────────────────────────

CONFIG_PATH = Path(__file__).parent.parent / "config.json"

def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return json.load(f)

cfg = load_config()

# ── Device factory ────────────────────────────────────────────────────────────

DEVICE_CLASSES = {
    "s9_miner":             S9Miner,
    "electricity_price":    ElectricityPrice,
    "outside_weather":      OutsideWeather,
    "verisure":             VerisureSystem,
    "smart_meter_gateway":  SmartMeterGateway,
    "shelly_ht":            ShellyHT,
    "tesla_wall_connector": TeslaWallConnector,
    "tesla_car":            TeslaCar,       # direct Tesla Fleet API (legacy)
    "tesla_car_ha":         TeslaCarHA,     # via Home Assistant (recommended)
    "bitcoin_market":       BitcoinMarket,
    "shelly_bulb":          ShellyBulb,
    "home_assistant":       HomeAssistant,
    "roborock_ha":          RoborockHA,
    "lg_thinq_ha":          LgThinqHA,
    "reolink_ha":           ReolinkHA,
    "melcloud_ha":          MelcloudHA,
    "tuya_ha":              TuyaHA,
}

def build_device(device_cfg: dict):
    device_type = device_cfg["type"]
    cls = DEVICE_CLASSES.get(device_type)
    if not cls:
        raise ValueError(f"Unknown device type '{device_type}'. "
                         f"Add it to DEVICE_CLASSES in main.py.")
    kwargs = {k: v for k, v in device_cfg.items() if k != "type"}
    return cls(**kwargs)

# ── App ──────────────────────────────────────────────────────────────────────

app = FastAPI(title="HomeControl API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

registry  = DeviceRegistry()
automator = None
notifier  = None
recorder  = None
house_recorder = None
mail_watcher = None

@app.on_event("startup")
async def startup():
    global automator, notifier, recorder, house_recorder, mail_watcher

    for device_id, device_cfg in cfg.get("devices", {}).items():
        device = build_device(device_cfg)
        registry.register(device_id, device)
        print(f"  Registered: {device_id} ({device_cfg['type']})")

    await registry.start_all()

    rules_cfg = cfg.get("automation", {}).get("rules", [])
    automator = Automator(registry, rules_cfg)
    tesla_rules_module.PRICING = Pricing(cfg.get("pricing", {}))
    await automator.start()

    # Email notifications when Tesla charging starts/stops
    notifier = ChargeNotifier(registry, lambda: automator, cfg.get("notifications", {}), cfg.get("pricing", {}))
    await notifier.start()

    # Charging history (SQLite) for the dashboard
    recorder = ChargeRecorder(registry, cfg.get("history", {}), cfg.get("pricing", {}))
    await recorder.start()
    if recorder.enabled:
        tesla_rules_module.KWH_PER_PCT_PROVIDER = recorder.learned_kwh_per_pct
        recorder.get_rule_status = lambda: next(
            (r.status() for r in automator._rules if getattr(r, "name", "") == "tesla_smart_charge_rule"), {})

    # Whole-house electricity cost (smart meter counters x spot price), same SQLite file
    house_recorder = HouseCostRecorder(registry, cfg.get("history", {}), cfg.get("pricing", {}))
    await house_recorder.start()

    # E-mail (iCloud mailbox that Verisure notifies): react within seconds of a mail arriving (IMAP IDLE)
    mail_watcher = MailWatcher(cfg.get("mail", {}), mail_reactions.react,
                               SimpleNamespace(registry=registry, automator=automator, cfg=cfg))
    await mail_watcher.start()

    print(f"HomeControl running — {len(registry.list_devices())} device(s), "
          f"{len(rules_cfg)} rule(s)")

    # Restore persisted manual mode
    if _manual_mode:
        automator.set_manual(True)
        print(f"  Manual mode restored from state.json")

@app.on_event("shutdown")
async def shutdown():
    if notifier:
        await notifier.stop()
    if recorder:
        await recorder.stop()
    if house_recorder:
        await house_recorder.stop()
    if mail_watcher:
        await mail_watcher.stop()
    if automator:
        await automator.stop()
    await registry.stop_all()

# ── Routes ───────────────────────────────────────────────────────────────────

@app.get("/api/status")
async def get_status():
    return {
        "timestamp": datetime.utcnow().isoformat(),
        "devices": await registry.snapshot_all(),
    }

@app.get("/api/devices")
async def list_devices():
    return registry.list_devices()

@app.get("/api/devices/{device_id}")
async def get_device(device_id: str):
    device = registry.get(device_id)
    if not device:
        raise HTTPException(status_code=404, detail=f"Device '{device_id}' not found")
    return await device.snapshot()

@app.get("/api/cameras/{device_id}/{camera_id}/snapshot")
async def camera_snapshot(device_id: str, camera_id: str, size: str = "thumb"):
    """Current picture of a camera, fetched through Home Assistant (keeps the HA token away from the browser)."""
    dev = registry.get(device_id)
    if not dev or not hasattr(dev, "get_image"):
        raise HTTPException(status_code=404, detail=f"Device '{device_id}' has no cameras")
    try:
        data, ctype = await dev.get_image(camera_id, size == "full")
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    return Response(content=data, media_type=ctype, headers={"Cache-Control": "no-store"})

@app.post("/api/devices/{device_id}/command")
async def send_command(device_id: str, payload: dict):
    """Send a command to a device. Payload: {"command": "...", "params": {...}}"""
    device = registry.get(device_id)
    if not device:
        raise HTTPException(status_code=404, detail=f"Device '{device_id}' not found")
    try:
        result = await device.command(payload.get("command"), payload.get("params", {}))
    except PermissionError as e:                       # e.g. wrong / missing PIN
        raise HTTPException(status_code=403, detail=str(e))
    return {"ok": True, "result": result}

# ── Persistent state ─────────────────────────────────────────────────────────
import json as _json

STATE_PATH = Path(__file__).parent.parent / "state.json"

def _load_state() -> dict:
    try:
        with open(STATE_PATH) as f:
            return _json.load(f)
    except Exception:
        return {}

def _save_state(state: dict):
    try:
        with open(STATE_PATH, "w") as f:
            _json.dump(state, f, indent=2)
    except Exception as e:
        logging.warning(f"Could not save state: {e}")

_state = _load_state()
_manual_mode: bool = bool(_state.get("manual_mode", False))

@app.get("/api/automation")
async def get_automation():
    """Return automation rule config (for dashboard display)."""
    return cfg.get("automation", {})

@app.get("/api/automation/status")
async def get_automation_status():
    """Live decision + plan of every rule that exposes status() (e.g. Tesla smart charging)."""
    if not automator:
        return {}
    return {
        r.name: r.status()
        for r in automator._rules
        if hasattr(r, "status")
    }

@app.post("/api/automation/{rule_name}/control")
async def control_rule(rule_name: str, payload: dict):
    """Change settings of a rule that supports it (e.g. heat pump comfort temperature / on-off)."""
    rule = next((r for r in (automator._rules if automator else [])
                 if r.name == rule_name and hasattr(r, "control")), None)
    if not rule:
        raise HTTPException(status_code=404, detail=f"Rule '{rule_name}' not found or not controllable")
    try:
        status = await rule.control(payload or {})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "status": status}

@app.get("/api/mail")
async def get_mail():
    """Mail watcher status and the most recent e-mails (subject, sender, text, what HomeControl did about them)."""
    if not mail_watcher:
        return {"status": {"state": "disabled"}, "mails": []}
    return {"status": mail_watcher.status(), "mails": mail_watcher.recent}

@app.get("/api/charging/history")
async def charging_history(date: str = None):
    """Charging sessions, energy, cost and timeline for a day (default: today, since midnight)."""
    if not recorder or not recorder.enabled:
        raise HTTPException(status_code=404, detail="Charging history is disabled")
    try:
        return await recorder.query(date)
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")

@app.get("/api/charging/costs")
async def charging_costs(days: int = 60):
    """Cost of charging the car per day / month / year (summaries are kept forever)."""
    if not recorder or not recorder.enabled:
        raise HTTPException(status_code=404, detail="Charging history is disabled")
    return await recorder.costs_overview(max(1, min(days, 366)))

@app.post("/api/charging/costs/rebuild")
async def charging_costs_rebuild():
    """Recompute the daily summaries from the raw samples that still exist (e.g. after changing 'pricing')."""
    if not recorder or not recorder.enabled:
        raise HTTPException(status_code=404, detail="Charging history is disabled")
    return {"days_rewritten": await recorder.rebuild_daily()}

@app.get("/api/power/costs")
async def power_costs(days: int = 60):
    """Cost of the whole house's electricity (smart meter) per hour today / day / month / year."""
    if not house_recorder or not house_recorder.enabled:
        raise HTTPException(status_code=404, detail="House cost history is disabled")
    return await house_recorder.overview(max(1, min(days, 366)))

@app.post("/api/power/costs/rebuild")
async def power_costs_rebuild():
    """Recompute the house daily summaries from the raw 15-min slots (e.g. after changing 'pricing')."""
    if not house_recorder or not house_recorder.enabled:
        raise HTTPException(status_code=404, detail="House cost history is disabled")
    return {"days_rewritten": await house_recorder.rebuild_daily()}

@app.get("/api/appliances/{device_id}/costs")
async def appliance_costs(device_id: str):
    """Energy cost (today / yesterday / month / last month / last run) of an appliance that reports energy."""
    dev = registry.get(device_id)
    if not dev:
        raise HTTPException(status_code=404, detail=f"Device '{device_id}' not found")
    if not recorder or not recorder.enabled:
        raise HTTPException(status_code=404, detail="Cost tracking needs the charging history recorder")
    return await recorder.appliance_costs(device_id, dev.cached_snapshot())

@app.post("/api/notifications/test")
async def test_email():
    """Send a test email using the configured SMTP settings."""
    sender = EmailSender(cfg.get("notifications", {}).get("email", {}))
    if not sender.ready:
        raise HTTPException(status_code=400, detail="Email is not configured/enabled in config.json -> notifications.email")
    ok = await sender.send("HomeControl test email", "If you can read this, email notifications work.\n")
    return {"ok": ok}

@app.get("/api/automation/mode")
async def get_mode():
    return {"manual": _manual_mode}

@app.post("/api/automation/mode")
async def set_mode(payload: dict):
    global _manual_mode, _state
    _manual_mode = bool(payload.get("manual", False))
    if automator:
        automator.set_manual(_manual_mode)
    _state["manual_mode"] = _manual_mode
    _save_state(_state)
    return {"manual": _manual_mode}

@app.get("/api/config")
async def get_config():
    # Include device-level config that the dashboard needs (non-sensitive only)
    device_cfg = {}
    for k, v in cfg.get("devices", {}).items():
        device_cfg[k] = {dk: dv for dk, dv in v.items()
                         if dk not in ("password", "username", "token", "token_file", "cookie_file", "panic_pin")}
    return {
        "dashboard":  cfg.get("dashboard", {}),
        "devices":    device_cfg,
        "automation": cfg.get("automation", {}),
    }

# ── Dashboard ─────────────────────────────────────────────────────────────────

app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
async def dashboard():
    return FileResponse("static/index.html")

@app.get("/api/elcentral")
async def get_elcentral():
    """Return the electrical panel circuit information."""
    elcentral_path = Path(__file__).parent.parent / "elcentral_information.json"
    try:
        with open(elcentral_path) as f:
            return json.load(f)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="elcentral_information.json not found")

@app.get("/api/elcentral/phase/{phase}")
async def get_phase_circuits(phase: str):
    """Return circuits for a specific phase (L1, L2, L3)."""
    elcentral_path = Path(__file__).parent.parent / "elcentral_information.json"
    try:
        with open(elcentral_path) as f:
            data = json.load(f)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="elcentral_information.json not found")

    phase = phase.upper()
    circuits = [
        c for c in data["panel"]["circuits"]
        if phase in c.get("phases", [])
    ]
    return {
        "phase": phase,
        "circuits": circuits,
        "row": data["phase_rows"].get(phase, {}).get("row"),
    }

@app.get("/simple")
async def simple_dashboard():
    return FileResponse("static/simple.html")

@app.get("/sasha")
async def sasha_dashboard():
    return FileResponse("static/sasha.html")

@app.get("/torkskap.html")
@app.get("/torkskap")
async def torkskap_page():
    return FileResponse("static/torkskap.html")
