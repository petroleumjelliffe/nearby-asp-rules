"""Render a heatmap of how restricted Brooklyn curbs are at a given moment.

Reads the precomputed sign dataset, classifies every sign against a wall-clock
time in America/New_York, and colors a ~150m (geohash-7) grid by the share of
signs that are actively in force.

The per-cell value is pooled over the cell plus its 8 neighbors: a geohash-7
cell holds only ~12 signs on its own, so an unpooled percentage quantizes into
twelfths and swings wildly on a single sign. Pooling raises the sample behind
each estimate to ~100 while keeping the placement at 150m.

    python heatmap.py                      # right now
    python heatmap.py --at TUESDAY:09:30   # a specific slice
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pygeohash

DB_PATH = Path(__file__).parent / "signs.sqlite"
OUT_PATH = Path(__file__).parent / "heatmap.html"
PRECISION = 7
NY = ZoneInfo("America/New_York")

# Values above this read as fully saturated. Citywide peak occupancy is ~17%
# and the worst geohash-6 cell hits 54%, so 50 puts the top of the ramp at
# roughly the real-world maximum rather than at an unreachable 100%.
PCT_CLAMP = 50.0


def ny_now() -> tuple[str, int, str]:
    """Current NYC weekday, minutes since midnight, and a display string."""
    now = datetime.now(NY)
    weekday = now.strftime("%A").upper()
    return weekday, now.hour * 60 + now.minute, now.strftime("%A %-I:%M %p")


def parse_at(spec: str) -> tuple[str, int, str]:
    """Parse a --at value like 'TUESDAY:09:30' into the same triple."""
    day, _, clock = spec.partition(":")
    hour, _, minute = clock.partition(":")
    weekday = day.strip().upper()
    minutes = int(hour) * 60 + int(minute or 0)
    hour12 = int(hour) % 12 or 12
    meridiem = "AM" if int(hour) < 12 else "PM"
    return weekday, minutes, f"{weekday.title()} {hour12}:{int(minute or 0):02d} {meridiem}"


def load_cells(weekday: str, minutes: int) -> tuple[dict, dict]:
    """Per-geohash7 cell: (active, total) counts and the dominant street name.

    A sign is active when the query weekday is in its `days` list and the query
    minute falls inside [start_min, end_min]. That matches `classify` in
    parking_score.val.ts; no window in the dataset crosses midnight, so the
    plain range comparison is safe.
    """
    counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    streets: dict[str, defaultdict[str, int]] = defaultdict(lambda: defaultdict(int))

    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(
        "SELECT lat, lon, on_street, days, start_min, end_min FROM parking_signs"
    )
    for lat, lon, on_street, days, start_min, end_min in rows:
        cell = pygeohash.encode(lat, lon, precision=PRECISION)
        counts[cell][1] += 1
        if on_street:
            streets[cell][on_street.strip()] += 1
        if not days or weekday not in days.split(","):
            continue
        if start_min is None or end_min is None:
            continue
        if start_min <= minutes <= end_min:
            counts[cell][0] += 1
    conn.close()

    top_street = {
        cell: max(names.items(), key=lambda kv: kv[1])[0] for cell, names in streets.items()
    }
    return counts, top_street


def neighbors(cell: str, lat_err: float, lon_err: float) -> list[str]:
    """The 8 cells surrounding `cell`, found by stepping one full cell width.

    pygeohash exposes get_adjacent, but walking the center by ±2*error is
    exact for a regular grid and keeps the diagonals a single step too.
    """
    center = pygeohash.decode_exactly(cell)
    out = []
    for dlat in (-1, 0, 1):
        for dlon in (-1, 0, 1):
            if dlat == 0 and dlon == 0:
                continue
            out.append(
                pygeohash.encode(
                    center.latitude + dlat * 2 * lat_err,
                    center.longitude + dlon * 2 * lon_err,
                    precision=PRECISION,
                )
            )
    return out


def build_features(counts: dict, top_street: dict) -> tuple[list, float, float]:
    """Pool each cell with its 8 neighbors and emit compact rows for the page.

    Every geohash-7 cell is the same size in degrees, so the half-extents ship
    once and each row carries only [lat, lon, pct, pooled_n, own_n, street].
    """
    sample = next(iter(counts))
    exact = pygeohash.decode_exactly(sample)
    lat_err, lon_err = exact.latitude_error, exact.longitude_error

    rows = []
    for cell, (own_active, own_total) in counts.items():
        active, total = own_active, own_total
        for nb in neighbors(cell, lat_err, lon_err):
            if nb in counts:
                active += counts[nb][0]
                total += counts[nb][1]
        center = pygeohash.decode_exactly(cell)
        rows.append(
            [
                round(center.latitude, 5),
                round(center.longitude, 5),
                round(100.0 * active / total, 1),
                total,
                own_total,
                top_street.get(cell, ""),
            ]
        )
    return rows, lat_err, lon_err


# Sequential ramp, pale green -> amber -> deep red. Percentage is a magnitude,
# not a polarity, so lightness has to fall monotonically across the ramp --
# that keeps it readable in grayscale and under red-green color blindness,
# where the hue channel alone carries nothing. Hue still does the semantic
# work everyone reads instantly: green means park, red means don't.
# Steps are spaced by even OKLab lightness (0.960 -> 0.385, deltas 0.107-0.125),
# so equal percentage differences look like equal color differences.
RAMP = [
    (0.00, "#edf5e6"),
    (0.20, "#c2d8a8"),
    (0.40, "#c9a84e"),
    (0.60, "#c4702f"),
    (0.80, "#a83a26"),
    (1.00, "#7a1c17"),
]


def render(rows, lat_err, lon_err, label, stamp) -> str:
    payload = {
        "cells": rows,
        "latErr": lat_err,
        "lonErr": lon_err,
        "clamp": PCT_CLAMP,
        "ramp": RAMP,
        "label": label,
        "stamp": stamp,
    }
    return TEMPLATE.replace("__DATA__", json.dumps(payload, separators=(",", ":")))


TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Brooklyn curb restrictions — live heatmap</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<style>
  html, body { margin: 0; height: 100%; }
  #map { position: absolute; inset: 0; background: #f7f7f5; }
  .panel {
    position: absolute; z-index: 500; top: 1rem; left: 1rem; width: 15rem;
    background: rgba(255,255,255,.94); border-radius: 10px; padding: .85rem 1rem 1rem;
    box-shadow: 0 2px 12px rgba(0,0,0,.18);
    font: 13px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
    color: #1a1a19;
  }
  .panel h1 { font-size: 15px; margin: 0 0 .15rem; letter-spacing: -0.01em; }
  .panel .when { font-weight: 600; margin: 0 0 .6rem; }
  .panel p { margin: .5rem 0 0; color: #52514e; font-size: 12px; }
  .bar { height: 10px; border-radius: 3px; margin: .1rem 0 .25rem; }
  .ticks { display: flex; justify-content: space-between; font-size: 11px; color: #52514e; }
  .leaflet-tooltip.cell { font: 12px/1.45 ui-monospace, SFMono-Regular, Menlo, monospace; }
  .leaflet-tooltip.cell b { font-size: 13px; }
</style>
</head>
<body>
<div id="map"></div>
<div class="panel">
  <h1>Brooklyn curb restrictions</h1>
  <p class="when" id="when"></p>
  <div class="bar" id="bar"></div>
  <div class="ticks"><span>0%</span><span id="mid"></span><span id="max"></span></div>
  <p>Share of street-cleaning signs actively in force. Each ~150&nbsp;m cell is
     pooled with its 8 neighbours, so a value rests on ~100 signs.</p>
  <p id="stamp"></p>
</div>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
const DATA = __DATA__;

// Piecewise-linear interpolation through the ramp stops, in sRGB. The stops are
// close enough together that a fancier color space buys nothing visible.
const stops = DATA.ramp.map(([t, hex]) => [t, [
  parseInt(hex.slice(1, 3), 16), parseInt(hex.slice(3, 5), 16), parseInt(hex.slice(5, 7), 16),
]]);
function color(pct) {
  const t = Math.min(pct / DATA.clamp, 1);
  for (let i = 1; i < stops.length; i++) {
    if (t <= stops[i][0]) {
      const [t0, c0] = stops[i - 1], [t1, c1] = stops[i];
      const k = (t - t0) / (t1 - t0);
      const c = c0.map((v, j) => Math.round(v + k * (c1[j] - v)));
      return `rgb(${c[0]},${c[1]},${c[2]})`;
    }
  }
  return DATA.ramp[DATA.ramp.length - 1][1];
}

const map = L.map('map', { preferCanvas: true, zoomControl: true });
L.tileLayer('https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png', {
  attribution: '&copy; OpenStreetMap contributors &copy; CARTO · signs: NYC Open Data nfid-uabd',
  maxZoom: 19,
}).addTo(map);

// Canvas renderer: 7,600 rectangles as SVG paths would crawl.
const layer = L.canvas({ padding: 0.3 });
const bounds = L.latLngBounds([]);
for (const [lat, lon, pct, n, ownN, street] of DATA.cells) {
  const b = [[lat - DATA.latErr, lon - DATA.lonErr], [lat + DATA.latErr, lon + DATA.lonErr]];
  bounds.extend(b);
  L.rectangle(b, {
    renderer: layer, stroke: false, fillColor: color(pct), fillOpacity: 0.72,
  }).addTo(map).bindTooltip(
    `<b>${pct.toFixed(1)}% active</b><br>${street || 'unnamed'}<br>` +
    `${ownN} signs here · ${n} pooled`,
    { className: 'cell', sticky: true },
  );
}
map.fitBounds(bounds);

// Legend gradient is generated from the same ramp the cells use, so the two
// can never drift apart.
document.getElementById('bar').style.background =
  `linear-gradient(to right, ${DATA.ramp.map(([t, hex]) => `${hex} ${t * 100}%`).join(', ')})`;
document.getElementById('when').textContent = DATA.label;
document.getElementById('mid').textContent = (DATA.clamp / 2) + '%';
document.getElementById('max').textContent = DATA.clamp + '%+';
document.getElementById('stamp').textContent = 'Generated ' + DATA.stamp;
</script>
</body>
</html>
"""


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--at", help="slice to render, e.g. TUESDAY:09:30 (default: now in NYC)")
    ap.add_argument("--out", type=Path, default=OUT_PATH)
    args = ap.parse_args()

    weekday, minutes, label = parse_at(args.at) if args.at else ny_now()
    counts, top_street = load_cells(weekday, minutes)
    rows, lat_err, lon_err = build_features(counts, top_street)

    stamp = datetime.now(NY).strftime("%Y-%m-%d %H:%M %Z")
    args.out.write_text(render(rows, lat_err, lon_err, label, stamp))

    active = sum(c[0] for c in counts.values())
    total = sum(c[1] for c in counts.values())
    print(f"{label}: {active:,}/{total:,} signs active ({100.0 * active / total:.1f}% citywide)")
    print(f"{len(rows):,} cells -> {args.out} ({args.out.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
