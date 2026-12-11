"""breathe -- command line."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import socket
import struct
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__
from .config import CONFIG_PATH, Config, ConfigError, load
from .state import Store

TEMPLATE = '''# breathe -- ~/.config/breathe/config.toml
# Written by `breathe init`. Tokens come from `breathe tokens`.

interval_seconds = 60
dry_run = false

[presence]
ip                 = "{phone_ip}"
mac                = "{phone_mac}"   # iPhone private Wi-Fi address (stable per SSID)
away_after_minutes = 15              # silence this long before you count as out
sweep_every_minutes = 5

[sensor]
# Optional independent PM2.5 sensor. When present and fresh it outranks BOTH
# purifiers' built-in sensors -- which is the point: a purifier measures the
# air it has just cleaned, so left to themselves they declare victory early.
#
# Either a Xiaomi air monitor already on the LAN:
#   ip    = "192.168.0.x"
#   token = "..."                      # from `breathe tokens`
#   model = "cgllc.airmonitor.b1"
# or an ESPHome box:
#   url   = "http://pms-tap.local/sensor/pm2_5"
max_age_seconds = 600

[windows]
# Telegram advice on whether it is worth opening up, sent only when the verdict
# actually changes -- a message that flips with every wobble over the threshold
# is one you learn to ignore. Needs a Telegram bot; see breathe/notify.py.
notify        = false
open_below    = 12.0   # ug/m3 outdoors; above this, keep them shut
margin        = 2.0    # must beat indoors by this much to be worth the heat
dwell_minutes    = 30  # a new verdict must hold this long before it is sent
repeat_bad_hours = 6   # re-send "still shut" this often; good air never repeats
quiet_from    = "22:00"
quiet_until   = "08:00"

[outdoor]
# WAQI station uids, nearest first (see the README's "Outdoor" section for how
# to find them). A median across several beats trusting any one of them.
stations      = []
combine       = "median"  # median | mean | worst | nearest
max_age_hours = 4
token        = ""      # free key: https://aqicn.org/data-platform/token/
poll_minutes = 15
epa_scale    = "2024"  # breakpoint table: "2024" (current) or "legacy"

[policy]
season_start  = "10-01"   # heating season (air degrades early)
season_end    = "04-15"
enforce_season = true
# WHO 2021 annual guideline is 5 ug/m3, EPA 2024 annual is 9.0. These are the
# figures that matter for air you breathe all day; the 24-hour limits (15 WHO,
# 35 EPA) are for episodes, not for where you live.
on_threshold  = 12.0      # ug/m3 indoor: spin up at or above this
off_threshold = 6.0       # and wind down at or below this
high_threshold = 25.0     # above this it stops being gentle
low_level     = 3         # speed while 12-25 ug/m3
high_level    = 8         # speed at 25, ramping to max by `saturation`
saturation    = 50.0      # full speed from here up
off_delay_minutes = 20
# A running purifier samples the air it just cleaned, so before trusting its
# own sensor's "all clear" it idles and re-reads. Skipped when the reading came
# from an external monitor or another unit.
sniff_before_off  = true
sniff_minutes     = 3
outdoor_boost_aqi   = 150 # street AQI justifying pre-emptive cleaning
# outdoor_boost_ugm3 = 35.0   # same thing in ug/m3, wins if set
outdoor_boost_level = 4
away_action   = "off"     # off | silent
quiet_start   = "23:00"
quiet_end     = "07:00"
quiet_max_level = 3       # only applies to units with night_mode = "cap"
manual_override_minutes = 60

{purifiers}
'''

PURIFIER_BLOCK = '''[[purifier]]
name      = "{name}"
ip        = "{ip}"
model     = "{model}"
token     = ""
max_level = {max_level}
trust_sensor = true
night_mode = "cap"        # silent | cap | none
'''


def _broadcast_targets() -> list[str]:
    """The limited broadcast, plus the directed broadcast of this host's /24.

    macOS sends 255.255.255.255 out of one interface only, and some routers
    drop it, so the subnet's own x.y.z.255 goes out as well. The /24 is an
    assumption that fits home LANs; on a wider subnet the first target still
    applies.
    """
    targets = ["255.255.255.255"]
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # UDP connect sends nothing; it only picks the route
            own = probe.getsockname()[0]
        if not own.startswith("127."):
            targets.append(own.rsplit(".", 1)[0] + ".255")
    except OSError:
        pass
    return targets


def discover(timeout: float = 6.0) -> list[dict]:
    """miIO discovery broadcast: who on this LAN speaks the Xiaomi protocol."""
    hello = bytes.fromhex("21310020") + b"\xff" * 28
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.4)
    for target in _broadcast_targets():
        try:
            sock.sendto(hello, (target, 54321))
        except OSError:
            pass
    found: dict[str, dict] = {}
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data, addr = sock.recvfrom(1024)
        except socket.timeout:
            continue
        if len(data) >= 32 and data[:2] == b"\x21\x31":
            name = ""
            try:
                name = socket.gethostbyaddr(addr[0])[0]
            except OSError:
                pass
            found[addr[0]] = {
                "ip": addr[0],
                "did": struct.unpack(">I", data[8:12])[0],
                "hostname": name,
            }
    sock.close()
    return sorted(found.values(), key=lambda d: d["ip"])


def cmd_discover(args) -> int:
    devices = discover()
    if not devices:
        print("no miIO devices answered. Same Wi-Fi as the purifiers?")
        return 1
    for dev in devices:
        model = dev["hostname"].split("_")[0].replace("-", ".", 2) if dev["hostname"] else "?"
        print(f"  {dev['ip']:16s} did={dev['did']:<12} {model}")
    return 0


def cmd_init(args) -> int:
    path = Path(args.config) if args.config else CONFIG_PATH
    if path.exists() and not args.force:
        print(f"{path} exists -- pass --force to overwrite")
        return 1
    blocks = []
    for dev in discover():
        host = dev["hostname"]
        model = host.split("_")[0].replace("-", ".", 2) if host else "zhimi.airpurifier.v7"
        legacy = ".airpurifier." in model
        blocks.append(PURIFIER_BLOCK.format(
            name=f"unit-{dev['ip'].rsplit('.', 1)[-1]}",
            ip=dev["ip"], model=model, max_level=16 if legacy else 14))
    if not blocks:
        blocks = [PURIFIER_BLOCK.format(name="living", ip="192.168.1.100",
                                        model="zhimi.airpurifier.v7", max_level=16)]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TEMPLATE.format(
        phone_ip=args.phone_ip, phone_mac=args.phone_mac,
        purifiers="\n".join(blocks)))
    path.chmod(0o600)
    print(f"wrote {path}")
    print("next: `breathe tokens`, paste the tokens in, then `breathe once --dry-run`")
    return 0


def _fill_tokens(path: Path, by_ip: dict[str, str]) -> int:
    """Write tokens into the matching [[purifier]] blocks, comments intact.

    A line edit rather than a tomllib round-trip, because re-serialising the
    file would throw away every comment in it.
    """
    lines = path.read_text().splitlines()
    out, current_ip, filled = [], None, 0
    for line in lines:
        stripped = line.strip()
        if stripped == "[[purifier]]":
            current_ip = None
        m = re.match(r'\s*ip\s*=\s*"([^"]+)"', line)
        if m:
            current_ip = m.group(1)
        m = re.match(r'(\s*token\s*=\s*)""(.*)$', line)
        if m and current_ip and current_ip in by_ip:
            out.append(f'{m.group(1)}"{by_ip[current_ip]}"{m.group(2)}')
            filled += 1
            continue
        out.append(line)
    path.write_text("\n".join(out) + "\n")
    path.chmod(0o600)
    return filled


def cmd_tokens(args) -> int:
    from .tokens import (CaptchaRequired, LoginError, TwoFactorRequired,
                         XiaomiCloud)

    def password() -> str:
        pw = os.environ.get("XIAOMI_PASSWORD")
        if not pw:
            pw = getpass.getpass("Xiaomi password (not echoed): ")
        return pw

    try:
        if args.code:
            cloud = XiaomiCloud.restore()
            cloud.submit_2fa(args.code)
            cloud.save()  # keep the authenticated session for a retry
        elif args.captcha:
            cloud = XiaomiCloud.restore()
            cloud.submit_captcha(args.captcha)
            cloud.save()
        else:
            username = args.username or os.environ.get("XIAOMI_USERNAME") or ""
            cloud, reused = XiaomiCloud.resume_or_new(username)
            if cloud.authenticated and not os.environ.get("XIAOMI_PASSWORD"):
                # Already logged in from an earlier step -- don't make the user
                # walk the captcha and 2FA again just to re-read the list.
                print(f"reusing the live session for {cloud.username}")
            elif reused and not os.environ.get("XIAOMI_PASSWORD"):
                print(f"reusing the stored credential for {cloud.username}")
                cloud.restart()
            else:
                XiaomiCloud.clear()
                cloud = XiaomiCloud()
                username = username or input(
                    "Xiaomi account (email, phone or ID): ").strip()
                cloud.login(username, password())
    except CaptchaRequired as exc:
        label = "Captcha rejected -- here is a new one" if exc.rejected \
            else "Captcha required"
        print(f"\n{label}. Image saved to:\n  {exc.image_path}\n")
        if sys.platform == "darwin":
            # Opening it is the whole interaction; make it one less step.
            subprocess.run(["open", str(exc.image_path)], check=False)
        print("Solve it, then re-run (case-sensitive):")
        print("  .venv/bin/breathe tokens --captcha <CODE> --write")
        print("\n(no password needed -- this session already holds it)")
        return 3
    except TwoFactorRequired as exc:
        print(f"\nXiaomi sent a verification code to your {exc.where}.")
        print("Re-run with it:  breathe tokens --code <CODE>")
        return 4
    except LoginError as exc:
        print(f"login failed: {exc}", file=sys.stderr)
        return 1

    devices = cloud.devices([args.region] if args.region else None)
    if not devices:
        print("logged in, but the account lists no devices on any region tried",
              file=sys.stderr)
        return 1

    print(f"\n{'name':24s} {'model':26s} {'ip':16s} token")
    print("-" * 104)
    for dev in devices:
        print(f"{dev['name'][:23]:24s} {dev['model'][:25]:26s} "
              f"{dev['ip']:16s} {dev['token']}")

    path = Path(args.config) if args.config else CONFIG_PATH
    if args.write and path.exists():
        by_ip = {d["ip"]: d["token"] for d in devices if d["ip"] and d["token"]}
        filled = _fill_tokens(path, by_ip)
        print(f"\nfilled {filled} token(s) into {path}")
    elif path.exists():
        print(f"\nPaste these into {path}, or re-run with --write")

    XiaomiCloud.clear()
    return 0


def _load(args) -> Config:
    config = load(Path(args.config) if args.config else None)
    if getattr(args, "dry_run", False):
        object.__setattr__(config, "dry_run", True)
    return config


def cmd_once(args) -> int:
    from .daemon import Daemon
    config = _load(args)
    daemon = Daemon(config)
    status = daemon.tick()
    print(_render(status))
    return 0


def cmd_run(args) -> int:
    from .daemon import Daemon
    config = _load(args)
    Daemon(config).run()
    return 0


def cmd_status(args) -> int:
    store = Store()
    if not store.status_path.exists():
        print("no status yet -- run `breathe once`")
        return 1
    status = json.loads(store.status_path.read_text())
    if args.json:
        print(json.dumps(status, indent=2))
        return 0
    print(_render(status))
    stats = store.stats(24)
    if stats["samples"]:
        avg = stats["pm25_avg"] or 0
        duty = 100 * (stats["samples_powered"] or 0) / stats["samples"]
        print(f"\nlast 24h: pm2.5 avg {avg:.1f}, peak {stats['pm25_max']:.0f}, "
              f"running {duty:.0f}% of samples")
    return 0


def cmd_log(args) -> int:
    for ts, unit, command, changes, reason in Store().recent_actions(args.limit):
        when = datetime.fromtimestamp(ts).strftime("%d %b %H:%M")
        print(f"{when}  {unit:10s} -> {command:14s} {changes}  ({reason})")
    return 0


def cmd_report(args) -> int:
    store = Store()
    r = store.report(args.hours)
    if not r["ticks"]:
        print(f"no decisions recorded in the last {args.hours}h")
        return 1
    span = (r["last"] - r["first"]) / 3600 if r["first"] else 0
    print(f"last {args.hours}h -- {r['ticks']} ticks over {span:.1f}h, "
          f"home {100 * (r['home_share'] or 0):.0f}% of the time")
    if r["outdoor"] and r["outdoor"][0]:
        print(f"outdoor AQI: avg {r['outdoor'][0]:.0f}, peak {r['outdoor'][1]:.0f}")
    for name, u in r["units"].items():
        print(f"\n{name}")
        if u["pm_avg"] is not None:
            print(f"  pm2.5      avg {u['pm_avg']:.1f}, range {u['pm_min']:g}-{u['pm_max']:g}")
            print(f"  over 12    {100 * u['above_12']:.0f}% of samples"
                  f"   |  over 25  {100 * u['above_25']:.0f}%")
        print(f"  running    {100 * u['run_share']:.0f}% of samples, "
              f"{u['actions']} change(s) made")
        if u["levels"]:
            shown = ", ".join(f"L{lv}x{n}" for lv, n in u["levels"][:5] if lv is not None)
            if shown:
                print(f"  at levels  {shown}")
        if u["unreachable"]:
            print(f"  !! unreachable on {u['unreachable']} reads")
        if u["holds"]:
            print("  why it held:")
            for why, n in u["holds"]:
                if why:
                    print(f"      {n:4d}x  {why}")
    if r["advice"]:
        print("\nwindow advice")
        for ts, verdict, reason, sent in r["advice"]:
            when = datetime.fromtimestamp(ts).strftime("%d %b %H:%M")
            flag = "sent" if sent else "not sent"
            print(f"  {when}  {verdict:6s} {reason}  ({flag})")
    return 0


def cmd_timeline(args) -> int:
    rows = Store().timeline(args.hours, args.unit)
    if not rows:
        print("nothing recorded in that window")
        return 1
    print(f"{'time':8s} {'unit':9s} {'pm':>5s} {'state':16s} {'did':14s} why")
    last = {}
    for ts, unit, pm, power, mode, level, command, explain in rows:
        state = (f"on/{mode} L{level}" if power else "off")
        key = (unit, state, command, explain)
        if args.changes_only and last.get(unit) == key[1:]:
            continue
        last[unit] = key[1:]
        when = datetime.fromtimestamp(ts).strftime("%H:%M:%S")
        print(f"{when} {unit:9s} {pm if pm is not None else '-':>5} "
              f"{state:16s} {command or '-':14s} {explain or ''}")
    return 0


def cmd_windows(args) -> int:
    """Ask right now, and optionally push it to Telegram."""
    from .outdoor import Outdoor
    from .purifier import build
    from .windows import advise
    from . import notify as notifier

    config = _load(args)
    outdoor = Outdoor(config.outdoor).get()
    if outdoor is None or not outdoor.usable:
        print("no outdoor reading available (is the WAQI token set?)")
        return 1
    indoor = [s.aqi for s in (p.read() for p in build(config.purifiers))
              if s.aqi is not None]
    trusted = [c.name for c in config.purifiers if c.trust_sensor]
    inside = max(indoor) if indoor and trusted else None
    a = advise(outdoor.pm25_ugm3, inside, config.windows.open_below,
               config.windows.margin, outdoor.temperature)
    print(f"{a.headline()}\n  {a.reason}")
    if args.send:
        icon = "\U0001FA9F" if a.good else "\U0001F6D1"
        body = f"{icon} <b>{a.headline()}</b>\n<i>{a.reason}</i>"
        print("  telegram:", "sent" if notifier.send(body) else "FAILED (no credentials?)")
    return 0


def _render(status: dict) -> str:
    home = "HOME" if status["home"] else "AWAY"
    since = status.get("seconds_since_phone_seen")
    seen = f", phone last seen {since/60:.0f}m ago" if since else ""
    lines = [f"{status['updated']}  {home}{seen}"]
    flags = []
    if not status.get("in_season"):
        flags.append("out of season")
    if status.get("quiet_hours"):
        flags.append("quiet hours")
    if status.get("dry_run"):
        flags.append("DRY RUN")
    if flags:
        lines.append("  (" + ", ".join(flags) + ")")
    out = status.get("outdoor")
    if out and out.get("pm25_aqi") is not None:
        stale = " [stale]" if out.get("stale") else ""
        lines.append(f"  outdoor AQI {out['pm25_aqi']} (~{out['pm25_ugm3']} ug/m3)"
                     f"  {out.get('agreement') or out['station']}"
                     f"  @ {out['observed']}{stale}")
        for uid, name, val in (out.get("sources") or [])[:8]:
            lines.append(f"  {'':12s}{val:>4}  {name}")
        for uid, why in (out.get("dropped") or []):
            lines.append(f"  {'':12s}  --  station {uid} skipped ({why})")
        loc = out.get("local")
        if loc and loc.get("pm25_aqi") is not None:
            note = ""
            if (out.get("pm25_aqi") is not None
                    and abs(loc["pm25_aqi"] - out["pm25_aqi"]) >= 20):
                note = "  <- diverges from the network"
            src = loc.get("attribution") or loc.get("station") or "local sensor"
            lines.append(f"  local      AQI {loc['pm25_aqi']} "
                         f"(~{loc['pm25_ugm3']} ug/m3)  {src}"
                         f"  @ {loc['observed']}{note}")
    win = status.get("windows")
    if win:
        mark = "OPEN UP" if win["verdict"] == "open" else "keep shut"
        lines.append(f"  windows: {mark} -- {win['reason']}")
    for name, unit in status["units"].items():
        if not unit["reachable"]:
            lines.append(f"  {name:10s} unreachable")
            continue
        state = f"on/{unit['mode']}" if unit["power"] else "off"
        level = f" L{unit['level']}" if unit["power"] and unit["mode"] == "favorite" else ""
        pm = f"{unit['pm25']:g}" if unit["pm25"] is not None else "?"
        extra = ""
        if unit.get("temperature") is not None:
            extra = f"  {unit['temperature']:.0f}C {unit['humidity']:.0f}%"
        life = unit.get("filter_life")
        # A spent filter is the quietest way for this whole system to be
        # useless, so it is shown on every line once it gets low.
        filt = f"  filter {life}%{' <-- REPLACE' if life <= 10 else ''}" \
            if isinstance(life, int) and life <= 20 else ""
        lines.append(f"  {name:10s} {state}{level:5s} pm2.5 {pm:>4s}{extra}"
                     f"{filt}   [{unit['action']}]")
        why = unit.get("why")
        if why and unit["action"] in ("hold", "manual override"):
            lines.append(f"  {'':10s}   -> {why}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="breathe",
                                     description="presence-gated air purifier control")
    parser.add_argument("--version", action="version", version=f"breathe {__version__}")
    parser.add_argument("--config", help="path to config.toml")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("discover", help="find Xiaomi devices on this LAN")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("init", help="write a config template")
    p.add_argument("--force", action="store_true")
    p.add_argument("--phone-ip", default="192.168.1.2",
                   help="the phone's current LAN address (presence matches on --phone-mac)")
    p.add_argument("--phone-mac", default="")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("tokens", help="fetch device tokens from the Xiaomi cloud")
    p.add_argument("--username", help="email, phone number or Xiaomi ID")
    p.add_argument("--region", help="de, sg, ru, us, i2, cn (default: try all)")
    p.add_argument("--code", help="verification code, to resume a 2FA login")
    p.add_argument("--captcha", help="captcha solution, to resume a login")
    p.add_argument("--write", action="store_true",
                   help="write the tokens straight into config.toml")
    p.set_defaults(func=cmd_tokens)

    p = sub.add_parser("once", help="run a single tick and print the result")
    p.add_argument("--dry-run", action="store_true", help="decide but send nothing")
    p.set_defaults(func=cmd_once)

    p = sub.add_parser("run", help="run the control loop in the foreground")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("status", help="show the last known state")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("log", help="recent actions")
    p.add_argument("-n", "--limit", type=int, default=20)
    p.set_defaults(func=cmd_log)

    p = sub.add_parser("report", help="how the last N hours actually went")
    p.add_argument("--hours", type=int, default=24)
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("timeline", help="tick-by-tick, with the reason for each")
    p.add_argument("--hours", type=int, default=6)
    p.add_argument("--unit")
    p.add_argument("--changes-only", action="store_true",
                   help="collapse runs where nothing changed")
    p.set_defaults(func=cmd_timeline)

    p = sub.add_parser("windows", help="is it worth opening up right now?")
    p.add_argument("--send", action="store_true", help="also push to Telegram")
    p.set_defaults(func=cmd_windows)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"config: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
