// Build web/src/assets/basemap-50m.topo.json from Natural Earth 50m vectors, and
// basemap-hawaii-10m.topo.json, Hawaii's coastline from the 10m ones: at the
// Hawaii zoom the 50m islands are a handful of straight edges.
//
// Run once (npm run basemap); the output is committed so builds need no network.
// Natural Earth is public domain: https://www.naturalearthdata.com/about/terms-of-use/
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { existsSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { topology } from "topojson-server";
import { filter, presimplify, simplify, quantile } from "topojson-simplify";
import { feature, merge, quantize } from "topojson-client";

const here = dirname(fileURLToPath(import.meta.url));
const grids = JSON.parse(await readFile(join(here, "../../config/grids.json"), "utf8"));
const { regions } = JSON.parse(await readFile(join(here, "../../config/regions.json"), "utf8"));
const out = join(here, "../src/assets/basemap-50m.topo.json");
const hawaiiOut = join(here, "../src/assets/basemap-hawaii-10m.topo.json");
const statesOut = join(here, "../src/assets/states.json");
const cacheDir = join(here, ".cache");

const BASE = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/v5.1.2/geojson";
const LAYERS = {
  coastline: "ne_50m_coastline.geojson",
  countries: "ne_50m_admin_0_boundary_lines_land.geojson",
  states: "ne_50m_admin_1_states_provinces_lines.geojson",
  lakes: "ne_50m_lakes.geojson",
};
const STATES = "ne_50m_admin_1_states_provinces.geojson";
const HAWAII_COAST = "ne_10m_coastline.geojson";

// Clip generously beyond the data domain: the conic projection's corners
// reach outside the lat/lon rectangle.
const d = grids.na025;
const BBOX = [d.lon_min - 25, d.lat_min - 15, d.lon_max + 25, d.lat_max + 15];

async function load(name) {
  await mkdir(cacheDir, { recursive: true });
  const cached = join(cacheDir, name);
  if (!existsSync(cached)) {
    const res = await fetch(`${BASE}/${name}`);
    if (!res.ok) throw new Error(`${name}: HTTP ${res.status}`);
    await writeFile(cached, Buffer.from(await res.arrayBuffer()));
  }
  return JSON.parse(await readFile(cached, "utf8"));
}

const inside = ([x, y]) => x >= BBOX[0] && x <= BBOX[2] && y >= BBOX[1] && y <= BBOX[3];

// Split a line into runs of points inside the box, keeping one point either
// side so lines still reach the box edge.
function clipLine(coords) {
  const runs = [];
  let run = null;
  coords.forEach((p, i) => {
    const keep = inside(p) || (i > 0 && inside(coords[i - 1])) || (i + 1 < coords.length && inside(coords[i + 1]));
    if (keep) {
      (run ??= []).push(p);
    } else if (run) {
      if (run.length > 1) runs.push(run);
      run = null;
    }
  });
  if (run && run.length > 1) runs.push(run);
  return runs;
}

function lines(geom) {
  switch (geom?.type) {
    case "LineString":
      return [geom.coordinates];
    case "MultiLineString":
      return geom.coordinates;
    case "Polygon":
      return geom.coordinates;
    case "MultiPolygon":
      return geom.coordinates.flat();
    default:
      return [];
  }
}

// Spherical polygon area in km^2 (outer rings only); used for a size cut.
function polygonAreaKm2(geom) {
  const rad = Math.PI / 180;
  const R = 6371;
  const polys = geom.type === "Polygon" ? [geom.coordinates] : geom.type === "MultiPolygon" ? geom.coordinates : [];
  let total = 0;
  for (const poly of polys) {
    const ring = poly[0];
    let a = 0;
    for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      const [x1, y1] = ring[j];
      const [x2, y2] = ring[i];
      a += (x2 - x1) * rad * (2 + Math.sin(y1 * rad) + Math.sin(y2 * rad));
    }
    total += Math.abs((a * R * R) / 2);
  }
  return total;
}

function toMultiLine(fc, filter = () => true) {
  const parts = [];
  for (const f of fc.features) {
    if (!filter(f)) continue;
    for (const line of lines(f.geometry)) parts.push(...clipLine(line));
  }
  return { type: "Feature", properties: {}, geometry: { type: "MultiLineString", coordinates: parts } };
}

// Region hit areas: US state polygons merged by region (config/regions.json).
// Merging through a topology drops the borders between a region's states.
async function regionAreas() {
  const fc = await load(STATES);
  const stateRegion = new Map(regions.flatMap((r) => (r.states ?? []).map((s) => [s, r.id])));
  const states = fc.features.filter((f) => f.properties.adm0_a3 === "USA" && stateRegion.has(f.properties.postal));
  const missing = [...stateRegion.keys()].filter((s) => !states.some((f) => f.properties.postal === s));
  if (missing.length) throw new Error(`no Natural Earth polygon for ${missing.join(", ")}`);
  const topo = topology({ states: { type: "FeatureCollection", features: states } }, 1e6);
  const geoms = topo.objects.states.geometries;
  const features = [];
  for (const r of regions) {
    const mine = geoms.filter((g, i) => stateRegion.get(states[i].properties.postal) === r.id);
    if (mine.length) features.push({ type: "Feature", id: r.id, properties: {}, geometry: merge(topo, mine) });
  }
  console.log(`regions: ${features.length} hit areas from ${states.length} states`);
  return { regions: { type: "FeatureCollection", features }, states: stateAreas(states, stateRegion) };
}

// State zoom targets: each state's own polygon, inside a focused region. DC
// sits inside Maryland and Virginia, and Hawaii is already a region, so
// neither is a target. Each state's bounding box and Natural Earth's label
// point go to states.json, which the site reads as config.
const NOT_TARGETS = new Set(["DC", "HI"]);

function stateAreas(states, stateRegion) {
  const targets = states.filter((f) => !NOT_TARGETS.has(f.properties.postal));
  const features = targets.map((f) => ({ type: "Feature", id: f.properties.postal, properties: {}, geometry: f.geometry }));
  const meta = targets
    .map((f) => {
      const pts = lines(f.geometry).flat();
      const lons = pts.map((p) => p[0]), lats = pts.map((p) => p[1]);
      const r4 = (v) => Math.round(v * 1e4) / 1e4;
      return {
        id: f.properties.postal,
        name: f.properties.name,
        region: stateRegion.get(f.properties.postal),
        box: [Math.min(...lons), Math.min(...lats), Math.max(...lons), Math.max(...lats)].map(r4),
        label: [r4(f.properties.longitude), r4(f.properties.latitude)],
      };
    })
    .sort((a, b) => a.name.localeCompare(b.name));
  console.log(`states: ${features.length} zoom targets`);
  return { features: { type: "FeatureCollection", features }, meta };
}

// Hawaii's region box: the 10m coastline inside it, the 50m one everywhere else.
const hawaii = regions.find((r) => r.id === "hawaii");
const inHawaii = ([x, y]) => x >= hawaii.lon[0] && x <= hawaii.lon[1] && y >= hawaii.lat[0] && y <= hawaii.lat[1];

// The islands' 10m coastline in a file of its own: one grid step of the main
// file is most of a kilometer, too coarse for this zoom. All of its points are
// kept (about 600), since even these are kilometers apart.
async function hawaiiCoast() {
  const fc = await load(HAWAII_COAST);
  const islands = fc.features.flatMap((f) => lines(f.geometry)).filter((l) => l.every(inHawaii));
  const coastline = { type: "Feature", properties: {}, geometry: { type: "MultiLineString", coordinates: islands } };
  console.log(`hawaii: ${islands.length} islands, ${islands.flat().length} points`);
  return topology({ coastline }, 1e4);
}

// Take the 50m Hawaiian coastline out. This runs after simplifying, whose
// threshold depends on every line in the file, so no other shape changes (the
// games decide which stations are on land from the state polygons).
function withoutHawaiiCoast(topo) {
  const { coastline } = topo.objects;
  const parts = feature(topo, coastline).geometry.coordinates;
  const arcs = coastline.arcs.filter((_, i) => !parts[i].every(inHawaii));
  console.log(`coastline: ${coastline.arcs.length - arcs.length} Hawaiian islands left to the 10m file`);
  return filter({ ...topo, objects: { ...topo.objects, coastline: { ...coastline, arcs } } }); // drops unused arcs
}

const objects = {};
for (const [key, file] of Object.entries(LAYERS)) {
  const fc = await load(file);
  // Lakes: only the large ones (Great Lakes, Winnipeg, Great Slave, ...).
  const filter = key === "lakes" ? (f) => polygonAreaKm2(f.geometry) > 5000 : undefined;
  objects[key] = toMultiLine(fc, filter);
  console.log(`${key}: ${objects[key].geometry.coordinates.length} line parts`);
}

const areas = await regionAreas();
objects.regions = areas.regions;
objects.statePolys = areas.states.features;

let topo = topology(objects, 1e5);
topo = presimplify(topo);
topo = simplify(topo, quantile(topo, 0.35));
topo = withoutHawaiiCoast(topo);
topo = quantize(topo, 2e4);
const json = JSON.stringify(topo);
await mkdir(dirname(out), { recursive: true });
await writeFile(out, json);
console.log(`wrote ${out} (${(json.length / 1024).toFixed(0)} KB)`);
const hawaiiJson = JSON.stringify(await hawaiiCoast());
await writeFile(hawaiiOut, hawaiiJson);
console.log(`wrote ${hawaiiOut} (${(hawaiiJson.length / 1024).toFixed(1)} KB)`);
await writeFile(statesOut, `[\n${areas.states.meta.map((m) => `  ${JSON.stringify(m)}`).join(",\n")}\n]\n`);
console.log(`wrote ${statesOut}`);
