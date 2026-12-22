/**
 * Pressure centers: grid points that are the max (H) or min (L) of the field
 * within ±radius cells, are strictly beyond all 8 neighbours (so plateaus
 * never count), and stand out from that neighbourhood by at least
 * `prominence`. Points within `radius / 2` of the domain's edge, or of a
 * missing point (NaN: the data's edge), are skipped, since the true center may
 * lie outside.
 */
export interface Extremum {
  i: number;
  j: number;
  value: number;
  kind: "H" | "L";
}

export function findExtrema(values: Float32Array, nx: number, ny: number, radius: number, prominence: number): Extremum[] {
  const max = windowedMax(values, nx, ny, radius, 1);
  const min = windowedMax(values, nx, ny, radius, -1); // the negated field's max
  const edge = Math.ceil(radius / 2);
  const gaps = values.some((v) => v !== v)
    ? windowedMax(Float32Array.from(values, (v) => (v !== v ? 1 : 0)), nx, ny, edge, 1)
    : null;
  const out: Extremum[] = [];
  for (let j = edge; j < ny - edge; j++) {
    for (let i = edge; i < nx - edge; i++) {
      const k = j * nx + i;
      const v = values[k];
      if (v !== v || (gaps && gaps[k])) continue;
      if (v === max[k] && v + min[k] >= prominence && strict(values, nx, i, j, 1)) out.push({ i, j, value: v, kind: "H" });
      else if (v === -min[k] && max[k] - v >= prominence && strict(values, nx, i, j, -1)) out.push({ i, j, value: v, kind: "L" });
    }
  }
  return dedupe(out, radius);
}

function strict(values: Float32Array, nx: number, i: number, j: number, sign: 1 | -1): boolean {
  const v = values[j * nx + i];
  for (let dj = -1; dj <= 1; dj++) {
    for (let di = -1; di <= 1; di++) {
      if ((di || dj) && sign * values[(j + dj) * nx + i + di] >= sign * v) return false;
    }
  }
  return true;
}

/**
 * The largest of `sign` × the values within ±rx cells across and ±ry down, one
 * direction at a time. Each line takes the same time whatever the radius (van
 * Herk's algorithm: running maxima from both ends of blocks as long as the
 * window, which always spans at most two). Missing points count for nothing.
 */
export function windowedMax(values: Float32Array, nx: number, ny: number, rx: number, sign: 1 | -1, ry = rx): Float32Array {
  const out = new Float32Array(nx * ny);
  for (let k = 0; k < out.length; k++) out[k] = values[k] === values[k] ? sign * values[k] : -Infinity;
  const size = Math.max(nx, ny) + 2 * Math.max(rx, ry);
  const ahead = new Float32Array(size), behind = new Float32Array(size);
  const line = (start: number, stride: number, n: number, r: number) => {
    const w = 2 * r + 1;
    const total = n + 2 * r; // r cells of nothing at each end
    const at = (p: number) => (p < r || p >= n + r ? -Infinity : out[start + (p - r) * stride]);
    for (let p = 0; p < total; p++) {
      const v = at(p);
      ahead[p] = p % w === 0 || v > ahead[p - 1] ? v : ahead[p - 1];
    }
    for (let p = total - 1; p >= 0; p--) {
      const v = at(p);
      behind[p] = p === total - 1 || p % w === w - 1 || v > behind[p + 1] ? v : behind[p + 1];
    }
    for (let i = 0; i < n; i++) {
      const a = behind[i], b = ahead[i + 2 * r];
      out[start + i * stride] = a > b ? a : b;
    }
  };
  for (let j = 0; j < ny; j++) line(j * nx, 1, nx, rx);
  for (let i = 0; i < nx; i++) line(i, nx, ny, ry);
  return out;
}

/**
 * Broad highs and lows can have several local maxima; keep only the most
 * extreme center of each kind within 2 x radius.
 */
function dedupe(items: Extremum[], radius: number): Extremum[] {
  const strength = (e: Extremum) => (e.kind === "H" ? e.value : -e.value);
  const kept: Extremum[] = [];
  for (const e of [...items].sort((a, b) => strength(b) - strength(a))) {
    const near = (k: Extremum) => k.kind === e.kind && Math.hypot(k.i - e.i, k.j - e.j) <= 2 * radius;
    if (!kept.some(near)) kept.push(e);
  }
  return kept;
}
