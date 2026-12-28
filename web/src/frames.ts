import { Dropped, type FetchQueue, type Fetched, frameQueue, keyOf } from "./fetchqueue";
import { parseRunId } from "./time";
import type { Bands, FieldSpec, Manifest } from "./types";

export class FrameUnavailable extends Error {
  constructor(public run: string, public field: string, public fhr: number, reason: string) {
    super(reason);
  }
}

const GZIP_MAGIC = [0x1f, 0x8b];

/** Undo gzip (unless a server already did) and check the size. */
export async function gunzipFrame(buf: ArrayBuffer, expectedBytes: number): Promise<Uint8Array> {
  let bytes = new Uint8Array(buf);
  if (bytes[0] === GZIP_MAGIC[0] && bytes[1] === GZIP_MAGIC[1]) {
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"));
    bytes = new Uint8Array(await new Response(stream).arrayBuffer());
  }
  if (bytes.length !== expectedBytes) {
    throw new Error(`frame is ${bytes.length} bytes, expected ${expectedBytes}`);
  }
  return bytes;
}

/**
 * Raw frame bytes (format v3) -> physical band values. Bands are concatenated;
 * each row is row-delta encoded (running sum modulo 2^bits undoes it); uint16
 * is little-endian; value = stored * scale + offset, or NaN where the band
 * declares `nodata` and the stored value equals it.
 */
export function decodeBands(raw: Uint8Array, field: FieldSpec, nx: number, ny: number): Bands {
  const out: Bands = {};
  let pos = 0;
  for (const b of field.bands) {
    const n = nx * ny, wide = b.dtype === "uint16";
    out[b.name] = decodeBand(wide ? words(raw, pos, n) : raw.subarray(pos, pos + n), wide ? 0xffff : 0xff, valuesOf(b), nx, ny);
    pos += n * (wide ? 2 : 1);
  }
  return out;
}

const LITTLE_ENDIAN = new Uint8Array(new Uint16Array([1]).buffer)[0] === 1;

/** `n` little-endian uint16s from byte `pos`: in place where the bytes allow, otherwise a copy. */
function words(raw: Uint8Array, pos: number, n: number): Uint16Array {
  const at = raw.byteOffset + pos;
  if (LITTLE_ENDIAN && at % 2 === 0) return new Uint16Array(raw.buffer, at, n);
  const view = new DataView(raw.buffer, at, 2 * n);
  return Uint16Array.from({ length: n }, (_, i) => view.getUint16(2 * i, true));
}

function decodeBand(stored: Uint8Array | Uint16Array, mask: number, value: Float32Array, nx: number, ny: number): Float32Array {
  const values = new Float32Array(nx * ny);
  for (let k = 0; k < values.length;) {
    let acc = 0;
    for (const end = k + nx; k < end; k++) {
      acc = (acc + stored[k]) & mask;
      values[k] = value[acc];
    }
  }
  return values;
}

const tables = new Map<string, Float32Array>();

/** What each stored value of a band stands for (a band has at most 65,536), kept per scale, offset and nodata. */
function valuesOf(b: FieldSpec["bands"][number]): Float32Array {
  const key = `${b.dtype}|${b.scale}|${b.offset}|${b.nodata}`;
  let t = tables.get(key);
  if (!t) {
    t = new Float32Array(b.dtype === "uint16" ? 65536 : 256);
    for (let v = 0; v < t.length; v++) t[v] = v === b.nodata ? NaN : v * b.scale + b.offset;
    tables.set(key, t);
  }
  return t;
}

export function framePath(template: string, run: string, field: string, fhr: number): string {
  return template
    .replace("{run}", run)
    .replace("{field}", field)
    .replace("{fhr:03d}", String(fhr).padStart(3, "0"));
}

// ------------------------------------------------------------------ run files (container wxrb1)

/** Bytes fetched first from a run file: its index fits (the pipeline's HEADER_PROBE). */
export const HEADER_PROBE = 4096;
const MAGIC = [0x57, 0x58, 0x52, 0x42]; // "WXRB"

/** A run file's index: field id -> hour -> [offset, length] of the frame's gzip bytes. */
export type RunIndex = Record<string, Map<number, [number, number]>>;

/** How many bytes from a run file's start its header takes (magic, length and index). */
export function headerLength(bytes: Uint8Array): number {
  if (bytes.length < 8 || MAGIC.some((b, i) => bytes[i] !== b)) throw new Error("not a run file (no WXRB header)");
  return 8 + new DataView(bytes.buffer, bytes.byteOffset + 4, 4).getUint32(0, true);
}

/**
 * A run file's index, from its first `headerLength` bytes or more: little-endian
 * uint32 n after the magic, then n bytes of JSON,
 * {"v": 1, "fields": {"t2m": [[fhr, offset, length], ...]}}.
 */
export function parseIndex(bytes: Uint8Array): RunIndex {
  const n = headerLength(bytes);
  if (bytes.length < n) throw new Error(`the run file's header is ${n} bytes; only ${bytes.length} were read`);
  const doc = JSON.parse(new TextDecoder().decode(bytes.subarray(8, n))) as { v: number; fields: Record<string, number[][]> };
  if (doc.v !== 1) throw new Error(`run file version ${doc.v}, expected 1`);
  const out: RunIndex = {};
  for (const [field, entries] of Object.entries(doc.fields)) {
    out[field] = new Map(entries.map(([f, off, len]) => [f, [off, len] as [number, number]]));
  }
  return out;
}

/** Fires "frame" when any cache decodes or evicts a frame (the scrubber marks what's loaded). */
export const frameEvents = new EventTarget();

/** Whole run files kept when a server or browser won't do byte ranges (a few: they're a run of one field). */
const WHOLE_FILES = 8;
/**
 * A refused CORS preflight looks like any network error, so a ranged request
 * that fails counts against ranges only when the same file then loads whole.
 * After this many such files, every cache reads whole files for the rest of the
 * page's life; until then each such file is read whole on its own.
 */
const RANGE_FAILURES_TO_GIVE_UP = 2;
let rangeFailures = 0;
let rangesRefused = false;

/** Decoded frames each model keeps: this many, and no more than this many bytes. */
export const FRAME_CAPACITY = 400;
/**
 * 400 one-band frames of the 0.25° grid take 170 MB, so there the count is
 * usually the limit; a 0.05° frame takes 2.9 MB a band, so this is about 90.
 */
export const FRAME_BYTES = 256e6;
/** A frame this big decoded also keeps its download, so a loop longer than FRAME_BYTES needs no second one. */
const KEEP_PACKED_FROM = 1e6;
/** What one model's cache may hold: decoded frames, how many of them, and the downloads of big ones. */
export interface FrameLimits {
  frames: number;
  decoded: number;
  packed: number;
}
export const DESKTOP_LIMITS: FrameLimits = { frames: FRAME_CAPACITY, decoded: FRAME_BYTES, packed: 96e6 };
/**
 * A phone's browser tab has less to give. Downloads are about a tenth of the
 * decoded size (0.05 to 0.4 MB on the 0.05° grid), so they hold a whole run
 * (the RRFS's wind trend, the biggest loop, is about 35 MB) and showing one
 * again costs a few ms of decoding, not a download.
 */
export const TOUCH_LIMITS: FrameLimits = { frames: FRAME_CAPACITY, decoded: 64e6, packed: 48e6 };

const bigFrames = (m: Manifest) => Object.keys(m.fields).some((f) => decodedBytes(m, f) >= KEEP_PACKED_FROM);

/** The limits for a model on this device: models of small frames, whose downloads aren't kept, have the same on both. */
export const frameLimits = (m: Manifest, touch: boolean): FrameLimits => (touch && bigFrames(m) ? TOUCH_LIMITS : DESKTOP_LIMITS);

/** What a model of big frames keeps decoded once it's off screen. */
const IDLE_BYTES = 32e6;

/** Counts screens drawn: frames asked for since the last `beginScreen` are the ones on it. */
let screen = 0;
const caches = new Set<FrameCache>();

/**
 * A new screen is about to load (one map, both sides of a comparison, or every
 * presentation slot): what it asks for stays cached until the next, whatever
 * the limits. Models with big frames that the last two screens didn't use let
 * most of theirs go.
 */
export function beginScreen(): void {
  screen++;
  for (const c of caches) c.idle();
}

/** A frame's size once decoded: 4 bytes a value. */
export const decodedBytes = (m: Manifest, field: string): number => {
  const spec = m.fields[field];
  return spec ? spec.bands.length * m.grid.nx * m.grid.ny * 4 : 0;
};

interface Entry {
  bands: Promise<Bands>;
  bytes: number;
  /** The last screen that drew it. */
  screen: number;
  /** A big frame still downloading: it takes no memory yet, and evicting it would only download it twice. */
  pending: boolean;
}

/**
 * Fetches and decodes frames on demand, with an LRU cache and de-duplicated
 * requests. Downloads go through a queue shared with the other models.
 *
 * Schema 4 keeps each run's field in one run file: the cache reads the file's
 * index once (its first HEADER_PROBE bytes), then each frame by byte range. A
 * server that answers a range with the whole file (200), or a browser whose
 * ranged request fails outright, gets whole files instead, sliced locally.
 * Schema 3 (a file per frame) is still read, until every product is converted.
 */
export class FrameCache {
  private cache = new Map<string, Entry>();
  private bytes = 0;
  /** Gzip bytes of big frames, kept past their decoded form. */
  private packed = new Map<string, ArrayBuffer>();
  private packedBytes = 0;
  private lastScreen = 0;
  /** Keys whose frame has decoded and is still cached. */
  private ready = new Set<string>();
  /** Run file URL -> its index (pending or read). */
  private indexes = new Map<string, Promise<RunIndex>>();
  private indexed = new Map<string, RunIndex>();
  /** Run file URL -> the whole file, when it came whole. */
  private whole = new Map<string, Promise<ArrayBuffer>>();
  /** Frames asked for as preloads, then needed by the map while still downloading. */
  private promoted = new Set<string>();
  /**
   * The frames waiting on a shared download still in flight (a file's index or
   * the whole file): if the queue drops it, every one of them leaves the cache at
   * once, so a request right after a change of view downloads it afresh.
   */
  private waiting = new Map<string, Set<() => void>>();

  constructor(
    private manifest: Manifest,
    private baseUrl: string,
    private limits: FrameLimits = DESKTOP_LIMITS,
    private queue: FetchQueue = frameQueue,
  ) {
    if (bigFrames(manifest)) caches.add(this);
  }

  /** Is the frame cached, so drawing it needs no download? */
  has(run: string, field: string, fhr: number): boolean {
    const key = `${run}/${field}/${fhr}`;
    return this.ready.has(key) || this.packed.has(key);
  }

  /** Bytes of decoded frames held (and of small ones being fetched). */
  get decoded(): number {
    return this.bytes;
  }

  /** How many frames of these fields (one of each per step) fit in `share` of the cache. */
  steps(fields: string[], share: number): number {
    const bytes = fields.reduce((n, f) => n + decodedBytes(this.manifest, f), 0);
    return Math.floor(share * Math.min(this.limits.frames / Math.max(1, fields.length), this.limits.decoded / Math.max(1, bytes)));
  }

  /** Let go of all but IDLE_BYTES if the last two screens drew nothing from here. */
  idle(): void {
    if (screen - this.lastScreen > 2) this.trim(IDLE_BYTES);
  }

  /** Drop the frames used longest ago until the rest fit, keeping any on the current screen. */
  private trim(maxBytes = this.limits.decoded): void {
    if (this.cache.size <= this.limits.frames && this.bytes <= maxBytes) return;
    let gone = false;
    for (const [key, e] of this.cache) {
      if (this.cache.size <= this.limits.frames && this.bytes <= maxBytes) break;
      if (e.screen === screen || e.pending) continue;
      this.drop(key);
      // An evicted frame is no longer loaded, unless its download was kept: the scrubber's marks catch up
      if (this.ready.delete(key) && !this.packed.has(key)) gone = true;
    }
    if (gone) frameEvents.dispatchEvent(new Event("frame"));
  }

  private drop(key: string): void {
    const e = this.cache.get(key);
    if (!e) return;
    this.cache.delete(key);
    this.bytes -= e.bytes;
  }

  /** Keep a big frame's download, up to the limit. */
  private pack(key: string, buf: ArrayBuffer): void {
    if (this.packed.has(key)) return;
    this.packed.set(key, buf);
    this.packedBytes += buf.byteLength;
    for (const [old, b] of this.packed) {
      if (this.packedBytes <= this.limits.packed) break;
      this.packed.delete(old);
      this.packedBytes -= b.byteLength;
    }
  }

  /** Why a frame can't be loaded, or null if the manifest lists it. */
  missingReason(run: string, field: string, fhr: number): string | null {
    const spec = this.manifest.fields[field];
    if (!spec) return `unknown field ${field}`;
    if (fhr < spec.min_fhr) return `${spec.label.toLowerCase()} starts at F${String(spec.min_fhr).padStart(3, "0")}`;
    const entry = this.manifest.runs.find((r) => r.id === run);
    if (!entry) return "run not retained";
    if (!(entry.hours[field] ?? []).includes(fhr)) return "forecast hour not available";
    return null;
  }

  /** The run file holding a frame (schema 4), or null for schema 3's file per frame. */
  private runFile(run: string, field: string): string | null {
    if (this.manifest.schema_version !== 4) return null;
    const name = this.manifest.runs.find((r) => r.id === run)?.files?.[field];
    if (!name) throw new FrameUnavailable(run, field, -1, "no run file named");
    return new URL(this.manifest.file_template!.replace("{run}", run).replace("{file}", name), this.baseUrl).toString();
  }

  /**
   * A frame's bands. `urgent` (the default): the map is waiting for it, so its
   * download goes ahead of preloads; otherwise it's a preload, ranked by how
   * near its valid time is to the viewer's. `onScreen`: it's drawn on the
   * current screen, so it stays cached until the next ("Preload loop" is
   * urgent, but only the frames shown need to stay).
   */
  get(run: string, field: string, fhr: number, urgent = true, onScreen = urgent): Promise<Bands> {
    const key = `${run}/${field}/${fhr}`;
    if (onScreen) this.lastScreen = screen;
    const hit = this.cache.get(key);
    if (hit) {
      this.cache.delete(key);
      this.cache.set(key, hit);
      if (onScreen) hit.screen = screen;
      if (urgent) this.promote(run, field, fhr);
      return hit.bands;
    }
    const reason = this.missingReason(run, field, fhr);
    if (reason) return Promise.reject(new FrameUnavailable(run, field, fhr, reason));

    const spec = this.manifest.fields[field];
    const { nx, ny } = this.manifest.grid;
    const bytes = decodedBytes(this.manifest, field), big = bytes >= KEEP_PACKED_FROM;
    const valid = parseRunId(run).getTime() + fhr * 3600e3;
    // A dropped preload leaves the cache at once, so the next request downloads it afresh
    const forget = () => {
      if (this.cache.get(key)?.bands === p) this.drop(key);
    };
    const packed = this.packed.get(key);
    if (packed) {
      this.packed.delete(key); // to the newest end
      this.packed.set(key, packed);
    }
    const p: Promise<Bands> = (packed ? Promise.resolve(packed) : this.download(run, field, fhr, valid, () => urgent || this.promoted.has(key), forget))
      .then(async (buf) => {
        const raw = await gunzipFrame(buf, spec.frame_bytes);
        if (big) this.pack(key, buf);
        return raw;
      })
      .then((raw) => {
        const bands = decodeBands(raw, spec, nx, ny);
        const entry = this.cache.get(key);
        if (entry?.bands === p) {
          this.ready.add(key);
          if (entry.pending) {
            entry.pending = false;
            entry.bytes = bytes;
            this.bytes += bytes;
            this.trim();
          }
          frameEvents.dispatchEvent(new Event("frame"));
        }
        return bands;
      });
    p.catch(forget); // let a later request retry
    p.finally(() => this.promoted.delete(key)).catch(() => {});
    this.cache.set(key, { bands: p, bytes: big ? 0 : bytes, screen: onScreen ? screen : -1, pending: big });
    if (!big) this.bytes += bytes;
    this.trim();
    return p;
  }

  /** Warm the cache without surfacing errors. */
  preload(run: string, field: string, fhr: number): void {
    if (!this.missingReason(run, field, fhr)) this.get(run, field, fhr, false).catch(() => {});
  }

  /** A pending frame is needed now: start its downloads (its file's index, then the frame) if they're waiting. */
  private promote(run: string, field: string, fhr: number): void {
    if (!this.ready.has(`${run}/${field}/${fhr}`)) this.promoted.add(`${run}/${field}/${fhr}`);
    const file = this.runFile(run, field);
    if (!file) {
      this.queue.promote(new URL(framePath(this.manifest.path_template!, run, field, fhr), this.baseUrl).toString());
      return;
    }
    this.queue.promote(keyOf({ url: file, range: [0, HEADER_PROBE - 1] }));
    this.queue.promote(file); // the whole file, when it's read whole
    const span = this.indexed.get(file)?.[field]?.get(fhr);
    if (span) this.queue.promote(keyOf({ url: file, range: [span[0], span[0] + span[1] - 1] }));
  }

  /**
   * A frame's gzip bytes. `urgent()` is asked as each download starts: a preload
   * the map has since asked for (`promote`) goes ahead of the other preloads.
   */
  private async download(run: string, field: string, fhr: number, valid: number, urgent: () => boolean,
                         onDrop: () => void): Promise<ArrayBuffer> {
    const fail = (res: Fetched) => new FrameUnavailable(run, field, fhr, `HTTP ${res.status}`);
    const file = this.runFile(run, field);
    if (!file) {
      const url = new URL(framePath(this.manifest.path_template!, run, field, fhr), this.baseUrl).toString();
      const res = await this.queue.fetch(url, valid, urgent(), onDrop);
      if (!res.ok) throw fail(res);
      return res.body!;
    }
    try {
      return await this.fromRunFile(file, run, field, fhr, valid, urgent, onDrop);
    } catch (e) {
      // A dropped preload stays Dropped; anything else (an index that won't load) is this frame unavailable
      if (e instanceof Dropped || e instanceof FrameUnavailable) throw e;
      throw new FrameUnavailable(run, field, fhr, e instanceof Error ? e.message : String(e));
    }
  }

  private async fromRunFile(file: string, run: string, field: string, fhr: number, valid: number,
                            urgent: () => boolean, onDrop: () => void): Promise<ArrayBuffer> {
    const fail = (res: Fetched) => new FrameUnavailable(run, field, fhr, `HTTP ${res.status}`);
    const index = await this.index(file, valid, urgent(), onDrop);
    const span = index[field]?.get(fhr);
    if (!span) throw new FrameUnavailable(run, field, fhr, "not in its run file");
    const [off, len] = span;
    const cut = (buf: ArrayBuffer) => buf.slice(off, off + len);
    const whole = this.whole.get(file);
    if (whole) return cut(await this.shared(`whole ${file}`, whole, file, urgent(), onDrop));
    const res = await this.ranged(file, [off, off + len - 1], valid, urgent(), onDrop);
    if (!res.ok) throw fail(res);
    if (res.status === 200) return cut(this.keep(file, res.body!)); // the whole file came
    if (res.body!.byteLength !== len) throw new Error(`frame is ${res.body!.byteLength} bytes of a ${len}-byte range`);
    return res.body!;
  }

  /**
   * Bytes `range` of a run file, or the whole file (status 200): when the server
   * sends it, when ranges have been given up on, or when the ranged request fails
   * and the file then loads whole (a refused CORS preflight). If it doesn't load
   * whole either, that was a network error: it fails this request only.
   */
  private async ranged(file: string, range: [number, number], valid: number, urgent: boolean,
                       onDrop: () => void): Promise<Fetched> {
    if (rangesRefused) return { ok: true, status: 200, body: await this.wholeFile(file, valid, urgent, onDrop) };
    try {
      return await this.queue.fetch({ url: file, range }, valid, urgent, onDrop);
    } catch (e) {
      if (!(e instanceof TypeError)) throw e; // Dropped, or anything else, isn't about ranges
      const body = await this.wholeFile(file, valid, urgent, onDrop);
      if (++rangeFailures >= RANGE_FAILURES_TO_GIVE_UP) rangesRefused = true;
      return { ok: true, status: 200, body };
    }
  }

  /**
   * Wait on a shared download still in flight (`key`: a file's index, or the whole
   * file). An urgent asker starts it if it's a waiting preload, and every asker is
   * told at once if the queue drops it.
   */
  private shared<T>(key: string, p: Promise<T>, file: string, urgent: boolean, frameDropped: () => void): Promise<T> {
    this.waiting.get(key)?.add(frameDropped);
    if (urgent) {
      this.queue.promote(keyOf({ url: file, range: [0, HEADER_PROBE - 1] }));
      this.queue.promote(file);
    }
    return p;
  }

  /** Track who waits on a new shared download; the returned onDrop tells them all. */
  private track(key: string, frameDropped: () => void, forget: () => void): () => void {
    const waiters = new Set([frameDropped]);
    this.waiting.set(key, waiters);
    return () => {
      forget();
      if (this.waiting.get(key) === waiters) this.waiting.delete(key);
      for (const w of waiters) w();
    };
  }

  /** A run file's index: fetched once, its first HEADER_PROBE bytes (more if its header is longer). */
  private index(file: string, valid: number, urgent: boolean, frameDropped: () => void): Promise<RunIndex> {
    const key = `index ${file}`;
    const had = this.indexes.get(file);
    if (had) return this.shared(key, had, file, urgent, frameDropped);
    const onDrop = this.track(key, frameDropped, () => {
      if (this.indexes.get(file) === p) this.indexes.delete(file);
    });
    const p: Promise<RunIndex> = (async () => {
      let bytes: Uint8Array;
      const whole = this.whole.get(file);
      if (whole) bytes = new Uint8Array(await whole);
      else {
        let res = await this.ranged(file, [0, HEADER_PROBE - 1], valid, urgent, onDrop);
        if (!res.ok) throw new Error(`run file index: HTTP ${res.status}`);
        if (res.status === 200) this.keep(file, res.body!);
        bytes = new Uint8Array(res.body!);
        const n = headerLength(bytes);
        if (n > bytes.length) {
          res = await this.ranged(file, [0, n - 1], valid, urgent, onDrop);
          if (!res.ok) throw new Error(`run file index: HTTP ${res.status}`);
          if (res.status === 200) this.keep(file, res.body!);
          bytes = new Uint8Array(res.body!);
        }
      }
      const index = parseIndex(bytes);
      this.indexed.set(file, index);
      return index;
    })();
    p.catch(() => {
      if (this.indexes.get(file) === p) this.indexes.delete(file); // a later request tries again
    });
    p.finally(() => this.waiting.delete(key)).catch(() => {});
    this.indexes.set(file, p);
    return p;
  }

  /** The whole run file, downloaded once. */
  private wholeFile(file: string, valid: number, urgent: boolean, frameDropped: () => void): Promise<ArrayBuffer> {
    const key = `whole ${file}`;
    const had = this.whole.get(file);
    if (had) return this.shared(key, had, file, urgent, frameDropped);
    const onDrop = this.track(key, frameDropped, () => {
      if (this.whole.get(file) === p) this.whole.delete(file);
    });
    const p: Promise<ArrayBuffer> = this.queue.fetch(file, valid, urgent, onDrop).then((res) => {
      if (!res.ok) throw new Error(`run file: HTTP ${res.status}`);
      return res.body!;
    });
    p.catch(() => {
      if (this.whole.get(file) === p) this.whole.delete(file);
    });
    p.finally(() => this.waiting.delete(key)).catch(() => {});
    this.remember(file, p);
    return p;
  }

  private keep(file: string, body: ArrayBuffer): ArrayBuffer {
    if (!this.whole.has(file)) this.remember(file, Promise.resolve(body));
    return body;
  }

  private remember(file: string, p: Promise<ArrayBuffer>): void {
    this.whole.set(file, p);
    while (this.whole.size > WHOLE_FILES) this.whole.delete(this.whole.keys().next().value!);
  }
}

/** For tests: forget that a browser refused byte ranges. */
export function resetRanges(): void {
  rangeFailures = 0;
  rangesRefused = false;
}
