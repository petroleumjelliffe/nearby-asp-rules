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
