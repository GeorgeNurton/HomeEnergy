"""Polls the inverter, Octopus and Ohme in the background and serves the phone dashboard.

Standard library only, so the Pi needs nothing installed beyond Python.
Run:  python -m homeenergy  (settings in config.toml, keys in secrets.toml)
"""
import json
import logging
import threading
import time
import tomllib
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .advice import advise
from .controller import Controller
from .costs import CostTracker
from .usage import UsageLog
from .givenergy import Inverter
from .octopus import Octopus, cheap_now
from .ohme import Ohme
from .shelly import ShellySwitch
from .granny import GrannyControl
from .hotwater import HotWater
from .warnings import Warnings
from .anker import Anker, AnkerControl
from .solar import SolarForecast

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).resolve().parent / "static"
log = logging.getLogger("homeenergy")
ALERT_AFTER_S = 5 * 60   # a source failing for this long raises an alert
# Octopus only matters for daytime extra slots (the night charge is set on the inverter and the
# Shelly themselves), and its servers have bad days: only raise the alarm after an hour of failures.
ALERT_AFTER = {"rates": 3600, "dispatches": 3600, "weather_warnings": 6 * 3600}
RETRY_S = 120             # after a failure, try again this soon (not the source's normal interval)
SOURCE_NAMES = {"inverter": "Inverter", "rates": "Octopus prices", "dispatches": "Octopus slots",
                "ohme": "Ohme charger", "granny": "Granny charger (Shelly)", "granny_control": "Granny charger control",
                "immersion": "Immersion (Shelly)", "immersion_control": "Immersion control", "control": "Battery control",
                "anker": "Anker battery", "anker_control": "Anker control"}


class EventLog:
    """Permanent log of what the system did and what went wrong: one JSON line per event.
    Only events are written (a handful a day), so it's easy on the SD card."""

    MAX_BYTES = 2_000_000

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()

    def add(self, kind, text, level="info", **extra):
        e = {"time": time.time(), "kind": kind, "level": level, "text": text, **extra}
        with self.lock:
            try:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(e) + "\n")
                if self.path.stat().st_size > self.MAX_BYTES:   # keep the newest half
                    lines = self.path.read_text(encoding="utf-8").splitlines(True)
                    self.path.write_text("".join(lines[len(lines) // 2:]), encoding="utf-8")
            except OSError as err:
                log.warning("could not write event log: %s", err)
        (log.error if level == "error" else log.info)("%s: %s", kind.upper(), text)

    def recent(self, n=300):
        with self.lock:
            try:
                lines = self.path.read_text(encoding="utf-8").splitlines()
            except OSError:
                return []
        out = []
        for line in lines[-n:]:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out[::-1]


class State:
    """Latest reading from each source plus a day of one-minute inverter history,
    held in memory only (keeps the SD card from being written to all day)."""

    def __init__(self, car_check="ohme", car_min_w=1400, battery_kwh=0):
        self.lock = threading.Lock()
        self.car_check = car_check    # how to tell the car is charging: ohme / load / slot
        self.car_min_w = car_min_w
        self.battery_kwh = battery_kwh  # 0 = work it out from the inverter
        self.data = {}      # source -> latest result
        self.errors = {}    # source -> last error text (cleared on success)
        self.error_since = {}  # source -> when it started failing
        self.history = deque(maxlen=24 * 60)
        self.alerts_cache = []
        self._last_minute = None

    def set(self, source, value):
        with self.lock:
            self.data[source] = value
            self.errors.pop(source, None)
            self.error_since.pop(source, None)
            if source == "inverter":
                minute = int(value["time"] // 60)
                if minute != self._last_minute:
                    self._last_minute = minute
                    self.history.append({k: value[k] for k in
                                         ("time", "solar_w", "house_w", "grid_w", "battery_w", "battery_pct")})

    def fail(self, source, msg):
        with self.lock:
            self.errors[source] = msg
            self.error_since.setdefault(source, time.time())

    def alerts(self):
        """Problems worth a red banner: anything failing for a while, or a control error."""
        out = []
        with self.lock:
            now = time.time()
            for src, since in self.error_since.items():
                if now - since >= ALERT_AFTER.get(src, ALERT_AFTER_S):
                    out.append(f"{SOURCE_NAMES.get(src, src)} not answering since "
                               f"{time.strftime('%H:%M', time.localtime(since))}: {self.errors.get(src)}")
            ctl = self.data.get("control") or {}
            if ctl.get("error"):
                out.append(f"Battery control: {ctl['error']}")
            inv = self.data.get("inverter")
            if inv and now - inv["time"] > ALERT_AFTER_S and "inverter" not in self.error_since:
                out.append("Inverter readings have stopped")
        return out

    def snapshot(self):
        with self.lock:
            d = dict(self.data)
            octo_rates = (d.get("rates") or {}).get("rates")
            planned = self._merge_ohme_slots(d)
            cheap, price, why = cheap_now(octo_rates, planned)
            dispatches = d.get("dispatches")
            if planned and not dispatches:
                dispatches = {"planned": planned}
            if dispatches and octo_rates:
                # Mark slots that reach outside the night window: those are the *extra* cheap
                # house time. Slots inside the night window only steer the car.
                low = min(r["p"] for r in octo_rates)
                nights = [(r["from"], r["to"]) for r in octo_rates if r["p"] <= low + 0.01]
                dispatches = dict(dispatches, planned=[
                    dict(p, extra=not any(f <= _z(p["start"]) and _z(p["end"]) <= (t or "9999")
                                          for f, t in nights))
                    for p in planned or []])
            car = self._car(d)
            if why == "smart charge slot":
                # A daytime slot only gives the house the cheap rate once the car is actually
                # charging, so check that too.
                if car["charging"]:
                    why = "smart slot, car charging"
                else:
                    cheap, why = False, "smart slot, car not charging yet"
                    rates = (d.get("rates") or {}).get("rates") or []
                    price = max((r["p"] for r in rates), default=price)
            return {
                "latest": d.get("inverter"),
                "rates": d.get("rates"),
                "dispatches": dispatches,
                "extras": extra_times(planned, octo_rates),
                "ohme": d.get("ohme"),
                "granny": d.get("granny"),
                "granny_control": d.get("granny_control"),
                "immersion": d.get("immersion"),
                "immersion_control": d.get("immersion_control"),
                "weather_warnings": d.get("weather_warnings"),
                "anker": d.get("anker"),
                "anker_control": d.get("anker_control"),
                "car": car,
                "battery_kwh": self._battery_kwh(d.get("inverter")),
                "control": d.get("control"),
                "cheap": {"now": cheap, "price_p": price, "why": why} if octo_rates is not None else None,
                "errors": dict(self.errors),
                "error": self.errors.get("inverter"),
                "history": list(self.history),
                "alerts": list(self.alerts_cache),
                "costs": d.get("costs"),
                "solar_forecast": d.get("solar_forecast"),
            }

    def _merge_ohme_slots(self, d):
        """Octopus's slot list, plus any slot only the Ohme knows about. On Intelligent Octopus
        the Ohme's plan comes from Octopus, and Octopus's own list sometimes misses a slot
        (seen 2 Dec 2026: 19:06-19:30 on the Ohme, absent from Octopus's list)."""
        planned = list((d.get("dispatches") or {}).get("planned") or [])
        ohme = d.get("ohme")
        intelligent = "intelligent" in str((d.get("rates") or {}).get("name", "")).lower()
        if not intelligent or not ohme or time.time() - ohme.get("time", 0) > 120:
            return planned or (d.get("dispatches") or {}).get("planned")
        for s in ohme.get("slots") or []:
            a, b = _dt(s["start"]), _dt(s["end"])
            covered = any(_dt(p["start"]) <= a and b <= _dt(p["end"]) for p in planned)
            if not covered and b > a:
                planned.append({"device": "OHME", "start": s["start"], "end": s["end"],
                                "type": "OHME_PLAN", "kwh": None})
        planned.sort(key=lambda p: _dt(p["start"]))
        return planned

    def _car(self, d):
        """Is the car charging right now? charging = True / False / None (can't tell)."""
        now = time.time()
        if self.car_check == "slot":   # trust Octopus: a slot means the car has been told to charge
            return {"charging": True, "how": "trusting the Octopus slot"}
        if self.car_check == "load":   # the charger shows up in the house load
            inv = d.get("inverter")
            if not inv or now - inv["time"] > 120:
                return {"charging": None, "how": "no fresh inverter reading"}
            return {"charging": inv["house_w"] >= self.car_min_w,
                    "how": f"house using {inv['house_w'] / 1000:.1f} kW"}
        ohme = d.get("ohme")
        if not ohme or now - ohme["time"] > 120:
            return {"charging": None, "how": "no fresh Ohme reading"}
        return {"charging": bool(ohme.get("charging")), "how": "Ohme"}

    def _battery_kwh(self, inv):
        if self.battery_kwh:
            return self.battery_kwh
        ah = (inv or {}).get("battery_ah")
        return round(ah * 51.2 / 1000, 1) if ah else None   # GivEnergy batteries run at 51.2 V


def extra_times(planned, rates):
    """The parts of the car's slots that fall OUTSIDE the night cheap window, merged and sorted.
    Those are the only times worth telling people about: the night is cheap anyway."""
    if not rates:
        return []
    low = min(r["p"] for r in rates)
    nights = [(_dt(r["from"]), _dt(r["to"])) for r in rates if r["p"] <= low + 0.01 and r["to"]]
    pieces = []
    for p in planned or []:
        parts = [(_dt(p["start"]), _dt(p["end"]))]
        for nf, nt in nights:
            nxt = []
            for a, b in parts:
                if b <= nf or a >= nt:
                    nxt.append((a, b))
                    continue
                if a < nf:
                    nxt.append((a, nf))
                if b > nt:
                    nxt.append((nt, b))
            parts = nxt
        pieces += [x for x in parts if x[1] > x[0]]
    pieces.sort()
    merged = []
    for a, b in pieces:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return [{"start": a.isoformat(), "end": b.isoformat()} for a, b in merged]


def _dt(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _z(ts):
    """Any ISO time -> 'YYYY-MM-DDTHH:MM:SSZ' in UTC, so times compare as plain text."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def poller(name, fn, state, interval, delay=0):
    """Call fn every `interval` seconds forever; one source failing never stops the others."""
    time.sleep(delay)
    while True:
        try:
            state.set(name, fn())
            wait = interval
        except Exception as e:
            log.warning("%s failed: %s", name, e)
            state.fail(name, f"{type(e).__name__}: {e}")
            wait = min(interval, RETRY_S)      # don't leave a long-interval source broken for ages
        time.sleep(wait)


def _log_page(events):
    rows = []
    for e in events:
        t = time.strftime("%a %d %b %H:%M:%S", time.localtime(e["time"]))
        cls = ' class="err"' if e.get("level") == "error" else ""
        extra = f' <span class="m">battery {e["battery_pct"]}%</span>' if e.get("battery_pct") is not None else ""
        text = str(e.get("text", "")).replace("&", "&amp;").replace("<", "&lt;")
        rows.append(f"<tr{cls}><td>{t}</td><td>{e.get('kind', '')}</td><td>{text}{extra}</td></tr>")
    body = "".join(rows) or "<tr><td>Nothing logged yet</td></tr>"
    return LOG_PAGE.replace("{rows}", body)


LOG_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Home Energy log</title>
<style>
:root { --bg:#f4f5f7; --text:#18202a; --muted:#6b7684; --line:#e3e6ea; --err:#d9480f; }
@media (prefers-color-scheme: dark) { :root { --bg:#0f1720; --text:#eef2f6; --muted:#93a0ae; --line:#263241; --err:#ff8a4c; } }
body { margin:0; background:var(--bg); color:var(--text); font:14px/1.4 system-ui,sans-serif; }
main { max-width:760px; margin:0 auto; padding:16px; }
a { color:inherit; } table { width:100%; border-collapse:collapse; }
td { padding:6px 4px; border-bottom:1px solid var(--line); vertical-align:top; }
td:first-child { white-space:nowrap; color:var(--muted); } td:nth-child(2) { color:var(--muted); }
tr.err td { color:var(--err); } .m { color:var(--muted); }
</style></head><body><main><h1>Event log</h1><p><a href="/">&larr; dashboard</a> &middot; newest first</p>
<table>{rows}</table></main></body></html>"""


def make_handler(state, events, switches=None):
    switches = switches or {}      # key -> function(what, minutes) for the boost / stop buttons

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif self.path in ("/wall", "/wall.html"):
                self._send(200, (STATIC / "wall.html").read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/log":
                self._send(200, _log_page(events.recent()).encode(), "text/html; charset=utf-8")
            elif self.path == "/api/status":
                snap = state.snapshot()
                # Changes when a page is updated, so an always-on display can reload itself
                snap["page_version"] = int(max(p.stat().st_mtime for p in STATIC.glob("*.html")))
                try:
                    snap["advice"] = advise(snap)
                except Exception as e:  # never let the advice break the dashboard
                    snap["advice"] = {"colour": "grey", "title": "Advice unavailable", "detail": str(e), "next": ""}
                self._send(200, json.dumps(snap).encode(), "application/json")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            # /api/immersion/boost?min=60   /api/immersion/stop   (home network only, like the rest)
            from urllib.parse import urlparse, parse_qs
            u = urlparse(self.path)
            parts = u.path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "api" and parts[1] in switches and parts[2] in ("boost", "stop"):
                try:
                    minutes = int(parse_qs(u.query).get("min", ["60"])[0])
                    if not 5 <= minutes <= 240:
                        raise ValueError("boost must be 5-240 minutes")
                    result = switches[parts[1]](parts[2], minutes)
                    self._send(200, json.dumps(result).encode(), "application/json")
                except Exception as e:
                    self._send(500, json.dumps({"error": str(e)}).encode(), "application/json")
            else:
                self._send(404, b"not found", "text/plain")

        def log_message(self, *args):
            pass

    return Handler


def _filled(section, *keys):
    return section and all(str(section.get(k, "")).strip() for k in keys)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg_file = ROOT / "config.toml"
    if not cfg_file.exists():
        raise SystemExit("No config.toml yet: copy config.example.toml to config.toml and fill it in "
                         "(or run deploy/install.sh on the Pi).")
    cfg = tomllib.loads(cfg_file.read_text())
    secrets_file = ROOT / "secrets.toml"
    secrets = tomllib.loads(secrets_file.read_text()) if secrets_file.exists() else {}
    oh = secrets.get("ohme")
    have_ohme = _filled(oh, "email", "password")
    car_cfg = cfg.get("car", {})
    car_check = car_cfg.get("charging_check", "auto")
    if car_check == "auto":
        car_check = "ohme" if have_ohme else "load"
    state = State(car_check=car_check, car_min_w=car_cfg.get("min_w", 1400),
                  battery_kwh=cfg.get("house", {}).get("battery_kwh", 0))
    events = EventLog(ROOT / "logs" / "events.jsonl")
    events.add("start", "HomeEnergy started")

    def start(name, fn, interval, delay=0):
        threading.Thread(target=poller, args=(name, fn, state, interval, delay), daemon=True).start()

    inverter = Inverter(cfg["givenergy"]["host"])
    start("inverter", inverter.status, cfg["givenergy"].get("poll_seconds", 10))

    octo = secrets.get("octopus")
    if _filled(octo, "api_key", "account"):
        o = Octopus(octo["api_key"], octo["account"])
        start("rates", o.rates, 30 * 60)
        start("dispatches", o.dispatches, 2 * 60)
    else:
        log.info("Octopus not configured (secrets.toml) - skipping")

    if have_ohme:
        start("ohme", Ohme(oh["email"], oh["password"]).status, 30)
    else:
        log.info("Ohme not configured (secrets.toml) - skipping")

    # Shelly-switched loads: (config section, name in the data, words, default watts)
    shelly_ctls, switches = [], {}
    for section, key, words, watts in (("granny_charger", "granny", "granny charger", 2100),
                                       ("immersion", "immersion", "immersion", 3000)):
        sc = cfg.get(section, {})
        if not str(sc.get("host", "")).strip():
            continue
        shelly = ShellySwitch(sc["host"], watts=sc.get("watts", watts))
        start(key, shelly.status, 30)
        mode = sc.get("cheap_slots", False)       # true = switch it in extra slots, "dry" = just log
        cap = sc.get("max_run_min")
        ctl = GrannyControl(
            shelly, live=mode is True, slots=bool(mode), name=words, key=key,
            max_run_s=cap * 60 if cap else None,
            hot_c=sc.get("pause_at_c") or None, cool_c=sc.get("resume_below_c"),
            on_event=lambda text, level="info", key=key: events.add(key, text, level=level))
        shelly_ctls.append((key, ctl))
        log.info("%s in extra slots: %s", words, "LIVE" if mode is True else "dry run" if mode else "off")

        def switch(what, minutes, key=key, ctl=ctl, shelly=shelly):
            snap = state.snapshot()
            result = ctl.boost(minutes, snap) if what == "boost" else ctl.stop(snap)
            state.set(key + "_control", result)
            try:
                state.set(key, shelly.status())     # show the change straight away
            except Exception as e:
                state.fail(key, str(e))
            return result
        switches[key] = switch

    sol = cfg.get("solar")
    if sol and sol.get("kwp"):
        fc = SolarForecast(sol["lat"], sol["lon"], sol["tilt"], sol["azimuth"], sol["kwp"],
                           shade_before=sol.get("shade_before", 8), shade_after=sol.get("shade_after", 17))
        start("solar_forecast", fc.fetch, 60 * 60)   # free service: 12 lookups an hour, use 1
    SOURCE_NAMES["solar_forecast"] = "Solar forecast"

    # Met Office warnings: keep the backup battery full while a storm is due (dry run for now)
    ww = cfg.get("weather_warnings", {})
    if str(ww.get("region", "")).strip():
        watcher = Warnings(ww["region"], ww.get("places", ["Hampshire"]), ww.get("levels", ["Amber", "Red"]),
                           ww.get("kinds", ["wind", "snow", "ice", "thunderstorm"]))
        seen, last_keep = set(), [None]

        def warnings_step():
            r = watcher.fetch()
            r["dry_run"] = True
            for w in r["warnings"]:
                if w["id"] not in seen:          # log each warning once, with its full text
                    seen.add(w["id"])
                    note = "covers us" if w["ours"] else "not our area"
                    if not w["times_read"]:
                        note += ", times not read"
                    events.add("weather", f'{w["title"]} ({note}) - {w["text"]}')
            if r["keep_full"] != last_keep[0]:
                if r["keep_full"]:
                    events.add("weather", "backup battery: would keep it full - " + r["why"] + " (dry run)")
                elif last_keep[0]:
                    events.add("weather", "backup battery: would go back to the normal reserve (dry run)")
                last_keep[0] = r["keep_full"]
            return r
        start("weather_warnings", warnings_step, 30 * 60)
    SOURCE_NAMES["weather_warnings"] = "Met Office warnings"

    ctl_cfg = cfg.get("control", {})
    night_cfg = str(ctl_cfg.get("night_slot", "2330-0530"))
    night = night_cfg.split("-")

    def on_event(e):
        events.add("control", f'{e["done"]} ({e["reason"]})', level=e["level"],
                   battery_pct=e["battery_pct"], battery_w=e["battery_w"])

    ctrl = Controller(inverter, live=ctl_cfg.get("live", False), grid_charge=ctl_cfg.get("grid_charge", False),
                      night_slot=(int(night[0]), int(night[1])), on_event=on_event)
    events.add("start", "battery control %s, grid charging in extra slots %s, night slot %s, "
               "car charging check: %s" % ("LIVE" if ctrl.live else "dry run (watch only)",
                                           "on" if ctrl.grid_charge else "off", night_cfg, car_check))

    def control_step():
        result = ctrl.step(state.snapshot())
        state.set("control", result)
        # Raise and clear alerts, logging each change once.
        now_alerts = state.alerts()
        before = set(state.alerts_cache)
        for a in now_alerts:
            if a not in before:
                events.add("alert", a, level="error")
        for a in before - set(now_alerts):
            events.add("alert", "cleared: " + a)
        state.alerts_cache = now_alerts
        return result

    start("control", control_step, 30, delay=20)  # let the first readings arrive

    # Anker backup battery: read it, decide, and (if live) set it - every 10 s to follow the house
    ak = cfg.get("anker", {})
    actl = None
    if str(ak.get("host", "")).strip():
        anker = Anker(ak["host"])
        actl = AnkerControl(anker, live=ak.get("live", False) is True, reserve_pct=ak.get("reserve_pct", 20),
                            give_w=ak.get("give_w", 800), charge_w=ak.get("charge_w", 1000),
                            on_event=lambda text, level="info": events.add("anker", text, level=level))
        events.add("start", "Anker backup battery control " + ("LIVE" if actl.live else "dry run (watch only)"))

        def anker_step():
            try:
                state.set("anker", anker.status())
            except Exception as e:
                state.fail("anker", f"{type(e).__name__}: {e}")
            return actl.step(state.snapshot())
        start("anker_control", anker_step, 10, delay=25)
    for key, ctl in shelly_ctls:
        start(key + "_control", lambda ctl=ctl: ctl.step(state.snapshot()), 30, delay=40)

    cost_cfg = cfg.get("costs", {})
    tracker = CostTracker(ROOT / "data" / "daily.json", standing_p=cost_cfg.get("standing_charge_p", 0.0),
                          export_p=cost_cfg.get("export_p", 0.0))
    usage = UsageLog(ROOT / "data" / "hourly.json")
    hot = HotWater(ROOT / "data" / "hotwater.json")
    last_counted = [None]

    def cost_step():
        snap = state.snapshot()
        inv, cheap = snap.get("latest"), snap.get("cheap")
        if inv and inv["time"] != last_counted[0]:
            last_counted[0] = inv["time"]
            held = (snap.get("control") or {}).get("action") in ("hold", "charge")
            tracker.add(inv, (cheap or {}).get("price_p"), (cheap or {}).get("now", False), held=held)
            car_w = 0
            for c in (snap.get("ohme"), snap.get("granny")):     # every car charger we can see
                if c and time.time() - c.get("time", 0) < 120:
                    car_w += c.get("power_w") or 0
            imm = snap.get("immersion")         # a cheap-slot boost, not the household's normal use
            other_w = (imm.get("power_w") or 0) if imm and time.time() - imm.get("time", 0) < 120 else 0
            usage.add(inv, car_w, other_w)
            hot.add(snap)
        return {**tracker.summary(), "usage": usage.summary(), "hot_water": hot.summary()}

    start("costs", cost_step, 5, delay=15)

    import atexit
    import signal
    import sys
    atexit.register(tracker.save)
    atexit.register(usage.save)
    atexit.register(hot.save)
    if actl:
        atexit.register(actl.release)   # don't leave the Anker running on its last orders
    # A normal stop (systemd, Ctrl+C) saves the day's totals on the way out.
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))

    port = cfg["web"].get("port", 8080)
    log.info("dashboard on http://0.0.0.0:%d", port)
    ThreadingHTTPServer(("0.0.0.0", port), make_handler(state, events, switches)).serve_forever()
