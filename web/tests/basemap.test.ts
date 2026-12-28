import { describe, expect, it } from "vitest";
import { feature } from "topojson-client";
import type { GeometryObject, Topology } from "topojson-specification";
import type { Feature, MultiLineString, Position } from "geojson";
import basemap from "../src/assets/basemap-50m.topo.json";
import hawaiiCoast from "../src/assets/basemap-hawaii-10m.topo.json";
import { regionAt } from "../src/basemap";
import { regionById } from "../src/config";

const coastOf = (json: unknown) => {
  const topo = json as Topology<{ coastline: GeometryObject }>;
  return (feature(topo, topo.objects.coastline) as unknown as Feature<MultiLineString>).geometry.coordinates;
};
const { lat, lon } = regionById("hawaii")!.box;
const inHawaii = ([x, y]: Position) => x >= lon[0] && x <= lon[1] && y >= lat[0] && y <= lat[1];

describe("Hawaii's coastline", () => {
  const islands = coastOf(hawaiiCoast);

  it("has the eight main islands, each a closed line with some detail", () => {
    expect(islands).toHaveLength(8);
    for (const l of islands) {
      expect(l[0]).toEqual(l.at(-1));
      expect(l.length).toBeGreaterThan(15);
    }
    expect(Math.max(...islands.map((l) => l.length))).toBeGreaterThan(100);
  });

  it("is inside the region's click target", () => {
    for (const p of islands.flat()) expect(regionAt(p[0], p[1]), p.join()).toBe("hawaii");
  });

  it("is drawn once: the main file leaves it out", () => {
    const main = coastOf(basemap).flat();
    expect(main.length).toBeGreaterThan(1000);
    expect(main.filter(inHawaii)).toEqual([]);
  });
});
