-- signs.sqlite schema (generated 2026-07-30T12:28:07Z from signs.sqlite)

CREATE TABLE parking_signs (
  geohash6 TEXT,
  lat REAL,
  lon REAL,
  on_street TEXT,
  side_of_street TEXT,
  sign_description TEXT,
  days TEXT,
  start_min INTEGER,
  end_min INTEGER
);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX idx_geohash ON parking_signs(geohash6);

-- stats
rows: 90479
distinct geohash6: 319
distinct geohash5: 16
no days: 35
no start_min: 38
bbox lat: 40.5717 .. 40.7389
bbox lon: -74.0407 .. -73.8581

-- meta table
ingested_at = 2026-07-29T23:31:39.153194+00:00
row_count = 90479

-- signs per geohash6 cell: max/min
max per cell: 558
min per cell: 1
median-ish per cell: 283.633228840125

-- sample rows
geohash6  lat       lon        on_street         side_of_street  days            start_min  end_min
--------  --------  ---------  ----------------  --------------  --------------  ---------  -------
dr5rk4    40.66496  -73.99637  19 STREET         S               TUESDAY,FRIDAY  0          180    
dr5rhb    40.60814  -73.96095  EAST   12 STREET  E               TUESDAY         510        600    
dr5rk6    40.66189  -73.98746  CALDER PLACE      E               THURSDAY        510        600    
dr5rkp    40.68896  -73.99518  AMITY STREET      S               TUESDAY         540        630    
dr5rq4    40.66233  -73.9107   LIVONIA AVENUE    N               TUESDAY,FRIDAY  690        780    
