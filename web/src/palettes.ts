import { interpolateBrBG, interpolateRdBu } from "d3-scale-chromatic";

export type Stops = [number, string][];
export type ColorFn = (v: number) => string;

function hex(c: string): [number, number, number] {
  const m = c.match(/^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i);
  if (m) return [parseInt(m[1], 16), parseInt(m[2], 16), parseInt(m[3], 16)];
  const r = c.match(/rgb\((\d+),\s*(\d+),\s*(\d+)\)/);
  if (r) return [+r[1], +r[2], +r[3]];
  throw new Error(`unparseable color ${c}`);
}

const toCss = ([r, g, b]: number[]) => `rgb(${Math.round(r)}, ${Math.round(g)}, ${Math.round(b)})`;

/** Piecewise-linear RGB interpolation through value stops, clamped at the ends. */
export function stopsColor(stops: Stops): ColorFn {
  const rgb = stops.map(([v, c]) => [v, hex(c)] as const);
  return (v) => {
    if (v <= rgb[0][0]) return toCss(rgb[0][1]);
    for (let i = 1; i < rgb.length; i++) {
      const [v1, c1] = rgb[i];
      if (v <= v1) {
        const [v0, c0] = rgb[i - 1];
        const t = v1 === v0 ? 1 : (v - v0) / (v1 - v0);
        return toCss(c0.map((x, k) => x + (c1[k] - x) * t));
      }
    }
    return toCss(rgb[rgb.length - 1][1]);
  };
}

/** A lookup table of `n` RGBA entries covering [min, max]. */
export interface Lut {
  rgba: Uint8ClampedArray;
  min: number;
  max: number;
  n: number;
}

export function buildLut(color: ColorFn, min: number, max: number, n = 512): Lut {
  const rgba = new Uint8ClampedArray(n * 4);
  for (let i = 0; i < n; i++) {
    const [r, g, b] = hex(color(min + ((max - min) * i) / (n - 1)));
    rgba.set([r, g, b, 255], i * 4);
  }
  return { rgba, min, max, n };
}

export function lutIndex(lut: Lut, v: number): number {
  const i = Math.round(((v - lut.min) / (lut.max - lut.min)) * (lut.n - 1));
  return i < 0 ? 0 : i > lut.n - 1 ? lut.n - 1 : i;
}

// ---------------------------------------------------------------- diverging

/** RdBu reversed: blue below 0 (slower / colder), red above (faster / warmer). */
export const redBlue = (limit: number): ColorFn => (v) =>
  interpolateRdBu(1 - Math.min(1, Math.max(0, (v + limit) / (2 * limit))));

/** BrBG: brown below 0 (drier), blue-green above (wetter). */
export const brownGreen = (limit: number): ColorFn => (v) =>
  interpolateBrBG(Math.min(1, Math.max(0, (v + limit) / (2 * limit))));

// ---------------------------------------------------------------- sequential

/**
 * 2 m temperature (°F). Freezing is the strongest step, from ice blue to a
 * darker green. Below it are two ramps, each darker as it gets colder: ice blue
 * to deep blue down to 0 °F, then a smaller reset to orchid that darkens
 * through purple to near-black at -40 °F. Above it, green climbs to a saturated
 * yellow at 60 °F, then orange, red and maroon to near-black at 120 °F, so the
 * 40s to 80s each get their own hue. Designed in CIELAB lightness and chroma
 * (web/proto/candidates.ts): about ΔE 21 per 10 °F below freezing, 29 above.
 */
export const TEMP_F: Stops = [
  [-40, "#151724"], [-30, "#373691"], [-20, "#794bb7"], [-10, "#b663c6"], [-0.01, "#de89cf"],
  [0, "#08409f"], [10, "#046aa8"], [20, "#0c99ca"], [31.99, "#5cccec"], [32, "#3b9856"],
  [40, "#57ae55"], [50, "#a7cf44"], [60, "#f4e22f"], [70, "#ffa854"], [80, "#fa6d34"],
  [90, "#d73838"], [100, "#a90f36"], [110, "#690b38"], [120, "#1b131a"],
];

/** 2 m dew point (°F): dry browns -> moist greens -> tropical blues/purples. */
export const DEWPT_F: Stops = [
  [-20, "#7a5a3a"], [0, "#9c7b55"], [20, "#c4ab80"], [30, "#e2d6b8"], [40, "#d3ebbf"],
  [50, "#9fd69a"], [55, "#62c06f"], [60, "#2f9e55"], [65, "#1b7a4a"], [70, "#13605a"],
  [75, "#2a5aa8"], [80, "#5a3fb0"],
];

/**
 * Surface wind and gust (kt), after Tropical Tidbits' wind shading: white only
 * under about 2 kt, breezes a cyan-to-teal ramp that darkens to 16 kt, then a
 * jump to green and on through yellow at 27 kt (31 mph, the generic NWS wind
 * advisory), orange, red at 35 kt (40 mph, high wind warning), dark red,
 * purple and pink. Hue changes, not one fade, mark the cores and tongues.
 */
export const WIND_KT: Stops = [
  [0, "#e6f7f9"], [4, "#92e5eb"], [8, "#44c0d0"], [12, "#1a98b0"], [16, "#067d96"],
  [20, "#59b458"], [24, "#abd545"], [27, "#f8e532"], [31, "#fc901f"], [35, "#eb4c2f"],
  [42, "#9b1e25"], [50, "#7a51c2"], [60, "#bb74d8"], [70, "#e8a6e3"], [80, "#f7daf2"],
];

/**
 * 850 mb temperature (°C): the 2 m colors, with the step at 0 °C and the cold
 * reset at -20 °C, a round number for arctic air aloft rather than a threshold
 * (bending smoothly there made -26 and -21 °C look alike).
 */
export const T850_C: Stops = [
  [-40, "#151724"], [-35, "#373691"], [-30, "#794bb7"], [-25, "#b663c6"], [-20.01, "#de89cf"],
  [-20, "#08409f"], [-14, "#046aa8"], [-7, "#0c99ca"], [-0.01, "#5cccec"], [0, "#3b9856"],
  [4, "#57ae55"], [10, "#a7cf44"], [15, "#f4e22f"], [20, "#ffa854"], [25, "#fa6d34"],
  [30, "#d73838"], [35, "#a90f36"],
];

/**
 * 500 mb absolute vorticity (10⁻⁵ s⁻¹). Planetary vorticity alone is about 10
 * at mid-latitudes, so shading starts above it and highlights the vort maxima.
 */
export const VORT_1E5: Stops = [
  [-10, "#9ecae1"], [0, "#f4f8fc"], [12, "#ffffff"], [16, "#fff3b0"], [20, "#ffd166"],
  [24, "#f9a03f"], [28, "#ef6c33"], [32, "#d7301f"], [38, "#a50f15"], [44, "#7a0177"],
  [50, "#49006a"],
];

/**
 * 500 mb height (m): cool purples and blues in troughs, warm oranges in
 * ridges, as on classic height charts. For models whose vorticity says little
 * (ensemble means), until anomalies exist.
 */
export const HGT500_M: Stops = [
  [4800, "#41106e"], [4980, "#3a3fb0"], [5160, "#2f78d0"], [5340, "#4bb0d8"], [5460, "#8fd4c0"],
  [5580, "#d8ec9f"], [5700, "#fbe08a"], [5820, "#f7a957"], [5940, "#e0603a"], [6000, "#b52032"],
];

/**
 * 250 mb wind speed (kt): the surface wind's colors stretched to jet speeds.
 * Cyan to teal below the jets, so troughs and ridges show in the slower flow,
 * green as a jet starts at 90 kt, yellow at 120, red at 150, dark red, then
 * purple and pink in the strongest cores. Round speeds, no thresholds.
 */
export const JET_KT: Stops = [
  [0, "#e6f7f9"], [25, "#92e5eb"], [45, "#44c0d0"], [60, "#1a98b0"], [75, "#067d96"],
  [90, "#4daf56"], [105, "#98d24d"], [120, "#fbe82f"], [135, "#fc901f"], [150, "#eb4c2f"],
  [170, "#931b22"], [190, "#7957cd"], [210, "#c17ade"], [230, "#ebade7"], [250, "#f7def3"],
];

// ---------------------------------------------------------------- precipitation

/**
 * Lower edges (inches) of the 6-h precipitation bins: six per type, since
 * viewers can't read 40 colors (the hover readout gives the exact amount).
 */
export const QPF_BINS = [0.01, 0.1, 0.25, 0.5, 1, 2];

export const PTYPE_LABELS = ["None", "Rain", "Snow", "Sleet", "Freezing rain", "Unspecified"];

/** Where it's dry on a precipitation map; every type's lightest bin must stand clear of it. */
export const PRECIP_DRY = "#f7f7f4";

/** Type codes that are frozen or freezing (snow, sleet, freezing rain). */
export const FROZEN_TYPES = new Set([2, 3, 4]);

/** Models with no type output (AIGFS, AIGEFS, HGEFS) mark wet points 5, "unspecified". */
export const PTYPE_UNSPECIFIED = 5;

/**
 * Per type code (1 rain, 2 snow, 3 sleet, 4 freezing rain, 5 unspecified): one
 * color per bin. Rain runs green to yellow to red, snow blue to violet, sleet a
 * low-saturation taupe, freezing rain pink to magenta. Every pair of colors
 * from different types is at least ΔE 21 apart, and 12 with deuteranopia
 * simulated; each type's lightest bin stands ΔE 20 off the map's dry color
 * (palettes.test.ts). Unspecified is a neutral ramp, so it never reads as a type.
 */
export const PTYPE_COLORS: Record<number, string[]> = {
  1: ["#bfe6a8", "#74c66d", "#2f9a48", "#f2d33f", "#f08a2b", "#c8202f"],
  2: ["#cfe0ff", "#93bdf5", "#5a93e3", "#3466c6", "#21419a", "#5b2fa8"],
  3: ["#cdbfb3", "#b2a091", "#958072", "#766256", "#58483e", "#3b302a"],
  4: ["#fbd0ea", "#f29bd0", "#e05cb4", "#bb2f93", "#8c1a6e", "#5c0c48"],
  5: ["#dcdcd6", "#bdbdb6", "#9c9c95", "#7c7c75", "#5c5c56", "#3d3d39"],
};

/**
 * Totals over a window (Phase 3.8) can't be colored by type, since types can't
 * be summed: liquid totals run green to blue to purple, snow (inches at the
 * chosen ratio) light blue to indigo to maroon. Each runs dark to light the
 * whole way, so every pair of bins differs (ΔE 10 at least, 7 with
 * deuteranopia simulated) and the lightest stands ΔE 20 off dry ground
 * (palettes.test.ts). Values are each bin's lower edge, in inches.
 */
export const QPF_TOTAL_BINS = [0.01, 0.1, 0.25, 0.5, 0.75, 1, 1.5, 2, 3, 4, 5, 6, 8, 10];
export const QPF_TOTAL_COLORS = [
  "#d0ecc0", "#aedc9c", "#85c97a", "#5bb35f", "#369a4d", "#1f8a6a", "#1a7a86",
  "#1f6699", "#2e5cab", "#34308a", "#5d2b91", "#7a2378", "#6a1854", "#4c0d35",
];
export const SNOW_BINS = [0.1, 0.5, 1, 2, 3, 4, 6, 8, 12, 18, 24, 36];
export const SNOW_COLORS = [
  "#b2d6f5", "#8cc0ee", "#66a5e3", "#4486d4", "#2b69c4", "#2650ac",
  "#3a2c86", "#5d2a8c", "#7e2386", "#9b1f74", "#8a1650", "#5e0f33",
];

/**
 * Simulated radar (dBZ, each bin's lower edge), in the hues radar maps use:
 * blues for light echoes, then greens, yellow to orange, reds, magenta. Each hue
 * runs light to dark and the next starts light again, so a storm's core still
 * shows where red and green look alike. Any two bins are at least ΔE 32 apart,
 * 19 with deuteranopia simulated, and the lightest stands ΔE 29 off plain
 * ground (palettes.test.ts).
 */
export const RADAR_BINS = [5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70];
export const RADAR_COLORS = [
  "#92ecfe", "#34bafe", "#5666c4", "#9df696", "#02ad39", "#17834b", "#fcfe61",
  "#ffc501", "#ff9c3e", "#eb2e13", "#ad0026", "#5d0a12", "#d631c0", "#7414ce",
];

/** Index of the bin `v` falls in (by lower edge), or -1 below the first. */
export function binOf(bins: number[], v: number): number {
  let b = -1;
  for (let i = 0; i < bins.length; i++) if (v >= bins[i]) b = i;
  return b;
}

export function qpfBin(v: number): number {
  let b = -1;
  for (let i = 0; i < QPF_BINS.length; i++) if (v >= QPF_BINS[i]) b = i;
  return b;
}

export function rgbaOf(css: string): [number, number, number, number] {
  const [r, g, b] = hex(css);
  return [r, g, b, 255];
}

/**
 * Tick step for a ±limit colorbar. It always divides the limit, so ticks land
 * on 0 and on both ends; labels are thinned separately when space is short.
 */
export function tickStep(limit: number): number {
  const steps = [0.05, 0.1, 0.25, 0.5, 1, 2, 2.5, 5, 10, 15, 20, 25, 50, 100];
  const divides = (s: number) => Math.abs(limit / s - Math.round(limit / s)) < 1e-9;
  for (const maxTicks of [14, 30]) {
    // 2.5 only when 5 won't divide: ±15 ticks every 5, not 2.5 (labels like "−13")
    for (const s of steps) if (divides(s) && (2 * limit) / s <= maxTicks && !(s === 2.5 && divides(5))) return s;
  }
  return limit;
}
