"""Publish breathe's state to MQTT with Home Assistant discovery.

breathe keeps control of the purifiers; this mirrors what it sees and decides
into Home Assistant, so the flat's air, the street readings and the ventilation
verdict all land on one dashboard beside the boiler and the rest.

The one thing that flows the other way is a manual on/off for both units (the
"Purifiers" switch). It is queued here and applied by the daemon exactly as if
someone had pressed the units' own buttons -- see `Daemon.manual()`.

Discovery is published once per (re)connect as retained config topics under
`<discovery_prefix>/...`; state is published every tick as retained values
under `<base_topic>/...`. A retained last-will marks breathe offline if the
daemon dies, so the entities grey out rather than freeze on a stale number.

paho is an optional import: if it is missing or MQTT is not configured, this is
a no-op and the daemon runs exactly as before.
"""

from __future__ import annotations

import json
import logging
import queue

try:
    import paho.mqtt.client as mqtt
except ImportError:  # optional dependency
    mqtt = None

log = logging.getLogger("breathe.mqtt")

# (component, key, name, extra_discovery, value_fn) for the hub device.
# A "switch" also gets a command topic: its state topic + "/set".
_HUB = [
    ("switch", "purifiers", "Purifiers",
     {"icon": "mdi:air-purifier", "payload_on": "ON", "payload_off": "OFF"},
     lambda s: ("ON" if any((u or {}).get("power") for u in s["units"].values())
                else "OFF") if s.get("units") else None),
    ("sensor", "outdoor_official_aqi", "Outdoor AQI (official)",
     {"state_class": "measurement", "icon": "mdi:cloud-outline"},
     lambda s: (s.get("outdoor") or {}).get("pm25_aqi")),
    ("sensor", "outdoor_official_ugm3", "Outdoor PM2.5 (official)",
     {"device_class": "pm25", "unit_of_measurement": "µg/m³",
      "state_class": "measurement"},
     lambda s: (s.get("outdoor") or {}).get("pm25_ugm3")),
    ("sensor", "outdoor_local_aqi", "Outdoor AQI (local sensor)",
     {"state_class": "measurement", "icon": "mdi:cloud-outline"},
     lambda s: ((s.get("outdoor") or {}).get("local") or {}).get("pm25_aqi")),
    ("sensor", "outdoor_local_ugm3", "Outdoor PM2.5 (local sensor)",
     {"device_class": "pm25", "unit_of_measurement": "µg/m³",
      "state_class": "measurement"},
     lambda s: ((s.get("outdoor") or {}).get("local") or {}).get("pm25_ugm3")),
    ("sensor", "windows", "Windows",
     {"icon": "mdi:window-open-variant"},
     lambda s: (("open" if (s.get("windows") or {}).get("verdict") == "open"
                 else "keep shut") if s.get("windows") else None)),
    ("binary_sensor", "home", "Home",
     {"device_class": "occupancy"},
     lambda s: ("ON" if s.get("home") else "OFF")),
]

# (component, key, name, extra, value_fn(unit_dict)) per purifier.
_UNIT = [
    ("sensor", "pm25", "PM2.5",
     {"device_class": "pm25", "unit_of_measurement": "µg/m³",
      "state_class": "measurement"},
     lambda u: u.get("pm25")),
    ("sensor", "temperature", "Temperature",
     {"device_class": "temperature", "unit_of_measurement": "°C",
      "state_class": "measurement"},
     lambda u: u.get("temperature")),
    ("sensor", "humidity", "Humidity",
     {"device_class": "humidity", "unit_of_measurement": "%",
      "state_class": "measurement"},
     lambda u: u.get("humidity")),
    ("sensor", "filter", "Filter life",
     {"unit_of_measurement": "%", "icon": "mdi:air-filter",
      "state_class": "measurement"},
     lambda u: u.get("filter_life")),
    ("sensor", "status", "Status", {"icon": "mdi:fan"},
     lambda u: ("unreachable" if not u.get("reachable")
                else "off" if not u.get("power")
                else f"on · {u.get('mode')} L{u.get('level')}")),
]


class MqttPublisher:
    def __init__(self, config):
        self.config = config
        self.client = None
        self._discovered = False
        self._commands: queue.SimpleQueue[bool] = queue.SimpleQueue()

    @property
    def enabled(self) -> bool:
        return bool(mqtt) and getattr(self.config, "ready", False)

    @property
    def _avail(self) -> str:
        return f"{self.config.base_topic}/status"

    @property
    def command_topic(self) -> str:
        return self._state_topic(f"{self.config.base_topic}_hub", "purifiers") + "/set"

    def take_command(self) -> bool | None:
        """The oldest pending manual on/off (True/False), or None. Non-blocking."""
        try:
            return self._commands.get_nowait()
        except queue.Empty:
            return None

    def connect(self) -> None:
        if not self.enabled or self.client is not None:
            return
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="breathe")
        if self.config.username:
            c.username_pw_set(self.config.username, self.config.password)
        c.will_set(self._avail, "offline", retain=True)
        c.on_connect = self._on_connect
        c.on_message = self._on_message
        try:
            c.connect(self.config.host, self.config.port, 30)
            c.loop_start()
            self.client = c
            log.info("mqtt: connecting to %s:%s", self.config.host, self.config.port)
        except Exception as exc:
            log.warning("mqtt connect failed: %s", exc)
            self.client = None

    def _on_connect(self, cl, userdata, flags, rc, props=None):
        if rc != 0:  # paho v2 ReasonCode compares to int; 0 == success
            log.warning("mqtt connect refused: rc=%s", rc)
            return
        cl.publish(self._avail, "online", retain=True)
        cl.subscribe(self.command_topic)
        # Re-assert discovery after any reconnect (HA may have restarted too).
        self._discovered = False
        log.info("mqtt connected")

    def _on_message(self, cl, userdata, msg):
        """paho's network thread: only queue it; the daemon loop does the work."""
        payload = msg.payload.decode(errors="replace").strip().upper()
        if payload in ("ON", "OFF"):
            self._commands.put(payload == "ON")
        else:
            log.warning("mqtt: ignoring %r on %s", payload, msg.topic)

    def publish(self, status: dict) -> None:
        """Called each tick. Best-effort: never raise into the control loop."""
        if not self.enabled:
            return
        try:
            if self.client is None:
                self.connect()
            if self.client is None:
                return
            if not self._discovered:
                self._publish_discovery(status)
                self._discovered = True
            self._publish_state(status)
        except Exception as exc:
            log.warning("mqtt publish failed: %s", exc)

    def close(self) -> None:
        if self.client is not None:
            try:
                self.client.publish(self._avail, "offline", retain=True)
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass
            self.client = None

    # -- internals ---------------------------------------------------------

    def _device(self, node: str, name: str, is_hub: bool) -> dict:
        d = {"identifiers": [node], "name": name}
        if is_hub:
            d.update(manufacturer="breathe", model="air automation")
        else:
            d.update(manufacturer="Xiaomi", via_device=f"{self.config.base_topic}_hub")
        return d

    def _disc_topic(self, component: str, node: str, key: str) -> str:
        return f"{self.config.discovery_prefix}/{component}/{node}/{key}/config"

    def _state_topic(self, node: str, key: str) -> str:
        return f"{self.config.base_topic}/{node}/{key}"

    def _announce(self, component, node, key, name, extra, device):
        cfg = {
            "name": name,
            "unique_id": f"{node}_{key}",
            "object_id": f"{node}_{key}",
            "state_topic": self._state_topic(node, key),
            "availability_topic": self._avail,
            "device": device,
        }
        cfg.update(extra)
        if component == "switch":
            cfg["command_topic"] = cfg["state_topic"] + "/set"
        self.client.publish(self._disc_topic(component, node, key),
                            json.dumps(cfg), retain=True)

    def _publish_discovery(self, status: dict) -> None:
        hub = f"{self.config.base_topic}_hub"
        hub_dev = self._device(hub, "breathe", is_hub=True)
        for component, key, name, extra, _ in _HUB:
            self._announce(component, hub, key, name, extra, hub_dev)
        for unit in (status.get("units") or {}):
            node = f"{self.config.base_topic}_{unit}"
            dev = self._device(node, f"{unit.capitalize()} purifier", is_hub=False)
            for component, key, name, extra, _ in _UNIT:
                self._announce(component, node, key, f"{name}", extra, dev)
        log.info("mqtt: discovery published (%d units)", len(status.get("units") or {}))

    def _publish_state(self, status: dict) -> None:
        hub = f"{self.config.base_topic}_hub"
        for _, key, _, _, fn in _HUB:
            v = fn(status)
            if v is not None:
                self.client.publish(self._state_topic(hub, key), str(v), retain=True)
        for unit, data in (status.get("units") or {}).items():
            node = f"{self.config.base_topic}_{unit}"
            for _, key, _, _, fn in _UNIT:
                v = fn(data)
                if v is not None:
                    self.client.publish(self._state_topic(node, key), str(v), retain=True)
