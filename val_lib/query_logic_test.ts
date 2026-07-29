import { assert, assertEquals } from "https://deno.land/std@0.224.0/assert/mod.ts";
import { signCellKeys, scoreCandidates } from "../parking_score.val.ts";

Deno.test("signCellKeys returns the query cell plus its neighbors (deduped)", () => {
  const keys = signCellKeys(40.645, -74.010);
  assertEquals(keys.length, 9);
  assertEquals(new Set(keys).size, keys.length); // no dupes
  assert(keys.every((k) => k.length === 6));
});

Deno.test("scoreCandidates buckets by distance and classification", () => {
  const ny = { weekday: "TUESDAY", minutes: 9 * 60 }; // 09:00 Tuesday
  const near = {
    lat: 40.645, lon: -74.010, on_street: "A ST", side_of_street: "N",
    days: ["TUESDAY", "FRIDAY"], start_min: 8 * 60 + 30, end_min: 10 * 60,
    raw: "NO PARKING (SANITATION BROOM SYMBOL) TUESDAY FRIDAY 8:30AM-10AM",
  };
  const far = { ...near, lat: 40.700, lon: -74.100 }; // well outside radius
  const body = scoreCandidates([near, far], 40.645, -74.010, 200, ny) as any;
  assertEquals(body.total_signs, 1);          // far one filtered by radius
  assertEquals(body.counts.active_now, 1);    // 09:00 is within 8:30-10AM Tue
  assertEquals(body.pct_active_now, 100);
  assert(Array.isArray(body.details.active_now));
  // schedule is reconstructed from typed fields for the response shape
  assertEquals(body.details.active_now[0].schedule.start, "8:30AM");
  assertEquals(body.details.active_now[0].schedule.end, "10AM");
});

Deno.test("scoreCandidates on empty candidate set yields zeros", () => {
  const ny = { weekday: "MONDAY", minutes: 600 };
  const body = scoreCandidates([], 40.645, -74.010, 200, ny) as any;
  assertEquals(body.total_signs, 0);
  assertEquals(body.pct_active_now, 0);
});
