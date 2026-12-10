"""Persistence: a sqlite history, plus a status file for a menu-bar widget.

The history exists so that a winter's worth of readings can answer questions
the purifiers themselves cannot -- how often the flat actually goes over the
threshold, whether the bedroom unit tracks the living-room one, how indoor PM
follows the street on an inversion day.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path

from .config import STATE_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    ts          INTEGER NOT NULL,
    unit        TEXT    NOT NULL,
    home        INTEGER NOT NULL,
    reachable   INTEGER NOT NULL,
    power       INTEGER,
    mode        TEXT,
    level       INTEGER,
    pm25        REAL,
    temperature REAL,
    humidity    REAL,
    filter_life INTEGER,
    outdoor_aqi INTEGER
);
CREATE INDEX IF NOT EXISTS readings_ts ON readings (ts);

-- Every tick, for every unit, whether or not anything changed. The actions
-- table only records the moments something moved, which cannot answer the
-- question actually asked of this system: "why is it STILL running?"
CREATE TABLE IF NOT EXISTS decisions (
    ts          INTEGER NOT NULL,
    unit        TEXT    NOT NULL,
    home        INTEGER NOT NULL,
    pm          REAL,
    source      TEXT,
    outdoor_aqi INTEGER,
    power       INTEGER,
    mode        TEXT,
    level       INTEGER,
    command     TEXT,
    explain     TEXT
);
CREATE INDEX IF NOT EXISTS decisions_ts ON decisions (ts);

CREATE TABLE IF NOT EXISTS advice (
    ts      INTEGER NOT NULL,
    verdict TEXT    NOT NULL,
    reason  TEXT    NOT NULL,
    sent    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS advice_ts ON advice (ts);

CREATE TABLE IF NOT EXISTS actions (
    ts      INTEGER NOT NULL,
    unit    TEXT    NOT NULL,
    command TEXT    NOT NULL,
    changes TEXT    NOT NULL,
    reason  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS actions_ts ON actions (ts);
"""


class Store:
    def __init__(self, directory: Path | None = None):
        self.dir = directory or STATE_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.dir / "breathe.db"
        self.status_path = self.dir / "status.json"
        self.conn = sqlite3.connect(self.db_path)
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def record_reading(self, state, home: bool, outdoor_aqi: int | None) -> None:
        self.conn.execute(
            "INSERT INTO readings VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                int(time.time()), state.name, int(home), int(state.reachable),
                int(state.power), state.mode, state.level, state.aqi,
                state.temperature, state.humidity, state.filter_life, outdoor_aqi,
            ),
        )
        self.conn.commit()

    def record_decision(self, unit: str, home: bool, memory, state,
                        outdoor_aqi: int | None, command) -> None:
        self.conn.execute(
            "INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (int(time.time()), unit, int(home), memory.pm_seen, memory.source,
             outdoor_aqi, int(state.power), state.mode, state.level,
             command.describe() if command is not None else None,
             memory.explain),
        )
        self.conn.commit()

    def last_advice(self) -> tuple[str, int] | None:
        row = self.conn.execute(
            "SELECT verdict, ts FROM advice ORDER BY ts DESC LIMIT 1").fetchone()
        return (row[0], row[1]) if row else None

    def record_advice(self, verdict: str, reason: str, sent: bool) -> None:
        self.conn.execute("INSERT INTO advice VALUES (?,?,?,?)",
                          (int(time.time()), verdict, reason, int(sent)))
        self.conn.commit()

    def record_action(self, unit: str, command: str, changes: list[str], reason: str) -> None:
        self.conn.execute(
            "INSERT INTO actions VALUES (?,?,?,?,?)",
            (int(time.time()), unit, command, "; ".join(changes), reason),
        )
        self.conn.commit()

    def write_status(self, payload: dict) -> None:
        """Atomic, so a reader never catches a half-written file."""
        tmp = self.status_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, default=str))
        tmp.replace(self.status_path)

    def recent_actions(self, limit: int = 20) -> list[tuple]:
        return self.conn.execute(
            "SELECT ts, unit, command, changes, reason FROM actions "
            "ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()

    def stats(self, since_hours: int = 24) -> dict:
        cutoff = int(time.time()) - since_hours * 3600
        row = self.conn.execute(
            "SELECT COUNT(*), AVG(pm25), MAX(pm25), "
            "       SUM(CASE WHEN power THEN 1 ELSE 0 END) "
            "FROM readings WHERE ts >= ? AND reachable = 1", (cutoff,)
        ).fetchone()
        return {"samples": row[0], "pm25_avg": row[1], "pm25_max": row[2],
                "samples_powered": row[3]}

    def clean_since(self, unit: str, threshold: float,
                    max_lookback_hours: int = 6) -> float | None:
        """When did this unit's reading last *start* being below threshold?

        The off-delay timer lives in memory, so without this every restart of
        the daemon hands the purifiers a fresh 20 minutes -- and during a day
        of edits that is most of the day. Recovered from history instead: walk
        back through the readings and find where the current clean run began.
        """
        # `readings` is the authoritative series: it has been written since the
        # first tick, whereas `decisions` only exists from the day it was added.
        # Reading the newer table made a restart look like the air had just
        # become clean, which is the exact bug this method exists to prevent.
        cutoff = int(time.time()) - max_lookback_hours * 3600
        rows = self.conn.execute(
            "SELECT ts, pm25 FROM readings WHERE ts >= ? AND unit = ? "
            "AND pm25 IS NOT NULL AND reachable = 1 ORDER BY ts DESC",
            (cutoff, unit)).fetchall()
        started = None
        for ts, pm in rows:          # newest first
            if pm > threshold:
                break
            started = ts
        return float(started) if started is not None else None

    def report(self, hours: int = 24) -> dict:
        """Everything needed to judge how the last N hours actually went."""
        cutoff = int(time.time()) - hours * 3600
        q = self.conn.execute
        out: dict = {"hours": hours, "units": {}}

        out["ticks"] = q("SELECT COUNT(DISTINCT ts) FROM decisions WHERE ts >= ?",
                         (cutoff,)).fetchone()[0]
        row = q("SELECT MIN(ts), MAX(ts) FROM decisions WHERE ts >= ?",
                (cutoff,)).fetchone()
        out["first"], out["last"] = row[0], row[1]
        out["home_share"] = q(
            "SELECT AVG(home) FROM decisions WHERE ts >= ?", (cutoff,)).fetchone()[0]

        for (unit,) in q("SELECT DISTINCT unit FROM decisions WHERE ts >= ?",
                         (cutoff,)).fetchall():
            r = q("SELECT COUNT(*), AVG(pm), MAX(pm), MIN(pm), "
                  "       SUM(CASE WHEN power THEN 1 ELSE 0 END), "
                  "       SUM(CASE WHEN pm >= 12 THEN 1 ELSE 0 END), "
                  "       SUM(CASE WHEN pm >= 25 THEN 1 ELSE 0 END) "
                  "FROM decisions WHERE ts >= ? AND unit = ?",
                  (cutoff, unit)).fetchone()
            n = r[0] or 1
            levels = q("SELECT level, COUNT(*) FROM decisions "
                       "WHERE ts >= ? AND unit = ? AND power = 1 "
                       "GROUP BY level ORDER BY 2 DESC", (cutoff, unit)).fetchall()
            whys = q("SELECT explain, COUNT(*) FROM decisions "
                     "WHERE ts >= ? AND unit = ? AND command IS NULL "
                     "GROUP BY explain ORDER BY 2 DESC LIMIT 6",
                     (cutoff, unit)).fetchall()
            acts = q("SELECT COUNT(*) FROM actions WHERE ts >= ? AND unit = ?",
                     (cutoff, unit)).fetchone()[0]
            unreachable = q("SELECT COUNT(*) FROM readings "
                            "WHERE ts >= ? AND unit = ? AND reachable = 0",
                            (cutoff, unit)).fetchone()[0]
            out["units"][unit] = {
                "samples": r[0], "pm_avg": r[1], "pm_max": r[2], "pm_min": r[3],
                "run_share": (r[4] or 0) / n,
                "above_12": (r[5] or 0) / n, "above_25": (r[6] or 0) / n,
                "levels": levels, "holds": whys, "actions": acts,
                "unreachable": unreachable,
            }

        out["advice"] = q("SELECT ts, verdict, reason, sent FROM advice "
                          "WHERE ts >= ? ORDER BY ts DESC LIMIT 10",
                          (cutoff,)).fetchall()
        out["outdoor"] = q("SELECT AVG(outdoor_aqi), MAX(outdoor_aqi) "
                           "FROM decisions WHERE ts >= ? AND outdoor_aqi IS NOT NULL",
                           (cutoff,)).fetchone()
        return out

    def timeline(self, hours: int = 6, unit: str | None = None) -> list[tuple]:
        cutoff = int(time.time()) - hours * 3600
        sql = ("SELECT ts, unit, pm, power, mode, level, command, explain "
               "FROM decisions WHERE ts >= ?")
        args: list = [cutoff]
        if unit:
            sql += " AND unit = ?"
            args.append(unit)
        return self.conn.execute(sql + " ORDER BY ts", args).fetchall()

    def close(self) -> None:
        self.conn.close()
