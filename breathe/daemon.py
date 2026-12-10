"""The control loop.

One tick: probe presence, read both units, ask the policy what each should be
doing, send only the differences, write everything down.

Nothing here is allowed to be fatal. A purifier that drops off Wi-Fi, a WAQI
outage or a malformed reply all degrade to "do nothing this tick" -- the loop
must survive a Belgrade winter unattended.
"""

from __future__ import annotations

import logging
import signal
import time
from datetime import datetime

from .config import Config
from .outdoor import Outdoor
from .policy import Inputs, UnitMemory, decide
from .presence import Presence
from .purifier import Command, build
from .config import WindowsConfig
from .sensor import ExternalSensor, SensorConfig
from . import notify
from .mqtt import MqttPublisher
from .windows import advise, may_notify, should_announce
from .state import Store

log = logging.getLogger("breathe")


class Daemon:
    def __init__(self, config: Config, store: Store | None = None):
        self.config = config
        self.presence = Presence(config.presence)
        self.outdoor = Outdoor(config.outdoor)
        self.sensor = ExternalSensor(config.sensor or SensorConfig())
        self.purifiers = build(config.purifiers)
        self.memory = {p.name: UnitMemory() for p in self.purifiers}
        self.store = store or Store()
        self._stop = False
        self._candidate: tuple[str, float] | None = None
        self.mqtt = MqttPublisher(config.mqtt) if config.mqtt else None
        if self.mqtt:
            self.mqtt.connect()
        self._restore_timers()

    def _restore_timers(self) -> None:
        """Carry the off-delay across a restart rather than resetting it.

        The timer has to be rebuilt from whichever sensor actually governs the
        unit, not from the unit's own history. A unit with `trust_sensor =
        false` is steered by the other units, and this flat has one whose
        sensor is dead and reports a constant 1 -- read naively, that looks
        like an hour of spotless air and switches the unit off early.
        """
        threshold = self.config.policy.off_threshold
        trusted = [p.name for p in self.config.purifiers if p.trust_sensor]

        for unit in self.purifiers:
            sources = [unit.name] if unit.config.trust_sensor else trusted
            if not sources:
                continue
            starts = [self.store.clean_since(name, threshold) for name in sources]
            # The governing reading is the worst of the sources, so the clean
            # run begins only once the last of them has dropped below the line.
            if any(s is None for s in starts):
                continue
            since = max(starts)
            self.memory[unit.name].low_since = since
            via = "own sensor" if unit.config.trust_sensor else \
                f"via {', '.join(sources)}"
            log.info("%s: clean since %s (%s), off-delay timer resumed",
                     unit.name,
                     datetime.fromtimestamp(since).strftime("%H:%M:%S"), via)

    def install_signal_handlers(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self._handle_signal)

    def _handle_signal(self, signum, _frame) -> None:
        log.info("signal %s -- shutting down after this tick", signum)
        self._stop = True

    def manual(self, power: bool, source: str) -> None:
        """Switch every unit on or off by hand, e.g. from Home Assistant.

        Treated exactly like someone pressing the units' own buttons: the policy
        keeps its hands off for `manual_override_minutes`, then resumes. Away
        still beats it (see the README's precedence list) -- "on" for an empty flat is refused here,
        since the next tick would switch it straight back off anyway.
        """
        word = "on" if power else "off"
        if power and not self.presence.is_home():
            log.info("manual on from %s ignored: nobody home", source)
            return
        minutes = self.config.policy.manual_override_minutes
        for unit in self.purifiers:
            memory = self.memory[unit.name]
            state = unit.read()
            if not state.reachable:
                log.warning("%s: manual %s skipped, unreachable", unit.name, word)
                continue
            command = Command(power, reason=f"manual from {source}")
            try:
                changes = unit.apply(command, state, self.config.dry_run)
            except Exception as exc:  # one unit failing must not block the other
                log.warning("%s: manual %s failed: %s", unit.name, word, exc)
                continue
            memory.override_until = time.time() + minutes * 60
            memory.last_command = None
            memory.explain = (f"switched {word} from {source}; "
                              f"leaving it alone for {minutes}m")
            if changes:
                self.store.record_action(unit.name, command.describe(), changes,
                                         command.reason)
            log.info("%s: manual %s from %s (%s)", unit.name, word, source,
                     ", ".join(changes) or "already so")

    def _take_manual(self) -> bool:
        power = self.mqtt.take_command() if self.mqtt else None
        if power is None:
            return False
        self.manual(power, "Home Assistant")
        return True

    def tick(self) -> dict:
        now = datetime.now()
        seen = self.presence.probe()
        home = self.presence.is_home()

        external_pm = self.sensor.read()
        outdoor = self.outdoor.get()
        outdoor_aqi = outdoor.pm25_aqi if outdoor and outdoor.usable else None

        states = {}
        for unit in self.purifiers:
            state = unit.read()
            states[unit.name] = state
            if not state.reachable:
                log.warning("%s unreachable: %s", unit.name, state.error)
            self.store.record_reading(state, home, outdoor_aqi)

        inputs = Inputs(now=now, home=home, outdoor_aqi=outdoor_aqi,
                        states=states, external_pm=external_pm)

        results = {}
        for unit in self.purifiers:
            memory = self.memory[unit.name]
            command = decide(self.config, unit.config, inputs, memory)
            entry = {"state": states[unit.name].summary(), "action": None}
            if command is None:
                held = memory.override_until and time.time() < memory.override_until
                entry["action"] = "manual override" if held else "hold"
                results[unit.name] = entry
                continue
            try:
                changes = unit.apply(command, states[unit.name], self.config.dry_run)
            except Exception as exc:  # a dropped packet must not kill the loop
                log.warning("%s: apply failed: %s", unit.name, exc)
                results[unit.name] = {**entry, "action": f"failed: {exc}"}
                continue
            if changes:
                prefix = "[dry-run] " if self.config.dry_run else ""
                log.info("%s%s: %s (%s)", prefix, unit.name,
                         ", ".join(changes), command.reason)
                self.store.record_action(
                    unit.name, command.describe(), changes, command.reason)
                entry["action"] = f"{prefix}{', '.join(changes)}"
            else:
                entry["action"] = "already correct"
            memory.last_command = command
            memory.last_command_at = time.time()
            results[unit.name] = entry

        for unit in self.purifiers:
            memory = self.memory[unit.name]
            self.store.record_decision(
                unit.name, home, memory, states[unit.name], outdoor_aqi,
                memory.last_command if results[unit.name]["action"] not in
                ("hold", "manual override") else None)

        advice = self._window_advice(now, outdoor, states)

        status = {
            "updated": now.isoformat(timespec="seconds"),
            "home": home,
            "seen_this_tick": seen,
            "seconds_since_phone_seen": self.presence.seconds_since_seen(),
            "external_pm25": external_pm,
            "in_season": self.config.policy.in_season(now.date()),
            "quiet_hours": self.config.policy.in_quiet_hours(now),
            "outdoor": {
                "station": outdoor.station if outdoor else None,
                "agreement": outdoor.describe() if outdoor else None,
                "sources": outdoor.sources if outdoor else [],
                "dropped": outdoor.dropped if outdoor else [],
                "pm25_aqi": outdoor_aqi,
                "pm25_ugm3": outdoor.pm25_ugm3 if outdoor else None,
                "observed": outdoor.observed if outdoor else None,
                "stale": outdoor.stale if outdoor else None,
                "local": {
                    "pm25_aqi": outdoor.local.pm25_aqi,
                    "pm25_ugm3": outdoor.local.pm25_ugm3,
                    "observed": outdoor.local.observed,
                    "station": outdoor.local.station,
                    "attribution": outdoor.local.attribution,
                } if (outdoor and outdoor.local
                      and outdoor.local.pm25_aqi is not None) else None,
            } if outdoor else None,
            "units": {
                name: {
                    "reachable": states[name].reachable,
                    "power": states[name].power,
                    "mode": states[name].mode,
                    "level": states[name].level,
                    "pm25": states[name].aqi,
                    "temperature": states[name].temperature,
                    "humidity": states[name].humidity,
                    "filter_life": states[name].filter_life,
                    "action": results[name]["action"],
                    "why": self.memory[name].explain,
                }
                for name in states
            },
            "windows": {
                "verdict": advice.verdict, "reason": advice.reason,
            } if advice else None,
            "dry_run": self.config.dry_run,
        }
        self.store.write_status(status)
        if self.mqtt:
            self.mqtt.publish(status)
        return status

    def _window_advice(self, now, outdoor, states):
        """Verdict on ventilation, and whether it is worth saying out loud.

        Three reasons to send, and no others:
          * the verdict changed, and the new one has held for `dwell_minutes`;
          * it is still bad `repeat_bad_hours` after the last time we said so;
          * nothing has ever been said.

        Good air is never repeated. You open the window once; being reminded
        every six hours that it is still fine outside is how a channel gets
        muted.
        """
        cfg = self.config.windows or WindowsConfig()
        if outdoor is None or not outdoor.usable:
            return None
        trusted = {p.name for p in self.config.purifiers if p.trust_sensor}
        indoor = [s.aqi for n, s in states.items()
                  if s.aqi is not None and n in trusted]
        advice = advise(outdoor.pm25_ugm3, max(indoor) if indoor else None,
                        cfg.open_below, cfg.margin, outdoor.temperature)
        if advice is None:
            return None

        now_ts = time.time()
        # How long this verdict has held, so a reading hovering on the line
        # does not get announced twice.
        if self._candidate is None or self._candidate[0] != advice.verdict:
            self._candidate = (advice.verdict, now_ts)
        stable_for = now_ts - self._candidate[1]

        why = should_announce(advice.verdict, self.store.last_advice(),
                              stable_for, now_ts, cfg.dwell_minutes,
                              cfg.repeat_bad_hours)
        if why is None:
            return advice

        if self.config.dry_run:
            # A dry run decides and reports; messaging someone is a side effect
            # on the outside world, which is what the flag promises not to do.
            return advice
        if not cfg.notify or not may_notify(now, cfg.quiet_from, cfg.quiet_until):
            # Overnight the advice is simply not sent, and not recorded either,
            # so a change made at 03:00 is still announced once at 08:00.
            return advice

        sent = notify.send(self._advice_message(advice, why, outdoor))
        if sent:
            log.info("window advice -> %s (%s): %s",
                     advice.verdict, why, advice.reason)
        self.store.record_advice(advice.verdict, advice.reason, sent)
        return advice

    @staticmethod
    def _advice_message(advice, why, outdoor) -> str:
        if advice.good:
            head = "\U0001FA9F <b>Open the windows</b>"
        elif why == "still bad":
            head = "\U0001F6D1 <b>Windows still shut</b>"
        else:
            head = "\U0001F6D1 <b>Close the windows</b>"
        lines = [head, f"<i>{advice.reason}</i>"]
        if advice.indoor is not None:
            lines.append(f"\nIndoors: {advice.indoor:g} ug/m3")
        if outdoor is not None and outdoor.sources:
            sp = outdoor.spread
            n = len(outdoor.sources)
            lines.append(f"Official network: {outdoor.pm25_aqi} AQI"
                         + (f", {n} stations spanning {sp[0]}-{sp[1]}" if sp else ""))
        local = getattr(outdoor, "local", None) if outdoor is not None else None
        if local is not None and local.pm25_aqi is not None:
            note = ""
            if (outdoor.pm25_aqi is not None
                    and abs(local.pm25_aqi - outdoor.pm25_aqi) >= 20):
                note = " \u26A0 disagrees with the network"
            lines.append(f"Local sensor (live): {local.pm25_aqi} AQI{note}")
        return "\n".join(lines)

    def run(self) -> None:
        self.install_signal_handlers()
        log.info("breathe up: %d unit(s), %ss interval, dry_run=%s",
                 len(self.purifiers), self.config.interval_seconds,
                 self.config.dry_run)
        while not self._stop:
            started = time.time()
            try:
                self.tick()
            except Exception:
                log.exception("tick failed")
            elapsed = time.time() - started
            sleep_for = max(5.0, self.config.interval_seconds - elapsed)
            deadline = time.time() + sleep_for
            while not self._stop and time.time() < deadline:
                try:
                    if self._take_manual():
                        break  # tick now, so Home Assistant sees the result at once
                except Exception:
                    log.exception("manual command failed")
                # A slow manual command can carry us past the deadline between
                # the loop check and here; a negative sleep raises.
                time.sleep(max(0.0, min(1.0, deadline - time.time())))
        if self.mqtt:
            self.mqtt.close()
        self.store.close()
        log.info("breathe down")
