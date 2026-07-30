# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A public HTTP endpoint that answers "how restricted is curb parking right now near this point in Brooklyn?" It scores a lat/lon against NYC alternate-side-parking (street cleaning) signs.

Live at `https://nearby-asp-rules.val.run?lat=40.6435&lon=-74.0089&radius=200`.

## Architecture

Two halves, split by *when* work happens. Everything expensive is precomputed offline; the request path only does a geohash lookup, a haversine filter, and integer comparisons.

**Offline ingest — [nyc_parking_signs.py](nyc_parking_signs.py) (Python, runs on Pete's desktop, not scheduled):**

1. Fetches current sanitation signs for Brooklyn from NYC Open Data / Socrata (dataset `nfid-uabd`).
2. Reprojects `sign_x_coord`/`sign_y_coord` from EPSG:2263 (NY State Plane, US survey feet) to lat/lon via `pyproj`, dropping anything outside the Brooklyn bbox as bad source data.
3. **Parses each sign's schedule to typed columns here, once** — `days` (CSV of full weekday names), `start_min`/`end_min` (minutes since midnight, AM/PM already resolved), `parse_status`.
4. Computes a precision-6 geohash per sign.
5. Emits a minimized, VACUUMed SQLite file plus a gzip of it.

**Request path — [parking_score.val.ts](parking_score.val.ts) (a Val Town HTTP val, Deno):**

1. Short-circuits on `ASP_SUSPENDED_2026` if today is a citywide suspension date.
2. Loads the gzipped SQLite from GitHub Pages into in-memory **sql.js** — once per container, cached in a module-level promise. A container recycle is what picks up a republished dataset.
3. Computes the query point's geohash-6 cell plus its 8 neighbors, `SELECT ... WHERE geohash6 IN (...)`.
4. Haversine-filters that candidate set to the precise radius, buckets each sign into `active_now` / `later_today` / `passed_today` / `not_today` / `unparsed`, returns percentages.

**Dataset hosting:** `docs/` is served by GitHub Pages on `main` (not an orphan `gh-pages` branch). `docs/signs.sqlite.gz` is the live dataset and **is committed**; the uncompressed `signs.sqlite` is gitignored via `*.sqlite`. [docs/index.html](docs/index.html) is a human-facing landing page for the dataset.

### Invariants worth knowing before you change things

- **Geohash parity is load-bearing.** Python writes cells with `pygeohash`; the val reads them with `ngeohash`. If those two ever disagree at precision 6, every query silently returns the wrong signs. [val_lib/geohash_parity_test.ts](val_lib/geohash_parity_test.ts) checks this against a fixture that [tests/test_nyc_parking_signs.py](tests/test_nyc_parking_signs.py) regenerates. Precision 6 (~1.22km x 0.61km) is deliberate — center cell + 8 neighbors covers well past the intended query radius.
- **Schedule parsing lives in Python only.** The val does not parse sign text. Any change to how `MIDNIGHT`/`NOON`/`TO`/meridiem-inference are handled goes in `parse_schedule` / `parsed_window` / `parse_time_str`, and requires a re-ingest and republish to take effect.
- **Two SQLite schemas exist.** The full ingest schema (`CREATE_TABLE_SQL`, with `socrata_id`, `parse_status`, `ingested_at` per row) and the minimized static one (`MIN_CREATE_TABLE_SQL`, only the 9 columns the val reads, with `ingested_at`/`row_count` moved to a `meta` table). Both keep the table name `parking_signs` so the val's query is identical against either. [schema.sql](schema.sql) is a generated snapshot of the current minimized artifact.
- **`nyNow()` — Val Town's Deno runtime is UTC.** `Date.getHours()`/`getDay()` do not give NYC time; the code goes through `Intl.DateTimeFormat` with `America/New_York`. This is duplicated in [val_lib/local_query.ts](val_lib/local_query.ts) because the val doesn't export it.
- **`ASP_SUSPENDED_2026` is a hand-maintained annual list.** DOT publishes it as a PDF with no clean API. Needs updating each year.
- **CORS headers are required**, not incidental — a browser artifact calls this endpoint client-side.

## Commands

Python (uses `.venv/`; deps in [requirements.txt](requirements.txt)):

```bash
.venv/bin/python -m pytest -q                       # all Python tests
.venv/bin/python -m pytest tests/test_nyc_parking_signs.py::test_build_ingest_rows_shape   # single test

python nyc_parking_signs.py ingest --minimize signs.sqlite   # build static artifact + .gz (the real pipeline)
python nyc_parking_signs.py ingest --sqlite signs.sqlite     # full-schema local DB, for the query harness
python nyc_parking_signs.py ingest --token TOK               # legacy: push to Val Town SQLite (unused by the val now)
python nyc_parking_signs.py fetch                            # cache raw reprojected signs to signs_brooklyn.json
python nyc_parking_signs.py near LAT LON                     # ad-hoc nearest-signs lookup off that cache
python heatmap.py [--at TUESDAY:09:30]                       # render heatmap.html off signs.sqlite
```

Deno (tasks in [deno.json](deno.json)):

```bash
deno task test                                      # val_lib/ tests (geohash parity + query logic)
deno test --allow-read --allow-net --allow-import --allow-env val_lib/query_logic_test.ts   # one file
deno task query [dbPath] [lat] [lon] [radiusFt]     # run the val's real query logic against a local DB
```

`deno task query` is the local queryability harness: it imports the actual `signCellKeys` and `scoreCandidates` from the val and runs them against a local SQLite file, so you can verify an ingest before anything is published. It defaults to `signs.sqlite` and a Sunset Park point.

### Publishing a dataset update

Re-ingest with `--minimize`, copy the `.gz` to `docs/signs.sqlite.gz`, commit, push. Pages serves it; the val picks it up on its next cold start. There is no automated ingest — it's manual and unscheduled by design (no monitoring exists for a cron that fails silently).

### Deploying a logic change

**There is no deploy step — the val is synced by hand.** [parking_score.val.ts](parking_score.val.ts) in this repo and the deployed val's `main.ts` are two copies kept in sync manually. Editing the file here does *not* change the live endpoint. Any logic change means editing both; a dataset refresh alone doesn't touch the val.

## Repo conventions

- [readme.md](readme.md) is the **original design spec**, written before implementation. Parts of it are now historical: it describes an authenticated Val Town ingest endpoint and the val reading Val Town SQLite, neither of which is how the system works anymore. Treat this file as the description of current reality; treat the readme as intent + open TODOs.
- [docs/superpowers/](docs/superpowers/) holds dated design specs and plans for past work. Note it sits under the Pages root, so it's publicly reachable — the readme's cleanup list flags moving it out.
- The readme's "Cleanup / loose ends" section tracks known debt from the Pages migration (orphaned Val Town table, the `docs/superpowers/` exposure, manual val sync). Check it before assuming something odd is intentional.
- Both Python and TypeScript here lean on comments that explain *why* a choice was made (the wasm-loading workaround, the pooling in the heatmap, the meridiem fallback). Match that when editing — the non-obvious constraints are the valuable part.
