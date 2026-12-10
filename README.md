# breathe

Turns two Xiaomi air purifiers on when the air is bad — but only when
somebody is home.

Belgrade's PM2.5 problem is seasonal and nocturnal: individual heating plus
winter inversions put the city among the worst in Europe between October and
April, and the purifiers are only worth their noise and filter life when there
are lungs in the room. Xiaomi Home can do a PM2.5 trigger, or a presence
trigger, but not the two combined with a season, a quiet-hours ceiling, and the
street readings from the stations nearby.

```
$ breathe status
2026-10-10T18:34:12  HOME
  outdoor AQI 61 (~16.4 ug/m3)  6 stations, spread 52-70 AQI  @ 2026-10-10 18:00:00
  living     on/favorite L3  pm2.5   31   22C 47%   [level 2 -> 3]
  bedroom    off             pm2.5    9   21C 49%   [hold]

last 24h: pm2.5 avg 14.2, peak 58, running 31% of samples
```

## How it decides

In order of precedence:

1. **Nobody home → off.** Overrides everything, including a manual override.
2. **Out of season → never self-start.** Mid-April to mid-October it keeps its
   hands off unless you ask otherwise (`enforce_season = false`).
3. **You moved it by hand → back off for an hour.** A daemon that fights its
   owner over a button gets switched off, so it yields instead.
4. **Otherwise, hysteresis on PM2.5**, in two speed bands:

   | PM2.5 | What happens |
   |---|---|
   | ≤ 6 µg/m³ sustained 20 min | wind down (after a verification idle, below) |
   | 6 – 12 | dead zone, nothing changes |
   | 12 – 25 | **on, low speed** (L3) |
   | 25 – 50 | **on, high speed**, L8 ramping to maximum |
   | ≥ 50 | flat out |

   Thresholds are anchored to the *annual* guidelines — WHO 2021's 5 µg/m³ and
   the EPA's 9.0 — not the 24-hour ones, because this is air that gets breathed
   continuously. The 6–12 dead zone is what stops the units cycling around a
   single number.

   At night each unit does its own thing: the bedroom unit drops to the
   purifier's Silent mode, the other room's unit switches off entirely. A street AQI of 150+
   triggers a pre-emptive boost before the indoor sensors notice anything.

### The verification idle

A purifier's built-in sensor sits inside the machine and measures air it has
just cleaned, so a running unit reports a clean room well before the room is
clean. Rather than believe it, the policy idles the unit for three minutes and
re-reads before switching anything off. If the number holds, the room really is
clean; if it climbs, the unit goes back to work.

The check is skipped whenever the reading came from somewhere unbiased — an
external monitor, or a different unit — because only a machine's own sensor has
this problem.

## Inputs

| Source | Role |
|---|---|
| Purifiers' own PM2.5 sensors (LAN) | default input; worst *trusted* reading wins, verified by an idle before any shutdown |
| iPhone on the LAN, matched by MAC | presence, debounced to 15 minutes |
| several aqicn/WAQI stations nearby, combined by median | outdoor early warning |
| An independent monitor (optional) | a Xiaomi air monitor on the LAN, or ESP32 + PMS5003; overrides the built-ins — see [docs/WIRING.md](docs/WIRING.md) |

Everything in the control path is LAN-only. No Xiaomi cloud round-trip, no
Home Assistant, no MQTT broker: when the internet drops, only the outdoor
early-warning goes away and the rest keeps running.

## Hardware

| Model | Unit |
|---|---|
| `zhimi.airpurifier.v7` | Mi Air Purifier Pro, legacy MiIO, favorite levels 0–16 |
| `zhimi.airp.vb4` | Smart Air Purifier 4 Pro, MIoT, favorite levels 0–14 |

Two protocol generations; `breathe/purifier.py` papers over the difference.

## Outdoor: six stations, not one

The nearest station may be only a kilometre or two away, which sounds close
until you look at its neighbours: on an ordinary October evening six stations
within a few kilometres of each other spanned **69–87 AQI**, and the nearest one
was not in the middle of that. So the feed is a **median** across all of them — a median ignores one station going badly wrong
where a mean would average it in. Stations with no PM2.5, a stale observation
or a failed request are dropped and named, and the spread is always shown, so
disagreement stays visible instead of being smoothed away.

## Ventilation advice

When the street is cleaner than the flat, opening a window beats filtering —
it also clears CO2 and humidity, which nothing here touches. That goes to
Telegram through a private bot you already have (credentials in the
environment or `~/.config/breathe/telegram.json`, see `breathe/notify.py`), on
a deliberately asymmetric rule:

- **Verdict changes** → one message, once the new verdict has held 30 minutes.
- **Still bad** → repeated every 6 hours. Shut windows are a standing condition
  worth being reminded of.
- **Still good** → never repeated. You open the window once; being told again
  every six hours is how a channel gets muted.
- **22:00–08:00** → nothing is sent *or recorded*, so a change at 03:00 is
  still announced once at 08:00.

## Why it did that

Every tick records a decision for every unit, whether or not anything moved —
because the question this system actually gets asked is "why is it *still*
running?", and a log of the moments it acted cannot answer that. `status` shows
the live reason and any countdown; `report` aggregates them; `timeline` walks
them.

The off-delay timer is recovered from that history on startup, so restarting
the daemon no longer hands the purifiers a fresh 20 minutes.

## Setup

```sh
uv venv --python 3.12 --managed-python && uv pip install -e .

breathe discover                              # find the purifiers
breathe init --phone-mac <iphone wifi mac> --phone-ip <its lan ip>   # write ~/.config/breathe/config.toml
breathe tokens                                # fetch device tokens from Xiaomi, once
$EDITOR ~/.config/breathe/config.toml         # paste tokens, name the units, add stations
breathe once --dry-run                        # decide, change nothing
scripts/install.sh                            # launchd agent
```

`breathe tokens` is the only step that touches the Xiaomi cloud. It asks for
your account password, uses it to read the per-device AES keys, and keeps
nothing but the keys. After that the daemon never contacts Xiaomi again.

To find the phone's MAC: Settings → Wi-Fi → ⓘ next to the network →
*Wi-Fi Address*. Leave **Private Wi-Fi Address** on but set to *Fixed* — it is
stable per network, and pinning the MAC is what lets presence survive a DHCP
reshuffle.

## Commands

| | |
|---|---|
| `breathe status` | last known state, why each unit is doing it, 24h summary |
| `breathe report --hours 24` | how a period actually went: runtime, PM distribution, and what it spent its time waiting for |
| `breathe timeline --changes-only` | tick by tick, with the reason attached to each |
| `breathe windows [--send]` | is it worth opening up right now |
| `breathe once [--dry-run]` | a single tick, printed |
| `breathe run` | the loop, in the foreground |
| `breathe log -n 50` | what it actually changed, and why |
| `breathe discover` | Xiaomi devices on this LAN |

## Layout

```
breathe/policy.py     the decision engine — pure, and where the behaviour lives
breathe/purifier.py   one wrapper over MiIO and MIoT
breathe/presence.py   ARP-based, debounced home/away
breathe/outdoor.py    aqicn/WAQI client
breathe/sensor.py     optional ESP32 + PMS5003
breathe/daemon.py     the loop; nothing in it is allowed to be fatal
tests/test_policy.py  28 cases over the decision table
esphome/pms-tap.yaml  firmware for the external sensor
docs/WIRING.md        parts, prices, pinout, and where NOT to put a sensor
docs/DEPLOY.md        getting it onto the always-on Mac
```

State lives in `~/.local/state/breathe/`: a sqlite history and a `status.json`
written atomically for anything that wants to read it (a SwiftBar plugin, a
dashboard).

## Outdoor stations

`[outdoor].stations` takes WAQI station uids, nearest first. Find them with the
WAQI API's map-bounds search around your home (a free token from
[aqicn.org/data-platform/token](https://aqicn.org/data-platform/token/)):

```sh
curl "https://api.waqi.info/v2/map/bounds?latlng=<lat1>,<lng1>,<lat2>,<lng2>&token=<token>"
```

The numeric id in an `aqicn.org/station/@NNNNN/` page URL is a map-marker id
and is not always a feed id; the `uid` from the search is what the feed takes.

## Data and licence

Outdoor readings come from the
[World Air Quality Index Project](https://aqicn.org/) and the monitoring
agencies behind each station. breathe fetches them live for its own decisions;
it ships no WAQI data and is not meant for redistributing it. See the
[WAQI API terms](https://aqicn.org/api/).

breathe is free software under the GNU General Public License v3 or later (see
[LICENSE](LICENSE)). It uses [python-miio](https://github.com/rytilahti/python-miio),
which is GPL-3.0.
