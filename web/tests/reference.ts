// The contouring, smoothing and pressure-center code as it was before the
// regional grids (main at 7a7fe73), kept to prove that na025 maps draw the
// same as they did. Not used by the site.
import { contours } from "d3-contour";
import { toLonLat, type IsoLine } from "../src/contours";
import type { Extremum } from "../src/extrema";
import type { Grid } from "../src/types";

export function oldSmooth(frame: ArrayLike<number>, nx: number, ny: number, passes = 1): Float32Array {
  let src = Float32Array.from(frame);
  const tmp = new Float32Array(nx * ny);
  for (let p = 0; p < passes; p++) {
    const out = new Float32Array(nx * ny);
    for (let j = 0; j < ny; j++) {
      const row = j * nx;
      for (let i = 0; i < nx; i++) {
        const l = src[row + Math.max(0, i - 1)];
        const r = src[row + Math.min(nx - 1, i + 1)];
        tmp[row + i] = 0.25 * l + 0.5 * src[row + i] + 0.25 * r;
      }
    }
    for (let j = 0; j < ny; j++) {
      const up = Math.max(0, j - 1) * nx;
      const dn = Math.min(ny - 1, j + 1) * nx;
      const row = j * nx;
      for (let i = 0; i < nx; i++) out[row + i] = 0.25 * tmp[up + i] + 0.5 * tmp[row + i] + 0.25 * tmp[dn + i];
    }
    src = out;
  }
  return src;
}

export function oldContourLines(values: ArrayLike<number>, grid: Grid, thresholds: number[]): IsoLine[] {
  const { nx, ny } = grid;
  const gen = contours().size([nx, ny]).smooth(true);
  const out: IsoLine[] = [];
  for (const t of thresholds) {
    for (const polygon of gen.contour(values as number[], t).coordinates) {
      for (const ring of polygon) {
        for (const part of splitAtFrame(ring as [number, number][], nx, ny)) {
          out.push({ value: t, closed: part.closed, coords: part.points.map(([x, y]) => toLonLat(x, y, grid)) });
        }
      }
    }
  }
  return out;
}

function splitAtFrame(ring: [number, number][], nx: number, ny: number): { points: [number, number][]; closed: boolean }[] {
  const onFrame = ([x, y]: [number, number]) => x <= 0 || x >= nx || y <= 0 || y >= ny;
  const pts = ring.length > 1 && ring[0][0] === ring[ring.length - 1][0] && ring[0][1] === ring[ring.length - 1][1]
    ? ring.slice(0, -1)
    : ring.slice();
  const start = pts.findIndex(onFrame);
  if (start < 0) return pts.length > 2 ? [{ points: [...pts, pts[0]], closed: true }] : [];
  const parts: { points: [number, number][]; closed: boolean }[] = [];
  let run: [number, number][] = [];
  for (const p of [...pts.slice(start), ...pts.slice(0, start)]) {
    if (onFrame(p)) {
      if (run.length > 1) parts.push({ points: run, closed: false });
      run = [];
    } else run.push(p);
  }
  if (run.length > 1) parts.push({ points: run, closed: false });
  return parts;
}

export function oldFindExtrema(values: Float32Array, nx: number, ny: number, radius: number, prominence: number): Extremum[] {
  const max = windowed(values, nx, ny, radius, Math.max);
  const min = windowed(values, nx, ny, radius, Math.min);
  const edge = Math.ceil(radius / 2);
  const out: Extremum[] = [];
  const strict = (i: number, j: number, sign: number) => {
    for (let dj = -1; dj <= 1; dj++) for (let di = -1; di <= 1; di++) {
      if ((di || dj) && sign * values[(j + dj) * nx + i + di] >= sign * values[j * nx + i]) return false;
    }
    return true;
  };
  for (let j = edge; j < ny - edge; j++) {
    for (let i = edge; i < nx - edge; i++) {
      const k = j * nx + i, v = values[k];
      if (v === max[k] && v - min[k] >= prominence && strict(i, j, 1)) out.push({ i, j, value: v, kind: "H" });
      else if (v === min[k] && max[k] - v >= prominence && strict(i, j, -1)) out.push({ i, j, value: v, kind: "L" });
    }
  }
  const strength = (e: Extremum) => (e.kind === "H" ? e.value : -e.value);
  const kept: Extremum[] = [];
  for (const e of [...out].sort((a, b) => strength(b) - strength(a))) {
    if (!kept.some((k) => k.kind === e.kind && Math.hypot(k.i - e.i, k.j - e.j) <= 2 * radius)) kept.push(e);
  }
  return kept;
}

function windowed(values: Float32Array, nx: number, ny: number, r: number, op: (a: number, b: number) => number): Float32Array {
  const tmp = new Float32Array(nx * ny), out = new Float32Array(nx * ny);
  for (let j = 0; j < ny; j++) for (let i = 0; i < nx; i++) {
    let m = values[j * nx + i];
    for (let d = Math.max(0, i - r); d <= Math.min(nx - 1, i + r); d++) m = op(m, values[j * nx + d]);
    tmp[j * nx + i] = m;
  }
  for (let j = 0; j < ny; j++) for (let i = 0; i < nx; i++) {
    let m = tmp[j * nx + i];
    for (let d = Math.max(0, j - r); d <= Math.min(ny - 1, j + r); d++) m = op(m, tmp[d * nx + i]);
    out[j * nx + i] = m;
  }
  return out;
}

/** Lines in a comparable order (the order they're found in changes nothing on the map). */
export const sorted = (lines: IsoLine[]) =>
  lines.map((l) => ({ ...l, key: `${l.value}|${l.closed}|${l.coords.length}|${l.coords[0]}` })).sort((a, b) => (a.key < b.key ? -1 : 1));

/** A loop with nothing inside: grid points exactly at the level. d3 drew some of these specks; the site no longer draws any. */
export const speck = (l: IsoLine): boolean => {
  if (!l.closed) return false;
  let area = 0;
  for (let i = 1; i < l.coords.length; i++) {
    const [ax, ay] = l.coords[i - 1], [bx, by] = l.coords[i], [x0, y0] = l.coords[0];
    area += (ax - x0) * (by - y0) - (bx - x0) * (ay - y0);
  }
  return Math.abs(area) < 1e-9;
};
