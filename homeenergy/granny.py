"""Run a Shelly-switched load (granny charger, immersion) in extra cheap daytime slots.

The night (23:30-05:30) is handled separately (the granny charger's Shelly has its own timer; the
immersion is left to the iBoost), so it works even if the Pi is off. This adds the extra car slots
Octopus sometimes gives outside the night: when the house is on the cheap rate (a slot is running
AND the Ohme car is actually charging), switch the Shelly on with its own built-in "flip back off
after N seconds" timer set to the end of the slot. So if the Pi or the WiFi dies mid-slot, the
Shelly still switches itself off on time.

Two limits for a plain Shelly carrying a big load (the immersion: 3 kW near its 16 A rating):
  max_run_s      - longest it runs in any one slot; once used up it stays off till the next slot.
                   Time spent paused doesn't count.
  hot_c, cool_c  - pause the run if the Shelly itself gets to hot_c, carry on once it's back
                   below cool_c (if the slot is still going). The Shelly's own overheat cut-out
                   is much hotter; this keeps it comfortable.

boost(minutes) runs it now for that long whatever the rate (the immersion's evening top-up), with
the same temperature pause and the Shelly's own off-timer; stop() switches it off and keeps it off
for the rest of any cheap slot that's running.

The Pi only ever switches off what it switched on (it remembers when it started the Shelly's
timer), so turning it on yourself from the Shelly app is left alone. At the end of each run it
logs how warm the Shelly got.
"""
import threading
import time
from datetime import datetime

END_EARLY_S = 60        # stop a minute before the slot ends (and before the night timer's 23:30 on)
MIN_RUN_S = 120         # not worth starting for less than this
RESYNC_S = 90           # re-send if the slot's end moved by more than this


def _ts(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


class GrannyControl:
    def __init__(self, shelly, live=True, on_event=None, name="granny charger", key="granny",
                 max_run_s=None, hot_c=None, cool_c=None, slots=True):
        self.shelly, self.live, self.name, self.key, self.slots = shelly, live, name, key, slots
        self.lock = threading.RLock()     # the web page's boost button and the 30 s loop both call in
        self.boost_until = None   # a boost runs until then
        self.stopped_until = None # stopped by hand: no cheap-slot run until then
        self.max_run_s, self.hot_c = max_run_s, hot_c
        self.cool_c = cool_c if cool_c is not None else (hot_c - 20 if hot_c else None)
        self.on_event = on_event or (lambda text, level="info": None)
        self.mine = None          # (timer started at, ends at) of the timer this program set
        self.mine_set_at = 0      # when (Pi clock) we set it: older Shelly readings don't show it yet
        self.slot = None          # end of the slot the run budget below belongs to
        self.used = 0.0           # seconds already run in that slot (for max_run_s)
        self.dry_from = None      # dry run: when it would have started (keeps the message steady)
        self.paused = False       # cooling down after reaching hot_c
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

    def _end_run(self, now, what):
        if self.mine:
            self.used += max(0.0, min(now, self.mine[1]) - self.mine[0])
        warm = f", Shelly got to {self.peak:.0f} °C" if self.peak is not None else ""
        self.on_event(f"{self.name} {what}{warm}")
        self.mine, self.peak = None, None

    def boost(self, minutes, snap, now=None):
        now = now or time.time()
        with self.lock:
            self.boost_until, self.stopped_until = now + minutes * 60, None
            self.on_event(f"{self.name} boost for {minutes} min asked for")
            return self._step(snap, now)

    def stop(self, snap, now=None):
        now = now or time.time()
        with self.lock:
            self.boost_until = None
            self.stopped_until = self._slot_end(snap, now) if self.slots else None
            g = snap.get(self.key) or {}
            if g.get("on") or self.mine:
                self.shelly.set(False)
            if self.mine:
                self._end_run(now, "off (stopped by hand)")
            else:
                self.on_event(f"{self.name} off (stopped by hand)")
            return {"action": "off", "reason": "stopped by hand"}

    def step(self, snap, now=None):
        with self.lock:
            return self._step(snap, now or time.time())

    def _step(self, snap, now):
        g = snap.get(self.key)
        if not g or now - g.get("time", 0) > 120:
            return {"action": "none", "reason": "no fresh Shelly reading"}
        if self.mine and g["time"] <= self.mine_set_at:
            return {"action": "on", "reason": "waiting for the Shelly to report"}
        end = self._slot_end(snap, now) if self.slots else None
        if self.stopped_until and now >= self.stopped_until:
            self.stopped_until = None
        if self.stopped_until:
            end = None                           # stopped by hand for the rest of this slot
        boosting = bool(self.boost_until and now < self.boost_until)
        if not boosting:
            self.boost_until = None
        else:
            end = self.boost_until + END_EARLY_S     # a boost runs for the time asked, no more
        live = self.live or boosting
        timer_at, timer_len = g.get("timer_started_at"), g.get("timer_duration")
        is_mine = bool(self.mine and timer_at and abs(timer_at - self.mine[0]) < 5)
        temp = g.get("temp_c")

        if self.slot and (now > self.slot or (end is not None and abs(end - self.slot) > 3600)):
            self.slot, self.used, self.dry_from = None, 0.0, None   # that slot is over (a blip isn't)
        if is_mine and g["on"] and temp is not None:
            self.peak = max(self.peak or temp, temp)
        if self.mine and not is_mine:            # our run was ended by the Shelly's own timer
            self._end_run(now, "off (run finished)")

        # Too warm: pause our run, and stay off until it has cooled
        if self.hot_c and temp is not None:
            if is_mine and g["on"] and temp >= self.hot_c:
                self.shelly.set(False)
                self._end_run(now, f"paused to cool, carries on below {self.cool_c:.0f} °C")
                self.paused = True
                return {"action": "off", "reason": f"Shelly at {temp:.0f} °C, cooling"}
            if self.paused:
                if temp >= self.cool_c:
                    return {"action": "none",
                            "reason": f"cooling: Shelly {temp:.0f} °C, carries on below {self.cool_c:.0f} °C"}
                self.paused = False
                self.on_event(f"{self.name}: Shelly cooled to {temp:.0f} °C")

        if end is not None:
            target = end - END_EARLY_S
            if self.max_run_s and not boosting:
                base = self.mine[0] if is_mine else (self.dry_from or now)
                target = min(target, base + self.max_run_s - self.used)
            run = target - now
            if run < MIN_RUN_S:
                if is_mine:
                    return {"action": "on", "reason": "extra slot, finishing"}
                capped = self.max_run_s and self.slot and target < end - END_EARLY_S
                return {"action": "none", "reason": "run limit reached for this slot" if capped else "slot nearly over"}
            if g["on"] and not is_mine and not timer_at:
                return {"action": "none", "reason": "already on (timer or switched on by hand)"}
            if is_mine and abs((timer_at + timer_len) - target) < RESYNC_S:
                until = time.strftime("%H:%M", time.localtime(target))
                return {"action": "on", "reason": f"{'boost' if boosting else 'extra slot'} until {until}"}
            until = time.strftime("%H:%M", time.localtime(target))
            self.slot = end
            if not live:
                self.dry_from = self.dry_from or now
                msg = f"{self.name} would switch on until {until} (extra slot, car charging) - dry run"
                if msg != self.said:
                    self.said = msg
                    self.on_event(msg)
                return {"action": "on (dry run)", "reason": msg}
            started = self.shelly.set(True, toggle_after=round(run))
            self.mine, self.mine_set_at = (started, target), now
            why = "boost" if boosting else "extra cheap slot, car charging"
            self.on_event(f"{self.name} on until {until} ({why})")
            return {"action": "on", "reason": f"{'boost' if boosting else 'extra slot'} until {until}"}

        # Not a cheap extra slot: undo only our own run (e.g. the car stopped charging early)
        if g["on"] and is_mine:
            self.shelly.set(False)
            self._end_run(now, "off (cheap slot over or car stopped charging)")
            return {"action": "off", "reason": "cheap slot over"}
        self.said = None
        return {"action": "none", "reason": ""}
