import pygeohash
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
    }
    assert r["socrata_id"] == "row-abcd.1234_wxyz"
    assert r["order_number"] == "S-01668902"
    assert r["geohash6"] == compute_geohash6(40.6455, -74.0102)


def test_build_ingest_rows_skips_rows_without_socrata_id():
    bad = _raw_sign()
    del bad[":id"]
    assert build_ingest_rows([_raw_sign(), bad]) == build_ingest_rows([_raw_sign()])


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
