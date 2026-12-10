"""Is it worth opening the windows?

A purifier cleans the air in a room; an open window replaces it. When the
street is cleaner than the flat, ventilation beats filtration outright -- it
also clears CO2 and humidity, which no purifier here touches. When the street
is dirtier, an open window is simply a second source.

The advice is deliberately coarse and sticky. Air quality wanders around a
threshold all day, and a notification that flips with it is one you learn to
ignore, so the advice may not change more often than every
`dwell_minutes`, and nothing is ever sent overnight.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time


@dataclass(frozen=True)
class WindowAdvice:
    verdict: str          # "open" | "closed"
    reason: str
    outdoor: float | None
    indoor: float | None

    @property
    def good(self) -> bool:
        return self.verdict == "open"

    def headline(self) -> str:
        return ("Windows: worth opening" if self.good
                else "Windows: keep them shut")


def advise(outdoor_ugm3: float | None, indoor: float | None,
           open_below: float = 12.0, margin: float = 2.0,
           outdoor_temp: float | None = None) -> WindowAdvice | None:
    """Coarse verdict: open when the street is below the absolute threshold.

    The indoor reading is shown for context but does not gate the verdict.
    Ventilation also clears CO2 and humidity, which no purifier here touches,
    so a street below `open_below` is worth opening for even when the filtered
    flat is a little cleaner. (`margin` is kept for config compatibility and
    is no longer used by the rule.)
    """
    if outdoor_ugm3 is None:
        return None

    out = f"{outdoor_ugm3:g}"
    if outdoor_ugm3 > open_below:
        return WindowAdvice(
            "closed", f"street is {out} ug/m3, above {open_below:g}",
            outdoor_ugm3, indoor)

    reason = f"street is {out} ug/m3, below {open_below:g}"
    if indoor is not None:
        reason += f" ({indoor:g} indoors)"
    if outdoor_temp is not None:
        reason += f", {outdoor_temp:g}C out"
    return WindowAdvice("open", reason, outdoor_ugm3, indoor)


def should_announce(verdict: str, previous: tuple[str, float] | None,
                    stable_for: float, now_ts: float,
                    dwell_minutes: float, repeat_bad_hours: float) -> str | None:
    """Why this verdict is worth saying out loud, or None to stay quiet.

    Deliberately asymmetric. Bad air is a standing condition: you want
    reminding that the windows should still be shut. Good air is acted on once
    -- you open the window and it stays open -- so repeating it is noise, and a
    channel that produces noise gets muted.
    """
    if previous is None:
        return "first reading"
    if previous[0] != verdict:
        # A reading hovering on the threshold must not be announced twice, so
        # the new verdict has to hold before it counts as a change.
        return "changed" if stable_for >= dwell_minutes * 60 else None
    if verdict != "open" and now_ts - previous[1] >= repeat_bad_hours * 3600:
        return "still bad"
    return None


def may_notify(now: datetime, quiet_from: str = "22:00",
               quiet_until: str = "08:00") -> bool:
    """No window advice in the middle of the night; you are not getting up."""
    def hm(v: str) -> time:
        h, _, m = v.partition(":")
        return time(int(h), int(m))
    start, end = hm(quiet_from), hm(quiet_until)
    t = now.time()
    inside = (start <= t or t < end) if start > end else (start <= t < end)
    return not inside
