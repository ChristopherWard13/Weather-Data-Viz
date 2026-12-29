"""The archive's backfill, against two in-memory buckets (tests/fake_s3.py), the archive under a bucket lock."""

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from wxtrend.archive import archive_product
from wxtrend.backfill import run_backfill, summary, whole_run
from wxtrend.cli import main
from wxtrend.cycles import cycle_id, parse_cycle_id
from wxtrend.store import R2Store, SyncError, unpack_frames
from wxtrend.update import run_update
from wxtrend.store import FrameStore, sync_to_r2

from .helpers import FakeFetch, always, no_sleep
from .test_archive import buckets, run_json, stores

LATEST = datetime(2026, 10, 9, 0, tzinfo=timezone.utc)  # the public bucket's: its window goes back to 2026100700
FIRST, LAST = "2026100600", "2026100618"
RUNS = ["2026100600", "2026100606", "2026100612", "2026100618"]
THEN = datetime(2026, 10, 9, 5, 30, tzinfo=timezone.utc)


@pytest.fixture
def product(product):
    """GFS to F012, archived in full."""
    return dataclasses.replace(product, archive="full", fhr_max=12, model_max=12)


@pytest.fixture
def world(tmp_path, product):
    """The buckets as a product job left them: the public window, archived."""
    public, archive, client = buckets()
    store, remote = FrameStore(tmp_path / "job"), R2Store(client, "public", product.id)
    run_update(product, store, now=LATEST, latest=LATEST, exists=always, fetch=FakeFetch(), sleep=no_sleep, published={})
    sync_to_r2(store, remote)
    archive_product(product, *stores(client, product), now=THEN)
    public.ops.clear()
    archive.ops.clear()
    return public, archive, client


def backfill(product, client, first=FIRST, last=LAST, fetch=None, exists=always, **kw):
    return run_backfill(product, *stores(client, product), parse_cycle_id(first), parse_cycle_id(last),
                        exists=exists, fetch=fetch or FakeFetch(), sleep=no_sleep, now=lambda: THEN, **kw)


def test_every_run_is_archived_as_a_product_job_would(tmp_path, product, world):
    public, archive, client = world
    result = backfill(product, client)
    assert result.archived == RUNS and not (result.failed or result.gone or result.incomplete or result.not_reached)
    assert not public.ops  # the public bucket is only read

    # The same run archived by a product job, from a public bucket that has it
    public2, archive2, client2 = buckets()
    store, init = FrameStore(tmp_path / "then"), parse_cycle_id(RUNS[0])
    run_update(product, store, now=init, latest=init, exists=always, fetch=FakeFetch(), sleep=no_sleep, published={})
    sync_to_r2(store, R2Store(client2, "public", product.id))
    archive_product(product, *stores(client2, product), now=THEN)
    prefix = f"{product.id}/runs/{RUNS[0]}/"
    ours = {k: v for k, v in archive.objects.items() if k.startswith(prefix)}
    theirs = {k: v for k, v in archive2.objects.items() if k.startswith(prefix)}
    assert len(ours) == len(product.fields) + 1
    assert {k: v["Body"] for k, v in ours.items()} == {k: v["Body"] for k, v in theirs.items()}
    assert {k: (v["ContentType"], v["CacheControl"]) for k, v in ours.items()} == \
        {k: (v["ContentType"], v["CacheControl"]) for k, v in theirs.items()}


def test_a_second_pass_fetches_and_writes_nothing(product, world):
    _, archive, client = world
    backfill(product, client)
    archive.ops.clear()
    fetch = FakeFetch()
    result = backfill(product, client, fetch=fetch)
    assert result.already_archived == RUNS and not result.archived
    assert not fetch.calls and not archive.ops


def test_oldest_first_and_stops_when_the_time_is_up(product, world):
    _, _, client = world
    ticks = iter(range(0, 10_000, 40 * 60))  # every look at the clock is 40 minutes on
    result = backfill(product, client, max_minutes=100, clock=lambda: next(ticks))
    assert result.archived and result.archived + result.not_reached == RUNS and result.not_reached
    assert backfill(product, client).archived == result.not_reached  # started again, it carries on


def test_a_failed_hour_leaves_the_run_for_another_pass(product, world):
    _, archive, client = world
    result = backfill(product, client, fetch=FakeFetch(fail={(RUNS[1], 6)}))
    assert result.archived == [RUNS[0], *RUNS[2:]] and [r for r, _ in result.failed] == [RUNS[1]]
    assert not [k for k in archive.objects if f"/{RUNS[1]}/" in k]
    assert backfill(product, client).archived == [RUNS[1]]


def test_hours_the_source_has_dropped_are_left_out_and_the_run_kept(product, world):
    _, archive, client = world
    fetch = lambda: FakeFetch(gone={(RUNS[0], 0)})  # noqa: E731
    result = backfill(product, client, fetch=fetch())
    assert result.archived == RUNS and result.incomplete == [RUNS[0]]
    doc = run_json(archive, product, RUNS[0])
    assert doc["run"]["hours"]["t2m"] == [6, 12]
    held = unpack_frames(archive.objects[f"{product.id}/runs/{RUNS[0]}/{doc['run']['files']['t2m']}"]["Body"])
    assert sorted(held["t2m"]) == [6, 12]
    archive.ops.clear()
    again = backfill(product, client, fetch=fetch())  # nothing more to add, so nothing written
    assert again.already_archived == RUNS and not archive.ops
    assert backfill(product, client).archived == [RUNS[0]]  # the hour turns up: a second version
    assert run_json(archive, product, RUNS[0])["run"]["hours"]["t2m"] == [0, 6, 12]


def test_never_swaps_archived_hours_for_fewer(product, world):
    _, archive, client = world
    backfill(product, client, last=FIRST, fetch=FakeFetch(gone={(RUNS[0], 0)}))
    archive.ops.clear()
    result = backfill(product, client, last=FIRST, fetch=FakeFetch(gone={(RUNS[0], 12)}))
    assert "no longer has" in result.failed[0][1] and not archive.ops


def test_runs_the_source_has_dropped(product, world):
    _, _, client = world
    kept = lambda *gone: lambda url: not any(f"gfs.{r[:8]}/{r[8:]}/" in url for r in gone)  # noqa: E731
    result = backfill(product, client, exists=kept(*RUNS[:2]))
    assert result.gone == RUNS[:2] and result.archived == RUNS[2:] and not result.failed


def test_a_run_missing_between_others_is_a_failure(product, world):
    _, _, client = world
    result = backfill(product, client, exists=lambda url: "gfs.20261006/06/" not in url)
    assert result.archived == [RUNS[0], *RUNS[2:]]
    assert result.failed == [(RUNS[1], f"RuntimeError: it isn't at the source, though {RUNS[0]} is")]


def test_a_dry_run_writes_nothing(product, world):
    public, archive, client = world
    before = set(archive.objects)
    result = backfill(product, client, dry_run=True)
    assert result.archived == RUNS and not archive.ops and not public.ops and set(archive.objects) == before
    assert summary(product, result, True) == "**gfs** backfill (dry run): would archive: 4 (2026100600 to 2026100618)"


@pytest.mark.parametrize("first,last,why", [
    (FIRST, "2026100700", "still in the public bucket"),
    (LAST, FIRST, "is after the last"),
    ("2026100603", LAST, "isn't one of gfs's cycles"),
])
def test_refuses_dates_that_cant_be_right(product, world, first, last, why):
    _, archive, client = world
    with pytest.raises(SyncError, match=why):
        backfill(product, client, first, last)
    assert not archive.ops


def test_refuses_a_product_whose_source_keeps_its_runs(product, world):
    with pytest.raises(SyncError, match="isn't archived in full"):
        backfill(dataclasses.replace(product, archive="f000"), world[2])


def test_a_whole_run(product):
    assert whole_run(product)["t2m"] == [0, 6, 12] and whole_run(product)["precip"] == [6, 12]


def test_the_command(tmp_path, monkeypatch, product, world):
    _, archive, client = world
    said = {}

    def fake(p, public, arch, first, last, **kw):
        said.update(product=p.id, first=cycle_id(first), last=cycle_id(last), **kw)
        return run_backfill(product, *stores(client, product), first, last, exists=always, fetch=FakeFetch(),
                            sleep=no_sleep, dry_run=kw["dry_run"], max_minutes=kw["max_minutes"])

    monkeypatch.setattr("wxtrend.archive.stores_from_env", lambda pid: (None, None))
    monkeypatch.setattr("wxtrend.backfill.run_backfill", fake)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    args = ["backfill", "--product", "hrdps", "--from", FIRST, "--to", LAST]
    assert main([*args, "--dry-run"]) == 0 and not archive.ops
    assert said["product"] == "hrdps" and said["dry_run"] and said["executor"] == "process"
    assert main([*args, "--max-minutes", "0"]) == 1  # not finished, so the job shows as failed
    assert main(args) == 0 and archive.ops
    assert "archived: 4 (2026100600 to 2026100618)" in (tmp_path / "summary.md").read_text()
