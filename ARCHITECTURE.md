# Architecture — how `main` actually works

This is a from-the-ground-up walkthrough of the codebase on `main`, for someone
picking up the project cold. It complements `README.md` (which documents the
*feature set*) by explaining the *mechanics* — what calls what, what's stored
where, and why.

---

## 1. The big picture

Every 6 hours, a GitHub Actions workflow runs `runner/run_tests.py`, which:

1. Hits every SWARCO DATEX II API endpoint listed in `config/endpoints.yaml`.
2. Records pass/fail + parsed sensor detail into `results/history.db` (SQLite).
3. Calls `runner/report.py` to regenerate `reports/latest.html` from the DB.

The workflow then also runs `runner/bt_paths_map.py --publish` (geometry only
— see §6b) and commits the DB, the dashboard HTML, and `docs/bt-paths-map.html`
back to the repo, so GitHub Pages serves the latest dashboard and BT paths map
and the DB carries full history forward.

A second workflow runs `runner/digest.py` every Monday, reading the same DB to
email a weekly summary.

Separately, and *not* part of the automated run, `runner/qa.py` /
`runner/update_projects.py` let a human match sensors to an external
ownership spreadsheet and persist that
mapping into the DB, so the dashboard can show who owns each sensor without
ever reading the spreadsheet directly.

```
                 ┌─────────────────────┐
  every 6h  ───▶ │   run_tests.py      │
  (GH Actions)   │  - hits SWARCO API  │
                 │  - writes DB        │
                 │  - calls report.py  │
                 └─────────┬───────────┘
                           │
                           ▼
                 results/history.db  ◀──────── update_projects.py
                    (SQLite, committed)         (manual, offline,
                           │                     reads QA Locations.xlsx)
                           ▼
                 reports/latest.html + docs/bt-paths-map.html
                 (committed → GitHub Pages)

  every Monday ──▶ digest.py  ── reads DB ──▶ emails weekly summary
```

---

## 2. Configuration files (the "no code change" layer)

Two YAML files drive almost everything so that adding a sensor group or
renaming a panel doesn't require touching Python.

### `config/endpoints.yaml`

Defines every API endpoint to test, grouped under `groups: → name`. Each
endpoint entry can declare:

- `checks` — list of check function names (see `runner/tests.py`) run against
  the response body.
- `health_check` — which check produces a per-sensor health percentage (used
  by the dashboard's group cards and trend chart).
- `sensor_group` — store this endpoint's per-sensor results under a different
  group name than its parent (e.g. `Bluetooth Paths Live (FCD)` lives under
  the `Bluetooth` group in the config, but its sensor rows are tagged
  `"Bluetooth Paths"` so they get their own map layer/trend line).
- `coords_extract` — which coordinate-extraction function to run against the
  *inventory* endpoint's response (`measurement_site`, `vms`, or `bt_paths`).

### `config/ui_labels.yaml`

Cosmetic layer: panel titles, per-group display name/color/icon/map-layer-key,
and the staleness-warning threshold. `runner/report.py` reads this into
`GROUP_META` at import time and drives colors, icons, and column headers off
it — nothing about a group's visual identity is hardcoded in Python.

**Five unrelated checks all answer some version of "is this still
current?" — don't conflate them:**
1. `feed_freshness` check (`runner/tests.py`) — is the outer DATEX II
   `publicationTime` envelope recent (default 5 min)? This only proves the
   API responded just now, not that the data inside is new.
2. `staleness_threshold_hours` here in `ui_labels.yaml` (default 9h) — is the
   *whole scheduled run* overdue? Drives a dashboard banner if `run_tests.py`
   hasn't executed recently at all.
3. `bt_paths_speed_and_traveltime`'s per-path `stale_hours`, and
   `vms_controller_status`'s per-controller `stale_hours`
   (`DEFAULT_STALE_HOURS`/`DEFAULT_VMS_STALE_HOURS` in `runner/tests.py`,
   30 min for BT paths, 1h for VMS) — is *this specific record's* own
   timestamp recent?
   A feed can pass #1 and #2 (API is up, runs are happening on schedule) while
   every individual record inside is a frozen snapshot — which is exactly
   what happened and went unnoticed for weeks (§3).
4. The **stuck** badge (`report._stuck_badge_html`, `db.fetch_ok_streak`;
   §6) — has a group's pass/fail picture stopped changing from run to run?
   Catches a feed that is up, fresh-stamped and still wrong: the same
   sensors failing (total) or the same subset passing (partial) run after
   run.
5. The **snapshot age** in the dashboard header — page age only, ticked by
   inline JS from the moment the report was generated. It makes no claim
   about the feed.

### `config/projects.csv`

Maps a project/contractor name to an accountability level:
`supported` (failures are actionable) or `out_of_support` (contract has
ended, failures are expected and shown separately, not chased).

---

## 3. The test run (`runner/run_tests.py`)

`run_all()` is the entry point:

1. Reads `BASE_URL`/`SWARCO` from environment (GitHub Secrets in CI, `.env`
   locally via `run.bat`).
2. Loops every group → every endpoint in `endpoints.yaml`.
3. For each endpoint, `run_single()`:
   - GETs the URL, with one retry on timeout/error.
   - Checks HTTP status and response time against configured limits.
   - Runs each named check function from `runner/tests.py`'s `REGISTRY` against
     the raw response text.
   - A check can return `sensors` (a `{sensor_id: status}` dict) and, in
     `LIVE_MODE`, `measurements` (raw per-sensor data) — these get persisted
     per-sensor, not just as one pass/fail per endpoint.
4. Every result is written via `db.insert_result()` (one row per endpoint per
   run in `test_results`) and, for endpoints with sensor detail,
   `db.insert_sensor_result()` (one row per sensor per run in `sensor_results`).
5. If the endpoint was an *inventory* feed (`coords_extract` set) and it
   passed, `_process_coords()` extracts lat/lon via `runner/geo.py` and
   upserts them into `sensor_coords` / `bt_path_coords`, then **retires**
   (marks `active=0`) any previously-known sensor that's no longer in the
   feed. This retire-on-absence step only fires on a *passing* inventory
   fetch — a failed/empty fetch must never be mistaken for "all sensors
   removed."
6. The `runs` row itself is written **before** step 2 even starts —
   `db.insert_run()` inserts it with zero totals right at the top of
   `run_all()`, and `db.update_run_totals()` fills in the real counts once
   every endpoint has been processed. This means `test_results`/
   `sensor_results` rows always have a real parent `runs` row to point at:
   if the process dies partway through (a manual interrupt, a runner kill),
   those child rows survive as part of a genuine, if incomplete, run instead
   of becoming orphans with no matching `runs` row.
7. `report.generate_report()` is called to regenerate the HTML dashboard from
   whatever is now in the DB.
8. Process exits non-zero if anything failed/errored — this fails the GitHub
   Actions job (visible in the Actions tab) without blocking the commit step
   (`if: always()` in the workflow).

### Check functions (`runner/tests.py`)

Each check parses SWARCO's DATEX II XML and returns
`{"passed": bool, "detail": str, "sensors": {...}, "measurements": {...}}`.
The two that matter most for per-sensor health:

- `vms_controller_status` — walks `vmsControllerStatus` elements, classifies
  each as `working` / `not_working` / `no_status` based on the
  `workingStatus` field, or `stale` if `statusUpdateTime` is older than
  `DEFAULT_VMS_STALE_HOURS` (default 1h) regardless of what `workingStatus`
  says — same reasoning as the BT staleness check below: a controller stuck
  re-reporting an old "working" is a false all-clear, and one stuck on an old
  "notWorking" means we no longer actually know its current state either.
  `statusUpdateTime` is naive local time in the raw feed (no UTC offset,
  unlike the sibling `publicationTime`) — parsed against `stability.CYPRUS_TZ`
  (DST-aware), not assumed to be UTC.
- `sensor_speed_status` — walks `siteMeasurements` (Traffic Detection),
  classifies each as `working` / `no_traffic` (speed=0) / `malfunctioning`
  (speed=-1) / `no_measurement` (missing).
- `bt_paths_speed_and_traveltime` — walks predefined BT paths, classifies each
  as `ok` / `failing` (no `obs_speed`/`obs_t_time`) / `stale` (has data, but
  `measurement_timestamp` is older than `DEFAULT_STALE_HOURS`, default 30 min).
  The two failure reasons are kept as distinct status strings — not merged
  into one `failing` — specifically so the dashboard card and the underlying
  fault-age tracking can tell "sensor isn't reporting" apart from "the whole
  live-computation pipeline stopped producing new measurements but keeps
  re-serving the last snapshot," which is a real outage this check exists to
  catch (found once already: 419/431 paths frozen on a single timestamp for
  weeks, undetected because the old version only checked `> 0`, never *when*).
  Neither `failing` nor `stale` is in `stability.GOOD_STATUSES`, so both count
  against the group's health % the same way.

Both return a `sensors_map` used by `run_tests.py` to populate `sensor_results`
— the authoritative record every health number is computed from. They also bake
a human-readable summary string (e.g. `"Working: 4 | Not working: 32 — IDs: 12,
14, ... | No status: 7 — 17, 21..."`) into `check_summary`, but that string is
for **display only** (the group-card detail breakdowns). No percentage is ever
derived from it — see §6.

`REGISTRY` at the bottom of the file maps check names (as used in
`endpoints.yaml`) to these functions.

---

## 4. Coordinate extraction (`runner/geo.py`)

Three extractor functions pull lat/lon out of DATEX II inventory XML:

- `extract_measurement_site_coords` — Traffic Detection loops and Bluetooth
  sites (`measurementSiteRecord` → `pointCoordinates`).
- `extract_vms_coords` — VMS controllers.
- `extract_bt_path_coords` — predefined Bluetooth paths, which are polylines
  (multiple coordinate pairs, GML geometry) rather than single points.

These feed `sensor_coords` (points, used for the map markers and QA matching)
and `bt_path_coords` (polylines, used to draw path lines on the map).

All three extractors fall back to the site/controller/path **ID** as the
`name` whenever the API's name element is missing *or* present-but-empty
(`<value lang="en-US"/>` with no text) — the latter happens for a real subset
of predefined BT paths and is easy to miss with a naive `is not None` check,
since the element exists, it's just empty.

---

## 5. The database (`runner/db.py`)

SQLite file at `results/history.db`, committed to git after every run (this
is intentional — the DB *is* the deployment artifact that carries state
between CI runs, since GitHub Actions runners are stateless).

`get_connection()` is called by every script that touches the DB (not just
`run_tests.py`) and runs the full `CREATE TABLE IF NOT EXISTS` schema plus
`_migrate()` on every connection — so any script, run in any order, always
sees an up-to-date schema. Migrations are additive and idempotent
(`ALTER TABLE ... ADD COLUMN` guarded by `_has_column` checks) — never destructive.

| Table | Grain | Purpose |
|---|---|---|
| `runs` | one row per run | timestamp + pass/fail/error totals |
| `test_results` | one row per endpoint per run | status, HTTP code, timing, `check_summary` text |
| `sensor_results` | one row per sensor per run. A **view** over the compact tables `sr_obs` (two integers, a status code and optional `data`), `sr_run`, `sr_sensor` and `sr_status`; inserts and re-keying updates go through triggers, so code reads and writes it like a table. The compact layout keeps `history.db` around 15 MB instead of 82 MB for the same history; an old-style table is converted automatically the first time the database is opened | `status` (e.g. `working`/`not_working`), optional `data` JSON (LIVE_MODE only) |
| `sensor_coords` | one row per sensor (latest) | lat/lon/name/site_code, `active` flag, `last_seen` |
| `bt_path_coords` | one row per BT path (latest) | polyline coordinates as JSON, `active` flag |
| `sensor_projects` | one row per sensor | `project`, `source` (`matched`/`colocated`), `commissioning` (`active`/`not_electrified`/`decommissioned`) |
| `feed_state` | one row per live feed | the feed's representative `measurement_timestamp` (mode across its records), used to work out how long its data has been frozen |
| `bt_path_last_ts` | one row per BT path | the path's last reported `measurement_timestamp`, carried forward across runs so a path that stops sending one still counts as stale instead of dropping out of the calculation |

Key distinction: `sensor_results` is the **authoritative per-sensor, per-run
history** — every stability calculation that needs to be *correct* (not just
a fast approximation) should read from here, not from `test_results.check_summary`
text (see the pitfall in §6).

`db.py` exposes fetch helpers used throughout `report.py` and `digest.py`:
`fetch_sensor_stability()` (full per-sensor history), `fetch_sensor_projects()`
(ownership + commissioning), `fetch_sensor_coords()` / `fetch_bt_path_coords()`
(for the map), `fetch_sensor_health_history()` (per-run health % text, used
for the trend chart), and others.

---

## 6. The dashboard (`runner/report.py`)

`generate_report()` is the single entry point. It:

1. Loads config (`GROUP_META` from `ui_labels.yaml`, `HEALTH_ENDPOINTS`/
   `SENSOR_CHECKS` derived from `endpoints.yaml`).
2. Pulls everything it needs from the DB in one pass (runs, latest results,
   sensor stability history, sensor coords/paths, sensor→project mapping).
3. Builds every panel as an HTML string and assembles them into one page —
   there is no client-side data fetching; the page is fully static once
   generated, aside from small inline `<script>` blocks for interactivity
   (map, search/sort/filter on the stability table, chart zoom/pan).

### Everything numeric comes from `sensor_results`

Every health number on the dashboard is derived from the per-sensor, per-run
rows in `sensor_results` — never from re-parsing the human-readable
`check_summary` text that `tests.py` wrote. Two shapes of the same source:

- **Group-level, per run** — `db.fetch_sensor_status_counts()` aggregates
  `{run_id: {group: {status: count}}}`; `_pct_from_counts()` turns that into a
  percentage (`good / total`, `GOOD_STATUSES = {"working", "ok"}`). Feeds the
  System Overview badges and the Health Trend chart.
- **Per-sensor history** — `db.fetch_sensor_stability()` returns each sensor's
  full status history. Feeds the stability tier, the sparkline, and the current
  fault age.

Commissioning-excluded sensors (awaiting power / decommissioned) must not count
against a group's health, and they are removed **by `(group, sensor_id)`**
before counting — `fetch_sensor_status_counts(excluded=...)`. Excluding by a
*count* rather than by ID was a real bug: because the number of genuinely-active
VMS fluctuated near the excluded count, the denominator kept collapsing to equal
`working`, silently forcing every run to 100% and erasing a real outage.

`check_summary` survives only for **display**: the group-card detail breakdowns
(`parse_vms_detail` / `parse_bt_detail` / `parse_sensor_detail`) and
`_humanize_failure`. Nothing that produces a percentage reads it. Reintroducing
a regex over that string to compute a number would be a regression — it is an
implicit, untested contract with `tests.py`'s message wording.

### Base map

Every map in the project (the dashboard, the BT paths map, and the QA reports)
uses the same base map: **OpenFreeMap** vector tiles drawn with
MapLibre inside Leaflet (`L.maplibreGL`), always in the light `liberty` style
whatever the page theme (the Dark/Light buttons change the page, not the map).
It needs no API key and, unlike `tile.openstreetmap.org` and CARTO, also
works from a page opened from disk. Two details are easy to trip over: the plugin
throws unless the map's max zoom is set first (`map.setMaxZoom(19)`), and it needs
the map to have a view before the layer is added. The dashboard keeps one extra
option, a Satellite base layer (Esri World Imagery, plain raster tiles).

### Panels, top to bottom

- **System Overview** — one card per group. `group_status_card()` computes
  `min_health_pct` across that group's checks (from the latest run's status
  counts) and picks a status word: `Operational` (≥90%), `Deteriorated` (≥80%,
  i.e. `HEALTH_WARNING_PCT`), or `Feed issue`/`Degraded` if the endpoint itself
  failed regardless of sensor %. `_live_total()` subtracts commissioning-
  excluded counts from the "X/Y working" display (clamped to never show
  working > total — a display-only safety clamp, not used for the percentage).
- **Sensor Map** — Leaflet.js, built from `_build_map_sensor_list()` (points)
  and `bt_path_coords` (polylines). Marker color encodes status; commissioning-
  excluded sensors render grey regardless of last status. Historical playback
  scrubs through the last 30 runs, sorted by the raw ISO timestamp (sorting the
  formatted `dd/mm/yy` label instead put 01/07 before 30/06). Client-side
  controls (all in the map's inline `<script>`): a **contract filter** (isolates
  one contract's markers — each marker carries `_contract`; paths belong to no
  contract so any contract selection hides them), a **hide-not-live** toggle
  (`_notLive`), a **Streets/Satellite** base-layer swap, and a **full-screen**
  button. Full screen targets a wrapper (`#mapFsWrap`) around *both* the toolbars
  and the map, laid out flex-column, so the controls stay usable at full size —
  not just the map canvas. Each point pop-up carries a **View history →** link
  (`jumpToStability()`) that opens the Sensor Stability panel and that sensor's
  trend row.
- **Sensors Health Trend** — one line per group, `_build_chart_data()` +
  `_build_health_by_run()`, from the per-run status counts above.
- **Sensors by contract** — `build_contract_summary_html()` over
  `stability.contract_census()`: every contract (plus a *No maintenance plan*
  bucket) with Total / Working / Faults / Not-live counts, so a fully-healthy
  contract stays visible — the old "Attention needed" panel only showed
  contracts that had a live fault, hiding e.g. a contractor whose whole fleet is
  awaiting power. **Faults** uses `stability.windowed_fail()` — a *persistent*
  problem, failed ≥80% of the last 20 runs (`ATTENTION_FAIL_RATIO` /
  `ATTENTION_WINDOW_RUNS`) — not merely `history[-1]` bad, so a one-cycle blip
  doesn't count. Rows with faults expand to the failing sensors (display name,
  recent fail count, and current fault age from `current_state()`). Out-of-support
  contracts show faults neutrally (expected, not actionable); commissioning-
  excluded sensors count as *Not live*, never faults. The same `contract_census()`
  feeds the weekly digest (§9), so the two never disagree.
- **Sensor Stability** — per-sensor table driven by `fetch_sensor_stability()`,
  one row per sensor with a **Current state** cell (`current_state()`: Working /
  Down Nd / Never worked), a 20-run sparkline, the **lifetime** stability tier
  (`tier_for_counts()`), and the project owner.
- **Run History** — last 30 runs, one row each, per-group % + overall API
  response status.

The page header also carries a **snapshot line** ("Snapshot from … (N ago)"):
the report is static, so an inline script ticks the age forward every minute
from the generation time. Separate from it, `#stale-banner` appears when the
last run is older than `staleness_threshold_hours` — the monitor itself has
stopped running.

### Stuck detection (`_stuck_badge_html`, `db.fetch_ok_streak`)

A health percentage can't tell a flickering group from a frozen one, and a
feed can pass every freshness check while the same sensors fail (or pass)
forever. `fetch_ok_streak()` walks back from the latest run and counts how
many consecutive runs had the *same* set of passing sensors; the System
Overview card shows a `stuck <duration>` badge next to the three checks it is
wired into (Traffic Detection speed status, VMS controller status, BT paths).

- **Two cases, two thresholds.** *Total* — zero sensors passing — fires after
  `_STUCK_TOTAL_RUNS` (2), since there is no subset to fingerprint, only a
  duration. *Partial* — a non-empty subset passing, the rest never — needs
  `_STUCK_PARTIAL_RUNS` (4), because a single repeat proves nothing. A group
  that is 100% healthy never shows a badge.
- **Only shared sensors are compared.** Each earlier run is compared with the
  latest *on the sensors both contain*, not by exact set equality. Exact
  equality reset the streak whenever a sensor was added to or removed from the
  API — including deleting paths that were already failing — and hid a real
  week-long outage.
- **Overlap guard.** A run is only comparable if it shares at least 80% of the
  latest run's sensors; otherwise the streak ends there, so a mostly different
  population can't push the "since" date further back than the truth.
- **Commissioning exclusions apply.** Awaiting-power / decommissioned sensors
  are removed by ID before counting. Without that, a group that is mostly
  not-yet-live (most of VMS) looks permanently stuck.
- **Lookback** is 400 runs (~100 days at 6-hourly), so a multi-week stall isn't
  truncated and reported as shorter than it is.

---

## 6a. The BT paths review tool (`runner/bt_paths_map.py`)

A separate, standalone generator — not part of the daily test run — for
manually auditing the hundreds of legacy Bluetooth travel-time paths (built up
over 10 years, many overlapping or duplicated). It reads `bt_path_coords` and the
Bluetooth `sensor_coords` straight from the DB and renders a self-contained
Leaflet map with no other groups and no health data.

- **Duplicate detection** (`find_duplicate_groups`) — paths sharing the same
  name are compared by status-history match percentage; a near-100% match is
  auto-collapsed to one entry (the rest noted in the console output), a
  partial match is left for manual review (flagged in the UI, not collapsed).
  `--show-duplicates` disables collapsing entirely, for eyeballing every
  registration before deciding what to retire from the API. It's also run a
  second time purely on **geometry** (`_find_geometric_duplicate_groups`),
  to catch duplicates that don't share a name (including named-vs-unnamed
  pairs) — this geometric pass excludes any path whose name matches the
  `A->B` reversed-direction pattern below, since that pair is intentionally
  a duplicate-looking case the reversed-direction check owns instead.
- **Reversed-direction check** (`find_reversed_direction_pairs`) — every pair
  of paths named `A->B` / `B->A` (regex `_REVERSED_NAME_RE`) has its saved
  start/end coordinates compared to tell a properly mirrored pair from one
  where the "reverse" registration actually saved the same direction as the
  forward one (a real backend defect — see the API investigation that
  motivated this check). Classified `bug` / `ok` / `ambiguous` using
  independent per-endpoint distance thresholds (`REVERSED_CHECK_ENDPOINT_M`
  = 150m to count as "matches", `REVERSED_CHECK_CLEAR_M` = 300m the other
  pairing must clear to rule it out) rather than a single summed-distance
  threshold, which under-caught same-direction bugs on longer paths. Only
  paths whose name fits the `A->B` pattern are eligible — paths with empty
  or non-conforming names (even after the ID fallback above) are invisible
  to this check and rely on the geometric duplicate pass instead.
- **Overlap detection** — point-to-polyline distance checks flag paths whose
  lines run suspiciously close together; clicking a line or endpoint marker
  cycles through the overlapping candidates in place, bolding whichever one is
  currently selected.
- **Reviewer findings persist client-side only** — flagging a path OK/problem
  and any note is kept in the browser's `localStorage` (key `btPathFlags`),
  never sent anywhere. This means findings are per-browser/per-machine and
  are lost on a fresh profile — the **CSV export/import** buttons exist
  specifically so a reviewer can back up their findings or hand them to
  someone else, merging by path ID without wiping entries that aren't in the file. Flags
  for paths no longer present in the API (retired/removed) are silently
  pruned on load rather than lingering as orphaned entries.
- **Cycling scope** — Prev/Next normally step through all paths alphabetically;
  opening the flagged-paths list forces cycling to be scoped to just that list
  (otherwise "next" is nearly useless — the next alphabetical path can be
  anywhere on the map).

**Control Room app (`tools/control_room.py`, `control_room.bat`).** A stdlib
`http.server` bound to `127.0.0.1` that serves this same page, built per request with
`build_html(..., server_mode=True)` (inputs from `analyse_paths()`). Server mode only
swaps in three JS fragments: flags load from / save to `GET|PUT /api/review`
(`results/path_review.json`) instead of localStorage, and a *Review & delete…* dialog
calls `POST /api/delete`. Delete is a two-step flow: a dry run returns the deletable ids
(flagged **and** present in the DB) plus a single-use token bound to that exact list; a
live call needs the token and the literal `YES`, then posts to the SWARCO delete
address (`CONTROL_ROOM_DELETE_URL` in the git-ignored `.env`, never in the code) per id (stops at the first failure) and appends every result to
`results/delete_log.csv`. Cross-origin writes are refused. Delete is opt-in per PC: `allow_delete_setting()` is true
only with `CONTROL_ROOM_ALLOW_DELETE=1` in the environment or the git-ignored `.env`;
otherwise the page omits the button (`build_html(..., allow_delete=False)`), the shell shows
a *Read-only* badge and `/api/delete` answers 403 for dry runs and live calls alike. Every server-mode fragment
is empty by default, so the standalone and published pages are byte-for-byte
unchanged (`tests/test_control_room.py` checks the markers are absent).
The app also serves `/sensors/<group>` (groups and match radii read from
`update_projects.GROUPS`): `qa.load_api_sensors` + `load_reference` + `match_sensors` →
`qa.generate_html`, with a view switcher injected. Read-only — it deliberately skips the
`upsert_sensor_projects` write that `qa.py`'s CLI does.
The Bluetooth sensor page also carries a *triangulation* panel (`runner/bt_sensor_suspects.py`, injected by
`build_sensor_page`): path end → sensor (name's site code must be within 250 m of the end, else `mismatch`;
no usable name → nearest clear sensor within 100 m); path state from the newest 20 *healthy* runs (a run with
< 50% ok paths is a feed outage and ignored) via `bt_data_quality.classify_path`; a working or unrealistic-speed
path proves both end sensors alive; verdicts `faulty_high` (no working path, ≥ 2 failing paths to proven-alive
sensors), `faulty_likely`, `path_problem` (has working and failing paths), `explained` (its failing paths end at a
faulty_high sensor), `working`, `no_evidence`. Pure functions, constants at the top of the module.
The Paths map's sensor popups fetch `GET /api/sensor?id=` (`Server.sensor_details`, read from the cached Bluetooth page's
`apiMarkers` and triangulation data) in server mode only. Run ids are random UUIDs, so runs are ordered by `run_at`.
The **Wiring** tab (`/wiring`, `build_wiring_page`) compares OMNIA's configured nodes with the API sensors and drawn paths:
`runner/omnia_fetch.py` GETs the node list and the path list one request at a time with retries (Web Mercator
node coordinates converted to degrees) into `results/omnia_snapshot.json` (git-ignored; the addresses come from `.env`, never from the code);
`runner/bt_wiring.py` is pure (`match_nodes`: exact case-sensitive name, duplicate names resolved by location within 15 m;
`check_paths`: drawn end vs node 150 m / 500 m, swapped, wrong node via `bt_sensor_suspects.resolve_endpoint`, ...).
`Server.wiring()` caches on the snapshot and database mtimes; `GET /api/wiring?path=` feeds the inspector line,
`POST /api/wiring/fetch` (same-origin) refreshes the snapshot, and `/api/sensor` adds the node/path summary.
`runner/omnia_nodes_map.py` is the stand-alone sibling: `build_html(snapshot, sensors)` -> one Leaflet page (OpenFreeMap basemap, node/sensor layers) written to `reports/omnia_nodes_map.html` (git-ignored); no Control Room involved.
**Bulk edit** (`runner/omnia_edit.py`, the only code that writes to OMNIA): `plan_edits` builds the preview (old/new per path, refusing
anything OMNIA would reject), `apply_items` POSTs the update address one path at a time (all four of speedMin, speedMax,
idLogicalNodeStart, idLogicalNodeEnd are required - found by trying it on a test path - and the current pathName is always
resent because omitting it makes OMNIA rebuild the name), `undo_items` reads the last batch from the log. Renames use their own
address and log: `plan_renames` / `apply_renames` / `undo_renames` send only the id and the new name, and `verify_renames` re-reads
OMNIA afterwards because the answer text of that call is not relied on. `plan_combined` / `apply_combined` do speeds, nodes and
name in one round (the single *Preview changes* button): the standard name is built from the nodes the path will have after
the edit via `name_for`, a path that changes both goes out as one call to the edit address with the new name in it, a
rename-only path uses the rename address, and both logs get the same batch id (kind `combined` in the plan/apply tokens). In `tools/control_room.py`:
`POST /api/edit/plan` (reads OMNIA live, sends nothing, returns a single-use token) and `POST /api/edit/apply` (needs
`CONTROL_ROOM_ALLOW_EDIT`, the typed YES, the token, and re-reads OMNIA to refuse paths edited since the preview).
**Reverse preview** (`runner/omnia_reverse.py`, `POST /api/reverse/plan`): read-only. the arcs call (`iPathId=`) gives a path's
arc chain (each arc has a direction code arrowN: 0 east, counter-clockwise in 45 degree steps). At the forward path's two ends
(the drawn route's first/last point, or estimated from the first/last arc) the nearest-arcs call (`x=lon&y=lat`) lists nearby arcs;
`end_candidates` keeps the opposite direction (code + 4) and scores how well the arc starts/finishes at that point
(|distance to its centre - half its length|, within 30 m). The route calculation with just the two end arcs returns OMNIA's own
route (it saves nothing), and `check_reverse` accepts it only within 10% of the forward length and with both ends in place.
Passing items (also not `duplicate_of` an existing path) get a single-use token; `POST /api/reverse/apply` (allow-edit switch,
typed YES, token) re-reads OMNIA and calls `create_reverse` per path: the new-id call (refused if the id is already in the live
list, so nothing is overwritten) -> the build call (the two end arcs, flipped name) -> the path's arcs read back must equal the previewed
route -> the edit call with the forward speeds and nodes swapped. Stops at the first failure; `results/omnia_create_log.csv`.
**Local Live tab** (`/live`, `runner/live_local.py`): the published Live page's data now comes from `report.live_page_ctx` (shared by
`_write_live_page` and the Control Room); `live_local.build` gathers the same inputs from the database, calls it, and only when
`QA Locations.xlsx` exists adds `attention.add_projects` (the contract of each Bluetooth sensor and, per path, of its two end sensors;
VMS already carries its own) and switches `show_projects` on, which is what makes `live_ui`'s `projOf` print Contract lines. The published
build never calls `add_projects`, so no project name can reach the public page from this path. `stale_note` compares the workbook's
modified time with the newest `sensor_projects.updated_at`. The page is cached on the database and workbook mtimes.
**Routes tab** (`/routes`, `tools/routes_page.py`, `runner/route_times.py`): `build_network` joins the saved OMNIA snapshot (path -> start/end
node) with the drawn geometry; nodes with the same name within 100 m share a site id (look-alike nodes), and drawn paths without nodes are
listed as unlinked. `live_times` reads the public live feed (`/api/routes/*` fetch it server-side, kept 30 s) and counts a reading only when
speed >= 0 and travel time > 0. `chain_total` adds picked paths and reports non-joining or unread legs; `fastest` is Dijkstra over
paths with a reading only, alternatives found by forbidding each path of the best route in turn, and when no timed route exists it names
the unread paths that would complete one. `find_gaps` (Gaps mode, `/api/routes/gaps`) runs one length-only Dijkstra per site
(`_all_from`) over *places* (`_places`: sites within `same_m`, default 150 m, are merged, since a replacement sensor beside an old one is not
a neighbour) and reports pairs within the radius whose chain is `min_ratio` times the straight line or missing, by the worse direction.
All pure functions; the page only draws.
**Speed of the Control Room's tabs:** reading the 150 newest runs (`bt_sensor_suspects.load_run_statuses`, about 2 s on the real database)
is shared by the Live, Bluetooth sensors and Site visits tabs, so it is remembered per database version (file path, modified time and
size) and each caller gets its own copy; an in-memory database is never remembered. The read itself (`_recent_rows`) takes a cut-off time
a margin of 20 runs back from the small `runs` table and reads only the rows from then on through the existing (group, sensor,
run_at) index, then picks the newest runs exactly as the plain scan (`_scan_rows`, kept as the fallback for a database with no `runs`
table) does: 0.14 s instead of 2.2 s on the real database, with identical rows (a test compares them on awkward cases). The server prepares every tab in a background thread at start (`Server.warm`: Paths, Live, Wiring, Routes, the sensor tabs, then Site
visits), each through the same call its own request uses, and keeps one lock per page (`Server.lock`) instead of one for everything, so
a click on a tab that is still being built waits only for that tab (a second request for the same page waits for the first build and
shares it). `db.get_connection` applies the schema under a lock so two threads opening the first connection cannot both migrate.
`bt_paths_map._overlap_fraction` (the "running
alongside" test behind path colours and duplicate detection) skips pairs that are further apart than the threshold in latitude or
longitude before working out the exact distance; it gives the same answers as the plain test (a test compares them).

**Popup sentence** (`runner/sensor_status.py`, pure): `qa.load_api_sensors` now also reads each sensor's run history and merges
`history_fields()` (current state, fault age, last status, 20-run window, lifetime tier, all taken from `stability.py`) into the
sensor dict; `generate_html` turns each sensor into `status_sentence()` -> `status` + `tone` in `apiMarkers`, and the popup
leads with it. `Server.sensor_details` passes `status`/`tone` to the Paths map's sensor popups. Sentences never contain the
text `ID:` (the note box finds the sensor id by it).

**Site visits** (`/visits`, `runner/site_visits.py`, pure): `visit_inputs()` in the app runs the same matching as the sensor tabs for
every group (plus the Bluetooth verdicts), cached on the `history.db` and `QA Locations.xlsx` mtimes; the notes are read per request.
`collect_items` turns that into things to check, `group_stops` merges what is within 150 m, `plan` assigns stops to the nearest area
centre, orders them (nearest neighbour then 2-opt, straight-line, open route from the area centre) and cuts them into days;
All issues view: `visit_plan` also returns every item before the kind/group filters and before visited items are hidden; the page
gets it as `D.issues` and filters it in the browser (`onK` reasons, `onG` groups, `incDone`, a search box), drawing the overview
table, the list and an `iLayer` of dots, so no request and no replanning happens; `planCode` (from `D.days`) says which stop of the
current plan an issue is on.
Review views: `review_rows(groups, notes, visits)` (pure) lists every note and every saved visit as one row per sensor or spreadsheet
row, independent of the plan's filters and of whether the item is still a candidate; the page gets it as `D.review` and the *View*
buttons only switch what is drawn (the plan's markers live in one `planLayer`, the review's in `rvLayer`), so switching never
reloads or replans.
Reasoning for colleagues: `collect_items` gives each item `why` (one evidence sentence per reason, with the real numbers) and `status`
(the `sensor_status` sentence, computed in `visit_inputs`); `explanation()` is the rules table, the steps from list to days and the
"not flagged" list, built from the module's constants; `plan` stamps each stop with `leg_km`. The tab, the Excel sheet (a column and
Read me sections), the KML and the phone page all show them.
`plan(..., start=(lat, lon, name))` makes every day begin at the office: ordering, the km and the Google links start from it, and
what is left of an area is ordered again from it for the next day; `visit_start_setting` reads `CONTROL_ROOM_VISIT_START` from the
git-ignored `.env`. `mobile_html` is the phone page: one self-contained file (no external scripts, styles or tiles), a fixed JSON
payload plus plain JS, answers in the phone's `localStorage` keyed by a hash of the stop keys, results as a CSV in the field
sheet's columns (`MOBILE_HEAD`; the 'lat, lon' typed into GPS lat is split by the import). The server never listens beyond
127.0.0.1, which is why the phone page is a saved file and not a link.
`write_field_sheet` (openpyxl: a sheet per day, drop-downs, hyperlinks, hidden `Key`/position columns) and `to_kml` are the exports,
written by `POST /api/visits/save` (the server builds the file; the page only names the filters). Google Maps links carry at most
10 points each, their waypoint limit. Findings: each item has a stable key (`<group slug>|api|<sensor id>` or
`<slug>|ref|<lat,lon>|<name>`) carried in the sheet's hidden `Key` column; `read_findings` reads a filled-in sheet back by header
(any order, any sheet; also a CSV), `build_entries` keeps rows with an answer, `finding_action` says what each means. `POST
/api/visits/import` is two steps like the OMNIA edits: `pick` (the server shows an Open dialog, so the page never names a path; it
reads the file and returns a preview and a single-use token, nothing saved) and `apply` (saves to `results/site_visits.json`,
optionally appends a dated line to each sensor's note). `POST /api/visits/mark` marks one item by hand. `visit_plan` hides
visited items unless `done=1`.
Built pages are cached in the server keyed by `results/history.db` mtime (warmed in a
thread at start-up; `?refresh=1` forces a rebuild). `/` is a small shell page (tab bar + one iframe per view, all kept loaded); the map itself is
served at `/map`. The shell exposes `crShow(tab, {path|lat,lon})`, which the pages inside
the frames call to switch tab; it focuses a path through `crFocusPath` / `crFocusLoc` on the
map frame, so the map is never reloaded. The tab bar's Refresh fetches the tab's URL with
`?refresh=1` and reloads that frame.

---

## 6b. Publishing the BT paths map (`--publish`, `index.html`)

**Sharing with colleagues:** `python runner/bt_paths_map.py --publish` (run by hand,
or automatically — see below) additionally writes the
generated page to `docs/bt-paths-map.html`, which is tracked in git and served
by GitHub Pages alongside the main dashboard (Pages source is `main` /
`/ (root)`, so nothing under `docs/` needs a separate Pages config).
`index.html` at the repo root is a small tabbed landing page — plain iframes,
no build step — so one URL (`https://atsiakkaris.github.io/traffic-control-room/`)
can switch between the live dashboard and this tool instead of needing two
separate links. On load it appends a changing `_` query parameter to each
iframe's `src`: Pages sends `Cache-Control: max-age=600`, and a hard refresh of
the shell does not force the iframe inside it to refetch, so without that a
browser could keep showing a stale dashboard.

**Auto-published every 6h (added 2026-08-28):** `daily_tests.yml` now runs
`bt_paths_map.py --publish` after every scheduled test run and commits
`docs/bt-paths-map.html` alongside the dashboard, so path additions/deletions
and the duplicate/reversed-direction/overlap checks stay current without a
manual step.

The published copy is a read-only subset.

---

## 7. Ownership & commissioning (`runner/qa.py`, `update_projects.py`)

The API can tell you a sensor exists and whether it's currently working — it
can't tell you who owns it or whether it's even supposed to be working yet
(e.g. installed but not yet connected to power). That information only
exists in an external spreadsheet.

**Matching (`qa.py`):**

1. `load_reference()` reads a sheet (`path.xlsx::SheetName` syntax), parsing
   each row's name, lat/lon, `Project`, and `Status` (→ `commissioning`:
   `active` / `not_electrified` / `decommissioned` based on keyword matching
   against `_NOT_ELECTRIFIED` / `_INACTIVE_VALUES`).
2. `match_sensors()` builds every (reference row, API sensor) pair within
   `max_dist`, sorts all candidate pairs by distance, and assigns **greedily
   shortest-first** — a global nearest-neighbor matching, not naive per-row
   nearest-match, so ambiguous cases resolve to the overall best pairing.
   Names are never compared; matching is purely geographic.

   The radius is set per group in `update_projects.GROUPS`; the Control Room sensor tabs
   read it from there, so the QA view always agrees with what the DB holds:

   | Group | `max_dist` | Why |
   |---|---|---|
   | Traffic Detection | 300m | Dense urban loops — a wider radius reaches a different junction |
   | Bluetooth | 300m | As above |
   | VMS | 500m | Signs are sparse (median nearest-neighbour 1.45km) and their reference coordinates are approximate. At 300m, "VMS A1" missed the API sign of that exact name by 93m |

   `COORD_MATCH_MAX_M` (500m) is only the fallback when no `max_dist` is given.

   Claimed rows are tracked by **row position, not by name**. Two rows can
   legitimately share a name — two distinct points on Georgiou Griva Digeni
   Avenue. Keying on the name let the first match swallow the second row: it
   could never match, *and* the `ref_only` pass skipped it, so it disappeared
   from the results entirely. Every reference row now surfaces exactly once,
   as either a `match` or a `ref_only`.
3. `annotate_accountability()` gives every matched API sensor its reference
   row's `project` + `commissioning`, then **propagates to co-located
   twins**: many road installations have two physical sensors pointed in
   opposite directions (e.g. `TCC`/`ACC`, `Eastbound`/`Westbound`) that the
   spreadsheet lists as a single row. Any *unmatched* API sensor within
   `COLOCATION_M` (15m) of an already-matched one inherits that sensor's
   project — same installation, same contract.

   `match_sensors()` reads the same `COLOCATION_M` when it labels a sensor
   `colocated`. It once used a local 10m, so a sensor 12m from its twin
   inherited the project but was still reported as `api_only` in the QA view.
   One constant, both paths.

   **Known gap:** a sensor the spreadsheet has no row for at all cannot be
   matched, and surfaces as "Unassigned." This is a data task, not a code one
   — add the row and re-run `update_projects.py`. Two separate junctions that
   share a street name are *not* an instance of this: each needs its own row,
   and once both rows exist the matcher pairs them correctly (see step 2).

   Unassigned sensors record *why* in `sensor_projects.source`, so the
   dashboard can tell the two cases apart in a tooltip rather than showing one
   undifferentiated grey dash:

   | `source` | Meaning |
   |---|---|
   | `matched` | Paired directly with a reference row |
   | `colocated` | Inherited from a co-located matched twin |
   | `unmatched_no_ref:<m>` | Nearest row is `<m>` metres away, beyond threshold — the row does not exist |
   | `unmatched_ref_taken:<m>` | A row sits `<m>` metres away, inside threshold, but a closer sensor claimed it |
   | `unmatched_no_coords` | The API reports no coordinates for this sensor |

4. The result is persisted, not just displayed: `update_projects.py` writes `{sensor_id: {project, source,
   commissioning}}` into `sensor_projects` via `db.upsert_sensor_projects()`.
   Because `report.py` only ever reads the DB, the dashboard never depends on
   the spreadsheet being present at report-generation time (important, since
   CI doesn't have it — it's gitignored and lives on a separate cloud drive).

**Workflow to update ownership:**
```
1. Edit QA Locations.xlsx locally (the data owner's copy)
2. python runner/update_projects.py (or update_projects.bat)
   — matches offline against coordinates already in the DB, no API call
3. git commit results/history.db && git push
4. → next automated report shows the updated ownership
```

---

## 7a. Sensor names (`runner/labels.py`)

Single source of truth for how a sensor is shown to a human, shared by
`report.py` and `digest.py` so the same sensor never appears under two names.

`sensor_display_name(group, sensor_id, name, site_code)`:

| Group | Label | Why |
|---|---|---|
| Traffic Detection | `1040 (100)`, `1010 (Gr. Dhigeni Ave. (TCC))` | 22 of 104 loops have a NULL `name` but *all* carry a `site_code`; a bare id names no road |
| VMS | `A1 Highway Limassol-Nicosia (Alambra) (8)` | VMS have names, never site codes |
| Bluetooth Paths | `1004->1008` | falls back to the bare id — a few paths are unnamed in the feed |

Feed names arrive with embedded newlines (`"Gr. Dhigeni Ave.\n (TCC)"`), which
previously landed inside a `data-display` HTML attribute. The helper collapses
whitespace. `with_id(label, id)` appends the raw id for quoting to a contractor,
matching on digit boundaries so sensor `23` isn't judged "already present" by
site code `1023`.

---

## 8. Stability tiers (`runner/stability.py`)

Single source of truth for the six-tier badge system, shared by both
`report.py` and `digest.py` so a threshold change can't drift between them:

| Tier | Threshold (lifetime, raw ratio) |
|---|---|
| Always on | ≥99% |
| Healthy | ≥90% |
| Intermittent | ≥70% |
| Unstable | ≥40% |
| Critical | >0% — has worked at least once |
| Always off | `good_runs == 0` — never once reported |

The digest reuses these tiers but computes them over a **single week**, so it
relabels the zero tier as **"No good runs"** (`_WEEK_TIER_LABEL`): "Always off"
is a lifetime claim and would overstate a week's data.

`GOOD_STATUSES = {"working", "ok"}` — anything else (`not_working`,
`malfunctioning`, `no_status`, `no_traffic`, `no_measurement`, `failing`) counts
as bad for tiering purposes, regardless of which group it came from.

### Three metrics, deliberately separate

The dashboard answers three different questions and must never conflate them:

| | Question | Where it lives |
|---|---|---|
| **Stability tier** | "Can I trust this sensor?" | `tier_for_counts()` over the sensor's **whole lifetime** |
| **Current state / fault age** | "Is it down *now*, and for how long?" | `current_state()` (in `stability.py`; `report._current_state` is a back-compat alias) |
| **Persistent fault** | "Is this a standing problem a contractor owes a response on?" | `windowed_fail()` over the **last 20 runs** (failed ≥80%) |

The tier is a lifetime average and is *intentionally* slow to move — a sensor
repaired yesterday still reads badly. That is correct for a trust rating and
wrong for a maintenance list, so the **Sensors-by-contract "Faults" count is keyed
off the persistent-fault window**, not the tier: a contractor is held to sensors
that are consistently failing right now, with the lifetime tier riding along as
context ("new fault, or a repeat offender?").

`tier_for_counts(good, total)` gets two things right that a bare percentage
cannot:

* **"Always off" means `good == 0`** — never once reported. That is a defensible
  claim to put to a contractor, unlike a percentage that merely rounds to zero.
  One good run ever ⇒ `Critical`, not `Always off`.
* **The ratio is compared unrounded.** Rounding first created a cliff at 0.5%:
  2 good runs in 500 (0.40%) landed in `Always off` while 3 in 500 (0.60%)
  landed in `Critical`.

`tier_for(pct)` remains for `digest.py`, which only ever holds a percentage
(computed per week, so its rounding cannot reach a false zero).

Below `TIER_MIN_RUNS` (5) recorded runs the badge shows a neutral "Collecting
data" rather than a falsely precise tier.

> **Why the 20-run window drives the contract "Faults" count but not the tier.**
> A rolling window is deliberately kept *out* of the lifetime **stability tier**:
> it is cadence-dependent (20 runs ≈ 5 days at 6-hourly but ≈ 1.7 days at
> 2-hourly), so letting it drive the trust badge would mean changing the cron
> frequency silently changed what every badge meant. The contract **"fault"** is a
> different question — "is this a standing problem *right now*?" — where a recent
> window is exactly what you want, and the cadence caveat is acceptable because the
> number is read for action, not as a lifetime claim. `windowed_fail()` also
> requires `TIER_MIN_RUNS` recorded runs before it will call a fault, so a
> just-installed sensor isn't branded a contractor's problem on two data points.
> Net: lifetime tier = no window; current fault age = exact days; contract fault =
> last 20 runs.

Covered by `tests/test_stability.py`.

---

## 9. Weekly digest (`runner/digest.py`)

Independent of `report.py` — reads the same DB, builds its own HTML email.

`build_digest()`:
1. `fetch_sensor_health_by_day()` — per-sensor daily good/total for the last
   14 days (so this week can be compared to the previous week).
2. `fetch_active_sensors()` — sensors currently `active=1` in `sensor_coords`.
3. `fetch_excluded_commissioning()` — sensors currently
   `not_electrified`/`decommissioned` per `sensor_projects`; subtracted from
   the active set so they don't drag down tier counts or week-over-week %,
   mirroring the dashboard's exclusion logic.
4. Computes `this_pct`/`prev_pct` per sensor, then buckets into
   `always_off` (0% this week), `persistent` (<70% both weeks), `degraded`
   (dropped >15pt), `recovered` (rose >15pt).
5. `fetch_retired_this_week()` — sensors that flipped `active=0` in the last
   7 days (i.e. dropped from the API feed entirely), with names resolved from
   `sensor_coords`/`bt_path_coords` rather than shown as bare IDs.
6. `fetch_contract_census()` — the **Sensors by contract** section, computed by
   the *same* `stability.contract_census()` the dashboard panel uses (§6), so the
   email and the live dashboard can't disagree about a contract's totals or which
   sensors are failing. Rendered as a per-contract counts table plus an
   expandable failing-sensor list under each contract.

Sent via Gmail SMTP (`GMAIL_USER`/`GMAIL_APP_PW` secrets) to `NOTIFY_EMAIL`,
triggered by the `weekly_digest.yml` workflow (itself fired externally by
cron-job.org, not GitHub's own `schedule:` trigger — see below).

---

## 10. Automation (`.github/workflows/`)

Both workflows are `workflow_dispatch`-only (no `on: schedule:` block) —
they're triggered externally by **cron-job.org** hitting the GitHub Actions
API on a schedule. This was a deliberate choice after GitHub's native cron
scheduler proved unreliable for this project's cadence; cron-job.org pings
`daily_tests.yml` roughly every 6 hours and `weekly_digest.yml` every Monday
07:30 EEST.

`daily_tests.yml`: checkout → install deps → run the unit tests
(`pytest tests/`) → run `run_tests.py` → run
`bt_paths_map.py --publish` (refreshes `docs/bt-paths-map.html`, geometry
only — see §6b) → commit `results/history.db` + `reports/latest.html` +
`docs/bt-paths-map.html` back to the repo (as the `github-actions[bot]`
identity) → push → upload the HTML as a build artifact. The BT-map-refresh
and commit steps both run `if: always()`, so even a failing test run still
publishes whatever the DB/report/map ended up looking like.

`weekly_digest.yml`: checkout → install deps → run `digest.py`. No commit
step — it only sends an email.

---

## 11. Extending the system

In short: **adding an endpoint** to an existing group is a pure
`endpoints.yaml` edit. **Adding a whole new sensor group** touches three
files — `ui_labels.yaml` (visual metadata), `endpoints.yaml` (what to test),
and `tests.py` (a new check function registered in `REGISTRY`, only if the
group needs custom per-sensor status parsing). Nothing in `report.py`,
`digest.py`, or the map JS needs to change — they're all driven off
`GROUP_META` and the DB's `group_name` column.

### Adding an endpoint to an existing group

Add an entry under the group in `config/endpoints.yaml`:

```yaml
- name: My New Endpoint
  path: MyEndpointPath
  expected_status: 200
  max_response_ms: 5000
  checks:
    - valid_xml
    - feed_freshness
```

For live endpoints that track per-sensor health, add `health_check: my_check_name`
(the check function that produces the health %). To store sensor results under a
different group name than the parent group (for example Bluetooth Paths inside the
Bluetooth group), add `sensor_group: "Other Group Name"`.

Available checks: `valid_xml`, `feed_freshness`, `vms_controller_status`,
`predefined_paths_count`, `bt_paths_speed_and_traveltime`, `bt_site_count`,
`sensor_speed_status`.

### Adding a new sensor group

1. **`config/ui_labels.yaml`** — add a block under `groups:`:

```yaml
  Radars:
    display:       "Radars"
    color:         "#8b0000"
    layer_key:     "radar"
    map_label:     "Radars"
    history_label: "Radars"
    icon:          "ti-antenna"
    icon_size:     24
```

2. **`config/endpoints.yaml`** — add the group with its endpoints (with `health_check` on live endpoints).
3. **`runner/tests.py`** — add the check function for the group's live data and register it in `REGISTRY`.

The next run picks the group up everywhere automatically.
