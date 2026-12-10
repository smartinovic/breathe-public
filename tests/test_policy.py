import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from breathe.config import Config, OutdoorConfig, PolicyConfig, PresenceConfig, PurifierConfig
from breathe.policy import (Inputs, UnitMemory, decide, detect_manual_override,
                            level_for, representative_pm)
from breathe.purifier import Command, PurifierState

UNIT = PurifierConfig(name="living", ip="10.0.0.1", model="zhimi.airpurifier.v7",
                      token="0" * 32, max_level=16)


def cfg(**policy_kw):
    return Config(
        presence=PresenceConfig(ip="10.0.0.9"),
        outdoor=OutdoorConfig(),
        policy=PolicyConfig(**policy_kw),
        purifiers=[UNIT],
    )


def state(power=False, mode="", level=None, aqi=None):
    return PurifierState("living", True, power=power, mode=mode, level=level, aqi=aqi)


def inputs(when, home=True, aqi=None, outdoor=None, power=False, mode="", level=None):
    return Inputs(now=when, home=home, outdoor_aqi=outdoor,
                  states={"living": state(power, mode, level, aqi)})


WINTER_DAY = datetime(2026, 1, 15, 14, 0)
WINTER_NIGHT = datetime(2026, 1, 15, 2, 0)
SUMMER_DAY = datetime(2026, 7, 15, 14, 0)

checks = []


def check(name, got, want):
    ok = got == want
    checks.append((ok, name, got, want))


# --- away beats everything -------------------------------------------------
c = decide(cfg(), UNIT, inputs(WINTER_DAY, home=False, aqi=90, power=True, mode="favorite"), UnitMemory())
check("away with filthy air -> off", (c.power, c.reason), (False, "away"))

m = UnitMemory(override_until=datetime(2030, 1, 1).timestamp())
c = decide(cfg(), UNIT, inputs(WINTER_DAY, home=False, aqi=90, power=True), m)
check("away beats a manual override", c.power, False)

c = decide(cfg(away_action="silent"), UNIT, inputs(WINTER_DAY, home=False, aqi=90, power=True), UnitMemory())
check("away_action=silent", (c.power, c.mode), (True, "silent"))

# --- the on/off band -------------------------------------------------------
c = decide(cfg(), UNIT, inputs(WINTER_DAY, aqi=40), UnitMemory())
check("pm 40 -> on, favorite", (c.power, c.mode), (True, "favorite"))

# 18 ug/m3 is ~3.5x the WHO annual guideline: it must not be ignored.
c = decide(cfg(), UNIT, inputs(WINTER_DAY, aqi=18), UnitMemory())
check("pm 18 from cold -> turns on", (c.power, c.mode), (True, "favorite"))

c = decide(cfg(), UNIT, inputs(WINTER_DAY, aqi=9, power=True, mode="favorite"), UnitMemory())
check("pm 9 is the dead zone -> hold", c, None)

m = UnitMemory(low_since=WINTER_DAY.timestamp() - 25 * 60)
c = decide(cfg(), UNIT, inputs(WINTER_DAY, aqi=4, power=True, mode="favorite"), m)
# Not straight to off any more: its own sensor has to be corroborated first.
check("pm 4 for 25 min -> idle and re-read", (c.power, c.mode), (True, "silent"))
c = decide(cfg(sniff_before_off=False), UNIT,
           inputs(WINTER_DAY, aqi=4, power=True, mode="favorite"),
           UnitMemory(low_since=WINTER_DAY.timestamp() - 25 * 60))
check("pm 4 for 25 min -> off when sniffing is disabled", (c.power, c.mode), (False, None))

m = UnitMemory(low_since=WINTER_DAY.timestamp() - 5 * 60)
c = decide(cfg(), UNIT, inputs(WINTER_DAY, aqi=4, power=True), m)
check("pm 4 for only 5 min -> hold", c, None)

# --- level mapping ---------------------------------------------------------
p = PolicyConfig()
check("low band is flat at low_level", level_for(12, p, 16), 3)
check("low band still flat near the top", level_for(24, p, 16), 3)
check("stepping over high_threshold jumps to high_level", level_for(25, p, 16), 8)
check("just above high_threshold ramps", level_for(26, p, 16), 8)
check("mid high-band", level_for(40, p, 16), 13)
check("level at saturation", level_for(50, p, 16), 16)
check("level above saturation clamps", level_for(400, p, 16), 16)
check("the step is real", level_for(25, p, 16) - level_for(24, p, 16), 5)

# --- quiet hours -----------------------------------------------------------
c = decide(cfg(), UNIT, inputs(WINTER_NIGHT, aqi=90), UnitMemory())
check("night_mode=cap caps the level", (c.power, c.level), (True, 3))
c = decide(cfg(), UNIT, inputs(WINTER_DAY, aqi=90), UnitMemory())
check("daytime does not cap", c.level, 16)

# --- per-unit night behaviour ----------------------------------------------
BEDROOM = PurifierConfig(name="living", ip="10.0.0.1", model="zhimi.airp.vb4",
                         token="0" * 32, max_level=14, night_mode="silent")
OFF_AT_NIGHT = PurifierConfig(name="living", ip="10.0.0.1", model="zhimi.airpurifier.v7",
                              token="0" * 32, max_level=16, night_mode="off")
UNRESTRICTED = PurifierConfig(name="living", ip="10.0.0.1", model="zhimi.airpurifier.v7",
                              token="0" * 32, max_level=16, night_mode="none")

c = decide(cfg(), BEDROOM, inputs(WINTER_NIGHT, aqi=40), UnitMemory())
check("bedroom at night -> silent mode", (c.power, c.mode), (True, "silent"))

c = decide(cfg(), OFF_AT_NIGHT, inputs(WINTER_NIGHT, aqi=40, power=True), UnitMemory())
check("middle room at night -> off", (c.power, c.mode), (False, None))

c = decide(cfg(), OFF_AT_NIGHT, inputs(WINTER_NIGHT, aqi=200, power=True), UnitMemory())
check("off at night even when the air is filthy", c.power, False)

c = decide(cfg(), OFF_AT_NIGHT, inputs(WINTER_DAY, aqi=40), UnitMemory())
check("same unit runs normally by day", (c.power, c.mode), (True, "favorite"))

c = decide(cfg(), UNRESTRICTED, inputs(WINTER_NIGHT, aqi=40), UnitMemory())
check("night_mode=none keeps full speed", c.level, 13)

# --- season gate -----------------------------------------------------------
c = decide(cfg(), UNIT, inputs(SUMMER_DAY, aqi=90), UnitMemory())
check("summer never self-starts", c, None)
c = decide(cfg(), UNIT, inputs(SUMMER_DAY, aqi=90, power=True, mode="favorite"), UnitMemory())
check("summer still steers a unit already on", (c.power, c.mode), (True, "favorite"))
c = decide(cfg(enforce_season=False), UNIT, inputs(SUMMER_DAY, aqi=90), UnitMemory())
check("enforce_season=false works year round", c.power, True)
check("season wraps the new year", PolicyConfig().in_season(datetime(2026, 2, 3).date()), True)
check("season excludes May", PolicyConfig().in_season(datetime(2026, 5, 3).date()), False)

# --- the thresholds are anchored to the annual guidelines ------------------
P = PolicyConfig()
check("WHO annual (5) is below the on-threshold", P.on_threshold > 5.0, True)
check("EPA annual (9.0) is below the on-threshold", P.on_threshold > 9.0, True)
check("on-threshold is at or under WHO 24h (15)", P.on_threshold <= 15.0, True)
check("dead zone is non-empty", P.off_threshold < P.on_threshold, True)

# --- outdoor boost ---------------------------------------------------------
c = decide(cfg(), UNIT, inputs(WINTER_DAY, aqi=10, outdoor=180), UnitMemory())
check("clean inside, filthy outside -> pre-emptive boost", (c.power, c.level), (True, 4))
c = decide(cfg(), UNIT, inputs(WINTER_DAY, aqi=10, outdoor=80), UnitMemory())
check("merely mediocre outside -> no boost", c, None)

# --- manual override -------------------------------------------------------
m = UnitMemory(last_command=Command(True, "favorite", 5), last_command_at=0.0)
check("human switched it off", detect_manual_override(state(power=False), m, 10_000), True)
m = UnitMemory(last_command=Command(True, "favorite", 5), last_command_at=0.0)
check("human changed the mode", detect_manual_override(state(True, "auto", 5), m, 10_000), True)
m = UnitMemory(last_command=Command(True, "favorite", 5), last_command_at=0.0)
check("unchanged is not an override", detect_manual_override(state(True, "favorite", 5), m, 10_000), False)
m = UnitMemory(last_command=Command(True, "favorite", 5), last_command_at=9_990.0)
check("inside the grace window", detect_manual_override(state(power=False), m, 10_000), False)

m = UnitMemory()
inp = inputs(WINTER_DAY, aqi=90, power=False)
m.last_command, m.last_command_at = Command(True, "favorite", 16), 0.0
check("override -> hands off", decide(cfg(), UNIT, inp, m), None)
check("override armed for an hour", round((m.override_until - WINTER_DAY.timestamp()) / 60), 60)

# --- the sniff cycle: don't believe a running purifier's "all clear" --------
from datetime import timedelta

def walk(cfg_, unit_, memory, minutes, aqi, power=True, mode="favorite"):
    """Advance the clock and ask again, as the daemon would."""
    when = WINTER_DAY + timedelta(minutes=minutes)
    inp = Inputs(now=when, home=True,
                 states={unit_.name: state(power, mode, 5, aqi)})
    return decide(cfg_, unit_, inp, memory)

C = cfg()
m = UnitMemory(low_since=WINTER_DAY.timestamp() - 25 * 60)

# t=0: clean for 25 min already -> must NOT switch off yet, must idle instead
c = walk(C, UNIT, m, 0, aqi=5)
check("sniff: idles instead of switching straight off", (c.power, c.mode), (True, "silent"))
check("sniff: reason explains the idle", "honest reading" in c.reason, True)

# t=1 min: still sampling, leave it alone
c = walk(C, UNIT, m, 1, aqi=5, mode="silent")
check("sniff: holds while equilibrating", c, None)

# t=4 min: still clean after idling -> genuinely clean, switch off
c = walk(C, UNIT, m, 4, aqi=5, mode="silent")
check("sniff: confirmed clean -> off", (c.power, c.mode), (False, None))
check("sniff: reason cites the idle", "confirmed after" in c.reason, True)

# The other path: idling reveals the room was NOT clean.
m2 = UnitMemory(low_since=WINTER_DAY.timestamp() - 25 * 60)
c = walk(C, UNIT, m2, 0, aqi=5)
check("sniff: starts idling", c.mode, "silent")
c = walk(C, UNIT, m2, 4, aqi=28, mode="silent")   # reading climbed once idle
check("sniff: dirty on re-read -> back to work", (c.power, c.mode), (True, "favorite"))
check("sniff: state cleared after abort", m2.sniff_started, None)

# A unit reading someone else's sensor has nothing to corroborate.
m3 = UnitMemory(low_since=WINTER_DAY.timestamp() - 25 * 60)
pair_clean = Inputs(now=WINTER_DAY, home=True, states={
    "middle": PurifierState("middle", True, power=True, mode="favorite", aqi=1.0),
    "bedroom": PurifierState("bedroom", True, power=True, mode="favorite", aqi=4.0),
})
BROKEN_ = PurifierConfig(name="middle", ip="10.0.0.1", model="zhimi.airpurifier.v7",
                         token="0" * 32, max_level=16, trust_sensor=False)
GOOD_ = PurifierConfig(name="bedroom", ip="10.0.0.2", model="zhimi.airp.vb4",
                       token="0" * 32, max_level=14)
two = Config(presence=PresenceConfig(ip="10.0.0.9"), outdoor=OutdoorConfig(),
             policy=PolicyConfig(), purifiers=[BROKEN_, GOOD_])
c = decide(two, BROKEN_, pair_clean, m3)
check("no sniff when following another unit", (c.power, c.mode), (False, None))

# External sensor present -> also no sniff, it is not measuring its own exhaust.
m4 = UnitMemory(low_since=WINTER_DAY.timestamp() - 25 * 60)
ext = Inputs(now=WINTER_DAY, home=True, external_pm=4.0,
             states={"living": state(True, "favorite", 5, 4.0)})
c = decide(cfg(), UNIT, ext, m4)
check("no sniff when an external monitor is present", (c.power, c.mode), (False, None))

# And it can be switched off entirely.
m5 = UnitMemory(low_since=WINTER_DAY.timestamp() - 25 * 60)
c = walk(cfg(sniff_before_off=False), UNIT, m5, 0, aqi=5)
check("sniff_before_off=false -> straight off", (c.power, c.mode), (False, None))

# --- a dead sensor must not poison the pool --------------------------------
# The Pro (middle room) reports a constant 1 whatever the air is doing.
BROKEN = PurifierConfig(name="middle", ip="10.0.0.1", model="zhimi.airpurifier.v7",
                        token="0" * 32, max_level=16, trust_sensor=False)
GOOD = PurifierConfig(name="bedroom", ip="10.0.0.2", model="zhimi.airp.vb4",
                      token="0" * 32, max_level=14)


def two_unit_cfg():
    return Config(presence=PresenceConfig(ip="10.0.0.9"), outdoor=OutdoorConfig(),
                  policy=PolicyConfig(), purifiers=[BROKEN, GOOD])


pair = Inputs(now=WINTER_DAY, home=True, states={
    "middle": PurifierState("middle", True, power=False, aqi=1.0),
    "bedroom": PurifierState("bedroom", True, power=False, aqi=55.0),
})
c = decide(two_unit_cfg(), BROKEN, pair, UnitMemory())
check("broken sensor follows the trusted unit", (c.power, c.mode), (True, "favorite"))
check("and uses the trusted unit's number", c.reason.startswith("pm2.5 55"), True)
check("source is named", "other unit" in c.reason, True)

pm, src = representative_pm(BROKEN, pair, {"bedroom"})
check("dead reading of 1 is excluded from the pool", (pm, src), (55.0, "other unit"))

# The reverse: the trusted unit still uses its own sensor, not the dead one.
pm, src = representative_pm(GOOD, pair, {"bedroom"})
check("trusted unit keeps its own sensor", (pm, src), (55.0, "own sensor"))

# Clean bedroom + dead middle sensor -> the middle unit must not be stuck on.
calm = Inputs(now=WINTER_DAY, home=True, states={
    "middle": PurifierState("middle", True, power=True, mode="favorite", aqi=1.0),
    "bedroom": PurifierState("bedroom", True, power=True, mode="favorite", aqi=4.0),
})
m = UnitMemory(low_since=WINTER_DAY.timestamp() - 25 * 60)
c = decide(two_unit_cfg(), BROKEN, calm, m)
check("clean bedroom winds the middle unit down too", c.power, False)

# --- unreachable -----------------------------------------------------------
bad = Inputs(now=WINTER_DAY, home=True, states={"living": PurifierState("living", False, error="timeout")})
check("unreachable unit -> no command", decide(cfg(), UNIT, bad, UnitMemory()), None)

failed = [c for c in checks if not c[0]]
for ok, name, got, want in checks:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        print(f"          got {got!r}, want {want!r}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
