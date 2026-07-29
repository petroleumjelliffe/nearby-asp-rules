# Design: Local queryability check for geohashed parking signs

Date: 2026-07-29
Status: Approved, ready for implementation

## Goal

Before running the real ingest (which full-replaces the production Val Town
SQLite table) and testing on Val Town, prove locally that the reprojected +
geohashed sign rows are **queryable by geohash cell** using the same
cell-lookup the live endpoint uses.

## Non-goals

- No change to the production ingest path (Val Town SQLite REST batch API) or
  the deployed query val's behavior.
- Not testing the full HTTP request/response path locally (a possible
  follow-up; see Alternatives). This checks data queryability, not the handler.
- No change to the schema, transform, or geohash precision.

## Approach

A local end-to-end harness that reuses the real code on both sides:

### 1. Local ingest → local SQLite file (Python)

Add a `--sqlite PATH` option to the existing `ingest` command in
`nyc_parking_signs.py`. When set, rows are written to a local SQLite file via
Python's stdlib `sqlite3` instead of the Val Town REST batch API.

- Reuses the exact same `build_ingest_rows`, `CREATE_TABLE_SQL`,
  `CREATE_INDEX_SQL`, and `INSERT_SQL` so the transform (reproject + geohash6)
  and schema match production byte-for-byte.
- Same full-replace semantics: ensure schema, create index, `DELETE FROM
  parking_signs`, then insert all rows — in a single transaction.
- Factored so the "write these rows to this sqlite3 connection" step is a
  small, testable function independent of the CLI and of Socrata.

### 2. Local query harness (Deno)

A script `val_lib/local_query.ts` that:

- Opens the same SQLite file with a local driver (`jsr:@db/sqlite`).
- Imports the **real** `signCellKeys` and `scoreCandidates` from
  `../parking_score.val.ts` (these have no Val-Town-specific dependency; the
  `sqlite` global is only referenced inside the default handler, which we do
  not call).
- Runs the identical `SELECT lat, lon, on_street, side_of_street,
  sign_description FROM parking_signs WHERE geohash6 IN (...)` the live val
  runs, using `signCellKeys(lat, lon)` for the cell set.
- Feeds the rows through `scoreCandidates` and prints the scored JSON.
- Takes `lat lon [radius]` as CLI args, defaulting to a Sunset Park point.

If signs come back for a Sunset Park point, the geohashed data is queryable by
the live val's cell logic.

## Data flow

```
Socrata --fetch--> reproject+geohash6 --build_ingest_rows--> local .sqlite
                                                                  |
val_lib/local_query.ts: signCellKeys(pt) -> SELECT WHERE geohash6 IN (...) -> scoreCandidates -> stdout
```

## Testing

- Python unit test: writing a small set of known rows to an in-memory/temp
  `sqlite3` DB via the new write function, then selecting by a known
  `geohash6` cell, returns exactly those rows (and the full-replace path wipes
  prior rows first).
- The Deno harness is a manual verification script (run against a real local
  ingest); geohash encode parity (Python `pygeohash` vs JS `ngeohash` at
  precision 6) is already covered by the existing parity test, so the harness
  relies on that rather than re-testing it.

## Alternatives considered

- **Pure-Python query check.** Re-implement the 9-cell neighbor lookup in
  Python and query the local DB entirely in Python. Rejected: lower fidelity
  (doesn't exercise the val's real `ngeohash.neighbors`), and geohash parity is
  already tested.
- **Shim the Val Town `sqlite` global and curl the local HTTP handler.**
  Highest fidelity (tests the exact request path) but more moving parts.
  Deferred as a possible follow-up; overkill for "is the data queryable."

## Files touched

- `nyc_parking_signs.py` — add local-sqlite write path + `--sqlite` option.
- `val_lib/local_query.ts` — new Deno query harness.
- `tests/test_nyc_parking_signs.py` — test for the local write/select path.
- `.gitignore` — ignore the local `*.sqlite` file.
```
