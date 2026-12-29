/**
 * The value at a point, as the pipeline records it for the league
 * (pipeline/src/wxtrend/points.py): the same vectors run through the site's own
 * shading and hover code, so what was scored is what the map showed.
 */
import type { GeoProjection } from "d3-geo";
import { describe, expect, it } from "vitest";
import { buildLookup, nearestGridPoint } from "../src/projection";
import { sample } from "../src/raster";
import type { Grid } from "../src/types";
import { loadFixture } from "./vectors";

interface Case { lon: number; lat: number; bilinear: number | null; nearest: number | null; meaning: string }
interface Halfway { grid: Grid; cases: { id: string; lon: number; lat: number; i: number; j: number }[] }
const { grid, values, cases, halfway } =
  loadFixture<{ grid: Grid; values: (number | null)[]; cases: Case[]; halfway: Halfway }>("points.json");
const field = Float32Array.from(values, (v) => v ?? NaN);
const orNull = (v: number) => (Number.isNaN(v) ? null : v);

describe("a frame's value at a point", () => {
  it.each(cases)("$lon, $lat: $meaning", ({ lon, lat, bilinear, nearest }) => {
    // One pixel, centered on the point
    const lookup = buildLookup({ invert: () => [lon, lat] } as unknown as GeoProjection, grid, 1, 1);
    const inside = lookup.index[0] >= 0; // MapView.sampleAt checks this before reading the nearest point
    const p = inside ? nearestGridPoint(grid, lon, lat) : null;
    expect(inside ? orNull(sample(field, lookup, 0, grid.nx)) : null).toEqual(bilinear);
    expect(p && orNull(field[p.j * grid.nx + p.i])).toEqual(nearest);
  });
});

describe("the nearest grid point of a city halfway between two columns", () => {
  it.each(halfway.cases)("$id", ({ lon, lat, i, j }) => {
    expect(nearestGridPoint(halfway.grid, lon, lat)).toMatchObject({ i, j });
  });
});
