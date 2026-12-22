import { describe, expect, it } from "vitest";
import { smoothForContours } from "../src/contours";
import { findExtrema, windowedMax } from "../src/extrema";
import { centers } from "../src/views/surface";
import { CENTERS, displayGrid, fieldOn, insideModel, pressure } from "./grids";
import { oldFindExtrema, oldSmooth } from "./reference";

function field(nx: number, ny: number, fn: (i: number, j: number) => number): Float32Array {
  const out = new Float32Array(nx * ny);
  for (let j = 0; j < ny; j++) for (let i = 0; i < nx; i++) out[j * nx + i] = fn(i, j);
  return out;
}

describe("findExtrema", () => {
  it("finds a high and a low", () => {
    const f = field(80, 40, (i, j) =>
      1012 + 20 * Math.exp(-((i - 20) ** 2 + (j - 20) ** 2) / 60) - 25 * Math.exp(-((i - 60) ** 2 + (j - 20) ** 2) / 60));
    const ex = findExtrema(f, 80, 40, 8, 3);
    expect(ex).toHaveLength(2);
    expect(ex).toContainEqual(expect.objectContaining({ kind: "H", i: 20, j: 20 }));
    expect(ex).toContainEqual(expect.objectContaining({ kind: "L", i: 60, j: 20 }));
  });
  it("marks a broad high with two maxima once, at the stronger one", () => {
    const g = (i: number, j: number, ci: number, a: number) => a * Math.exp(-((i - ci) ** 2 + (j - 25) ** 2) / 20);
    const f = field(100, 50, (i, j) => 1012 + g(i, j, 43, 14) + g(i, j, 57, 15)); // 14 cells apart
    const ex = findExtrema(f, 100, 50, 8, 3);
    expect(ex).toHaveLength(1);
    expect(ex[0]).toMatchObject({ kind: "H" });
    expect(ex[0].i).toBeGreaterThan(50);
  });

  it("never marks flat ground as a center", () => {
    const flat = field(60, 40, (i, j) => (i > 20 && i < 40 && j > 10 && j < 30 ? 1030 : 1012));
    // A plateau: no single point is strictly above its neighbours
    expect(findExtrema(flat, 60, 40, 8, 3)).toEqual([]);
  });

  it("ignores weak bumps and the domain edge", () => {
    const weak = field(60, 40, (i, j) => 1012 + 1 * Math.exp(-((i - 30) ** 2 + (j - 20) ** 2) / 40));
    expect(findExtrema(weak, 60, 40, 8, 3)).toEqual([]);
    const ramp = field(60, 40, (i) => 1000 + i); // max on the edge, not a center
    expect(findExtrema(ramp, 60, 40, 8, 3)).toEqual([]);
  });
});

describe("windowedMax", () => {
  it("matches a plain search for any radius, skipping missing points", () => {
    const nx = 23, ny = 17;
    const f = field(nx, ny, (i, j) => ((i * 7919 + j * 104729) % 101) - 50);
    f[5 * nx + 5] = f[5 * nx + 6] = NaN;
    for (const r of [0, 1, 4, 11, 30]) for (const sign of [1, -1] as const) {
      const want = field(nx, ny, (i, j) => {
        let m = -Infinity;
        for (let y = Math.max(0, j - r); y <= Math.min(ny - 1, j + r); y++) for (let x = Math.max(0, i - r); x <= Math.min(nx - 1, i + r); x++) {
          const v = f[y * nx + x];
          if (!Number.isNaN(v)) m = Math.max(m, sign * v);
        }
        return m;
      });
      expect([...windowedMax(f, nx, ny, r, sign)], `r ${r}, sign ${sign}`).toEqual([...want]);
    }
  });
});

describe("pressure centers on every grid", () => {
  const found = (id: "na025" | "conus005", mask = false) => {
    const g = displayGrid(id);
    return centers(fieldOn(g, (lat, lon) => (mask && !insideModel(lat, lon) ? NaN : pressure(lat, lon))), g);
  };

  it("are exactly what na025 marked before the regional grids", () => {
    const g = displayGrid("na025"), f = fieldOn(g, pressure);
    const was = oldFindExtrema(oldSmooth(f, g.nx, g.ny, 8), g.nx, g.ny, 16, 3).map((e) => ({
      kind: e.kind, value: f[e.j * g.nx + e.i], lon: g.lon0 + e.i * g.dlon, lat: g.lat0 + e.j * g.dlat,
    }));
    expect(was.length).toBeGreaterThanOrEqual(5);
    expect(found("na025")).toEqual(was);
  });

  it("mark the same lows and highs at 0.05°, which lost them when set in cells", () => {
    const fine = found("conus005", true);
    for (const c of CENTERS.slice(0, 2)) {
      expect(fine.some((m) => m.kind === c.kind && Math.hypot(m.lat - c.lat, m.lon - c.lon) < 1), `${c.kind} at ${c.lat}, ${c.lon}`).toBe(true);
    }
    const g = displayGrid("conus005"), f = fieldOn(g, pressure);
    const cells = oldFindExtrema(smoothForContours(f, { ...g, dlat: -0.25 }, 8), g.nx, g.ny, 16, 3);
    expect(cells.some((e) => e.kind === "L" && Math.abs(g.lat0 + e.j * g.dlat - 42) < 0.5 && Math.abs(g.lon0 + e.i * g.dlon + 95) < 0.5)).toBe(false);
  });

  it("mark nothing within 2° of the data's edge, where the true center may lie outside", () => {
    const g = displayGrid("conus005");
    // A low just inside the western edge of a model that starts at 100°W
    const f = fieldOn(g, (lat, lon) => (lon < -100 ? NaN : 1015 - 25 * Math.exp(-((lon + 99) ** 2 + (lat - 38) ** 2) / 8)));
    expect(centers(f, g)).toEqual([]);
    const inside = fieldOn(g, (lat, lon) => (lon < -100 ? NaN : 1015 - 25 * Math.exp(-((lon + 90) ** 2 + (lat - 38) ** 2) / 8)));
    expect(centers(inside, g)).toMatchObject([{ kind: "L" }]);
  });
});
