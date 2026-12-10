"""Daemon.manual(): the Home Assistant on/off, with fake units -- no LAN needed."""

import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from breathe.daemon import Daemon
from breathe.policy import UnitMemory
from breathe.purifier import PurifierState

checks = []


def check(name, got, want):
    checks.append((got == want, name, got, want))


class FakeUnit:
    def __init__(self, name, power, reachable=True, boom=False):
        self.name, self.power, self.reachable, self.boom = name, power, reachable, boom
        self.applied = []

    def read(self):
        return PurifierState(self.name, self.reachable, power=self.power)

    def apply(self, command, state, dry_run=False):
        if self.boom:
            raise OSError("timeout")
        self.applied.append(command)
        if command.power == state.power:
            return []
        self.power = command.power
        return ["power on" if command.power else "power off"]


def daemon(home=True, units=None):
    d = Daemon.__new__(Daemon)  # skip __init__: no presence probe, no devices, no DB
    d.config = SimpleNamespace(policy=SimpleNamespace(manual_override_minutes=60),
                               dry_run=False)
    d.presence = SimpleNamespace(is_home=lambda: home)
    d.purifiers = units or [FakeUnit("bedroom", False), FakeUnit("middle", False)]
    d.memory = {u.name: UnitMemory(last_command=object()) for u in d.purifiers}
    d.actions = []
    d.store = SimpleNamespace(record_action=lambda *a: d.actions.append(a))
    d.mqtt = None
    return d


d = daemon()
before = time.time()
d.manual(True, "Home Assistant")
check("both units switched on", [u.power for u in d.purifiers], [True, True])
m = d.memory["bedroom"]
check("override holds for an hour",
      3590 <= m.override_until - before <= 3610, True)
check("last command cleared, so it is not read as a fresh override",
      m.last_command, None)
check("reason says where it came from", "Home Assistant" in m.explain, True)
check("each change recorded", len(d.actions), 2)

d.manual(False, "Home Assistant")
check("off switches both off", [u.power for u in d.purifiers], [False, False])

away = daemon(home=False)
away.manual(True, "Home Assistant")
check("away: 'on' refused (away beats manual)",
      [u.applied for u in away.purifiers], [[], []])
check("away: no override set", away.memory["bedroom"].override_until, None)
away.purifiers[0].power = True
away.manual(False, "Home Assistant")
check("away: 'off' still allowed", away.purifiers[0].power, False)

mixed = daemon(units=[FakeUnit("bedroom", False, boom=True), FakeUnit("middle", False),
                      FakeUnit("ghost", False, reachable=False)])
mixed.manual(True, "Home Assistant")
check("a failing unit doesn't block the other", mixed.purifiers[1].power, True)
check("failed unit gets no override", mixed.memory["bedroom"].override_until, None)
check("unreachable unit untouched", mixed.purifiers[2].applied, [])

already = daemon(units=[FakeUnit("bedroom", True), FakeUnit("middle", True)])
already.manual(True, "Home Assistant")
check("already on: nothing recorded", already.actions, [])
check("already on: override still taken (you asked for it)",
      already.memory["middle"].override_until is not None, True)

failed = [c for c in checks if not c[0]]
for ok, name, got, want in checks:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    if not ok:
        print(f"          got {got!r}, want {want!r}")
print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
sys.exit(1 if failed else 0)
