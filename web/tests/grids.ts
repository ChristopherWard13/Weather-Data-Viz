// Display grids and made-up fields for tests: a sea-level pressure field with
// real-looking lows, highs, terrain noise and 0.1 hPa steps, on any grid.
import gridsJson from "../../config/grids.json";
import type { Grid } from "../src/types";

export function displayGrid(id: keyof typeof gridsJson): Grid {
  const g = gridsJson[id], r = g.resolution_deg;
  return {
    id, nx: Math.round((g.lon_max - g.lon_min) / r) + 1, ny: Math.round((g.lat_max - g.lat_min) / r) + 1,
    lon0: g.lon_min, lat0: g.lat_max, dlon: r, dlat: -r, row_order: "north_to_south", col_order: "west_to_east",
    lat_min: g.lat_min, lat_max: g.lat_max, lon_min: g.lon_min, lon_max: g.lon_max,
  };
}

export function fieldOn(grid: Grid, fn: (lat: number, lon: number) => number): Float32Array {
  const out = new Float32Array(grid.nx * grid.ny);
  for (let j = 0; j < grid.ny; j++) for (let i = 0; i < grid.nx; i++) out[j * grid.nx + i] = fn(grid.lat0 + j * grid.dlat, grid.lon0 + i * grid.dlon);
  return out;
}

const bump = (lat: number, lon: number, clat: number, clon: number, size: number) =>
  Math.exp(-(((lon - clon) * Math.cos((clat * Math.PI) / 180)) ** 2 + (lat - clat) ** 2) / (2 * size * size));

/** Where the made-up field's strong centers are. */
export const CENTERS = [
  { kind: "L", lat: 42, lon: -95 }, { kind: "H", lat: 36, lon: -79 }, { kind: "L", lat: 46, lon: -70 }, { kind: "H", lat: 44, lon: -114 },
] as const;

/** Sea-level pressure (hPa) in stored 0.1 hPa steps. */
export const pressure = (lat: number, lon: number): number => {
  const terrain = lon < -103 && lon > -120 ? 0.9 * Math.sin(lon * 7.3 + Math.sin(lat * 5)) * Math.cos(lat * 6.1) : 0;
  const wave = 2 * Math.sin(lon / 7) * Math.cos(lat / 5);
  return Math.round(10 * (1014 + wave + terrain - 26 * bump(lat, lon, 42, -95, 3) + 14 * bump(lat, lon, 36, -79, 4)
    - 15 * bump(lat, lon, 46, -70, 2.2) + 13 * bump(lat, lon, 44, -114, 3.5) - 34 * bump(lat, lon, 55, -150, 5) + 9 * bump(lat, lon, 58, -110, 4))) / 10;
};

/** Curved edges like HRRR's on `conus005`: all four corners empty. */
export const insideModel = (lat: number, lon: number): boolean => {
  const x = (lon + 97.5) * Math.cos((lat * Math.PI) / 180), y = lat - 38.5 + 0.0045 * x * x;
  return Math.abs(x) < 24 && y > -15 && y < 13.8;
};
