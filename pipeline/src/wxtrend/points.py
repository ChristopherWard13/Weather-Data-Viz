"""The league's venue points (build plan Phase 5.5, task 1): what every run of
every product forecast at the candidate cities, kept in the private archive.

    league/points/<product>/<YYYYMMDDHH>.json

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
archive's bucket lock lets a key be written once, so a run is written when every
hour of these fields is there. One still missing hours is written in the last
pass before it leaves the public bucket, with ``complete`` false and the hours
in ``missing_hours``.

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
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from .archive import lock_refusals, write_once
from .config import DEFAULT_CONFIG_DIR, Grid, Product
from .cycles import cycle_id, floor_cycle, iso_z, parse_cycle_id
from .fields import decode_band
from .manifest import SCHEMA_VERSION, expected_hours, grid_definition
from .store import FILE_TEMPLATE, R2Store, SyncError, decode_frame, files_in, listed_in, unpack_frames
from .update import target_cycles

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
    written: list[str] = field(default_factory=list)  # runs recorded by this pass
    incomplete: list[str] = field(default_factory=list)  # those of them with hours missing
    already_recorded: int = 0
    waiting: list[str] = field(default_factory=list)  # runs left for a later pass: hours still missing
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
        gx = ((np.asarray(lons, float) - grid.lon_min + 180) % 360 - 180) / grid.resolution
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


def oldest_kept_next(product: Product, latest: str, now: datetime) -> str:
    """The oldest run the next pass can keep: an older one is public for the last time.

    That pass's latest is normally the cycle after this one's, but it can be any up to
    now when the source has been stuck and catches up."""
    step = timedelta(hours=product.cycle_interval_hours)
    upcoming = max(parse_cycle_id(latest) + step, floor_cycle(now, product.cycle_interval_hours))
    return cycle_id(target_cycles(product, upcoming)[-1])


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
    """Write the points of every public run that's ready and not recorded yet, oldest first.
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
    keep_from = oldest_kept_next(product, manifest["latest"], now)

    with ThreadPoolExecutor(workers) as pool:
        for run_id in sorted(listed):
            key = f"{run_id}.json"
            try:
                if points.exists(key):
                    result.already_recorded += 1
                    continue
                gaps = missing_hours(product, listed[run_id])
                if gaps and run_id >= keep_from:
                    result.waiting.append(run_id)
                    continue
                if not any(fid in FIELDS for fid in listed[run_id]):
                    log.warning("%s %s leaves the public bucket with none of the fields recorded here", product.id, run_id)
                    continue
                doc = build_points(product, manifest, run_id, public, cities, pool, now)
                payload = (json.dumps(doc, separators=(",", ":")) + "\n").encode()
                with lock_refusals(product.id):
                    write_once(lambda: points.put_json(key, payload), lambda: points.get_bytes(key) == payload)
            except Exception as e:  # noqa: BLE001 - reported; the other runs still get recorded
                log.error("%s %s: points not recorded: %s: %s", product.id, run_id, type(e).__name__, e)
                result.failed.append((run_id, f"{type(e).__name__}: {e}"))
                continue
            result.written.append(run_id)
            if gaps:
                result.incomplete.append(run_id)
            log.log(logging.WARNING if gaps else logging.INFO, "recorded %s's points at %d cities (%d kB)%s", run_id,
                    len(doc["cities"]), len(payload) // 1000, f", missing hours {gaps}" if gaps else "")
    log.info("points: %d runs recorded, %d already there, %d waiting for hours, %d failed", len(result.written),
             result.already_recorded, len(result.waiting), len(result.failed))
    return result
