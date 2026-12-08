"""Met Office weather warnings for our region, and whether to keep the backup battery full.

Power cuts here mostly come with storms, which the Met Office warns about a day or two ahead. So:
normally keep only a small reserve in the backup battery (enough for the router and phones) and use
the rest every day; while an amber or red warning of wind, snow, ice or thunderstorms covers us,
or starts within the next day, keep it full instead.

Reads the Met Office's free regional warnings feed (RSS, no account). Hampshire is in "London &
South East England" (region code "se"); the region is big, so a warning only counts if it names
one of our places (e.g. "Hampshire"). Contains public sector information licensed under the Open
Government Licence; source: Met Office.

    python3 -m homeenergy.warnings se Hampshire
"""
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime

FEED = "https://www.metoffice.gov.uk/public/data/PWSCache/WarningsRSS/Region/{region}"
AHEAD_S = 24 * 3600            # keep full from this long before a warning starts
NO_TIMES_S = 36 * 3600         # if the times can't be read, assume it lasts this long from issue
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _stamp(hhmm, day, mon, now):
    """'0600', '02', 'Jan' -> local timestamp, picking the year that puts it nearest to now."""
    m = MONTHS.get(mon[:3].lower())
    if not m:
        return None
    best = None
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            t = datetime(year, m, int(day), int(hhmm[:2]) % 24, int(hhmm[2:]))
        except ValueError:
            continue
        if best is None or abs(t - now) < abs(best - now):
            best = t
    return best.timestamp() if best else None


def parse(xml_text, places, now=None):
    """The feed's warnings as dicts: level, kind, title, ours (names one of our places), start, end."""
    now_dt = datetime.fromtimestamp(now) if now else datetime.now()
    out = []
    for item in ET.fromstring(xml_text).iter("item"):
        title = (item.findtext("title") or "").strip()
        text = (item.findtext("description") or "").strip()
        m = re.search(r"\b(yellow|amber|red)\b warning of (.+?) affecting", title, re.I)
        level, kind = (m.group(1).title(), m.group(2).lower()) if m else ("", "")
        start = end = None
        v = re.search(r"valid from (\d{4}) \w+ (\d{1,2}) (\w+) to (\d{4}) \w+ (\d{1,2}) (\w+)", text, re.I)
        if v:
            start = _stamp(v.group(1), v.group(2), v.group(3), now_dt)
            end = _stamp(v.group(4), v.group(5), v.group(6), now_dt)
        if not end:                                   # couldn't read the times: assume from issue
            try:
                start = parsedate_to_datetime(item.findtext("pubDate") or "").timestamp()
            except (TypeError, ValueError):
                start = now_dt.timestamp()
            end = start + NO_TIMES_S
        hay = (title + " " + text).lower()
        out.append({
            "level": level, "kind": kind, "title": title,
            "ours": any(p.lower() in hay for p in places),
            "start": start, "end": end, "times_read": bool(v),
            "link": (item.findtext("link") or "").strip(),
            "id": (item.findtext("guid") or title + text[:80]).strip(),
            "text": text[:600],
        })
    return out


class Warnings:
    def __init__(self, region="se", places=("Hampshire",), levels=("Amber", "Red"),
                 kinds=("wind", "snow", "ice", "thunderstorm")):
        self.url = FEED.format(region=region)
        self.places, self.levels = list(places), [x.title() for x in levels]
        self.kinds = [k.lower() for k in kinds]

    def counts(self, w):
        """Does this warning mean "keep the backup battery full"?"""
        return (w["ours"] and w["level"] in self.levels
                and any(k in w["kind"] for k in self.kinds))

    def fetch(self, now=None):
        now = now or time.time()
        req = urllib.request.Request(self.url, headers={"User-Agent": "HomeEnergy/1.0 (home battery)"})
        with urllib.request.urlopen(req, timeout=20) as r:
            ws = parse(r.read().decode("utf-8", "replace"), self.places, now)
        return self.decide(ws, now)

    def decide(self, ws, now):
        ws = [w for w in ws if w["end"] > now]
        for w in ws:
            w["counts"] = self.counts(w)
        why = next((w for w in sorted(ws, key=lambda w: w["start"])
                    if w["counts"] and w["start"] - AHEAD_S <= now), None)
        return {
            "time": now,
            "warnings": ws,
            "keep_full": why is not None,
            "why": _describe(why) if why else "",
            "starts": why["start"] if why else None,
        }


def _describe(w):
    t = lambda s: time.strftime("%a %H:%M", time.localtime(s))
    return f"{w['level']} {w['kind']} warning {t(w['start'])}–{t(w['end'])}"


if __name__ == "__main__":
    region = sys.argv[1] if len(sys.argv) > 1 else "se"
    places = sys.argv[2:] or ["Hampshire"]
    r = Warnings(region, places).fetch()
    print(f"{len(r['warnings'])} warning(s); keep backup full: {r['keep_full']} {r['why']}")
    for w in r["warnings"]:
        print(" -", w["title"], "| ours" if w["ours"] else "| not ours", "| counts" if w["counts"] else "")
