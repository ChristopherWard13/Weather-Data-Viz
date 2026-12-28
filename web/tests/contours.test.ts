import { describe, expect, it } from "vitest";
import { boxWidths, contourLines, smoothForContours, type IsoLine } from "../src/contours";
import { shadeScalar } from "../src/raster";
import { buildLut, redBlue } from "../src/palettes";
import type { Grid } from "../src/types";
import { displayGrid, fieldOn, insideModel, pressure } from "./grids";
import { oldContourLines, oldSmooth, sorted, speck } from "./reference";

function grid(nx: number, ny: number): Grid {
  return {
    id: "test", nx, ny, lon0: -170, lat0: 70, dlon: 0.25, dlat: -0.25,
    row_order: "north_to_south", col_order: "west_to_east",
    lat_min: 70 - (ny - 1) * 0.25, lat_max: 70, lon_min: -170, lon_max: -170 + (nx - 1) * 0.25,
  };
}

describe("contourLines", () => {
  it("places a crossing at the right longitude", () => {
    // Speed increases 10 kt per column; the 25 kt isotach lies halfway between
    // columns 2 and 3, i.e. at lon0 + 2.5 * dlon.
    const g = grid(8, 6);
    const frame = new Uint8Array(g.nx * g.ny);
    for (let j = 0; j < g.ny; j++) for (let i = 0; i < g.nx; i++) frame[j * g.nx + i] = i * 10;
    const lines = contourLines(frame, g, [25]);
    expect(lines.length).toBeGreaterThan(0);
    for (const l of lines) {
      expect(l.closed).toBe(false); // the ring's frame segments are removed
      for (const [lon] of l.coords) expect(lon).toBeCloseTo(-170 + 2.5 * 0.25, 6);
    }
  });

  it("places a crossing at the right latitude (row 0 is north)", () => {
    const g = grid(6, 8);
    const frame = new Uint8Array(g.nx * g.ny);
    for (let j = 0; j < g.ny; j++) for (let i = 0; i < g.nx; i++) frame[j * g.nx + i] = 100 + j * 10;
    // 135 kt between rows 3 (130) and 4 (140): lat = 70 - 3.5 * 0.25
    for (const l of contourLines(frame, g, [135])) {
      for (const [, lat] of l.coords) expect(lat).toBeCloseTo(70 - 3.5 * 0.25, 6);
    }
  });

  it("keeps an interior closed contour closed and centered", () => {
    const g = grid(9, 9);
    const frame = new Uint8Array(81);
    frame[4 * 9 + 4] = 200; // single peak at the center grid point
    const lines = contourLines(frame, g, [100]);
    expect(lines).toHaveLength(1);
    expect(lines[0].closed).toBe(true);
    const lons = lines[0].coords.map((c) => c[0]);
    const lats = lines[0].coords.map((c) => c[1]);
    const mid = (a: number[]) => (Math.min(...a) + Math.max(...a)) / 2;
    expect(mid(lons)).toBeCloseTo(-170 + 4 * 0.25, 6);
    expect(mid(lats)).toBeCloseTo(70 - 4 * 0.25, 6);
  });
});

describe("smoothForContours", () => {
  it("preserves a constant field and a linear ramp", () => {
    const nx = 5, ny = 4;
    const flat = new Uint8Array(nx * ny).fill(120);
    expect([...smoothForContours(flat, { nx, ny, dlat: -0.25 })].every((v) => v === 120)).toBe(true);
    const ramp = Uint8Array.from({ length: nx * ny }, (_, k) => (k % nx) * 10);
    const s = smoothForContours(ramp, { nx, ny, dlat: -0.25 });
    for (let j = 0; j < ny; j++) for (let i = 1; i < nx - 1; i++) expect(s[j * nx + i]).toBeCloseTo(i * 10);
  });
  it("conserves the field's total away from edges", () => {
    const nx = 7, ny = 7;
    const f = new Uint8Array(nx * ny);
    f[3 * nx + 3] = 160;
    const s = smoothForContours(f, { nx, ny, dlat: -0.25 });
    expect(s.reduce((a, b) => a + b, 0)).toBeCloseTo(160);
    expect(s[3 * nx + 3]).toBeCloseTo(40); // peak weight 0.5 * 0.5
  });
});

describe("smoothForContours passes", () => {
  it("spreads a spike further with more passes", () => {
    const nx = 9, ny = 9;
    const f = new Uint8Array(nx * ny);
    f[4 * nx + 4] = 160;
    const one = smoothForContours(f, { nx, ny, dlat: -0.25 }, 1);
    const three = smoothForContours(f, { nx, ny, dlat: -0.25 }, 3);
    expect(three[4 * nx + 4]).toBeLessThan(one[4 * nx + 4]);
    expect(three.reduce((a, b) => a + b, 0)).toBeCloseTo(160, 3);
  });
});

const ISOBARS = Array.from({ length: 41 }, (_, i) => 920 + 4 * i);

describe("na025 maps", () => {
  it("draw exactly the lines they did before the regional grids", () => {
    const g = displayGrid("na025");
    const f = fieldOn(g, pressure);
    for (const passes of [1, 3, 8]) {
      const now = smoothForContours(f, g, passes);
      expect(Buffer.from(now.buffer).equals(Buffer.from(oldSmooth(f, g.nx, g.ny, passes).buffer)), `${passes} passes`).toBe(true);
    }
    // Smoothed isobars, and raw stepped data with its saddles and specks
    for (const v of [smoothForContours(f, g, 3), f]) {
      const now = sorted(contourLines(v, g, ISOBARS)).filter((l) => !speck(l));
      const was = sorted(oldContourLines(v, g, ISOBARS)).filter((l) => !speck(l));
      expect(now.length).toBeGreaterThan(20);
      expect(now).toEqual(was); // every vertex, start and direction
    }
  });
});

describe("a model that doesn't fill its grid", () => {
  const g = displayGrid("conus005");
  const whole = fieldOn(g, pressure);
  const holed = fieldOn(g, (lat, lon) => (insideModel(lat, lon) ? pressure(lat, lon) : NaN));
  const at = (lat: number, lon: number) => {
    const j = (lat - g.lat0) / g.dlat, i = (lon - g.lon0) / g.dlon;
    // The four grid points around a position, all of which must have data
    return [Math.floor(j + 1e-6), Math.ceil(j - 1e-6)].flatMap((y) => [Math.floor(i + 1e-6), Math.ceil(i - 1e-6)].map((x) => holed[y * g.nx + x]));
  };

  it("has empty corners like HRRR's", () => {
    const missing = holed.filter((v) => Number.isNaN(v)).length / holed.length;
    expect(missing).toBeGreaterThan(0.05);
    expect(missing).toBeLessThan(0.3);
    for (const k of [0, g.nx - 1, (g.ny - 1) * g.nx, g.ny * g.nx - 1]) expect(holed[k]).toBeNaN();
  });

  it("ends its lines at the data's edge: none past it", () => {
    const lines = contourLines(smoothForContours(holed, g, 3), g, ISOBARS);
    expect(lines.length).toBeGreaterThan(5);
    for (const l of lines) for (const [lon, lat] of l.coords) expect(at(lat, lon).some((v) => Number.isNaN(v)), `${lat}, ${lon}`).toBe(false);
  });

  it("draws no line along the edge", () => {
    // Every level is far from this flat field's value, so only a hole's outline could draw
    const flat = holed.map((v) => (Number.isNaN(v) ? NaN : 1013));
    expect(contourLines(smoothForContours(flat, g, 3), g, ISOBARS)).toEqual([]);
    expect(oldContourLines(flat, g, [1000]).length).toBeGreaterThan(0); // what d3 drew
  });

  it("draws nothing in a flat area that sits exactly at a level", () => {
    for (const id of ["conus005", "hi0025"] as const) {
      const g = displayGrid(id);
      const flat = fieldOn(g, (lat, lon) => (insideModel(lat, lon) || id === "hi0025" ? 1016 : NaN));
      for (const passes of [1, 3, 8]) expect(contourLines(smoothForContours(flat, g, passes), g, [1016]), id).toEqual([]);
    }
  });

  it("smooths without smearing missing points inward or counting them as 0", () => {
    for (const passes of [1, 3, 8]) {
      const s = smoothForContours(holed, g, passes), full = smoothForContours(whole, g, passes);
      let lost = 0, worst = 0;
      for (let k = 0; k < s.length; k++) {
        if (Number.isNaN(s[k]) !== Number.isNaN(holed[k])) lost++;
        else if (!Number.isNaN(s[k])) worst = Math.max(worst, Math.abs(s[k] - full[k]));
      }
      expect(lost, `${passes} passes`).toBe(0);
      expect(worst, `${passes} passes`).toBeLessThan(2.5); // hPa, right at the edge; a 0 mixed in would be hundreds
    }
  });

  it("leaves its missing points transparent", () => {
    const out = new Uint8ClampedArray(8);
    const lookup = { width: 2, height: 1, index: Int32Array.of(0, Math.floor(g.ny / 2) * g.nx + 600), fx: new Float32Array(2), fy: new Float32Array(2) };
    shadeScalar(out, lookup, holed, g.nx, buildLut(redBlue(1), 950, 1050));
    expect([out[3], out[7]]).toEqual([0, 255]);
  });
});

describe("smoothing is set in degrees", () => {
  /** How far a spike spreads: the standard deviation of the result, in degrees of latitude. */
  const spread = (id: "na025" | "conus005" | "hi0025", passes: number) => {
    const g = displayGrid(id), f = new Float32Array(g.nx * g.ny);
    const ci = g.nx >> 1, cj = g.ny >> 1;
    f[cj * g.nx + ci] = 1000;
    const s = smoothForContours(f, g, passes);
    let sum = 0, square = 0;
    for (let j = 0; j < g.ny; j++) for (let i = 0; i < g.nx; i++) {
      sum += s[j * g.nx + i];
      square += s[j * g.nx + i] * ((j - cj) * g.dlat) ** 2;
    }
    return Math.sqrt(square / sum);
  };
  it("spreads a spike as far on every grid", () => {
    for (const passes of [1, 3, 8]) {
      const want = 0.25 * Math.sqrt(passes / 2);
      expect(spread("na025", passes)).toBeCloseTo(want, 4);
      for (const id of ["conus005", "hi0025"] as const) expect(Math.abs(spread(id, passes) / want - 1), `${id} ${passes}`).toBeLessThan(0.03);
    }
  });
  it("picks three boxes whose variances add up", () => {
    for (const v of [4, 12.5, 37.5, 100, 400]) {
      const got = boxWidths(v).reduce((n, r) => n + (r * (r + 1)) / 3, 0);
      expect(Math.abs(got - v) / v, String(v)).toBeLessThan(0.17); // whole cells only; the largest error is at the smallest
    }
  });
  it("draws the same isobars on a fine grid as on the coarse one, not five times as jagged", () => {
    const length = (lines: IsoLine[]) => lines.reduce((n, l) => n + l.coords.slice(1).reduce((m, c, i) => m + Math.hypot(c[0] - l.coords[i][0], c[1] - l.coords[i][1]), 0), 0);
    const inside = (id: "na025" | "conus005") => {
      const g = displayGrid(id);
      const mask = fieldOn(g, (lat, lon) => (lat >= 25 && lat <= 50 && lon >= -120 && lon <= -70 ? pressure(lat, lon) : NaN));
      return length(contourLines(smoothForContours(mask, g, 3), g, ISOBARS));
    };
    expect(inside("conus005") / inside("na025")).toBeCloseTo(1, 1);
  });
});
