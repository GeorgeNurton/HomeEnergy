"""Has the hot water tank had a daytime top-up? Counted from 8am each day.

  sun_s        - time the battery was full with sun to spare. With the battery full, spare sun goes
                 to the iBoost (it only runs then), so this is roughly how long it was heating the
                 tank. It can't be measured directly, so it's an estimate.
  cheap_s      - time on the cheap rate (an extra car slot with the car charging)
  immersion_s  - time the upper immersion's Shelly was on (cheap slots and boosts)

So on a dull day with lots of cooking, little or nothing here means the tank may be running low
and an evening boost is worth it.
"""
import json
import threading
import time
from pathlib import Path

FROM_HOUR = 8
MAX_GAP_S = 120
FULL_PCT = 98           # the iBoost only gets the sun once the battery is (nearly) full
MIN_SUN_W = 300         # and there's some sun
DISCHARGE_W = 50        # battery discharging means no spare sun


class HotWater:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self._last_time = None
        self._last_save = time.time()
        try:
            self.d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.d = {}

    def _today(self, t):
        day = time.strftime("%Y-%m-%d", time.localtime(t))
        if self.d.get("day") != day:
            self.d = {"day": day, "sun_s": 0.0, "cheap_s": 0.0, "immersion_s": 0.0}
        return self.d

    def add(self, snap):
        inv = snap.get("latest")
        if not inv:
            return
        t = inv["time"]
        last, self._last_time = self._last_time, t
        with self.lock:
            d = self._today(t)
            if last is None or not 0 < t - last <= MAX_GAP_S or time.localtime(t).tm_hour < FROM_HOUR:
                return
            secs = t - last
            if (inv.get("battery_pct", 0) >= FULL_PCT and inv.get("battery_w", 0) <= DISCHARGE_W
                    and inv.get("solar_w", 0) >= MIN_SUN_W):
                d["sun_s"] += secs
            if (snap.get("cheap") or {}).get("now"):
                d["cheap_s"] += secs
            imm = snap.get("immersion")
            if imm and imm.get("on") and t - imm.get("time", 0) < 120:
                d["immersion_s"] += secs
        if time.time() - self._last_save > 300:
            self.save()

    def save(self):
        with self.lock:
            data = json.dumps(self.d)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(data, encoding="utf-8")
        tmp.replace(self.path)
        self._last_save = time.time()

    def summary(self):
        with self.lock:
            d = dict(self._today(time.time()))
        return {k[:-2] + "_min": round(v / 60) for k, v in d.items() if k.endswith("_s")} | {"from_hour": FROM_HOUR}
