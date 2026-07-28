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
