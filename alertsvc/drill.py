"""Three-site probe drill.

The drill is a self-contained "what if single-site jitter happens?" exercise
that shares **no state** with the live alerting pipeline:

* drill readings are stored in ``drill_readings`` and never in ``samples``;
* the live rule/runtime state/``alert_events`` are never touched, so formal
  alerting keeps running normally for the whole exercise;
* the threshold and the required consecutive count are snapshotted once when
  the drill starts and stay fixed until it ends.

Timing is driven by a virtual *drill clock* (integer seconds) persisted on the
``drills`` row.  Opening a round stamps the current clock; a reading is only
accepted within ``ROUND_WINDOW_S`` seconds of that stamp and only the first
reading per site per round counts.  Advancing the clock expires overdue rounds.

Round lifecycle::

    open  --(two sites agree, or window elapses)-->  decided
    decided --(prefix application in round order)--> applied

A decided round whose preceding rounds are not applied yet waits; rounds are
applied strictly by ``round_no`` and each round is applied at most once, so it
produces at most one drill alert/recovery event.

Verdict semantics (majority of the three sites):

* two or more sites breach  -> ``breach``;
* two or more sites are ok  -> ``ok``;
* the 10s window elapses without a majority -> ``insufficient``.

Application semantics on the snapshotted rule:

* ``breach``      : streak +1; emits one drill alert when the streak reaches
  the required consecutive count and the drill is not already alerting;
* ``ok``          : streak resets to zero; if the drill is alerting it emits
  one drill recovery (an existing alert only recovers on an ``ok`` round);
* ``insufficient``: streak resets to zero but the alert flag is untouched.

Every mutation runs in one ``BEGIN IMMEDIATE`` transaction; any failure rolls
the whole operation back, so a failed save never leaves partial effects.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from .engine import is_breach

ROUND_WINDOW_S = 10
MAX_PENDING_ROUNDS = 2
MAX_CLOCK_STEP_S = 3600

DRILL_SITES: tuple[tuple[str, str], ...] = (
    ("beijing", "北京"),
    ("shanghai", "上海"),
    ("guangzhou", "广州"),
)
SITE_IDS = tuple(site for site, _label in DRILL_SITES)
SITE_LABELS = dict(DRILL_SITES)


class DrillError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


class DrillConflict(DrillError):
    def __init__(self, message: str):
        super().__init__(message, 409)


class DrillNotFound(DrillError):
    def __init__(self, message: str = "no running drill"):
        super().__init__(message, 404)


def _transaction(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _running_drill(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM drills WHERE status = 'running' ORDER BY id DESC LIMIT 1"
    ).fetchone()


def _require_running(conn: sqlite3.Connection, drill_id: int | None = None) -> sqlite3.Row:
    if drill_id is not None:
        row = conn.execute("SELECT * FROM drills WHERE id = ?", (drill_id,)).fetchone()
        if row is None:
            raise DrillNotFound(f"drill {drill_id} not found")
        if row["status"] != "running":
            raise DrillConflict(f"drill {drill_id} is {row['status']}, not running")
        return row
    row = _running_drill(conn)
    if row is None:
        raise DrillNotFound()
    return row


# ---------------------------------------------------------------------------
# Drill lifecycle
# ---------------------------------------------------------------------------


def start_drill(
    conn: sqlite3.Connection,
    *,
    threshold_ms: float,
    consecutive: int,
    now: float | None = None,
) -> dict[str, Any]:
    """Start a drill, snapshotting the given rule.  A previously running drill
    (if any) is ended first so that only one drill is active at a time."""
    now = time.time() if now is None else now
    threshold_ms = float(threshold_ms)
    consecutive = int(consecutive)

    _transaction(conn)
    try:
        existing = _running_drill(conn)
        if existing is not None:
            conn.execute(
                "UPDATE drills SET status = 'ended', ended_at = ? WHERE id = ?",
                (now, existing["id"]),
            )
        cur = conn.execute(
            "INSERT INTO drills"
            " (threshold_ms, consecutive, status, clock_s, consec_breaches,"
            "  in_alert, created_at, ended_at)"
            " VALUES (?, ?, 'running', 0, 0, 0, ?, NULL)",
            (threshold_ms, consecutive, now),
        )
        drill_id = int(cur.lastrowid)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return get_drill(conn, drill_id)


def end_drill(conn: sqlite3.Connection, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    _transaction(conn)
    try:
        drill = _require_running(conn)
        conn.execute(
            "UPDATE drills SET status = 'ended', ended_at = ? WHERE id = ?",
            (now, drill["id"]),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return get_drill(conn, drill["id"])


def open_round(
    conn: sqlite3.Connection, now: float | None = None
) -> dict[str, Any]:
    """Open a new round.  At most ``MAX_PENDING_ROUNDS`` rounds may be waiting
    for a verdict or for application at any moment."""
    now = time.time() if now is None else now
    _transaction(conn)
    try:
        drill = _require_running(conn)
        pending = conn.execute(
            "SELECT COUNT(*) AS n FROM drill_rounds"
            " WHERE drill_id = ? AND status IN ('open', 'decided')",
            (drill["id"],),
        ).fetchone()["n"]
        if int(pending) >= MAX_PENDING_ROUNDS:
            raise DrillConflict(
                f"at most {MAX_PENDING_ROUNDS} pending (undecided/unapplied) rounds are allowed"
            )
        next_no = conn.execute(
            "SELECT COALESCE(MAX(round_no), 0) + 1 AS n FROM drill_rounds WHERE drill_id = ?",
            (drill["id"],),
        ).fetchone()["n"]
        conn.execute(
            "INSERT INTO drill_rounds (drill_id, round_no, opened_at_s, status)"
            " VALUES (?, ?, ?, 'open')",
            (drill["id"], int(next_no), int(drill["clock_s"])),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return get_drill(conn, drill["id"])


def add_reading(
    conn: sqlite3.Connection,
    round_no: int,
    site: str,
    duration_ms: float,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Record the first reading of ``site`` in a round.

    Rejected when the drill/round is not open, the 10s window has elapsed, or
    the site already reported in this round.  When the reading gives two sites
    the same verdict the round is decided immediately and any applyable prefix
    of rounds is applied in the same transaction.
    """
    now = time.time() if now is None else now
    if site not in SITE_IDS:
        raise DrillError(f"site must be one of {', '.join(SITE_IDS)}")
    duration_ms = float(duration_ms)

    _transaction(conn)
    try:
        drill = _require_running(conn)
        round_row = conn.execute(
            "SELECT * FROM drill_rounds WHERE drill_id = ? AND round_no = ?",
            (drill["id"], int(round_no)),
        ).fetchone()
        if round_row is None:
            raise DrillNotFound(f"round {round_no} not found in this drill")
        if round_row["status"] != "open":
            raise DrillConflict(
                f"round {round_no} is {round_row['status']} and no longer accepts readings"
            )

        elapsed = int(drill["clock_s"]) - int(round_row["opened_at_s"])
        if elapsed > ROUND_WINDOW_S:
            raise DrillConflict(
                f"round {round_no} already passed its {ROUND_WINDOW_S}s window;"
                " advance the drill clock to settle it"
            )

        duplicate = conn.execute(
            "SELECT 1 FROM drill_readings WHERE round_id = ? AND site = ?",
            (round_row["id"], site),
        ).fetchone()
        if duplicate is not None:
            raise DrillConflict(
                f"{SITE_LABELS[site]} already reported in round {round_no};"
                " only the first reading within 10s counts"
            )

        breached = 1 if is_breach(duration_ms, float(drill["threshold_ms"])) else 0
        conn.execute(
            "INSERT INTO drill_readings"
            " (round_id, drill_id, round_no, site, duration_ms, at_clock_s, breached, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                round_row["id"],
                drill["id"],
                int(round_no),
                site,
                duration_ms,
                int(drill["clock_s"]),
                breached,
                now,
            ),
        )

        verdict = _compute_verdict(conn, round_row["id"])
        applied_events: list[dict[str, Any]] = []
        if verdict is not None:
            _decide_round(conn, round_row["id"], verdict, int(drill["clock_s"]))
            applied_events = _apply_prefix(conn, drill, now)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"applied_events": applied_events, "drill": get_drill(conn, drill["id"])}


def advance_clock(
    conn: sqlite3.Connection, seconds: int, *, now: float | None = None
) -> dict[str, Any]:
    """Move the virtual clock forward by ``seconds`` and settle every open
    round whose 10s window has elapsed (verdict or ``insufficient``)."""
    now = time.time() if now is None else now
    if not isinstance(seconds, int) or seconds <= 0:
        raise DrillError("seconds must be a positive integer")
    if seconds > MAX_CLOCK_STEP_S:
        raise DrillError(f"a single clock step may not exceed {MAX_CLOCK_STEP_S}s")

    _transaction(conn)
    try:
        drill = _require_running(conn)
        new_clock = int(drill["clock_s"]) + seconds
        conn.execute(
            "UPDATE drills SET clock_s = ? WHERE id = ?", (new_clock, drill["id"])
        )
        overdue = conn.execute(
            "SELECT * FROM drill_rounds"
            " WHERE drill_id = ? AND status = 'open' AND ? - opened_at_s >= ?"
            " ORDER BY round_no ASC",
            (drill["id"], new_clock, ROUND_WINDOW_S),
        ).fetchall()
        for round_row in overdue:
            verdict = _compute_verdict(conn, round_row["id"]) or "insufficient"
            _decide_round(conn, round_row["id"], verdict, new_clock)
        applied_events = _apply_prefix(
            conn, _require_running(conn, drill["id"]), now
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {
        "clock_s": new_clock,
        "expired_rounds": [int(r["round_no"]) for r in overdue],
        "applied_events": applied_events,
        "drill": get_drill(conn, drill["id"]),
    }


# ---------------------------------------------------------------------------
# Verdict + ordered application
# ---------------------------------------------------------------------------


def _compute_verdict(conn: sqlite3.Connection, round_id: int) -> str | None:
    rows = conn.execute(
        "SELECT breached FROM drill_readings WHERE round_id = ?", (round_id,)
    ).fetchall()
    breaches = sum(1 for r in rows if r["breached"])
    oks = len(rows) - breaches
    if breaches >= 2:
        return "breach"
    if oks >= 2:
        return "ok"
    return None


def _decide_round(
    conn: sqlite3.Connection, round_id: int, verdict: str, at_clock_s: int
) -> None:
    conn.execute(
        "UPDATE drill_rounds SET status = 'decided', verdict = ?, decided_at_s = ?"
        " WHERE id = ?",
        (verdict, at_clock_s, round_id),
    )


def _apply_prefix(
    conn: sqlite3.Connection, drill: sqlite3.Row, now: float
) -> list[dict[str, Any]]:
    """Apply decided rounds in ``round_no`` order behind an open round.

    Stops at the first still-open round: a later round that was decided first
    (out-of-order decision) must wait until the earlier round is settled.
    Each round is applied exactly once and emits at most one event.
    """
    rounds = conn.execute(
        "SELECT * FROM drill_rounds WHERE drill_id = ? ORDER BY round_no ASC",
        (drill["id"],),
    ).fetchall()

    consec = int(drill["consec_breaches"])
    in_alert = bool(drill["in_alert"])
    events: list[dict[str, Any]] = []

    for round_row in rounds:
        if round_row["status"] == "open":
            break
        if round_row["status"] == "applied":
            continue

        verdict = round_row["verdict"]
        event_kind: str | None = None
        if verdict == "breach":
            consec += 1
            if not in_alert and consec >= int(drill["consecutive"]):
                in_alert = True
                event_kind = "alert"
        elif verdict == "ok":
            if in_alert:
                in_alert = False
                event_kind = "recovery"
            consec = 0
        else:  # insufficient: interrupts the streak but never clears an alert
            consec = 0

        conn.execute(
            "UPDATE drill_rounds SET status = 'applied', applied_at_s = ? WHERE id = ?",
            (int(drill["clock_s"]), round_row["id"]),
        )
        if event_kind is not None:
            cur = conn.execute(
                "INSERT INTO drill_events"
                " (drill_id, round_no, kind, at_clock_s, threshold_ms, consecutive, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    drill["id"],
                    int(round_row["round_no"]),
                    event_kind,
                    int(drill["clock_s"]),
                    float(drill["threshold_ms"]),
                    consec,
                    now,
                ),
            )
            events.append(
                {
                    "id": int(cur.lastrowid),
                    "round_no": int(round_row["round_no"]),
                    "kind": event_kind,
                    "at_clock_s": int(drill["clock_s"]),
                    "threshold_ms": float(drill["threshold_ms"]),
                    "consecutive": consec,
                }
            )

    conn.execute(
        "UPDATE drills SET consec_breaches = ?, in_alert = ? WHERE id = ?",
        (consec, 1 if in_alert else 0, drill["id"]),
    )
    return events


# ---------------------------------------------------------------------------
# Read model
# ---------------------------------------------------------------------------


def get_drill(conn: sqlite3.Connection, drill_id: int | None = None) -> dict[str, Any] | None:
    if drill_id is None:
        drill = _running_drill(conn)
    else:
        drill = conn.execute(
            "SELECT * FROM drills WHERE id = ?", (drill_id,)
        ).fetchone()
    if drill is None:
        return None

    rounds = conn.execute(
        "SELECT * FROM drill_rounds WHERE drill_id = ? ORDER BY round_no ASC",
        (drill["id"],),
    ).fetchall()
    events = conn.execute(
        "SELECT * FROM drill_events WHERE drill_id = ? ORDER BY id ASC",
        (drill["id"],),
    ).fetchall()

    round_payloads = []
    for round_row in rounds:
        readings = conn.execute(
            "SELECT * FROM drill_readings WHERE round_id = ? ORDER BY id ASC",
            (round_row["id"],),
        ).fetchall()
        reported = {r["site"] for r in readings}
        round_payloads.append(
            {
                "round_no": int(round_row["round_no"]),
                "opened_at_s": int(round_row["opened_at_s"]),
                "expires_at_s": int(round_row["opened_at_s"]) + ROUND_WINDOW_S,
                "status": round_row["status"],
                "verdict": round_row["verdict"],
                "decided_at_s": round_row["decided_at_s"],
                "applied_at_s": round_row["applied_at_s"],
                "breaches": sum(1 for r in readings if r["breached"]),
                "oks": sum(1 for r in readings if not r["breached"]),
                "reported_sites": sorted(reported),
                "pending_sites": [s for s in SITE_IDS if s not in reported],
                "readings": [
                    {
                        "site": r["site"],
                        "site_label": SITE_LABELS[r["site"]],
                        "duration_ms": float(r["duration_ms"]),
                        "at_clock_s": int(r["at_clock_s"]),
                        "breached": bool(r["breached"]),
                    }
                    for r in readings
                ],
            }
        )

    return {
        "drill": {
            "id": int(drill["id"]),
            "status": drill["status"],
            "threshold_ms": float(drill["threshold_ms"]),
            "consecutive": int(drill["consecutive"]),
            "clock_s": int(drill["clock_s"]),
            "consec_breaches": int(drill["consec_breaches"]),
            "in_alert": bool(drill["in_alert"]),
            "created_at": drill["created_at"],
            "ended_at": drill["ended_at"],
        },
        "sites": [{"id": sid, "label": SITE_LABELS[sid]} for sid in SITE_IDS],
        "window_s": ROUND_WINDOW_S,
        "max_pending_rounds": MAX_PENDING_ROUNDS,
        "rounds": round_payloads,
        "events": [
            {
                "id": int(e["id"]),
                "round_no": int(e["round_no"]),
                "kind": e["kind"],
                "at_clock_s": int(e["at_clock_s"]),
                "threshold_ms": float(e["threshold_ms"]),
                "consecutive": int(e["consecutive"]),
                "created_at": e["created_at"],
            }
            for e in events
        ],
    }
