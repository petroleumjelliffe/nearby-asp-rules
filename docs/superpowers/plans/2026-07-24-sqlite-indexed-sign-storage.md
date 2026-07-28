# SQLite Indexed Sign Storage Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move NYC parking-sign fetch + reprojection out of the live request path into a manual local ingest step that writes finished, geohash-indexed rows directly to Val Town SQLite via the REST API (atomic full-replace), and rewrite the public query val to read from SQLite instead of Socrata.

**Architecture:** Two independent units. (1) An extended Python script (`nyc_parking_signs.py`) fetches from Socrata, reprojects, geohashes, and pushes a full-replace (`DELETE` + `INSERT`) to Val Town's account SQLite through `POST https://api.val.town/v1/sqlite/batch`. (2) A rewritten public query val reads that same SQLite (`std/sqlite/global.ts`) via a geohash-cell lookup + haversine filter. There is no ingest val — the REST API is the write path.

**Tech Stack:** Python 3 (`requests`, `pyproj`, `pygeohash`, `pytest`); Val Town Deno/TypeScript (`std/sqlite/global.ts`, `ngeohash`); Deno's built-in test runner; Val Town SQLite REST API.

## Global Constraints

- Public query API request/response shape MUST NOT change. The current `parking_score.val.ts` shape is already SQLite-compatible — no fields are removed. Copy the exact response keys from it.
- Geohash precision is **6** everywhere. `pygeohash` and `ngeohash` MUST produce identical strings — gated by a parity test before the query val is built.
- Dedup / uniqueness key is Socrata's system `:id`, stored as `socrata_id TEXT UNIQUE`. `order_number` is a non-unique reference column only.
- Ingest writes go to `POST https://api.val.town/v1/sqlite/batch` with `Authorization: Bearer <VALTOWN_API_TOKEN>`. No custom ingest val, no shared secret.
- Ingest is an **atomic full-replace**: `CREATE TABLE IF NOT EXISTS` → `DELETE FROM parking_signs` → chunked `INSERT`. This also removes stale rows.
- REST-API writes hit the **account-scoped** DB; the query val MUST read via `std/sqlite/global.ts`. This is verified by a sentinel round-trip test before building the query path.
- `sqlite.execute` returns rows as **keyed objects** (`Record<string, unknown>[]`) — map by column name (`r.lat`), never positional index.
- Documented safe max query radius for the center+8-neighbor scheme is ~2000 ft. No wider ring in this pass.
- Scope is Brooklyn / the 11220 bbox only (`BBOX_LAT = (40.625, 40.665)`, `BBOX_LON = (-74.025, -73.985)`).
- The classification logic (`haversineFt`, `parseSchedule`, `parseTimeStr`, `parsedWindow`, `classifySign`, `nyNow`, `nyDateKey`, `corsJson`, `ASP_SUSPENDED_2026`, `DAY_NAMES`, `DAY_PATTERN`, `TIME_PATTERN`, `WEEKDAYS`) is already tested and MUST be ported verbatim.
- Val Town's Deno runtime is UTC; never use `Date.getHours()`/`getDay()` for classification — use the ported `nyNow`.

## File Structure

| File | Responsibility | Created / Modified |
|---|---|---|
| `nyc_parking_signs.py` | Existing fetch/reproject/parse + geohash + REST full-replace ingest | Modify |
| `requirements.txt` | Python deps | Create |
| `tests/test_nyc_parking_signs.py` | pytest for geohash, row-building, REST batching | Create |
| `tests/fixtures/geohash_fixture.json` | Python-generated lat/lon→geohash6 vectors (parity source of truth) | Create (by test) |
| `parking_score.val.ts` | Val Town query val: geohash lookup + ported scoring | Modify (rewrite handler) |
| `val_lib/geohash_parity_test.ts` | Deno test: `ngeohash.encode` matches the Python fixture | Create |
| `val_lib/query_logic_test.ts` | Deno test: `signCellKeys` + `scoreCandidates` pure logic | Create |

The query val `export`s its pure helpers so the Deno tests can import them; Val Town ignores extra named exports on an HTTP val (the default export remains the handler).

---

### Task 0: Project scaffolding

**Files:**
- Create: `requirements.txt`, `.gitignore`
- Init: git repository

- [ ] **Step 1: Initialize git**

Run:
```bash
cd /Users/petroleumjelliffe/Developer/personal/nearby-asp-rules
git init
```
Expected: `Initialized empty Git repository`.

- [ ] **Step 2: Create `.gitignore`**

```
__pycache__/
*.pyc
.venv/
venv/
signs_11220.json
.DS_Store
```

- [ ] **Step 3: Create `requirements.txt`**

```
requests
pyproj
pygeohash
pytest
```

- [ ] **Step 4: Create and populate a virtualenv**

Run:
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```
Expected: all four packages install without error.

- [ ] **Step 5: Verify Deno is available (needed for the Val Town test runner)**

Run:
```bash
deno --version
```
Expected: prints a Deno version. If missing, install with `brew install deno` and re-run.

- [ ] **Step 6: Commit**

```bash
git add .gitignore requirements.txt docs/
git commit -m "chore: scaffold project (git, deps, spec + plan)"
```

---

### Task 1: Python geohash computation (precision 6)

**Files:**
- Modify: `nyc_parking_signs.py`
- Test: `tests/test_nyc_parking_signs.py`

**Interfaces:**
- Produces: `compute_geohash6(lat: float, lon: float) -> str` — a length-6 geohash used by `build_ingest_rows` (Task 2) and the parity fixture (Task 4).

- [ ] **Step 1: Write the failing test**

Create `tests/test_nyc_parking_signs.py`:
```python
import pygeohash
from nyc_parking_signs import compute_geohash6


def test_geohash6_is_length_6():
    gh = compute_geohash6(40.645, -74.010)
    assert isinstance(gh, str)
    assert len(gh) == 6


def test_geohash6_roundtrips_within_cell():
    lat, lon = 40.6455, -74.0102
    gh = compute_geohash6(lat, lon)
    dlat, dlon = pygeohash.decode(gh)
    # precision-6 cell is ~1.22km x 0.61km; decoded centroid must be close.
    assert abs(dlat - lat) < 0.01
    assert abs(dlon - lon) < 0.02


def test_geohash6_is_deterministic():
    assert compute_geohash6(40.645, -74.010) == compute_geohash6(40.645, -74.010)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_nyc_parking_signs.py -v`
Expected: FAIL — `ImportError: cannot import name 'compute_geohash6'`.

- [ ] **Step 3: Implement `compute_geohash6`**

Add near the top of `nyc_parking_signs.py`, after the existing imports:
```python
import pygeohash

GEOHASH_PRECISION = 6


def compute_geohash6(lat, lon):
    """Geohash at precision 6 (~1.22km x 0.61km cell). Must match ngeohash
    (precision 6) used by the query val — see the parity test."""
    return pygeohash.encode(lat, lon, precision=GEOHASH_PRECISION)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/test_nyc_parking_signs.py -v`
Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add nyc_parking_signs.py tests/test_nyc_parking_signs.py
git commit -m "feat: add precision-6 geohash computation to ingest script"
```

---

### Task 2: Add `:id` to the Socrata select + build ingest rows

**Files:**
- Modify: `nyc_parking_signs.py` (`fetch_brooklyn_sanitation_signs`, add `build_ingest_rows`)
- Test: `tests/test_nyc_parking_signs.py`

**Interfaces:**
- Consumes: `compute_geohash6` (Task 1).
- Produces: `build_ingest_rows(signs: list[dict]) -> list[dict]` where each output row is exactly `{"socrata_id": str, "order_number": str|None, "on_street": str|None, "side_of_street": str|None, "sign_description": str|None, "lat": float, "lon": float, "geohash6": str}`. Input dicts are reprojected+filtered signs carrying Socrata's `:id` key plus `lat`/`lon`.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_nyc_parking_signs.py`:
```python
from nyc_parking_signs import build_ingest_rows


def _raw_sign():
    return {
        ":id": "row-abcd.1234_wxyz",
        "order_number": "S-01668902",
        "on_street": "STERLING STREET",
        "side_of_street": "S",
        "sign_description": "NO PARKING (SANITATION BROOM SYMBOL) TUESDAY FRIDAY 8:30AM-10AM",
        "lat": 40.6455,
        "lon": -74.0102,
    }


def test_build_ingest_rows_shape():
    rows = build_ingest_rows([_raw_sign()])
    assert len(rows) == 1
    r = rows[0]
    assert set(r.keys()) == {
        "socrata_id", "order_number", "on_street", "side_of_street",
        "sign_description", "lat", "lon", "geohash6",
    }
    assert r["socrata_id"] == "row-abcd.1234_wxyz"
    assert r["order_number"] == "S-01668902"
    assert r["geohash6"] == compute_geohash6(40.6455, -74.0102)


def test_build_ingest_rows_skips_rows_without_socrata_id():
    bad = _raw_sign()
    del bad[":id"]
    assert build_ingest_rows([_raw_sign(), bad]) == build_ingest_rows([_raw_sign()])
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_nyc_parking_signs.py -k build_ingest_rows -v`
Expected: FAIL — `ImportError: cannot import name 'build_ingest_rows'`.

- [ ] **Step 3: Implement `build_ingest_rows` and extend the Socrata select**

Add `build_ingest_rows` to `nyc_parking_signs.py`:
```python
def build_ingest_rows(signs):
    """Turn reprojected+filtered Socrata signs into the row shape the ingest
    writes. Rows missing Socrata's ':id' are skipped (can't key them)."""
    rows = []
    for s in signs:
        socrata_id = s.get(":id")
        if not socrata_id:
            continue
        rows.append({
            "socrata_id": socrata_id,
            "order_number": s.get("order_number"),
            "on_street": s.get("on_street"),
            "side_of_street": s.get("side_of_street"),
            "sign_description": s.get("sign_description"),
            "lat": s["lat"],
            "lon": s["lon"],
            "geohash6": compute_geohash6(s["lat"], s["lon"]),
        })
    return rows
```

In `fetch_brooklyn_sanitation_signs`, add a `$select` so `:id` is returned (Socrata omits system fields unless explicitly selected). Replace the `params` dict:
```python
        select = (
            ":id, order_number, on_street, side_of_street, "
            "sign_description, sign_x_coord, sign_y_coord"
        )
        params = {"$select": select, "$where": where, "$limit": limit, "$offset": offset}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/test_nyc_parking_signs.py -k build_ingest_rows -v`
Expected: 2 passed.

- [ ] **Step 5: Sanity-check the live fetch actually returns `:id`**

Run:
```bash
.venv/bin/python -c "from nyc_parking_signs import fetch_brooklyn_sanitation_signs as f; s=f()[:1]; print(':id' in s[0], list(s[0].keys()))"
```
Expected: prints `True` followed by the key list including `:id`. (Requires network.)

- [ ] **Step 6: Commit**

```bash
git add nyc_parking_signs.py tests/test_nyc_parking_signs.py
git commit -m "feat: select Socrata :id and build ingest row payloads"
```

---

### Task 3: REST full-replace ingest + `ingest` CLI subcommand

**Files:**
- Modify: `nyc_parking_signs.py` (add `sqlite_batch`, `ingest_full_replace`, wire `ingest` in `__main__`)
- Test: `tests/test_nyc_parking_signs.py`

**Interfaces:**
- Consumes: `build_ingest_rows` (Task 2).
- Produces:
  - `sqlite_batch(statements: list[dict], token: str) -> list` — POSTs `{"statements": statements}` to the Val Town SQLite REST API with a Bearer token; returns the parsed JSON result array. Each statement is `{"sql": str, "args": list}`.
  - `ingest_full_replace(rows: list[dict], token: str, ingested_at: str, chunk_size: int = 100) -> dict` — sends schema + `DELETE` + chunked `INSERT`s; returns `{"batches": int, "rows_sent": int}`.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_nyc_parking_signs.py`:
```python
from nyc_parking_signs import ingest_full_replace, VALTOWN_SQLITE_BATCH_URL


class _FakeResp:
    status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return [{"rowsAffected": 0}]


def test_ingest_full_replace_deletes_then_inserts_with_bearer(monkeypatch):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers})
        return _FakeResp()

    monkeypatch.setattr("nyc_parking_signs.requests.post", fake_post)

    rows = [
        {"socrata_id": f"row-{i}", "order_number": "S-1", "on_street": "A",
         "side_of_street": "N", "sign_description": "X", "lat": 40.6, "lon": -74.0,
         "geohash6": "dr5rkq"}
        for i in range(250)
    ]
    summary = ingest_full_replace(rows, "api-tok", "2026-07-24T00:00:00Z", chunk_size=100)

    # every call hits the batch endpoint with the Bearer token
    assert all(c["url"] == VALTOWN_SQLITE_BATCH_URL for c in calls)
    assert all(c["headers"]["Authorization"] == "Bearer api-tok" for c in calls)
    # first batch's first statement creates the table; a DELETE precedes any INSERT
    all_sql = [s["sql"] for c in calls for s in c["json"]["statements"]]
    assert any(sql.strip().upper().startswith("CREATE TABLE") for sql in all_sql)
    delete_idx = next(i for i, sql in enumerate(all_sql) if sql.strip().upper().startswith("DELETE"))
    insert_idx = next(i for i, sql in enumerate(all_sql) if sql.strip().upper().startswith("INSERT"))
    assert delete_idx < insert_idx
    # 250 rows in chunks of 100 -> 3 INSERT-bearing batches
    assert summary == {"batches": len(calls), "rows_sent": 250}
    insert_count = sum(1 for sql in all_sql if sql.strip().upper().startswith("INSERT"))
    assert insert_count == 250


def test_ingest_full_replace_empty_still_resets(monkeypatch):
    calls = []
    monkeypatch.setattr("nyc_parking_signs.requests.post",
                        lambda url, json=None, headers=None, timeout=None: calls.append(json) or _FakeResp())
    summary = ingest_full_replace([], "t", "2026-07-24T00:00:00Z")
    # still creates schema + deletes even with no rows
    sql = [s["sql"].strip().upper() for c in calls for s in c["statements"]]
    assert any(x.startswith("CREATE TABLE") for x in sql)
    assert any(x.startswith("DELETE") for x in sql)
    assert summary == {"batches": len(calls), "rows_sent": 0}
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_nyc_parking_signs.py -k ingest_full_replace -v`
Expected: FAIL — `ImportError: cannot import name 'ingest_full_replace'`.

- [ ] **Step 3: Implement the REST client + full-replace**

Add to `nyc_parking_signs.py` (add `import os` at the top if not already present):
```python
VALTOWN_SQLITE_BATCH_URL = "https://api.val.town/v1/sqlite/batch"

CREATE_TABLE_SQL = """CREATE TABLE IF NOT EXISTS parking_signs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  socrata_id TEXT UNIQUE NOT NULL,
  order_number TEXT,
  on_street TEXT,
  side_of_street TEXT,
  sign_description TEXT,
  lat REAL,
  lon REAL,
  geohash6 TEXT,
  ingested_at TEXT
)"""
CREATE_INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_geohash ON parking_signs(geohash6)"
INSERT_SQL = (
    "INSERT INTO parking_signs "
    "(socrata_id, order_number, on_street, side_of_street, sign_description, "
    "lat, lon, geohash6, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def sqlite_batch(statements, token):
    """Run a list of {'sql','args'} statements atomically via the Val Town
    SQLite REST API."""
    resp = requests.post(
        VALTOWN_SQLITE_BATCH_URL,
        json={"statements": statements},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    resp.raise_for_status()
    return resp.json()


def _insert_statement(row, ingested_at):
    return {
        "sql": INSERT_SQL,
        "args": [
            row["socrata_id"], row["order_number"], row["on_street"],
            row["side_of_street"], row["sign_description"],
            row["lat"], row["lon"], row["geohash6"], ingested_at,
        ],
    }


def ingest_full_replace(rows, token, ingested_at, chunk_size=100):
    """Atomic-ish full replace: schema + DELETE go in the first batch alongside
    the first chunk of INSERTs; remaining INSERTs follow in chunked batches."""
    inserts = [_insert_statement(r, ingested_at) for r in rows]
    batches = 0
    # First batch: ensure schema, wipe, and the first chunk of inserts (all atomic).
    first_chunk = inserts[:chunk_size]
    setup = [
        {"sql": CREATE_TABLE_SQL, "args": []},
        {"sql": CREATE_INDEX_SQL, "args": []},
        {"sql": "DELETE FROM parking_signs", "args": []},
    ]
    sqlite_batch(setup + first_chunk, token)
    batches += 1
    print(f"  batch 1: schema + delete + {len(first_chunk)} inserts")
    # Remaining chunks.
    for start in range(chunk_size, len(inserts), chunk_size):
        chunk = inserts[start:start + chunk_size]
        sqlite_batch(chunk, token)
        batches += 1
        print(f"  batch {batches}: {len(chunk)} inserts")
    return {"batches": batches, "rows_sent": len(rows)}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/test_nyc_parking_signs.py -k ingest_full_replace -v`
Expected: 2 passed.

- [ ] **Step 5: Wire the `ingest` subcommand**

In `nyc_parking_signs.py`, add `import argparse` at the top, add `ingest_command`, and an `elif` branch in `__main__`:
```python
def ingest_command(argv):
    from datetime import timezone
    parser = argparse.ArgumentParser(prog="nyc_parking_signs.py ingest")
    parser.add_argument("--token", default=os.environ.get("VALTOWN_API_TOKEN"))
    parser.add_argument("--chunk-size", type=int, default=100)
    args = parser.parse_args(argv)
    if not args.token:
        print("Missing token: pass --token or set VALTOWN_API_TOKEN")
        sys.exit(1)
    print("Fetching Brooklyn sanitation signs from NYC Open Data...")
    raw = fetch_brooklyn_sanitation_signs()
    print(f"  {len(raw)} raw sanitation signs in Brooklyn")
    filtered = reproject_and_filter(raw)
    print(f"  {len(filtered)} signs inside the 11220 bounding box")
    rows = build_ingest_rows(filtered)
    ingested_at = datetime.now(timezone.utc).isoformat()
    print(f"  full-replacing {len(rows)} rows in Val Town SQLite")
    summary = ingest_full_replace(rows, args.token, ingested_at, chunk_size=args.chunk_size)
    print(f"Done: {summary}")
```
In `__main__`, add before the final `else`:
```python
    elif cmd == "ingest":
        ingest_command(sys.argv[2:])
```

- [ ] **Step 6: Verify the CLI wiring parses (no network)**

Run:
```bash
.venv/bin/python nyc_parking_signs.py ingest --token "" 2>&1 | head -3
```
Expected: prints `Missing token: pass --token or set VALTOWN_API_TOKEN` and exits non-zero, proving the subcommand is wired.

- [ ] **Step 7: Commit**

```bash
git add nyc_parking_signs.py tests/test_nyc_parking_signs.py
git commit -m "feat: full-replace ingest via Val Town SQLite REST API"
```

---

### Task 4: Geohash parity gate (Python fixture → Deno assertion)

**Files:**
- Test: `tests/test_nyc_parking_signs.py` (fixture generator)
- Create: `tests/fixtures/geohash_fixture.json`
- Create: `val_lib/geohash_parity_test.ts`

**Interfaces:**
- Produces: `tests/fixtures/geohash_fixture.json` — a list of `{"lat", "lon", "geohash6"}` computed by `pygeohash`. The Deno test asserts `ngeohash.encode(lat, lon, 6)` equals each `geohash6`. Locks the cross-language invariant before the query val relies on it.

- [ ] **Step 1: Write the fixture-generating test**

Append to `tests/test_nyc_parking_signs.py`:
```python
import json
from pathlib import Path

_FIXTURE = Path(__file__).parent / "fixtures" / "geohash_fixture.json"
_POINTS = [
    (40.645, -74.010), (40.6455, -74.0102), (40.630, -74.000),
    (40.660, -74.020), (40.6501, -74.0087), (40.641, -73.995),
]


def test_generate_geohash_fixture():
    _FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    data = [{"lat": la, "lon": lo, "geohash6": compute_geohash6(la, lo)}
            for la, lo in _POINTS]
    _FIXTURE.write_text(json.dumps(data, indent=2))
    assert _FIXTURE.exists()
    assert all(len(d["geohash6"]) == 6 for d in data)
```

- [ ] **Step 2: Run it to generate the fixture**

Run: `.venv/bin/python -m pytest tests/test_nyc_parking_signs.py -k geohash_fixture -v`
Expected: PASS, and `tests/fixtures/geohash_fixture.json` now exists with 6 entries.

- [ ] **Step 3: Write the Deno parity test**

Create `val_lib/geohash_parity_test.ts`:
```ts
import ngeohash from "https://esm.sh/ngeohash@0.6.3";
import { assertEquals } from "https://deno.land/std@0.224.0/assert/mod.ts";

Deno.test("ngeohash precision-6 matches the pygeohash fixture", async () => {
  const raw = await Deno.readTextFile(
    new URL("../tests/fixtures/geohash_fixture.json", import.meta.url),
  );
  const fixture = JSON.parse(raw) as { lat: number; lon: number; geohash6: string }[];
  for (const { lat, lon, geohash6 } of fixture) {
    assertEquals(ngeohash.encode(lat, lon, 6), geohash6, `mismatch at ${lat},${lon}`);
  }
});
```

- [ ] **Step 4: Run the Deno parity test**

Run: `deno test --allow-read val_lib/geohash_parity_test.ts`
Expected: `ok`. If it fails, the two libraries disagree — STOP and resolve (try a different pin/lib) before continuing; the whole query design depends on this.

- [ ] **Step 5: Commit**

```bash
git add tests/test_nyc_parking_signs.py tests/fixtures/geohash_fixture.json val_lib/geohash_parity_test.ts
git commit -m "test: gate Python/JS geohash parity at precision 6"
```

---

### Task 5: Verify REST-write ↔ query-val-read DB scoping (round-trip)

**Files:** none (manual verification; requires the Val Town API token)

This gates the query val: it proves the DB the REST API writes to is the DB `std/sqlite/global.ts` reads. Do it before Task 6.

- [ ] **Step 1: Write a sentinel row via the REST API**

Run (replace `<API_TOKEN>`):
```bash
curl -s -X POST "https://api.val.town/v1/sqlite/batch" \
  -H "Authorization: Bearer <API_TOKEN>" -H "Content-Type: application/json" \
  -d '{"statements":[
    "CREATE TABLE IF NOT EXISTS scope_probe (k TEXT PRIMARY KEY, v TEXT)",
    {"sql":"INSERT OR REPLACE INTO scope_probe (k,v) VALUES (?,?)","args":["probe","hello-global"]}
  ]}'
```
Expected: a JSON array of result objects, no error.

- [ ] **Step 2: Read it from a throwaway val using `std/sqlite/global.ts`**

Create a temporary Val Town HTTP val with this body and open its URL:
```ts
import { sqlite } from "https://esm.town/v/std/sqlite/global.ts";
export default async function () {
  const res = await sqlite.execute("SELECT v FROM scope_probe WHERE k='probe'");
  return Response.json({ rows: res.rows });
}
```
Expected: `{"rows":[{"v":"hello-global"}]}`.

- [ ] **Step 3: Decide the query val's import path**

- If Step 2 returned `hello-global`: the query val uses `std/sqlite/global.ts` (as planned). ✓
- If it returned no rows: the REST API targets a different DB. Before proceeding, invoke the **valtown:sqlite-storage** skill and resolve which import the query val must use so it reads REST-API-written data. Do NOT build Task 6 until a probe round-trips.

- [ ] **Step 4: Clean up the probe**

```bash
curl -s -X POST "https://api.val.town/v1/sqlite/batch" \
  -H "Authorization: Bearer <API_TOKEN>" -H "Content-Type: application/json" \
  -d '{"statements":["DROP TABLE IF EXISTS scope_probe"]}'
```
Delete the throwaway val. (No commit — this task changes no files.)

---

### Task 6: Rewrite the query val to read from SQLite

**Files:**
- Modify: `parking_score.val.ts` (remove Socrata path, add geohash lookup)
- Create: `val_lib/query_logic_test.ts`

**Interfaces:**
- Consumes: the `parking_signs` table (Task 3) and the geohash parity invariant (Task 4); the verified import path (Task 5).
- Produces (exported for tests): `signCellKeys(lat: number, lon: number) -> string[]` (query cell + up to 8 neighbors, deduped); `scoreCandidates(candidates: Candidate[], lat: number, lon: number, radiusFt: number, ny: {weekday: string; minutes: number}) -> object` (the non-suspended response body, pure — no SQLite).
- `Candidate = { lat: number; lon: number; on_street: string|null; side_of_street: string|null; description: string }`.

**Preserve verbatim in `parking_score.val.ts`** (do not edit these existing definitions): `haversineFt`, `parseSchedule`, `parseTimeStr`, `parsedWindow`, `WEEKDAYS`, `nyNow`, `classifySign`, `ASP_SUSPENDED_2026`, `nyDateKey`, `corsJson`, `DAY_NAMES`, `DAY_PATTERN`, `TIME_PATTERN`.

**Remove from `parking_score.val.ts`:** the `proj4` import (line 7) and `proj4.defs(...)` block, `BBOX_LAT`/`BBOX_LON`, `SOCRATA_URL`, `let cache`, and the entire `fetchAndCacheSigns` function. The `Sign` interface is replaced by `Candidate`.

- [ ] **Step 1: Write the failing Deno test**

Create `val_lib/query_logic_test.ts`:
```ts
import { assert, assertEquals } from "https://deno.land/std@0.224.0/assert/mod.ts";
import { signCellKeys, scoreCandidates } from "../parking_score.val.ts";

Deno.test("signCellKeys returns the query cell plus its neighbors (deduped)", () => {
  const keys = signCellKeys(40.645, -74.010);
  assert(keys.length >= 8 && keys.length <= 9);
  assertEquals(new Set(keys).size, keys.length); // no dupes
  assert(keys.every((k) => k.length === 6));
});

Deno.test("scoreCandidates buckets by distance and classification", () => {
  const ny = { weekday: "TUESDAY", minutes: 9 * 60 }; // 09:00 Tuesday
  const near = {
    lat: 40.645, lon: -74.010, on_street: "A ST", side_of_street: "N",
    description: "NO PARKING (SANITATION BROOM SYMBOL) TUESDAY FRIDAY 8:30AM-10AM",
  };
  const far = { ...near, lat: 40.700, lon: -74.100 }; // well outside radius
  const body = scoreCandidates([near, far], 40.645, -74.010, 200, ny) as any;
  assertEquals(body.total_signs, 1);          // far one filtered by radius
  assertEquals(body.counts.active_now, 1);    // 09:00 is within 8:30-10AM Tue
  assertEquals(body.pct_active_now, 100);
  assert(Array.isArray(body.details.active_now));
});

Deno.test("scoreCandidates on empty candidate set yields zeros", () => {
  const ny = { weekday: "MONDAY", minutes: 600 };
  const body = scoreCandidates([], 40.645, -74.010, 200, ny) as any;
  assertEquals(body.total_signs, 0);
  assertEquals(body.pct_active_now, 0);
});
```

- [ ] **Step 2: Run it to verify it fails**

Run: `deno test --allow-net val_lib/query_logic_test.ts`
Expected: FAIL — `signCellKeys` / `scoreCandidates` are not exported yet.

- [ ] **Step 3: Swap imports and replace the `Sign` interface**

At the top of `parking_score.val.ts`, replace the removed `proj4` import with:
```ts
import ngeohash from "https://esm.sh/ngeohash@0.6.3";
import { sqlite } from "https://esm.town/v/std/sqlite/global.ts";
```
(Use the import path confirmed in Task 5.) Replace the `Sign` interface with:
```ts
interface Candidate {
  lat: number;
  lon: number;
  on_street: string | null;
  side_of_street: string | null;
  description: string;
}
```

- [ ] **Step 4: Add `signCellKeys` and `scoreCandidates` (exported)**

Add near the other helpers in `parking_score.val.ts`:
```ts
// Geohash-6 cell for the query point plus its 8 neighbors. Guarantees coverage
// out to ~2000 ft (the smaller cell dimension), which comfortably spans the
// intended 1-2 avenue / 3-6 block query radius.
export function signCellKeys(lat: number, lon: number): string[] {
  const center = ngeohash.encode(lat, lon, 6);
  return [...new Set([center, ...ngeohash.neighbors(center)])];
}

export function scoreCandidates(
  candidates: Candidate[],
  lat: number,
  lon: number,
  radiusFt: number,
  ny: { weekday: string; minutes: number },
) {
  const buckets: Record<string, number> = {
    active_now: 0, later_today: 0, passed_today: 0, not_today: 0, unparsed: 0,
  };
  const details: Record<string, unknown[]> = {
    active_now: [], later_today: [], passed_today: [], not_today: [], unparsed: [],
  };
  let total = 0;
  for (const sign of candidates) {
    const d = haversineFt(lat, lon, sign.lat, sign.lon);
    if (d > radiusFt) continue;
    total++;
    const schedule = parseSchedule(sign.description);
    const status = classifySign(schedule, ny);
    buckets[status]++;
    details[status].push({
      distance_ft: Math.round(d * 10) / 10,
      on_street: sign.on_street,
      side_of_street: sign.side_of_street,
      schedule,
    });
  }
  const pct = (n: number) => (total ? Math.round((1000 * n) / total) / 10 : 0);
  return {
    radius_ft: radiusFt,
    total_signs: total,
    pct_active_now: pct(buckets.active_now),
    pct_later_today: pct(buckets.later_today),
    pct_no_restriction_today: pct(buckets.not_today + buckets.passed_today),
    counts: buckets,
    details,
  };
}
```

- [ ] **Step 5: Run the Deno test to verify it passes**

Run: `deno test --allow-net val_lib/query_logic_test.ts`
Expected: 3 passed.

- [ ] **Step 6: Rewrite the handler to query SQLite**

Keep the OPTIONS block, the `lat`/`lon`/`radiusFt` parsing, the `now`/`ny`/`dateKey`/`suspensionReason` block, and the ASP short-circuit response **exactly as they are**. Replace everything from `if (!cache) cache = await fetchAndCacheSigns();` through the final `return corsJson({...})` with:
```ts
  const cellKeys = signCellKeys(lat, lon);
  const placeholders = cellKeys.map(() => "?").join(", ");
  const res = await sqlite.execute({
    sql: `SELECT lat, lon, on_street, side_of_street, sign_description
          FROM parking_signs WHERE geohash6 IN (${placeholders})`,
    args: cellKeys,
  });
  // Val Town sqlite returns rows as keyed objects (Record<string, unknown>).
  const candidates: Candidate[] = (res.rows as Record<string, unknown>[]).map((r) => ({
    lat: Number(r.lat),
    lon: Number(r.lon),
    on_street: (r.on_street as string) ?? null,
    side_of_street: (r.side_of_street as string) ?? null,
    description: (r.sign_description as string) ?? "",
  }));

  const scored = scoreCandidates(candidates, lat, lon, radiusFt, ny);
  return corsJson({
    checked_at_utc: now.toISOString(),
    checked_at_nyc: now.toLocaleString("en-US", { timeZone: "America/New_York" }),
    weekday: ny.weekday,
    asp_suspended_today: false,
    ...scored,
  });
```

- [ ] **Step 7: Update the file's top comment**

Replace the leading comment block (describing the cold-start Socrata fetch) with:
```ts
// Val Town HTTP val. Public read endpoint. Reads precomputed, geohash-indexed
// signs from Val Town SQLite (populated by `nyc_parking_signs.py ingest` via the
// Val Town SQLite REST API) and scores a point:
//   https://nearby-asp-rules.val.run?lat=40.6435&lon=-74.0089&radius=200
```

- [ ] **Step 8: Type-check the val locally**

Run: `deno check parking_score.val.ts`
Expected: no errors. (Resolves remote imports; requires network.)

- [ ] **Step 9: Commit**

```bash
git add parking_score.val.ts val_lib/query_logic_test.ts
git commit -m "feat: query val reads geohash-indexed signs from Val Town SQLite"
```

---

### Task 7: End-to-end acceptance verification

**Files:** none (deploy + verification only). Requires the Val Town API token.

**Interfaces:** Consumes all prior tasks. Proves the brief's acceptance criteria.

- [ ] **Step 1: Run a full ingest against Val Town SQLite**

Run:
```bash
export VALTOWN_API_TOKEN="<API_TOKEN>"
.venv/bin/python nyc_parking_signs.py ingest
```
Expected: prints raw count, in-bbox count, per-batch progress, ending `Done: {'batches': N, 'rows_sent': M}` with no errors.

- [ ] **Step 2: Confirm the row count matches the local cache and dedup held**

Run:
```bash
.venv/bin/python nyc_parking_signs.py fetch   # regenerates signs_11220.json
.venv/bin/python -c "import json; print('local:', len(json.load(open('signs_11220.json'))))"
curl -s -X POST "https://api.val.town/v1/sqlite/execute" \
  -H "Authorization: Bearer $VALTOWN_API_TOKEN" -H "Content-Type: application/json" \
  -d '{"statement":"SELECT COUNT(*) AS n FROM parking_signs"}'
```
Expected: the DB `n` equals `rows_sent` from Step 1 and is ≤ the local count (equal unless rows were dropped for a missing `:id`, which should be zero).

- [ ] **Step 3: Verify ingest idempotency (full-replace does not grow the table)**

Run `.venv/bin/python nyc_parking_signs.py ingest` again, then re-run the `SELECT COUNT(*)` from Step 2. Expected: `n` is unchanged across the repeat.

- [ ] **Step 4: Deploy the rewritten query val**

Deploy `parking_score.val.ts` to the existing `nearby-asp-rules` val (same public URL). Confirm it loads by hitting it (Step 5).

- [ ] **Step 5: Compare query output to local scoring at 3 coordinates**

For each of 3 Sunset Park coordinates, at an active and an inactive time, compare the endpoint JSON to the local `score` (same classification logic):
```bash
curl -s "<query-url>?lat=40.645&lon=-74.010&radius=1500" | python3 -m json.tool
.venv/bin/python nyc_parking_signs.py score 40.645 -74.010 1500
```
Expected: response has the full key set (`checked_at_utc`, `checked_at_nyc`, `weekday`, `asp_suspended_today`, `radius_ft`, `total_signs`, `pct_active_now`, `pct_later_today`, `pct_no_restriction_today`, `counts`, `details`); `total_signs` and bucket counts agree with the local `score` output.

- [ ] **Step 6: Verify the ASP suspension path**

On a known suspended date, or by checking the field directly:
```bash
curl -s "<query-url>?lat=40.645&lon=-74.010" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('asp_suspended_today'), d.get('suspension_reason'))"
```
Expected on 2026-07-23: `True Tisha B'Av`. On a non-suspended date: `False None`.

- [ ] **Step 7: Verify CORS + the browser artifact end-to-end**

Run:
```bash
curl -s -D - -o /dev/null "<query-url>?lat=40.645&lon=-74.010" | grep -i "access-control-allow-origin"
curl -s -o /dev/null -w "%{http_code}\n" -X OPTIONS "<query-url>"
```
Expected: header `access-control-allow-origin: *` present; OPTIONS returns 200. Then load the existing browser artifact and confirm it still fetches and renders.

- [ ] **Step 8: Confirm cold-start latency dropped**

Run (after the val goes cold, or on first hit post-deploy):
```bash
curl -s -o /dev/null -w "cold: %{time_total}s\n" "<query-url>?lat=40.645&lon=-74.010"
curl -s -o /dev/null -w "warm: %{time_total}s\n" "<query-url>?lat=40.645&lon=-74.010"
```
Expected: cold time meaningfully lower than the old version's (no Socrata round-trip, no proj4 loop). Record both numbers in the commit message.

- [ ] **Step 9: Final commit**

```bash
git commit --allow-empty -m "test: verify acceptance criteria (count, dedup, query parity, ASP, CORS, latency)"
```

---

## Self-Review

**Spec coverage:**
- Local ingest script (fetch/reproject/geohash/full-replace push/idempotency) → Tasks 1-3. ✓
- Geohash precision 6 + parity gate → Tasks 1, 4. ✓
- Direct REST SQL ingest, no ingest val → Task 3. ✓
- DB scoping verification (global.ts) → Task 5. ✓
- Query val rewrite (ports, removals, geohash lookup, keyed-object rows, response shape) → Task 6. ✓
- Uniqueness on `socrata_id` → Task 3 (schema), full-replace idempotency → Task 7 Step 3. ✓
- Bearer API-token auth via `VALTOWN_API_TOKEN` → Tasks 3, 7. ✓
- Stale-row cleanup: solved by full-replace, no separate task needed. ✓
- All acceptance criteria → Task 7. ✓

**Placeholder scan:** No TBD/TODO. Task 5 Step 3's branch ("if the probe doesn't round-trip, invoke valtown:sqlite-storage") is a real decision gate with a concrete action, not a placeholder. All code steps contain complete code.

**Type consistency:** `Candidate` (query) defined where produced and used consistently. Python `sqlite_batch` / `ingest_full_replace` / `build_ingest_rows` / `compute_geohash6` and TS `signCellKeys` / `scoreCandidates` names match across definition, tests, and call sites. `VALTOWN_SQLITE_BATCH_URL` is defined in Task 3 Step 3 and imported by the Task 3 test. Response keys match the current `parking_score.val.ts` exactly — no field removed (the current shape is already SQLite-compatible).
