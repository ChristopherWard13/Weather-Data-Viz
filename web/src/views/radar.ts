import { fmtSigned } from "../colorbar";
import { windowedMax } from "../extrema";
import { RADAR_BINS, RADAR_COLORS, redBlue } from "../palettes";
import type { Grid } from "../types";
import { asStored } from "../units";
import { pressureLayers } from "./surface";
import type { Scene, ViewDef, ViewInputs } from "./types";
import { band, extreme, fmtNum, given, scaleNote, signClass, statRow, trend } from "./util";

/**
 * Two runs rarely put a storm in the same cell, so point by point the change in
 * radar is pairs of red and blue specks. Trends and differences compare each
 * run's strongest echo within this distance instead: they show storms that
 * appeared, went, strengthened or moved farther than this.
 */
export const NEAR_KM = 40;
const KM_PER_DEG = 111.2;

/** The strongest value within about `km` of each point (a rounded square made of three boxes); missing points stay missing. */
export function strongestNear(values: Float32Array, grid: Grid, km = NEAR_KM): Float32Array {
  const rows = km / KM_PER_DEG / Math.abs(grid.dlat);
  const cols = rows / Math.cos((((grid.lat_min + grid.lat_max) / 2) * Math.PI) / 180);
  const out = new Float32Array(values.length).fill(-Infinity);
  for (const [x, y] of [[1, 0.4], [0.75, 0.75], [0.4, 1]]) {
    const m = windowedMax(values, grid.nx, grid.ny, Math.round(x * cols), 1, Math.round(y * rows));
    for (let k = 0; k < out.length; k++) if (m[k] > out[k]) out[k] = m[k];
  }
  for (let k = 0; k < out.length; k++) if (values[k] !== values[k]) out[k] = NaN;
  return out;
}

const dbz = (v: number | null | undefined) => given(v, (x) => (x > 0 ? `${x.toFixed(0)} dBZ` : "no echo"));

export const radar: ViewDef = {
  id: "radar",
  tab: "Simulated radar",
  tabSub: "composite reflectivity",
  trendQ: () => asStored("dBZ"),
  modes: ["fcst", "trend"],
  defaultMode: "fcst",
  overlays: [
    { id: "isobars", label: "Isobars (4 hPa)", default: true },
    { id: "centers", label: "High / low centers", default: true },
  ],
  diffNote: `Each side is the model's strongest echo within about ${NEAR_KM} km, so storms a few cells apart don't count as a difference.`,

  fields(mode, _variable, ov) {
    const current = ["refc"];
    if (ov.has("isobars") || ov.has("centers")) current.push("mslp");
    return { primary: "refc", current, older: mode === "trend" ? ["refc"] : [] };
  },

  title: (mode, _v, t) => `${t.model} simulated radar${mode === "trend" ? " trend" : ""}`,

  explain(mode) {
    return (mode === "trend"
      ? `<p><strong>Shading:</strong> the change in the strongest echo within about ${NEAR_KM} km (dBZ), the current run minus the older run, both valid at the same time. Runs rarely place a storm in exactly the same spot, so comparing point by point would show mostly noise.</p>
         <p class="legend-row"><span class="sw red"></span> current run stronger <span class="sw blue"></span> weaker, or none</p>`
      : `<p><strong>Shading:</strong> simulated composite reflectivity (dBZ): the strongest echo a radar would see anywhere above each point if the forecast were right. About 20 is light rain, 40 heavy rain, and 50 or more strong storms, often with hail.</p>
         <p class="note">It's a snapshot at the valid time. The timing and shape of storms matter more than the exact spot of any one. Echoes under ${RADAR_BINS[0]} dBZ aren't shaded.</p>`) +
      `<p><strong>Contours:</strong> sea-level isobars every 4 hPa, with high and low centers.</p>`;
  },

  scene(inp: ViewInputs): Scene {
    const refc = band(inp.cur, "refc", "refc")!;
    const old = band(inp.old, "refc", "refc");
    const mslp = band(inp.cur, "mslp", "mslp");
    const layers = pressureLayers(inp, inp.overlays.has("isobars"), inp.overlays.has("centers"));
    const top = extreme(refc, inp, 1);

    if (inp.mode === "fcst") {
      return {
        raster: { kind: "binned", values: refc, bins: RADAR_BINS, colors: RADAR_COLORS },
        layers,
        colorbar: { kind: "bins", bins: RADAR_BINS, colors: RADAR_COLORS, label: "dBZ" },
        caption: "Simulated composite reflectivity (dBZ)",
        stats: [statRow("Strongest echo", dbz(top.v), top)],
        readout: (k) => [
          { label: "Radar", value: dbz(refc[k]) },
          { label: "Pressure", value: fmtNum(mslp?.[k], 1, " hPa") },
        ],
      };
    }

    const near = (v: Float32Array, side: string) => inp.memo(`near/${side}`, () => strongestNear(v, inp.grid));
    const a = near(refc, "cur"), b = old && near(old, "old");
    const t = trend({ ...inp, cur: { near: { v: a } }, old: b ? { near: { v: b } } : {} }, "near", "v", "radar", redBlue);
    const change = (d: number) => given(d, (v) => `${fmtSigned(v)} dBZ`);
    const stats = [];
    if (t.d) {
      const up = extreme(t.d, inp, 1), down = extreme(t.d, inp, -1);
      stats.push(statRow("Largest increase", change(up.v), up, "pos"), statRow("Largest decrease", change(down.v), down, "neg"));
    }
    const what = `Δ strongest echo within ${NEAR_KM} km (dBZ)`;
    return {
      raster: t.raster,
      layers,
      colorbar: t.colorbar,
      caption: t.d ? `${what} · ${inp.sides.minus} · ${scaleNote(inp.limitMode, t.shown, "dBZ")}` : `${what} · no comparison for this frame`,
      stats,
      readout: (k) => [
        { label: `${inp.sides.cur}, within ${NEAR_KM} km`, value: dbz(a[k]) },
        { label: `${inp.sides.old}, within ${NEAR_KM} km`, value: dbz(b?.[k]) },
        { label: "Δ", value: t.d ? change(t.d[k]) : "n/a", cls: t.d ? signClass(t.d[k]) : "" },
      ],
    };
  },
};
