"""The Anker SOLIX Solarbank (E5000 Pro) backup battery, read over the home network.

Uses the battery's own local Modbus TCP (port 502, switched on in the Anker app under "Three-Party
Control Settings"), no cloud. Register map from Anker's own Home Assistant integration
(github.com/anker-charging/ha-anker-solix-official, the E5000 file).

What the Pi wants it to do (decide() below):
  - cheap rate (night 23:30-05:30, or an extra car slot with the car charging): CHARGE to full
  - storm warning (warnings.py says keep full): never give power away; fill it up on the cheap
    rate, or straight away (whatever the rate) if the storm starts within STORM_SOON_S
  - otherwise: GIVE the house what it's taking from the grid and the GivEnergy, up to give_w (800 W),
    but never more - any more would just charge the GivEnergy from it (energy lost both ways)
    - and stop at the everyday reserve (enough to run the fridge and router in a power cut)

The Anker has no meter of its own (its load and grid readings are 0), so the house's need comes
from the GivEnergy: its "house" figure is everything the house uses, minus what the Anker is
giving it. Dry run for now: works out and logs what it would do; nothing is written.

    python3 -m homeenergy.anker 192.168.1.169
"""
import socket
import struct
import sys
import threading
import time
from datetime import datetime

STALE_S = 120
MARGIN_W = 50            # give a little less than the house needs, so it never spills over
MIN_W = 100              # not worth running for less
STORM_SOON_S = 6 * 3600  # storm this close and not full: charge even at the day rate
MODES = {0: "self-consumption", 1: "time of use", 3: "third-party control", 4: "custom",
         5: "socket overlay", 6: "smart", 7: "dynamic pricing"}
STATES = {0: "standby", 1: "charging", 2: "discharging", 3: "sleep"}


class Anker:
    def __init__(self, host, port=502, unit=1, timeout=5.0):
        self.host, self.port, self.unit, self.timeout = host, port, unit, timeout
        self.lock = threading.Lock()
        self.tid = 0

    def _read(self, sock, fc, addr, count):
        self.tid = (self.tid + 1) & 0xFFFF
        sock.sendall(struct.pack(">HHHBBHH", self.tid, 0, 6, self.unit, fc, addr, count))
        head = self._recv(sock, 9)
        if head[7] & 0x80:
            raise IOError(f"Anker refused register {addr} (Modbus error {head[8]})")
        data = self._recv(sock, head[8])
        return list(struct.unpack(f">{len(data) // 2}H", data))

    @staticmethod
    def _recv(sock, n):
        buf = b""
        while len(buf) < n:
            part = sock.recv(n - len(buf))
            if not part:
                raise IOError("Anker closed the connection")
            buf += part
        return buf

    def status(self):
        with self.lock, socket.create_connection((self.host, self.port), timeout=self.timeout) as s:
            r = self._read(s, 4, 10000, 51)            # live figures
            h = self._read(s, 3, 10060, 13)            # settings (mode)
            lim = self._read(s, 3, 60000, 4)           # SoC limits
            ac = self._read(s, 4, 10208, 2)

        def i32(regs, i):
            v = (regs[i] << 16) | regs[i + 1]
            return v - (1 << 32) if v >= 1 << 31 else v
        return {
            "time": time.time(),
            "pct": r[14],
            "state": STATES.get(r[1], str(r[1])),
            "battery_w": i32(r, 8),                    # + giving power out, - charging
            "ac_w": i32(ac, 0),
            "solar_w": i32(r, 2) + i32(r, 4),
            "max_charge_w": i32(r, 36),
            "max_discharge_w": i32(r, 38),
            "mode": MODES.get(h[4], str(h[4])),
            "charge_limit_pct": lim[0], "discharge_limit_pct": lim[1],
            "backup_reserve_pct": lim[2], "backup_on": bool(lim[3]),
        }


def decide(snap, reserve_pct=20, give_w=800, charge_w=1000, now=None):
    """Pure function: (action, watts, reason). action = charge / give / hold / none."""
    now = now or time.time()
    a, inv = snap.get("anker"), snap.get("latest")
    if not a or now - a["time"] > STALE_S:
        return "none", 0, "no fresh reading from the Anker"
    full = a["pct"] >= min(100, a.get("charge_limit_pct") or 100)
    cheap = (snap.get("cheap") or {}).get("now")
    ww = snap.get("weather_warnings") or {}
    if ww.get("keep_full"):
        if full:
            return "hold", 0, "full, kept full for the storm warning"
        soon = ww.get("starts") is not None and ww["starts"] - now <= STORM_SOON_S
        if cheap or soon:
            return "charge", min(charge_w, a.get("max_charge_w") or charge_w), "filling up for the storm warning" + ("" if cheap else ", storm soon")
        return "hold", 0, "storm warning: kept for a power cut, filled at the next cheap rate"
    if cheap:
        if full:
            return "hold", 0, "full, cheap rate"
        return "charge", min(charge_w, a.get("max_charge_w") or charge_w), "cheap rate"
    if not inv or now - inv["time"] > STALE_S:
        return "hold", 0, "no fresh GivEnergy reading, so can't tell what the house needs"
    if a["pct"] <= reserve_pct:
        return "hold", 0, f"down to the {reserve_pct}% reserve kept for power cuts"
    # What the house would take from the grid and the GivEnergy if the Anker gave nothing
    house = inv["house_w"] + a["battery_w"]
    need = house - inv["solar_w"]
    give = min(give_w, a.get("max_discharge_w") or give_w, need - MARGIN_W)
    if give < MIN_W:
        return "hold", 0, "the sun covers the house" if inv["solar_w"] >= house else "house using very little"
    return "give", int(give // 10 * 10), f"house needs {need / 1000:.1f} kW beyond the sun"


class AnkerControl:
    """Runs decide() every step. Dry run: logs what it would do when that changes, and adds up
    how much it would have given the house / taken from the grid today."""

    def __init__(self, live=False, reserve_pct=20, give_w=800, charge_w=1000, on_event=None):
        self.live, self.reserve_pct, self.give_w, self.charge_w = live, reserve_pct, give_w, charge_w
        self.on_event = on_event or (lambda text, level="info": None)
        self.last_action = None
        self.last_t = None
        self.day = None
        self.kwh = {"give": 0.0, "charge": 0.0}

    def step(self, snap, now=None):
        now = now or time.time()
        action, watts, reason = decide(snap, self.reserve_pct, self.give_w, self.charge_w, now)
        day = datetime.fromtimestamp(now).date().isoformat()
        if day != self.day:
            self.day, self.kwh = day, {"give": 0.0, "charge": 0.0}
        if action in self.kwh and self.last_t and 0 < now - self.last_t <= 120:
            self.kwh[action] += watts * (now - self.last_t) / 3.6e6
        self.last_t = now
        if action != self.last_action and action != "none":
            what = {"charge": f"charge at {watts} W", "give": "give the house power",
                    "hold": "hold (no charging, no giving)"}[action]
            self.on_event(f"Anker would {what} - {reason} (dry run)")
        self.last_action = action
        return {"action": action, "watts": watts, "reason": reason, "dry_run": not self.live,
                "today_kwh": {k: round(v, 2) for k, v in self.kwh.items()}}


if __name__ == "__main__":
    for k, v in Anker(sys.argv[1] if len(sys.argv) > 1 else "192.168.1.169").status().items():
        print(f"{k:22} {v}")
