"""One wrapper over two generations of Xiaomi purifier.

The flat has one of each:

  zhimi.airpurifier.v7  Mi Air Purifier Pro        legacy MiIO protocol
  zhimi.airp.vb4        Smart Air Purifier 4 Pro   MIoT protocol

python-miio exposes them through different classes, but the methods we need
(`on`, `off`, `set_mode`, `set_favorite_level`, `status`) happen to be named
identically on both. The enums are not shared, so mode is carried around as a
lowercase string and resolved per device.

Everything here is LAN-only: no Xiaomi cloud round-trip in the control path, so
the automation keeps working when the internet does not.
"""

from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass, field

from miio import AirPurifier, AirPurifierMiot
from miio.exceptions import DeviceException

from .config import PurifierConfig

log = logging.getLogger(__name__)

_LEGACY_MODES = importlib.import_module(AirPurifier.__module__).OperationMode
_MIOT_MODES = importlib.import_module(AirPurifierMiot.__module__).OperationMode

LEGACY_MODELS = importlib.import_module(AirPurifier.__module__).SUPPORTED_MODELS


@dataclass
class PurifierState:
    name: str
    reachable: bool
    power: bool = False
    mode: str = ""
    level: int | None = None
    aqi: float | None = None
    temperature: float | None = None
    humidity: float | None = None
    filter_life: int | None = None
    error: str = ""

    def summary(self) -> str:
        if not self.reachable:
            return f"{self.name}: unreachable ({self.error})"
        pm = f"{self.aqi:g}" if self.aqi is not None else "?"
        state = f"on/{self.mode}" if self.power else "off"
        lvl = f" L{self.level}" if self.power and self.mode == "favorite" else ""
        return f"{self.name}: {state}{lvl}  pm2.5={pm}"


@dataclass
class Command:
    """What the policy wants a unit to be doing. `None` means 'leave alone'."""

    power: bool
    mode: str | None = None
    level: int | None = None
    reason: str = ""

    def describe(self) -> str:
        if not self.power:
            return "off"
        bits = [self.mode or "on"]
        if self.level is not None and self.mode == "favorite":
            bits.append(f"L{self.level}")
        return " ".join(bits)


@dataclass
class Purifier:
    config: PurifierConfig
    _device: object | None = field(default=None, repr=False)

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def is_legacy(self) -> bool:
        return self.config.model in LEGACY_MODELS

    @property
    def device(self):
        if self._device is None:
            cls = AirPurifier if self.is_legacy else AirPurifierMiot
            kwargs = {} if self.is_legacy else {"model": self.config.model}
            self._device = cls(self.config.ip, self.config.token, **kwargs)
        return self._device

    def _modes(self):
        return _LEGACY_MODES if self.is_legacy else _MIOT_MODES

    def resolve_mode(self, mode: str):
        """'favorite' -> OperationMode.Favorite for whichever enum applies."""
        wanted = mode.strip().lower()
        for member in self._modes():
            if member.name.lower() == wanted:
                return member
        raise ValueError(f"{self.name}: unsupported mode {mode!r}")

    def read(self) -> PurifierState:
        try:
            st = self.device.status()
        except (DeviceException, OSError) as exc:
            return PurifierState(self.name, reachable=False, error=str(exc)[:120])
        mode = getattr(st, "mode", None)
        return PurifierState(
            name=self.name,
            reachable=True,
            power=bool(getattr(st, "is_on", False)),
            mode=mode.name.lower() if mode is not None else "",
            level=getattr(st, "favorite_level", None),
            aqi=_as_float(getattr(st, "aqi", None)),
            temperature=_as_float(getattr(st, "temperature", None)),
            humidity=_as_float(getattr(st, "humidity", None)),
            filter_life=getattr(st, "filter_life_remaining", None),
        )

    def apply(self, command: Command, current: PurifierState, dry_run: bool = False
              ) -> list[str]:
        """Send only the deltas. Returns a human-readable list of what changed."""
        changes: list[str] = []

        if not command.power:
            if current.power:
                changes.append("power off")
                if not dry_run:
                    self.device.off()
            return changes

        if not current.power:
            changes.append("power on")
            if not dry_run:
                self.device.on()

        if command.mode and command.mode != current.mode:
            changes.append(f"mode {current.mode or '?'} -> {command.mode}")
            if not dry_run:
                self.device.set_mode(self.resolve_mode(command.mode))

        if command.mode == "favorite" and command.level is not None:
            level = max(0, min(command.level, self.config.max_level))
            if level != current.level:
                changes.append(f"level {current.level} -> {level}")
                if not dry_run:
                    self.device.set_favorite_level(level)

        return changes


def _as_float(value) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def build(configs: list[PurifierConfig]) -> list[Purifier]:
    return [Purifier(c) for c in configs]
