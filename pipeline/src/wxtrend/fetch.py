"""Fetch every needed GRIB message for one (run, forecast hour), then compute
each field's bands.

Six source adapters, chosen by the model's ``source.adapter``:

- ``herbie`` (GFS, GEFS mean): Herbie reads the wgrib2-style ``.idx`` and
  downloads only the messages matching the fields' search regexes, in one pass
  per hour (~9 MB of byte ranges instead of ~500 MB per file). Fields averaged
  from the GEFS members (snowfall) skip Herbie: each member's ``.idx`` is read
  and its messages downloaded by byte range, a few members at a time, then
  decoded one member at a time.
- ``nomads`` (AIGFS, AIGEFS and HGEFS means): NOMADS limits each IP to a
  number of requests a minute, so this adapter reads each of the hour's files
  in two requests: its ``.idx``, then one multi-range GET for every needed
  message (answered as ``multipart/byteranges``). Requests are paced
  (``net.PacedSession``).
- ``noaa_idx`` (HRRR, RRFS): the same ``.idx``, for files on any host. The
  model names one message per variable (``source.messages``), so a recipe can
  read f-3's and f-6's files too, and each message is checked against
  ``catalog.NOAA_KEYS`` as it's decoded. RRFS reads two hosts for one hour:
  NOMADS as above, and AWS, which answers a multi-range GET with the whole
  file, so there each merged range is its own request. Grid-relative winds
  are rotated to earth-relative here, on the source grid.
- ``ecmwf_opendata`` (IFS, AIFS, the ECMWF ensemble mean): reads the eccodes
  ``.index`` (JSON lines, one per message, with byte offsets) next to each
  GRIB2 file and downloads the needed messages' byte ranges itself, through a
  session that backs off on ``503 SlowDown``. A recipe may need messages from
  earlier steps (f−6 for running totals), which are separate files. For the
  ensemble it also averages every member's message of a parameter (the
  ``ef`` files: about 50 ranges a parameter, read in parallel, up to the
  worker's share of ``max_connections``, and summed one
  member at a time), and reads ECMWF's own mean from the ``ep`` file that
  covers the step.
- ``msc_files`` (GDPS, HRDPS) and ``dwd_icon`` (ICON): one file per variable and
  hour, with no index, so each needed file is downloaded whole (about 1-4 MB),
  several at once. The file says which variable it
  holds (the model's ``source.variables``), and its one message is checked
  against ``catalog.FILE_KEYS``. ICON's grid is unstructured: its cells'
  coordinates come from the run's ``clat``/``clon`` files, read once per grid
  (every message names its grid's ``uuidOfHGrid``) and cached beside the regrid
  weights.

Messages are decoded by cfgrib and identified by their GRIB attributes
(shortName, typeOfLevel, level) via ``catalog.GRIB_KEYS``, then cropped to the
display grid, or regridded (``regrid.py``) for products whose source has
another spacing. The update step runs this in worker processes, so ecCodes is
never shared between threads.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import warnings
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

import numpy as np
import requests

from .catalog import (
    CATEGORICAL_VARS, FILE_KEYS, FILE_WINDOWS, GRIB_KEYS, MEAN_CHECK_FIELDS, MEMBER_PRODUCTS, NEED_KINDS, NOAA_KEYS,
    SOURCE_FIXES, WIND_PAIRS, Need, file_inputs, member_inputs, needs_for, recipes_for,
)
from .config import FILE_ADAPTERS, Product, on_nomads
from .fields import crop_to_domain, lambert_rotation, rotate_to_earth, uv_from_speed_direction
from .net import PacedSession, paced_session, retrying_session

log = logging.getLogger(__name__)

_DECODE_LOCK = threading.Lock()

Values = dict[str, dict[str, np.ndarray]]  # field id -> band name -> physical values


class UpstreamMissing(RuntimeError):
    """The requested GRIB2 file, inventory, or messages are not published."""


class NotPublished(UpstreamMissing):
    """The source has no such file (HTTP 404): an answer, so the job isn't retried.

    NOMADS keeps AIGEFS and HGEFS only 2 days, so after an outage the oldest
    runs of the window can be gone for good; retrying them would only spend
    the rate budget.
    """


def fetch_hour(product: Product, init: datetime, fhr: int, field_ids: list[str], work_dir: Path) -> Values:
    needs = needs_for(product.model.id, field_ids, fhr)
    if product.model.adapter == "herbie":
        grib, lats, lons = _fetch_herbie(product, init, fhr, field_ids, needs, work_dir)
    elif product.model.adapter == "nomads":
        grib, lats, lons = _fetch_nomads(product, init, fhr, field_ids, needs, work_dir)
    elif product.model.adapter == "noaa_idx":
        grib, lats, lons = _fetch_noaa_idx(product, init, fhr, needs)
    elif product.model.adapter in FILE_ADAPTERS:
        grib, lats, lons = _fetch_files(product, init, fhr, needs)
    else:
        grib, lats, lons = _fetch_ecmwf(product, init, fhr, needs, work_dir)
    cropped = to_display_grid(product, grib, lats, lons)
    recipes = recipes_for(product.model.id)
    out = {}
    for fid in field_ids:
        inputs = {n.key: cropped[n.key] for n in recipes[fid].needs_at(fhr)}
        out[fid] = recipes[fid].compute(inputs, product.grid)
    return out


def to_display_grid(product: Product, grib: dict[str, np.ndarray], lats, lons) -> dict[str, np.ndarray]:
    """Crop (same spacing) or regrid (``product.regrid``) every input to the display grid.

    Coordinates are a regular grid's axes, or, when they have the fields' own
    shape, every point's (2-D for curvilinear grids, 1-D for ICON's cells)."""
    if not product.regrid:
        return {k: crop_to_domain(v, lats, lons, product.grid).data for k, v in grib.items()}
    from .regrid import weights_for

    points = np.ndim(lats) == 1 and np.shape(lats) == np.shape(next(iter(grib.values())))
    w = weights_for(lats, lons, product.grid, points=points)
    return {k: w.apply_nearest(v) if k.split("@")[0] in CATEGORICAL_VARS else w.apply(v) for k, v in grib.items()}


# ------------------------------------------------------------------ Herbie (wgrib2 .idx)


def _fetch_herbie(product: Product, init: datetime, fhr: int, field_ids: list[str], needs: list[Need],
                  work_dir: Path):
    if any(n.offset or n.kind == "em" for n in needs):
        raise ValueError(f"{product.id}: the Herbie adapter reads one message per variable and step; "
                         "recipes can't use offsets or the ensemble's own mean")
    recipes = recipes_for(product.model.id)
    by_kind = {kind: [fid for fid in field_ids if any(n.kind == kind for n in recipes[fid].needs_at(fhr))]
               for kind in ("fc", "members")}
    found: dict[str, np.ndarray] = {}
    lats = lons = None
    if by_kind["fc"]:
        path = _herbie_download(product, init, fhr, product.search_for(fhr, by_kind["fc"]), work_dir)
        try:
            with _DECODE_LOCK:
                grib, lats, lons = read_grib_vars(path, {n.var for n in needs if n.kind == "fc"})
            found.update(grib)
        finally:
            path.unlink(missing_ok=True)
    members = [n for n in needs if n.kind == "members"]
    if members:
        means, lats, lons = fetch_member_means(product, init, fhr, product.search_for(fhr, by_kind["members"]),
                                               {n.var for n in members}, work_dir)
        found.update({n.key: means[n.var] for n in members})
    return found, lats, lons


def _herbie_download(product: Product, init: datetime, fhr: int, search: str, work_dir: Path) -> Path:
    """The hour's messages matching ``search``, downloaded by Herbie into one file."""
    from herbie import Herbie  # deferred: slow import, and tests don't need it

    if not search:
        raise ValueError(f"no fields to search for at f{fhr:03d}")
    member = {"member": product.model.herbie_member} if product.model.herbie_member else {}
    H = Herbie(
        init.replace(tzinfo=None),  # Herbie wants naive UTC
        model=product.model.herbie_model,
        product=product.model.herbie_product,
        fxx=fhr,
        priority=[product.model.source],
        save_dir=work_dir,
        overwrite=True,
        verbose=False,
        **member,
    )
    tag = f"{product.id} {init:%Y%m%d%H} f{fhr:03d}"
    if H.grib is None or H.idx is None:
        # Not NotPublished: Herbie's existence check reads a throttled 503
        # (AWS "Slow Down") as "not found", so this must stay retryable.
        raise UpstreamMissing(f"{tag} not found on {product.model.source}")

    path = H.download(search, verbose=False, errors="raise")
    if path is None or not Path(path).exists():
        raise UpstreamMissing(f"{tag}: no messages matched {search!r}")
    return Path(path)


# GEFS members: files read at once per worker process. AWS serves each in two
# requests (the .idx, then one range: snowfall's two messages sit together).
MEMBER_THREADS = 8

_members_session: requests.Session | None = None


def fetch_member_means(product: Product, init: datetime, fhr: int, search: str, wanted: set[str],
                       work_dir: Path):
    """({variable: mean over the members}, lats, lons) for a Herbie source with members (GEFS).

    Each member's ``.idx`` is read, the messages matching ``search`` are
    downloaded by byte range, and the ``wanted`` variables (GRIB_KEYS names, or
    MEMBER_PRODUCTS made from each member's own messages) are summed one member
    at a time. Every member must be there: a mean of fewer isn't the mean.
    """
    global _members_session
    if not product.model.member_url or not product.model.members:
        raise ValueError(f"{product.id}: a recipe averages members, but the model has no member_url and members")
    if _members_session is None:
        _members_session = retrying_session(MEMBER_THREADS)
    session = _members_session
    names = product.model.member_names

    def download(member: str) -> Path:
        url = product.model.member_url_for(member, init, fhr)
        tag = f"{product.id} {init:%Y%m%d%H} f{fhr:03d} member {member}"
        r = session.get(url + ".idx", timeout=60)
        if r.status_code == 404:
            raise UpstreamMissing(f"{tag}: no index at {url}.idx")  # retryable: members may post late
        r.raise_for_status()
        spans = select_idx_messages(r.text, search)
        if not spans:
            raise UpstreamMissing(f"{tag}: no messages matched {search!r}")
        if any(length is None for _, length in spans):  # the file's last message runs to its end
            size = int(session.head(url, timeout=60).headers["Content-Length"])
            spans = [(off, size - off if length is None else length) for off, length in spans]
        path = work_dir / f"{product.id}-{init:%Y%m%d%H}-f{fhr:03d}-{member}.grib2"
        download_messages(session, url, spans, path, tag, connections=1)
        return path

    raw = {v for var in wanted for v in member_inputs(var)}
    sums: dict[str, np.ndarray] = {}
    lats = lons = None
    paths: list[Path] = []
    try:
        with ThreadPoolExecutor(max_workers=MEMBER_THREADS) as pool:
            futures = [pool.submit(download, m) for m in names]
            for fut in futures:
                paths.append(fut.result())  # re-raises the first failure
        for path in paths:
            with _DECODE_LOCK:
                grib, lats, lons = read_grib_vars(path, raw)
            for var in wanted:
                values = MEMBER_PRODUCTS[var][1](grib) if var in MEMBER_PRODUCTS else grib[var]
                sums[var] = values if var not in sums else sums[var] + values
            path.unlink(missing_ok=True)
    finally:
        for path in work_dir.glob(f"{product.id}-{init:%Y%m%d%H}-f{fhr:03d}-*.grib2"):
            path.unlink(missing_ok=True)
    return {var: sums[var] / len(names) for var in wanted}, lats, lons


# ------------------------------------------------------------------ ECMWF open data (eccodes .index)

MERGE_GAP_BYTES = 1_000_000  # read across gaps this small: fewer requests to a throttled bucket

_session: requests.Session | None = None


def ecmwf_connections(product: Product) -> int:
    """Range requests one worker process keeps in flight: ``max_connections`` caps the
    product's requests to the source, shared by its workers (IFS and AIFS: 4 workers,
    1 each; the ECMWF ENS mean: 6 workers, 16 each)."""
    return max(1, (product.model.max_connections or 4) // product.workers)


def _ecmwf_session(product: Product) -> requests.Session:
    global _session  # one per worker process
    if _session is None:
        _session = retrying_session(ecmwf_connections(product))
    return _session


def index_key(var: str) -> tuple[str, str, str | None]:
    """The (param, levtype, levelist) an eccodes index uses for a GRIB_KEYS variable."""
    short, level_type, level = GRIB_KEYS[var]
    if level_type == "isobaricInhPa":
        return short, "pl", str(int(level))
    return short, "sfc", None


def select_messages(index_text: str, wanted: dict[str, tuple[str, str, str | None]],
                    match: dict[str, str] | None = None) -> dict[str, tuple[int, int]]:
    """{var: (offset, length)} for each wanted variable in an eccodes index.

    ``match`` narrows the rows by other index keys, e.g. ``{"type": "em", "step": "66"}``
    in the ensemble's mean files, which hold every step and several statistics.
    """
    found: dict[str, tuple[int, int]] = {}
    by_key = {key: var for var, key in wanted.items()}
    for line in index_text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if match and any(row.get(k) != v for k, v in match.items()):
            continue
        key = (row["param"], row["levtype"], row.get("levelist"))
        var = by_key.get(key)
        if var is not None and var not in found:
            found[var] = (int(row["_offset"]), int(row["_length"]))
    return found


def select_member_messages(index_text: str, wanted: dict[str, tuple[str, str, str | None]],
                           members: int) -> dict[str, list[tuple[int, int]]]:
    """{var: [(offset, length) per member]} for each wanted variable: every perturbed
    member's message (``type`` pf), once per member number. Raises unless each
    variable has exactly ``members`` members."""
    found: dict[str, dict[str, tuple[int, int]]] = defaultdict(dict)
    by_key = {key: var for var, key in wanted.items()}
    for line in index_text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("type") != "pf":
            continue
        var = by_key.get((row["param"], row["levtype"], row.get("levelist")))
        if var is not None:
            found[var].setdefault(row["number"], (int(row["_offset"]), int(row["_length"])))
    counts = {var: len(found[var]) for var in wanted}
    if any(n != members for n in counts.values()):
        raise UpstreamMissing(f"expected {members} members of each variable, found {counts}")
    return {var: sorted(found[var].values()) for var in wanted}


def merge_ranges(spans: list[tuple[int, int]], gap: int = MERGE_GAP_BYTES) -> list[tuple[int, int]]:
    """(offset, length) spans -> sorted [start, end) ranges, joining ranges at most ``gap`` bytes apart."""
    out: list[list[int]] = []
    for off, length in sorted(spans):
        if out and off - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], off + length)
        else:
            out.append([off, off + length])
    return [(a, b) for a, b in out]


def read_range(session, url: str, start: int, end: int, tag: str) -> bytes:
    """Bytes [start, end) of ``url``, in one GET. Refuses anything else, such as the whole file."""
    r = session.get(url, headers={"Range": f"bytes={start}-{end - 1}"}, timeout=120)
    r.raise_for_status()
    if r.status_code != 206 or len(r.content) != end - start:
        raise UpstreamMissing(f"{tag}: range {start}-{end - 1} returned HTTP {r.status_code}, "
                              f"{len(r.content)} bytes")
    return r.content


def download_messages(session, url: str, spans: list[tuple[int, int]], path: Path, tag: str,
                      connections: int) -> None:
    """Write the messages at ``spans`` of ``url`` to ``path``, reading merged byte ranges
    on up to ``connections`` threads. Messages land in whatever order their ranges
    arrive: each GRIB message stands alone, so readers don't mind."""
    ranges = merge_ranges(spans)
    lock = threading.Lock()

    def one(start_end: tuple[int, int]) -> None:
        start, end = start_end
        data = read_range(session, url, start, end, tag)
        # Keep only the wanted messages: a merged range can span others.
        chunks = [data[off - start:off - start + length]
                  for off, length in spans if start <= off and off + length <= end]
        with lock:
            for c in chunks:
                out.write(c)

    with open(path, "wb") as out:
        if len(ranges) == 1:
            one(ranges[0])
            return
        with ThreadPoolExecutor(max_workers=max(1, min(connections, len(ranges)))) as pool:
            for _ in pool.map(one, ranges):
                pass  # re-raises the first failure


def _fetch_ecmwf(product: Product, init: datetime, fhr: int, needs: list[Need], work_dir: Path):
    session = _ecmwf_session(product)
    groups: dict[tuple[int, str], list[Need]] = defaultdict(list)
    for n in needs:
        groups[(n.offset, n.kind)].append(n)
    found: dict[str, np.ndarray] = {}
    lats = lons = None
    # Step f first: it's the one known to be posted
    for offset, kind in sorted(groups, key=lambda g: (-g[0], NEED_KINDS.index(g[1]))):
        group = groups[(offset, kind)]
        step = fhr + offset
        tag = f"{product.id} {init:%Y%m%d%H} step {step}{'' if kind == 'fc' else ' ' + kind} (for f{fhr:03d})"
        idx_url = (product.model.mean_index_url_for(init, step) if kind == "em"
                   else product.model.index_url_for(init, step))
        grib_url = idx_url.removesuffix(".index") + ".grib2"
        r = session.get(idx_url, timeout=60)
        if r.status_code == 404:
            raise NotPublished(f"{tag}: no index at {idx_url}")
        r.raise_for_status()
        wanted = {n.var: index_key(n.var) for n in group}
        if kind == "members":
            if not product.model.members:
                raise ValueError(f"{product.id}: a recipe averages members, but the model sets no \"members\"")
            try:
                spans = [s for v in select_member_messages(r.text, wanted, product.model.members).values() for s in v]
            except UpstreamMissing as e:
                raise UpstreamMissing(f"{tag}: {e}") from None
        else:
            # The mean files hold every step, and spread and probabilities beside the mean
            found_spans = select_messages(r.text, wanted, {"type": "em", "step": str(step)} if kind == "em" else None)
            missing = sorted(set(wanted) - set(found_spans))
            if missing:
                raise UpstreamMissing(f"{tag}: not in the index: {missing}")
            spans = list(found_spans.values())

        path = work_dir / f"{product.id}-{init:%Y%m%d%H}-f{fhr:03d}-s{step:03d}-{kind}.grib2"
        try:
            download_messages(session, grib_url, spans, path, tag, ecmwf_connections(product))
            with _DECODE_LOCK:
                if kind == "members":
                    grib, lats, lons = read_member_means(path, set(wanted), product.model.members)
                else:
                    grib, lats, lons = read_grib_vars(path, set(wanted))
        finally:
            path.unlink(missing_ok=True)
        for n in group:
            found[n.key] = grib[n.var]
    return found, lats, lons


def compare_member_mean(product: Product, init: datetime, fhr: int, var: str, work_dir: Path) -> tuple[float, float]:
    """(mean, max) of |the members' mean − the ensemble's own mean| for ``var`` at ``fhr``,
    on the display grid, in the variable's GRIB units (water amounts in mm). The
    dry run's check that the averaging is right. The ensemble's own mean is
    ECMWF's ``em``, or GEFS's ``geavg`` (the product's own file), whose messages
    are found with the search of ``MEAN_CHECK_FIELDS``' field."""
    means = {}
    if product.model.adapter == "herbie":
        search = product.search_for(fhr, [MEAN_CHECK_FIELDS[product.model.id]])
        path = _herbie_download(product, init, fhr, search, work_dir)
        try:
            with _DECODE_LOCK:
                grib, lats, lons = read_grib_vars(path, {var})
        finally:
            path.unlink(missing_ok=True)
        means["own"] = to_display_grid(product, grib, lats, lons)[var]
        grib, lats, lons = fetch_member_means(product, init, fhr, search, {var}, work_dir)
        means["members"] = to_display_grid(product, grib, lats, lons)[var]
    else:
        for kind, key in (("members", "members"), ("em", "own")):
            grib, lats, lons = _fetch_ecmwf(product, init, fhr, [Need(var, kind=kind)], work_dir)
            means[key] = to_display_grid(product, grib, lats, lons)[var]
    diff = np.abs(means["members"] - means["own"])
    return float(diff.mean()), float(diff.max())


# ------------------------------------------------------------------ NOMADS (wgrib2 .idx, multi-range GETs)

_nomads: PacedSession | None = None


def _nomads_session(product: Product) -> PacedSession:
    global _nomads  # one per worker process; the product's budget is split across its workers
    if _nomads is None:
        _nomads = paced_session(product.model.requests_per_minute or 60, product.workers,
                                pool_size=product.model.max_connections or 4)
    return _nomads


def idx_search_string(line: str) -> str:
    """The text a search regex sees for one wgrib2 .idx line, as Herbie builds it:
    ``1:0:d=2026101100:TMP:2 m above ground:6 hour fcst:`` -> ``:TMP:2 m above ground:6 hour fcst:``."""
    return ":" + ":".join(line.split(":")[3:])


def select_idx_messages(idx_text: str, search: str) -> list[tuple[int, int | None]]:
    """(offset, length) of every message whose .idx line matches ``search``.

    The last message's length is None (it runs to the end of the file).
    Identical lines count once: AIGFS lists F006's 6-hour precipitation twice
    (``0-6 hour acc``, as the bucket and as the running total).
    """
    rows = []
    for line in idx_text.splitlines():
        parts = line.split(":")
        if len(parts) >= 4 and parts[1].isdigit():
            rows.append((int(parts[1]), idx_search_string(line)))
    pattern = re.compile(search)
    out, seen = [], set()
    for i, (offset, text) in enumerate(rows):
        if pattern.search(text) and text not in seen:
            seen.add(text)
            out.append((offset, rows[i + 1][0] - offset if i + 1 < len(rows) else None))
    return out


def range_header(spans: list[tuple[int, int | None]]) -> str:
    """One Range header for every span; adjacent spans are joined (servers merge them anyway)."""
    parts: list[list[int | None]] = []
    for off, length in sorted(spans, key=lambda s: s[0]):
        end = None if length is None else off + length - 1
        if parts and parts[-1][1] is not None and off == parts[-1][1] + 1:
            parts[-1][1] = end
        else:
            parts.append([off, end])
    return "bytes=" + ",".join(f"{a}-" if b is None else f"{a}-{b}" for a, b in parts)


_CONTENT_RANGE = re.compile(rb"content-range:\s*bytes\s+(\d+)-(\d+)/", re.IGNORECASE)


def parse_byteranges(body: bytes, content_type: str, content_range: str | None) -> list[tuple[int, bytes]]:
    """(start offset, bytes) of each part of a 206 response: one part, or ``multipart/byteranges``."""
    if not content_type.lower().startswith("multipart/byteranges"):
        m = _CONTENT_RANGE.search(b"content-range: " + (content_range or "").encode())
        if not m:
            raise UpstreamMissing(f"206 response without a usable Content-Range ({content_range!r})")
        return [(int(m.group(1)), body)]
    boundary = re.search(r'boundary="?([^";]+)"?', content_type)
    if not boundary:
        raise UpstreamMissing(f"multipart response without a boundary: {content_type!r}")
    delimiter = b"--" + boundary.group(1).encode()
    parts, pos = [], 0
    while True:
        pos = body.find(delimiter, pos)
        if pos < 0 or body[pos + len(delimiter):pos + len(delimiter) + 2] == b"--":
            break
        head_end = body.find(b"\r\n\r\n", pos)
        if head_end < 0:
            raise UpstreamMissing("truncated multipart/byteranges response")
        m = _CONTENT_RANGE.search(body[pos:head_end])
        if not m:
            raise UpstreamMissing("a multipart/byteranges part has no Content-Range")
        start, end = int(m.group(1)), int(m.group(2))
        data = body[head_end + 4:head_end + 4 + end - start + 1]  # by length: GRIB bytes may contain anything
        if len(data) != end - start + 1:
            raise UpstreamMissing("truncated multipart/byteranges part")
        parts.append((start, data))
        pos = head_end + 4 + len(data)
    if not parts:
        raise UpstreamMissing("multipart/byteranges response with no parts")
    return parts


def fetch_messages(session, url: str, spans: list[tuple[int, int | None]], tag: str) -> list[bytes]:
    """Each span's bytes, in one GET. Refuses a 200: that's the whole file (~80 MB), not the ranges."""
    r = session.get(url, headers={"Range": range_header(spans)}, timeout=180, stream=True)
    try:
        if r.status_code == 404:
            raise NotPublished(f"{tag}: no file at {url}")
        if r.status_code != 206:
            r.raise_for_status()
            raise UpstreamMissing(f"{tag}: the server ignored the Range header (HTTP {r.status_code})")
        parts = parse_byteranges(r.content, r.headers.get("Content-Type", ""), r.headers.get("Content-Range"))
    finally:
        r.close()
    out = []
    for off, length in spans:
        for start, data in parts:
            if start <= off < start + len(data):
                chunk = data[off - start:] if length is None else data[off - start:off - start + length]
                if length is not None and len(chunk) != length:
                    raise UpstreamMissing(f"{tag}: a part ends inside bytes {off}+{length} (truncated response)")
                out.append(chunk)
                break
        else:
            raise UpstreamMissing(f"{tag}: the response doesn't cover bytes {off}+{length}")
    return out


def _fetch_nomads(product: Product, init: datetime, fhr: int, field_ids: list[str], needs: list[Need],
                  work_dir: Path):
    if any(n.offset or n.kind != "fc" for n in needs):
        raise ValueError(f"{product.id}: the NOMADS adapter reads one message per variable and step; "
                         "recipes can't use offsets or ensemble kinds")
    session = _nomads_session(product)
    searches = product.searches_by_file(fhr, field_ids)
    if not searches:
        raise ValueError(f"no fields {field_ids} exist at f{fhr:03d}")
    path = work_dir / f"{product.id}-{init:%Y%m%d%H}-f{fhr:03d}.grib2"
    try:
        with open(path, "wb") as out:
            for kind, search in searches.items():
                tag = f"{product.id} {init:%Y%m%d%H} f{fhr:03d} {kind}"
                url = product.model.file_url_for(kind, init, fhr)
                r = session.get(url + ".idx", timeout=60)
                if r.status_code == 404:
                    raise NotPublished(f"{tag}: no index at {url}.idx")
                r.raise_for_status()
                spans = select_idx_messages(r.text, search)
                if not spans:
                    raise UpstreamMissing(f"{tag}: no messages matched {search!r}")
                for data in fetch_messages(session, url, spans, tag):
                    out.write(data)
        with _DECODE_LOCK:
            return read_grib_vars(path, {n.var for n in needs})
    finally:
        path.unlink(missing_ok=True)


# ------------------------------------------------------------------ HRRR and RRFS (wgrib2 .idx on any host, offsets)

IDX_THREADS = 4  # byte ranges one worker process reads at once from hosts other than NOMADS
IDX_MERGE_GAP = 250_000  # HRRR's needed messages are spread over the file: joining nearer ones only saves requests

_idx_session: requests.Session | None = None


@dataclass(frozen=True)
class SourceGrid:
    """A projected grid: every point's coordinates, and how far its north leans from true north."""

    lats: np.ndarray  # (ny, nx), in the order the values run
    lons: np.ndarray
    angle: np.ndarray | float | None  # degrees clockwise (fields.lambert_rotation); None if it can't be rotated


_source_grids: dict[str, SourceGrid] = {}  # per process: md5 of the GRIB grid section -> grid


def _fetch_noaa_idx(product: Product, init: datetime, fhr: int, needs: list[Need]):
    """Every need's message, from the .idx-indexed files of hour f and of the hours its offsets name."""
    global _idx_session
    if any(n.kind != "fc" for n in needs):
        raise ValueError(f"{product.id}: noaa_idx sources have no ensemble members or means")
    if _idx_session is None:  # one per worker process
        _idx_session = retrying_session(IDX_THREADS)
    groups: dict[tuple[int, str], dict[str, str]] = defaultdict(dict)  # (step, file kind) -> {variable: regex}
    for n in needs:
        kind, search = product.model.message_for(n.var, fhr + n.offset)
        groups[(fhr + n.offset, kind)][n.var] = search

    def order(group: tuple[int, str]):
        # NOMADS first: it keeps two days, so it's the one that may have dropped the
        # hour, and then nothing else needs reading. Then step f before the earlier ones.
        step, kind = group
        return not on_nomads(product.model.file_url_for(kind, init, step)), -step

    found: dict[str, np.ndarray] = {}
    grids: set[str] = set()
    for step, kind in sorted(groups, key=order):
        tag = f"{product.id} {init:%Y%m%d%H} f{step:03d} {kind}" + (f" (for f{fhr:03d})" if step != fhr else "")
        url = product.model.file_url_for(kind, init, step)
        messages = _read_idx_messages(product, url, groups[(step, kind)], tag)
        with _DECODE_LOCK:
            decoded = {var: read_noaa_message(data, var, init, step, tag) for var, data in messages.items()}
        messages.clear()
        grids |= {grid for _, grid, _ in decoded.values()}
        if len(grids) > 1:
            raise UpstreamMissing(f"{tag}: the hour's messages are on more than one grid")
        values = _earth_relative({v: d[0] for v, d in decoded.items()}, {v: d[2] for v, d in decoded.items()},
                                 _source_grids[next(iter(grids))], tag)
        for n in needs:
            if fhr + n.offset == step and n.var in values:
                # float32 halves what a worker holds (1.9M points a field) and keeps 7 digits, more than was packed
                found[n.key] = SOURCE_FIXES.get(n.var, lambda v: v)(values[n.var]).astype(np.float32)
    grid = _source_grids[grids.pop()]
    return found, grid.lats, grid.lons


def _read_idx_messages(product: Product, url: str, searches: dict[str, str], tag: str) -> dict[str, bytes]:
    """{variable: its one GRIB message} of the file at ``url``, found in its .idx by ``searches``."""
    nomads = on_nomads(url)
    session = _nomads_session(product) if nomads else _idx_session
    r = session.get(url + ".idx", timeout=60)
    if r.status_code == 404:
        raise NotPublished(f"{tag}: no index at {url}.idx")
    r.raise_for_status()
    spans: dict[str, tuple[int, int | None]] = {}
    for var, search in searches.items():
        lines = select_idx_messages(r.text, search)
        if len(lines) != 1:  # none, or several (a last-hour amount beside a running total): never guess
            raise UpstreamMissing(f"{tag}: {len(lines)} messages match {search!r} ({var}), expected one")
        spans[var] = lines[0]
    if nomads:
        return dict(zip(spans, fetch_messages(session, url, list(spans.values()), tag)))
    if any(length is None for _, length in spans.values()):  # the file's last message runs to its end
        size = int(session.head(url, timeout=60).headers["Content-Length"])
        spans = {v: (off, size - off if length is None else length) for v, (off, length) in spans.items()}
    ranges = merge_ranges(list(spans.values()), IDX_MERGE_GAP)
    with ThreadPoolExecutor(max_workers=min(IDX_THREADS, len(ranges))) as pool:
        parts = list(pool.map(lambda ab: (ab[0], read_range(session, url, *ab, tag)), ranges))
    out = {}
    for var, (off, length) in spans.items():
        start, data = next((a, d) for a, d in parts if a <= off < a + len(d))
        out[var] = data[off - start:off - start + length]
    return out


def read_noaa_message(data: bytes, var: str, init: datetime, step: int, tag: str = "") -> tuple[np.ndarray, str, bool]:
    """(values, grid key, whether it's a grid-relative wind) of one message, checked against
    ``catalog.NOAA_KEYS[var]``. Values are (ny, nx) in the order of the grid's points,
    which ``_source_grids`` then holds under the key. Water amounts are kg m-2, i.e. mm."""
    import eccodes

    h = eccodes.codes_new_from_message(data)
    try:
        _check_message(h, data, var, NOAA_KEYS[var], init, step, tag)
        get = lambda k: eccodes.codes_get(h, k)  # noqa: E731
        key = get("md5GridSection")
        if key not in _source_grids:
            _source_grids[key] = _projected_grid(h)
        values = eccodes.codes_get_values(h).astype(np.float64)
        if get("bitmapPresent"):
            values[values == get("missingValue")] = np.nan
        wind = any(var in pair for pair in WIND_PAIRS)
        return values.reshape(_source_grids[key].lats.shape), key, wind and bool(get("uvRelativeToGrid"))
    finally:
        eccodes.codes_release(h)


def _projected_grid(h) -> SourceGrid:
    """The grid of a Lambert (HRRR, mainland RRFS) or Mercator (Hawaii's RRFS) message.

    Coordinates are rounded to 1e-5° (1 m): the regrid cache is keyed by these numbers,
    and sines can differ in their last bit between machines."""
    import eccodes

    get = lambda k: eccodes.codes_get(h, k)  # noqa: E731
    shape = (get("Ny"), get("Nx"))
    lats, lons = (np.round(eccodes.codes_get_array(h, k), 5).reshape(shape) for k in ("latitudes", "longitudes"))
    kind, angle = get("gridType"), None
    if kind == "lambert" and not get("projectionCentreFlag"):  # 0: the north pole is on the projection plane
        angle = lambert_rotation(lons, get("LoVInDegrees"), get("Latin1InDegrees"), get("Latin2InDegrees"))
    elif kind == "mercator" and get("orientationOfTheGridInDegrees") == 0:
        angle = 0.0  # meridians are straight up the grid
    return SourceGrid(lats, lons, angle)


def _earth_relative(values: dict[str, np.ndarray], grid_relative: dict[str, bool], grid: SourceGrid,
                    tag: str) -> dict[str, np.ndarray]:
    """``values`` with every grid-relative wind pair rotated to earth-relative."""
    out = dict(values)
    for u, v in WIND_PAIRS:
        flags = {grid_relative[w] for w in (u, v) if w in values}
        if flags <= {False}:  # neither is here, or they're earth-relative already
            continue
        if u not in values or v not in values or len(flags) != 1:
            raise ValueError(f"{tag}: {u} and {v} must be read together and agree on what they're relative to")
        if grid.angle is None:
            raise ValueError(f"{tag}: {u} and {v} are relative to a grid this can't rotate from")
        out[u], out[v] = rotate_to_earth(values[u], values[v], grid.angle)
    return out


# ------------------------------------------------------------------ per-file sources: MSC Datamart (GDPS, HRDPS), DWD (ICON)

_files_session: requests.Session | None = None
_icon_grids: dict[str, tuple[np.ndarray, np.ndarray]] = {}  # per process: uuidOfHGrid -> (clat, clon)


def file_connections(product: Product) -> int:
    """Files one worker process downloads at once: ``max_connections`` caps the product's
    requests in total, shared by its workers."""
    return max(1, (product.model.max_connections or product.workers) // product.workers)


def _download_file(session, url: str, tag: str) -> bytes:
    """A whole file. A 404 is an answer: not retried."""
    r = session.get(url, timeout=180)
    if r.status_code == 404:
        raise NotPublished(f"{tag}: no file at {url}")
    r.raise_for_status()
    return r.content


def _fetch_files(product: Product, init: datetime, fhr: int, needs: list[Need]):
    """Every needed variable's file, whole, from a per-file source (GDPS, HRDPS, ICON).

    A need at an offset reads that hour's file (ICON's running totals at f-6).
    HRDPS's u and v are made here, on its own grid, from its speed and direction
    files (``catalog.SPEED_DIRECTION``). Every message must be on one grid: GDPS's
    regular 0.15° lat/lon grid (its axes are returned), HRDPS's rotated one or
    ICON's icosahedral cells (every point's coordinates are).
    """
    global _files_session
    if any(n.kind != "fc" for n in needs):
        raise ValueError(f"{product.id}: per-file sources have no ensemble members or means")
    if _files_session is None:  # one per worker process
        _files_session = retrying_session(file_connections(product))
    session = _files_session

    def tag(n: Need) -> str:
        return f"{product.id} {init:%Y%m%d%H} f{fhr + n.offset:03d} {n.var}" + (f" (for f{fhr:03d})" if n.offset else "")

    def one(n: Need) -> tuple[Need, bytes]:
        return n, _download_file(session, product.model.var_url_for(n.var, init, fhr + n.offset), tag(n))

    published = dict(product.model.variables)
    # One read per file: a wind's u and v share its speed and direction files
    files = list({f.key: f for n in needs for f in (Need(v, n.offset) for v in file_inputs(n.var, published))}.values())
    with ThreadPoolExecutor(max_workers=max(1, min(file_connections(product), len(files)))) as pool:
        downloaded = list(pool.map(one, files))  # re-raises the first failure

    found: dict[str, np.ndarray] = {}
    grid = None
    for n, data in downloaded:
        with _DECODE_LOCK:
            values, this = read_file_message(data, n.var, init, fhr + n.offset, tag(n))
        if grid is None:
            grid = this
            if grid[0] == "rotated" and product.regrid:
                # Weights before the other files: a worker waiting for another to build
                # them then holds one 3.3M-point field, not 17
                from .regrid import weights_for

                weights_for(grid[1], grid[2], product.grid)
        elif this[0] != grid[0] or any(not np.array_equal(a, b) for a, b in zip(this[1:], grid[1:])):
            raise UpstreamMissing(f"{tag(n)}: on another grid than the hour's other files")
        found[n.key] = values
    for n in needs:
        if n.key not in found:  # u or v, from the wind's speed and direction
            speed, direction = (Need(v, n.offset).key for v in file_inputs(n.var, published))
            u, v = uv_from_speed_direction(found.pop(speed), found.pop(direction))
            found |= {Need(f"{c}{n.var[1:]}", n.offset).key: x for c, x in (("u", u), ("v", v))}
    if grid[0] in ("regular", "rotated"):
        _, lats, lons = grid
    else:
        lats, lons = icon_coords(product, init, grid[1], session)
        if lats.size != next(iter(found.values())).size:
            raise UpstreamMissing(f"{product.id} {init:%Y%m%d%H}: grid {grid[1]} has {lats.size} cells, the fields "
                                  f"{next(iter(found.values())).size}")
    return found, lats, lons


def read_file_message(data: bytes, var: str, init: datetime, step: int, tag: str = ""):
    """(values, grid) of a per-file source's one GRIB2 message, checked against
    ``catalog.FILE_KEYS[var]``: WMO parameter, level, and statistic and time window
    (an instant at ``step``, a 6-h bucket, a total since T0, or the last hour's
    maximum), and that it's from the run ``init``.

    ``grid`` is ``("regular", lats, lons)`` with the message's axes (values are
    2-D, rows in the file's order), ``("rotated", lats, lons)`` with every point's
    true coordinates in 2-D (HRDPS), or ``("unstructured", uuidOfHGrid)`` for
    ICON (values are 1-D, one per cell). Water amounts are kg m-2, i.e. mm.
    """
    import eccodes

    h = eccodes.codes_new_from_message(data)
    try:
        get = lambda k: eccodes.codes_get(h, k)  # noqa: E731
        _check_message(h, data, var, FILE_KEYS[var], init, step, tag)
        values = eccodes.codes_get_values(h).astype(np.float64)
        if get("bitmapPresent"):
            values[values == get("missingValue")] = np.nan
        if get("gridType") == "unstructured_grid":
            return values, ("unstructured", get("uuidOfHGrid"))
        if get("gridType") == "rotated_ll":
            lats, lons = _rotated_coords(h)
            return values.reshape(lats.shape), ("rotated", lats, lons)
        lats, lons = _ll_axes(h)
        return values.reshape(lats.size, lons.size), ("regular", lats, lons)
    finally:
        eccodes.codes_release(h)


def _check_message(h, data: bytes, var: str, key: tuple, init: datetime, step: int, tag: str) -> None:
    """Refuse a message that isn't ``var`` as ``key`` describes it (catalog.FILE_KEYS, NOAA_KEYS),
    valid at ``step`` of the run ``init``, or that doesn't fill ``data``."""
    import eccodes

    params, level_types, level, window = key
    level_types = (level_types,) if isinstance(level_types, str) else level_types
    step_type, span = FILE_WINDOWS[window]
    get = lambda k: eccodes.codes_get(h, k)  # noqa: E731
    if get("totalLength") != len(data):
        raise UpstreamMissing(f"{tag}: expected one GRIB2 message, got {len(data)} bytes for one of {get('totalLength')}")
    eccodes.codes_set(h, "stepUnits", "h")  # ICON's F000 says "0m"
    got = (get("discipline"), get("parameterCategory"), get("parameterNumber"))
    problems = []
    if got not in params:
        problems.append(f"parameter {got}, not {' or '.join(map(str, params))}")
    if get("typeOfLevel") not in level_types or (level is not None and float(get("level")) != level):
        problems.append(f"level {get('typeOfLevel')} {get('level')}, not {' or '.join(level_types)} {level}")
    steps = (eccodes.codes_get(h, "startStep", int), eccodes.codes_get(h, "endStep", int))
    if get("stepType") != step_type or steps != span(step):
        problems.append(f"{get('stepType')} over {steps[0]}-{steps[1]} h, not {step_type} over "
                        f"{span(step)[0]}-{span(step)[1]} h ({window})")
    if (get("dataDate"), get("dataTime")) != (int(f"{init:%Y%m%d}"), int(f"{init:%H}00")):
        problems.append(f"from the run {get('dataDate')} {get('dataTime'):04d}, not {init:%Y%m%d %H}00")
    if problems:
        raise ValueError(f"{tag}: the file for {var} holds another message: {'; '.join(problems)}")


def _ll_axes(h) -> tuple[np.ndarray, np.ndarray]:
    """A regular lat/lon message's latitude and longitude axes, in the order its values run.
    GDPS's run south to north (``jScansPositively``), from 0°E."""
    import eccodes

    get = lambda k: eccodes.codes_get(h, k)  # noqa: E731
    if get("gridType") not in ("regular_ll", "rotated_ll") or get("iScansNegatively") or get("jPointsAreConsecutive") \
            or get("alternativeRowScanning"):
        raise ValueError(f"expected a lat/lon grid scanned in rows, got {get('gridType')}")
    ny, nx = get("Nj"), get("Ni")
    lats = np.linspace(get("latitudeOfFirstGridPointInDegrees"), get("latitudeOfLastGridPointInDegrees"), ny)
    lons = get("longitudeOfFirstGridPointInDegrees") + get("iDirectionIncrementInDegrees") * np.arange(nx)
    return lats, lons


def _rotated_coords(h) -> tuple[np.ndarray, np.ndarray]:
    """A rotated lat/lon message's true latitude and longitude at every point (2-D, in the
    order its values run). HRDPS's runs south to north, with its equator over Canada."""
    import eccodes

    get = lambda k: eccodes.codes_get(h, k)  # noqa: E731
    if get("angleOfRotationInDegrees"):
        raise ValueError(f"a grid turned {get('angleOfRotationInDegrees')}° about its own pole isn't supported")
    rlats, rlons = _ll_axes(h)
    return unrotate(rlats[0], rlats[-1], rlats.size, rlons[0], rlons[-1], rlons.size,
                    get("latitudeOfSouthernPoleInDegrees"), get("longitudeOfSouthernPoleInDegrees"))


@lru_cache(maxsize=2)  # per process: an hour's 17 files share one grid, and so do all hours
def unrotate(rlat0: float, rlat1: float, ny: int, rlon0: float, rlon1: float, nx: int,
             pole_lat: float, pole_lon: float) -> tuple[np.ndarray, np.ndarray]:
    """True (latitudes, longitudes), each (ny, nx), of a rotated lat/lon grid's points, from its
    axes' ends and the true position of its south pole (GRIB2 template 3.1).

    The point at rotated (0, 0) is 90° north of that pole on its meridian. Rounded to 1e-5°
    (1 m): the regrid cache is keyed by these numbers, and sines differ in their last bit
    between machines. ecCodes' own coordinates for HRDPS agree to that."""
    lat, lon = np.radians(np.meshgrid(np.linspace(rlat0, rlat1, ny), np.linspace(rlon0, rlon1, nx), indexing="ij"))
    tilt = np.radians(pole_lat + 90.0)  # how far the rotated pole is from the true one
    x, y, z = np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)
    # Turn the sphere back about the axis through (0°, 90°E) of the rotated frame
    lats = np.degrees(np.arcsin(np.clip(x * np.sin(tilt) + z * np.cos(tilt), -1, 1)))
    lons = np.degrees(np.arctan2(y, x * np.cos(tilt) - z * np.sin(tilt))) + pole_lon
    out = np.round(lats, 5), np.round((lons + 180.0) % 360.0 - 180.0, 5)
    for a in out:
        a.flags.writeable = False  # shared by every caller
    return out


# ICON's grid files are republished with every run, in the run's own dated
# folders, and DWD keeps about a day of runs. The grid is the same whichever run
# publishes it, so try the run's own files, then those of the runs after and
# before it: under DWD's old layout the grid files went before the run's fields,
# and under the v1 layout (2026-12) which goes first hasn't been seen.
GRID_FILE_RUNS = (0, 24, 12, -12)  # hours from the run being fetched


def icon_coords(product: Product, init: datetime, uuid: str, session) -> tuple[np.ndarray, np.ndarray]:
    """ICON's cell latitudes and longitudes (degrees) for grid ``uuid``: from memory, the
    regrid cache, or a run's ``clat``/``clon`` files for the same grid. None to be found
    is ``UpstreamMissing``: retried, then a failed hour, never an hour "not at the source"."""
    if uuid in _icon_grids:
        return _icon_grids[uuid]
    from .regrid import cache_dir

    path = cache_dir() / f"icon-grid-{uuid}.npz"
    coords = None
    if path.exists():
        try:
            with np.load(path) as z:
                coords = z["clat"], z["clon"]
        except Exception as e:  # noqa: BLE001 - derived data: download again
            log.warning("ICON grid %s unreadable (%s); downloading it again", path.name, e)
    if coords is None:
        coords = tuple(_grid_coords(product, init, name, uuid, session) for name in ("clat", "clon"))
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".npz.tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                np.savez(f, clat=coords[0], clon=coords[1])
            os.replace(tmp, path)  # atomic: workers fetching the same grid never see half a file
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    _icon_grids[uuid] = coords
    return coords


def _grid_coords(product: Product, init: datetime, name: str, uuid: str, session) -> np.ndarray:
    """``clat`` or ``clon`` for grid ``uuid`` from the first run in ``GRID_FILE_RUNS`` that has it."""
    tried = []
    for hours in GRID_FILE_RUNS:
        run = init + timedelta(hours=hours)
        url = product.model.grid_url_for(name, run)
        try:
            data = _download_file(session, url, f"{product.id} {run:%Y%m%d%H} {name}")
        except NotPublished:
            tried.append(f"{run:%Y%m%d%H} (none)")
            continue
        with _DECODE_LOCK:
            got, values = _read_grid_coords(data)
        if got == uuid:
            return values
        tried.append(f"{run:%Y%m%d%H} (grid {got})")
    raise UpstreamMissing(f"{product.id} {init:%Y%m%d%H}: no {name} for the fields' grid {uuid}; "
                          f"runs tried: {', '.join(tried)}")


def _read_grid_coords(data: bytes) -> tuple[str, np.ndarray]:
    """(uuidOfHGrid, values) of a ``clat`` or ``clon`` file."""
    import eccodes

    h = eccodes.codes_new_from_message(data)
    try:
        return eccodes.codes_get(h, "uuidOfHGrid"), eccodes.codes_get_values(h).astype(np.float64)
    finally:
        eccodes.codes_release(h)


# ------------------------------------------------------------------ decoding

# Precipitation comes in different units per model: GFS and AIFS use kg m-2
# (= mm of water), IFS uses metres. Water amounts are converted to mm as they
# are read, from each message's own units, so recipes see one unit.
WATER_VARS = {"tp", "sf"}
WATER_TO_MM = {"kg m**-2": 1.0, "kg m-2": 1.0, "mm": 1.0, "m": 1000.0, "m of water equivalent": 1000.0}


def to_canonical_units(name: str, values: np.ndarray, units: str | None) -> np.ndarray:
    if name not in WATER_VARS:
        return values
    try:
        return values * WATER_TO_MM[units]
    except KeyError:
        raise ValueError(f"{name}: unexpected units {units!r} for a water amount") from None


def read_grib_vars(path: Path, wanted: set[str]):
    """Return ({logical name: 2-D array}, lats, lons) for the ``wanted`` variables.

    One variable at several levels (u at 250 and 500 mb) comes out of cfgrib
    with a level dimension; each level is matched on its own. Water amounts
    (``WATER_VARS``) are returned in mm whatever their GRIB units.
    """
    import cfgrib

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        datasets = cfgrib.open_datasets(str(path), backend_kwargs={"indexpath": ""})
    found: dict[str, np.ndarray] = {}
    lats = lons = None
    try:
        for ds in datasets:
            for da in ds.data_vars.values():
                tol = da.attrs.get("GRIB_typeOfLevel")
                layers = [da.sel({tol: lev}) for lev in da[tol].values] if tol in da.dims else [da]
                for layer in layers:
                    name = match_grib_key(layer.attrs, layer.coords)
                    if name is None or name not in wanted or name in found:
                        continue  # duplicates (e.g. F006's two identical APCP messages): first wins
                    if layer.dims != ("latitude", "longitude"):
                        raise ValueError(f"{path.name}: {name} has dims {layer.dims}")
                    found[name] = to_canonical_units(
                        name, layer.values.astype(np.float64), layer.attrs.get("GRIB_units"))
                    lats = layer["latitude"].values
                    lons = layer["longitude"].values
    finally:
        for ds in datasets:
            ds.close()
    missing = sorted(wanted - found.keys())
    if missing:
        raise UpstreamMissing(f"{path.name}: GRIB variables not found: {missing}")
    return found, lats, lons


def read_member_means(path: Path, wanted: set[str], members: int):
    """Return ({logical name: mean of its members' 2-D fields}, lats, lons).

    Reads one message at a time with ecCodes and keeps a running sum per
    variable, so memory holds one field per variable, never 50. cfgrib would
    stack the members into one array first. Each variable must have exactly
    ``members`` distinct members, on one regular lat/lon grid.
    """
    import eccodes

    sums: dict[str, np.ndarray] = {}
    seen: dict[str, set[int]] = defaultdict(set)
    shape = lats = lons = None
    with open(path, "rb") as f:
        while (h := eccodes.codes_grib_new_from_file(f)) is not None:
            try:
                tol = eccodes.codes_get(h, "typeOfLevel")
                name = match_grib_key({"GRIB_shortName": eccodes.codes_get(h, "shortName"), "GRIB_typeOfLevel": tol},
                                      {tol: float(eccodes.codes_get(h, "level"))})
                if name is None or name not in wanted:
                    continue
                number = int(eccodes.codes_get(h, "number"))
                if number in seen[name]:
                    continue
                if shape is None:
                    shape, lats, lons = _regular_ll(h)
                elif (eccodes.codes_get(h, "Nj"), eccodes.codes_get(h, "Ni")) != shape:
                    raise ValueError(f"{path.name}: {name} member {number} is on another grid")
                values = to_canonical_units(name, eccodes.codes_get_values(h).reshape(shape),
                                            eccodes.codes_get(h, "units"))
                sums[name] = values if name not in sums else sums[name] + values
                seen[name].add(number)
            finally:
                eccodes.codes_release(h)
    counts = {name: len(seen[name]) for name in sorted(wanted)}
    if any(n != members for n in counts.values()):
        raise UpstreamMissing(f"{path.name}: expected {members} members of each variable, decoded {counts}")
    return {name: sums[name] / members for name in wanted}, lats, lons


def _regular_ll(h) -> tuple[tuple[int, int], np.ndarray, np.ndarray]:
    """(shape, lats, lons) of a message on a regular lat/lon grid scanned west to east, north to south."""
    import eccodes

    get = lambda k: eccodes.codes_get(h, k)  # noqa: E731
    if get("gridType") != "regular_ll" or get("jScansPositively") or get("iScansNegatively"):
        raise ValueError(f"expected a regular lat/lon grid scanned north to south, got {get('gridType')}")
    ny, nx = get("Nj"), get("Ni")
    lats = np.linspace(get("latitudeOfFirstGridPointInDegrees"), get("latitudeOfLastGridPointInDegrees"), ny)
    lons = (get("longitudeOfFirstGridPointInDegrees") + get("iDirectionIncrementInDegrees") * np.arange(nx) + 180) % 360 - 180
    return (ny, nx), lats, lons


def match_grib_key(attrs, coords) -> str | None:
    short = attrs.get("GRIB_shortName")
    tol = attrs.get("GRIB_typeOfLevel")
    for name, (k_short, k_tol, k_level) in GRIB_KEYS.items():
        if short != k_short or tol != k_tol:
            continue
        if k_level is not None:
            if tol not in coords or float(coords[tol]) != k_level:
                continue
        return name
    return None
