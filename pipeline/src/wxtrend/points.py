"""The league's venue points (build plan Phase 5.5, task 1): what every run of
every product forecast at the candidate cities, kept in the private archive.

    league/points/<product>/<YYYYMMDDHH>.json             a run with every hour
    league/points/<product>/<YYYYMMDDHH>.partial.json     one with hours missing, and its later
    league/points/<product>/<YYYYMMDDHH>.partial.<n>.json versions as they fill in: .partial.2.json, ...

The cities are Station ID's (``config/games/station-cities.json``) and those in
``config/league/cities.json``: 329. A file holds, for each field in ``FIELDS``
the product has, every forecast hour's value at each city, twice:

- ``bilinear``: interpolated between the four grid points around the city, as
  the map is shaded (``sample`` in web/src/raster.ts);
- ``nearest``: the nearest grid point's own value, as the hover readout shows
  (``nearestGridPoint`` in web/src/projection.ts).

They can differ by a few degrees where the ground is steep, and a file can't be
changed later, so it keeps both and the scoring picks one.
``shared/test-vectors/points.json`` pins the two in Python and TypeScript. A
value is null where the model has none (off HRDPS's area), and ``off_grid``
lists the cities outside the product's grid.

``record_points`` runs after each public sync and reads the public bucket, so a
failed pass is made up by any later one while the run is still public. The
archive's bucket lock lets a key be written once, so ``<run>.json`` is kept for a
run with every hour of these fields. One with hours missing is written at once
under a partial key, with ``complete`` false and the hours in ``missing_hours``,
since it may leave the public bucket before the next pass; it gets a new version
only when more hours turn up, and ``<run>.json`` when they all have. So a reader
takes ``<run>.json``, and without it the partial file with the highest number.

``public_at`` is when the last of the run's files read here reached the public
bucket, from R2's own record of the upload: for a complete run, when it was
first complete on the site, whichever pass writes the points.
"""

from __future__ import annotations

import gzip
import json
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from .archive import lock_refusals, write_once
from .config import DEFAULT_CONFIG_DIR, Grid, Product
from .cycles import iso_z, parse_cycle_id
from .fields import decode_band
from .manifest import SCHEMA_VERSION, expected_hours, grid_definition
from .store import FILE_TEMPLATE, R2Store, SyncError, decode_frame, files_in, listed_in, unpack_frames

POINTS_VERSION = 1
POINTS_PREFIX = "league/points/{product}"

# Field id -> (band, decimals kept): 1/100 of the step its frames store
FIELDS = {
    "t2m": ("temp", 2),
    "d2m": ("dewpt", 2),
    "wspd10": ("speed", 2),
    "precip": ("qpf", 4),
    "snow": ("sf", 5),
}

log = logging.getLogger(__name__)


@dataclass
class PointsResult:
    written: list[str] = field(default_factory=list)  # complete runs recorded by this pass
    partial: list[str] = field(default_factory=list)  # runs with hours missing, recorded as far as they go
    already_recorded: int = 0  # complete runs recorded before
    waiting: list[str] = field(default_factory=list)  # runs with hours missing and nothing new to record
    failed: list[tuple[str, str]] = field(default_factory=list)  # (run, error)


def load_cities(config_dir: Path = DEFAULT_CONFIG_DIR) -> list[dict]:
    """The candidate cities: Station ID's, then the league's own."""
    cities = [c for name in ("games/station-cities.json", "league/cities.json")
              for c in json.loads((config_dir / name).read_text())["cities"]]
    ids = [c["id"] for c in cities]
    if len(set(ids)) != len(ids):
        raise ValueError(f"cities listed twice: {sorted({i for i in ids if ids.count(i) > 1})}")
    return cities


class Sampler:
    """Reads a grid's values at some points, as the site does (web/src/projection.ts, raster.ts)."""

    def __init__(self, grid: Grid, lats, lons):
        nx, ny = grid.nx, grid.ny
        # The site's own steps (projection.ts, whose % is fmod): a city halfway between two columns goes to
        # one or the other by the last bit
        gx = (np.fmod(np.fmod(np.asarray(lons, float) - grid.lon_min, 360) + 540, 360) - 180) / grid.resolution
        gy = (np.asarray(lats, float) - grid.lat_max) / -grid.resolution
        self.inside = (gx >= 0) & (gx <= nx - 1) & (gy >= 0) & (gy <= ny - 1)
        gx, gy = gx[self.inside], gy[self.inside]
        i = np.minimum(np.floor(gx).astype(int), nx - 2)
        j = np.minimum(np.floor(gy).astype(int), ny - 2)
        self._corner = j * nx + i  # the north-west corner of the cell around each point inside
        self._fx, self._fy = gx - i, gy - j
        self._near = np.floor(gy + 0.5).astype(int) * nx + np.floor(gx + 0.5).astype(int)
        self._nx = nx

    def bilinear(self, values: np.ndarray) -> np.ndarray:
        """At each point inside; NaN beside a missing sample, where the map is transparent."""
        v, k, nx = values.ravel(), self._corner, self._nx
        top = v[k] + (v[k + 1] - v[k]) * self._fx
        bottom = v[k + nx] + (v[k + nx + 1] - v[k + nx]) * self._fx
        return top + (bottom - top) * self._fy

    def nearest(self, values: np.ndarray) -> np.ndarray:
        return values.ravel()[self._near]


def _number(v: float, decimals: int) -> float | int | None:
    if math.isnan(v):
        return None
    r = round(float(v), decimals)
    return int(r) if r.is_integer() else r


def missing_hours(product: Product, hours: dict[str, list[int]]) -> dict[str, list[int]]:
    """The hours a run lacks of each field recorded here ({}: none), given those it has."""
    out = {}
    for spec in product.fields:
        if spec.id in FIELDS:
            gaps = sorted(set(expected_hours(product, spec.id)) - set(hours.get(spec.id, [])))
            if gaps:
                out[spec.id] = gaps
    return out


def partial_key(run_id: str, n: int) -> str:
    """Version ``n`` (from 1) of the file of a run with hours missing."""
    return f"{run_id}.partial.json" if n == 1 else f"{run_id}.partial.{n}.json"


def read_partial(points: R2Store, run_id: str) -> tuple[dict | None, int]:
    """The newest file of a run with hours missing and its version, or (None, 0)."""
    n = 0
    while points.exists(partial_key(run_id, n + 1)):
        n += 1
    return (points.read_json(partial_key(run_id, n)) if n else None), n


def build_points(product: Product, manifest: dict, run_id: str, public: R2Store, cities: list[dict],
                 pool: ThreadPoolExecutor, now: datetime) -> dict:
    """One run's file, read from the public bucket."""
    hours = listed_in(manifest).get(run_id, {})
    files = files_in(manifest)[run_id]
    ids = [spec.id for spec in product.fields if spec.id in FIELDS and spec.id in hours]
    keys = [FILE_TEMPLATE.format(run=run_id, file=files[fid]) for fid in ids]
    # The upload times first: a file replaced or deleted since then fails the read below
    uploaded = list(pool.map(public.modified, keys))
    held = list(pool.map(public.get_bytes, keys))

    sampler = Sampler(product.grid, [c["lat"] for c in cities], [c["lon"] for c in cities])
    on_grid = [c for c, inside in zip(cities, sampler.inside) if inside]
    shape = (product.grid.ny, product.grid.nx)
    fields = {}
    for fid, data in zip(ids, held):
        spec = product.field(fid)
        band_name, decimals = FIELDS[fid]
        band = next(b for b in spec.bands if b.name == band_name)
        frames = unpack_frames(data)[fid]
        by_hour = {"bilinear": [], "nearest": []}
        for f in hours[fid]:
            values = decode_band(decode_frame(spec, gzip.decompress(frames[f]), shape)[band_name], band)
            by_hour["bilinear"].append(sampler.bilinear(values))
            by_hour["nearest"].append(sampler.nearest(values))
        fields[fid] = {"label": spec.label, "band": band_name, "units": band.units, "hours": hours[fid]}
        for how, rows in by_hour.items():
            fields[fid][how] = {c["id"]: [_number(v, decimals) for v in column]
                                for c, column in zip(on_grid, np.stack(rows, axis=1))}
    gaps = missing_hours(product, hours)
    return {
        "points_version": POINTS_VERSION,
        "product": product.id,
        "model": manifest["model"],
        "grid": manifest["grid"],
        "run": run_id,
        "init": iso_z(parse_cycle_id(run_id)),
        "complete": not gaps,
        "public_at": iso_z(max(uploaded)),
        "recorded_at": iso_z(now),
        "missing_hours": gaps,
        "not_output": [fid for fid in FIELDS if fid not in {spec.id for spec in product.fields}],
        "cities": {c["id"]: [c["lat"], c["lon"]] for c in on_grid},
        "off_grid": [c["id"] for c, inside in zip(cities, sampler.inside) if not inside],
        "fields": fields,
    }


def _check_manifest(product: Product, manifest: dict) -> None:
    """Refuse to decode frames by a config other than the one they were made under: a wrong file would stay."""
    if manifest["grid"] != grid_definition(product.grid):
        raise SyncError(f"the public {product.id} manifest's grid isn't the config's; no points recorded")
    for spec in product.fields:
        if spec.id in FIELDS and spec.id in manifest["fields"]:
            if manifest["fields"][spec.id]["bands"] != [b.manifest() for b in spec.bands]:
                raise SyncError(f"the public {product.id} manifest encodes {spec.id} differently from the config; "
                                "no points recorded")


def record_points(product: Product, public: R2Store, archive: R2Store, cities: list[dict],
                  now: datetime | None = None, workers: int = 8) -> PointsResult:
    """Write the points of every public run not recorded yet, or with hours it lacked when it was, oldest first.
    ``archive`` is the product's store in the archive bucket. A run that fails is
    reported in the result and doesn't stop the others."""
    if public.bucket == archive.bucket:
        raise SyncError("the archive bucket must not be the public bucket")
    manifest = public.read_manifest()
    if manifest is None:
        raise SyncError(f"the public bucket has no {product.id} manifest to read points from")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise SyncError(f"the public {product.id} manifest is schema {manifest.get('schema_version')}, "
                        f"not {SCHEMA_VERSION}; no points recorded")
    _check_manifest(product, manifest)
    now = now or datetime.now(timezone.utc)
    points = R2Store(archive.client, archive.bucket, POINTS_PREFIX.format(product=product.id))
    result = PointsResult()
    listed = listed_in(manifest)

    with ThreadPoolExecutor(workers) as pool:
        for run_id in sorted(listed):
            key = f"{run_id}.json"
            try:
                if points.exists(key):
                    result.already_recorded += 1
                    continue
                gaps = missing_hours(product, listed[run_id])
                if not any(fid in FIELDS for fid in listed[run_id]):
                    log.warning("%s %s has none of the fields recorded here", product.id, run_id)
                    result.waiting.append(run_id)
                    continue
                if gaps:
                    prior, version = read_partial(points, run_id)
                    if prior and prior["missing_hours"] == gaps:
                        result.waiting.append(run_id)
                        continue
                    key = partial_key(run_id, version + 1)
                doc = build_points(product, manifest, run_id, public, cities, pool, now)
                payload = (json.dumps(doc, separators=(",", ":")) + "\n").encode()
                with lock_refusals(product.id):
                    write_once(lambda: points.put_json(key, payload), lambda: points.get_bytes(key) == payload)
            except Exception as e:  # noqa: BLE001 - reported; the other runs still get recorded
                log.error("%s %s: points not recorded: %s: %s", product.id, run_id, type(e).__name__, e)
                result.failed.append((run_id, f"{type(e).__name__}: {e}"))
                continue
            (result.partial if gaps else result.written).append(run_id)
            log.log(logging.WARNING if gaps else logging.INFO, "recorded %s's points at %d cities (%d kB)%s", run_id,
                    len(doc["cities"]), len(payload) // 1000, f", missing hours {gaps}" if gaps else "")
    log.info("points: %d runs recorded, %d with hours missing, %d already there, %d waiting for hours, %d failed",
             len(result.written), len(result.partial), result.already_recorded, len(result.waiting), len(result.failed))
    return result
