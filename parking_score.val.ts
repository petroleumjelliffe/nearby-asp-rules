// Val Town HTTP val. Public read endpoint. Reads a precomputed, geohash-indexed
// SQLite file hosted on GitHub Pages (built by `nyc_parking_signs.py ingest
// --minimize`), loads it into an in-memory sql.js database once per container,
// and scores a point:
//   https://nearby-asp-rules.val.run?lat=40.6435&lon=-74.0089&radius=200

import ngeohash from "https://esm.sh/ngeohash@0.6.3";
import initSqlJs from "https://esm.sh/sql.js@1.13.0";

// Static dataset hosted on GitHub Pages (gzipped, ~3.4 MB). No Val Town SQLite.
const DB_URL =
  "https://petroleumjelliffe.github.io/nearby-asp-rules/signs.sqlite.gz";

// Load the DB once and reuse it for the life of the container. The fetch +
// gunzip + WASM init only happens on a cold start; subsequent requests hit the
// in-memory copy. A container recycle is what picks up a re-published dataset.
let dbPromise: Promise<any> | null = null;
function getDb(): Promise<any> {
  if (!dbPromise) dbPromise = loadDb();
  return dbPromise;
}
const WASM_URL = "https://cdn.jsdelivr.net/npm/sql.js@1.13.0/dist/sql-wasm.wasm";

async function loadDb(): Promise<any> {
  // Fetch the wasm bytes ourselves and hand them to initSqlJs directly. The
  // Deno build of sql.js otherwise tries to read the wasm from the filesystem
  // (locateFile is treated as a path, not a URL), which fails.
  const wasmBinary = await (await fetch(WASM_URL)).arrayBuffer();
  const SQL = await initSqlJs({ wasmBinary });
  const resp = await fetch(DB_URL);
  if (!resp.ok) throw new Error(`fetch ${DB_URL}: ${resp.status}`);
  // Pages serves the .gz as raw bytes (no content-encoding), so decompress it
  // ourselves rather than relying on fetch's automatic handling.
  const bytes = await new Response(
    resp.body!.pipeThrough(new DecompressionStream("gzip")),
  ).arrayBuffer();
  return new SQL.Database(new Uint8Array(bytes));
}

// Schedules are parsed to typed fields once, at ingest (nyc_parking_signs.py),
// not here — this val just reads the precomputed columns and compares. See the
// "Data model" note in the design spec.
interface Candidate {
  lat: number;
  lon: number;
  on_street: string | null;
  side_of_street: string | null;
  days: string[]; // normalized full weekday names, e.g. ["TUESDAY", "FRIDAY"]
  start_min: number | null; // minutes since midnight (meridiem already resolved)
  end_min: number | null;
  raw: string; // original sign_description, for display
}

// Format minutes-since-midnight back to the display form the API returns
// (e.g. 510 -> "8:30AM", 600 -> "10AM"). Round hours drop the ":00".
function minToDisplay(m: number | null): string | null {
  if (m === null) return null;
  const hour24 = Math.floor(m / 60);
  const minute = m % 60;
  const meridiem = hour24 < 12 ? "AM" : "PM";
  const hour12 = hour24 % 12 === 0 ? 12 : hour24 % 12;
  return minute === 0
    ? `${hour12}${meridiem}`
    : `${hour12}:${String(minute).padStart(2, "0")}${meridiem}`;
}

// Same buckets as before, now from typed fields instead of a per-request parse.
function classify(sign: Candidate, ny: { weekday: string; minutes: number }) {
  if (sign.days.length === 0) return "unparsed"; // parse_status 'no_days'
  if (!sign.days.includes(ny.weekday)) return "not_today";
  if (sign.start_min === null || sign.end_min === null) return "unparsed"; // 'no_time'
  if (ny.minutes >= sign.start_min && ny.minutes <= sign.end_min) return "active_now";
  if (ny.minutes < sign.start_min) return "later_today";
  return "passed_today";
}

function haversineFt(lat1: number, lon1: number, lat2: number, lon2: number) {
  const R_ft = 20925721.0;
  const rad = (d: number) => (d * Math.PI) / 180;
  const dphi = rad(lat2 - lat1);
  const dlambda = rad(lon2 - lon1);
  const a = Math.sin(dphi / 2) ** 2 +
    Math.cos(rad(lat1)) * Math.cos(rad(lat2)) * Math.sin(dlambda / 2) ** 2;
  return 2 * R_ft * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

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
    const status = classify(sign, ny);
    buckets[status]++;
    details[status].push({
      distance_ft: Math.round(d * 10) / 10,
      on_street: sign.on_street,
      side_of_street: sign.side_of_street,
      schedule: {
        days: sign.days,
        start: minToDisplay(sign.start_min),
        end: minToDisplay(sign.end_min),
        raw: sign.raw,
      },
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

// Val Town's Deno runtime defaults to UTC, so Date.getHours()/getDay() do NOT
// give NYC local time. This pulls the actual America/New_York wall-clock
// time regardless of what timezone the server process is running in.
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
  if (hour === 24) hour = 0; // midnight sometimes formats as "24" in en-US
  return { weekday, minutes: hour * 60 + minute };
}

// 2026 ASP suspension dates (legal + religious holidays where street cleaning
// rules are suspended), keyed by NY-local calendar date "YYYY-MM-DD".
// Source: NYC DOT's published 2026 ASP Suspension Calendar
// (nyc.gov/html/dot/downloads/pdf/asp-calendar-2026.pdf). This needs to be
// updated once a year, DOT doesn't expose it as a clean API, and the one
// unofficial no-auth mirror I checked was returning server errors.
const ASP_SUSPENDED_2026: Record<string, string> = {
  "2026-01-01": "New Year's Day",
  "2026-01-06": "Three Kings' Day",
  "2026-01-19": "Martin Luther King Jr.'s Birthday",
  "2026-02-16": "Washington's Birthday (Presidents' Day)",
  "2026-03-19": "Purim",
  "2026-04-02": "Holy Thursday",
  "2026-04-03": "Good Friday",
  "2026-04-21": "Passover",
  "2026-04-22": "Passover",
  "2026-05-25": "Memorial Day",
  "2026-06-19": "Juneteenth",
  "2026-07-23": "Tisha B'Av",
  "2026-08-15": "Feast of the Assumption",
  "2026-09-07": "Labor Day",
  "2026-09-12": "Rosh Hashanah",
  "2026-09-13": "Rosh Hashanah",
  "2026-09-21": "Yom Kippur",
  "2026-09-26": "Succoth",
  "2026-09-27": "Succoth",
  "2026-10-03": "Shemini Atzereth",
  "2026-10-04": "Simchas Torah",
  "2026-10-08": "Diwali",
  "2026-10-12": "Italian Heritage Day / Indigenous Peoples' Day",
  "2026-11-01": "All Saints Day",
  "2026-11-03": "Election Day",
  "2026-11-11": "Veterans Day",
  "2026-11-26": "Thanksgiving Day",
  "2026-12-08": "Immaculate Conception",
  "2026-12-25": "Christmas Day",
};

function nyDateKey(now: Date): string {
  const fmt = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }); // en-CA -> YYYY-MM-DD
  return fmt.format(now);
}

// Wraps Response.json with a CORS header so this can be called directly from
// a browser (e.g. an artifact making a client-side fetch), not just from
// server-side code where CORS doesn't apply.
function corsJson(data: unknown, init: ResponseInit = {}): Response {
  const headers = new Headers(init.headers);
  headers.set("Access-Control-Allow-Origin", "*");
  headers.set("Content-Type", "application/json");
  return new Response(JSON.stringify(data), { ...init, headers });
}

export default async function (req: Request): Promise<Response> {
  if (req.method === "OPTIONS") {
    return new Response(null, {
      headers: {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
      },
    });
  }

  const url = new URL(req.url);
  const lat = parseFloat(url.searchParams.get("lat") || "");
  const lon = parseFloat(url.searchParams.get("lon") || "");
  const radiusFt = parseFloat(url.searchParams.get("radius") || "200");

  if (isNaN(lat) || isNaN(lon)) {
    return corsJson(
      { error: "pass ?lat=..&lon=..&radius=.. (radius optional, default 200ft)" },
      { status: 400 },
    );
  }

  const now = new Date();
  const ny = nyNow(now);
  const dateKey = nyDateKey(now);
  const suspensionReason = ASP_SUSPENDED_2026[dateKey];

  if (suspensionReason) {
    return corsJson({
      checked_at_utc: now.toISOString(),
      checked_at_nyc: now.toLocaleString("en-US", { timeZone: "America/New_York" }),
      weekday: ny.weekday,
      asp_suspended_today: true,
      suspension_reason: suspensionReason,
      note: "ASP is suspended citywide today, sign schedules below don't apply. " +
        "Meters and other non-cleaning regulations may still be in effect.",
    });
  }

  const cellKeys = signCellKeys(lat, lon);
  const placeholders = cellKeys.map(() => "?").join(", ");
  const db = await getDb();
  const stmt = db.prepare(
    `SELECT lat, lon, on_street, side_of_street, sign_description,
            days, start_min, end_min
     FROM parking_signs WHERE geohash6 IN (${placeholders})`,
  );
  stmt.bind(cellKeys);
  const candidates: Candidate[] = [];
  while (stmt.step()) {
    const r = stmt.getAsObject() as Record<string, unknown>;
    candidates.push({
      lat: Number(r.lat),
      lon: Number(r.lon),
      on_street: (r.on_street as string) ?? null,
      side_of_street: (r.side_of_street as string) ?? null,
      days: r.days ? (r.days as string).split(",").filter(Boolean) : [],
      start_min: r.start_min == null ? null : Number(r.start_min),
      end_min: r.end_min == null ? null : Number(r.end_min),
      raw: (r.sign_description as string) ?? "",
    });
  }
  stmt.free();

  const scored = scoreCandidates(candidates, lat, lon, radiusFt, ny);
  return corsJson({
    checked_at_utc: now.toISOString(),
    checked_at_nyc: now.toLocaleString("en-US", { timeZone: "America/New_York" }),
    weekday: ny.weekday,
    asp_suspended_today: false,
    ...scored,
  });
}