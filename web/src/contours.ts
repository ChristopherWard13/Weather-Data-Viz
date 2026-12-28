import type { GeoProjection } from "d3-geo";
import type { Grid } from "./types";
import { nearestGridPoint } from "./projection";
import { screenBearing } from "./barbs";

export interface IsoLine {
  value: number;
  /** [lon, lat] vertices */
  coords: [number, number][];
  closed: boolean;
}

/** The grid spacing contour smoothing and pressure centers were tuned on (na025, degrees). */
export const TUNED_DEG = 0.25;

/** How many of the grid's cells make one 0.25° cell: 1 on `na025`, 5 on `conus005`, 10 on `hi0025`. */
export const cellsPerTuned = (grid: Pick<Grid, "dlat">): number => TUNED_DEG / Math.abs(grid.dlat);

/** Above this many 3x3 passes, three running-mean passes give the same smoothing at a fixed cost. */
const MAX_PASSES = 8;

/**
 * Smooth a field for contouring, by an amount set in degrees: `passes` of a
 * 3x3 binomial (1-2-1) filter on the 0.25° grid, or on a finer grid the same
 * spread in degrees.
 *
 * Frames are stored at a fixed step (1 kt, 1 °F, ...), so in flat parts of a
 * field a contour follows the quantization steps and comes out jagged, with
 * single-cell specks. One light pass (half-power scale ~0.5°, below the GFS
 * effective resolution) removes that; noisier fields such as sea-level
 * pressure over terrain take a few. Used for contouring only: shading, the
 * readout, and the stats use the raw values.
 *
 * The spread grows with the square root of the passes, so 0.05° would need 25
 * times as many. Three box means (running sums) stand in for them there,
 * whatever the width.
 *
 * Missing points (NaN) stay missing and count for nothing: each valid point is
 * the weighted mean of the valid points around it, so nothing is smeared in
 * from the data's edge and none of the edge is lost.
 */
export function smoothForContours(frame: ArrayLike<number>, grid: Pick<Grid, "nx" | "ny" | "dlat">, passes = 1): Float32Array {
  const { nx, ny } = grid;
  const equivalent = passes * cellsPerTuned(grid) ** 2;
  const n = Math.round(equivalent);
  // One 1-2-1 pass has a variance of half a cell squared
  const filter = n <= MAX_PASSES
    ? (v: Float32Array<ArrayBuffer>) => binomial(v, nx, ny, Math.max(1, n))
    : (v: Float32Array<ArrayBuffer>) => boxes(v, nx, ny, boxWidths(equivalent / 2));
  const src = Float32Array.from(frame);
  const out = new Float32Array(src.length);
  const valid = new Float32Array(src.length);
  let missing = false;
  for (let k = 0; k < src.length; k++) {
    if (src[k] === src[k]) valid[k] = 1;
    else {
      src[k] = 0;
      missing = true;
    }
  }
  const sum = filter(src);
  // The binomial filter clamps at the grid's edges, so its weights add up to 1 without a missing point
  if (!missing && n <= MAX_PASSES) return sum as Float32Array;
  const weight = filter(valid);
  for (let k = 0; k < out.length; k++) out[k] = valid[k] ? sum[k] / weight[k] : NaN;
  return out;
}

/** `passes` of the 3x3 binomial filter, edges clamped. */
function binomial(frame: Float32Array<ArrayBuffer>, nx: number, ny: number, passes: number): Float32Array<ArrayBuffer> {
  let src = frame;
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

/** Half-widths of three box means whose variances add up to about `variance` (cells squared). */
export function boxWidths(variance: number): number[] {
  // A box 2r + 1 wide has a variance of r(r + 1) / 3
  let r = 0;
  while ((r + 1) * (r + 2) <= variance) r++;
  const small = r * (r + 1), large = (r + 1) * (r + 2);
  const wide = Math.round((3 * (variance - small)) / (large - small));
  return [0, 1, 2].map((k) => (k < wide ? r + 1 : r));
}

/**
 * Box sums of the given half-widths in both directions, each divided by its
 * full width; outside the grid counts as 0. In doubles, so the running sums'
 * rounding is gone from the result: a field flat at exactly a contour's level
 * (32 °F over melting snow) has to stay flat, or the contour fills it with specks.
 */
function boxes(v: Float32Array, nx: number, ny: number, halves: number[]): Float64Array {
  let src = Float64Array.from(v);
  let out = new Float64Array(nx * ny);
  const sums = new Float64Array(nx);
  for (const r of halves) {
    const w = 1 / (2 * r + 1);
    for (let j = 0; j < ny; j++) {
      const row = j * nx;
      let sum = 0;
      for (let i = 0; i < Math.min(r, nx); i++) sum += src[row + i];
      for (let i = 0; i < nx; i++) {
        if (i + r < nx) sum += src[row + i + r];
        if (i - r - 1 >= 0) sum -= src[row + i - r - 1];
        out[row + i] = sum * w;
      }
    }
    [src, out] = [out, src];
    // Down the columns a row at a time, so memory is read in order
    sums.fill(0);
    for (let j = 0; j < Math.min(r, ny); j++) for (let i = 0; i < nx; i++) sums[i] += src[j * nx + i];
    for (let j = 0; j < ny; j++) {
      const row = j * nx, add = (j + r) * nx, drop = (j - r - 1) * nx;
      if (j + r < ny) for (let i = 0; i < nx; i++) sums[i] += src[add + i];
      if (drop >= 0) for (let i = 0; i < nx; i++) sums[i] -= src[drop + i];
      for (let i = 0; i < nx; i++) out[row + i] = sums[i] * w;
    }
    [src, out] = [out, src];
  }
  return src;
}

type Point = [number, number];

/** Marching-squares segments by case (bits: bottom left, bottom right, top right, top left at or above the level). */
const CASES: [Point, Point][][] = [
  [],
  [[[1, 1.5], [0.5, 1]]],
  [[[1.5, 1], [1, 1.5]]],
  [[[1.5, 1], [0.5, 1]]],
  [[[1, 0.5], [1.5, 1]]],
  [[[1, 1.5], [0.5, 1]], [[1, 0.5], [1.5, 1]]],
  [[[1, 0.5], [1, 1.5]]],
  [[[1, 0.5], [0.5, 1]]],
  [[[0.5, 1], [1, 0.5]]],
  [[[1, 1.5], [1, 0.5]]],
  [[[0.5, 1], [1, 0.5]], [[1.5, 1], [1, 1.5]]],
  [[[1.5, 1], [1, 0.5]]],
  [[[0.5, 1], [1.5, 1]]],
  [[[1, 1.5], [1.5, 1]]],
  [[[0.5, 1], [1, 1.5]]],
  [],
];

/** Cells are skipped in tiles of this many by this many whose values don't straddle a level. */
const TILE = 16;

/**
 * Contours of `values` (native grid, row 0 north) at each threshold, as
 * lon/lat polylines.
 *
 * Marching squares over the cells between grid points, stitched into lines.
 * A cell with a missing corner (NaN) draws nothing, so a line ends at the
 * data's edge, as it does at the grid's: none runs along either, or past it.
 *
 * It's d3-contour's algorithm (same cells, order and interpolation, so the
 * same lines), which this replaced for two reasons: d3 treats NaN as below
 * every level and draws a line around the hole, and it visits every cell for
 * every level. Here each level visits only the tiles it passes through.
 * contours.test.ts checks the lines against d3's; the one difference is a loop
 * that has shrunk to a point or a hairline (grid points exactly at the level,
 * lower all around), which d3 drew only some of the time and this never does.
 */
export function contourLines(values: ArrayLike<number>, grid: Grid, thresholds: number[]): IsoLine[] {
  const { nx, ny } = grid;
  const across = Math.ceil((nx - 1) / TILE), down = Math.ceil((ny - 1) / TILE);
  const lo = new Float64Array(across * down).fill(Infinity), hi = new Float64Array(across * down).fill(-Infinity);
  for (let tj = 0; tj < down; tj++) {
    for (let ti = 0; ti < across; ti++) {
      const t = tj * across + ti;
      let min = Infinity, max = -Infinity;
      // A tile's cells share the points on its far edges with the next tile
      for (let j = tj * TILE; j <= Math.min(ny - 1, (tj + 1) * TILE); j++) {
        for (let i = ti * TILE; i <= Math.min(nx - 1, (ti + 1) * TILE); i++) {
          const v = values[j * nx + i];
          if (v < min) min = v;
          if (v > max) max = v;
        }
      }
      lo[t] = min;
      hi[t] = max;
    }
  }

  const out: IsoLine[] = [];
  for (const level of thresholds) {
    const lines = new Stitcher(nx);
    for (let y = 0; y < ny - 1; y++) {
      const tiles = Math.floor(y / TILE) * across;
      const top = y * nx, bottom = top + nx;
      for (let ti = 0; ti < across; ti++) {
        if (!(lo[tiles + ti] < level && hi[tiles + ti] >= level)) continue;
        const end = Math.min(nx - 1, (ti + 1) * TILE);
        let x = ti * TILE;
        let a = values[bottom + x], d = values[top + x];
        for (; x < end; x++) {
          const b = values[bottom + x + 1], c = values[top + x + 1];
          const code = (a >= level ? 1 : 0) | (b >= level ? 2 : 0) | (c >= level ? 4 : 0) | (d >= level ? 8 : 0);
          if (code !== 0 && code !== 15 && a === a && b === b && c === c && d === d) {
            for (const [p, q] of CASES[code]) lines.add(p[0] + x, p[1] + y, q[0] + x, q[1] + y);
          }
          a = b;
          d = c;
        }
      }
    }
    for (const { points, closed } of lines.done()) {
      if (closed && points.length < 4) continue;
      for (const p of points) {
        // Slide each point along its cell edge to where the level is crossed
        const [x, y] = p, xt = x | 0, yt = y | 0;
        const v = values[yt * nx + xt];
        if (xt === x) {
          const v0 = values[yt * nx + xt - 1];
          p[0] = x + (level - v0) / (v - v0) - 0.5;
        }
        if (yt === y) {
          const v0 = values[(yt - 1) * nx + xt];
          p[1] = y + (level - v0) / (v - v0) - 0.5;
        }
      }
      // Points exactly at the level with lower ones all around: a speck that encloses nothing
      if (closed && area(points) === 0) continue;
      const coords = points.map(([x, y]) => toLonLat(x, y, grid));
      if (closed) coords[coords.length - 1] = coords[0];
      out.push({ value: level, closed, coords });
    }
  }
  return out;
}

/** Twice a closed line's area, taken from its first point so a collapsed loop comes to exactly 0. */
function area(ring: Point[]): number {
  const [x0, y0] = ring[0];
  let sum = 0;
  for (let i = 1; i < ring.length; i++) sum += (ring[i - 1][0] - x0) * (ring[i][1] - y0) - (ring[i][0] - x0) * (ring[i - 1][1] - y0);
  return sum;
}

interface Fragment {
  start: number;
  end: number;
  points: Point[];
}

/** Joins a level's segments end to end into lines. */
class Stitcher {
  private byStart = new Map<number, Fragment>();
  private byEnd = new Map<number, Fragment>();
  private closed: Point[][] = [];

  constructor(private nx: number) {}

  private index(x: number, y: number): number {
    return x * 2 + y * (this.nx + 1) * 4;
  }

  add(x0: number, y0: number, x1: number, y1: number): void {
    const { byStart, byEnd } = this;
    const start = this.index(x0, y0), end = this.index(x1, y1);
    const before = byEnd.get(start), after = byStart.get(end);
    if (before && after) {
      byEnd.delete(before.end);
      byStart.delete(after.start);
      if (before === after) {
        before.points.push([x1, y1]);
        this.closed.push(before.points);
        return;
      }
      // Grow the longer line, so joining many short ones to a long one stays cheap
      let points: Point[];
      if (before.points.length >= after.points.length) {
        points = before.points;
        for (const p of after.points) points.push(p);
      } else points = before.points.concat(after.points);
      const joined = { start: before.start, end: after.end, points };
      byStart.set(joined.start, joined);
      byEnd.set(joined.end, joined);
    } else if (before) {
      byEnd.delete(before.end);
      before.points.push([x1, y1]);
      before.end = end;
      byEnd.set(end, before);
    } else if (after) {
      byStart.delete(after.start);
      after.points.unshift([x0, y0]);
      after.start = start;
      byStart.set(start, after);
    } else {
      const f = { start, end, points: [[x0, y0], [x1, y1]] as Point[] };
      byStart.set(start, f);
      byEnd.set(end, f);
    }
  }

  /** Every line: closed loops, then those that end at an edge. */
  done(): { points: Point[]; closed: boolean }[] {
    return [
      ...this.closed.map((points) => ({ points, closed: true })),
      ...[...this.byStart.values()].map((f) => ({ points: f.points, closed: false })),
    ];
  }
}

export function toLonLat(x: number, y: number, grid: Grid): [number, number] {
  return [grid.lon0 + (x - 0.5) * grid.dlon, grid.lat0 + (y - 0.5) * grid.dlat];
}

// ---------------------------------------------------------------- drawing

export interface ContourStyle {
  color: string;
  width: number;
  dash?: number[];
  /** Label text for a contour value; omit for unlabeled lines. */
  label?: (v: number) => string;
  labelColor?: string;
  /** Minimum on-screen distance between labels of one line. */
  labelSpacing?: number;
  /** Per-value overrides, e.g. a bold freezing line among thin isotherms. */
  emphasize?: { value: number; color: string; width: number };
}

/** Optional flow arrows: chevrons along each line pointing downwind. */
export interface FlowArrows {
  /** Direction the wind blows FROM (degrees), native grid. */
  dir: Float32Array;
  grid: Grid;
  spacing?: number;
}

interface Placed {
  x: number;
  y: number;
  r: number;
}

/** Stroke contours, then label them along the line (and optionally add flow arrows). */
export function drawContours(
  ctx: CanvasRenderingContext2D,
  proj: GeoProjection,
  lines: IsoLine[],
  style: ContourStyle,
  width: number,
  height: number,
  arrows?: FlowArrows,
): void {
  const projected = lines.map((l) => ({
    value: l.value,
    pts: l.coords.map((c) => proj(c)!).filter(Boolean) as [number, number][],
  }));

  ctx.save();
  ctx.lineJoin = "round";
  ctx.lineCap = "round";
  const strokeAll = (filter: (v: number) => boolean, color: string, w: number) => {
    ctx.strokeStyle = color;
    ctx.lineWidth = w;
    ctx.setLineDash(style.dash ?? []);
    ctx.beginPath();
    for (const { value, pts } of projected) {
      if (!filter(value) || pts.length < 2) continue;
      ctx.moveTo(pts[0][0], pts[0][1]);
      for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i][0], pts[i][1]);
    }
    ctx.stroke();
  };
  const em = style.emphasize;
  strokeAll((v) => !em || v !== em.value, style.color, style.width);
  if (em) {
    // White casing keeps the emphasized line readable over any shading.
    strokeAll((v) => v === em.value, "rgba(255,255,255,0.85)", em.width + 2.2);
    strokeAll((v) => v === em.value, em.color, em.width);
  }
  ctx.setLineDash([]);

  const placed: Placed[] = [];
  const withLen = projected.map((p) => ({ ...p, len: pathLength(p.pts) })).sort((a, b) => b.len - a.len);

  if (style.label) {
    ctx.font = "600 12px ui-sans-serif, system-ui, -apple-system, 'Segoe UI', sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    const spacing = style.labelSpacing ?? 300;
    for (const { value, pts, len } of withLen) {
      if (len < 70) continue;
      const label = style.label(value);
      const w = ctx.measureText(label).width;
      const r = w / 2 + 7;
      const n = Math.max(1, Math.floor(len / spacing));
      for (let k = 0; k < n; k++) {
        const at = pointAt(pts, (len * (k + 0.5)) / n, 9);
        if (!at) continue;
        const { x, y, angle } = at;
        if (x < r || y < 8 || x > width - r || y > height - 8) continue;
        if (placed.some((p) => Math.hypot(p.x - x, p.y - y) < p.r + r)) continue;
        placed.push({ x, y, r });
        ctx.save();
        ctx.translate(x, y);
        ctx.rotate(upright(angle));
        ctx.lineWidth = 3.5;
        ctx.strokeStyle = "rgba(255,255,255,0.95)";
        ctx.strokeText(label, 0, 0);
        ctx.fillStyle = (em && value === em.value ? em.color : style.labelColor) ?? style.color;
        ctx.fillText(label, 0, 0);
        ctx.restore();
      }
    }
  }

  if (arrows) drawFlowArrows(ctx, proj, withLen, arrows, placed, style.color);
  ctx.restore();
}

/** Chevrons along each line, pointing the way the wind blows there. */
function drawFlowArrows(
  ctx: CanvasRenderingContext2D,
  proj: GeoProjection,
  lines: { pts: [number, number][]; len: number }[],
  arrows: FlowArrows,
  placed: Placed[],
  color: string,
): void {
  const spacing = arrows.spacing ?? 120;
  const size = 6.5;
  for (const { pts, len } of lines) {
    if (len < 60) continue;
    const n = Math.max(1, Math.round(len / spacing));
    for (let k = 0; k < n; k++) {
      const at = pointAt(pts, (len * (k + 0.5)) / n, 6);
      if (!at) continue;
      if (placed.some((p) => Math.hypot(p.x - at.x, p.y - at.y) < p.r + size + 4)) continue;
      const ll = proj.invert!([at.x, at.y]);
      const gp = ll && nearestGridPoint(arrows.grid, ll[0], ll[1]);
      if (!ll || !gp) continue;
      const from = arrows.dir[gp.j * arrows.grid.nx + gp.i];
      if (Number.isNaN(from)) continue; // no wind there
      const [wx, wy] = screenBearing(proj, ll[0], ll[1], (from + 180) % 360);
      let tx = Math.cos(at.angle), ty = Math.sin(at.angle);
      const dot = tx * wx + ty * wy;
      if (Math.abs(dot) < 0.55) continue; // flow crosses the line here: no clear direction to show
      if (dot < 0) { tx = -tx; ty = -ty; }
      placed.push({ x: at.x, y: at.y, r: size });
      const back = (s: number) => [
        at.x - tx * size + s * -ty * size * 0.62,
        at.y - ty * size + s * tx * size * 0.62,
      ];
      const [ax, ay] = back(1), [bx, by] = back(-1);
      const tipX = at.x + tx * size * 0.35, tipY = at.y + ty * size * 0.35;
      for (const [stroke, w] of [["rgba(255,255,255,0.9)", 4], [color, 1.8]] as const) {
        ctx.strokeStyle = stroke;
        ctx.lineWidth = w;
        ctx.beginPath();
        ctx.moveTo(ax, ay);
        ctx.lineTo(tipX, tipY);
        ctx.lineTo(bx, by);
        ctx.stroke();
      }
    }
  }
}

function upright(angle: number): number {
  if (angle > Math.PI / 2) return angle - Math.PI;
  if (angle < -Math.PI / 2) return angle + Math.PI;
  return angle;
}

function pathLength(pts: [number, number][]): number {
  let L = 0;
  for (let i = 1; i < pts.length; i++) L += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]);
  return L;
}

/** Point at arc length s and the line's direction, smoothed over ±span px. */
function pointAt(pts: [number, number][], s: number, span: number) {
  const at = (target: number): [number, number] | null => {
    let acc = 0;
    for (let i = 1; i < pts.length; i++) {
      const seg = Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]);
      if (acc + seg >= target) {
        const t = seg ? (target - acc) / seg : 0;
        return [pts[i - 1][0] + (pts[i][0] - pts[i - 1][0]) * t, pts[i - 1][1] + (pts[i][1] - pts[i - 1][1]) * t];
      }
      acc += seg;
    }
    return null;
  };
  const c = at(s), a = at(Math.max(0, s - span)), b = at(s + span);
  if (!c || !a || !b) return null;
  return { x: c[0], y: c[1], angle: Math.atan2(b[1] - a[1], b[0] - a[0]) };
}
