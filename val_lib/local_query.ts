// Local queryability harness. Confirms the geohash-indexed rows written by
//   python nyc_parking_signs.py ingest --sqlite <path>
// are queryable by the SAME cell logic and SQL the deployed val uses, without
// touching Val Town. Reuses the real signCellKeys + scoreCandidates from the val.
//
//   deno task query [dbPath] [lat] [lon] [radiusFt]
//
// Defaults: signs.sqlite, a Sunset Park point, 200 ft.

import { Database } from "jsr:@db/sqlite@0.12";
import { signCellKeys, scoreCandidates } from "../parking_score.val.ts";

// Mirrors nyNow() in parking_score.val.ts (not exported there). Pulls the real
// America/New_York wall-clock time so active_now / later_today reflect reality.
function nyNow(now: Date): { weekday: string; minutes: number } {
  const fmt = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    weekday: "long",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
  const parts = fmt.formatToParts(now);
  const weekday = parts.find((p) => p.type === "weekday")!.value.toUpperCase();
  let hour = parseInt(parts.find((p) => p.type === "hour")!.value, 10);
  const minute = parseInt(parts.find((p) => p.type === "minute")!.value, 10);
  if (hour === 24) hour = 0;
  return { weekday, minutes: hour * 60 + minute };
}

const [dbArg, latArg, lonArg, radiusArg] = Deno.args;
const dbPath = dbArg ?? "signs.sqlite";
const lat = latArg ? parseFloat(latArg) : 40.6435;
const lon = lonArg ? parseFloat(lonArg) : -74.0089;
const radiusFt = radiusArg ? parseFloat(radiusArg) : 200;

const db = new Database(dbPath, { readonly: true });

// The exact cell set + SQL the live val runs in parking_score.val.ts.
const cellKeys = signCellKeys(lat, lon);
const placeholders = cellKeys.map(() => "?").join(", ");
const rows = db.prepare(
  `SELECT lat, lon, on_street, side_of_street, sign_description,
          days, start_min, end_min
   FROM parking_signs WHERE geohash6 IN (${placeholders})`,
).all(...cellKeys) as Record<string, unknown>[];

const total = db.prepare("SELECT COUNT(*) AS n FROM parking_signs").get() as { n: number };
db.close();

const candidates = rows.map((r) => ({
  lat: Number(r.lat),
  lon: Number(r.lon),
  on_street: (r.on_street as string) ?? null,
  side_of_street: (r.side_of_street as string) ?? null,
  days: r.days ? (r.days as string).split(",").filter(Boolean) : [],
  start_min: r.start_min == null ? null : Number(r.start_min),
  end_min: r.end_min == null ? null : Number(r.end_min),
  raw: (r.sign_description as string) ?? "",
}));

const ny = nyNow(new Date());
const scored = scoreCandidates(candidates, lat, lon, radiusFt, ny) as Record<string, unknown>;

console.log(JSON.stringify({
  db: dbPath,
  rows_in_table: total.n,
  query_point: { lat, lon },
  cell_keys: cellKeys,
  rows_in_cells: rows.length,
  ny,
  ...scored,
}, null, 2));
