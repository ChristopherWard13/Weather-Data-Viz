"""Put into the private archive the runs a source still has but the archive never
saw: those older than the public bucket's window (build plan Phase 5.5, task 3).

Written for HRDPS, whose archive starts at 2026-12-27 00Z while the MSC Datamart
keeps about 30 days. It's for products archived in full, the ones whose source
won't serve a run again.

Each run is fetched whole into a temporary local store, then goes through
``archive.archive_product`` as if that store were the public bucket, so the keys,
the run.json and its versions are the ones the product jobs write. Nothing is
written to the public bucket. Runs go oldest first, since the source drops those
first. A run the archive already holds is skipped, so a pass that stopped part-way
is finished by starting it again with the same dates.

A backfilled run's ``archived_at`` is when the backfill ran, days after the run, not
soon after it was posted as for the others: nothing here knows when it was posted.
"""

from __future__ import annotations

import json
import logging
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Literal

from .archive import archive_product, read_run
from .config import Product
from .cycles import ExistsFn, cycle_id, floor_cycle
from .manifest import build_manifest, expected_hours, read_manifest, write_manifest
from .store import FrameStore, Listing, R2Store, SyncError, frame_keys, listed_in
from .update import FetchFn, Job, UpdateResult, fetch_frames, pack_runs

log = logging.getLogger(__name__)


@dataclass
class BackfillResult:
    archived: list[str] = field(default_factory=list)  # runs written (or, in a dry run, that would be)
    incomplete: list[str] = field(default_factory=list)  # those of them with hours the source no longer has
    already_archived: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)  # runs no longer at the source
    failed: list[tuple[str, str]] = field(default_factory=list)  # (run, why): nothing written, so start again
    not_reached: list[str] = field(default_factory=list)  # runs left when the time was up


class _Disk(FrameStore):
    """A local store holding one run, standing in for the public bucket ``archive_product`` reads."""

    bucket = "(local disk)"

    def read_manifest(self) -> dict | None:
        return read_manifest(self)

    def get_bytes(self, rel: str) -> bytes:
        return (self.root / rel).read_bytes()


class _FromDisk(R2Store):
    """The archive, taking its run files from this machine rather than from another bucket."""

    def copy_from(self, source: _Disk, rel: str) -> None:
        self.put_file(rel, source.get_bytes(rel))


def whole_run(product: Product) -> dict[str, list[int]]:
    return {f.id: expected_hours(product, f.id) for f in product.fields}


def cycles_between(product: Product, first: datetime, last: datetime) -> list[datetime]:
    """The product's cycles from ``first`` to ``last``, both included, oldest first."""
    for t in (first, last):
        if t != floor_cycle(t, product.cycle_interval_hours):
            raise SyncError(f"{cycle_id(t)} isn't one of {product.id}'s cycles (every {product.cycle_interval_hours} h)")
    if first > last:
        raise SyncError(f"the first run, {cycle_id(first)}, is after the last, {cycle_id(last)}")
    step = timedelta(hours=product.cycle_interval_hours)
    return [first + i * step for i in range((last - first) // step + 1)]


def run_backfill(
    product: Product,
    public: R2Store,
    archive: R2Store,
    first: datetime,
    last: datetime,
    *,
    exists: ExistsFn,
    fetch: FetchFn,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    executor: Literal["thread", "process"] = "thread",
    max_minutes: float | None = None,
    dry_run: bool = False,
    work_dir: Path | None = None,
) -> BackfillResult:
    """Archive the product's runs from ``first`` to ``last``. No run is started after
    ``max_minutes``. A dry run fetches and packs each run but writes nothing."""
    if product.archive != "full":
        raise SyncError(f"{product.id} isn't archived in full, so its source keeps its runs; nothing to backfill")
    if archive.bucket == public.bucket:
        raise SyncError("the archive bucket must not be the public bucket")
    targets = cycles_between(product, first, last)
    on_site = sorted(listed_in(public.read_manifest()))
    if on_site and cycle_id(last) >= on_site[0]:
        # Its product jobs archive these, and two jobs writing one run would collide on its run.json
        raise SyncError(f"{on_site[0]} and later runs are still in the public bucket: the {product.id} job archives them")

    result = BackfillResult()
    destination = _FromDisk(archive.client, archive.bucket, product.id)
    want = whole_run(product)
    found = None  # the newest run seen at the source
    started = clock()
    for i, init in enumerate(targets):
        run_id = cycle_id(init)
        if max_minutes is not None and clock() - started > max_minutes * 60:
            result.not_reached = [cycle_id(t) for t in targets[i:]]
            log.warning("%.0f minutes are up: %d runs left, from %s", max_minutes, len(result.not_reached), run_id)
            break
        try:
            prior, _ = read_run(archive, run_id)
            have = listed_in({"runs": [prior["run"]]}) if prior else {}
            if not frame_keys({run_id: want}) - frame_keys(have):
                result.already_archived.append(run_id)
                continue
            if not exists(product.model.index_url_for(init, product.fetch_hours[0])):
                if found:
                    # The source drops its oldest runs first, so this is a listing that failed, or a run it never had
                    raise RuntimeError(f"it isn't at the source, though {found} is")
                log.warning("%s isn't at the source", run_id)
                result.gone.append(run_id)
                continue
            found = run_id
            with tempfile.TemporaryDirectory(prefix="wxtrend-backfill-", dir=work_dir) as tmp:
                store = _Disk(tmp)
                got = _fetch_run(product, store, init, fetch, sleep, executor, now())
                lost = frame_keys(have) - frame_keys(got)
                if lost:
                    raise SyncError(f"the archive already holds {len(lost)} frames of it that the source no longer has")
                if frame_keys(got) == frame_keys(have):
                    log.warning("%s: the source has nothing the archive lacks", run_id)
                    result.already_archived.append(run_id)
                    continue
                if not dry_run:
                    archive_product(product, store, destination, now=now())
        except Exception as e:  # noqa: BLE001 - reported; the other runs may not be there tomorrow
            log.error("%s: not archived: %s: %s", run_id, type(e).__name__, e)
            result.failed.append((run_id, f"{type(e).__name__}: {e}"))
            continue
        result.archived.append(run_id)
        short = frame_keys({run_id: want}) - frame_keys(got)
        if short:
            log.warning("%s: %d of its %d frames are no longer at the source", run_id, len(short),
                        len(frame_keys({run_id: want})))
            result.incomplete.append(run_id)
        log.info("%s%s (%d/%d, %.0f min)", "dry run: would archive " if dry_run else "archived ", run_id, i + 1,
                 len(targets), (clock() - started) / 60)
    return result


def _fetch_run(product: Product, store: FrameStore, init: datetime, fetch: FetchFn, sleep, executor,
               now: datetime) -> Listing:
    """Fetch one whole run into ``store``, with its manifest. Returns the frames it has."""
    run_id = cycle_id(init)
    fetched = UpdateResult(latest=run_id, targets=[run_id])
    jobs = [Job(init, run_id, f, tuple(s.id for s in product.fields_for_hour(f))) for f in product.fetch_hours]
    fetch_frames(product, store, jobs, fetch, fetched, sleep, executor)
    if fetched.failed:
        # Unlike an hour the source has dropped, one that failed may work next time, so leave the run for then
        raise RuntimeError(f"{len(fetched.failed)} hours failed, the first f{fetched.failed[0][1]:03d}: {fetched.failed[0][2]}")
    listed = store.listing([f.id for f in product.fields])
    if not listed:
        raise RuntimeError("none of its hours are at the source")
    files, _, listed = pack_runs(product, store, listed, None)
    write_manifest(store, build_manifest(product, listed, files, generated_at=now))
    store.finish(files)
    return listed


def summary(product: Product, result: BackfillResult, dry_run: bool = False) -> str:
    """One Markdown paragraph for the job's summary page."""
    def runs(ids: list[str]) -> str:
        return f"{len(ids)} ({ids[0]} to {ids[-1]})" if len(ids) > 1 else ids[0]

    parts = [("would archive" if dry_run else "archived", result.archived), ("with hours missing", result.incomplete),
             ("already archived", result.already_archived), ("no longer at the source", result.gone),
             ("**failed**", [r for r, _ in result.failed]), ("**not reached, start again**", result.not_reached)]
    said = "; ".join(f"{what}: {runs(ids)}" for what, ids in parts if ids)
    return f"**{product.id}** backfill{' (dry run)' if dry_run else ''}: {said or 'nothing to do'}"
