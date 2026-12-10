"""Combining several stations, and reading the EPA index correctly."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from breathe.config import OutdoorConfig
from breathe.outdoor import Outdoor, OutdoorReading, aqi_to_ugm3, ugm3_to_aqi

checks = []


def check(name, got, want):
    checks.append((got == want, name, got, want))


def reading(uid, aqi, name="s"):
    return (uid, OutdoorReading(aqi=aqi, pm25_aqi=aqi, pm25_ugm3=None,
                                station=name, observed="2026-10-10 20:00:00"))


def combiner(how):
    return Outdoor(OutdoorConfig(token="x", stations=[1, 2, 3], combine=how))


rows = [reading(1, 78, "near"), reading(2, 84), reading(3, 85),
        reading(4, 87), reading(5, 69), reading(6, 73)]

check("median of six", combiner("median")._combine(rows, []).pm25_aqi, 81)
check("mean of six", combiner("mean")._combine(rows, []).pm25_aqi, 79)
check("worst of six", combiner("worst")._combine(rows, []).pm25_aqi, 87)
check("nearest is the first listed", combiner("nearest")._combine(rows, []).pm25_aqi, 78)

# The point of a median: one station going badly wrong must not move it much.
broken = rows[:5] + [reading(6, 500, "stuck")]
check("a wildly wrong station barely moves the median",
      combiner("median")._combine(broken, []).pm25_aqi, 84)
check("...but it wrecks the mean",
      combiner("mean")._combine(broken, []).pm25_aqi > 140, True)
check("...and it owns 'worst' outright",
      combiner("worst")._combine(broken, []).pm25_aqi, 500)

c = combiner("median")._combine(rows, [(9, "stale")])
check("spread is reported", c.spread, (69, 87))
check("description names the disagreement", c.describe(), "6 stations, spread 69-87 AQI")
check("dropped stations are kept", c.dropped, [(9, "stale")])
check("temperature comes from the nearest, not an average", c.station, "near")

one = combiner("median")._combine([reading(1, 55, "only")], [])
check("a single station needs no spread", one.spread, None)
check("...and describes itself plainly", one.describe(), "only")

# EPA 2024 table -- the owner reads these off the website.
check("12 ug/m3 is AQI 56", ugm3_to_aqi(12), 56)
check("9 ug/m3 is the Good/Moderate line", ugm3_to_aqi(9), 50)
check("AQI 59 is 13.4 ug/m3 on the 2024 table", aqi_to_ugm3(59), 13.4)
check("...and 15.9 on the legacy one", aqi_to_ugm3(59, "legacy"), 15.9)
check("round trip holds", ugm3_to_aqi(aqi_to_ugm3(81)), 81)

# The local sensor's feed id keeps its prefix; numeric uids get an '@'.
from breathe.outdoor import _feed_url
check("numeric uid is addressed as @NNNNN",
      _feed_url(12345), "https://api.waqi.info/feed/@12345/")
check("a prefixed community id is used as-is",
      _feed_url("A12345"), "https://api.waqi.info/feed/A12345/")

# The local sensor is display-only: it rides alongside the reference reading
# and must never change the number the open/close decision is made on.
base = combiner("median")._combine(rows, [])
base.local = OutdoorReading(aqi=11, pm25_aqi=11, pm25_ugm3=2.0,
                            station="street", observed="2026-10-11 09:29:04")
check("attaching a local reading leaves the decision value untouched",
      base.pm25_aqi, 81)
check("the local reading is carried alongside for display",
      base.local.pm25_aqi, 11)
check("OutdoorReading carries no local by default", OutdoorReading(
      aqi=1, pm25_aqi=1, pm25_ugm3=None, station="s", observed="t").local, None)

failed = [c for c in checks if not c[0]]
for ok, name, got, want in checks:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        print(f"          got {got!r}, want {want!r}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
