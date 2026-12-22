import { describe, expect, it } from "vitest";
import { Memo, sizeOf } from "../src/memo";

describe("Memo", () => {
  it("makes a value once, and drops the least recently used past its entry limit", () => {
    const m = new Memo(2);
    let made = 0;
    const get = (k: string) => m.get(k, () => ++made);
    get("a"); get("b"); get("a"); get("c"); // b goes
    expect(made).toBe(3);
    get("a");
    expect(made).toBe(3);
    get("b");
    expect(made).toBe(4);
  });
  it("is limited by bytes, but keeps the newest however big", () => {
    const m = new Memo(100, 1000);
    m.get("a", () => new Float32Array(100));
    m.get("b", () => new Float32Array(100));
    expect([m.size, m.bytes]).toEqual([2, 800]);
    m.get("c", () => new Float32Array(100));
    expect([m.size, m.bytes]).toEqual([2, 800]);
    m.get("d", () => new Float32Array(5000));
    expect([m.size, m.bytes]).toEqual([1, 20000]);
  });
  it("counts contour lines by their points", () => {
    const line = (n: number) => ({ value: 1, closed: false, coords: Array.from({ length: n }, () => [0, 0]) });
    expect(sizeOf([line(1000)])).toBeGreaterThan(40_000);
    expect(sizeOf([line(1000), line(1000)]) / sizeOf([line(1000)])).toBeCloseTo(2, 1);
  });
});
