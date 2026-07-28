// Val Town HTTP val. Public read endpoint. Reads precomputed, geohash-indexed
// signs from Val Town SQLite (populated by `nyc_parking_signs.py ingest` via the
// Val Town SQLite REST API) and scores a point:
//   https://nearby-asp-rules.val.run?lat=40.6435&lon=-74.0089&radius=200

import ngeohash from "https://esm.sh/ngeohash@0.6.3";
import { sqlite } from "https://esm.town/v/std/sqlite/global.ts";

const DAY_NAMES: Record<string, string> = {
  MON: "MONDAY", MONDAY: "MONDAY",
  TUE: "TUESDAY", TUES: "TUESDAY", TUESDAY: "TUESDAY",
  WED: "WEDNESDAY", WEDNESDAY: "WEDNESDAY",
  THU: "THURSDAY", THUR: "THURSDAY", THURS: "THURSDAY", THURSDAY: "THURSDAY",
  FRI: "FRIDAY", FRIDAY: "FRIDAY",
  SAT: "SATURDAY", SATURDAY: "SATURDAY",
  SUN: "SUNDAY", SUNDAY: "SUNDAY",
};
const DAY_PATTERN = new RegExp(
  `\\b(${Object.keys(DAY_NAMES).sort((a, b) => b.length - a.length).join("|")})\\b`,
  "g",
);
const TIME_PATTERN = /(\d{1,2}(?::\d{2})?\s*(?:AM|PM)?)\s*-\s*(\d{1,2}(?::\d{2})?\s*(?:AM|PM))/i;

interface Candidate {
  lat: number;
  lon: number;
  on_street: string | null;
  side_of_street: string | null;
  description: string;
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

function parseSchedule(description: string) {
  const upper = description.toUpperCase();
  const daysSet = new Set<string>();
  let m;
  DAY_PATTERN.lastIndex = 0;
  while ((m = DAY_PATTERN.exec(upper)) !== null) daysSet.add(DAY_NAMES[m[1]]);
  const timeMatch = upper.match(TIME_PATTERN);
  return {
    days: [...daysSet],
    start: timeMatch ? timeMatch[1] : null,
    end: timeMatch ? timeMatch[2] : null,
    raw: description,
  };
}

function parseTimeStr(s: string | null, fallbackMeridiem: string | null = null) {
  if (!s) return null;
  const m = s.trim().match(/(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?/i);
  if (!m) return null;
  let hour = parseInt(m[1], 10);
  const minute = parseInt(m[2] || "0", 10);
  const meridiem = (m[3] || fallbackMeridiem)?.toUpperCase();
  if (!meridiem) return null;
  if (meridiem === "AM") { if (hour === 12) hour = 0; }
  else { if (hour !== 12) hour += 12; }
  if (hour < 0 || hour > 23 || minute < 0 || minute > 59) return null;
  return hour * 60 + minute; // minutes since midnight
}

function parsedWindow(schedule: ReturnType<typeof parseSchedule>) {
  const endT = parseTimeStr(schedule.end);
  if (endT === null) return { startT: null, endT: null };
  const fallback = endT < 12 * 60 ? "AM" : "PM";
  let startT = parseTimeStr(schedule.start, fallback);
  if (startT !== null && startT > endT) {
    const flipped = fallback === "AM" ? "PM" : "AM";
    const alt = parseTimeStr(schedule.start, flipped);
    if (alt !== null && alt <= endT) startT = alt;
  }
  return { startT, endT };
}

const WEEKDAYS = ["SUNDAY", "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"];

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

function classifySign(schedule: ReturnType<typeof parseSchedule>, ny: { weekday: string; minutes: number }) {
  if (schedule.days.length === 0) return "unparsed";
  if (!schedule.days.includes(ny.weekday)) return "not_today";
  const { startT, endT } = parsedWindow(schedule);
  if (startT === null || endT === null) return "unparsed";
  if (ny.minutes >= startT && ny.minutes <= endT) return "active_now";
  if (ny.minutes < startT) return "later_today";
  return "passed_today";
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
}