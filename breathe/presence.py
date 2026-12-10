"""Is anyone home?

The signal is the iPhone's presence on the home LAN. iOS sleeps its Wi-Fi
radio aggressively and will ignore ICMP for minutes at a time, but the Wi-Fi
chip keeps answering ARP while the phone is asleep -- so we nudge the address
to force address resolution and then read the kernel's ARP cache, rather than
trusting a ping reply.

Matching is by MAC, not IP: iOS uses a private (locally-administered) address
that is stable per-SSID, which survives a DHCP reshuffle that an IP would not.

Absence is debounced hard. A missed probe means nothing; only a sustained
silence of `away_after_minutes` counts as having left.
"""

from __future__ import annotations

import re
import socket
import subprocess
import time
from dataclasses import dataclass

from .config import PresenceConfig

_ARP_LINE = re.compile(r"\((?P<ip>[\d.]+)\) at (?P<mac>[0-9a-f:]+)", re.IGNORECASE)


def normalize_mac(mac: str) -> str:
    """macOS prints `4:cf:8c:...`; everyone else prints `04:cf:8c:...`."""
    parts = [p for p in mac.lower().replace("-", ":").split(":") if p]
    return ":".join(p.zfill(2) for p in parts)


def arp_table() -> dict[str, str]:
    """mac -> ip, skipping incomplete entries."""
    try:
        out = subprocess.run(
            ["arp", "-an"], capture_output=True, text=True, timeout=10
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    table: dict[str, str] = {}
    for line in out.splitlines():
        if "incomplete" in line:
            continue
        m = _ARP_LINE.search(line)
        if m:
            table[normalize_mac(m.group("mac"))] = m.group("ip")
    return table


def nudge(ip: str) -> None:
    """Provoke ARP resolution without needing root.

    Any outbound datagram makes the kernel resolve the destination's MAC; the
    phone never has to answer at the IP layer for the entry to be filled in.
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.sendto(b"\x00", (ip, 9))  # discard port
        s.close()
    except OSError:
        pass


def sweep(prefix: str) -> None:
    """Nudge a whole /24 -- used when the phone is not at its usual address."""
    for i in range(1, 255):
        nudge(f"{prefix}.{i}")


@dataclass
class Presence:
    """Debounced home/away, driven by repeated probes."""

    config: PresenceConfig
    last_seen: float | None = None
    last_sweep: float = 0.0
    last_ip: str = ""

    def __post_init__(self) -> None:
        self.last_ip = self.config.ip
        self._mac = normalize_mac(self.config.mac) if self.config.mac else ""

    def probe(self, now: float | None = None) -> bool:
        """One probe round. Returns whether the phone was seen *this* round."""
        now = now if now is not None else time.time()

        nudge(self.last_ip or self.config.ip)
        time.sleep(0.35)
        table = arp_table()
        ip = self._find(table)

        # Not at the address we expected: it may have been handed a new lease.
        if ip is None and self._mac:
            due = now - self.last_sweep > self.config.sweep_every_minutes * 60
            if due:
                self.last_sweep = now
                prefix = self.config.ip.rsplit(".", 1)[0]
                sweep(prefix)
                time.sleep(1.0)
                ip = self._find(arp_table())

        if ip is not None:
            self.last_seen = now
            self.last_ip = ip
            return True
        return False

    def _find(self, table: dict[str, str]) -> str | None:
        if self._mac:
            return table.get(self._mac)
        # No MAC pinned: fall back to "something answers at that IP".
        return self.config.ip if self.config.ip in table.values() else None

    def is_home(self, now: float | None = None) -> bool:
        now = now if now is not None else time.time()
        if self.last_seen is None:
            return False
        return (now - self.last_seen) < self.config.away_after_minutes * 60

    def seconds_since_seen(self, now: float | None = None) -> float | None:
        if self.last_seen is None:
            return None
        return (now if now is not None else time.time()) - self.last_seen
