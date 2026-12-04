"""Run a Shelly-switched load (granny charger, immersion) in extra cheap daytime slots.

The night (23:30-05:30) is handled separately (the granny charger's Shelly has its own timer; the
immersion is left to the iBoost), so it works even if the Pi is off. This adds the extra car slots
Octopus sometimes gives outside the night: when the house is on the cheap rate (a slot is running
AND the Ohme car is actually charging), switch the Shelly on with its own built-in "flip back off
after N seconds" timer set to the end of the slot. So if the Pi or the WiFi dies mid-slot, the
Shelly still switches itself off on time.

max_run_s caps how long it runs in any one slot (the immersion: a plain Shelly near its 16 A limit
shouldn't carry it for hours). Once the cap is used up it stays off until the next slot.

The Pi only ever switches off what it switched on (it remembers when it started the Shelly's
timer), so turning it on yourself from the Shelly app is left alone. At the end of each run it
logs how warm the Shelly got.
"""
import time
from datetime import datetime

END_EARLY_S = 60        # stop a minute before the slot ends (and before the night timer's 23:30 on)
MIN_RUN_S = 120         # not worth starting for less than this
RESYNC_S = 90           # re-send if the slot's end moved by more than this


def _ts(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


class GrannyControl:
    def __init__(self, shelly, live=True, on_event=None, name="granny charger", key="granny", max_run_s=None):
        self.shelly, self.live, self.name, self.key, self.max_run_s = shelly, live, name, key, max_run_s
        self.on_event = on_event or (lambda text, level="info": None)
        self.mine = None          # (timer started at, ends at) of the timer this program set
        self.began = None         # (first run started, slot end) in the current slot, for max_run_s
        self.peak = None          # warmest the Shelly got during our run
        self.said = None          # last dry-run message, so it isn't repeated every 30 s

    def _slot_end(self, snap, now):
        """End of the extra slot running now, if the house is on the cheap rate in it."""
        cheap = snap.get("cheap") or {}
        if not cheap.get("now"):
            return None
        for e in snap.get("extras") or []:
            if _ts(e["start"]) <= now < _ts(e["end"]):
                return _ts(e["end"])
        return None

    def _finished(self, why):
        warm = f", Shelly got to {self.peak:.0f} °C" if self.peak is not None else ""
        self.on_event(f"{self.name} off ({why}{warm})")
        self.mine, self.peak = None, None

    def step(self, snap, now=None):
        now = now or time.time()
        g = snap.get(self.key)
        if not g or now - g.get("time", 0) > 120:
            return {"action": "none", "reason": "no fresh Shelly reading"}
        end = self._slot_end(snap, now)
        timer_at, timer_len = g.get("timer_started_at"), g.get("timer_duration")
        is_mine = bool(self.mine and timer_at and abs(timer_at - self.mine[0]) < 5)

        if is_mine and g["on"] and g.get("temp_c") is not None:
            self.peak = max(self.peak or g["temp_c"], g["temp_c"])
        if self.mine and not is_mine:            # our run ended by the Shelly's own timer
            self._finished("run finished")

        if self.began and (now > self.began[1] or (end is not None and abs(end - self.began[1]) > 3600)):
            self.began = None                    # that slot is over (a blip in "car charging" isn't)
        if end is not None:
            target = end - END_EARLY_S
            if self.max_run_s:
                target = min(target, (self.began[0] if self.began else now) + self.max_run_s)
            run = target - now
            if run < MIN_RUN_S:
                capped = self.began and target < end - END_EARLY_S
                return {"action": "none", "reason": "run limit reached for this slot" if capped else "slot nearly over"}
            if g["on"] and not is_mine and not timer_at:
                return {"action": "none", "reason": "already on (timer or switched on by hand)"}
            if is_mine and abs((timer_at + timer_len) - target) < RESYNC_S:
                return {"action": "on", "reason": "extra slot, already running"}
            until = time.strftime("%H:%M", time.localtime(target))
            self.began = self.began or (now, end)
            if not self.live:
                msg = f"{self.name} would switch on until {until} (extra slot, car charging) - dry run"
                if msg != self.said:
                    self.said = msg
                    self.on_event(msg)
                return {"action": "on (dry run)", "reason": msg}
            started = self.shelly.set(True, toggle_after=round(run))
            self.mine = (started, target)
            self.on_event(f"{self.name} on until {until} (extra cheap slot, car charging)")
            return {"action": "on", "reason": f"extra slot until {until}"}

        # Not a cheap extra slot: undo only our own run (e.g. the car stopped charging early)
        if g["on"] and is_mine:
            if self.live:
                self.shelly.set(False)
            self._finished("cheap slot over or car stopped charging")
            return {"action": "off", "reason": "cheap slot over"}
        self.said = None
        return {"action": "none", "reason": ""}
