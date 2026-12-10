"""The decision engine.

Design rules, in the order they win:

1. Nobody home -> off. This is the whole point of the system and it overrides
   everything else, including a manual override and the season gate.
2. Out of season -> never switch anything *on* by itself. Belgrade air is only
   reliably bad from mid-October to mid-April; the rest of the year the
   purifiers should stay under your hand.
3. You touched a unit by hand -> back off that unit for an hour. A daemon that
   fights its owner over a button gets switched off, so it yields instead.
4. Otherwise: hysteresis on indoor PM2.5, with the outdoor station as an early
   warning, and a level ceiling at night.

One wrinkle makes rule 4 honest. A purifier's built-in sensor measures the air
the machine has just cleaned, so a running unit reports a clean room well
before the room is clean. Rather than believe it, the policy idles the unit for
`sniff_minutes` and re-reads before switching anything off -- see `decide`. The
check is skipped when the number came from somewhere unbiased: an external
sensor, or another unit.

The band between `off_threshold` and `on_threshold` is deliberately a dead
zone: inside it nothing changes, which is what stops the units cycling every
other minute around a single number.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .config import Config, PurifierConfig
from .purifier import Command, PurifierState


@dataclass
class Inputs:
    now: datetime
    home: bool
    outdoor_aqi: int | None = None
    states: dict[str, PurifierState] = field(default_factory=dict)
    external_pm: float | None = None  # the PMS5003 tap, once it is wired


@dataclass
class UnitMemory:
    """Per-unit memory the policy needs between ticks."""

    low_since: float | None = None
    sniff_started: float | None = None
    # Why the last decision went the way it did, for the log and the status
    # line. A system that only records the moments it acted cannot answer
    # "why is it still running?", which is the question actually asked of it.
    explain: str = ""
    pm_seen: float | None = None
    source: str = ""
    settles_at: float | None = None
    override_until: float | None = None
    last_command: Command | None = None
    last_command_at: float = 0.0


def level_for(pm: float, policy, max_level: int) -> int:
    """Map a PM2.5 reading onto the unit's favorite-speed scale.

    Two deliberate steps rather than one smooth ramp, because that is how the
    result is actually judged: merely-above-guideline air gets a quiet nudge,
    and properly dirty air gets real airflow.

        on_threshold .. high_threshold   -> low_level, flat
        high_threshold .. saturation     -> high_level ramping to max_level
        saturation and above             -> max_level
    """
    if pm >= policy.saturation:
        return max_level
    if pm >= policy.high_threshold:
        span = max(policy.saturation - policy.high_threshold, 1.0)
        frac = (pm - policy.high_threshold) / span
        level = round(policy.high_level + frac * (max_level - policy.high_level))
        return max(1, min(max_level, level))
    return max(1, min(max_level, policy.low_level))


def representative_pm(
    unit: PurifierConfig, inputs: Inputs, trusted: set[str] | None = None
) -> tuple[float | None, str]:
    """Which PM2.5 number should drive this unit.

    Its own sensor, unless it has been told not to trust it -- a unit in a
    closed room is not measuring the flat, and the Pro's sensor is simply
    broken (it reports a constant 1). An external sensor, once present, wins
    outright. Failing both, take the worst reading among the units whose
    sensors are trusted; erring toward cleaning air that may already be clean
    is the cheap mistake.

    A unit excluded by `trust_sensor` is excluded from this pool too, so a dead
    sensor can never drag the whole flat's picture down.
    """
    if inputs.external_pm is not None:
        return inputs.external_pm, "external sensor"

    own = inputs.states.get(unit.name)
    if unit.trust_sensor and own is not None and own.aqi is not None:
        return own.aqi, "own sensor"

    others = [
        s.aqi for name, s in inputs.states.items()
        if s.aqi is not None and (trusted is None or name in trusted)
    ]
    if others:
        return max(others), "other unit"
    return None, "no reading"


def detect_manual_override(
    state: PurifierState, memory: UnitMemory, now_ts: float, grace: float = 90.0
) -> bool:
    """Did a human move this unit since we last commanded it?

    Only the fields we actually set are compared -- a unit left in Auto picks
    its own fan speed, and that is not someone pressing a button.
    """
    cmd = memory.last_command
    if cmd is None or now_ts - memory.last_command_at < grace:
        return False
    if cmd.power != state.power:
        return True
    if cmd.power and cmd.mode and cmd.mode != state.mode:
        return True
    if cmd.power and cmd.mode == "favorite" and cmd.level is not None:
        if state.level is not None and state.level != cmd.level:
            return True
    return False


def decide(
    config: Config,
    unit: PurifierConfig,
    inputs: Inputs,
    memory: UnitMemory,
) -> Command | None:
    """Return the command for one unit, or None to leave it alone."""
    policy = config.policy
    now_ts = inputs.now.timestamp()
    state = inputs.states.get(unit.name)

    if state is None or not state.reachable:
        memory.explain = "unreachable"
        return None

    # (1) Away wins over everything.
    if not inputs.home:
        memory.low_since = None
        memory.sniff_started = None
        memory.explain = "away"
        if policy.away_action == "silent":
            return Command(True, "silent", None, "away: parked on silent")
        return Command(False, reason="away")

    # (3) Hand off to the human if they moved it themselves.
    if detect_manual_override(state, memory, now_ts):
        memory.override_until = now_ts + policy.manual_override_minutes * 60
        memory.last_command = None
        memory.explain = (f"you changed it by hand; leaving it alone for "
                          f"{policy.manual_override_minutes}m")
        return None
    if memory.override_until and now_ts < memory.override_until:
        mins = (memory.override_until - now_ts) / 60
        memory.explain = f"manual override, {mins:.0f}m left"
        return None
    memory.override_until = None

    trusted = {p.name for p in config.purifiers if p.trust_sensor}
    quiet_now = policy.in_quiet_hours(inputs.now)
    if quiet_now and (unit.night_mode or "cap").lower() == "off":
        # Nobody is in this room overnight, so it goes off regardless of the
        # reading. Checked before any PM arithmetic because it does not depend
        # on it.
        memory.low_since = None
        memory.explain = "night: this room is off overnight"
        return Command(False, reason="night: this room is off overnight")

    pm, source = representative_pm(unit, inputs, trusted)
    memory.pm_seen, memory.source = pm, source
    if pm is None:
        memory.explain = "no usable reading"
        return None

    in_season = policy.in_season(inputs.now.date())
    quiet = quiet_now
    boost_at = policy.outdoor_boost_aqi
    if policy.outdoor_boost_ugm3 is not None:
        from .outdoor import ugm3_to_aqi
        boost_at = ugm3_to_aqi(policy.outdoor_boost_ugm3) or boost_at
    boost = inputs.outdoor_aqi is not None and inputs.outdoor_aqi >= boost_at

    # (4a) Dirty enough to act on.
    if pm >= policy.on_threshold or boost:
        memory.low_since = None
        memory.sniff_started = None
        # (2) Out of season we never start a unit ourselves.
        if not in_season and not state.power:
            return None
        level = level_for(pm, policy, unit.max_level)
        why = f"pm2.5 {pm:g} ({source})"
        if boost:
            level = max(level, policy.outdoor_boost_level)
            why += f", outdoor AQI {inputs.outdoor_aqi}"
        memory.explain = why
        if quiet:
            night = (unit.night_mode or "cap").lower()
            if night == "silent":
                return Command(True, "silent", None, f"{why}, night mode")
            if night == "cap":
                capped = min(level, policy.quiet_max_level)
                if capped != level:
                    why += f", capped L{capped} for quiet hours"
                level = capped
            # "none": this room is not slept in, so it keeps its speed.
        return Command(True, "favorite", level, why)

    # (4b) Clean, and has been for long enough.
    if pm <= policy.off_threshold:
        if memory.low_since is None:
            memory.low_since = now_ts
        settled = now_ts - memory.low_since >= policy.off_delay_minutes * 60
        memory.settles_at = memory.low_since + policy.off_delay_minutes * 60
        if not settled:
            left = (memory.settles_at - now_ts) / 60
            memory.explain = (f"clean ({pm:g}) for "
                              f"{(now_ts - memory.low_since)/60:.0f}m of "
                              f"{policy.off_delay_minutes}m, {left:.0f}m to go")
            return None
        if not state.power:
            memory.explain = f"clean ({pm:g}), already off"
            return None

        # Only the unit's own sensor is suspect. A reading from an external
        # monitor or from a different unit was not taken inside the machine
        # doing the cleaning, so it needs no corroboration.
        needs_sniff = policy.sniff_before_off and source == "own sensor"
        if needs_sniff:
            if memory.sniff_started is None:
                memory.sniff_started = now_ts
                return Command(True, "silent", None,
                               f"pm2.5 {pm:g} looks clean -- idling "
                               f"{policy.sniff_minutes:g}m for an honest reading")
            if now_ts - memory.sniff_started < policy.sniff_minutes * 60:
                left = policy.sniff_minutes * 60 - (now_ts - memory.sniff_started)
                memory.explain = f"idling to re-read, {left/60:.1f}m to go"
                return None  # still equilibrating; stay on Silent
            # Still low after idling, so the room really is clean.
            memory.sniff_started = None
            return Command(False, reason=f"pm2.5 {pm:g} confirmed after "
                                         f"{policy.sniff_minutes:g}m idle")

        return Command(False, reason=f"pm2.5 {pm:g} for {policy.off_delay_minutes}m")

    # (4c) In the dead zone -- hold whatever it is doing.
    memory.low_since = None
    memory.sniff_started = None
    memory.settles_at = None
    memory.explain = (f"pm2.5 {pm:g} is between {policy.off_threshold:g} and "
                      f"{policy.on_threshold:g} -- holding")
    return None
