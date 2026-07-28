import ngeohash from "https://esm.sh/ngeohash@0.6.3";
import { assertEquals } from "https://deno.land/std@0.224.0/assert/mod.ts";

Deno.test("ngeohash precision-6 matches the pygeohash fixture", async () => {
  const raw = await Deno.readTextFile(
    new URL("../tests/fixtures/geohash_fixture.json", import.meta.url),
  );
  const fixture = JSON.parse(raw) as { lat: number; lon: number; geohash6: string }[];
  for (const { lat, lon, geohash6 } of fixture) {
    assertEquals(ngeohash.encode(lat, lon, 6), geohash6, `mismatch at ${lat},${lon}`);
  }
});
