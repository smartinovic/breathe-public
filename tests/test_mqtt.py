"""The MQTT mirror: topic construction and value extraction, no broker needed."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from breathe.config import MqttConfig
from breathe.mqtt import MqttPublisher, _HUB, _UNIT

checks = []


def check(name, got, want):
    checks.append((got == want, name, got, want))


cfg = MqttConfig(enable=True, host="192.168.1.10", username="breathe", password="x")
p = MqttPublisher(cfg)

check("not ready when disabled", MqttConfig(enable=False, host="h").ready, False)
check("not ready without a host", MqttConfig(enable=True, host="").ready, False)
check("ready when enabled + host", cfg.ready, True)
check("discovery topic", p._disc_topic("sensor", "breathe_hub", "windows"),
      "homeassistant/sensor/breathe_hub/windows/config")
check("state topic", p._state_topic("breathe_bedroom", "pm25"),
      "breathe/breathe_bedroom/pm25")

status = {
    "home": True,
    "outdoor": {"pm25_aqi": 43, "pm25_ugm3": 7.7,
                "local": {"pm25_aqi": 14, "pm25_ugm3": 2.5}},
    "windows": {"verdict": "open"},
    "units": {"bedroom": {"reachable": True, "power": True, "mode": "favorite",
                          "level": 3, "pm25": 5, "temperature": 24,
                          "humidity": 54, "filter_life": 80}},
}
hub = {k: fn(status) for _, k, _, _, fn in _HUB}
check("official ug/m3 extracted", hub["outdoor_official_ugm3"], 7.7)
check("local AQI extracted from nested dict", hub["outdoor_local_aqi"], 14)
check("open verdict maps to 'open'", hub["windows"], "open")
check("home maps to ON", hub["home"], "ON")

shut = {k: fn({"home": False, "windows": {"verdict": "closed"}})
        for _, k, _, _, fn in _HUB}
check("closed verdict maps to 'keep shut'", shut["windows"], "keep shut")
check("away maps to OFF", shut["home"], "OFF")

uvals = {k: fn(status["units"]["bedroom"]) for _, k, _, _, fn in _UNIT}
check("unit pm2.5", uvals["pm25"], 5)
check("running unit status text", uvals["status"], "on · favorite L3")
off = {k: fn({"reachable": True, "power": False, "mode": "auto", "level": 1})
       for _, k, _, _, fn in _UNIT}
check("off unit status", off["status"], "off")
unreach = {k: fn({"reachable": False}) for _, k, _, _, fn in _UNIT}
check("unreachable unit status", unreach["status"], "unreachable")

# A missing outdoor block must yield None, never explode.
none_hub = {k: fn({}) for _, k, _, _, fn in _HUB}
check("no outdoor -> official None", none_hub["outdoor_official_aqi"], None)
check("no outdoor -> local None", none_hub["outdoor_local_aqi"], None)
check("no windows -> None", none_hub["windows"], None)

# --- the manual "Purifiers" switch -----------------------------------------
check("switch ON when any unit runs", hub["purifiers"], "ON")
two_off = {"units": {"a": {"power": False}, "b": {"power": False}}}
check("switch OFF when every unit is off",
      [fn(two_off) for _, k, _, _, fn in _HUB if k == "purifiers"][0], "OFF")
check("no units -> switch None", none_hub["purifiers"], None)
check("command topic", p.command_topic, "breathe/breathe_hub/purifiers/set")
check("nothing queued -> None", p.take_command(), None)


class Msg:
    def __init__(self, payload, topic="breathe/breathe_hub/purifiers/set"):
        self.payload, self.topic = payload, topic


p._on_message(None, None, Msg(b"ON"))
p._on_message(None, None, Msg(b" off\n"))
p._on_message(None, None, Msg(b"toggle"))  # junk is dropped, not queued
check("ON queued first", p.take_command(), True)
check("then OFF (case/whitespace tolerant)", p.take_command(), False)
check("junk payload not queued", p.take_command(), None)

failed = [c for c in checks if not c[0]]
for ok, name, got, want in checks:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        print(f"          got {got!r}, want {want!r}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
