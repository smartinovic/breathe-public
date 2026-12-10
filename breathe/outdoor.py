"""Outdoor air from the WAQI / aqicn public network.

Several stations, not one. The six nearest to the flat disagreed by 29 AQI
points on the evening this was written (58-87), which is the ordinary spread of
a city sensor network, not a fault -- and it is exactly why a single station is
a poor thing to steer on. One feed can also go stale, drift, or sit downwind of
a bus lane for an afternoon.

The combination is a **median** rather than a mean, because the failure worth
defending against is one station going badly wrong rather than all of them
drifting slightly, and a median ignores an outlier instead of averaging it in.
The spread is kept and reported, so visible disagreement stays visible.

Note the numeric id in an aqicn.org/station/@NNNNN/ URL is a map-marker
id, not a feed id. A sensor.community feed keeps an "A" prefix in its id
(e.g. A12345) and is fetched as /feed/A12345/ -- /feed/@12345/ answers
"Unknown ID". A nearby one can ride along as a
fresh, local, DISPLAY-ONLY reading beside the reference median: a low-cost
sensor can under-read, so it is shown to the owner, never steered on. On a
winter inversion the street also reads filthy before the flat
does, which is exactly when you want the purifiers already spun up.

Note WAQI reports `iaqi.pm25.v` as a US-EPA AQI *index*, not a concentration in
ug/m3. Decisions therefore use AQI units directly, to avoid depending on which
revision of the EPA breakpoint table the upstream feed applies. The ug/m3
conversion below is for display and logging only.
"""

from __future__ import annotations

import time
from statistics import median
from dataclasses import dataclass, field

import requests

from .config import OutdoorConfig

FEED = "https://api.waqi.info/feed/@{station}/"


def _feed_url(ident) -> str:
    s = str(ident)
    # A numeric uid addresses a feed as @NNNNN; a prefixed community id such
    # as "A12345" is already fully qualified and must not get another "@".
    return f"https://api.waqi.info/feed/{'@' + s if s[:1].isdigit() else s}/"

# US EPA PM2.5 breakpoints as revised 6 May 2024: (C_lo, C_hi, I_lo, I_hi).
# The Good/Moderate boundary moved from 12.0 to 9.0 ug/m3 to track the new
# annual standard, and the upper bands were pulled down too. Using the old
# table overstates concentration badly in the middle of the range -- AQI 59
# reads as 15.9 ug/m3 on the old breakpoints and 13.4 on these.
_BREAKPOINTS = [
    (0.0, 9.0, 0, 50),
    (9.1, 35.4, 51, 100),
    (35.5, 55.4, 101, 150),
    (55.5, 125.4, 151, 200),
    (125.5, 225.4, 201, 300),
    (225.5, 325.4, 301, 500),
]

_BREAKPOINTS_LEGACY = [
    (0.0, 12.0, 0, 50),
    (12.1, 35.4, 51, 100),
    (35.5, 55.4, 101, 150),
    (55.5, 150.4, 151, 200),
    (150.5, 250.4, 201, 300),
    (250.5, 350.4, 301, 400),
    (350.5, 500.4, 401, 500),
]


def _table(scale: str):
    return _BREAKPOINTS_LEGACY if scale == "legacy" else _BREAKPOINTS


def aqi_to_ugm3(aqi: float, scale: str = "2024") -> float | None:
    """Invert the EPA piecewise-linear index. Approximate by construction."""
    for c_lo, c_hi, i_lo, i_hi in _table(scale):
        if i_lo <= aqi <= i_hi:
            return round((aqi - i_lo) * (c_hi - c_lo) / (i_hi - i_lo) + c_lo, 1)
    return None


def ugm3_to_aqi(conc: float, scale: str = "2024") -> int | None:
    """Forward direction, so a threshold can be written in ug/m3 and compared
    against the index the feed actually reports."""
    for c_lo, c_hi, i_lo, i_hi in _table(scale):
        if c_lo <= conc <= c_hi:
            return round((conc - c_lo) * (i_hi - i_lo) / (c_hi - c_lo) + i_lo)
    return 500 if conc > _table(scale)[-1][1] else None


@dataclass
class OutdoorReading:
    aqi: int | None
    pm25_aqi: int | None
    pm25_ugm3: float | None
    station: str
    observed: str
    temperature: float | None = None
    humidity: float | None = None
    stale: bool = False
    # Populated when more than one station contributed.
    sources: list = field(default_factory=list)   # [(uid, name, pm25_aqi)]
    dropped: list = field(default_factory=list)   # [(uid, why)]
    attribution: str | None = None
    # A single fresh, continuous sensor shown alongside the reference median
    # for timeliness. Display only; never fed into the open/close decision.
    local: "OutdoorReading | None" = None

    @property
    def usable(self) -> bool:
        return self.pm25_aqi is not None

    @property
    def spread(self) -> tuple[int, int] | None:
        vals = [v for _, _, v in self.sources if v is not None]
        return (min(vals), max(vals)) if len(vals) > 1 else None

    def describe(self) -> str:
        n = len([v for _, _, v in self.sources if v is not None])
        if n <= 1:
            return self.station
        sp = self.spread
        return f"{n} stations, spread {sp[0]}-{sp[1]} AQI" if sp else f"{n} stations"


class Outdoor:
    """Polls the configured stations at most once per `poll_minutes`."""

    def __init__(self, config: OutdoorConfig):
        self.config = config
        self._cached: OutdoorReading | None = None
        self._fetched_at: float = 0.0

    @property
    def stations(self) -> list[int]:
        if self.config.stations:
            return list(self.config.stations)
        return [self.config.station] if self.config.station else []

    def get(self, now: float | None = None) -> OutdoorReading | None:
        now = now if now is not None else time.time()
        if not self.config.enabled or not self.stations:
            return None
        fresh = now - self._fetched_at < self.config.poll_minutes * 60
        if self._cached is not None and fresh:
            return self._cached

        readings: list[tuple[int, OutdoorReading]] = []
        dropped: list[tuple[int, str]] = []
        for uid in self.stations:
            try:
                r = self._fetch(uid)
            except Exception as exc:
                dropped.append((uid, type(exc).__name__))
                continue
            if r.pm25_aqi is None:
                dropped.append((uid, "no pm2.5"))
                continue
            if self._too_old(r, now):
                dropped.append((uid, "stale"))
                continue
            readings.append((uid, r))

        local = self._fetch_local()
        if not readings:
            # Never let the public network take the automation down; the indoor
            # sensors are authoritative and this only ever adds a boost.
            if self._cached is not None:
                self._cached.stale = True
                self._cached.local = local
            return self._cached

        combined = self._combine(readings, dropped)
        combined.local = local
        self._cached, self._fetched_at = combined, now
        return combined

    def _too_old(self, r: OutdoorReading, now: float) -> bool:
        if not self.config.max_age_hours or not r.observed or r.observed == "?":
            return False
        try:
            stamp = time.mktime(time.strptime(r.observed[:19], "%Y-%m-%d %H:%M:%S"))
        except Exception:
            return False
        return (now - stamp) > self.config.max_age_hours * 3600

    def _combine(self, readings, dropped) -> OutdoorReading:
        values = [r.pm25_aqi for _, r in readings]
        how = (self.config.combine or "median").lower()
        if how == "worst":
            pm = max(values)
        elif how == "mean":
            pm = round(sum(values) / len(values))
        elif how == "nearest":
            pm = values[0]            # `stations` is kept in distance order
        else:
            pm = int(median(values))  # robust to one station going wrong

        nearest = readings[0][1]
        return OutdoorReading(
            aqi=pm,
            pm25_aqi=pm,
            pm25_ugm3=aqi_to_ugm3(pm, self.config.epa_scale),
            station=nearest.station,
            observed=nearest.observed,
            # Temperature is weather, not pollution: the closest station is the
            # right answer, and averaging it across the city is meaningless.
            temperature=nearest.temperature,
            humidity=nearest.humidity,
            sources=[(uid, r.station, r.pm25_aqi) for uid, r in readings],
            dropped=dropped,
        )

    def _fetch_local(self) -> "OutdoorReading | None":
        """The nearby continuous sensor, best-effort. Display only: it is
        never dropped for staleness and never fed into the decision, because a
        low-cost sensor can under-read."""
        ident = getattr(self.config, "local_station", "") or ""
        if not ident:
            return None
        try:
            r = self._fetch(ident)
        except Exception:
            return None
        return r if r.pm25_aqi is not None else None

    def _fetch(self, station) -> OutdoorReading:
        resp = requests.get(
            FEED.format(station=station),
            params={"token": self.config.token},
            timeout=12,
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("status") != "ok":
            raise RuntimeError(f"waqi: {body.get('data')}")
        data = body["data"]
        # An invalid station id still comes back under a top-level "ok" with the
        # failure nested one level down, e.g. {"status":"error","msg":"Unknown
        # ID"}. Checking only the outer status leaves you silently reading
        # nothing, forever.
        if not isinstance(data, dict) or data.get("status") == "error":
            raise RuntimeError(f"waqi station {station}: "
                               f"{data.get('msg') if isinstance(data, dict) else data}")
        pm25 = data.get("iaqi", {}).get("pm25", {}).get("v")
        attrib = "; ".join(
            a.get("name", "") for a in data.get("attributions", [])
            if a.get("name")
        ) or None
        return OutdoorReading(
            aqi=data.get("aqi") if isinstance(data.get("aqi"), int) else None,
            pm25_aqi=int(pm25) if pm25 is not None else None,
            pm25_ugm3=aqi_to_ugm3(pm25, self.config.epa_scale)
            if pm25 is not None else None,
            station=data.get("city", {}).get("name", "?"),
            observed=data.get("time", {}).get("s", "?"),
            temperature=data.get("iaqi", {}).get("t", {}).get("v"),
            humidity=data.get("iaqi", {}).get("h", {}).get("v"),
            attribution=attrib,
        )
