"""The league's venue points, against two in-memory buckets (tests/fake_s3.py)."""

import dataclasses
import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from wxtrend.archive import ARCHIVE_ENV
from wxtrend.cli import main
from wxtrend.config import Grid, load_config
from wxtrend.points import FIELDS, Sampler, load_cities, missing_hours, partial_key, read_partial, record_points
from wxtrend.store import R2Store, SyncError

from .conftest import VECTORS, load_vectors
from .helpers import FakeFetch, physical
from .test_archive import buckets, stores
from .test_r2 import HOURS, LATER, NOW, ci_pass, remote_manifest

CITIES = [
    {"id": "EGLL", "lat": 51.478, "lon": -0.461},  # off every grid, and first: the others' values mustn't shift onto it
    {"id": "KBHM", "lat": 33.566, "lon": -86.745},
    {"id": "PHNL", "lat": 21.324, "lon": -157.939},
]
THEN = datetime(2026, 10, 9, 5, 40, tzinfo=timezone.utc)


@pytest.fixture
def product(product):
    """GFS as the fake passes fetch it: F000 and F006 only."""
    return dataclasses.replace(product, fhr_max=6, model_max=6)


class Slopes(FakeFetch):
    """Every field rises 1 a row and 0.01 a column in stored steps, plus the hour; the wind has a hole."""

    def __call__(self, product, init, fhr, field_ids, work_dir):
        out = super().__call__(product, init, fhr, field_ids, work_dir)
        j, i = np.mgrid[0:product.grid.ny, 0:product.grid.nx]
        for fid in ("t2m", "precip"):
            if fid in out:
                band = next(iter(out[fid]))
                step = product.field(fid).bands[0].scale
                out[fid][band] = (j % 100 + i % 7 + fhr) * step
        return out


def points_doc(archive, run_id, product_id="gfs"):
    return json.loads(archive.objects[f"league/points/{product_id}/{run_id}.json"]["Body"])


def recorded(archive, run_id):
    """The names of a run's files."""
    return sorted(k.rsplit("/", 1)[1] for k in archive.keys(f"league/points/gfs/{run_id}"))


# ------------------------------------------------------------------ the values


def fixture_grid(g):
    return Grid("demo", g["lat_min"], g["lat_max"], g["lon_min"], g["lon_max"], g["dlon"])


@pytest.mark.parametrize("case", load_vectors("points.json"), ids=lambda c: c["meaning"])
def test_values_at_a_point_match_the_site(case):
    fixture = json.loads((VECTORS / "points.json").read_text())
    grid = fixture_grid(fixture["grid"])
    values = np.array([np.nan if v is None else v for v in fixture["values"]], float).reshape(grid.ny, grid.nx)
    s = Sampler(grid, [case["lat"]], [case["lon"]])
    for how in ("bilinear", "nearest"):
        got = [None if np.isnan(v) else v for v in getattr(s, how)(values)] if s.inside[0] else [None]
        assert got == [case[how]], how


def test_a_city_halfway_between_columns_takes_the_sites_grid_point():
    fixture = json.loads((VECTORS / "points.json").read_text())["halfway"]
    grid = load_config().product("hrrr").grid
    assert (grid.nx, grid.ny, grid.lon_min, grid.lat_max) == tuple(fixture["grid"][k] for k in ("nx", "ny", "lon0", "lat0"))
    index = np.arange(grid.nx * grid.ny).reshape(grid.ny, grid.nx)
    for c in fixture["cases"]:
        assert Sampler(grid, [c["lat"]], [c["lon"]]).nearest(index) == [c["j"] * grid.nx + c["i"]], c["id"]


def test_the_candidate_cities():
    cities = load_cities()
    assert len(cities) == 329 and cities[-1]["id"] == "PHNL"  # a city taken out loses its history: do it on purpose
    products = load_config().products
    at = {pid: Sampler(p.grid, [c["lat"] for c in cities], [c["lon"] for c in cities]).inside for pid, p in products.items()}
    assert all(at[pid].all() for pid, p in products.items() if p.grid.id == "na025")
    for pid in ("hrrr", "rrfs-conus", "hrdps"):
        assert at[pid][:-1].all() and not at[pid][-1]
    assert at["rrfs-hi"].tolist() == [False] * 328 + [True]


def test_every_product_has_a_field_to_record():
    for p in load_config().products.values():
        assert {"t2m", "wspd10", "precip"} <= {f.id for f in p.fields} & set(FIELDS)
        for f in p.fields:
            if f.id in FIELDS:
                band, decimals = FIELDS[f.id]
                step = next(b.scale for b in f.bands if b.name == band)
                assert step / 10**-decimals == pytest.approx(100)
    # A field renamed in the catalog must be renamed in FIELDS, or it would read as one the model doesn't output
    without = {pid: set(FIELDS) - {f.id for f in p.fields} for pid, p in load_config().products.items()}
    assert {pid: ids for pid, ids in without.items() if ids} == dict.fromkeys(("aigfs", "aigefs", "hgefs"), {"d2m", "snow"})


# ------------------------------------------------------------------ the files


def test_a_first_pass_records_every_complete_run(tmp_path, product):
    public, archive, client = buckets()
    public.clock = NOW + timedelta(minutes=20)
    ci_pass(product, tmp_path, public, NOW, "run1", fetch=Slopes())
    result = record_points(product, *stores(client, product), CITIES, now=THEN)
    runs = sorted(r["id"] for r in remote_manifest(public, product)["runs"])
    assert result.written == runs and len(runs) == 9 and not (result.partial or result.failed or result.waiting)
    assert archive.keys() == {f"league/points/gfs/{r}.json" for r in runs}
    assert not [k for k in public.puts() if "league" in k]

    doc = points_doc(archive, "2026100900")
    assert (doc["product"], doc["run"], doc["init"]) == ("gfs", "2026100900", "2026-10-09T00:00:00Z")
    assert (doc["complete"], doc["missing_hours"], doc["not_output"]) == (True, {}, [])
    assert doc["public_at"] == "2026-10-09T05:30:00Z"  # the upload, not this pass
    assert doc["recorded_at"] == "2026-10-09T05:40:00Z"
    assert doc["cities"] == {"KBHM": [33.566, -86.745], "PHNL": [21.324, -157.939]} and doc["off_grid"] == ["EGLL"]
    assert list(doc["fields"]) == list(FIELDS)
    assert doc["fields"]["t2m"]["hours"] == [0, 6] and doc["fields"]["precip"]["hours"] == [6]
    assert {k: doc["fields"]["precip"][k] for k in ("band", "units")} == {"band": "qpf", "units": "in"}

    # KBHM on the 0.25° grid: column 333.02, row 145.736; there the frame is j % 100 + i % 7 + the hour
    t = doc["fields"]["t2m"]
    assert t["bilinear"]["KBHM"] == [pytest.approx(v, abs=0.006) for v in (45.736 + 4.02, 45.736 + 4.02 + 6)]
    assert t["nearest"]["KBHM"] == [46 + 4, 46 + 4 + 6]
    assert doc["fields"]["precip"]["bilinear"]["KBHM"] == [pytest.approx(0.55756, abs=6e-5)]
    assert doc["fields"]["precip"]["nearest"]["KBHM"] == [0.56]


def test_a_second_pass_writes_nothing_and_a_new_run_is_added(tmp_path, product):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    record_points(product, *stores(client, product), CITIES, now=THEN)
    ops = len(archive.ops)
    again = record_points(product, *stores(client, product), CITIES, now=THEN)
    assert (again.written, again.already_recorded) == ([], 9) and len(archive.ops) == ops

    public.clock = LATER
    ci_pass(product, tmp_path, public, LATER, "run2")
    later = record_points(product, *stores(client, product), CITIES, now=LATER)
    assert later.written == ["2026100906"] and points_doc(archive, "2026100906")["public_at"] == "2026-10-09T11:10:00Z"
    assert len(archive.keys("league/points/gfs/")) == 10  # the run that left the public bucket stays


def test_public_at_is_the_last_files_upload(tmp_path, product):
    """Only the snow comes late, so only its file is uploaded again."""
    public, archive, client = buckets()

    class NoSnow(FakeFetch):
        def __call__(self, product, init, fhr, field_ids, work_dir):
            if fhr == 6 and "snow" in field_ids and init == NOW.replace(hour=0, minute=0):
                raise RuntimeError("no snow yet")
            return super().__call__(product, init, fhr, field_ids, work_dir)

    early = dataclasses.replace(product, fields=tuple(f for f in product.fields if f.id != "snow"))
    public.clock = NOW
    ci_pass(early, tmp_path, public, NOW, "run1")
    public.clock = NOW + timedelta(minutes=30)
    ci_pass(product, tmp_path, public, NOW, "run2", fetch=NoSnow())  # snow for every run but the latest
    public.clock = NOW + timedelta(minutes=60)
    ci_pass(product, tmp_path, public, NOW, "run3")
    record_points(product, *stores(client, product), CITIES, now=LATER)
    assert points_doc(archive, "2026100818")["public_at"] == "2026-10-09T05:40:00Z"
    assert points_doc(archive, "2026100900")["public_at"] == "2026-10-09T06:10:00Z"


def test_a_run_missing_hours_leaves_its_key_free_for_when_it_fills_in(tmp_path, product):
    """Whichever run it is: the oldest may be public for the last time, the latest is likely to be filled in."""
    public, archive, client = buckets()
    short = {("2026100700", 6), ("2026100900", 6)}
    public.clock = NOW
    ci_pass(product, tmp_path, public, NOW, "run1", fetch=FakeFetch(fail=short))
    first = record_points(product, *stores(client, product), CITIES, now=NOW)
    assert first.partial == ["2026100700", "2026100900"] and len(first.written) == 7 and not first.waiting
    assert recorded(archive, "2026100700") == ["2026100700.partial.json"]
    doc = points_doc(archive, "2026100700.partial")
    assert (doc["run"], doc["complete"], doc["missing_hours"]) == ("2026100700", False, {fid: [6] for fid in FIELDS})
    assert doc["fields"]["t2m"]["hours"] == [0] and "precip" not in doc["fields"]

    ops = len(archive.ops)
    again = record_points(product, *stores(client, product), CITIES, now=NOW)  # no more hours: nothing to add
    assert again.waiting == ["2026100700", "2026100900"] and not again.partial and len(archive.ops) == ops

    public.clock = NOW + timedelta(minutes=30)
    ci_pass(product, tmp_path, public, NOW, "run2")
    # The step fails that time; the next pass still knows when the run was complete
    archive.fail_puts = {"league/"}
    failed = record_points(product, *stores(client, product), CITIES, now=NOW)
    assert [r for r, _ in failed.failed] == ["2026100700", "2026100900"] and not failed.written
    archive.fail_puts = set()
    assert record_points(product, *stores(client, product), CITIES, now=LATER).written == ["2026100700", "2026100900"]
    for run_id in ("2026100700", "2026100900"):
        doc = points_doc(archive, run_id)
        assert (doc["complete"], doc["missing_hours"], doc["public_at"]) == (True, {}, "2026-10-09T05:40:00Z")
        assert recorded(archive, run_id) == [f"{run_id}.json", f"{run_id}.partial.json"]


def test_a_run_that_fills_in_part_way_gets_a_new_version(tmp_path, product):
    public, archive, client = buckets()
    longer = dataclasses.replace(product, fhr_max=12, model_max=12)  # the passes fetch F000 and F006 only
    ci_pass(product, tmp_path, public, NOW, "run1", fetch=FakeFetch(fail={("2026100900", 6)}))
    record_points(longer, *stores(client, longer), CITIES, now=NOW)
    ci_pass(product, tmp_path, public, NOW, "run2")
    assert record_points(longer, *stores(client, longer), CITIES, now=NOW).partial == ["2026100900"]
    assert recorded(archive, "2026100900") == ["2026100900.partial.2.json", "2026100900.partial.json"]
    points = R2Store(client, "archive", "league/points/gfs")
    doc, version = read_partial(points, "2026100900")
    assert version == 2 and doc["missing_hours"] == {fid: [12] for fid in FIELDS} and doc["fields"]["t2m"]["hours"] == [0, 6]
    assert read_partial(points, "2026100912") == (None, 0)
    assert [partial_key("r", n) for n in (1, 2, 3)] == ["r.partial.json", "r.partial.2.json", "r.partial.3.json"]


def test_a_run_missing_hours_that_leaves_before_the_next_pass_is_kept(tmp_path, product):
    """No job for two cycles, then the 12Z run: the sync drops 10-07 00Z, 06Z and more before the points step looks."""
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1", fetch=FakeFetch(gone={("2026100706", 6)}))
    record_points(product, *stores(client, product), CITIES, now=THEN)
    much_later = NOW + timedelta(hours=12)
    ci_pass(product, tmp_path, public, much_later, "run2", fetch=FakeFetch(gone={("2026100706", 6)}))
    assert "2026100706" not in [r["id"] for r in remote_manifest(public, product)["runs"]]
    record_points(product, *stores(client, product), CITIES, now=much_later)
    assert recorded(archive, "2026100706") == ["2026100706.partial.json"]


def test_hours_missing_from_other_fields_dont_hold_a_run_back(product):
    hours = {f.id: [0, 6] if f.min_fhr == 0 else [6] for f in product.fields}
    assert missing_hours(product, {**hours, "vort500": [0]}) == {}
    assert missing_hours(product, {**hours, "t2m": [0], "snow": []}) == {"t2m": [6], "snow": [6]}


def test_a_model_without_a_field_and_a_missing_area(tmp_path):
    """AIGFS has no dew point or snow; a sample a regional model doesn't have is null."""
    public, archive, client = buckets()
    aigfs = dataclasses.replace(load_config().product("aigfs"), fhr_max=6, model_max=6)
    ci_pass(aigfs, tmp_path, public, NOW, "run1")
    record_points(aigfs, *stores(client, aigfs), CITIES, now=THEN)
    doc = points_doc(archive, "2026100900", "aigfs")
    assert doc["not_output"] == ["d2m", "snow"] and list(doc["fields"]) == ["t2m", "wspd10", "precip"] and doc["complete"]


def test_values_off_a_regional_models_area_are_null(tmp_path):
    public, archive, client = buckets()
    small = Grid("small", 33.0, 34.0, -87.5, -86.0, 0.25)
    hrdps = dataclasses.replace(load_config().product("hrdps"), grid=small, fhr_step=6, fhr_max=6, model_max=6, lags=(6,))

    class Hole(FakeFetch):
        def __call__(self, product, init, fhr, field_ids, work_dir):
            out = {fid: physical(product, fid, 50.0) for fid in field_ids}
            out["t2m"]["temp"][:, 3:] = np.nan  # from 86.75° W east
            return out

    ci_pass(hrdps, tmp_path, public, NOW, "run1", fetch=Hole())
    record_points(hrdps, *stores(client, hrdps), CITIES, now=THEN)
    doc = points_doc(archive, "2026100900", "hrdps")
    t2m, wind = doc["fields"]["t2m"], doc["fields"]["wspd10"]
    assert t2m["bilinear"] == t2m["nearest"] == {"KBHM": [None, None]} and wind["bilinear"] == {"KBHM": [50, 50]}
    assert "PHNL" in doc["off_grid"] and doc["complete"]  # off the model's area isn't a missing hour


def test_one_bad_run_doesnt_stop_the_others(tmp_path, product):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    name = next(r for r in remote_manifest(public, product)["runs"] if r["id"] == "2026100700")["files"]["t2m"]
    del public.objects[f"gfs/runs/2026100700/{name}"]
    result = record_points(product, *stores(client, product), CITIES, now=THEN)
    assert [r for r, _ in result.failed] == ["2026100700"] and len(result.written) == 8


def test_a_write_whose_answer_was_lost_counts(tmp_path, product):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    archive.lost_answers = {"league/"}
    assert len(record_points(product, *stores(client, product), CITIES, now=THEN).written) == 9


def test_refuses_frames_made_under_another_config(tmp_path, product):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    key = "gfs/manifest.json"
    m = json.loads(public.objects[key]["Body"])
    m["fields"]["t2m"]["bands"][0]["offset"] = -100
    public.objects[key]["Body"] = json.dumps(m).encode()
    with pytest.raises(SyncError, match="encodes t2m differently"):
        record_points(product, *stores(client, product), CITIES, now=THEN)
    for change, why in (({"grid": {**m["grid"], "lon0": -171}}, "grid isn't the config's"),
                        ({"schema_version": 3}, "is schema 3, not")):
        public.objects[key]["Body"] = json.dumps({**m, **change}).encode()
        with pytest.raises(SyncError, match=why):
            record_points(product, *stores(client, product), CITIES, now=THEN)
    with pytest.raises(SyncError, match="must not be the public bucket"):
        record_points(product, R2Store(public, "public", "gfs"), R2Store(public, "public", "gfs"), CITIES)
    assert archive.ops == []


def test_the_command(tmp_path, monkeypatch, product):
    public, archive, client = buckets()
    full = load_config().product("gfs")
    ci_pass(full, tmp_path, public, NOW, "run1")  # F000 and F006 of 65 hours: no run is complete
    for name in ARCHIVE_ENV:
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr("wxtrend.archive.stores_from_env", lambda pid: stores(client, full))
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert main(["points", "--product", "gfs"]) == 0
    assert len(archive.keys("league/points/gfs/")) == 9 and "with hours missing: 2026100700" in summary.read_text()
    assert len(points_doc(archive, "2026100900.partial")["cities"]) == 329

    archive.objects.clear()
    archive.fail_puts = {"league/"}
    assert main(["points", "--product", "gfs"]) == 1
    assert "failed: 2026100700" in summary.read_text()
