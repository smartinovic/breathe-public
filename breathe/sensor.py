"""Optional external PM2.5 sensor.

Two kinds are supported, and neither needs a broker or Home Assistant:

  * a Xiaomi air monitor already on the LAN (`cgllc.airmonitor.b1`,
    `cgllc.airmonitor.s1`, `zhimi.airmonitor.v1`), read over miIO with its own
    token -- same protocol as the purifiers;
  * an ESP32 running ESPHome next to a PMS5003, polled over HTTP.

When this sensor is present and fresh it outranks the purifiers' own readings,
because a purifier measures the air it has just finished cleaning: park one in
a corner on full speed and it will happily report clean air while the rest of
the room is not.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import requests


@dataclass(frozen=True)
class SensorConfig:
    # Either an ESPHome endpoint...
    url: str = ""           # e.g. http://pms-tap.local/sensor/pm2_5
    # ...or a Xiaomi air monitor on the LAN.
    ip: str = ""
    token: str = ""
    model: str = "cgllc.airmonitor.b1"
    timeout: float = 5.0
    max_age_seconds: int = 600

    @property
    def enabled(self) -> bool:
        return bool(self.url or (self.ip and self.token))

    @property
    def kind(self) -> str:
        return "http" if self.url else "miio"


class ExternalSensor:
    def __init__(self, config: SensorConfig):
        self.config = config
        self._value: float | None = None
        self._at: float = 0.0
        self._device = None

    def _read_miio(self) -> float:
        if self._device is None:
            from miio import AirQualityMonitor
            self._device = AirQualityMonitor(
                self.config.ip, self.config.token, model=self.config.model)
        return float(self._device.status().pm25)

    def _read_http(self) -> float:
        resp = requests.get(self.config.url, timeout=self.config.timeout)
        resp.raise_for_status()
        return float(resp.json()["value"])

    def read(self, now: float | None = None) -> float | None:
        """Latest PM2.5 in ug/m3, or None if absent, unreachable or stale."""
        now = now if now is not None else time.time()
        if not self.config.enabled:
            return None
        try:
            value = self._read_http() if self.config.kind == "http" else self._read_miio()
        except Exception:
            # Fall through to the cached value, which ages out on its own.
            if self._value is not None and now - self._at <= self.config.max_age_seconds:
                return self._value
            return None
        self._value, self._at = value, now
        return value
