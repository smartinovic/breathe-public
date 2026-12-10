"""Configuration loading.

Secrets (device tokens, the WAQI key) live in ~/.config/breathe/config.toml,
never in this repo.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path

CONFIG_PATH = Path(
    os.environ.get("BREATHE_CONFIG", Path.home() / ".config" / "breathe" / "config.toml")
)
STATE_DIR = Path(
    os.environ.get("BREATHE_STATE", Path.home() / ".local" / "state" / "breathe")
)


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class PurifierConfig:
    name: str
    ip: str
    model: str
    token: str
    max_level: int = 14
    # A unit parked in a closed room reports air that is not representative of
    # the flat; `trust_sensor = false` makes it follow the other unit instead.
    trust_sensor: bool = True
    # What this unit does during quiet hours. Night mode belongs to the room
    # you sleep in, not to the flat: the bedroom should drop to the device's
    # own Silent mode, while a unit two rooms away has no reason to slow down
    # just because it is dark.
    #   "silent" - switch to the device's Silent/Sleep mode
    #   "off"    - shut down for the night; nobody is in this room
    #   "cap"    - keep cleaning, but no faster than policy.quiet_max_level
    #   "none"   - no night restriction at all
    night_mode: str = "cap"


@dataclass(frozen=True)
class PresenceConfig:
    ip: str
    mac: str = ""
    away_after_minutes: int = 15
    sweep_every_minutes: int = 5


@dataclass(frozen=True)
class OutdoorConfig:
    # Several stations, nearest first. One feed can go stale or sit downwind of
    # something for an afternoon; the six nearest to this flat disagreed by 29
    # AQI points on an ordinary evening.
    stations: list = field(default_factory=list)
    combine: str = "median"     # median | mean | worst | nearest
    max_age_hours: float = 4.0
    station: int = 0            # single-station fallback
    # A single fresh, continuously-updating sensor (a nearby
    # sensor.community / AirNet feed) shown alongside the reference median
    # for timeliness. DISPLAY ONLY -- it does not feed the open/close
    # decision, because a low-cost sensor can under-read. Keep the feed id's
    # prefix, e.g. "A12345" (fetched as /feed/A12345/, with no '@').
    local_station: str = ""
    token: str = ""
    poll_minutes: int = 15
    # Which revision of the EPA breakpoint table to read the feed's index with.
    # "2024" is the current standard; "legacy" is the pre-May-2024 one, in case
    # the upstream feed turns out not to have updated.
    epa_scale: str = "2024"

    @property
    def enabled(self) -> bool:
        return bool(self.token) and bool(self.stations or self.station)


@dataclass(frozen=True)
class PolicyConfig:
    season_start: str = "10-01"
    season_end: str = "04-15"
    enforce_season: bool = True
    # Anchored to the *annual* guidelines, not the 24-hour ones: this is air
    # that gets breathed continuously, so WHO 2021's 5 ug/m3 annual figure and
    # the EPA's 9.0 are the relevant comparators, not WHO's 24-hour 15 or the
    # EPA's 24-hour 35. Sitting at a steady 20 is not "fine", it is several
    # times the level either body considers safe year-round.
    on_threshold: float = 12.0
    off_threshold: float = 6.0
    # Above `high_threshold` the response stops being gentle: the fan steps to
    # `high_level` and ramps from there to the unit's maximum by `saturation`.
    high_threshold: float = 25.0
    low_level: int = 3
    high_level: int = 8
    saturation: float = 50.0
    off_delay_minutes: int = 20
    # Before switching a unit off on the strength of its OWN sensor, idle it
    # and take a second reading. A running purifier samples air it has just
    # cleaned, so it declares the room clean while the far side of it is not;
    # a couple of minutes at Silent lets the air around the sensor equilibrate
    # with the room before the decision is made.
    sniff_before_off: bool = True
    sniff_minutes: float = 3.0
    # Written in AQI because that is the unit the feed reports, but it can be
    # given in ug/m3 instead and converted, so every threshold in this file can
    # be read in the same unit.
    outdoor_boost_aqi: int = 150
    outdoor_boost_ugm3: float | None = None
    outdoor_boost_level: int = 4
    away_action: str = "off"  # off | silent
    quiet_start: str = "23:00"
    quiet_end: str = "07:00"
    quiet_max_level: int = 3
    manual_override_minutes: int = 60

    def in_season(self, when: date) -> bool:
        if not self.enforce_season:
            return True
        start = _md(self.season_start)
        end = _md(self.season_end)
        today = (when.month, when.day)
        if start <= end:  # same-year window
            return start <= today <= end
        return today >= start or today <= end  # wraps new year

    def in_quiet_hours(self, when: datetime) -> bool:
        start, end = _hm(self.quiet_start), _hm(self.quiet_end)
        now = when.time()
        if start <= end:
            return start <= now < end
        return now >= start or now < end


@dataclass(frozen=True)
class WindowsConfig:
    """Telegram advice on whether it is worth opening up."""

    notify: bool = False
    open_below: float = 12.0   # ug/m3 outdoors
    margin: float = 2.0        # must beat indoors by this much to be worth it
    # A *dwell*: the new verdict has to hold this long before it is announced.
    # Without it a reading wandering across 12 produces a stream of
    # contradictory messages.
    dwell_minutes: int = 30
    # Bad air is a standing condition worth repeating; good air is not. You act
    # on "open up" once and then the window is open -- being told again every
    # six hours is noise. So the reminder is deliberately one-sided.
    repeat_bad_hours: float = 6.0
    quiet_from: str = "22:00"
    quiet_until: str = "08:00"


@dataclass
class MqttConfig:
    # Mirror breathe into Home Assistant over MQTT (display only; breathe keeps
    # control). breathe runs on a different host than the broker, so `host` is
    # the broker's LAN address, not the in-cluster name "core-mosquitto".
    enable: bool = False
    host: str = "127.0.0.1"
    port: int = 1883
    username: str = ""
    password: str = ""
    discovery_prefix: str = "homeassistant"
    base_topic: str = "breathe"

    @property
    def ready(self) -> bool:
        return self.enable and bool(self.host)


@dataclass(frozen=True)
class Config:
    presence: PresenceConfig
    outdoor: OutdoorConfig
    policy: PolicyConfig
    sensor: "SensorConfig" = None  # type: ignore[assignment]
    windows: WindowsConfig = None  # type: ignore[assignment]
    purifiers: list[PurifierConfig] = field(default_factory=list)
    mqtt: "MqttConfig" = None  # type: ignore[assignment]
    interval_seconds: int = 60
    dry_run: bool = False


def _md(value: str) -> tuple[int, int]:
    month, _, day = value.partition("-")
    return int(month), int(day)


def _hm(value: str) -> time:
    hour, _, minute = value.partition(":")
    return time(int(hour), int(minute))


def load(path: Path | None = None) -> Config:
    path = path or CONFIG_PATH
    if not path.exists():
        raise ConfigError(
            f"no config at {path}\n"
            "Run `breathe init` to write a template, then fill in the tokens."
        )
    raw = tomllib.loads(path.read_text())

    purifiers = [PurifierConfig(**entry) for entry in raw.get("purifier", [])]
    if not purifiers:
        raise ConfigError(f"{path} defines no [[purifier]] entries")
    missing = [p.name for p in purifiers if not p.token]
    if missing:
        raise ConfigError(
            f"missing token for: {', '.join(missing)} -- run `breathe tokens`"
        )

    from .sensor import SensorConfig

    return Config(
        presence=PresenceConfig(**raw["presence"]),
        sensor=SensorConfig(**raw.get("sensor", {})),
        windows=WindowsConfig(**raw.get("windows", {})),
        outdoor=OutdoorConfig(**raw.get("outdoor", {})),
        mqtt=MqttConfig(**raw.get("mqtt", {})),
        policy=PolicyConfig(**raw.get("policy", {})),
        purifiers=purifiers,
        interval_seconds=raw.get("interval_seconds", 60),
        dry_run=raw.get("dry_run", False),
    )
