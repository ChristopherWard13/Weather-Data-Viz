// Derived per-frame work (contours, centers, differences) kept for redraws,
// limited by the memory it takes: a difference is 0.4 MB on the 0.25° grid
// but 2.9 MB on the 0.05° one, and contours run from a few points to thousands.

/** Roughly what a contour vertex takes: a two-number array and its slot. */
const POINT_BYTES = 48;

/** About how many bytes a memoized value keeps alive. */
export function sizeOf(v: unknown): number {
  if (ArrayBuffer.isView(v)) return v.byteLength;
  if (Array.isArray(v)) {
    // Points (pairs of numbers) by the thousand: count them without visiting each
    if (Array.isArray(v[0]) && typeof v[0][0] === "number") return 64 + v.length * POINT_BYTES;
    let n = 64;
    for (const x of v) n += sizeOf(x);
    return n;
  }
  if (v && typeof v === "object") {
    let n = 64;
    for (const x of Object.values(v)) n += sizeOf(x);
    return n;
  }
  return 8;
}

/** What the site's map keeps of it; each presentation slot keeps half as much. */
export const memoBytes = (touch: boolean): number => (touch ? 48e6 : 96e6);

/** A least-recently-used map limited by entries and bytes. The newest entry always stays. */
export class Memo {
  private map = new Map<string, { value: unknown; bytes: number }>();
  private total = 0;

  constructor(private entries = 300, private limit = memoBytes(false)) {}

  get bytes(): number {
    return this.total;
  }

  get size(): number {
    return this.map.size;
  }

  get<T>(key: string, make: () => T): T {
    const hit = this.map.get(key);
    if (hit) {
      this.map.delete(key);
      this.map.set(key, hit);
      return hit.value as T;
    }
    const value = make();
    const bytes = sizeOf(value);
    this.map.set(key, { value, bytes });
    this.total += bytes;
    while (this.map.size > 1 && (this.map.size > this.entries || this.total > this.limit)) {
      const [old, e] = this.map.entries().next().value!;
      this.map.delete(old);
      this.total -= e.bytes;
    }
    return value;
  }
}
