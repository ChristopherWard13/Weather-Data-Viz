import { cellsPerTuned, contourLines, smoothForContours } from "../contours";
import { findExtrema } from "../extrema";
import type { Grid } from "../types";
import type { Layer, Marker, ViewInputs } from "./types";

const ISOBARS = Array.from({ length: (1080 - 920) / 4 + 1 }, (_, i) => 920 + 4 * i);

/** Isobars every 4 hPa and H/L centers from mean sea-level pressure. */
export function pressureLayers(inp: ViewInputs, showIsobars: boolean, showCenters: boolean): Layer[] {
  const mslp = inp.cur.mslp?.mslp;
  if (!mslp) return [];
  const { grid } = inp;
  const key = `${inp.pair.currentRun}/${inp.pair.currentFhr}`;
  const layers: Layer[] = [];
  if (showIsobars) {
    const lines = inp.memo(`isobars/${key}`, () =>
      contourLines(smoothForContours(mslp, grid, 3), grid, ISOBARS));
    layers.push({
      kind: "contours",
      lines,
      style: { color: "rgba(17,24,39,0.9)", width: 1.2, label: (v) => String(v), labelColor: "#111827", labelSpacing: 360 },
    });
  }
  if (showCenters) {
    const items = inp.memo(`centers/${key}`, () => centers(mslp, grid));
    layers.push({ kind: "markers", items });
  }
  return layers;
}

/** Cells of 0.25° (4°) a center has to be the highest or lowest point within, and by how much (hPa). */
const CENTER_RADIUS = 16, CENTER_PROMINENCE = 3;

/**
 * H/L centers, found the same way in degrees on every grid. A finer grid's
 * smoothed field is sampled every 0.25°, since the smoothing leaves nothing
 * smaller and neighbours 0.05° apart in a broad high differ by less than
 * the rounding; each center then moves to the best point around it.
 */
export function centers(mslp: Float32Array, grid: Grid): Marker[] {
  const { nx, ny } = grid;
  // Heavier smoothing than the isobars: only synoptic-scale centers.
  const smooth = smoothForContours(mslp, grid, 8);
  const every = Math.max(1, Math.round(cellsPerTuned(grid)));
  const sx = Math.floor((nx - 1) / every) + 1, sy = Math.floor((ny - 1) / every) + 1;
  const sampled = every === 1 ? smooth : new Float32Array(sx * sy);
  if (every > 1) {
    for (let j = 0; j < sy; j++) for (let i = 0; i < sx; i++) sampled[j * sx + i] = smooth[j * every * nx + i * every];
  }
  return findExtrema(sampled, sx, sy, CENTER_RADIUS, CENTER_PROMINENCE).map((e) => {
    const sign = e.kind === "H" ? 1 : -1;
    let at = e.j * every * nx + e.i * every;
    const [i0, j0] = [e.i * every, e.j * every];
    for (let j = Math.max(0, j0 - every + 1); j < Math.min(ny, j0 + every); j++) {
      for (let i = Math.max(0, i0 - every + 1); i < Math.min(nx, i0 + every); i++) {
        if (sign * smooth[j * nx + i] > sign * smooth[at]) at = j * nx + i;
      }
    }
    return {
      kind: e.kind,
      value: mslp[at],
      lon: grid.lon0 + (at % nx) * grid.dlon,
      lat: grid.lat0 + Math.floor(at / nx) * grid.dlat,
    };
  });
}
