# Putting the PM2.5 detector on the network

## A common detector

The cheap acrylic "Air Quality Detector" sold on AliExpress is built around
three parts:

| Part | What it is |
|---|---|
| **Plantower PMS5003** | laser particle counter — PM1.0 / PM2.5 / PM10 |
| **ASAIR AM2320B** | temperature + relative humidity |
| board marked `TFT-V2.01-2` | the MCU and colour display |

The micro-USB on the side is power only. Nothing in the kit talks to a network,
which is why it needs an addition rather than a setting change.

## Read this before you buy anything

The Plantower manual, under *Installation Attentions*, says:

> The sensor should not be installed in the air flow way of the air cleaner or
> should be shielded by some structure.
> The sensor should be installed at least 20cm higher than the ground.

A detector sitting **directly on top of a running air purifier**, in its
exhaust, is measuring the air the purifier has
just finished cleaning, not the air in the room — it will read low, and it will
read lowest exactly when the purifier is working hardest. That is a measurement
problem no amount of software fixes, and it is worth correcting whatever else
you decide: move the box to a shelf away from both purifiers, roughly at
head height, out of direct draughts.

This also affects the automation. The purifiers' own built-in sensors have the
same bias for the same reason, which is why `breathe` takes the *worst* reading
in the flat rather than the average, and why an independent sensor placed well
outranks both.

## The PMS5003 interface

Authoritative pinout, from the Plantower PMS5003 data manual v2.3:

| Pin | Signal | Notes |
|---|---|---|
| 1 | VCC | 5 V — the fan needs it |
| 2 | GND | |
| 3 | SET | 3.3 V TTL. High or floating = running, low = sleep |
| 4 | RX | 3.3 V TTL, into the sensor |
| **5** | **TX** | **3.3 V TTL, out of the sensor — this is the one we want** |
| 6 | RESET | 3.3 V TTL, active low |
| 7, 8 | NC | leave unconnected |

Two things follow:

- **No level shifter is needed.** Supply is 5 V but the data pins are 3.3 V TTL,
  which is exactly what an ESP32 wants. Connect TX straight to a GPIO.
- **Listening is passive and safe.** In active mode (the default on power-up)
  the sensor transmits a 32-byte frame every 0.2–2.3 s whether anyone is
  listening or not. Frames begin `0x42 0x4D`, 9600 baud, 8N1. A second
  microcontroller whose RX sits on that line is a high-impedance load; it cannot
  disturb the detector's own MCU as long as you **never connect anything to the
  sensor's RX or SET pins**, which is why `esphome/pms-tap.yaml` deliberately
  defines no `tx_pin`.

## Two ways to do it

### Option A — a sensor of its own (recommended, ~€20)

| Part | ~Price |
|---|---|
| ESP32 DevKit (ESP-WROOM-32) | €5 |
| PMS5003 with its 8-pin cable | €13 |
| Female–female jumper wires | €2 |

Nothing is opened, nothing is soldered, nothing can break the detector you
already use. You also get to **place it properly** — away from the purifiers,
which per the note above is the single biggest accuracy win available. Keep the
acrylic box as the at-a-glance display and the independent cross-check.

### Option B — tap the detector you own (~€6)

| Part | ~Price |
|---|---|
| ESP32 DevKit | €5 |
| Spare JST-SH 1.25 mm 8-pin cable, or thin wire | €2 |

Cheaper, but be clear about what it involves: inside the box, the PMS5003's
cable lands on a **1.25 mm pitch connector** on the kit's PCB. There is no
convenient 2.54 mm header carrying the UART, so you are either soldering two
fine wires to that connector's TX and GND pins, or splicing into the cable. It
is reversible, but it is fine-pitch work under magnification, and the detector
stays wherever its sensor is — still in the purifier's exhaust unless you move
the whole box.

**Identify TX empirically, don't count pins on a cable.** Vendors re-order the
wires. With a €3 USB-TTL adapter, or the ESP32 itself, put a candidate wire on
RX at 9600 baud and watch for bytes beginning `0x42 0x4D`. The right wire
produces a frame every second or two; a wrong one produces silence or garbage.
Ground must be common between the two boards for any of it to work.

## Wiring (identical for both options)

| PMS5003 | ESP32 | |
|---|---|---|
| TX (pin 5) | GPIO16 | the data line |
| GND (pin 2) | GND | **required** — a shared reference, not optional |
| VCC (pin 1) | 5V / VIN | **option A only**; on a tap the detector already powers it |

Leave RX, SET and RESET alone. On a tap, driving them would fight the kit's MCU.

## Flashing

```sh
cd esphome
cp secrets.yaml.example secrets.yaml && $EDITOR secrets.yaml
uvx esphome run pms-tap.yaml          # USB for the first flash, OTA after
```

Then confirm it is serving readings:

```sh
curl http://pms-tap.local/sensor/pm2_5
# {"id":"sensor-pm2_5","value":9.0,"state":"9 µg/m³"}
```

Give the ESP32 a DHCP reservation on the router so the address stops moving,
then point `breathe` at it:

```toml
[sensor]
url = "http://pms-tap.local/sensor/pm2_5"
```

`breathe once` will start showing `external` as the reading source. From then on
the external sensor drives the decision and the purifiers' own sensors become a
fallback for when it is unreachable.

Allow 30 seconds after power-up before trusting the first numbers — the fan has
to come up to speed before the optical path reads true.
