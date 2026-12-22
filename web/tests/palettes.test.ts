import { describe, expect, it } from "vitest";
import {
  binOf, brownGreen, buildLut, lutIndex, PRECIP_DRY, PTYPE_COLORS, qpfBin, QPF_BINS, QPF_TOTAL_BINS, QPF_TOTAL_COLORS, RADAR_BINS, RADAR_COLORS, redBlue, rgbaOf,
  JET_KT, SNOW_BINS, SNOW_COLORS, stopsColor, T850_C, TEMP_F, tickStep, WIND_KT,
} from "../src/palettes";

const rgb = (css: string) => css.match(/\d+/g)!.map(Number);

describe("stopsColor", () => {
  const c = stopsColor([[0, "#000000"], [10, "#ffffff"]]);
  it("interpolates and clamps", () => {
    expect(rgb(c(5))).toEqual([128, 128, 128]);
    expect(rgb(c(-5))).toEqual([0, 0, 0]);
    expect(rgb(c(50))).toEqual([255, 255, 255]);
  });
  it("marks freezing with a step from blue to green", () => {
    const t = stopsColor(TEMP_F);
    const [r31, g31, b31] = rgb(t(31.9));
    const [r32, g32, b32] = rgb(t(32));
    expect(b31).toBeGreaterThan(g31); // blue side
    expect(g32).toBeGreaterThan(b32); // green side
    expect(r31 + r32).toBeGreaterThan(0);
  });
});

describe("diverging palettes", () => {
  it("RdBu reversed: red above zero, blue below, white at zero", () => {
    const c = redBlue(60);
    const [r1, , b1] = rgb(c(60));
    const [r0, , b0] = rgb(c(-60));
    expect(r1).toBeGreaterThan(b1 + 50);
    expect(b0).toBeGreaterThan(r0 + 50);
    for (const v of rgb(c(0))) expect(v).toBeGreaterThan(235);
  });
  it("BrBG: green-blue wetter, brown drier", () => {
    const c = brownGreen(0.5);
    const [r1, g1] = rgb(c(0.5));
    const [r0, g0] = rgb(c(-0.5));
    expect(g1).toBeGreaterThan(r1); // teal
    expect(r0).toBeGreaterThan(g0); // brown
  });
});

describe("LUT", () => {
  const lut = buildLut(redBlue(60), -60, 60);
  it("is symmetric and clamps", () => {
    expect(lutIndex(lut, -1000)).toBe(0);
    expect(lutIndex(lut, 1000)).toBe(lut.n - 1);
    for (const v of [10, 25, 59]) expect(lutIndex(lut, v) + lutIndex(lut, -v)).toBe(lut.n - 1);
  });
});

describe("tickStep", () => {
  it("lands on 0 and both ends for every limit the views use", () => {
    for (const limit of [10, 20, 25, 35, 45, 55, 60, 70, 85, 150, 0.25, 0.5, 0.75, 1.5]) {
      const s = tickStep(limit);
      const n = (2 * limit) / s;
      expect(Math.abs(n - Math.round(n))).toBeLessThan(1e-9);
      expect(Math.round(n) % 2).toBe(0);
    }
    expect(tickStep(60)).toBe(10);
    expect(tickStep(0.5)).toBe(0.1);
    expect(tickStep(45)).toBe(15);
    expect(tickStep(55)).toBe(5); // labels are thinned when crowded
  });
});

describe("qpfBin", () => {
  it("bins 6-h totals by lower edge", () => {
    expect(qpfBin(0.004)).toBe(-1);
    expect(qpfBin(0.01)).toBe(0);
    expect(qpfBin(0.3)).toBe(2);
    expect(qpfBin(5)).toBe(5);
  });
});

// CIELAB ΔE76, and deuteranopia simulated with Machado et al. (2009) at full
// severity, in linear RGB: the measures the 2026-10-12 creator review used.
const toLin = (c: number) => ((c /= 255) <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
const toGam = (c: number) => 255 * ((c = Math.min(1, Math.max(0, c))) <= 0.0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - 0.055);
const DEUT = [[0.367322, 0.860646, -0.227968], [0.280085, 0.672501, 0.047413], [-0.01182, 0.04294, 0.968881]];
const deut = (rgb: number[]) => { const l = rgb.map(toLin); return DEUT.map((row) => toGam(row[0] * l[0] + row[1] * l[1] + row[2] * l[2])); };
function lab(rgb: number[]): number[] {
  const [r, g, b] = rgb.map(toLin);
  const f = (t: number) => (t > 0.008856 ? Math.cbrt(t) : 7.787 * t + 16 / 116);
  const [x, y, z] = [(0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047, 0.2126 * r + 0.7152 * g + 0.0722 * b, (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883];
  return [116 * f(y) - 16, 500 * (f(x) - f(y)), 200 * (f(y) - f(z))];
}
const deltaE = (a: number[], b: number[]) => Math.hypot(...lab(a).map((v, i) => v - lab(b)[i]));
const rgbOf = (css: string) => rgbaOf(css).slice(0, 3);

describe("precipitation-type palette", () => {
  const types = [1, 2, 3, 4];
  const cross = (sim: (c: number[]) => number[]) => {
    let min = Infinity;
    for (const a of types) for (const b of types) {
      if (a >= b) continue;
      for (const ca of PTYPE_COLORS[a]) for (const cb of PTYPE_COLORS[b]) min = Math.min(min, deltaE(sim(rgbOf(ca)), sim(rgbOf(cb))));
    }
    return min;
  };
  it("has one color per bin for every type", () => {
    for (const t of [...types, 5]) expect(PTYPE_COLORS[t]).toHaveLength(QPF_BINS.length);
  });
  it("keeps every type apart from every other, at every amount", () => {
    expect(cross((c) => c)).toBeGreaterThanOrEqual(15);
  });
  it("keeps them apart with deuteranopia simulated (pinned at the 12.2 reached)", () => {
    expect(cross(deut)).toBeGreaterThanOrEqual(12);
  });
  it("makes each type's lightest bin stand out from dry ground, and each bin from the next", () => {
    for (const t of types) {
      expect(deltaE(rgbOf(PTYPE_COLORS[t][0]), rgbOf(PRECIP_DRY)), `type ${t}`).toBeGreaterThanOrEqual(20);
      PTYPE_COLORS[t].slice(1).forEach((c, i) => expect(deltaE(rgbOf(c), rgbOf(PTYPE_COLORS[t][i]))).toBeGreaterThanOrEqual(10));
    }
  });
});

describe("totals and snowfall palettes (Phase 3.8)", () => {
  const pairs = (cs: string[], sim: (c: number[]) => number[]) => {
    let min = Infinity;
    for (let i = 0; i < cs.length; i++) for (let j = i + 1; j < cs.length; j++) min = Math.min(min, deltaE(sim(rgbOf(cs[i])), sim(rgbOf(cs[j]))));
    return min;
  };
  for (const [name, bins, colors] of [["liquid totals", QPF_TOTAL_BINS, QPF_TOTAL_COLORS], ["snowfall", SNOW_BINS, SNOW_COLORS]] as const) {
    it(`${name}: one color per bin, rising edges`, () => {
      expect(colors).toHaveLength(bins.length);
      bins.slice(1).forEach((b, i) => expect(b).toBeGreaterThan(bins[i]));
    });
    it(`${name}: every bin stands apart from every other (pinned at the 10 and 7.4 reached)`, () => {
      expect(pairs(colors, (c) => c)).toBeGreaterThanOrEqual(10);
      expect(pairs(colors, deut)).toBeGreaterThanOrEqual(7.4);
    });
    it(`${name}: the lightest bin stands out from dry ground`, () => {
      expect(deltaE(rgbOf(colors[0]), rgbOf(PRECIP_DRY))).toBeGreaterThanOrEqual(20);
    });
  }
  it("simulated radar: every bin stands apart from every other, and the lightest from plain ground", () => {
    expect(RADAR_COLORS).toHaveLength(RADAR_BINS.length);
    expect(pairs(RADAR_COLORS, (c) => c)).toBeGreaterThanOrEqual(32);
    expect(pairs(RADAR_COLORS, deut)).toBeGreaterThanOrEqual(19);
    expect(deltaE(rgbOf(RADAR_COLORS[0]), rgbOf(PRECIP_DRY))).toBeGreaterThanOrEqual(29);
  });
  it("simulated radar: the hues radar maps use", () => {
    const at = (dbz: number) => rgbOf(RADAR_COLORS[binOf(RADAR_BINS, dbz)]);
    for (const [dbz, top] of [[15, 2], [25, 1], [30, 1], [50, 0], [55, 0]] as const) expect(Math.max(...at(dbz)), `${dbz} dBZ`).toBe(at(dbz)[top]);
    expect(at(35)[2]).toBeLessThan(120); // yellow
    expect(binOf(RADAR_BINS, 4.5)).toBe(-1);
  });
  it("bins by lower edge", () => {
    expect(binOf(SNOW_BINS, 0.05)).toBe(-1);
    expect(binOf(SNOW_BINS, 0.1)).toBe(0);
    expect(binOf(SNOW_BINS, 7.9)).toBe(6);
    expect(binOf(SNOW_BINS, 100)).toBe(SNOW_BINS.length - 1);
  });
});

// The 2026-12-15 contrast redesign (web/proto/palettes.html): each floor sits
// a little under what the palette measured, so a later edit that softens a
// range fails here.
describe("temperature and wind palettes (contrast redesign)", () => {
  /** Weakest ΔE between values `step` apart across [lo, hi], plain and with deuteranopia. */
  const weakest = (stops: Parameters<typeof stopsColor>[0], lo: number, hi: number, step: number) => {
    const c = stopsColor(stops);
    let plain = Infinity, cvd = Infinity;
    for (let v = lo; v + step <= hi; v += 0.5) {
      const a = rgb(c(v)), b = rgb(c(v + step));
      plain = Math.min(plain, deltaE(a, b));
      cvd = Math.min(cvd, deltaE(deut(a), deut(b)));
    }
    return { plain, cvd };
  };
  const L = (stops: Parameters<typeof stopsColor>[0], v: number) => lab(rgb(stopsColor(stops)(v)))[0];
  const step = (stops: Parameters<typeof stopsColor>[0], at: number, sim = (x: number[]) => x) => {
    const c = stopsColor(stops);
    return deltaE(sim(rgb(c(at - 1))), sim(rgb(c(at + 1))));
  };

  it("2 m temperature: near-black ends, freezing the strongest step", () => {
    expect(L(TEMP_F, -40)).toBeLessThan(12);
    expect(L(TEMP_F, 120)).toBeLessThan(12);
    expect(step(TEMP_F, 32)).toBeGreaterThan(step(TEMP_F, 0));
    expect(step(TEMP_F, 32, deut)).toBeGreaterThan(50);
    expect(step(TEMP_F, 0, deut)).toBeGreaterThan(40);
  });
  it("2 m temperature: every 10 °F below freezing stands apart", () => {
    const w = weakest(TEMP_F, -40, 31.5, 10);
    expect(w.plain).toBeGreaterThan(15);
    expect(w.cvd).toBeGreaterThan(12);
  });
  it("850 mb: every 5 °C below 0 °C stands apart", () => {
    const w = weakest(T850_C, -40, -0.5, 5);
    expect(w.plain).toBeGreaterThan(12);
    expect(w.cvd).toBeGreaterThan(10);
  });
  it("10 m wind: white only near calm, every 5 kt apart to 60 kt", () => {
    for (const v of [3, 5, 10, 15]) expect(L(WIND_KT, v)).toBeLessThan(90);
    const w = weakest(WIND_KT, 0, 60, 5);
    expect(w.plain).toBeGreaterThan(6);
    expect(w.cvd).toBeGreaterThan(6);
  });
  it("250 mb wind: the slow flow has color, every 10 kt apart from 30 to 220 kt", () => {
    for (const v of [20, 40, 60]) expect(L(JET_KT, v)).toBeLessThan(90);
    const w = weakest(JET_KT, 30, 220, 10);
    expect(w.plain).toBeGreaterThan(5);
    expect(w.cvd).toBeGreaterThan(3);
  });
});
