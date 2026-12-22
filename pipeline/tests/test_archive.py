"""The private archive, against two in-memory buckets (tests/fake_s3.py): the
public bucket the product jobs sync, and the archive one client also reaches."""

import dataclasses
import json
from datetime import datetime, timezone

import pytest
from botocore.exceptions import ClientError

from wxtrend.archive import (
    ARCHIVE_ENV, SHARED_KEYS, archive_product, mode_label, read_run, run_key, stores_from_env, wanted,
)
from wxtrend.cli import main
from wxtrend.config import load_config
from wxtrend.store import FRAME_CACHE_CONTROL, R2Store, SyncError, unpack_frames

from .fake_s3 import FakeS3
from .helpers import FakeFetch
from .test_r2 import LATER, NOW, ci_pass, frames_per_run, remote_manifest

THEN = datetime(2026, 10, 9, 5, 30, tzinfo=timezone.utc)


# Fields that start at F006 (6-h amounts)
ACCUMULATED = {"precip", "snow"}

def buckets():
    """(public, archive, the stores archive_product takes). The archive is under a bucket
    lock, as in R2 (decision 26): a key written twice or a delete is refused."""
    public, archive = FakeS3("public"), FakeS3("archive")
    archive.locked = True
    client = public.link(archive)
    return public, archive, client


def stores(client, product):
    return R2Store(client, "public", product.id), R2Store(client, "archive", product.id)


def run_json(archive, product, run_id):
    """The run's newest manifest in the archive."""
    doc, _ = read_run(R2Store(archive, archive.bucket, product.id), run_id)
    assert doc is not None
    return doc


@pytest.fixture
def full(product):
    return dataclasses.replace(product, archive="full")


def test_wanted():
    listed = {"2026100900": {"t2m": [0, 6], "precip": [6]}, "2026100818": {"precip": [6, 12]}}
    assert wanted(listed, "full") == listed
    assert wanted(listed, "f000") == {"2026100900": {"t2m": [0]}}  # precip starts at F006


def test_wanted_from_a_field_list():
    listed = {"2026100900": {"t2m": [0, 6], "precip": [6]}, "2026100818": {"precip": [6, 12]}}
    assert wanted(listed, ("t2m", "wspd250")) == {"2026100900": {"t2m": [0, 6]}}


def test_f000_keeps_the_analysis_hour_of_every_run_in_one_file(tmp_path, product):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    result = archive_product(product, *stores(client, product), now=THEN)

    assert product.archive == "f000"
    m = remote_manifest(public, product)
    with_f000 = [f.id for f in product.fields if f.id not in ACCUMULATED]  # no precip or snow at F000
    assert result.frames == 9 * len(with_f000) and len(result.written) == 9  # one file a run
    runs = {r["id"]: r for r in m["runs"]}
    for run_id, run in runs.items():
        doc = run_json(archive, product, run_id)
        names = set(doc["run"]["files"].values())
        assert len(names) == 1 and next(iter(names)).startswith("f000.")
        key = f"gfs/runs/{run_id}/{next(iter(names))}"
        assert archive.objects[key]["CacheControl"] == FRAME_CACHE_CONTROL
        held = unpack_frames(archive.objects[key]["Body"])
        assert list(held) == with_f000 and all(list(h) == [0] for h in held.values())
        # Each F000 frame is the public run file's, byte for byte
        public_t2m = unpack_frames(public.objects[f"gfs/runs/{run_id}/{run['files']['t2m']}"]["Body"])["t2m"][0]
        assert held["t2m"][0] == public_t2m
    assert archive.keys("gfs/runs/") == (
        {f"gfs/{k}" for k in result.written} | {f"gfs/runs/{r}/run.json" for r in runs})

    doc = run_json(archive, product, "2026100900")
    assert {k: doc[k] for k in SHARED_KEYS} == {k: m[k] for k in SHARED_KEYS}
    assert doc["run"]["hours"] == {fid: [0] for fid in with_f000}
    assert (doc["run"]["id"], doc["run"]["init"]) == ("2026100900", "2026-10-09T00:00:00Z")
    assert doc["fields"] == {fid: m["fields"][fid] for fid in with_f000}
    assert (doc["archive"], doc["archived_at"]) == ("f000", "2026-10-09T05:30:00Z")
    assert result.runs_written == sorted(runs)  # oldest first
    assert not public.puts()[-1].endswith("run.json")  # nothing written to the public bucket
    # Read by byte range: each field's header, then its F000
    assert all(r is not None for k, r in public.gets if k.endswith(".bin"))


def test_a_second_pass_copies_and_writes_nothing(tmp_path, product):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    first = archive_product(product, *stores(client, product))
    ops = len(archive.ops)
    again = archive_product(product, *stores(client, product))
    assert (again.written, again.runs_written) == ([], [])
    assert again.already_archived == first.frames and len(archive.ops) == ops


def test_full_keeps_every_run_file_and_nothing_is_deleted(tmp_path, full):
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1")
    first = archive_product(full, *stores(client, full))
    assert len(first.written) == 9 * len(full.fields) and first.frames == 9 * frames_per_run(full)
    assert set(archive.copies()) == {f"gfs/{k}" for k in first.written}  # server-side copies, as they are

    ci_pass(full, tmp_path, public, LATER, "run2")  # a new run; the oldest leaves the public bucket
    second = archive_product(full, *stores(client, full))
    assert {k.split("/")[1] for k in second.written} == {"2026100906"} and len(second.written) == len(full.fields)
    gone = run_json(archive, full, "2026100700")
    key = f"gfs/runs/2026100700/{gone['run']['files']['precip']}"
    assert key not in public.objects and key in archive.objects
    assert gone["run"]["hours"]["precip"] == [6]
    assert [op for op, _ in archive.ops if op == "delete"] == []


def test_a_run_that_fills_in_later_is_topped_up(tmp_path, full):
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1", fetch=FakeFetch(fail={("2026100900", 6)}))
    archive_product(full, *stores(client, full))
    before = run_json(archive, full, "2026100900")
    assert before["run"]["hours"]["t2m"] == [0] and "precip" not in before["run"]["hours"]

    ci_pass(full, tmp_path, public, NOW, "run2")  # F006 fills in: new run files
    later = archive_product(full, *stores(client, full))
    assert later.runs_written == ["2026100900"] and later.frames == len(full.fields)  # every field's F006
    assert "gfs/runs/2026100900/run.2.json" in archive.objects  # a new version: run.json is written once
    after = run_json(archive, full, "2026100900")
    newest = remote_manifest(public, full)["runs"][0]
    assert after["run"]["hours"] == newest["hours"] and after["run"]["files"] == newest["files"]
    # The earlier files stay too: nothing in the archive is deleted
    assert all(f"gfs/runs/2026100900/{n}" in archive.objects for n in before["run"]["files"].values())


def test_a_run_archived_in_the_schema_3_layout_is_kept_until_it_gains_hours(tmp_path, full):
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1")
    m = remote_manifest(public, full)
    legacy = {k: m[k] for k in ("schema_version", "product", "model", "grid", "compression", "layout", "filter")}
    for r in m["runs"]:
        legacy_doc = legacy | {"schema_version": 3, "path_template": "runs/{run}/{field}/f{fhr:03d}.bin.gz",
                               "archive": "full", "archived_at": "2026-10-13T00:00:00Z",
                               "run": {"id": r["id"], "init": r["init"], "hours": r["hours"]}, "fields": m["fields"]}
        if r["id"] == "2026100900":
            legacy_doc["run"]["hours"] = {**r["hours"], "t2m": [0]}  # its F006 not archived yet
        archive.objects[f"gfs/runs/{r['id']}/run.json"] = {
            "Body": json.dumps(legacy_doc).encode(), "ContentType": "application/json", "CacheControl": "x"}
    result = archive_product(full, *stores(client, full))
    assert result.runs_written == ["2026100900"]  # the others hold every hour already
    doc = run_json(archive, full, "2026100900")
    assert doc["schema_version"] == 4 and doc["run"]["files"] == m["runs"][0]["files"]  # written again whole
    assert len(result.written) == len(full.fields)


def test_a_failed_copy_leaves_run_json_alone_and_the_next_pass_recovers(tmp_path, full):
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1")
    archive.fail_puts.add("gfs/runs/2026100818/t2m.")
    with pytest.raises(ClientError):
        archive_product(full, *stores(client, full))
    assert "gfs/runs/2026100800/run.json" in archive.objects  # older runs finished
    assert "gfs/runs/2026100818/run.json" not in archive.objects
    assert "gfs/runs/2026100900/run.json" not in archive.objects  # stopped at the failure

    archive.fail_puts.clear()
    archive_product(full, *stores(client, full))
    for r in remote_manifest(public, full)["runs"]:
        assert run_json(archive, full, r["id"])["run"]["hours"] == r["hours"]


def test_refuses_an_encoding_change_under_the_same_field_id(tmp_path, full):
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1")
    src, dst = stores(client, full)
    archive_product(full, src, dst)
    doc = run_json(archive, full, "2026100900")
    doc["run"]["hours"]["t2m"] = [0]  # F006 still to copy
    doc["fields"]["t2m"]["bands"][0]["scale"] = 0.5
    dst.put_json("runs/2026100900/run.2.json", json.dumps(doc).encode())
    with pytest.raises(SyncError, match="needs a new field id"):
        archive_product(full, src, dst)


def test_an_encoding_change_is_refused_for_every_field_a_rewrite_covers(tmp_path, product):
    # F000 mode writes every field's F000 again when one field's arrives late: t2m's
    # encoding changed under the same id must be caught, though only mslp was missing
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    src, dst = stores(client, product)
    archive_product(product, src, dst)
    doc = run_json(archive, product, "2026100900")
    for k in ("hours", "files"):
        del doc["run"][k]["mslp"]
    del doc["fields"]["mslp"]
    dst.put_json("runs/2026100900/run.2.json", json.dumps(doc).encode())
    m = remote_manifest(public, product)
    m["fields"]["t2m"]["bands"][0]["scale"] = 0.5
    src.put_json("manifest.json", json.dumps(m).encode())
    with pytest.raises(SyncError, match="2026100900 t2m: archived with another encoding"):
        archive_product(product, src, dst)


def test_a_schema_3_run_written_again_keeps_a_field_the_public_bucket_dropped(tmp_path, full):
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1")
    m = remote_manifest(public, full)
    r = m["runs"][0]
    legacy_doc = {k: m[k] for k in ("product", "model", "grid", "compression", "layout", "filter")} | {
        "schema_version": 3, "path_template": "runs/{run}/{field}/f{fhr:03d}.bin.gz", "archive": "full",
        "archived_at": "2026-10-13T00:00:00Z",
        "run": {"id": r["id"], "init": r["init"], "hours": {**r["hours"], "t2m": [0], "cape": [0, 6]}},
        "fields": {**m["fields"], "cape": m["fields"]["gust"]},  # a field since dropped from the config
    }
    archive.objects[f"gfs/runs/{r['id']}/run.json"] = {
        "Body": json.dumps(legacy_doc).encode(), "ContentType": "application/json", "CacheControl": "x"}
    result = archive_product(full, *stores(client, full))
    assert r["id"] in result.runs_written
    doc = run_json(archive, full, r["id"])
    assert doc["run"]["hours"]["cape"] == [0, 6] and "cape" not in doc["run"]["files"]
    assert doc["run"]["schema_3_fields"] == ["cape"] and doc["path_template"] == "runs/{run}/{field}/f{fhr:03d}.bin.gz"
    assert doc["fields"]["cape"] == m["fields"]["gust"]
    assert doc["run"]["files"] == r["files"] and all(doc["run"]["hours"][f] == h for f, h in r["hours"].items())


def test_a_public_bucket_not_yet_converted_is_left_for_the_next_pass(tmp_path, product):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    m = remote_manifest(public, product)
    public.objects["gfs/manifest.json"]["Body"] = json.dumps({**m, "schema_version": 3}).encode()
    result = archive_product(product, *stores(client, product))
    assert result.written == [] and archive.ops == []


UPPER = ("wspd250", "hgt500", "precip")  # some of a model's fields, as RRFS's list is


@pytest.fixture
def some(product):
    return dataclasses.replace(product, archive=UPPER)


def writes(archive):
    return [k for op, k in archive.ops if op in ("put", "copy")]


def test_a_field_list_keeps_every_frame_of_those_fields_and_nothing_else(tmp_path, some):
    public, archive, client = buckets()
    ci_pass(some, tmp_path, public, NOW, "run1")
    first = archive_product(some, *stores(client, some))
    newest = remote_manifest(public, some)["runs"][0]
    doc = run_json(archive, some, "2026100900")
    assert doc["archive"] == list(UPPER) and list(doc["fields"]) == [f for f in newest["files"] if f in UPPER]
    assert doc["run"]["hours"] == {"wspd250": [0, 6], "hgt500": [0, 6], "precip": [6]}
    assert doc["run"]["files"] == {f: newest["files"][f] for f in UPPER}
    # Copied server side as they are, and no unlisted field anywhere in the bucket
    for name in doc["run"]["files"].values():
        key = f"gfs/runs/2026100900/{name}"
        assert archive.objects[key]["Body"] == public.objects[key]["Body"]
    assert len(archive.copies()) == len(first.written) == 9 * 3 and first.frames == 9 * 5
    assert {k.rsplit("/", 1)[1].split(".")[0] for k in archive.objects} == {*UPPER, "run"}

    before = list(archive.ops)
    again = archive_product(some, *stores(client, some))
    assert archive.ops == before  # a second pass writes nothing
    assert (again.written, again.runs_written, again.already_archived) == ([], [], 9 * 5)


@pytest.mark.parametrize("product_id", ["rrfs-conus", "rrfs-hi"])
def test_rrfs_keeps_its_nomads_fields_and_nothing_else(tmp_path, product_id):
    """The products as configured: AWS keeps RRFS's surface file, so only the upper air is archived."""
    rrfs = load_config().product(product_id)
    public, archive, client = buckets()
    ci_pass(rrfs, tmp_path, public, NOW, "run1")
    result = archive_product(rrfs, *stores(client, rrfs))
    upper = ("wspd250", "wdir250", "hgt500", "vort500", "t850")
    runs = remote_manifest(public, rrfs)["runs"]
    assert result.runs_written and sorted(result.runs_written) == sorted(r["id"] for r in runs)
    for run in runs:
        doc = run_json(archive, rrfs, run["id"])
        assert doc["archive"] == list(upper) and doc["run"]["hours"] == {f: [0, 6] for f in upper}
        assert doc["run"]["files"] == {f: run["files"][f] for f in upper}
        assert set(run["files"]) > set(upper)  # the public bucket has the surface too
    assert {k.split("/")[0] for k in archive.objects} == {product_id}
    assert {k.rsplit("/", 1)[1].split(".")[0] for k in archive.objects} == {*upper, "run"}
    ops = list(archive.ops)
    archive_product(rrfs, *stores(client, rrfs))
    assert archive.ops == ops
    assert mode_label(rrfs.archive) == "fields wspd250, wdir250, hgt500, vort500, t850"


def test_a_field_list_run_gains_hours_and_a_field_that_was_missing(tmp_path, some):
    public, archive, client = buckets()
    without = dataclasses.replace(some, fields=tuple(f for f in some.fields if f.id != "hgt500"))
    # F006 failed, and one listed field isn't in the public bucket at all
    ci_pass(without, tmp_path, public, NOW, "run1", fetch=FakeFetch(fail={("2026100900", 6)}))
    archive_product(some, *stores(client, some))
    before = run_json(archive, some, "2026100900")
    assert before["run"]["hours"] == {"wspd250": [0]} and before["archive"] == list(UPPER)
    assert run_json(archive, some, "2026100818")["run"]["hours"] == {"wspd250": [0, 6], "precip": [6]}

    ci_pass(some, tmp_path, public, NOW, "run2")  # both fill in
    archive_product(some, *stores(client, some))
    after = run_json(archive, some, "2026100900")
    newest = remote_manifest(public, some)["runs"][0]
    assert after["run"]["hours"] == {f: newest["hours"][f] for f in ("wspd250", "precip", "hgt500")}
    assert after["run"]["files"] == {f: newest["files"][f] for f in UPPER}
    assert "gfs/runs/2026100900/run.2.json" in archive.objects
    # 2026100818 only gained the field, so its other files weren't touched
    assert sum(k.startswith("gfs/runs/2026100818/wspd250.") for k in writes(archive)) == 1
    # Under the lock: each key once, nothing deleted, and the superseded file is still there
    assert len(writes(archive)) == len(set(writes(archive))) and "delete" not in {op for op, _ in archive.ops}
    assert f"gfs/runs/2026100900/{before['run']['files']['wspd250']}" in archive.objects


def test_a_field_list_skips_a_run_with_none_of_its_fields(tmp_path, some):
    public, archive, client = buckets()
    ci_pass(dataclasses.replace(some, fields=tuple(f for f in some.fields if f.id == "t2m")), tmp_path, public, NOW, "run1")
    result = archive_product(some, *stores(client, some))
    assert result.runs_written == [] and archive.ops == []


def test_a_refused_copy_of_a_field_list_run_fails_without_a_run_json(tmp_path, some, monkeypatch):
    public, archive, client = buckets()
    ci_pass(some, tmp_path, public, NOW, "run1")
    refuse = archive._refuse_if_locked

    def lock(key, op):  # the lock refuses the copy, and the file isn't there: not a retry of a write that landed
        if key.startswith("gfs/runs/2026100900/hgt500."):
            raise ClientError({"Error": {"Code": "ObjectLockedByBucketPolicy", "Message": "protected"}}, op)
        refuse(key, op)

    monkeypatch.setattr(archive, "_refuse_if_locked", lock)
    with pytest.raises(SyncError, match="bucket lock refused a write .*ObjectLockedByBucketPolicy.*archiving gfs"):
        archive_product(some, *stores(client, some))
    assert "gfs/runs/2026100900/run.json" not in archive.objects
    assert "gfs/runs/2026100818/run.json" in archive.objects  # the runs before it were done


@pytest.mark.parametrize("lost", ["gfs/runs/2026100900/hgt500.", "gfs/runs/2026100900/run.json"])
def test_a_field_list_write_that_landed_unanswered_is_taken_as_done(tmp_path, some, lost):
    public, archive, client = buckets()
    ci_pass(some, tmp_path, public, NOW, "run1")
    archive.lost_answers.add(lost)
    result = archive_product(some, *stores(client, some))
    assert "2026100900" in result.runs_written
    assert writes(archive).count("gfs/runs/2026100900/run.json") == 1
    files = run_json(archive, some, "2026100900")["run"]["files"]
    assert set(files) == set(UPPER) and all(f"gfs/runs/2026100900/{n}" in archive.objects for n in files.values())
    assert archive_product(some, *stores(client, some)).written == []


def test_changing_to_a_field_list_keeps_what_the_archive_already_holds(tmp_path, product, some):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    archive_product(product, *stores(client, product))  # f000
    f000 = run_json(archive, product, "2026100900")["run"]["files"]["t2m"]
    archive_product(some, *stores(client, some))
    doc = run_json(archive, some, "2026100900")
    assert doc["run"]["hours"]["hgt500"] == [0, 6] and doc["run"]["hours"]["t2m"] == [0]
    assert doc["run"]["files"]["t2m"] == f000 != doc["run"]["files"]["hgt500"]
    assert len(writes(archive)) == len(set(writes(archive)))


def test_refuses_without_a_manifest_or_with_one_bucket(product):
    public, _, client = buckets()
    with pytest.raises(SyncError, match="no gfs manifest"):
        archive_product(product, *stores(client, product))
    with pytest.raises(SyncError, match="must not be the public bucket"):
        archive_product(product, R2Store(client, "public", "gfs"), R2Store(client, "public", "gfs"))


def test_stores_from_env_need_every_variable(monkeypatch):
    monkeypatch.setenv("R2_ACCOUNT_ID", "x")
    with pytest.raises(SyncError, match="ARCHIVE_ACCESS_KEY_ID, ARCHIVE_SECRET_ACCESS_KEY, R2_BUCKET, ARCHIVE_BUCKET"):
        stores_from_env("gfs")
    for name in ARCHIVE_ENV:
        monkeypatch.setenv(name, "x")
    with pytest.raises(AssertionError, match="fake_s3"):  # conftest blocks real clients
        stores_from_env("gfs")


def test_cli_archive(tmp_path, product, monkeypatch):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    monkeypatch.setattr("wxtrend.archive.stores_from_env", lambda pid: stores(client, product))
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert main(["--data-dir", str(tmp_path / "data"), "archive"]) == 0
    assert "gfs/runs/2026100900/run.json" in archive.objects
    assert "**gfs** → archive (f000): 9 run files written (99 new frames), 0 frames already there" in summary.read_text()


def test_run_versions():
    assert run_key("2026100900", 1) == "runs/2026100900/run.json"
    assert run_key("2026100900", 3) == "runs/2026100900/run.3.json"
    archive = FakeS3("archive")
    store = R2Store(archive, "archive", "gfs")
    assert read_run(store, "2026100900") == (None, 0)
    for n in (1, 2, 3):
        store.put_json(run_key("2026100900", n), json.dumps({"n": n}).encode())
    assert read_run(store, "2026100900") == ({"n": 3}, 3)


def test_under_a_bucket_lock_every_pass_writes_only_new_keys(tmp_path, full):
    # Decision 26: a whole-bucket lock refuses overwrites, so the archive must never need one
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1", fetch=FakeFetch(fail={("2026100900", 6)}))
    archive_product(full, *stores(client, full))
    ci_pass(full, tmp_path, public, NOW, "run2")  # 2026100900's F006 fills in
    archive_product(full, *stores(client, full))
    ci_pass(full, tmp_path, public, LATER, "run3")  # a new run
    archive_product(full, *stores(client, full))
    writes = [k for op, k in archive.ops if op in ("put", "copy")]
    assert len(writes) == len(set(writes))  # each key once (the fake would have refused a second)
    newest = {r["id"]: r for r in remote_manifest(public, full)["runs"]}
    assert run_json(archive, full, "2026100900")["run"]["hours"] == newest["2026100900"]["hours"]
    assert "gfs/runs/2026100906/run.json" in archive.objects


def test_under_a_bucket_lock_an_f000_run_that_gains_a_field_gets_a_new_version(tmp_path, product):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    archive_product(product, *stores(client, product))
    # As if mslp's F000 had come later: the archive's run.json doesn't have it yet
    doc = run_json(archive, product, "2026100900")
    for k in ("hours", "files"):
        del doc["run"][k]["mslp"]
    del doc["fields"]["mslp"]
    archive.objects["gfs/runs/2026100900/run.json"]["Body"] = json.dumps(doc).encode()
    result = archive_product(product, *stores(client, product))
    assert result.runs_written == ["2026100900"]
    assert result.written == []  # every field's F000 again: the same bytes, so the same file, already there
    assert run_json(archive, product, "2026100900")["run"]["hours"]["mslp"] == [0]
    assert "gfs/runs/2026100900/run.2.json" in archive.objects


def test_a_retry_skips_the_run_files_a_failed_pass_already_wrote(tmp_path, full):
    # The files land, then run.json's write fails: the next pass finds the files there
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1")
    archive.fail_puts.add("gfs/runs/2026100900/run.json")
    with pytest.raises(ClientError):
        archive_product(full, *stores(client, full))
    copied = {k for k in archive.copies() if k.startswith("gfs/runs/2026100900/")}
    assert len(copied) == len(full.fields)

    archive.fail_puts.clear()
    again = archive_product(full, *stores(client, full))
    assert again.runs_written == ["2026100900"] and again.written == []  # nothing copied twice
    assert run_json(archive, full, "2026100900")["run"]["files"] == remote_manifest(public, full)["runs"][0]["files"]


def test_a_schema_3_run_written_again_under_a_bucket_lock(tmp_path, full):
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1")
    m = remote_manifest(public, full)
    r = m["runs"][0]
    legacy_doc = {k: m[k] for k in ("product", "model", "grid", "compression", "layout", "filter")} | {
        "schema_version": 3, "path_template": "runs/{run}/{field}/f{fhr:03d}.bin.gz", "archive": "full",
        "archived_at": "2026-10-13T00:00:00Z",
        "run": {"id": r["id"], "init": r["init"], "hours": {**r["hours"], "t2m": [0]}}, "fields": m["fields"]}
    archive.objects[f"gfs/runs/{r['id']}/run.json"] = {
        "Body": json.dumps(legacy_doc).encode(), "ContentType": "application/json", "CacheControl": "x"}
    archive_product(full, *stores(client, full))
    assert json.loads(archive.objects[f"gfs/runs/{r['id']}/run.json"]["Body"]) == legacy_doc  # kept as it was
    assert run_json(archive, full, r["id"])["run"]["files"] == r["files"]  # run.2.json


def test_a_lock_refusal_says_what_it_means(tmp_path, full, monkeypatch):
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1")
    archive_product(full, *stores(client, full))
    archive.objects.pop("gfs/runs/2026100900/run.json")  # as if another job were part way through
    monkeypatch.setattr(R2Store, "exists", lambda self, rel: rel.endswith("run.json"))
    with pytest.raises(SyncError, match="bucket lock refused a write .*ObjectLockedByBucketPolicy.*archiving gfs"):
        archive_product(full, *stores(client, full))


def test_cli_storage_reports_both_buckets_and_fails_over_budget(tmp_path, product, monkeypatch):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    archive_product(product, *stores(client, product))
    public.objects["games/spot/latest.json"] = {"Body": b"{}", "ContentType": "x", "CacheControl": "x"}
    monkeypatch.setattr("wxtrend.cli.r2_client", lambda key_id, secret: client)
    for name in ARCHIVE_ENV:
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("R2_BUCKET", "public")
    monkeypatch.setenv("ARCHIVE_BUCKET", "archive")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    public_bytes = sum(len(o["Body"]) for o in public.objects.values())

    config = tmp_path / "config"
    config.mkdir()

    def run(public_gb, archive_gb):
        summary.write_text("")
        site = {"pipeline": {"storage_budget_gb": {"public": public_gb, "archive": archive_gb}}}
        (config / "site.json").write_text(json.dumps(site))
        return main(["--config", str(config), "storage"])

    assert run(8, 150) == 0
    text = summary.read_text()
    assert f"| **public** (`public`) | all | {len(public.objects):,} |" in text
    assert "| | `games/` | 1 |" in text and "| | `gfs/` |" in text
    assert "| **archive** (`archive`) | all |" in text and "over budget" not in text
    assert run(public_bytes / 2e9, 150) == 1
    assert "| **public** (`public`) |" in summary.read_text() and "**over budget**" in summary.read_text()
    assert [op for op, _ in archive.ops if op == "delete"] == []


@pytest.mark.parametrize("lost", ["gfs/runs/2026100900/run.json", "gfs/runs/2026100900/t2m."])
def test_a_retried_write_that_had_landed_is_taken_as_done(tmp_path, full, lost):
    # boto3 retries a write whose answer was lost; under the lock the retry is refused
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1")
    archive.lost_answers.add(lost)
    archive_product(full, *stores(client, full))
    newest = remote_manifest(public, full)["runs"][0]
    assert run_json(archive, full, "2026100900")["run"]["files"] == newest["files"]


def test_a_retried_f000_write_that_had_landed_is_taken_as_done(tmp_path, product):
    public, archive, client = buckets()
    ci_pass(product, tmp_path, public, NOW, "run1")
    archive.lost_answers.add("gfs/runs/2026100900/f000.")
    result = archive_product(product, *stores(client, product))
    assert "2026100900" in result.runs_written and run_json(archive, product, "2026100900")["run"]["hours"]["t2m"] == [0]


def test_a_refused_run_json_with_other_bytes_is_still_an_error(tmp_path, full, monkeypatch):
    public, archive, client = buckets()
    ci_pass(full, tmp_path, public, NOW, "run1")
    archive_product(full, *stores(client, full), now=NOW)
    # As if the version probe had missed run.json: its write is refused, and what's there differs
    monkeypatch.setattr(R2Store, "exists", lambda self, rel: not rel.endswith(".json") and rel in {
        k.removeprefix("gfs/") for k in archive.objects})
    with pytest.raises(SyncError, match="bucket lock refused a write"):
        archive_product(full, *stores(client, full), now=THEN)  # another archived_at: other bytes


def test_read_run_reads_only_the_newest_version():
    # Under the lock a bad version can't be fixed, only followed by a newer one
    archive = FakeS3("archive")
    store = R2Store(archive, "archive", "gfs")
    store.put_json(run_key("2026100900", 1), b"not json")
    store.put_json(run_key("2026100900", 2), json.dumps({"n": 2}).encode())
    assert read_run(store, "2026100900") == ({"n": 2}, 2)


def test_exists_raises_when_the_token_cant_read():
    archive = FakeS3("archive")
    archive.denied = True
    with pytest.raises(ClientError, match="403"):
        R2Store(archive, "archive", "gfs").exists("runs/2026100900/run.json")
