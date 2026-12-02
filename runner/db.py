"""
Database helpers — SQLite-backed test history.
"""

import json
import sqlite3
import os
import threading
from datetime import datetime, timezone

DB_PATH = os.environ.get("DB_PATH", "results/history.db")

_SCHEMA = """
    CREATE TABLE IF NOT EXISTS runs (
        run_id  TEXT PRIMARY KEY,
        run_at  TEXT NOT NULL,
        total   INTEGER DEFAULT 0,
        passed  INTEGER DEFAULT 0,
        failed  INTEGER DEFAULT 0,
        errored INTEGER DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS test_results (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id         TEXT NOT NULL,
        group_name     TEXT NOT NULL,
        test_name      TEXT NOT NULL,
        endpoint       TEXT NOT NULL,
        method         TEXT NOT NULL DEFAULT 'GET',
        status         TEXT NOT NULL,
        status_code    INTEGER,
        expected_code  INTEGER DEFAULT 200,
        response_ms    REAL,
        failure_reason TEXT,
        check_summary  TEXT,
        FOREIGN KEY (run_id) REFERENCES runs(run_id)
    );

    CREATE TABLE IF NOT EXISTS sensor_coords (
        sensor_id  TEXT NOT NULL,
        group_name TEXT NOT NULL,
        lat        REAL NOT NULL,
        lon        REAL NOT NULL,
        name       TEXT,
        site_code  TEXT,
        active     INTEGER NOT NULL DEFAULT 1,
        last_seen  TEXT,
        PRIMARY KEY (sensor_id, group_name)
    );

    CREATE TABLE IF NOT EXISTS bt_path_coords (
        path_id TEXT PRIMARY KEY,
        name    TEXT,
        coords  TEXT,
        active  INTEGER NOT NULL DEFAULT 1
    );

    CREATE TABLE IF NOT EXISTS sensor_projects (
        sensor_id     TEXT NOT NULL,
        group_name    TEXT NOT NULL,
        project       TEXT,
        source        TEXT,
        commissioning TEXT NOT NULL DEFAULT 'active',
        updated_at    TEXT,
        PRIMARY KEY (sensor_id, group_name)
    );

    CREATE TABLE IF NOT EXISTS feed_state (
        feed_name              TEXT PRIMARY KEY,
        measurement_timestamp  TEXT NOT NULL,
        updated_at             TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS bt_path_last_ts (
        path_id                TEXT PRIMARY KEY,
        measurement_timestamp  TEXT NOT NULL
    );
"""


# Per-sensor-per-run results, stored compactly. The first layout kept a row of
# text per sensor per run (run UUID + timestamp + group name repeated on every
# row, plus an index repeating them again: ~186 bytes a row, 82 MB by Dec 2026,
# with GitHub's 100 MB file limit in sight). Now each run, sensor and status is
# stored once in a small lookup table and every observation is two integers and
# a status code. `sensor_results` stays as a VIEW with the old columns, so every
# reader and writer keeps working unchanged.
_COMPACT_SCHEMA = """
    CREATE TABLE IF NOT EXISTS sr_run (
        rid    INTEGER PRIMARY KEY,
        run_id TEXT NOT NULL UNIQUE,
        run_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS sr_sensor (
        sid        INTEGER PRIMARY KEY,
        group_name TEXT NOT NULL,
        sensor_id  TEXT NOT NULL,
        UNIQUE (group_name, sensor_id)
    );

    CREATE TABLE IF NOT EXISTS sr_status (
        code INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE
    );

    CREATE TABLE IF NOT EXISTS sr_obs (
        sid  INTEGER NOT NULL,
        rid  INTEGER NOT NULL,
        st   INTEGER NOT NULL,
        data TEXT,
        PRIMARY KEY (sid, rid)
    ) WITHOUT ROWID;

    CREATE INDEX IF NOT EXISTS idx_sr_obs_run ON sr_obs (rid);

    CREATE VIEW IF NOT EXISTS sensor_results AS
        SELECT r.run_id AS run_id, r.run_at AS run_at, s.group_name AS group_name,
               s.sensor_id AS sensor_id, t.name AS status, o.data AS data
        FROM sr_obs o
        JOIN sr_run r    ON r.rid  = o.rid
        JOIN sr_sensor s ON s.sid  = o.sid
        JOIN sr_status t ON t.code = o.st;

    CREATE TRIGGER IF NOT EXISTS sensor_results_insert INSTEAD OF INSERT ON sensor_results
    BEGIN
        INSERT OR IGNORE INTO sr_run (run_id, run_at) VALUES (NEW.run_id, NEW.run_at);
        INSERT OR IGNORE INTO sr_sensor (group_name, sensor_id) VALUES (NEW.group_name, NEW.sensor_id);
        INSERT OR IGNORE INTO sr_status (name) VALUES (NEW.status);
        INSERT OR REPLACE INTO sr_obs (sid, rid, st, data) VALUES (
            (SELECT sid  FROM sr_sensor WHERE group_name = NEW.group_name AND sensor_id = NEW.sensor_id),
            (SELECT rid  FROM sr_run    WHERE run_id = NEW.run_id),
            (SELECT code FROM sr_status WHERE name = NEW.status),
            NEW.data);
    END;

    -- Re-keying a sensor's history (path_history_merge) or correcting a status.
    CREATE TRIGGER IF NOT EXISTS sensor_results_update INSTEAD OF UPDATE ON sensor_results
    BEGIN
        INSERT OR IGNORE INTO sr_sensor (group_name, sensor_id) VALUES (NEW.group_name, NEW.sensor_id);
        INSERT OR IGNORE INTO sr_status (name) VALUES (NEW.status);
        UPDATE sr_obs
           SET sid  = (SELECT sid  FROM sr_sensor WHERE group_name = NEW.group_name AND sensor_id = NEW.sensor_id),
               st   = (SELECT code FROM sr_status WHERE name = NEW.status),
               data = NEW.data
         WHERE sid = (SELECT sid FROM sr_sensor WHERE group_name = OLD.group_name AND sensor_id = OLD.sensor_id)
           AND rid = (SELECT rid FROM sr_run    WHERE run_id = OLD.run_id);
    END;
"""


# DB paths whose schema+migrations have already been applied in this process.
# The schema is self-healing (any script that connects first gets an up-to-date
# DB), but running the full CREATE-TABLE script + PRAGMA-based migration checks
# on every single connection is pure overhead — run_tests.py opens dozens of
# connections per run. Applying it once per path keeps the self-healing property
# while skipping the repeated reflection. Keyed by path so tests that point
# DB_PATH at a fresh file still get migrated.
_SCHEMA_APPLIED = set()
_SCHEMA_LOCK = threading.Lock()


def get_connection():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    if DB_PATH not in _SCHEMA_APPLIED:
        with _SCHEMA_LOCK:                       # two threads opening the first connection at once must not both migrate
            if DB_PATH not in _SCHEMA_APPLIED:
                conn.executescript(_SCHEMA)
                _migrate(conn)
                _SCHEMA_APPLIED.add(DB_PATH)
    return conn


def _has_column(conn, table, column):
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    return column in cols


def _has_table(conn, table):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _compact_sensor_results(conn):
    """Make sure sensor_results is the compact layout, converting an old
    one-text-row-per-result table in place. Nothing is dropped until the new
    tables hold exactly as many results as the old one; on any mismatch the old
    table is left as it was and an error is raised."""
    is_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sensor_results'"
    ).fetchone() is not None
    if not is_table:
        conn.executescript(_COMPACT_SCHEMA)
        return

    if not _has_column(conn, "sensor_results", "data"):
        conn.execute("ALTER TABLE sensor_results ADD COLUMN data TEXT")
    conn.commit()
    try:
        conn.execute("BEGIN")
        conn.execute("DROP INDEX IF EXISTS idx_sensor_results_sensor")
        conn.execute("ALTER TABLE sensor_results RENAME TO sensor_results_old")
        for stmt in _COMPACT_SCHEMA.split(";\n\n"):          # executescript would commit the open transaction
            stmt = stmt.strip()
            if stmt:
                conn.execute(stmt)
        # run ids in time order, so a higher rid is always a later run
        conn.execute("INSERT INTO sr_run (run_id, run_at) SELECT run_id, MIN(run_at) FROM sensor_results_old "
                     "GROUP BY run_id ORDER BY MIN(run_at)")
        conn.execute("INSERT INTO sr_sensor (group_name, sensor_id) SELECT DISTINCT group_name, sensor_id "
                     "FROM sensor_results_old ORDER BY group_name, sensor_id")
        conn.execute("INSERT INTO sr_status (name) SELECT DISTINCT status FROM sensor_results_old")
        conn.execute("""
            INSERT OR REPLACE INTO sr_obs (sid, rid, st, data)
            SELECT s.sid, r.rid, t.code, o.data
            FROM sensor_results_old o
            JOIN sr_run r    ON r.run_id = o.run_id
            JOIN sr_sensor s ON s.group_name = o.group_name AND s.sensor_id = o.sensor_id
            JOIN sr_status t ON t.name = o.status
        """)
        old_n = conn.execute("SELECT COUNT(*) FROM sensor_results_old").fetchone()[0]
        new_n = conn.execute("SELECT COUNT(*) FROM sr_obs").fetchone()[0]
        if old_n != new_n:
            raise RuntimeError(f"sensor_results compaction mismatch: {old_n} old rows, {new_n} new rows")
        conn.execute("DROP TABLE sensor_results_old")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    conn.execute("VACUUM")                                    # hand the freed pages back to the file
    conn.execute("ANALYZE")                                   # without these statistics the view's joins run ~10x slower
    conn.commit()


def _migrate(conn):
    """Apply any missing schema migrations in order."""
    if not _has_column(conn, "test_results", "check_summary"):
        conn.execute("ALTER TABLE test_results ADD COLUMN check_summary TEXT")

    _compact_sensor_results(conn)

    if not _has_table(conn, "sensor_coords"):
        conn.execute("""
            CREATE TABLE sensor_coords (
                sensor_id  TEXT NOT NULL,
                group_name TEXT NOT NULL,
                lat        REAL NOT NULL,
                lon        REAL NOT NULL,
                name       TEXT,
                site_code  TEXT,
                PRIMARY KEY (sensor_id, group_name)
            )
        """)
    else:
        if not _has_column(conn, "sensor_coords", "site_code"):
            conn.execute("ALTER TABLE sensor_coords ADD COLUMN site_code TEXT")
        if not _has_column(conn, "sensor_coords", "active"):
            conn.execute("ALTER TABLE sensor_coords ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        if not _has_column(conn, "sensor_coords", "last_seen"):
            conn.execute("ALTER TABLE sensor_coords ADD COLUMN last_seen TEXT")

    if not _has_table(conn, "bt_path_coords"):
        conn.execute("""
            CREATE TABLE bt_path_coords (
                path_id TEXT PRIMARY KEY,
                name    TEXT,
                coords  TEXT,
                active  INTEGER NOT NULL DEFAULT 1
            )
        """)
    elif not _has_column(conn, "bt_path_coords", "active"):
        conn.execute("ALTER TABLE bt_path_coords ADD COLUMN active INTEGER NOT NULL DEFAULT 1")

    if not _has_table(conn, "sensor_projects"):
        conn.execute("""
            CREATE TABLE sensor_projects (
                sensor_id     TEXT NOT NULL,
                group_name    TEXT NOT NULL,
                project       TEXT,
                source        TEXT,
                commissioning TEXT NOT NULL DEFAULT 'active',
                updated_at    TEXT,
                PRIMARY KEY (sensor_id, group_name)
            )
        """)
    elif not _has_column(conn, "sensor_projects", "commissioning"):
        conn.execute("ALTER TABLE sensor_projects ADD COLUMN commissioning TEXT NOT NULL DEFAULT 'active'")

    conn.commit()


def init_db():
    # get_connection() already applies _SCHEMA + _migrate; kept as an explicit
    # entry point for callers (e.g. run_tests.py) that want to ensure the DB
    # exists before doing anything else.
    get_connection().close()


def insert_run(run_id, run_at, totals):
    conn = get_connection()
    conn.execute(
        "INSERT INTO runs (run_id, run_at, total, passed, failed, errored) VALUES (?,?,?,?,?,?)",
        (run_id, run_at, totals["total"], totals["passed"], totals["failed"], totals["errored"])
    )
    conn.commit()
    conn.close()


def update_run_totals(run_id, totals):
    """Update an existing runs row's totals in place.

    Paired with an insert_run(..., zero totals) call at the start of a run
    (see run_tests.py) so the parent row always exists before any
    test_results/sensor_results are written — if the process dies partway
    through, those rows still point at a real run instead of becoming
    orphans with no matching runs row."""
    conn = get_connection()
    conn.execute(
        "UPDATE runs SET total=?, passed=?, failed=?, errored=? WHERE run_id=?",
        (totals["total"], totals["passed"], totals["failed"], totals["errored"], run_id)
    )
    conn.commit()
    conn.close()


def insert_result(run_id, group_name, test_name, endpoint, method,
                  status, status_code, expected_code, response_ms,
                  failure_reason, check_summary=None):
    conn = get_connection()
    conn.execute(
        """INSERT INTO test_results
           (run_id, group_name, test_name, endpoint, method, status,
            status_code, expected_code, response_ms, failure_reason, check_summary)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (run_id, group_name, test_name, endpoint, method, status,
         status_code, expected_code, response_ms, failure_reason, check_summary)
    )
    conn.commit()
    conn.close()


def insert_sensor_result(run_id, run_at, group_name, sensor_id, status, data=None):
    conn = get_connection()
    conn.execute(
        "INSERT INTO sensor_results (run_id, run_at, group_name, sensor_id, status, data) VALUES (?,?,?,?,?,?)",
        (run_id, run_at, group_name, sensor_id, status, json.dumps(data) if data else None)
    )
    conn.commit()
    conn.close()


def upsert_sensor_coords(group_name, coords_dict):
    """coords_dict: {sensor_id: {lat, lon, name, site_code?}}"""
    now = datetime.now(timezone.utc).isoformat()
    conn = get_connection()
    for sid, c in coords_dict.items():
        conn.execute(
            """INSERT INTO sensor_coords (sensor_id, group_name, lat, lon, name, site_code, active, last_seen)
               VALUES (?,?,?,?,?,?,1,?)
               ON CONFLICT(sensor_id, group_name) DO UPDATE
               SET lat=excluded.lat, lon=excluded.lon, name=excluded.name,
                   site_code=excluded.site_code, active=1, last_seen=excluded.last_seen""",
            (sid, group_name, c["lat"], c["lon"], c.get("name", sid), c.get("site_code"), now)
        )
    conn.commit()
    conn.close()


def upsert_bt_path_coords(paths_dict):
    """paths_dict: {path_id: {name, coords: [[lat,lon],...]}}"""
    conn = get_connection()
    for pid, p in paths_dict.items():
        conn.execute(
            """INSERT INTO bt_path_coords (path_id, name, coords, active)
               VALUES (?,?,?,1)
               ON CONFLICT(path_id) DO UPDATE
               SET name=excluded.name, coords=excluded.coords, active=1""",
            (pid, p["name"], json.dumps(p["coords"]))
        )
    conn.commit()
    conn.close()


def upsert_sensor_projects(group_name, projects_dict):
    """projects_dict: {sensor_id: {project, source, commissioning?}}. project may
    be None to clear a sensor's assignment (e.g. it no longer matches a reference
    row). commissioning defaults to 'active' and is 'not_electrified' for sensors
    the reference sheet marks as awaiting power / not yet commissioned."""
    now = datetime.now(timezone.utc).isoformat()
    conn = get_connection()
    for sid, p in projects_dict.items():
        conn.execute(
            """INSERT INTO sensor_projects (sensor_id, group_name, project, source, commissioning, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(sensor_id, group_name) DO UPDATE
               SET project=excluded.project, source=excluded.source,
                   commissioning=excluded.commissioning, updated_at=excluded.updated_at""",
            (sid, group_name, p.get("project"), p.get("source"),
             p.get("commissioning") or "active", now)
        )
    conn.commit()
    conn.close()


def fetch_sensor_projects():
    """Return {group_name: {sensor_id: {project, source, commissioning}}}.

    Includes sensors with no project when 'source' explains why they went
    unassigned, so the dashboard can tell a missing reference row apart from a
    row that a nearer sensor claimed. Those rows still carry project=None."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT sensor_id, group_name, project, source, commissioning FROM sensor_projects "
        "WHERE project IS NOT NULL OR commissioning != 'active' "
        "   OR source LIKE 'unmatched%'"
    ).fetchall()
    conn.close()
    result = {}
    for r in rows:
        result.setdefault(r["group_name"], {})[r["sensor_id"]] = {
            "project": r["project"], "source": r["source"],
            "commissioning": r["commissioning"] or "active",
        }
    return result


def retire_missing_sensors(group_name, active_ids):
    """Mark sensors in group_name as inactive if their ID is not in active_ids."""
    conn = get_connection()
    if active_ids:
        placeholders = ",".join("?" * len(active_ids))
        conn.execute(
            f"UPDATE sensor_coords SET active=0 WHERE group_name=? AND sensor_id NOT IN ({placeholders})",
            [group_name] + list(active_ids)
        )
    else:
        conn.execute("UPDATE sensor_coords SET active=0 WHERE group_name=?", (group_name,))
    conn.commit()
    conn.close()


def retire_missing_bt_paths(active_ids):
    """Mark BT paths as inactive if their ID is not in active_ids."""
    conn = get_connection()
    if active_ids:
        placeholders = ",".join("?" * len(active_ids))
        conn.execute(
            f"UPDATE bt_path_coords SET active=0 WHERE path_id NOT IN ({placeholders})",
            list(active_ids)
        )
    else:
        conn.execute("UPDATE bt_path_coords SET active=0")
    conn.commit()
    conn.close()


def fetch_recent_runs(limit=30):
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM runs ORDER BY run_at DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fetch_results_for_run(run_id):
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM test_results WHERE run_id = ? ORDER BY group_name, test_name",
        (run_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fetch_sensor_statuses_for_run(run_id):
    """Return {group_name: {status: [sensor_id, ...]}} for a specific run."""
    conn = get_connection()
    rows = conn.execute(
        """SELECT group_name, sensor_id, status FROM sensor_results
           WHERE run_id = ? ORDER BY group_name, status, sensor_id""",
        (run_id,)
    ).fetchall()
    conn.close()
    result = {}
    for row in rows:
        result.setdefault(row["group_name"], {}).setdefault(row["status"], []).append(row["sensor_id"])
    return result


def fetch_sensor_live_data_for_run(run_id):
    """Return {group_name: {sensor_id: {status, data}}} for a specific run."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT group_name, sensor_id, status, data FROM sensor_results WHERE run_id = ?",
        (run_id,)
    ).fetchall()
    conn.close()
    result = {}
    for row in rows:
        result.setdefault(row["group_name"], {})[row["sensor_id"]] = {
            "status": row["status"],
            "data": json.loads(row["data"]) if row["data"] else {},
        }
    return result


def fetch_sensor_coords():
    """Return {group_name: {sensor_id: {lat, lon, name, site_code}}} — active sensors only."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT sensor_id, group_name, lat, lon, name, site_code FROM sensor_coords WHERE active=1"
    ).fetchall()
    conn.close()
    result = {}
    for r in rows:
        result.setdefault(r["group_name"], {})[r["sensor_id"]] = {
            "lat": r["lat"],
            "lon": r["lon"],
            "name": r["name"] or r["sensor_id"],
            "site_code": r["site_code"],
        }
    return result


def fetch_bt_path_coords():
    """Return {path_id: {name, coords: [[lat,lon],...]}} — active paths only."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT path_id, name, coords FROM bt_path_coords WHERE active=1"
    ).fetchall()
    conn.close()
    result = {}
    for r in rows:
        try:
            result[r["path_id"]] = {"name": r["name"], "coords": json.loads(r["coords"])}
        except (json.JSONDecodeError, TypeError):
            pass
    return result


def fetch_sensor_health_history(limit=30, live_test_names=None):
    """Return per-run health data for live sensor endpoints, newest-first.

    live_test_names: list of test_name strings to include. If omitted, all tests are returned.
    limit: number of distinct runs to cover.
    """
    conn = get_connection()
    if live_test_names:
        placeholders = ",".join("?" * len(live_test_names))
        rows = conn.execute(f"""
            SELECT r.run_id, r.run_at, tr.test_name, tr.status, tr.check_summary, tr.failure_reason
            FROM (SELECT run_id, run_at FROM runs ORDER BY run_at DESC LIMIT ?) r
            JOIN test_results tr ON tr.run_id = r.run_id
            WHERE tr.test_name IN ({placeholders})
            ORDER BY r.run_at DESC
        """, [limit] + list(live_test_names)).fetchall()
    else:
        rows = conn.execute("""
            SELECT r.run_id, r.run_at, tr.test_name, tr.status, tr.check_summary, tr.failure_reason
            FROM runs r
            JOIN test_results tr ON tr.run_id = r.run_id
            ORDER BY r.run_at DESC
            LIMIT ?
        """, (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def fetch_sensor_status_counts(limit=200, excluded=None):
    """Return {run_id: {group_name: {status: count}}} for the most recent `limit`
    runs, aggregated from per-sensor rows. This is the authoritative source for
    group health percentages — callers derive good/total from the counts instead
    of re-parsing the human-readable check_summary text.

    excluded: optional set of (group_name, sensor_id) to leave out entirely —
    e.g. sensors awaiting power or decommissioned, which aren't expected to work
    and would otherwise drag the percentages down. Filtered by (group, id) pair
    because sensor IDs are only unique within a group."""
    excluded = excluded or set()
    conn = get_connection()
    # Per-sensor rows (not pre-aggregated) so specific IDs can be excluded before
    # counting — a plain GROUP BY can't drop individual sensors.
    rows = conn.execute("""
        SELECT sr.run_id, sr.group_name, sr.sensor_id, sr.status
        FROM (SELECT run_id FROM runs ORDER BY run_at DESC LIMIT ?) r
        JOIN sensor_results sr ON sr.run_id = r.run_id
    """, (limit,)).fetchall()
    conn.close()
    result = {}
    for row in rows:
        if (row["group_name"], row["sensor_id"]) in excluded:
            continue
        grp = result.setdefault(row["run_id"], {}).setdefault(row["group_name"], {})
        grp[row["status"]] = grp.get(row["status"], 0) + 1
    return result


def fetch_sensor_ids_for_run(run_id, group_name):
    """Return the set of sensor IDs recorded for a given run and group."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT DISTINCT sensor_id FROM sensor_results WHERE run_id=? AND group_name=?",
        (run_id, group_name)
    ).fetchall()
    conn.close()
    return {r["sensor_id"] for r in rows}


def fetch_ok_streak(group_name, good_statuses, max_runs=60, excluded_ids=None):
    """How many of the most recent runs (for `group_name`) agree with the
    latest run on which sensors are passing — restricted, at each run being
    compared, to sensors that exist in *both* that run and the latest one.

    Deliberately not exact set equality: a sensor added or removed from the
    API entirely (e.g. a batch of dead BT paths deleted, or a new one
    provisioned) shouldn't reset the streak on its own — only a status
    *change* among sensors present in both runs should. Without this, simply
    deleting some already-broken sensors would make a week-old stuck
    condition look brand new, when the sensors that were actually stuck are
    still exactly as stuck as before; it just erases the evidence.

    This catches a failure mode the group's health percentage can't: a feed
    that's stuck serving the same partial subset of sensors run after run
    looks identical, on the dashboard, to one that's genuinely failing a
    fluctuating ~20% each time — the percentage alone doesn't distinguish
    "stuck" from "chronically flaky". Comparing the actual set, not just its
    size, does.

    excluded_ids: optional set of sensor_id strings to leave out entirely —
    e.g. sensors awaiting power or decommissioned. Without this, a group with
    a lot of intentionally-never-live sensors (most of VMS, at the time of
    writing) always looks "stuck" — those sensors really are permanently
    absent from the passing set, but that's expected, not a fault, and
    swamps whatever real signal exists among the sensors that are actually
    meant to be live.

    Returns (streak_len, since_run_at, current_set_size, total_sensors) —
    streak_len counts the latest run itself, so 1 means "nothing to compare
    yet" or "changed since the previous run"; since_run_at is the run_at of
    the oldest run still matching. Returns (0, None, 0, 0) if there's no
    history for this group at all."""
    excluded_ids = excluded_ids or set()
    conn = get_connection()
    rows = conn.execute("""
        SELECT sr.run_id, r.run_at, sr.sensor_id, sr.status
        FROM (SELECT run_id, run_at FROM runs ORDER BY run_at DESC LIMIT ?) r
        JOIN sensor_results sr ON sr.run_id = r.run_id
        WHERE sr.group_name = ?
        ORDER BY r.run_at DESC
    """, (max_runs, group_name)).fetchall()
    conn.close()
    if not rows:
        return 0, None, 0, 0

    runs = {}  # run_at -> {"good": set(), "total": set()}
    order = []  # run_at, most recent first
    for row in rows:
        if row["sensor_id"] in excluded_ids:
            continue
        bucket = runs.setdefault(row["run_at"], {"good": set(), "total": set()})
        if row["run_at"] not in order:
            order.append(row["run_at"])
        bucket["total"].add(row["sensor_id"])
        if row["status"] in good_statuses:
            bucket["good"].add(row["sensor_id"])
    if not order:
        return 0, None, 0, 0

    latest_run_at = order[0]
    latest = runs[latest_run_at]
    streak_len = 0
    since_run_at = latest_run_at
    for run_at in order:
        r = runs[run_at]
        shared = latest["total"] & r["total"]
        # An older run that's missing too many of today's sensors can't
        # extend the streak — most of the current population didn't exist
        # yet, so "the same sensors are stuck" isn't something it can attest
        # to. Without this, a batch of recently-added sensors (or a feed that
        # shrank from full to a small surviving subset) lets the streak walk
        # back to a `since` date from before those sensors were provisioned.
        if len(shared) < 0.8 * len(latest["total"]):
            break
        # No sensors in common at all isn't agreement, it's nothing to compare
        # — treat it as a break rather than a trivially-equal empty set.
        if not shared or (latest["good"] & shared) != (r["good"] & shared):
            break
        streak_len += 1
        since_run_at = run_at

    return streak_len, since_run_at, len(latest["good"]), len(latest["total"])


def fetch_sensor_stability():
    """Return per-sensor history: [{group_name, sensor_id, history: [{run_at, status}]}]"""
    conn = get_connection()
    rows = conn.execute(
        "SELECT group_name, sensor_id, run_at, status FROM sensor_results ORDER BY group_name, sensor_id, run_at"
    ).fetchall()
    conn.close()

    sensors = {}
    for row in rows:
        key = (row["group_name"], row["sensor_id"])
        if key not in sensors:
            sensors[key] = {"group_name": row["group_name"], "sensor_id": row["sensor_id"], "history": []}
        sensors[key]["history"].append({"run_at": row["run_at"], "status": row["status"]})
    return list(sensors.values())


def set_feed_measurement_timestamp(feed_name, measurement_timestamp):
    """Record a representative measurement_timestamp for a live feed this run
    (caller decides how — e.g. mode across all sensors). Unconditional (not
    gated behind LIVE_MODE like sensor_results.data) —
    it's a single small string per feed, not bulky per-sensor data. Drives the
    dashboard note's auto-computed "ongoing Xd" duration with no manual date
    entry: report.py just reads whatever was last stored here."""
    if not measurement_timestamp:
        return
    conn = get_connection()
    conn.execute(
        "INSERT INTO feed_state (feed_name, measurement_timestamp, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(feed_name) DO UPDATE SET measurement_timestamp=excluded.measurement_timestamp, updated_at=excluded.updated_at",
        (feed_name, measurement_timestamp, datetime.now(timezone.utc).isoformat())
    )
    conn.commit()
    conn.close()


def get_feed_measurement_timestamp(feed_name):
    conn = get_connection()
    row = conn.execute(
        "SELECT measurement_timestamp FROM feed_state WHERE feed_name = ?", (feed_name,)
    ).fetchone()
    conn.close()
    return row["measurement_timestamp"] if row else None


def upsert_bt_path_timestamps(ts_map):
    """Record each path's own measurement_timestamp, carried forward run to
    run. Only paths present in ts_map (i.e. ones that actually reported a
    timestamp this run) get overwritten — a path that drops the timestamp
    field entirely keeps whatever was last recorded here instead of losing
    its history, which is exactly the point: see fetch_bt_path_timestamps."""
    if not ts_map:
        return
    conn = get_connection()
    conn.executemany(
        "INSERT INTO bt_path_last_ts (path_id, measurement_timestamp) VALUES (?,?) "
        "ON CONFLICT(path_id) DO UPDATE SET measurement_timestamp=excluded.measurement_timestamp",
        list(ts_map.items())
    )
    conn.commit()
    conn.close()


def fetch_bt_path_timestamps(path_ids):
    """{path_id: last-known measurement_timestamp} for the given ids — a path
    with no timestamp in the current run's response still returns its last
    recorded one here, so a silently-dropped field counts toward staleness
    instead of vanishing from consideration entirely."""
    if not path_ids:
        return {}
    conn = get_connection()
    placeholders = ",".join("?" * len(path_ids))
    rows = conn.execute(
        f"SELECT path_id, measurement_timestamp FROM bt_path_last_ts WHERE path_id IN ({placeholders})",
        list(path_ids)
    ).fetchall()
    conn.close()
    return {r["path_id"]: r["measurement_timestamp"] for r in rows}
