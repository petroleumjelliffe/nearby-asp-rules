import json
import pygeohash
from pathlib import Path
from nyc_parking_signs import compute_geohash6, build_ingest_rows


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
        "days", "start_min", "end_min", "parse_status",
    }
    assert r["socrata_id"] == "row-abcd.1234_wxyz"
    assert r["order_number"] == "S-01668902"
    assert r["geohash6"] == compute_geohash6(40.6455, -74.0102)


def test_build_ingest_rows_parses_typed_schedule():
    # "... TUESDAY FRIDAY 8:30AM-10AM"
    r = build_ingest_rows([_raw_sign()])[0]
    assert r["days"] == "TUESDAY,FRIDAY"      # normalized full names, week order
    assert r["start_min"] == 8 * 60 + 30      # 510
    assert r["end_min"] == 10 * 60            # 600
    assert r["parse_status"] == "ok"


def test_build_ingest_rows_marks_no_days():
    s = _raw_sign()
    s["sign_description"] = "NO STANDING ANYTIME"
    r = build_ingest_rows([s])[0]
    assert r["days"] == ""
    assert r["start_min"] is None and r["end_min"] is None
    assert r["parse_status"] == "no_days"


def test_build_ingest_rows_marks_no_time():
    s = _raw_sign()
    s["sign_description"] = "NO PARKING (SANITATION BROOM SYMBOL) WEDNESDAY"
    r = build_ingest_rows([s])[0]
    assert r["days"] == "WEDNESDAY"
    assert r["start_min"] is None and r["end_min"] is None
    assert r["parse_status"] == "no_time"


def _sign_with(desc):
    s = _raw_sign()
    s["sign_description"] = desc
    return s


def test_build_ingest_rows_parses_midnight_as_start():
    r = build_ingest_rows([_sign_with(
        "NO PARKING (SANITATION BROOM SYMBOL) TUESDAY FRIDAY MIDNIGHT-3AM")])[0]
    assert r["days"] == "TUESDAY,FRIDAY"
    assert r["start_min"] == 0          # midnight = 0 minutes since midnight
    assert r["end_min"] == 3 * 60
    assert r["parse_status"] == "ok"


def test_build_ingest_rows_parses_noon_as_start():
    r = build_ingest_rows([_sign_with(
        "NO PARKING (SANITATION BROOM SYMBOL) MONDAY THURSDAY NOON-1:30PM")])[0]
    assert r["start_min"] == 12 * 60    # noon = 720
    assert r["end_min"] == 13 * 60 + 30
    assert r["parse_status"] == "ok"


def test_build_ingest_rows_parses_noon_as_end():
    r = build_ingest_rows([_sign_with(
        "NO PARKING (SANITATION BROOM SYMBOL) TUESDAY 10:30AM-NOON")])[0]
    assert r["start_min"] == 10 * 60 + 30
    assert r["end_min"] == 12 * 60      # noon = 720
    assert r["parse_status"] == "ok"


def test_build_ingest_rows_parses_to_separator_word():
    r = build_ingest_rows([_sign_with(
        "NIGHT REGULATION NO PARKING (SANITATION) MIDNIGHT TO 3AM MON & THURS")])[0]
    assert r["days"] == "MONDAY,THURSDAY"
    assert r["start_min"] == 0
    assert r["end_min"] == 3 * 60
    assert r["parse_status"] == "ok"


def test_build_ingest_rows_parses_to_separator_digits():
    r = build_ingest_rows([_sign_with(
        "NO PARKING (SANITATION BROOM SYMBOL) TUES & FRI 11:30AM TO 1PM")])[0]
    assert r["start_min"] == 11 * 60 + 30
    assert r["end_min"] == 13 * 60
    assert r["parse_status"] == "ok"


def test_build_ingest_rows_skips_rows_without_socrata_id():
    bad = _raw_sign()
    del bad[":id"]
    assert build_ingest_rows([_raw_sign(), bad]) == build_ingest_rows([_raw_sign()])


def test_build_ingest_rows_dedups_socrata_id():
    first = _raw_sign()
    dupe = _raw_sign()
    dupe["order_number"] = "S-99999999"
    dupe["on_street"] = "DIFFERENT STREET"

    rows = build_ingest_rows([first, dupe])

    assert len(rows) == 1
    assert rows[0]["order_number"] == first["order_number"]
    assert rows[0]["on_street"] == first["on_street"]


from nyc_parking_signs import ingest_full_replace, VALTOWN_SQLITE_BATCH_URL


def sql_text(s):
    """A batch statement may be a raw SQL string or a {'sql', 'args'} dict."""
    return s if isinstance(s, str) else s["sql"]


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
         "geohash6": "dr5rkq", "days": "TUESDAY", "start_min": 510, "end_min": 600,
         "parse_status": "ok"}
        for i in range(250)
    ]
    summary = ingest_full_replace(rows, "api-tok", "2026-07-24T00:00:00Z", chunk_size=100)

    # every call hits the batch endpoint with the Bearer token
    assert all(c["url"] == VALTOWN_SQLITE_BATCH_URL for c in calls)
    assert all(c["headers"]["Authorization"] == "Bearer api-tok" for c in calls)

    # the FIRST batch must be the atomic wipe + first chunk, all in one call:
    # CREATE TABLE, then CREATE INDEX, then DELETE, then exactly 100 INSERTs.
    first_batch = calls[0]["json"]["statements"]
    assert len(first_batch) == 103
    assert sql_text(first_batch[0]).strip().upper().startswith("CREATE TABLE")
    assert sql_text(first_batch[1]).strip().upper().startswith("CREATE INDEX")
    assert sql_text(first_batch[2]).strip() == "DELETE FROM parking_signs"
    assert all(sql_text(s).strip().upper().startswith("INSERT") for s in first_batch[3:])

    # later batches must contain ONLY inserts -- no schema/delete split off
    # into their own separate (non-atomic) call.
    for later_call in calls[1:]:
        later_sql = [sql_text(s).strip().upper() for s in later_call["json"]["statements"]]
        assert all(sql.startswith("INSERT") for sql in later_sql)

    # 250 rows in chunks of 100 -> 3 batches total (hardcoded, not self-referential)
    assert summary == {"batches": 3, "rows_sent": 250}
    assert len(calls) == 3
    all_sql = [sql_text(s) for c in calls for s in c["json"]["statements"]]
    insert_count = sum(1 for sql in all_sql if sql.strip().upper().startswith("INSERT"))
    assert insert_count == 250


def test_ingest_full_replace_empty_still_resets(monkeypatch):
    calls = []
    monkeypatch.setattr("nyc_parking_signs.requests.post",
                        lambda url, json=None, headers=None, timeout=None: calls.append(json) or _FakeResp())
    summary = ingest_full_replace([], "t", "2026-07-24T00:00:00Z")
    # still creates schema + deletes even with no rows
    sql = [sql_text(s).strip().upper() for c in calls for s in c["statements"]]
    assert any(x.startswith("CREATE TABLE") for x in sql)
    assert any(x.startswith("DELETE") for x in sql)
    # empty rows -> exactly one batch (hardcoded, not self-referential)
    assert summary == {"batches": 1, "rows_sent": 0}
    assert len(calls) == 1


import sqlite3
from nyc_parking_signs import write_rows_to_sqlite


def _local_row(socrata_id, lat, lon, on_street="A ST"):
    return {
        "socrata_id": socrata_id, "order_number": "S-1",
        "on_street": on_street, "side_of_street": "N",
        "sign_description": "NO PARKING (SANITATION) TUESDAY 8:30AM-10AM",
        "lat": lat, "lon": lon, "geohash6": compute_geohash6(lat, lon),
        "days": "TUESDAY", "start_min": 510, "end_min": 600, "parse_status": "ok",
    }


def test_write_rows_to_sqlite_is_queryable_by_geohash6():
    conn = sqlite3.connect(":memory:")
    r = _local_row("row-1", 40.6455, -74.0102)
    write_rows_to_sqlite(conn, [r], "2026-07-29T00:00:00Z")
    got = conn.execute(
        "SELECT socrata_id, lat, lon FROM parking_signs WHERE geohash6 = ?",
        (r["geohash6"],),
    ).fetchall()
    assert got == [("row-1", 40.6455, -74.0102)]


def test_write_rows_to_sqlite_full_replace_wipes_prior_rows():
    conn = sqlite3.connect(":memory:")
    write_rows_to_sqlite(conn, [_local_row("old-1", 40.6455, -74.0102)], "t1")
    write_rows_to_sqlite(conn, [_local_row("new-1", 40.6300, -74.0000)], "t2")
    ids = [r[0] for r in conn.execute(
        "SELECT socrata_id FROM parking_signs").fetchall()]
    assert ids == ["new-1"]


def test_write_rows_to_sqlite_persists_geohash_index():
    conn = sqlite3.connect(":memory:")
    write_rows_to_sqlite(conn, [_local_row("a", 40.64, -74.01)], "t")
    indexes = [r[1] for r in conn.execute(
        "PRAGMA index_list(parking_signs)").fetchall()]
    assert "idx_geohash" in indexes


def test_write_rows_to_sqlite_returns_count():
    conn = sqlite3.connect(":memory:")
    summary = write_rows_to_sqlite(
        conn, [_local_row("a", 40.64, -74.01), _local_row("b", 40.65, -74.02)], "t")
    assert summary == {"rows_sent": 2}


from nyc_parking_signs import write_minimized_sqlite

# Columns the query val actually reads (parking_score.val.ts SELECT). The
# minimized artifact must carry exactly these, in this order, plus the index.
_MIN_COLS = ["geohash6", "lat", "lon", "on_street", "side_of_street",
             "sign_description", "days", "start_min", "end_min"]


def test_write_minimized_sqlite_strips_to_essential_columns(tmp_path):
    out = tmp_path / "signs.sqlite"
    write_minimized_sqlite([_local_row("a", 40.6455, -74.0102)], str(out),
                           "2026-07-29T00:00:00Z")
    conn = sqlite3.connect(str(out))
    cols = [r[1] for r in conn.execute("PRAGMA table_info(parking_signs)")]
    assert cols == _MIN_COLS  # no id/socrata_id/order_number/parse_status/ingested_at


def test_write_minimized_sqlite_is_queryable_by_geohash_and_indexed(tmp_path):
    out = tmp_path / "signs.sqlite"
    write_minimized_sqlite([_local_row("a", 40.6455, -74.0102)], str(out), "t")
    conn = sqlite3.connect(str(out))
    gh = compute_geohash6(40.6455, -74.0102)
    got = conn.execute(
        "SELECT on_street FROM parking_signs WHERE geohash6 = ?", (gh,)).fetchall()
    assert got == [("A ST",)]
    indexes = [r[1] for r in conn.execute("PRAGMA index_list(parking_signs)")]
    assert "idx_geohash" in indexes


def test_write_minimized_sqlite_writes_meta_and_gzip(tmp_path):
    out = tmp_path / "signs.sqlite"
    summary = write_minimized_sqlite(
        [_local_row("a", 40.64, -74.01), _local_row("b", 40.65, -74.02)],
        str(out), "2026-07-29T00:00:00Z")
    assert (tmp_path / "signs.sqlite.gz").exists()
    conn = sqlite3.connect(str(out))
    meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    assert meta["ingested_at"] == "2026-07-29T00:00:00Z"
    assert meta["row_count"] == "2"
    assert summary["rows"] == 2
    assert summary["gz_bytes"] > 0 and summary["sqlite_bytes"] > 0


from nyc_parking_signs import reproject_and_filter


class _FakeTransformer:
    """always_xy transformer stub: treats the input coords as lon/lat already
    so tests can drive reproject_and_filter's bbox guard without pyproj."""
    def transform(self, x, y):
        return (x, y)  # (lon, lat)


def test_reproject_and_filter_covers_brooklyn_and_rejects_outside(monkeypatch):
    monkeypatch.setattr("nyc_parking_signs._get_transformer", lambda: _FakeTransformer())
    # Greenpoint-ish: in Brooklyn, but north of the old 11220 box (max 40.665).
    in_brooklyn = {"sign_x_coord": -73.95, "sign_y_coord": 40.70}
    # North of Brooklyn entirely (Manhattan) -> must be dropped by the guard.
    outside = {"sign_x_coord": -73.95, "sign_y_coord": 40.80}
    out = reproject_and_filter([in_brooklyn, outside])
    assert [round(s["lat"], 2) for s in out] == [40.70]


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
