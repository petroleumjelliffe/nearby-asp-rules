# Design: Precomputed, indexed SQLite storage for NYC parking sign lookup

Date: 2026-07-24
Status: Approved design (Option B — direct REST SQL ingest), ready for implementation planning

This design refines the spec in `readme.md`. Where it departs from that brief, the
departure is called out explicitly with rationale. The brief remains the source of
truth for goals, non-goals, and acceptance criteria except where noted here.

## Problem recap

The live val (`parking_score.val.ts`, deployed at `nearby-asp-rules.val.run`) fetches
Brooklyn sanitation signs from Socrata, reprojects them with `proj4`, and caches the
result in a module-level variable on every cold start. The data is effectively static
(DOT updates infrequently), so the fetch + reprojection is wasted work on each cold
start, and the `upper(sign_description) like '%SANITATION%'` filter is slow because it
is unindexed.

Goal: move the fetch + reprojection to a manual, local ingest step; store finished,
geohash-indexed rows in Val Town SQLite; have the live endpoint query SQLite instead of
Socrata. No change to the public request/response contract.

## Key architecture decision: direct REST SQL ingest (Option B)

The brief proposed a custom Val Town "ingest val" (a token-gated HTTP endpoint the
desktop POSTs rows to). We investigated Val Town's actual capabilities and chose a
simpler approach:

- Val Town's managed SQLite is a libSQL/Turso database. **There is no "upload a `.db`
  file and swap it" operation** for it.
- Val Town exposes a **REST API** that runs SQL against that database directly, verified
  against the live OpenAPI spec:
  - `POST https://api.val.town/v1/sqlite/execute` — body `{"statement": "SQL"}` or
    `{"statement": {"sql": "...", "args": [...]}}` (args ≤ 500 per statement).
  - `POST https://api.val.town/v1/sqlite/batch` — body `{"statements": [...]}`, executed
    atomically (all-or-nothing).
  - Auth: `Authorization: Bearer <VAL_TOWN_API_TOKEN>`.

**Decision:** the desktop ingest script writes rows straight to Val Town SQLite via the
REST API. There is **no ingest val**. This:

- Removes an entire component (the ingest HTTP val + its shared-secret auth code).
- Enables **atomic full-replace** ingest (`DELETE` + `INSERT`), which is exactly the
  "build it locally and replace" workflow desired and which **eliminates the stale-row
  problem for free** (see departure #4).
- Trades a narrow per-endpoint shared secret for the account-scoped Val Town API token
  living in a desktop env var. Acceptable: Pete controls the desktop and already holds
  that token to manage the vals.

### Database scoping (must verify early)

The REST API is account-level (no val in the path), so it writes to the account/
organization-scoped database — the one `std/sqlite/global.ts` reads, **not** the
val-scoped `std/sqlite/main.ts`. The query val therefore imports
`https://esm.town/v/std/sqlite/global.ts`. Because this is the one fact that isn't
100% certain from docs, the implementation's first query-val step is a round-trip test:
write a sentinel row via the REST API, confirm the query val reads it. If it doesn't,
the query val's import path is wrong and must be corrected before building further.

## Confirmed departures from the brief

Validated against the live Socrata dataset / Val Town API and approved during
brainstorming.

### 1. Dedup key is Socrata `:id`, not `order_number`

The brief keys on `order_number`. Verified against `nfid-uabd`: `order_number` is
**not unique** — a single work order places 2–6 physical signs, and even
`(order_number, sign_code)` repeats (four rows observed sharing both
`P-01250620` / `PS-27B`). Keying on `order_number` would collapse distinct signs into
one row and silently drop most sanitation signs.

Resolution: use Socrata's system `:id` (stable, unique per row), stored as
`socrata_id TEXT UNIQUE`. `order_number` is retained as a plain, non-unique reference
column. The ingest fetch adds `:id` to the Socrata `$select`. (With full-replace ingest
the UNIQUE constraint is a guard rather than a dedup mechanism, but it stays correct.)

### 2. Geohash precision is 6, not 5

The brief starts at precision 5 (~4.9 km cells). At Sunset Park's ~2 km extent every
sign lands in ~1 cell, so `WHERE geohash IN (cell + 8 neighbors)` returns the whole
table — zero selectivity.

Requirement (from Pete): support a query radius up to ~1500 ft (1–2 avenues × 3–6
blocks, at 250 × 750 ft per block).

With center cell + 8 neighbors, guaranteed coverage radius = the cell's **smaller**
dimension (worst case: query point on a cell boundary).

| Precision | Cell size (w × h) | Guaranteed 3×3 coverage | Verdict |
|---|---|---|---|
| 5 | ~4.9 km × 4.9 km | ~4.9 km | Correct but no selectivity |
| **6** | ~1.22 km × 0.61 km | **~0.61 km ≈ 2000 ft** | **Chosen** — clears 1500 ft with margin |
| 7 | ~153 m × 153 m | ~153 m ≈ 500 ft | Clips a 1500 ft query — unsafe |

Chosen: **precision 6**. Documented safe maximum radius for the 3×3 neighbor scheme is
~2000 ft; queries beyond that would need a wider neighbor ring (out of scope).

### 3. Ingest auth via the Val Town API token (not a custom shared secret)

Consequence of Option B. The desktop presents `Authorization: Bearer
<VAL_TOWN_API_TOKEN>` to `api.val.town`. The token lives in a desktop env var
(`VALTOWN_API_TOKEN`), never in code or command history. No `INGEST_TOKEN`, no auth code
to write or test on the Val Town side.

### 4. Stale-row cleanup: solved by full-replace (no longer deferred)

Because ingest is now an atomic full-replace (`DELETE FROM parking_signs` followed by
the fresh `INSERT`s in one logical run), signs DOT removes simply don't come back —
the table always mirrors the latest fetch. The generation/cleanup mechanism the brief
worried about is unnecessary.

Atomicity caveat: the full row set may exceed one `batch` request's limits and be
chunked across several REST calls. The `DELETE` runs in the first batch with the first
chunk; a mid-run failure can leave a partial table. Mitigation: ingest is manual and
idempotent — re-run to restore a complete table. (A future hardening could stage into a
temp table and swap; out of scope now.)

## Architecture

Two units:

```
[nyc_parking_signs.py ingest]  --HTTPS POST (Bearer API token)-->  [api.val.town/v1/sqlite/batch]
   (Pete's desktop, manual)                                                     |
                                                                                v
                                                             [Val Town account SQLite: parking_signs]
                                                                                ^
                                                                                | reads (std/sqlite/global.ts)
                                                             [query val] -------+
                                                          (public, CORS, ASP check)
```

- **Ingest script** (desktop, manual): the only writer. Talks to Socrata (read) and the
  Val Town SQLite REST API (write). Depends on `requests`, `pyproj`, `pygeohash`, and
  `VALTOWN_API_TOKEN`.
- **Query val** (HTTP, public): read-only. Depends on Val Town account SQLite
  (`std/sqlite/global.ts`) and a JS geohash library. No Socrata, no proj4, no ingest val.

## Data model

SQLite table `parking_signs`, created by the ingest script (running `CREATE TABLE IF
NOT EXISTS` via the REST API on each run):

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT | surrogate |
| `socrata_id` | TEXT UNIQUE NOT NULL | Socrata `:id`; uniqueness guard |
| `order_number` | TEXT | non-unique, reference only |
| `on_street` | TEXT | |
| `side_of_street` | TEXT | |
| `sign_description` | TEXT | raw text; parsed at query time for day/time |
| `lat` | REAL | reprojected (EPSG:2263 → WGS84) |
| `lon` | REAL | reprojected |
| `geohash6` | TEXT | geohash precision 6, indexed |
| `ingested_at` | TEXT | ISO timestamp, set per ingest run |

```sql
CREATE TABLE IF NOT EXISTS parking_signs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  socrata_id    TEXT UNIQUE NOT NULL,
  order_number  TEXT,
  on_street     TEXT,
  side_of_street TEXT,
  sign_description TEXT,
  lat           REAL,
  lon           REAL,
  geohash6      TEXT,
  ingested_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_geohash ON parking_signs(geohash6);
```

## Component 1: Local ingest script (`nyc_parking_signs.py`)

Extend the existing script; do not rewrite the tested fetch/reproject/filter/parse
logic. Additions:

- **Socrata `$select`**: add `:id` and narrow to needed fields: `:id, order_number,
  on_street, side_of_street, sign_description, sign_x_coord, sign_y_coord`.
- **Geohash**: `geohash6 = pygeohash.encode(lat, lon, precision=6)` per sign.
- **REST SQL client**: a small helper that POSTs `{"statements": [...]}` to
  `https://api.val.town/v1/sqlite/batch` with the Bearer API token, chunking statements
  to stay under limits (≤ 500 args/statement; conservative statements-per-batch, e.g.
  100).
- **`ingest` subcommand** — full replace:
  1. `CREATE TABLE / INDEX IF NOT EXISTS` (schema self-provision).
  2. `DELETE FROM parking_signs`.
  3. Chunked `INSERT` of every fetched+reprojected+geohashed row, `ingested_at` set to
     one run-level ISO timestamp.
  - CLI: `python nyc_parking_signs.py ingest --token <api-token>` (token also read from
    `VALTOWN_API_TOKEN`). The REST base URL is a constant; no `--push-url` needed.
- Idempotency: full-replace is inherently idempotent — re-running yields the same table.

The existing `fetch`, `near`, and `score` subcommands stay as-is.

## Component 2: Query val (rewrite of `parking_score.val.ts`)

**Ported verbatim** (already tested; do not reimplement): `haversineFt`,
`parseSchedule`, `parseTimeStr`, `parsedWindow`, `classifySign`, `nyNow`, `nyDateKey`,
`corsJson`, the `ASP_SUSPENDED_2026` map, `DAY_NAMES` / `DAY_PATTERN` / `TIME_PATTERN`,
`WEEKDAYS`, the `OPTIONS`/CORS handling, and the full response JSON shape.

**Removed**: `proj4` import + defs, `fetchAndCacheSigns`, the module-level `cache`,
`SOCRATA_URL`, `BBOX_LAT` / `BBOX_LON`.

**Imports**: `std/sqlite/global.ts` (account-scoped DB, matches REST writes — verified
by round-trip) and a JS geohash library (`ngeohash`, `encode` + `neighbors`).

**New request flow**:
1. `OPTIONS` → CORS preflight (ported).
2. Parse `lat`, `lon`, `radius` (default 200 ft). Invalid coords → 400.
3. ASP suspension check → short-circuit if suspended (ported, unchanged).
4. Compute `geohash6` for the query point + its 8 neighbors (up to 9 cell keys).
5. `SELECT lat, lon, on_street, side_of_street, sign_description FROM parking_signs
   WHERE geohash6 IN (?, …)`.
6. Haversine radius filter on the candidate set (`haversineFt`, ported).
7. Classify each surviving sign, bucket, compute percentages, return the identical JSON
   shape.

**Row shape note:** Val Town `sqlite.execute` returns rows as **keyed objects**
(`Record<string, unknown>[]`), so candidates are mapped by column name (`r.lat`,
`r.lon`, …), not positional index.

**Detail objects** keep `distance_ft`, `on_street`, `side_of_street`, `schedule`
(parsed from `sign_description` at query time) — unchanged from today.

## Cross-cutting correctness risks

1. **Geohash agreement**: `pygeohash` (precision 6) and the JS `ngeohash` (precision 6)
   must produce identical strings. Deterministic in principle, but gated by a parity
   test (Python emits a fixture; a Deno test asserts `ngeohash` matches) before the
   query val relies on the IN-clause.
2. **DB scoping**: the query val must read the DB the REST API writes to. Gated by the
   round-trip sentinel test described under "Database scoping."

## Testing strategy

Maps to the brief's acceptance criteria, adjusted for Option B.

- **Ingest script**: geohash parity test (Python vs JS); REST-client chunking test with
  a mocked `requests.post` (asserts batch sizes, Bearer header, `DELETE` precedes
  `INSERT`s); a live full-run whose in-bbox count matches `signs_11220.json`.
- **Query val**: pure `signCellKeys` / `scoreCandidates` unit-tested via `deno test`;
  identical results to the current live val for ≥3 Sunset Park coordinates at an active
  and an inactive time; ASP suspension correct for `2026-07-23` (Tisha B'Av); CORS header
  present and the browser artifact still works end-to-end; cold-start latency meaningfully
  lower (no Socrata round-trip, no proj4 loop).
- **Idempotency**: run ingest twice; `SELECT COUNT(*)` identical before/after (full
  replace ⇒ no growth, no duplication).

## Non-goals (unchanged from brief)

No API contract change; no expansion beyond Brooklyn / the 11220 bbox; no auth on the
read endpoint; no multi-borough support; no scheduled/cron ingest.

## Implementation notes / open items

- Confirm the JS geohash library for Deno (`ngeohash`, needs `encode` + `neighbors`)
  during implementation; verify against `pygeohash` per the parity gate.
- Verify REST-API-write ↔ query-val-read DB scoping via the sentinel round-trip before
  building the query path.
- Temp-table staging for fully-atomic chunked replace is a possible future hardening,
  out of scope now.
