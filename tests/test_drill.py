"""Tests for the three-site probe drill.

Covers the requested guarantees:

* the drill snapshots the active rule at start and never touches the live
  alerting pipeline;
* per-site first reading within the 10s round window;
* majority verdict (two breach / two ok) and the insufficient-evidence expiry;
* at most two pending rounds;
* out-of-order decisions are applied in round order, once per round;
* insufficient evidence breaks the streak but never clears an open alert;
* restart (new connection) resumes the same drill;
* a failed save rolls the whole operation back.
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from alertsvc.app import create_app  # noqa: E402
from alertsvc import drill as drillmod  # noqa: E402


SITES = ["beijing", "shanghai", "guangzhou"]
OK = 120.0
BAD = 900.0  # breaches the default 500ms threshold


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {
            "DATABASE": str(tmp_path / "drill.db"),
            "RETENTION": 100_000,
            "DEFAULT_THRESHOLD_MS": 500.0,
            "DEFAULT_CONSECUTIVE": 3,
        }
    )
    application.config["INIT_DB"]()
    application.config["TESTING"] = True
    return application


@pytest.fixture()
def client(app):
    return app.test_client()


def start(client):
    res = client.post("/api/drill/start")
    assert res.status_code == 201, res.get_json()
    return res.get_json()


def get(client):
    res = client.get("/api/drill")
    assert res.status_code == 200
    return res.get_json()


def round_by_no(data, no):
    return next(r for r in data["rounds"] if r["round_no"] == no)


def reading(client, no, site, value):
    res = client.post(
        f"/api/drill/rounds/{no}/readings",
        json={"site": site, "duration_ms": value},
    )
    return res


def advance(client, seconds):
    return client.post("/api/drill/clock/advance", json={"seconds": seconds})


def drill_event_kinds(data):
    return [(e["round_no"], e["kind"]) for e in data["events"]]


# ---------------------------------------------------------------------------
# Start / snapshot / isolation
# ---------------------------------------------------------------------------


def test_start_snapshots_active_rule_and_get_returns_none(client):
    assert get(client)["drill"] is None
    body = start(client)
    d = body["drill"]
    assert d["status"] == "running"
    assert d["threshold_ms"] == 500.0
    assert d["consecutive"] == 3
    assert d["clock_s"] == 0
    assert d["consec_breaches"] == 0
    assert d["in_alert"] is False
    assert body["window_s"] == 10
    assert body["max_pending_rounds"] == 2
    assert [s["id"] for s in body["sites"]] == SITES


def test_start_again_ends_previous_drill_and_resnapshots(client):
    first = start(client)
    first_id = first["drill"]["id"]
    res = client.post("/api/drill/rounds")
    assert res.status_code == 201
    again = start(client)
    assert again["drill"]["clock_s"] == 0
    assert again["rounds"] == []  # new drill starts empty
    # The old drill is preserved but no longer running.
    from alertsvc import db

    conn = db.connect(client.application.config["DATABASE"])
    try:
        row = conn.execute("SELECT status FROM drills WHERE id = ?", (first_id,)).fetchone()
        assert row["status"] == "ended"
    finally:
        conn.close()


def test_drill_does_not_affect_live_alerting_or_samples(client):
    start(client)
    client.post("/api/drill/rounds")
    # One jittering site, two quiet sites -> ok majority, round settles.
    for site, value in zip(SITES, [BAD, OK, OK]):
        assert reading(client, 1, site, value).status_code == 201

    live = client.get("/api/status").get_json()
    assert live["samples"]["count"] == 0
    assert live["state"]["consecutive"] == 0
    assert live["state"]["in_alert"] is False
    assert client.get("/api/events").get_json()["total"] == 0
    assert client.get("/api/samples").get_json()["items"] == []


def test_live_alerting_keeps_running_during_drill(client):
    start(client)
    # Live pipeline still alerts normally while the drill is in progress.
    res = client.post("/api/samples/seq", json={"values": [BAD, BAD, BAD]})
    assert res.status_code == 201
    live = client.get("/api/status").get_json()
    assert live["state"]["in_alert"] is True
    assert len(client.get("/api/events?kind=alert").get_json()["items"]) == 1
    drill_data = get(client)
    assert drill_data["drill"]["in_alert"] is False


# ---------------------------------------------------------------------------
# First reading within the window
# ---------------------------------------------------------------------------


def test_only_first_reading_per_site_within_window_counts(client):
    start(client)
    client.post("/api/drill/rounds")
    assert reading(client, 1, "beijing", OK).status_code == 201
    # A second report for the same site is rejected.
    res = reading(client, 1, "beijing", BAD)
    assert res.status_code == 409
    data = get(client)
    r1 = round_by_no(data, 1)
    assert len(r1["readings"]) == 1
    assert r1["readings"][0]["duration_ms"] == OK
    assert "beijing" not in r1["pending_sites"]


def test_reading_after_window_is_rejected_and_clock_advance_settles(client):
    start(client)
    client.post("/api/drill/rounds")
    assert reading(client, 1, "beijing", OK).status_code == 201
    # 10s elapsed: the round is expired and no longer accepts readings.
    res = advance(client, 10)
    assert res.status_code == 200
    res = reading(client, 1, "shanghai", BAD)
    assert res.status_code == 409
    data = get(client)
    r1 = round_by_no(data, 1)
    assert r1["status"] == "applied"
    assert r1["verdict"] == "insufficient"


def test_reading_exactly_at_window_boundary_still_accepted(client):
    # At clock 9s (elapsed 9) a reading is fine; at elapsed 10 the round is
    # settled by the clock advance instead.
    start(client)
    client.post("/api/drill/rounds")
    assert advance(client, 9).status_code == 200
    assert reading(client, 1, "beijing", OK).status_code == 201
    data = get(client)
    assert round_by_no(data, 1)["status"] == "open"


def test_unknown_site_and_round_rejected(client):
    start(client)
    client.post("/api/drill/rounds")
    res = reading(client, 1, "chengdu", OK)
    assert res.status_code == 400
    res = reading(client, 99, "beijing", OK)
    assert res.status_code == 404
    res = client.post(
        "/api/drill/rounds/1/readings", json={"site": "beijing", "duration_ms": -1}
    )
    assert res.status_code == 400


# ---------------------------------------------------------------------------
# Majority verdicts
# ---------------------------------------------------------------------------


def test_two_breaching_sites_decide_breach_immediately(client):
    start(client)
    client.post("/api/drill/rounds")
    reading(client, 1, "beijing", BAD)
    res = reading(client, 1, "shanghai", BAD)
    assert res.status_code == 201
    data = get(client)
    r1 = round_by_no(data, 1)
    # Decided as soon as two sites agree; the third site never reports.
    assert r1["verdict"] == "breach"
    assert r1["status"] == "applied"
    # The third site can no longer report.
    assert reading(client, 1, "guangzhou", OK).status_code == 409


def test_two_ok_sites_decide_ok_immediately(client):
    start(client)
    client.post("/api/drill/rounds")
    reading(client, 1, "beijing", OK)
    reading(client, 1, "shanghai", OK)
    r1 = round_by_no(get(client), 1)
    assert r1["verdict"] == "ok"
    assert r1["status"] == "applied"


def test_single_site_jitter_does_not_alert_even_across_rounds(client):
    start(client)
    # Three consecutive rounds where only one site jitters: never a majority,
    # and the streak must never reach the alert threshold.
    for no in range(1, 4):
        client.post("/api/drill/rounds")
        reading(client, no, "guangzhou", BAD)
        advance(client, 10)
    data = get(client)
    assert data["drill"]["in_alert"] is False
    assert data["drill"]["consec_breaches"] == 0
    assert data["events"] == []
    assert all(r["verdict"] == "insufficient" for r in data["rounds"])


def test_insufficient_expiry_with_no_readings(client):
    start(client)
    client.post("/api/drill/rounds")
    res = advance(client, 10)
    assert res.get_json()["expired_rounds"] == [1]
    r1 = round_by_no(get(client), 1)
    assert r1["verdict"] == "insufficient"
    assert r1["status"] == "applied"


def test_one_breach_one_ok_then_expiry_is_insufficient(client):
    start(client)
    client.post("/api/drill/rounds")
    reading(client, 1, "beijing", BAD)
    reading(client, 1, "shanghai", OK)
    # No majority; advancing the clock past the window records insufficient.
    advance(client, 10)
    r1 = round_by_no(get(client), 1)
    assert r1["verdict"] == "insufficient"
    assert r1["breaches"] == 1 and r1["oks"] == 1


# ---------------------------------------------------------------------------
# Pending round cap
# ---------------------------------------------------------------------------


def test_at_most_two_pending_rounds(client):
    start(client)
    assert client.post("/api/drill/rounds").status_code == 201
    assert client.post("/api/drill/rounds").status_code == 201
    res = client.post("/api/drill/rounds")
    assert res.status_code == 409
    # Settling one round frees a slot.
    advance(client, 10)
    res = client.post("/api/drill/rounds")
    assert res.status_code == 201


# ---------------------------------------------------------------------------
# Ordered application and the streak state machine
# ---------------------------------------------------------------------------


def test_later_round_decided_first_waits_for_earlier_round_then_applies_in_order(client):
    start(client)
    # Round 1 stays open (only one reading).
    client.post("/api/drill/rounds")
    reading(client, 1, "beijing", OK)
    # Round 2 reaches a breach majority immediately, but round 1 is not decided.
    client.post("/api/drill/rounds")
    res = reading(client, 2, "shanghai", BAD)
    assert res.status_code == 201
    res = reading(client, 2, "guangzhou", BAD)
    body = res.get_json()
    assert body["applied_events"] == []  # blocked behind open round 1
    data = get(client)
    r2 = round_by_no(data, 2)
    assert r2["status"] == "decided"
    assert r2["verdict"] == "breach"

    # Advance the clock: round 1 expires (insufficient) and round 2 is then
    # applied, in round order, in the same request.
    body = advance(client, 10).get_json()
    assert body["expired_rounds"] == [1]
    assert [e["round_no"] for e in body["applied_events"]] == []
    data = get(client)
    r1, r2 = round_by_no(data, 1), round_by_no(data, 2)
    assert r1["status"] == "applied" and r1["verdict"] == "insufficient"
    assert r2["status"] == "applied" and r2["verdict"] == "breach"
    # Round 1's insufficient verdict reset the streak before round 2's breach.
    assert data["drill"]["consec_breaches"] == 1


def test_alert_requires_consecutive_breach_rounds_and_one_event_each(client):
    start(client)
    for _ in range(3):
        client.post("/api/drill/rounds")
        reading(client, _ + 1, "beijing", BAD)
        reading(client, _ + 1, "shanghai", BAD)
    data = get(client)
    assert data["drill"]["in_alert"] is True
    assert data["drill"]["consec_breaches"] == 3
    assert drill_event_kinds(data) == [(3, "alert")]

    # A fourth breach round stays in alert without a second alert event.
    client.post("/api/drill/rounds")
    reading(client, 4, "beijing", BAD)
    reading(client, 4, "shanghai", BAD)
    data = get(client)
    assert drill_event_kinds(data) == [(3, "alert")]
    assert data["drill"]["consec_breaches"] == 4


def test_insufficient_breaks_streak_but_keeps_existing_alert(client):
    # Reach the alerting state with three breach rounds.
    start(client)
    for no in (1, 2, 3):
        client.post("/api/drill/rounds")
        reading(client, no, "beijing", BAD)
        reading(client, no, "shanghai", BAD)
    assert get(client)["drill"]["in_alert"] is True

    # Round 4 has no majority -> insufficient: streak resets, alert persists.
    client.post("/api/drill/rounds")
    advance(client, 10)
    data = get(client)
    assert data["drill"]["consec_breaches"] == 0
    assert data["drill"]["in_alert"] is True
    assert drill_event_kinds(data) == [(3, "alert")]

    # Another breach round rebuilds the streak from zero but must not alert
    # again while the existing alert stays open.
    client.post("/api/drill/rounds")
    reading(client, 5, "beijing", BAD)
    reading(client, 5, "shanghai", BAD)
    data = get(client)
    assert data["drill"]["in_alert"] is True
    assert data["drill"]["consec_breaches"] == 1
    assert drill_event_kinds(data) == [(3, "alert")]


def test_open_alert_only_recovers_on_an_ok_round(client):
    start(client)
    for no in (1, 2, 3):
        client.post("/api/drill/rounds")
        reading(client, no, "beijing", BAD)
        reading(client, no, "shanghai", BAD)
    assert get(client)["drill"]["in_alert"] is True

    # An ok majority round recovers, emitting one recovery event.
    client.post("/api/drill/rounds")
    reading(client, 4, "beijing", OK)
    res = reading(client, 4, "shanghai", OK)
    body = res.get_json()
    assert [e["kind"] for e in body["applied_events"]] == ["recovery"]
    data = get(client)
    assert data["drill"]["in_alert"] is False
    assert data["drill"]["consec_breaches"] == 0
    assert drill_event_kinds(data) == [(3, "alert"), (4, "recovery")]
    # Each event references its own round; no round produces two events.
    assert len({e["round_no"] for e in data["events"]}) == len(data["events"])


def test_ok_round_resets_streak_before_alert(client):
    start(client)
    # Two breach rounds, then an ok round, then breaches again: no alert.
    for no in (1, 2):
        client.post("/api/drill/rounds")
        reading(client, no, "beijing", BAD)
        reading(client, no, "shanghai", BAD)
    client.post("/api/drill/rounds")
    reading(client, 3, "beijing", OK)
    reading(client, 3, "shanghai", OK)
    assert get(client)["drill"]["consec_breaches"] == 0
    client.post("/api/drill/rounds")
    reading(client, 4, "beijing", BAD)
    reading(client, 4, "shanghai", BAD)
    data = get(client)
    assert data["drill"]["consec_breaches"] == 1
    assert data["events"] == []


# ---------------------------------------------------------------------------
# Clock validation, end and persistence
# ---------------------------------------------------------------------------


def test_clock_advance_validation(client):
    start(client)
    assert advance(client, 0).status_code == 400
    assert advance(client, -3).status_code == 400
    assert client.post(
        "/api/drill/clock/advance", json={"seconds": "ten"}
    ).status_code == 400
    assert advance(client, 3601).status_code == 400
    assert get(client)["drill"]["clock_s"] == 0


def test_end_drill_blocks_further_writes_but_keeps_history(client):
    from alertsvc import db

    start(client)
    client.post("/api/drill/rounds")
    reading(client, 1, "beijing", BAD)
    assert client.post("/api/drill/end").status_code == 200
    assert client.post("/api/drill/rounds").status_code == 404
    assert advance(client, 5).status_code == 404
    assert reading(client, 1, "shanghai", BAD).status_code == 404
    # No running drill is exposed, but the ended drill is retained in storage.
    assert get(client)["drill"] is None
    conn = db.connect(client.application.config["DATABASE"])
    try:
        row = conn.execute("SELECT status FROM drills ORDER BY id DESC LIMIT 1").fetchone()
        assert row["status"] == "ended"
        assert conn.execute("SELECT COUNT(*) AS n FROM drill_rounds").fetchone()["n"] == 1
    finally:
        conn.close()


def test_drill_resumes_across_connections(tmp_path):
    path = str(tmp_path / "resume.db")
    app1 = create_app({"DATABASE": path})
    app1.config["INIT_DB"]()
    c1 = app1.test_client()
    c1.post("/api/drill/start")
    c1.post("/api/drill/rounds")
    c1.post("/api/drill/rounds")
    c1.post("/api/drill/rounds/1/readings", json={"site": "beijing", "duration_ms": BAD})
    c1.post("/api/drill/clock/advance", json={"seconds": 4})

    # Simulate a service restart with a brand-new app/connection.
    app2 = create_app({"DATABASE": path})
    app2.config["INIT_DB"]()
    c2 = app2.test_client()
    data = c2.get("/api/drill").get_json()
    d = data["drill"]
    assert d["status"] == "running"
    assert d["clock_s"] == 4
    assert d["threshold_ms"] == 500.0 and d["consecutive"] == 3
    assert len(data["rounds"]) == 2
    assert round_by_no(data, 1)["readings"][0]["site"] == "beijing"
    # The drill continues exactly where it stopped.
    res = c2.post("/api/drill/clock/advance", json={"seconds": 6})
    assert res.status_code == 200
    data = c2.get("/api/drill").get_json()
    assert round_by_no(data, 1)["verdict"] == "insufficient"


def test_failed_save_rolls_back_the_whole_operation(client, monkeypatch):
    start(client)
    client.post("/api/drill/rounds")
    reading(client, 1, "beijing", OK)

    # Make the operation fail after the reading is written but before COMMIT
    # (the ok-majority verdict triggers prefix application).  Everything in
    # the transaction, including the new reading and the verdict, must roll back.
    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated post-write failure")

    monkeypatch.setattr(drillmod, "_apply_prefix", boom)
    with pytest.raises(RuntimeError, match="simulated post-write failure"):
        reading(client, 1, "shanghai", OK)
    monkeypatch.undo()

    data = get(client)
    r1 = round_by_no(data, 1)
    # The second reading was not persisted and no verdict/side effect landed.
    assert len(r1["readings"]) == 1
    assert r1["status"] == "open"
    assert r1["verdict"] is None
    # Storage is still healthy after the rollback.
    assert reading(client, 1, "shanghai", OK).status_code == 201


def test_concurrent_first_readings_only_one_is_accepted(app):
    import threading

    client = app.test_client()
    start(client)
    client.post("/api/drill/rounds")

    results = []

    def worker(i):
        res = client.post(
            "/api/drill/rounds/1/readings",
            json={"site": "beijing", "duration_ms": 100 + i},
        )
        results.append(res.status_code)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(set(results)) == [201, 409]
    assert results.count(201) == 1
    data = get(client)
    r1 = round_by_no(data, 1)
    assert len(r1["readings"]) == 1
    assert r1["readings"][0]["site"] == "beijing"


def test_drill_tables_are_cleared_by_demo_reset(client):
    start(client)
    client.post("/api/drill/rounds")
    reading(client, 1, "beijing", BAD)
    assert client.post("/api/demo/reset").status_code == 200
    assert get(client)["drill"] is None
    # A fresh drill starts numbering rounds from 1 again.
    start(client)
    client.post("/api/drill/rounds")
    assert round_by_no(get(client), 1)["round_no"] == 1
