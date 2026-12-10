"""When is window advice worth sending?

The rule is deliberately asymmetric: bad air is a standing condition and gets
repeated, good air is acted on once and never repeated.
"""

import sys, time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from breathe.config import WindowsConfig
from breathe.windows import should_announce

checks = []


def check(name, got, want):
    checks.append((got == want, name, got, want))


def should_send(verdict, previous, stable_for, now_ts, cfg):
    """The real rule, as the daemon calls it -- not a copy of it."""
    return should_announce(verdict, previous, stable_for, now_ts,
                           cfg.dwell_minutes, cfg.repeat_bad_hours)


C = WindowsConfig(notify=True, dwell_minutes=30, repeat_bad_hours=6)
HOUR = 3600
T = 1_000_000.0

check("nothing said yet -> say it", should_send("closed", None, 0, T, C), "first reading")

# A transition has to hold before it is announced.
check("flip after 5 min -> too soon",
      should_send("open", ("closed", T), 5 * 60, T + 5 * 60, C), None)
check("flip after 30 min -> announce",
      should_send("open", ("closed", T), 30 * 60, T + 30 * 60, C), "changed")

# Bad air repeats, on a six-hour clock.
check("still bad after 1h -> quiet",
      should_send("closed", ("closed", T), HOUR, T + HOUR, C), None)
check("still bad after 5h59 -> quiet",
      should_send("closed", ("closed", T), 5.98 * HOUR, T + 5.98 * HOUR, C), None)
check("still bad after 6h -> remind",
      should_send("closed", ("closed", T), 6 * HOUR, T + 6 * HOUR, C), "still bad")
check("still bad after 13h -> remind",
      should_send("closed", ("closed", T), 13 * HOUR, T + 13 * HOUR, C), "still bad")

# Good air never repeats, however long it lasts.
for hours in (1, 6, 12, 48):
    check(f"still good after {hours}h -> stay quiet",
          should_send("open", ("open", T), hours * HOUR, T + hours * HOUR, C), None)

# A full day, as it would actually play out.
story = [
    (0.0,  "closed", None,            "first reading"),  # install, air is bad
    (2.0,  "closed", ("closed", T),   None),             # unchanged, too soon
    (6.0,  "closed", ("closed", T),   "still bad"),       # six hours on
    (7.0,  "open",   ("closed", T + 6 * HOUR), "changed"), # cleared up
    (13.0, "open",   ("open",   T + 7 * HOUR), None),      # still fine: silence
    (26.0, "open",   ("open",   T + 7 * HOUR), None),      # a day later: silence
]
for hours, verdict, prev, want in story:
    got = should_send(verdict, prev, 99 * HOUR, T + hours * HOUR, C)
    check(f"t+{hours:>4}h {verdict:6s} -> {want or 'silence'}", got, want)

# Quiet hours: nothing goes out overnight, and nothing is recorded, so the
# change is still announced once in the morning.
from breathe.windows import may_notify
for h, want in ((23, False), (2, False), (7, False), (8, True), (14, True), (21, True), (22, False)):
    check(f"{h:02d}:00 may notify", may_notify(datetime(2026, 10, 10, h, 0)), want)

# advise(): the verdict is now a pure absolute threshold -- a clean street no
# longer has to beat the filtered flat (ventilation also clears CO2/humidity).
from breathe.windows import advise
check("above 12 stays shut", advise(13.0, 4.0).verdict, "closed")
check("below 12 opens even when the flat is cleaner",
      advise(9.1, 4.0).verdict, "open")
check("below 12 opens with no indoor reading", advise(5.0, None).verdict, "open")
check("exactly at the threshold opens", advise(12.0, 2.0).verdict, "open")
check("a cleaner indoor no longer blocks it", advise(8.0, 3.0).verdict, "open")

failed = [c for c in checks if not c[0]]
for ok, name, got, want in checks:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        print(f"          got {got!r}, want {want!r}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
