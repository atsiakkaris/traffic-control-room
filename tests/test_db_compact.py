"""The compact sensor_results layout: conversion of an old table, the view's insert/update triggers, and safety."""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "runner"))

import db  # noqa: E402
import path_history_merge as phm  # noqa: E402

OLD_TABLE = ("CREATE TABLE sensor_results (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, "
             "run_at TEXT NOT NULL, group_name TEXT NOT NULL, sensor_id TEXT NOT NULL, status TEXT NOT NULL, data TEXT)")
INSERT = "INSERT INTO sensor_results (run_id, run_at, group_name, sensor_id, status, data) VALUES (?,?,?,?,?,?)"

ROWS = [
    ("r1", "2026-10-01T00:00:00", "Bluetooth Paths", "250", "ok", '{"speed_kmh": 50}'),
    ("r1", "2026-10-01T00:00:00", "Bluetooth Paths", "251", "failing", None),
    ("r1", "2026-10-01T00:00:00", "VMS", "250", "working", None),
    ("r2", "2026-10-02T00:00:00", "Bluetooth Paths", "250", "stale", None),
    ("r2", "2026-10-02T00:00:00", "Bluetooth Paths", "251", "ok", '{"travel_time_s": 90}'),
    ("r2", "2026-10-02T00:00:00", "Traffic Detection", "7", "no_measurement", None),
]


def snapshot(conn):
    return sorted(tuple(r) for r in conn.execute(
        "SELECT run_id, run_at, group_name, sensor_id, status, data FROM sensor_results"))


def old_db(path, rows=ROWS, with_data=True):
    c = sqlite3.connect(path)
    c.execute(OLD_TABLE if with_data else OLD_TABLE.replace(", data TEXT)", ")"))
    c.execute("CREATE INDEX idx_sensor_results_sensor ON sensor_results (group_name, sensor_id, run_at)")
    for r in rows:
        c.execute(INSERT if with_data else INSERT.replace(", data)", ")").replace(",?)", ")"), r if with_data else r[:5])
    c.commit()
    return c


def kind(conn, name):
    r = conn.execute("SELECT type FROM sqlite_master WHERE name=?", (name,)).fetchone()
    return r[0] if r else None


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    """A new database created through the real get_connection."""
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "results" / "h.db"))
    db._SCHEMA_APPLIED.discard(db.DB_PATH)
    c = db.get_connection()
    yield c
    c.close()


def test_old_table_converts_with_identical_content(tmp_path):
    c = old_db(tmp_path / "h.db")
    before = snapshot(c)
    db._compact_sensor_results(c)
    assert kind(c, "sensor_results") == "view"
    assert kind(c, "sensor_results_old") is None                    # the old table is gone
    assert kind(c, "idx_sensor_results_sensor") is None
    assert snapshot(c) == before


def test_conversion_works_when_old_table_has_no_data_column(tmp_path):
    c = old_db(tmp_path / "h.db", rows=[r[:5] + (None,) for r in ROWS], with_data=False)
    db._compact_sensor_results(c)
    assert kind(c, "sensor_results") == "view"
    assert len(snapshot(c)) == len(ROWS)


def test_conversion_gathers_statistics_and_is_repeatable(tmp_path):
    c = old_db(tmp_path / "h.db")
    db._compact_sensor_results(c)
    assert kind(c, "sqlite_stat1") == "table"                       # the view's joins are slow without these
    before = snapshot(c)
    db._compact_sensor_results(c)                                   # second call: nothing to do
    assert snapshot(c) == before


def test_run_numbers_follow_time_order(tmp_path):
    rows = [("late", "2026-10-09", "VMS", "1", "working", None), ("early", "2026-10-01", "VMS", "1", "working", None)]
    c = old_db(tmp_path / "h.db", rows=rows)
    db._compact_sensor_results(c)
    order = [r[0] for r in c.execute("SELECT run_id FROM sr_run ORDER BY rid")]
    assert order == ["early", "late"]


def test_conversion_refuses_to_lose_rows(tmp_path):
    dup = ROWS + [ROWS[0]]                                          # the same sensor twice in one run
    c = old_db(tmp_path / "h.db", rows=dup)
    with pytest.raises(RuntimeError, match="mismatch"):
        db._compact_sensor_results(c)
    assert kind(c, "sensor_results") == "table"                     # the old data is left exactly as it was
    assert c.execute("SELECT COUNT(*) FROM sensor_results").fetchone()[0] == len(dup)
    assert kind(c, "sr_obs") is None


def test_fresh_database_has_the_view_and_no_old_table(fresh):
    assert kind(fresh, "sensor_results") == "view"
    for t in ("sr_run", "sr_sensor", "sr_status", "sr_obs"):
        assert kind(fresh, t) == "table"


def test_insert_sensor_result_round_trip(fresh):
    fresh.close()
    db.insert_sensor_result("run-a", "2026-12-01T10:00:00", "Bluetooth Paths", "250", "ok", {"speed_kmh": 55})
    db.insert_sensor_result("run-a", "2026-12-01T10:00:00", "Bluetooth Paths", "251", "a_brand_new_status")
    db.insert_sensor_result("run-b", "2026-12-01T16:00:00", "VMS", "250", "working")
    c = db.get_connection()
    rows = {(r["run_id"], r["group_name"], r["sensor_id"]): r for r in c.execute("SELECT * FROM sensor_results")}
    assert len(rows) == 3
    first = rows[("run-a", "Bluetooth Paths", "250")]
    assert first["run_at"] == "2026-12-01T10:00:00" and first["status"] == "ok"
    assert json.loads(first["data"]) == {"speed_kmh": 55}
    assert rows[("run-a", "Bluetooth Paths", "251")]["status"] == "a_brand_new_status"
    assert rows[("run-a", "Bluetooth Paths", "251")]["data"] is None
    assert rows[("run-b", "VMS", "250")]["group_name"] == "VMS"      # same id in another group stays separate


def test_one_run_and_one_sensor_are_stored_once(fresh):
    fresh.close()
    for sid in ("1", "2", "3"):
        db.insert_sensor_result("run-a", "2026-12-01T10:00:00", "VMS", sid, "working")
    for rid in ("run-b", "run-c"):
        db.insert_sensor_result(rid, "2026-12-01T16:00:00", "VMS", "1", "working")
    c = db.get_connection()
    assert c.execute("SELECT COUNT(*) FROM sr_run").fetchone()[0] == 3
    assert c.execute("SELECT COUNT(*) FROM sr_sensor").fetchone()[0] == 3
    assert c.execute("SELECT COUNT(*) FROM sr_status").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM sr_obs").fetchone()[0] == 5


def test_same_result_written_twice_keeps_the_latest(fresh):
    fresh.close()
    db.insert_sensor_result("run-a", "2026-12-01T10:00:00", "VMS", "1", "not_working")
    db.insert_sensor_result("run-a", "2026-12-01T10:00:00", "VMS", "1", "working")
    c = db.get_connection()
    assert [r["status"] for r in c.execute("SELECT status FROM sensor_results")] == ["working"]


def test_results_do_not_need_a_runs_row(fresh):
    fresh.close()
    db.insert_sensor_result("orphan", "2026-12-01T10:00:00", "VMS", "1", "working")     # no insert_run first
    c = db.get_connection()
    assert c.execute("SELECT COUNT(*) FROM sensor_results WHERE run_id='orphan'").fetchone()[0] == 1


def test_lifetime_counts_through_the_view(fresh):
    fresh.close()
    for i, st in enumerate(["ok", "ok", "failing", "stale", "ok"]):
        db.insert_sensor_result(f"r{i}", f"2026-12-0{i + 1}T00:00:00", "Bluetooth Paths", "250", st)
    c = db.get_connection()
    row = c.execute("SELECT COUNT(*) n, SUM(status IN ('working','ok')) good, MIN(run_at) first, MAX(run_at) last "
                    "FROM sensor_results WHERE group_name='Bluetooth Paths' AND sensor_id='250'").fetchone()
    assert (row["n"], row["good"], row["first"], row["last"]) == (5, 3, "2026-12-01T00:00:00", "2026-12-05T00:00:00")


def test_path_history_merge_moves_rows_and_reports_the_count(fresh):
    fresh.close()
    for i in (1, 2, 3):
        db.insert_sensor_result(f"r{i}", f"2026-12-0{i}T00:00:00", "Bluetooth Paths", "250", "ok")
    db.insert_sensor_result("r9", "2026-12-09T00:00:00", "Bluetooth Paths", "661", "failing")
    c = db.get_connection()
    steps = phm.apply(c, [("250", "661")])
    assert steps[0]["problem"] is None and steps[0]["moved"] == 3
    left = lambda sid: c.execute("SELECT COUNT(*) FROM sensor_results WHERE group_name='Bluetooth Paths' AND sensor_id=?",
                                 (sid,)).fetchone()[0]
    assert left("250") == 0 and left("661") == 4


def test_update_through_the_view_can_correct_a_status(fresh):
    fresh.close()
    db.insert_sensor_result("r1", "2026-12-01T00:00:00", "VMS", "1", "not_working", {"k": 1})
    c = db.get_connection()
    c.execute("UPDATE sensor_results SET status='working' WHERE run_id='r1' AND sensor_id='1'")
    c.commit()
    row = c.execute("SELECT status, data FROM sensor_results").fetchone()
    assert row["status"] == "working" and json.loads(row["data"]) == {"k": 1}
