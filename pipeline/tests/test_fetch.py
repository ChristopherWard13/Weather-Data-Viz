"""Source adapters on synthetic GRIB: index parsing, byte ranges, decoding, recipes.

Anything that builds or decodes GRIB (ecCodes, cfgrib, Herbie) runs in a
spawned worker process, as the pipeline itself does (update.py decodes in a
process pool). On Linux, ecCodes in the pytest process made the interpreter
abort at exit (``munmap_chunk(): invalid pointer``, CI 2026-10-12) after every
test had passed; in a worker, the test process never loads it.
"""

import json
import multiprocessing
import threading
from concurrent.futures import ProcessPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pytest

from wxtrend import fetch
from wxtrend.alignment import utc
from wxtrend.config import load_config
from wxtrend.fetch import (
    UpstreamMissing,
    compare_member_mean,
    fetch_hour,
    fetch_messages,
    idx_search_string,
    index_key,
    merge_ranges,
    parse_byteranges,
    range_header,
    read_grib_vars,
    select_idx_messages,
    select_member_messages,
    select_messages,
    to_canonical_units,
)
from wxtrend.net import retrying_session

from .grib import LATS, eccodes_index, lats_for, message, wgrib2_index

CFG = load_config()
INIT = utc(2026, 10, 9, 0)
LAT = LATS[:, None]
U500 = 10 * np.cos(np.radians(LAT))  # solid-body rotation: known vorticity


def in_worker(fn, *args):
    """Run ``fn(*args)`` in a fresh spawned process and return its result (or raise its error)."""
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        return pool.submit(fn, *args).result()


def test_index_key():
    assert index_key("gh500") == ("gh", "pl", "500")
    assert index_key("t2m") == ("2t", "sfc", None)
    assert index_key("fg10") == ("10fg", "sfc", None)
    assert index_key("msl") == ("msl", "sfc", None)


def test_select_messages_matches_param_levtype_and_level():
    text, _ = eccodes_index([
        ({"param": "u", "levtype": "pl", "levelist": "250"}, b"a" * 10),
        ({"param": "u", "levtype": "pl", "levelist": "500"}, b"b" * 20),
        ({"param": "2t", "levtype": "sfc"}, b"c" * 5),
    ], step=6)
    got = select_messages(text, {"u500": ("u", "pl", "500"), "t2m": ("2t", "sfc", None),
                                 "gh500": ("gh", "pl", "500")})
    assert got == {"u500": (10, 20), "t2m": (30, 5)}


def test_merge_ranges():
    spans = [(100, 10), (0, 50), (2_000_000, 5), (60, 10)]
    assert merge_ranges(spans, gap=1_000_000) == [(0, 110), (2_000_000, 2_000_005)]
    assert merge_ranges(spans, gap=0) == [(0, 50), (60, 70), (100, 110), (2_000_000, 2_000_005)]


def test_water_amounts_are_read_in_mm():
    assert to_canonical_units("tp", np.array([0.0254]), "m")[0] == pytest.approx(25.4)
    assert to_canonical_units("sf", np.array([0.01]), "m of water equivalent")[0] == pytest.approx(10)
    assert to_canonical_units("tp", np.array([3.0]), "kg m**-2")[0] == 3.0  # GFS, AIFS
    assert to_canonical_units("t2m", np.array([280.0]), "K")[0] == 280.0
    with pytest.raises(ValueError, match="unexpected units"):
        to_canonical_units("tp", np.array([1.0]), "in")


def _read_levels(tmp: Path, wanted: set[str]):
    path = tmp / "x.grib2"
    path.write_bytes(
        message("u", "isobaricInhPa", 250, 30.0, centre=7)
        + message("u", "isobaricInhPa", 500, 12.0, centre=7)
        + message("tp", "surface", None, 0.005, start_step=0)
    )
    got, lats, lons = read_grib_vars(path, wanted)
    return {k: float(v.mean()) for k, v in got.items()}, float(lats[0]), lons.size


def test_read_grib_vars_splits_levels_of_one_variable(tmp_path):
    # cfgrib merges u at 250 and 500 mb into one variable with a level dimension
    got, lat0, nlon = in_worker(_read_levels, tmp_path, {"u250", "u500", "tp"})
    assert got["u250"] == pytest.approx(30, abs=1e-3)
    assert got["u500"] == pytest.approx(12, abs=1e-3)
    assert got["tp"] == pytest.approx(5.0, abs=1e-3)  # metres -> mm
    assert lat0 == 90 and nlon == 1440
    with pytest.raises(UpstreamMissing, match="gh500"):
        in_worker(_read_levels, tmp_path, {"u250", "gh500"})


# ------------------------------------------------------------------ ECMWF open data adapter


class FakeResponse:
    def __init__(self, status, content=b""):
        self.status_code = status
        self.content = content
        self.text = content.decode() if isinstance(content, bytes) and status == 200 else ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeBucket:
    """ECMWF open data on S3: an .index and a .grib2 per step, with Range support."""

    def __init__(self, product, files: dict[int, list[tuple[dict, bytes]]]):
        self.objects = {}
        for step, messages in files.items():
            text, blob = eccodes_index(messages, step)
            idx = product.model.index_url_for(INIT, step)
            self.objects[idx] = text.encode()
            self.objects[idx.removesuffix(".index") + ".grib2"] = blob
        self.requests = []

    def get(self, url, headers=None, timeout=None):
        self.requests.append((url, (headers or {}).get("Range")))
        if url not in self.objects:
            return FakeResponse(404)
        body = self.objects[url]
        if headers and "Range" in headers:
            a, b = (int(x) for x in headers["Range"].removeprefix("bytes=").split("-"))
            return FakeResponse(206, body[a:b + 1])
        return FakeResponse(200, body)


def sfc(param):
    return {"param": param, "levtype": "sfc"}


def pl(param, level):
    return {"param": param, "levtype": "pl", "levelist": str(level)}


def _ifs_bucket(product) -> FakeBucket:
    snow_north = np.where(LAT >= 45, 5.0, 12.0)  # instantaneous type: snow north of 45N, freezing drizzle south
    bucket = FakeBucket(product, {
        6: [
            (sfc("tp"), message("tp", "surface", None, 0.0254, start_step=0)),  # 25.4 mm since T0
            (sfc("2d"), message("2d", "heightAboveGround", 2, 270.0)),  # not needed: sliced out
            (sfc("sf"), message("sf", "surface", None, 0.0200, start_step=0)),
            (sfc("ptype"), message("ptype", "surface", None, snow_north)),
            (sfc("10fg"), message("10fg", "heightAboveGround", 10, 10.0, start_step=5)),
            (sfc("2t"), message("2t", "heightAboveGround", 2, 280.0)),
            (pl("gh", 500), message("gh", "isobaricInhPa", 500, 5500 + LAT)),
            (pl("u", 500), message("u", "isobaricInhPa", 500, U500)),
            (pl("v", 500), message("v", "isobaricInhPa", 500, 0.0)),
        ],
        3: [(sfc("ptype"), message("ptype", "surface", None, 0.0, step=3))],
        0: [
            (sfc("tp"), message("tp", "surface", None, 0.0, step=0, start_step=0)),
            (sfc("sf"), message("sf", "surface", None, 0.0, step=0, start_step=0)),
        ],
    })
    return bucket


def _ifs_fetch(fhr: int, fields: list[str], tmp: Path, beyond_f144: bool = False):
    """fetch_hour for the ecmwf product against a fake bucket; returns (values, requests, leftover files)."""
    product = CFG.product("ecmwf")
    bucket = _ifs_bucket(product)
    if beyond_f144:  # the same files as steps 150 and 144, and no 3-hourly step
        bucket.objects = {u.replace("-6h-", "-150h-").replace("-0h-", "-144h-"): b
                          for u, b in bucket.objects.items() if "-3h-" not in u}
    fetch._session = bucket
    out = fetch_hour(product, INIT, fhr, fields, tmp)
    return out, bucket.requests, list(tmp.iterdir())


def test_ecmwf_adapter_end_to_end(tmp_path):
    product = CFG.product("ecmwf")
    out, requests, leftovers = in_worker(
        _ifs_fetch, 6, ["precip", "snow", "gust", "hgt500", "t2m", "vort500"], tmp_path)
    grid = product.grid
    lat = (grid.lat_max - grid.resolution * np.arange(grid.ny))[:, None]

    np.testing.assert_allclose(out["precip"]["qpf"], 1.0, atol=1e-3)  # (25.4 - 0) mm = 1 in
    np.testing.assert_allclose(out["snow"]["sf"], 20 / 25.4, atol=1e-3)  # (20 - 0) mm of snowfall, read for type anyway
    # snow share 20/25.4 -> snow, then freezing drizzle at f overrides south of 45N
    assert set(np.unique(out["precip"]["ptype"][lat[:, 0] >= 45.25])) == {2}
    assert set(np.unique(out["precip"]["ptype"][lat[:, 0] < 44.75])) == {4}
    np.testing.assert_allclose(out["gust"]["gust"], 19.4384, atol=1e-3)
    np.testing.assert_allclose(out["t2m"]["temp"], 44.33, atol=0.01)
    hgt = out["hgt500"]["hgt"]
    assert hgt[0, 0] == pytest.approx(5570, abs=0.05) and hgt[-1, 0] == pytest.approx(5515, abs=0.05)
    vort = out["vort500"]["vort"]
    expected = (2 * 10 / 6_371_000 + 2 * 7.2921e-5) * np.sin(np.radians(lat)) * 1e5
    np.testing.assert_allclose(vort[1:-1, 1:-1], np.broadcast_to(expected, vort.shape)[1:-1, 1:-1], atol=1e-3)
    assert np.isnan(vort[0]).all()

    # Each step's index once, then its messages: f, f-3 (ptype), f-6 (totals)
    urls = [u for u, _ in requests]
    steps = [u.rsplit("-", 3)[-3] for u in urls if u.endswith(".index")]
    assert steps == ["6h", "3h", "0h"]
    ranges6 = [r for u, r in requests if u.endswith("-6h-oper-fc.grib2")]
    assert len(ranges6) == 1  # the messages are adjacent, so one request covers them all
    assert leftovers == []  # the downloaded files are removed


def test_ecmwf_adapter_beyond_f144_skips_f_minus_3(tmp_path):
    product = CFG.product("ecmwf")
    out, requests, _ = in_worker(_ifs_fetch, 150, ["precip"], tmp_path, True)
    assert out["precip"]["qpf"].shape == (product.grid.ny, product.grid.nx)
    assert not any("-147h-" in u for u, _ in requests)


def test_ecmwf_adapter_reports_missing_steps_and_messages(tmp_path):
    with pytest.raises(UpstreamMissing, match="no index"):
        in_worker(_ifs_fetch, 12, ["t2m"], tmp_path)
    with pytest.raises(UpstreamMissing, match=r"not in the index: \['msl'\]"):
        in_worker(_ifs_fetch, 6, ["mslp"], tmp_path)


# ------------------------------------------------------------------ ECMWF ensemble: members' mean and ECMWF's mean

MEMBERS = range(1, 51)
GAP = b"\0" * 1_100_000  # wider than MERGE_GAP_BYTES, so each member is its own range, as on the mirror


def pf(param, number, step, level=None):
    keys = {"param": param, "levtype": "pl" if level else "sfc", "type": "pf", "stream": "enfo",
            "number": str(number), "step": str(step)}
    return keys | ({"levelist": str(level)} if level else {})


def _ens_member_file(step: int, members=MEMBERS) -> list[tuple[dict, bytes]]:
    """Member n: 2t 270+n K, 2d 260+n K, 10u n m/s, 10v 0, tp n*step/6 mm and sf half of it (in m), msl 101000+n Pa."""
    out = [({"param": "tcc", "levtype": "sfc", "type": "pf", "number": "1"}, GAP)]  # never read
    for n in members:
        acc = dict(start_step=0, step=step, number=n)
        out += [
            (pf("2t", n, step), message("2t", "heightAboveGround", 2, 270.0 + n, step=step, number=n)),
            (pf("2d", n, step), message("2d", "heightAboveGround", 2, 260.0 + n, step=step, number=n)),
            (pf("10u", n, step), message("10u", "heightAboveGround", 10, float(n), step=step, number=n)),
            (pf("10v", n, step), message("10v", "heightAboveGround", 10, 0.0, step=step, number=n)),
            (pf("tp", n, step), message("tp", "surface", None, n * step / 6 / 1000, **acc)),
            (pf("sf", n, step), message("sf", "surface", None, n * step / 12 / 1000, **acc)),
            (pf("msl", n, step), message("msl", "meanSea", None, 101000.0 + n, step=step, number=n)),
            ({"param": "gap", "levtype": "sfc", "type": "pf", "number": str(n)}, GAP),
        ]
    return out


def _ens_mean_file() -> list[tuple[dict, bytes]]:
    """ECMWF's mean (em), spread (es) and a probability (ep) for steps 0 and 6, as the 240h ep file holds them."""
    out = []
    for step in (0, 6):
        for typ, base in (("es", 1.0), ("em", 0.0)):  # the spread first: the filter must skip it
            def row(param, level=None):
                return ({"param": param, "levtype": "pl" if level else "sfc", "type": typ, "stream": "enfo",
                         "step": str(step)} | ({"levelist": str(level)} if level else {}))
            out += [
                (row("msl"), message("msl", "meanSea", None, base or 101035.5 + step, step=step)),
                (row("gh", 500), message("gh", "isobaricInhPa", 500, base or 5600.0 + step, step=step)),
                (row("t", 850), message("t", "isobaricInhPa", 850, base or 273.15, step=step)),
                (row("ws", 250), message("ws", "isobaricInhPa", 250, base or 51.4444, step=step)),
            ]
        out.append(({"param": "tpg1", "levtype": "sfc", "type": "ep", "step": f"0-{step + 24}"},
                    message("tp", "surface", None, 0.0, step=step)))
    return out


class EnsBucket(FakeBucket):
    def __init__(self, product, members_at_6=MEMBERS):
        self.objects, self.requests = {}, []
        files = {product.model.index_url_for(INIT, 6): _ens_member_file(6, members_at_6),
                 product.model.index_url_for(INIT, 0): _ens_member_file(0),
                 product.model.mean_index_url_for(INIT, 6): _ens_mean_file()}
        for idx, messages in files.items():
            text, blob = eccodes_index(messages, step=-1)  # every row names its own step
            self.objects[idx] = text.encode()
            self.objects[idx.removesuffix(".index") + ".grib2"] = blob
        self._lock = threading.Lock()

    def get(self, url, headers=None, timeout=None):
        with self._lock:  # members' ranges arrive from several threads
            return super().get(url, headers, timeout)


def _ens_fetch(fhr: int, fields: list[str], tmp: Path, members_at_6=MEMBERS):
    product = CFG.product("ecmwf-ens")
    bucket = EnsBucket(product, members_at_6)
    fetch._session = bucket
    out = fetch_hour(product, INIT, fhr, fields, tmp)
    return out, bucket.requests, list(tmp.iterdir())


def _ens_compare(tmp: Path):
    fetch._session = EnsBucket(CFG.product("ecmwf-ens"))
    return compare_member_mean(CFG.product("ecmwf-ens"), INIT, 6, "msl", tmp)


def test_ecmwf_ens_adapter_averages_members_and_reads_ecmwfs_mean(tmp_path):
    product = CFG.product("ecmwf-ens")
    out, requests, leftovers = in_worker(_ens_fetch, 6, [f.id for f in product.fields], tmp_path)
    # Members' means: 2t 295.5 K, 2d 285.5 K, 10 m wind 25.5 m/s from the west, 25.5 mm in 6 h, half of it snow
    np.testing.assert_allclose(out["t2m"]["temp"], (295.5 - 273.15) * 9 / 5 + 32, atol=0.01)
    np.testing.assert_allclose(out["d2m"]["dewpt"], (285.5 - 273.15) * 9 / 5 + 32, atol=0.01)
    np.testing.assert_allclose(out["wspd10"]["speed"], 25.5 * 1.943844, atol=0.01)
    np.testing.assert_allclose(out["wdir10"]["dir"], 270, atol=0.01)
    np.testing.assert_allclose(out["precip"]["qpf"], 25.5 / 25.4, atol=1e-3)
    assert set(np.unique(out["precip"]["ptype"])) == {2}
    # ECMWF's mean (em), not the spread beside it nor the members
    np.testing.assert_allclose(out["mslp"]["mslp"], 1010.415, atol=0.01)
    np.testing.assert_allclose(out["hgt500"]["hgt"], 5606, atol=0.1)
    np.testing.assert_allclose(out["t850"]["temp"], 0, atol=0.01)
    np.testing.assert_allclose(out["wspd250"]["speed"], 100, atol=0.01)

    indexes = [u.rsplit("/", 1)[-1] for u, _ in requests if u.endswith(".index")]
    assert indexes == ["20261009000000-6h-enfo-ef.index", "20261009000000-240h-enfo-ep.index",
                       "20261009000000-0h-enfo-ef.index"]
    # One range per member (they're far apart, as on the mirror), read on several connections; step 0 for tp and sf
    assert len([r for u, r in requests if u.endswith("-6h-enfo-ef.grib2")]) == 50
    assert len([r for u, r in requests if u.endswith("-0h-enfo-ef.grib2")]) == 50
    assert leftovers == []


def test_ecmwf_ens_adapter_wants_every_member(tmp_path):
    with pytest.raises(UpstreamMissing, match=r"expected 50 members of each variable, found \{'t2m': 49\}"):
        in_worker(_ens_fetch, 6, ["t2m"], tmp_path, range(2, 51))


def test_connections_cap_the_products_requests_in_total():
    # 4 workers x 1 for IFS and AIFS (as before members were read in parallel); 6 x 16 for the ensemble
    assert [(CFG.product(p).workers, fetch.ecmwf_connections(CFG.product(p))) for p in ("ecmwf", "aifs", "ecmwf-ens")] == [
        (4, 1), (4, 1), (6, 16)]


class TruncatingBucket(EnsBucket):
    """Cuts one member's range short, as a dropped connection would."""

    def get(self, url, headers=None, timeout=None):
        r = super().get(url, headers, timeout)
        # One range in the middle of the file: the one whose start is the 25th member's
        if url.endswith("-6h-enfo-ef.grib2") and headers["Range"].startswith(f"bytes={self.cut}-"):
            r.content = r.content[:-10]
        return r

    @property
    def cut(self) -> int:
        index = self.objects[CFG.product("ecmwf-ens").model.index_url_for(INIT, 6)].decode()
        return sorted(int(json.loads(line)["_offset"]) for line in index.splitlines()
                      if '"param": "2t"' in line)[24]


def _truncated_fetch(tmp: Path):
    fetch._session = TruncatingBucket(CFG.product("ecmwf-ens"))
    return fetch_hour(CFG.product("ecmwf-ens"), INIT, 6, ["t2m"], tmp)


def test_a_short_range_among_parallel_ones_fails_and_leaves_no_file(tmp_path):
    with pytest.raises(UpstreamMissing, match=r"range \d+-\d+ returned HTTP 206"):
        in_worker(_truncated_fetch, tmp_path)
    assert list(tmp_path.iterdir()) == []


def _member_means(tmp: Path, messages: bytes, members: int):
    path = tmp / "members.grib2"
    path.write_bytes(messages)
    return fetch.read_member_means(path, {"t2m"}, members)


def _members_file(tmp: Path, numbers, res=None):
    blob = b"".join(message("2t", "heightAboveGround", 2, 270.0 + n, number=n) for n in numbers)
    if res:
        blob += message("2t", "heightAboveGround", 2, 300.0, number=99, res=res)
    blob += message("2d", "heightAboveGround", 2, 250.0, number=1)  # not wanted: skipped
    return _member_means(tmp, blob, 3)


def test_read_member_means_counts_each_member_once(tmp_path):
    means, lats, lons = in_worker(_members_file, tmp_path, [1, 2, 3, 2])  # member 2 twice: the first counts
    np.testing.assert_allclose(means["t2m"], 272.0)
    assert (lats[0], lats[-1], lons[0], lons[-1]) == (90, -90, -180, 179.75)
    with pytest.raises(UpstreamMissing, match=r"expected 3 members of each variable, decoded \{'t2m': 2\}"):
        in_worker(_members_file, tmp_path, [1, 2])
    with pytest.raises(ValueError, match="member 99 is on another grid"):
        in_worker(_members_file, tmp_path, [1, 2, 3], 0.5)


def test_select_member_messages_keeps_one_message_per_member():
    text, _ = eccodes_index([
        (pf("2t", 1, 6), b"a" * 4), (pf("2t", 2, 6), b"b" * 4), (pf("2t", 1, 6), b"c" * 4),  # member 1 twice
        ({"param": "2t", "levtype": "sfc", "type": "cf", "number": "0"}, b"d" * 4),  # the control isn't a pf
        (pf("2d", 1, 6), b"e" * 4),
    ], step=6)
    assert select_member_messages(text, {"t2m": ("2t", "sfc", None)}, 2) == {"t2m": [(0, 4), (4, 4)]}
    with pytest.raises(UpstreamMissing, match="expected 3 members"):
        select_member_messages(text, {"t2m": ("2t", "sfc", None)}, 3)


def test_select_messages_can_match_type_and_step():
    text, _ = eccodes_index([
        ({"param": "msl", "levtype": "sfc", "type": "es", "step": "6"}, b"a" * 3),
        ({"param": "msl", "levtype": "sfc", "type": "em", "step": "0"}, b"b" * 5),
        ({"param": "msl", "levtype": "sfc", "type": "em", "step": "6"}, b"c" * 7),
    ], step=6)
    wanted = {"msl": ("msl", "sfc", None)}
    assert select_messages(text, wanted) == {"msl": (0, 3)}
    assert select_messages(text, wanted, {"type": "em", "step": "6"}) == {"msl": (8, 7)}


def test_member_mean_check_reports_the_difference(tmp_path):
    # Members' msl mean 101025.5 Pa; ECMWF's mean at step 6 is 101041.5 (the control would make up the rest)
    mean, worst = in_worker(_ens_compare, tmp_path)
    assert mean == pytest.approx(16, abs=0.05) and worst == pytest.approx(16, abs=0.05)


# ------------------------------------------------------------------ Herbie adapter (GFS)


class FakeHerbie:
    searches = []

    def __init__(self, date, *, model, product, fxx, priority, save_dir, **kw):
        self.save_dir, self.fxx = save_dir, fxx
        self.grib = self.idx = "https://example/fake"

    def download(self, search, **kw):
        FakeHerbie.searches.append(search)
        path = self.save_dir / f"subset_{self.fxx}.grib2"
        path.write_bytes(
            message("u", "isobaricInhPa", 250, 50.0, centre=7)
            + message("v", "isobaricInhPa", 250, 0.0, centre=7)
            + message("u", "isobaricInhPa", 500, U500, centre=7)
            + message("v", "isobaricInhPa", 500, 0.0, centre=7)
            + message("gh", "isobaricInhPa", 500, 5600.0, centre=7)
            + message("t", "isobaricInhPa", 850, 263.15, centre=7)
        )
        return path


def _herbie_fetch(tmp: Path):
    import herbie

    herbie.Herbie = FakeHerbie
    out = fetch_hour(CFG.product("gfs"), INIT, 6, ["wspd250", "vort500", "hgt500", "t850"], tmp)
    return out, FakeHerbie.searches, list(tmp.iterdir())


def test_herbie_adapter_end_to_end(tmp_path):
    out, searches, leftovers = in_worker(_herbie_fetch, tmp_path)
    assert searches[-1] == ":(?:UGRD|VGRD):250 mb:|:HGT:500 mb:|:(?:UGRD|VGRD):500 mb:|:TMP:850 mb:"
    np.testing.assert_allclose(out["wspd250"]["speed"], 50 * 1.94384, atol=0.01)
    np.testing.assert_allclose(out["hgt500"]["hgt"], 5600, atol=0.1)
    np.testing.assert_allclose(out["t850"]["temp"], -10, atol=0.01)
    assert out["vort500"]["vort"][100, 240] == pytest.approx(10.31 + 0.22, abs=0.01)  # 45N: f + 2U sin/R
    assert leftovers == []


# ------------------------------------------------------------------ NOMADS adapter (AIGFS, AIGEFS, HGEFS)

IDX = """1:0:d=2026101100:UGRD:10 m above ground:6 hour fcst:
2:100:d=2026101100:VGRD:10 m above ground:6 hour fcst:
3:250:d=2026101100:TMP:2 m above ground:6 hour fcst:
4:400:d=2026101100:PRMSL:mean sea level:6 hour fcst:
5:600:d=2026101100:APCP:surface:0-6 hour acc fcst:
6:700:d=2026101100:APCP:surface:0-6 hour acc fcst:
7:800:d=2026101100:TMP:2 m above ground:6 hour fcst:ens mean
"""


def test_idx_search_string_matches_herbies():
    assert idx_search_string("3:250:d=2026101100:TMP:2 m above ground:6 hour fcst:") == (
        ":TMP:2 m above ground:6 hour fcst:")


def test_select_idx_messages_dedupes_and_leaves_the_last_open():
    # F006's bucket and running total are the same line: read it once
    assert select_idx_messages(IDX, ":APCP:surface:0-6 hour acc") == [(600, 100)]
    assert select_idx_messages(IDX, ":(?:UGRD|VGRD):10 m above ground:|:PRMSL:") == [(0, 100), (100, 150), (400, 200)]
    assert select_idx_messages(IDX, ":TMP:2 m above ground:6 hour fcst:ens mean") == [(800, None)]
    assert select_idx_messages(IDX, ":HGT:500 mb:") == []


def test_range_header_joins_adjacent_spans():
    assert range_header([(400, 200), (0, 100), (100, 150), (800, None)]) == "bytes=0-249,400-599,800-"
    assert range_header([(5, 5)]) == "bytes=5-9"


def multipart(parts: list[tuple[int, bytes]], total: int, boundary: str = "B0UND") -> bytes:
    out = b""
    for start, data in parts:
        out += (f"\r\n--{boundary}\r\nContent-Type: application/octet-stream\r\n"
                f"Content-Range: bytes {start}-{start + len(data) - 1}/{total}\r\n\r\n").encode() + data
    return out + f"\r\n--{boundary}--\r\n".encode()


def test_parse_byteranges():
    body = multipart([(0, b"--B0UND\r\n" + b"x" * 5), (100, b"\r\n\r\nyy")], 200)  # parts may contain anything
    assert parse_byteranges(body, 'multipart/byteranges; boundary="B0UND"', None) == [
        (0, b"--B0UND\r\nxxxxx"), (100, b"\r\n\r\nyy")]
    assert parse_byteranges(b"abc", "application/octet-stream", "bytes 7-9/50") == [(7, b"abc")]
    with pytest.raises(UpstreamMissing, match="Content-Range"):
        parse_byteranges(b"abc", "application/octet-stream", None)


class NomadsResponse(FakeResponse):
    def __init__(self, status, content=b"", headers=None):
        self.status_code, self.content, self.headers = status, content, headers or {}
        self.text = content.decode(errors="replace") if status == 200 else ""

    def close(self):
        pass


class FakeNomads:
    """NOMADS: a .idx and a .grib2 per file, answering multi-range GETs the way Apache does."""

    def __init__(self, files: dict[str, tuple[str, bytes]], ignore_ranges: bool = False, apache_merge: bool = False):
        self.objects = {}
        for url, (idx, blob) in files.items():
            self.objects[url + ".idx"] = idx.encode()
            self.objects[url] = blob
        self.ignore_ranges = ignore_ranges
        self.apache_merge = apache_merge  # answer with one part spanning every range, gaps included
        self.requests = []

    def get(self, url, headers=None, timeout=None, stream=False):
        rng = (headers or {}).get("Range")
        self.requests.append((url, rng))
        if url not in self.objects:
            return NomadsResponse(404)
        body = self.objects[url]
        if not rng or self.ignore_ranges:
            return NomadsResponse(200, body)
        spans = []
        for part in rng.removeprefix("bytes=").split(","):
            a, b = part.split("-")
            spans.append((int(a), int(b) if b else len(body) - 1))
        if self.apache_merge:
            spans = [(min(a for a, _ in spans), max(b for _, b in spans))]
        if len(spans) == 1:
            a, b = spans[0]
            return NomadsResponse(206, body[a:b + 1], {"Content-Type": "application/octet-stream",
                                                       "Content-Range": f"bytes {a}-{b}/{len(body)}"})
        return NomadsResponse(206, multipart([(a, body[a:b + 1]) for a, b in reversed(spans)], len(body)),
                              {"Content-Type": "multipart/byteranges; boundary=B0UND"})


AI_INIT = utc(2026, 10, 9, 0)


def _ai_files(product, drop: str = ""):
    keep = lambda m: [x for x in m if not (drop and x[0].startswith(drop))]  # noqa: E731
    sfc_idx, sfc = wgrib2_index(keep([
        ("UGRD:10 m above ground:6 hour fcst:", message("10u", "heightAboveGround", 10, 3.0, centre=7)),
        ("VGRD:10 m above ground:6 hour fcst:", message("10v", "heightAboveGround", 10, 4.0, centre=7)),
        ("TMP:2 m above ground:6 hour fcst:", message("2t", "heightAboveGround", 2, 293.15, centre=7)),
        ("PRMSL:mean sea level:6 hour fcst:", message("prmsl", "meanSea", None, 101000.0, centre=7)),
        ("APCP:surface:0-6 hour acc fcst:", message("tp", "surface", None, 12.7, start_step=0, centre=7)),
        ("APCP:surface:0-6 hour acc fcst:", message("tp", "surface", None, 12.7, start_step=0, centre=7)),
    ]))
    pres_idx, pres = wgrib2_index(keep([
        ("HGT:500 mb:6 hour fcst:", message("gh", "isobaricInhPa", 500, 5600.0, centre=7)),
        ("SPFH:500 mb:6 hour fcst:", message("q", "isobaricInhPa", 500, 0.001, centre=7)),  # not needed
        ("TMP:850 mb:6 hour fcst:", message("t", "isobaricInhPa", 850, 263.15, centre=7)),
        ("UGRD:250 mb:6 hour fcst:", message("u", "isobaricInhPa", 250, 50.0, centre=7)),
        ("UGRD:500 mb:6 hour fcst:", message("u", "isobaricInhPa", 500, U500, centre=7)),
        ("VGRD:250 mb:6 hour fcst:", message("v", "isobaricInhPa", 250, 0.0, centre=7)),
        ("VGRD:500 mb:6 hour fcst:", message("v", "isobaricInhPa", 500, 0.0, centre=7)),
        ("VVEL:500 mb:6 hour fcst:", message("w", "isobaricInhPa", 500, 0.1, centre=7)),  # not needed, last
    ]))
    return {product.model.file_url_for("sfc", AI_INIT, 6): (sfc_idx, sfc),
            product.model.file_url_for("pres", AI_INIT, 6): (pres_idx, pres)}


def _nomads_fetch(product_id: str, fields: list[str], tmp: Path, ignore_ranges: bool = False,
                  fhr: int = 6, drop: str = ""):
    from wxtrend.net import PacedSession

    product = CFG.product(product_id)
    server = FakeNomads(_ai_files(product, drop), ignore_ranges)
    fetch._nomads = PacedSession(server, 0.0)
    out = fetch_hour(product, AI_INIT, fhr, fields, tmp)
    return out, server.requests, list(tmp.iterdir())


@pytest.mark.parametrize("product_id", ["aigfs", "aigefs", "hgefs"])
def test_nomads_adapter_end_to_end(tmp_path, product_id):
    fields = [f.id for f in CFG.product(product_id).fields]
    out, requests, leftovers = in_worker(_nomads_fetch, product_id, fields, tmp_path)
    np.testing.assert_allclose(out["wspd10"]["speed"], 5 * 1.94384, atol=0.01)  # 3-4-5
    np.testing.assert_allclose(out["t2m"]["temp"], 68, atol=0.01)
    np.testing.assert_allclose(out["mslp"]["mslp"], 1010, atol=0.01)
    np.testing.assert_allclose(out["precip"]["qpf"], 0.5, atol=1e-3)  # 12.7 mm
    assert set(np.unique(out["precip"]["ptype"])) == {5}  # no type output: unspecified
    np.testing.assert_allclose(out["wspd250"]["speed"], 50 * 1.94384, atol=0.01)
    np.testing.assert_allclose(out["hgt500"]["hgt"], 5600, atol=0.1)
    np.testing.assert_allclose(out["t850"]["temp"], -10, atol=0.01)
    assert out["vort500"]["vort"][100, 240] == pytest.approx(10.31 + 0.22, abs=0.01)
    # Two requests per file: its index, then every needed message in one multi-range GET
    assert [(u.rsplit("/", 1)[1], r) for u, r in requests] == [
        ("aigfs.t00z.sfc.f006.grib2.idx" if product_id == "aigfs" else f"{product_id}.t00z.sfc.avg.f006.grib2.idx", None),
        (requests[1][0].rsplit("/", 1)[1], requests[1][1]),
        (requests[2][0].rsplit("/", 1)[1], None),
        (requests[3][0].rsplit("/", 1)[1], requests[3][1]),
    ]
    assert requests[1][1].count(",") == 0  # the five sfc messages are adjacent: one range
    assert requests[3][1].count(",") == 1  # gh500, then t850..v500 (the SPFH between is skipped)
    assert leftovers == []


def test_nomads_adapter_refuses_a_whole_file_and_reports_what_is_missing(tmp_path):
    with pytest.raises(UpstreamMissing, match="ignored the Range header"):
        in_worker(_nomads_fetch, "aigfs", ["t2m"], tmp_path, True)
    with pytest.raises(UpstreamMissing, match="no index at .*sfc.f012.grib2.idx"):
        in_worker(_nomads_fetch, "aigfs", ["t2m"], tmp_path, False, 12)
    with pytest.raises(UpstreamMissing, match="no messages matched"):
        in_worker(_nomads_fetch, "aigfs", ["precip"], tmp_path, False, 6, "APCP")
    assert list(tmp_path.iterdir()) == []


def test_fetch_messages_slices_each_span_from_its_part():
    blob = bytes(range(256)) * 4
    server = FakeNomads({"https://x/f.grib2": ("", blob)})
    got = fetch_messages(server, "https://x/f.grib2", [(10, 5), (15, 5), (900, None)], "t")
    assert got == [blob[10:15], blob[15:20], blob[900:]]
    assert server.requests == [("https://x/f.grib2", "bytes=10-19,900-")]


# ------------------------------------------------------------------ GEFS mean (Herbie, 0.5° -> regrid)


class FakeGefsHerbie:
    calls = []

    def __init__(self, date, *, model, product, fxx, priority, save_dir, member=None, **kw):
        FakeGefsHerbie.calls.append((model, product, member))
        self.save_dir, self.fxx = save_dir, fxx
        self.grib = self.idx = "https://example/fake"

    def download(self, search, **kw):
        lat = lats_for(0.5)[:, None]
        path = self.save_dir / f"gefs_{self.fxx}.grib2"
        path.write_bytes(b"".join([
            message("2t", "heightAboveGround", 2, 293.15, centre=7, res=0.5),
            message("2r", "heightAboveGround", 2, 50.0, centre=7, res=0.5),
            message("prmsl", "meanSea", None, 100000 + 100 * lat, centre=7, res=0.5),  # linear in latitude
            message("tp", "surface", None, 25.4, start_step=0, centre=7, res=0.5),
            message("crain", "surface", None, 0.2, start_step=0, centre=7, res=0.5),
            message("csnow", "surface", None, np.where(lat >= 45, 0.6, 0.0), start_step=0, centre=7, res=0.5),
            message("cicep", "surface", None, 0.0, start_step=0, centre=7, res=0.5),
            message("cfrzr", "surface", None, 0.0, start_step=0, centre=7, res=0.5),
        ]))
        return path


def _gefs_fetch(tmp: Path):
    import os

    import herbie

    os.environ["WXTREND_REGRID_CACHE"] = str(tmp / "regrid")
    herbie.Herbie = FakeGefsHerbie
    work = tmp / "work"
    work.mkdir()
    out = fetch_hour(CFG.product("gefs"), INIT, 6, ["t2m", "d2m", "mslp", "precip"], work)
    return out, FakeGefsHerbie.calls, list(work.iterdir()), sorted(p.name for p in (tmp / "regrid").iterdir())


def test_gefs_adapter_regrids_to_the_display_grid(tmp_path):
    product = CFG.product("gefs")
    out, calls, leftovers, cached = in_worker(_gefs_fetch, tmp_path)
    grid = product.grid
    lat = (grid.lat_max - grid.resolution * np.arange(grid.ny))[:, None]
    assert calls == [("gefs", "atmos.5", "avg")]  # the ensemble mean, 0.5° primary fields
    assert out["t2m"]["temp"].shape == (grid.ny, grid.nx)
    np.testing.assert_allclose(out["t2m"]["temp"], 68, atol=0.01)
    np.testing.assert_allclose(out["d2m"]["dewpt"], 9.2611 * 9 / 5 + 32, atol=0.02)  # Magnus, 20 °C at 50 %
    # Linear in latitude, so the barycentric regrid is exact at the 0.25° rows between 0.5° rows
    np.testing.assert_allclose(out["mslp"]["mslp"], np.broadcast_to(1000 + lat, (grid.ny, grid.nx)), atol=0.02)
    np.testing.assert_allclose(out["precip"]["qpf"], 1.0, atol=1e-3)
    ptype = out["precip"]["ptype"]
    assert set(np.unique(ptype[lat[:, 0] >= 45.5])) == {2} and set(np.unique(ptype[lat[:, 0] <= 44.5])) == {1}
    assert leftovers == []
    assert len(cached) == 1 and cached[0].startswith("na025-")


class GefsMembers(FakeBucket):
    """GEFS's member files on S3: a .idx and a GRIB2 per member, with Range support.
    Members 1-15 have 25.4 mm of snow, 16-30 have 5.08 mm of rain."""

    def __init__(self, product, fhr: int = 6, missing: str | None = None):
        self.objects, self.requests = {}, []
        self._lock = threading.Lock()
        for n, member in enumerate(product.model.member_names, 1):
            if member == missing:
                continue
            snow = n <= 15
            text, blob = wgrib2_index([
                ("TMP:2 m above ground:6 hour fcst:", message("2t", "heightAboveGround", 2, 280.0, centre=7, res=0.5)),
                ("APCP:surface:0-6 hour acc fcst:",
                 message("tp", "surface", None, 25.4 if snow else 5.08, start_step=0, centre=7, res=0.5)),
                ("CSNOW:surface:0-6 hour ave fcst:",
                 message("csnow", "surface", None, 1.0 if snow else 0.0, start_step=0, centre=7, res=0.5)),
                ("CRAIN:surface:0-6 hour ave fcst:",
                 message("crain", "surface", None, 0.0 if snow else 1.0, start_step=0, centre=7, res=0.5)),
            ])
            url = product.model.member_url_for(member, INIT, fhr)
            self.objects[url + ".idx"] = text.encode()
            self.objects[url] = blob

    def get(self, url, headers=None, timeout=None):
        with self._lock:  # members are read from several threads
            return super().get(url, headers, timeout)


def _gefs_members_fetch(tmp: Path, missing: str | None = None):
    import os

    os.environ["WXTREND_REGRID_CACHE"] = str(tmp / "regrid")
    product = CFG.product("gefs")
    bucket = GefsMembers(product, missing=missing)
    fetch._members_session = bucket
    work = tmp / "work"
    work.mkdir()
    try:
        out = fetch_hour(product, INIT, 6, ["snow"], work)
    except UpstreamMissing as e:
        return str(e), None, list(work.iterdir())
    return out, bucket.requests, list(work.iterdir())


def test_gefs_snowfall_averages_each_members_snow_flag_times_precipitation(tmp_path):
    product = CFG.product("gefs")
    out, requests, leftovers = in_worker(_gefs_members_fetch, tmp_path)
    # (15 x 25.4 mm of snow + 15 x 0) / 30 = 12.7 mm = 0.5 in; the product of means would be 15.24 mm x 0.5
    assert out["snow"]["sf"].shape == (product.grid.ny, product.grid.nx)
    np.testing.assert_allclose(out["snow"]["sf"], 0.5, atol=1e-3)
    # Each member: its .idx, then one range for APCP and CSNOW (next to each other), not TMP or CRAIN
    idx = [u for u, _ in requests if u.endswith(".idx")]
    assert len(idx) == 30 and all("/pgrb2ap5/gep" in u for u in idx) and not any("gec00" in u for u in idx)
    ranges = [(u, r) for u, r in requests if r]
    assert len(ranges) == 30 and len({u for u, _ in ranges}) == 30
    assert leftovers == []


def test_gefs_snowfall_needs_every_member(tmp_path):
    msg, _, leftovers = in_worker(_gefs_members_fetch, tmp_path, "p17")
    assert "member p17" in msg and "no index" in msg
    assert leftovers == []


def _gefs_check(tmp: Path):
    import os

    import herbie

    os.environ["WXTREND_REGRID_CACHE"] = str(tmp / "regrid")
    herbie.Herbie = FakeGefsHerbie  # geavg: 25.4 mm
    product = CFG.product("gefs")
    fetch._members_session = GefsMembers(product)  # the members average 15.24 mm
    return compare_member_mean(product, INIT, 6, "tp", tmp)


def test_gefs_member_mean_check_compares_with_geavg(tmp_path):
    mean, worst = in_worker(_gefs_check, tmp_path)
    assert mean == pytest.approx(25.4 - 15.24, abs=0.01) and worst == pytest.approx(25.4 - 15.24, abs=0.01)


class MissingHerbie(FakeHerbie):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.grib = None  # what Herbie reports for a 404, and for a throttled 503 too


def _herbie_missing(tmp: Path):
    import herbie

    herbie.Herbie = MissingHerbie
    try:
        fetch_hour(CFG.product("gfs"), INIT, 6, ["t850"], tmp)
    except UpstreamMissing as e:
        return type(e).__name__
    return None


def test_herbie_not_found_stays_retryable(tmp_path):
    # Herbie can't tell AWS throttling from absence, so it's never NotPublished
    assert in_worker(_herbie_missing, tmp_path) == "UpstreamMissing"


# ------------------------------------------------------------------ HRRR and RRFS (noaa_idx)


class AwsServer(FakeNomads):
    """S3: one range at a time. A multi-range GET gets the whole file (checked on both buckets, 2026-12-22)."""

    def __init__(self, files):
        super().__init__(files)
        self._lock = threading.Lock()

    def get(self, url, headers=None, timeout=None):
        with self._lock:  # ranges are read from several threads
            many = "," in (headers or {}).get("Range", "")
            self.ignore_ranges = many
            return super().get(url, headers=headers, timeout=timeout)

    def head(self, url, timeout=None):
        return NomadsResponse(200, headers={"Content-Length": str(len(self.objects[url]))})


def _wording(start: int, step: int) -> str:
    """wgrib2's: whole days are worded in days when the window starts at a whole day too."""
    return f"{start // 24}-{step // 24} day acc fcst:" if start % 24 == step % 24 == 0 else f"{start}-{step} hour acc fcst:"


# What falls in each 3 h (mm) and the flags at its end, west and east of 97.5W:
#   hour   west                       east
#   F021   9 mm, rain flag            2 mm, no flag
#   F024   3 mm, snow and rain flags  2 mm, no flag
# so west is rain (9 + 3 against 3), and east, never flagged, goes by its snowfall.
RAIN_BY = {3: (1, 1), 6: (2, 2), 9: (2, 2), 12: (2, 2), 15: (2, 2), 18: (2, 2), 21: (11, 4), 24: (14, 6), 27: (15, 7)}
SNOW_BY = {3: (0, 0), 6: (0, 0.5), 9: (0, .5), 12: (0, .5), 15: (0, .5), 18: (0, .5), 21: (0, 2), 24: (3, 4), 27: (3, 4)}


def _noaa_messages(grid: str, step: int, rrfs: bool) -> tuple[list, list]:
    """(surface, upper-air) .idx lines and messages, with the look-alikes that sit beside them in the real files."""
    from .grib import projected_message, projected_points

    lats, lons = projected_points(grid)
    if grid == "mercator":
        lons = lons - 97.5 + 157.75  # split Hawaii's down its middle
    split = lambda pair: np.where(lons < -97.5, *pair)  # noqa: E731
    m = lambda param, surface, level, values, **kw: projected_message(  # noqa: E731
        param, surface, level, values, grid=grid, step=step, **kw)
    now = f"{step} hour fcst:" if step else "anl:"
    snow = (0, 1, 50) if rrfs else (0, 1, 13)
    snow_name = "TSNOWP" if rrfs else "WEASD"
    sfc = [
        ("REFC:entire atmosphere (considered as a single layer):" if rrfs else "REFC:entire atmosphere:") + now,
        "GUST:surface:" + now, ("MSLET" if rrfs else "MSLMA") + ":mean sea level:" + now,
        "WEASD:surface:" + now, "TMP:2 m above ground:" + now, "DPT:2 m above ground:" + now,
        "UGRD:10 m above ground:" + now, "VGRD:10 m above ground:" + now,
        "CRAIN:surface:" + now, "CSNOW:surface:" + now, "CICEP:surface:" + now, "CFRZR:surface:" + now,
    ]
    sfc = list(zip(sfc, [
        m((0, 16, 5 if rrfs else 196), 200 if rrfs else 10, None, split((-20.0 if rrfs else -10.0, 40.0))),
        m((0, 2, 22), 1, None, 10.0), m((0, 3, 192 if rrfs else 198), 101, None, 101000.0),
        m((0, 1, 13), 1, None, 500.0),  # snow on the ground
        m((0, 0, 0), 103, 2, 273.15 + lats), m((0, 0, 6), 103, 2, 263.15),
        m((0, 2, 2), 103, 10, 0.0), m((0, 2, 3), 103, 10, 10.0),  # straight up the grid
        m((0, 1, 33), 1, None, split((float(step >= 21), 0.0))), m((0, 1, 36), 1, None, split((float(step >= 24), 0.0))),
        m((0, 1, 35), 1, None, 0.0), m((0, 1, 34), 1, None, 0.0),
    ]))
    if step:
        last_hour = [("APCP:surface:" + _wording(step - 1, step), m((0, 1, 8), 1, None, 77.0, start_step=step - 1)),
                     (f"{snow_name}:surface:" + _wording(step - 1, step), m(snow, 1, None, 66.0, start_step=step - 1))]
        totals = [("APCP:surface:" + _wording(0, step), m((0, 1, 8), 1, None, split(RAIN_BY[step]), start_step=0)),
                  (f"{snow_name}:surface:" + _wording(0, step), m(snow, 1, None, split(SNOW_BY[step]), start_step=0))]
        sfc += last_hour + totals if rrfs else totals + last_hour
    upper = [
        ("UGRD:250 mb:" + now, m((0, 2, 2), 100, 25000, 40.0)), ("VGRD:250 mb:" + now, m((0, 2, 3), 100, 25000, 0.0)),
        ("HGT:500 mb:" + now, m((0, 3, 5), 100, 50000, 5500 + lats)), ("TMP:500 mb:" + now, m((0, 0, 0), 100, 50000, 250.0)),
        ("UGRD:500 mb:" + now, m((0, 2, 2), 100, 50000, 20.0)), ("VGRD:500 mb:" + now, m((0, 2, 3), 100, 50000, 0.0)),
        ("TMP:850 mb:" + now, m((0, 0, 0), 100, 85000, 263.15)),
    ]
    return sfc, upper


def _noaa_fetch(product_id: str, fhr: int, fields: list[str], tmp: Path, nomads_gone: bool = False, change=None):
    import os

    from wxtrend.net import PacedSession

    os.environ["WXTREND_REGRID_CACHE"] = str(tmp / "regrid")
    product = CFG.product(product_id)
    rrfs = product.model.id == "rrfs"
    grid = "mercator" if product_id == "rrfs-hi" else "lambert"
    aws, nomads = {}, {}
    for step in sorted({f for f in (fhr, fhr - 3, fhr - 6) if f >= 0}):
        sfc, upper = _noaa_messages(grid, step, rrfs)
        if change and step == fhr:
            sfc = change(sfc)
        if rrfs:
            aws[product.model.file_url_for("2dfld", INIT, step)] = wgrib2_index(sfc)
            nomads[product.model.file_url_for("prslev", INIT, step)] = wgrib2_index(upper)
        else:
            aws[product.model.file_url_for("sfc", INIT, step)] = wgrib2_index(upper + sfc)
    fetch.IDX_MERGE_GAP = 0  # these files are smaller than the real gap
    fetch._idx_session = AwsServer(aws)
    server = FakeNomads({} if nomads_gone else nomads)
    fetch._nomads = PacedSession(server, 0.0)
    out = fetch_hour(product, INIT, fhr, fields, tmp)
    return out, fetch._idx_session.requests, server.requests


def _display_axes(grid):
    return ((grid.lat_max - grid.resolution * np.arange(grid.ny))[:, None],
            (grid.lon_min + grid.resolution * np.arange(grid.nx))[None, :])


@pytest.mark.parametrize("product_id", ["hrrr", "rrfs-conus"])
def test_noaa_idx_adapter_end_to_end(tmp_path, product_id):
    product = CFG.product(product_id)
    out, aws, nomads = in_worker(_noaa_fetch, product_id, 24, [f.id for f in product.fields], tmp_path)
    lat, lon = _display_axes(product.grid)
    shape = (product.grid.ny, product.grid.nx)
    here = np.isfinite(out["t2m"]["temp"])
    assert 0.85 < here.mean() < 0.95 and not here[0, 0] and not here[-1, -1]  # the corners are outside the model
    near = lambda got, want, atol: np.testing.assert_allclose(  # noqa: E731
        got[here], np.broadcast_to(want, shape)[here], atol=atol)
    near(out["t2m"]["temp"], lat * 9 / 5 + 32, 0.2)  # rows the right way up
    near(out["hgt500"]["hgt"], 5500 + lat, 0.1)
    near(out["d2m"]["dewpt"], 14, 0.01)
    near(out["t850"]["temp"], -10, 0.01)
    near(out["gust"]["gust"], 19.4384, 1e-3)
    near(out["mslp"]["mslp"], 1010, 0.01)
    # The wind blows up the grid. At 97.5W that's from the south; 20 degrees either side the
    # grid's north leans by sin(38.5) x 20 = 12.45 degrees: to the east in the east
    near(out["wspd10"]["speed"], 19.4384, 0.1)  # rotation doesn't change it
    row = 280
    for at, want in ((-97.5, 180.0), (-77.5, 192.45), (-117.5, 167.55)):
        assert out["wdir10"]["dir"][row, round((at + 126) / 0.05)] == pytest.approx(want, abs=0.05)
    assert out["wdir250"]["dir"][row, round((-77.5 + 126) / 0.05)] == pytest.approx(282.45, abs=0.05)
    assert np.isfinite(out["vort500"]["vort"]).mean() > 0.8

    west, east = here & (lon < -99), here & (lon > -96)
    # Totals at F024 less F018: 12 and 4 mm, never the last hour's 77
    np.testing.assert_allclose(out["precip"]["qpf"][west], 12 / 25.4, atol=1e-5)
    np.testing.assert_allclose(out["precip"]["qpf"][east], 4 / 25.4, atol=1e-5)
    # 3 and 3.5 mm of snow, neither the last hour's 66 nor the 500 on the ground
    np.testing.assert_allclose(out["snow"]["sf"][west], 3 / 25.4, atol=1e-5)
    np.testing.assert_allclose(out["snow"]["sf"][east], 3.5 / 25.4, atol=1e-5)
    assert set(np.unique(out["precip"]["ptype"][west])) == {1} and set(np.unique(out["precip"]["ptype"][east])) == {2}
    assert np.isnan(out["precip"]["ptype"][~here]).all()
    # No echo is 0, whichever number the model writes for it, and pulls nothing below 0 beside a storm
    np.testing.assert_allclose(out["refc"]["refc"][west], 0, atol=1e-6)
    np.testing.assert_allclose(out["refc"]["refc"][east], 40, atol=1e-3)
    assert np.nanmin(out["refc"]["refc"]) >= 0

    # Three hours' indexes from AWS, and never two ranges in one GET there
    assert [u.rsplit(".f", 1)[1] if "rrfs" in u else u[-14:] for u, r in aws if r is None] == (
        ["024.conus.grib2.idx", "021.conus.grib2.idx", "018.conus.grib2.idx"] if product_id == "rrfs-conus"
        else ["cf24.grib2.idx", "cf21.grib2.idx", "cf18.grib2.idx"])
    assert not any("," in (r or "") for _, r in aws)
    if product_id == "hrrr":
        assert nomads == []
    else:  # upper air at f only: the index, then one multi-range GET (the unneeded TMP:500 mb splits it)
        assert [u.rsplit("/", 1)[1] for u, _ in nomads] == [
            "rrfs.t00z.prslev.3km.f024.conus.grib2.idx", "rrfs.t00z.prslev.3km.f024.conus.grib2"]
        assert nomads[1][1].count(",") == 1


def test_hawaiis_rrfs_reads_its_own_files_and_fills_its_grid(tmp_path):
    product = CFG.product("rrfs-hi")
    out, aws, nomads = in_worker(_noaa_fetch, "rrfs-hi", 6, [f.id for f in product.fields], tmp_path)
    assert all(".2dfld.2p5km." in u and ".hi." in u for u, _ in aws) and all(".prslev.2p5km." in u for u, _ in nomads)
    for f in product.fields:
        for band, v in out[f.id].items():
            ok = np.isfinite(v)
            assert ok[1:-1, 1:-1].all() and (ok.all() or f.id == "vort500"), (f.id, band)
    np.testing.assert_allclose(out["wdir10"]["dir"], 180, atol=1e-6)  # Mercator: grid north is north
    # F006: the total is the 6-h amount, and nothing is read from F000
    np.testing.assert_allclose(out["precip"]["qpf"], 2 / 25.4, atol=1e-5)
    assert not any(".f000." in u for u, _ in aws)


def test_f000_has_no_amounts_to_read(tmp_path):
    fields = [f.id for f in CFG.product("rrfs-hi").fields_for_hour(0)]
    assert "precip" not in fields and "snow" not in fields and "refc" in fields
    out, aws, _ = in_worker(_noaa_fetch, "rrfs-hi", 0, fields, tmp_path)
    assert set(out) == set(fields) and all(".f000." in u for u, _ in aws)


def test_rrfs_hour_gone_from_nomads_is_not_published_but_its_surface_still_reads(tmp_path):
    # NOMADS keeps 2 days and AWS keeps everything: the upper air is gone for good (not
    # retried, and no failure), and is found out before anything is downloaded from AWS
    with pytest.raises(fetch.NotPublished, match="prslev.*no index at https://nomads"):
        in_worker(_noaa_fetch, "rrfs-hi", 6, ["t2m", "hgt500"], tmp_path, True)
    out, _, nomads = in_worker(_noaa_fetch, "rrfs-hi", 6, ["t2m", "precip"], tmp_path, True)
    assert set(out) == {"t2m", "precip"} and nomads == []


def _drop_total(sfc):
    return [x for x in sfc if not x[0].startswith("APCP:surface:0-")]


def _second_total(sfc):
    return sfc + [("APCP:surface:0-6 hour acc@(fcst,dt=1 hour):", dict(sfc)["APCP:surface:0-6 hour acc fcst:"])]


def _mislabelled_total(sfc):
    d = dict(sfc)
    d["APCP:surface:0-6 hour acc fcst:"] = d["APCP:surface:5-6 hour acc fcst:"]
    return list(d.items())


def _swap_rows(sfc):
    d = dict(sfc)
    d["TMP:2 m above ground:6 hour fcst:"] = d["DPT:2 m above ground:6 hour fcst:"]
    return list(d.items())


@pytest.mark.parametrize("change,fields,error", [
    (_drop_total, ["precip"], "0 messages match .*tp.*expected one"),
    (_second_total, ["precip"], "2 messages match .*tp.*expected one"),
    (_mislabelled_total, ["precip"], "accum over 5-6 h, not accum over 0-6 h"),
    (_swap_rows, ["t2m"], r"parameter \(0, 0, 6\), not \(0, 0, 0\)"),
])
def test_noaa_idx_never_guesses_between_messages(tmp_path, change, fields, error):
    with pytest.raises((UpstreamMissing, ValueError), match=error):
        in_worker(_noaa_fetch, "rrfs-hi", 6, fields, tmp_path, False, change)


def _rotated(uv_relative: bool, grid: str = "lambert"):
    """The wind with grid-relative (0, 10) at every point, earth-relative, and the bearing of
    the grid's own columns there, worked out from the points' coordinates alone."""
    from .grib import projected_message, projected_points

    lats, lons = projected_points(grid)
    values, relative = {}, {}
    for var, number, wind in (("u10", 2, 0.0), ("v10", 3, 10.0)):
        data = projected_message((0, 2, number), 103, 10, wind, grid=grid, uv_relative=uv_relative)
        values[var], key, relative[var] = fetch.read_noaa_message(data, var, INIT, 6)
    out = fetch._earth_relative(values, relative, fetch._source_grids[key], "t")
    dlat, dlon = lats[2:] - lats[:-2], lons[2:] - lons[:-2]
    bearing = np.degrees(np.arctan2(dlon * np.cos(np.radians(lats[1:-1])), dlat))
    return out["u10"][1:-1], out["v10"][1:-1], bearing, lons[1:-1]


def test_lambert_winds_turn_with_the_grids_own_columns():
    u, v, bearing, lons = in_worker(_rotated, True)
    assert bearing[lons > -80].min() > 9 and bearing[lons < -115].max() < -9  # leaning opposite ways
    np.testing.assert_allclose(np.degrees(np.arctan2(u, v)), bearing, atol=0.1)
    np.testing.assert_allclose(np.hypot(u, v), 10, atol=1e-6)


def _keys_of_nudged_grids(grid: str) -> list[str]:
    """The weights' cache key for a message's grid with ecCodes' coordinates as they are, and one bit up and down."""
    import eccodes

    from wxtrend.regrid import grid_key

    from .grib import projected_message

    data = projected_message((0, 0, 0), 103, 2, 280.0, grid=grid)
    display, get_array, keys = CFG.product("hrrr").grid, eccodes.codes_get_array, []
    for toward in (None, np.inf, -np.inf):
        def nudged(h, key, *args):
            a = get_array(h, key, *args)
            return a if toward is None or key not in ("latitudes", "longitudes") else np.nextafter(a, toward)

        eccodes.codes_get_array = nudged
        fetch._source_grids.clear()
        _, key, _ = fetch.read_noaa_message(data, "t2m", INIT, 6)
        g = fetch._source_grids[key]
        keys.append(grid_key(g.lats, g.lons, display))
    return keys


@pytest.mark.parametrize("grid", ["lambert", "mercator"])
def test_a_last_bit_difference_in_coordinates_keeps_the_weights_key(grid):
    assert len(set(in_worker(_keys_of_nudged_grids, grid))) == 1


def test_winds_flagged_earth_relative_are_left_alone():
    u, v, *_ = in_worker(_rotated, False)
    assert np.all(u == 0) and np.all(v == 10)
    u, v, bearing, _ = in_worker(_rotated, True, "mercator")
    np.testing.assert_allclose(bearing, 0, atol=1e-6)
    np.testing.assert_allclose(u, 0, atol=1e-9)


def test_winds_on_a_grid_that_cant_be_rotated_are_refused():
    winds = {"u10": np.zeros((2, 2)), "v10": np.ones((2, 2))}
    unknown = fetch.SourceGrid(np.zeros((2, 2)), np.zeros((2, 2)), None)
    with pytest.raises(ValueError, match="can't rotate"):
        fetch._earth_relative(winds, {"u10": True, "v10": True}, unknown, "t")
    assert fetch._earth_relative(winds, {"u10": False, "v10": False}, unknown, "t") == winds
    for values, flags in (({"u10": winds["u10"]}, {"u10": True}), (winds, {"u10": True, "v10": False})):
        with pytest.raises(ValueError, match="read together"):
            fetch._earth_relative(values, flags, unknown, "t")


def _winds_on_a_rotated_grid():
    """HRDPS's grid, whose own adapter reads speed and direction instead."""
    from .grib import file_message

    values, relative = {}, {}
    for var, number in (("u10", 2), ("v10", 3)):
        data = file_message((0, 2, number), "heightAboveGround", 10, 5.0, rotated={"uvRelativeToGrid": 1})
        values[var], key, relative[var] = fetch.read_noaa_message(data, var, INIT, 6)
    assert relative == {"u10": True, "v10": True}
    fetch._earth_relative(values, relative, fetch._source_grids[key], "t")


def test_a_grid_type_with_no_known_angle_is_refused_for_winds():
    with pytest.raises(ValueError, match="can't rotate"):
        in_worker(_winds_on_a_rotated_grid)


def test_the_files_last_message_is_read_to_its_end():
    url = CFG.product("hrrr").model.file_url_for("sfc", INIT, 6)
    idx, blob = wgrib2_index([("GUST:surface:6 hour fcst:", b"a" * 5), ("TMP:850 mb:6 hour fcst:", b"b" * 7)])
    fetch._idx_session = AwsServer({url: (idx, blob)})
    try:
        got = fetch._read_idx_messages(CFG.product("hrrr"), url, {"t850": ":TMP:850 mb:", "gust": ":GUST:"}, "t")
    finally:
        fetch._idx_session = None
    assert got == {"t850": b"b" * 7, "gust": b"a" * 5}


# ------------------------------------------------------------------ per-file sources: GDPS (MSC), ICON (DWD)


class FileResponse:
    def __init__(self, status, content=b""):
        self.status_code, self.content = status, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FileServer:
    """A per-file source: whole files by URL, no index and no ranges."""

    def __init__(self, objects: dict[str, bytes]):
        self.objects, self.requests = objects, []
        self._lock = threading.Lock()

    def get(self, url, headers=None, timeout=None):
        with self._lock:  # an hour's files are read from several threads
            self.requests.append((url, (headers or {}).get("Range")))
        return FileResponse(200, self.objects[url]) if url in self.objects else FileResponse(404)


GDPS_RES = 1.5  # a coarse stand-in for GDPS's 0.15°: the adapter reads each file's grid from the file
GDPS_LON180 = (np.arange(int(360 / GDPS_RES)) * GDPS_RES + 180) % 360 - 180  # its columns, from 0°E


def _gdps_files(product, fhr: int) -> dict[str, bytes]:
    from .grib import file_message

    lat = np.linspace(-90, 90, int(180 / GDPS_RES) + 1)[:, None]  # south to north, as GDPS's run
    lon = GDPS_LON180[None, :]
    north = lat >= 45

    def f(param, tol, level, values, **kw):
        return file_message(param, tol, level, values, step=fhr, res=GDPS_RES, **kw)

    def acc(param, values):
        return f(param, "surface", None, values, stat=1, start_step=fhr - 6)  # a 6-h bucket
    by_var = {
        "t2m": f((0, 0, 0), "heightAboveGround", 2, 280.0),
        "d2m": f((0, 0, 6), "heightAboveGround", 2, 270.0),
        "u10": f((0, 2, 2), "heightAboveGround", 10, 3.0),
        "v10": f((0, 2, 3), "heightAboveGround", 10, 4.0),
        "i10fg": f((0, 2, 22), "heightAboveGround", 10, 10.0),
        "prmsl": f((0, 3, 1), "meanSea", None, 100000 + 100 * lat),  # linear in latitude
        "tp6": acc((0, 1, 8), 25.4),
        # North of 45N mostly snow; south, rain and freezing rain tie (the more impactful wins)
        "rain6": acc((0, 1, 65), np.where(north, 5.4, 12.7)),
        "sf6": acc((0, 1, 66), np.where(north, 20.0, 0.0)),
        "icep6": acc((0, 1, 68), 0.0),
        "fzra6": acc((0, 1, 67), np.where(north, 0.0, 12.7)),
        "u250": f((0, 2, 2), "isobaricInhPa", 250, 50.0),
        "v250": f((0, 2, 3), "isobaricInhPa", 250, 0.0),
        "u500": f((0, 2, 2), "isobaricInhPa", 500, 20.0),
        "v500": f((0, 2, 3), "isobaricInhPa", 500, 0.0),
        "gh500": f((0, 3, 5), "isobaricInhPa", 500, 5500 + lat),  # gpm, linear in latitude
        "t850": f((0, 0, 0), "isobaricInhPa", 850, 273.15 + 0.1 * lon),  # linear in longitude
    }
    return {product.model.var_url_for(v, INIT, fhr): data for v, data in by_var.items()}


def _gdps_fetch(tmp: Path, fields: list[str], change=None):
    import os

    os.environ["WXTREND_REGRID_CACHE"] = str(tmp / "regrid")
    product = CFG.product("gdps")
    objects = _gdps_files(product, 6)
    if change:
        change(product, objects)
    server = FileServer(objects)
    fetch._files_session = server
    out = fetch_hour(product, INIT, 6, fields, tmp)
    return out, server.requests


def test_gdps_adapter_reads_whole_files_and_regrids_them(tmp_path):
    product = CFG.product("gdps")
    out, requests = in_worker(_gdps_fetch, tmp_path, [f.id for f in product.fields])
    grid = product.grid
    lat = (grid.lat_max - grid.resolution * np.arange(grid.ny))[:, None]
    lon = (grid.lon_min + grid.resolution * np.arange(grid.nx))[None, :]
    shape = (grid.ny, grid.nx)

    np.testing.assert_allclose(out["t2m"]["temp"], 44.33, atol=0.01)
    np.testing.assert_allclose(out["d2m"]["dewpt"], 26.33, atol=0.01)
    np.testing.assert_allclose(out["wspd10"]["speed"], 5 * 1.94384, atol=1e-3)
    np.testing.assert_allclose(out["wdir10"]["dir"], 216.87, atol=0.01)  # from the southwest
    np.testing.assert_allclose(out["gust"]["gust"], 19.4384, atol=1e-3)  # the instantaneous gust (decision 16)
    # Linear in latitude and in longitude: exact after the regrid, rows the right way up although
    # GDPS runs south to north, and columns in place although it starts at 0°E
    np.testing.assert_allclose(out["mslp"]["mslp"], np.broadcast_to(1000 + lat, shape), atol=0.01)
    np.testing.assert_allclose(out["hgt500"]["hgt"], np.broadcast_to(5500 + lat, shape), atol=0.01)
    np.testing.assert_allclose(out["t850"]["temp"], np.broadcast_to(0.1 * lon, shape), atol=1e-3)
    np.testing.assert_allclose(out["precip"]["qpf"], 1.0, atol=1e-3)
    ptype, sf = out["precip"]["ptype"], out["snow"]["sf"]
    away = np.abs(lat[:, 0] - 45) > 2  # the regrid blends the 1.5° rows either side of 45N
    assert set(np.unique(ptype[(lat[:, 0] > 45) & away])) == {2}
    assert set(np.unique(ptype[(lat[:, 0] < 45) & away])) == {4}  # a tie with rain goes to freezing rain
    np.testing.assert_allclose(sf[(lat[:, 0] > 45) & away], 20 / 25.4, atol=1e-3)
    np.testing.assert_allclose(sf[(lat[:, 0] < 45) & away], 0, atol=1e-6)
    assert np.isfinite(out["vort500"]["vort"][1:-1, 1:-1]).all()

    # Each of the 17 files once, whole: no index and no byte ranges
    urls = [u for u, _ in requests]
    assert len(urls) == len(set(urls)) == 17 and not any(r for _, r in requests)
    assert all(u.startswith("https://dd.weather.gc.ca/20261009/WXO-DD/model_gdps/15km/00/006/") for u in urls)


# ------------------------------------------------------------------ HRDPS (MSC, rotated lat/lon)


def _hrdps_fetch(tmp: Path, fields: list[str], fhr: int):
    """fetch_hour on a coarse HRDPS: (bands, requests, ecCodes' own coordinates of its grid)."""
    import os

    import eccodes

    from .grib import ROTATED, file_message

    os.environ["WXTREND_REGRID_CACHE"] = str(tmp / "regrid")
    product = CFG.product("hrdps")
    shape = (ROTATED["Nj"], ROTATED["Ni"])

    def f(param, tol, level, values, **kw):
        return file_message(param, tol, level, values, step=fhr, rotated={}, **kw)

    def acc(param, values):
        return f(param, "surface", None, values, stat=1, start_step=fhr - 6)

    h = eccodes.codes_new_from_message(f((0, 0, 0), "heightAboveGround", 2, 280.0))
    lat, lon = (eccodes.codes_get_array(h, k).reshape(shape) for k in ("latitudes", "longitudes"))
    eccodes.codes_release(h)
    lon = (lon + 180) % 360 - 180
    west = lon < -95
    by_var = {
        "t2m": f((0, 0, 0), "heightAboveGround", 2, 280.0),
        "d2m": f((0, 0, 6), "heightAboveGround", 2, 270.0),
        # Every other column blows from 10 and 350 degrees: from the north, whatever is averaged
        "ws10": f((0, 2, 1), "heightAboveGround", 10, 10.0),
        "wd10": f((0, 2, 0), "heightAboveGround", 10, np.where(np.arange(shape[1]) % 2, 350.0, 10.0)[None, :]),
        "i10fg": f((0, 2, 22), "heightAboveGround", 10, 15.0),
        "prmsl": f((0, 3, 1), "meanSea", None, 100000 + 100 * lat),  # linear in true latitude
        "tp6": acc((0, 1, 8), 25.4),
        "rain6": acc((0, 1, 65), np.where(west, 5.4, 12.7)),
        "sf6": acc((0, 1, 66), np.where(west, 20.0, 0.0)),
        "icep6": acc((0, 1, 68), np.where(west, 0.0, 12.7)),  # a tie with rain
        "fzra6": acc((0, 1, 67), 0.0),
        "ws250": f((0, 2, 1), "isobaricInhPa", 250, 50.0),
        "wd250": f((0, 2, 0), "isobaricInhPa", 250, 270.0),  # from true west everywhere, on a grid that isn't
        "ws500": f((0, 2, 1), "isobaricInhPa", 500, 20.0),
        "wd500": f((0, 2, 0), "isobaricInhPa", 500, 270.0),
        "gh500": f((0, 3, 5), "isobaricInhPa", 500, 5500 + lat),
        "t850": f((0, 0, 0), "isobaricInhPa", 850, 273.15 + 0.1 * lon),  # linear in true longitude
    }
    server = FileServer({product.model.var_url_for(v, INIT, fhr): data for v, data in by_var.items()})
    fetch._files_session = server
    return fetch_hour(product, INIT, fhr, fields, tmp), server.requests, (lat, lon)


def test_hrdps_adapter_places_a_rotated_grid_and_turns_directions_into_winds(tmp_path):
    product = CFG.product("hrdps")
    # F009: an odd 3-hourly step, whose 6-h amounts run from F003
    out, requests, (slat, slon) = in_worker(_hrdps_fetch, tmp_path, [f.id for f in product.fields], 9)
    grid = product.grid
    lat = np.broadcast_to((grid.lat_max - grid.resolution * np.arange(grid.ny))[:, None], (grid.ny, grid.nx))
    lon = np.broadcast_to((grid.lon_min + grid.resolution * np.arange(grid.nx))[None, :], (grid.ny, grid.nx))
    have = np.isfinite(out["t2m"]["temp"])
    assert 0.4 < have.mean() < 0.6 and have[0].all() and not have[lat < 27].any()  # the northern half only
    for fid, bands in out.items():  # every band is missing at the same points (vorticity also beside them)
        for v in bands.values():
            assert np.isnan(v[~have]).all() and (fid == "vort500" or np.isfinite(v[have]).all()), fid

    # Linear in true latitude and longitude: exact after the regrid, so every point is where ecCodes puts it
    np.testing.assert_allclose(out["mslp"]["mslp"][have], 1000 + lat[have], atol=0.01)
    np.testing.assert_allclose(out["hgt500"]["hgt"][have], 5500 + lat[have], atol=0.01)
    np.testing.assert_allclose(out["t850"]["temp"][have], 0.1 * lon[have], atol=1e-3)
    # Directions are from true north, so the grid's turn (up to 40 degrees here) leaves them alone
    np.testing.assert_allclose(out["wspd250"]["speed"][have], 50 * 1.94384, atol=1e-3)
    np.testing.assert_allclose(out["wdir250"]["dir"][have], 270, atol=1e-3)
    # u and v are averaged, not directions: between 350 and 10 is 0, never 180, and never faster than either
    d10, s10 = out["wdir10"]["dir"][have], out["wspd10"]["speed"][have]
    assert (np.minimum(d10, 360 - d10) <= 10.01).all() and (np.minimum(d10, 360 - d10) < 1).any()
    assert s10.max() <= 10 * 1.94384 + 1e-3 and s10.min() == pytest.approx(10 * 1.94384 * np.cos(np.radians(10)), abs=1e-3)
    np.testing.assert_allclose(out["gust"]["gust"][have], 15 * 1.94384, atol=1e-3)
    np.testing.assert_allclose(out["precip"]["qpf"][have], 1.0, atol=1e-3)
    ptype, sf = out["precip"]["ptype"], out["snow"]["sf"]
    west, east = have & (lon < -96), have & (lon > -94)
    assert set(np.unique(ptype[west])) == {2} and set(np.unique(ptype[east])) == {3}
    np.testing.assert_allclose(sf[west], 20 / 25.4, atol=1e-3)
    np.testing.assert_allclose(sf[east], 0, atol=1e-6)

    # Each of the 17 files once: the plain model output, never the post-processed WEonG
    urls = [u for u, _ in requests]
    assert len(urls) == len(set(urls)) == 17
    assert all("/model_hrdps/continental/2.5km/00/009/20261009T00Z_MSC_HRDPS_" in u for u in urls)

    # The coordinates themselves, against ecCodes'
    mine = fetch.unrotate(-12.3, 16.7, 59, 345.18, 402.18, 115, -36.08852, 245.305142)
    np.testing.assert_allclose(mine[0], slat, atol=2e-5)
    np.testing.assert_allclose(mine[1], slon, atol=3e-5)


def test_unrotate_by_hand():
    # The south pole of the rotated grid at 30S on the Greenwich meridian: its equator is tilted 60 degrees
    lat, lon = fetch.unrotate(-90, 90, 3, 0, 90, 2, -30.0, 0.0)
    # Rows: rotated south pole (30S, 0E), equator, north pole (30N, 180E)
    assert lat[0].tolist() == [-30, -30] and lon[0].tolist() == [0, 0]
    assert lat[2].tolist() == [30, 30] and np.abs(lon[2]).tolist() == [180, 180]
    # On its equator: (0, 0) is 90 degrees north of that pole, at 60N 0E, and (0, 90E) lies on the
    # axis the tilt turns about, so it doesn't move
    assert lat[1].tolist() == [60, 0] and lon[1].tolist() == [0, 90]


def _read_turned():
    from .grib import file_message

    data = file_message((0, 0, 0), "heightAboveGround", 2, 280.0, rotated={"angleOfRotationInDegrees": 10})
    fetch.read_file_message(data, "t2m", INIT, 6)


def test_a_grid_turned_about_its_pole_is_refused():
    with pytest.raises(ValueError, match="turned 10"):
        in_worker(_read_turned)


# ------------------------------------------------------------------ per-file checks


def _swap_t2m_for_dew_point(product, objects):
    objects[product.model.var_url_for("t2m", INIT, 6)] = objects[product.model.var_url_for("d2m", INIT, 6)]


def _drop_snow(product, objects):
    del objects[product.model.var_url_for("sf6", INIT, 6)]


def _coarser_t2m(product, objects):
    from .grib import file_message

    objects[product.model.var_url_for("t2m", INIT, 6)] = file_message((0, 0, 0), "heightAboveGround", 2, 280.0, res=3.0)


def test_gdps_adapter_checks_each_file_holds_its_variable(tmp_path):
    with pytest.raises(ValueError, match=r"the file for t2m holds another message: parameter \(0, 0, 6\)"):
        in_worker(_gdps_fetch, tmp_path, ["t2m"], _swap_t2m_for_dew_point)


def test_gdps_adapter_reports_a_missing_file_as_not_published(tmp_path):
    with pytest.raises(fetch.NotPublished, match="Snow-Accum6h_Sfc"):
        in_worker(_gdps_fetch, tmp_path, ["snow"], _drop_snow)


def test_an_hours_files_must_share_one_grid(tmp_path):
    with pytest.raises(UpstreamMissing, match="on another grid than the hour's other files"):
        in_worker(_gdps_fetch, tmp_path, ["t2m", "d2m"], _coarser_t2m)


def _read_file(var: str, step: int, kw: dict, twice: bool = False):
    """read_file_message on one synthetic message: (number of NaNs, values' max), or the error."""
    from .grib import file_message

    data = file_message(*kw.pop("key"), **kw)
    try:
        values, _ = fetch.read_file_message(data + data if twice else data, var, INIT, step, var)
    except (ValueError, UpstreamMissing) as e:
        return f"{type(e).__name__}: {e}"
    return int(np.isnan(values).sum()), float(np.nanmax(values))


@pytest.mark.parametrize("var, step, kw, error", [
    # GDPS's running total (0-12) where its 6-h bucket (6-12) is wanted: the same parameter
    ("tp6", 12, {"key": ((0, 1, 8), "surface", None, 1.0), "step": 12, "stat": 1, "start_step": 0},
     "accum over 0-12 h, not accum over 6-12 h (6h)"),
    # ICON's totals run from T0
    ("tp", 12, {"key": ((0, 1, 52), "surface", None, 1.0), "step": 12, "stat": 1, "start_step": 6, "uuid": "a" * 32,
                "cells": 10}, "accum over 6-12 h, not accum over 0-12 h (since_t0)"),
    # ICON's gust is the last hour's maximum
    ("vmax10", 6, {"key": ((0, 2, 22), "heightAboveGround", 10, 1.0), "step": 6, "stat": 2, "start_step": 0,
                   "uuid": "a" * 32, "cells": 10}, "max over 0-6 h, not max over 5-6 h (last_hour)"),
    # Another hour's file, or another run's
    ("t2m", 12, {"key": ((0, 0, 0), "heightAboveGround", 2, 280.0), "step": 6},
     "instant over 6-6 h, not instant over 12-12 h (instant)"),
    ("t2m", 6, {"key": ((0, 0, 0), "heightAboveGround", 2, 280.0), "step": 6, "run": (20261008, 1200)},
     "from the run 20261008 1200, not 20261009 0000"),
])
def test_per_file_messages_must_cover_the_window_and_run_asked_for(var, step, kw, error):
    got = in_worker(_read_file, var, step, kw)
    assert isinstance(got, str) and got.startswith("ValueError") and error in got, got


def test_a_file_with_two_messages_is_refused():
    got = in_worker(_read_file, "t2m", 6, {"key": ((0, 0, 0), "heightAboveGround", 2, 280.0), "step": 6}, True)
    assert got.startswith("UpstreamMissing") and "expected one GRIB2 message" in got


def test_missing_values_become_nan():
    lat = np.linspace(-90, 90, int(180 / GDPS_RES) + 1)[:, None]
    nans, top = in_worker(_read_file, "t2m", 6, {"key": ((0, 0, 0), "heightAboveGround", 2, np.where(lat > 0, 9999.0, 280.0)),
                                                 "step": 6, "missing": 9999.0})
    assert nans == 60 * 240 and top == pytest.approx(280.0)  # the 60 rows north of the equator, 240 columns each


ICON_UUID = "a27b8de618c411e4820ab5b098c6a5c0"


def _icon_server(product, uuid_of_coords: str = ICON_UUID, grid_runs: tuple[int, ...] = (0,),
                 coord_cells: int | None = None) -> FileServer:
    """ICON's files for hours 6 and 12, and its grid files from the runs ``grid_runs`` hours from INIT."""
    from datetime import timedelta

    from .grib import file_message
    from .test_regrid import fibonacci_points

    clat, clon = fibonacci_points(1.0)  # scattered cells, as ICON's icosahedral grid has
    north = clat >= 45

    def f(param, tol, level, values, fhr, uuid=ICON_UUID, cells=clat.size, **kw):
        return file_message(param, tol, level, values, step=fhr, uuid=uuid, cells=cells, **kw)

    def total(param, values, fhr):  # a running total since T0
        return f(param, "surface", None, values, fhr, stat=1, start_step=0)
    objects = {}
    n = coord_cells or clat.size
    for hours in grid_runs:
        run = INIT + timedelta(hours=hours)
        date = (int(f"{run:%Y%m%d}"), int(f"{run:%H}00"))
        objects[product.model.grid_url_for("clat", run)] = f((0, 191, 1), "surface", None, clat[:n], 0, uuid_of_coords, n, run=date)
        objects[product.model.grid_url_for("clon", run)] = f((0, 191, 2), "surface", None, clon[:n], 0, uuid_of_coords, n, run=date)
    for fhr, tp, gsp, con in ((6, 2.0, 1.0, 0.0), (12, 27.4, np.where(north, 16.0, 1.0), np.where(north, 3.0, 0.0))):
        by_var = {
            "t2m": f((0, 0, 0), "heightAboveGround", 2, 280.0, fhr),
            "d2m": f((0, 0, 6), "heightAboveGround", 2, 270.0, fhr),
            "u10": f((0, 2, 2), "heightAboveGround", 10, 3.0, fhr),
            "v10": f((0, 2, 3), "heightAboveGround", 10, 4.0, fhr),
            "vmax10": f((0, 2, 22), "heightAboveGround", 10, 10.0, fhr, stat=2),  # the last hour's maximum
            "prmsl": f((0, 3, 1), "meanSea", None, 100000 + 100 * clat, fhr),
            "tp": total((0, 1, 52), tp, fhr),
            "snow_gsp": total((0, 1, 56), gsp, fhr),
            "snow_con": total((0, 1, 55), con, fhr),
            "u250": f((0, 2, 2), "isobaricInhPa", 250, 50.0, fhr),
            "v250": f((0, 2, 3), "isobaricInhPa", 250, 0.0, fhr),
            "u500": f((0, 2, 2), "isobaricInhPa", 500, 20.0, fhr),
            "v500": f((0, 2, 3), "isobaricInhPa", 500, 0.0, fhr),
            "z500": f((0, 3, 4), "isobaricInhPa", 500, 9.80665 * (5500 + clat), fhr),  # geopotential
            "t850": f((0, 0, 0), "isobaricInhPa", 850, 273.15 + 0.1 * clon, fhr),  # linear in longitude
        }
        objects.update({product.model.var_url_for(v, INIT, fhr): data for v, data in by_var.items()})
    return FileServer(objects)


def _icon_fetch(tmp: Path, fields: list[str], times: int = 1, uuid_of_coords: str = ICON_UUID,
                grid_runs: tuple[int, ...] = (0,), coord_cells: int | None = None):
    import os

    os.environ["WXTREND_REGRID_CACHE"] = str(tmp / "regrid")
    product = CFG.product("icon")
    server = _icon_server(product, uuid_of_coords, grid_runs, coord_cells)
    fetch._files_session = server
    try:
        for _ in range(times):
            out = fetch_hour(product, INIT, 12, fields, tmp)
    except UpstreamMissing as e:
        return f"{type(e).__name__}: {e}", server.requests, []
    return out, server.requests, sorted(p.name for p in (tmp / "regrid").iterdir())


def _icon_grid_file(url: str) -> bool:
    return "/CLAT/" in url or "/CLON/" in url


def test_icon_adapter_regrids_cells_and_differences_totals(tmp_path):
    product = CFG.product("icon")
    out, requests, cached = in_worker(_icon_fetch, tmp_path, [f.id for f in product.fields])
    grid = product.grid
    lat = (grid.lat_max - grid.resolution * np.arange(grid.ny))[:, None]
    lon = (grid.lon_min + grid.resolution * np.arange(grid.nx))[None, :]
    shape = (grid.ny, grid.nx)

    np.testing.assert_allclose(out["t2m"]["temp"], 44.33, atol=0.01)
    np.testing.assert_allclose(out["wspd10"]["speed"], 5 * 1.94384, atol=1e-3)
    np.testing.assert_allclose(out["gust"]["gust"], 19.4384, atol=1e-3)
    # Geopotential / g, and fields linear in latitude or longitude: exact after the barycentric
    # regrid, so each cell landed where clat and clon put it
    np.testing.assert_allclose(out["hgt500"]["hgt"], np.broadcast_to(5500 + lat, shape), atol=0.01)
    np.testing.assert_allclose(out["mslp"]["mslp"], np.broadcast_to(1000 + lat, shape), atol=0.01)
    np.testing.assert_allclose(out["t850"]["temp"], np.broadcast_to(0.1 * lon, shape), atol=1e-3)
    np.testing.assert_allclose(out["precip"]["qpf"], 1.0, atol=1e-3)  # (27.4 - 2) mm
    away = np.abs(lat[:, 0] - 45) > 2
    # North: (16 - 1) + (3 - 0) = 18 mm of snow in 25.4 mm, a share over half
    np.testing.assert_allclose(out["snow"]["sf"][(lat[:, 0] > 45) & away], 18 / 25.4, atol=1e-3)
    assert set(np.unique(out["precip"]["ptype"][(lat[:, 0] > 45) & away])) == {2}
    np.testing.assert_allclose(out["snow"]["sf"][(lat[:, 0] < 45) & away], 0, atol=1e-6)
    assert set(np.unique(out["precip"]["ptype"][(lat[:, 0] < 45) & away])) == {1}

    # The hour's 15 files and the f-6 totals (3), then the grid's coordinates once
    urls = [u for u, _ in requests]
    assert len(urls) == len(set(urls)) == 15 + 3 + 2
    assert sum("/PT006H00M." in u for u in urls) == 3 and sum(map(_icon_grid_file, urls)) == 2
    assert f"icon-grid-{ICON_UUID}.npz" in cached and any(c.startswith("na025-") for c in cached)


def test_icon_coordinates_are_read_once_per_grid(tmp_path):
    _, requests, _ = in_worker(_icon_fetch, tmp_path, ["t2m"], 2)
    assert sum(_icon_grid_file(u) for u, _ in requests) == 2  # two hours, one grid: clat and clon once
    # A new process finds them in the cache beside the regrid weights
    _, requests, _ = in_worker(_icon_fetch, tmp_path, ["t2m"])
    assert not any(_icon_grid_file(u) for u, _ in requests)


def test_icon_coordinates_come_from_a_later_run_once_the_runs_own_are_gone(tmp_path):
    # DWD keeps about a day of runs; if a run's grid files go first, the run 24 h on has them
    out, requests, _ = in_worker(_icon_fetch, tmp_path, ["t2m"], 1, ICON_UUID, (24,))
    assert out["t2m"]["temp"].shape == (CFG.product("icon").grid.ny, CFG.product("icon").grid.nx)
    clat = [u for u, _ in requests if "/CLAT/" in u]
    assert [u.split("/r/")[1].split("/")[0] for u in clat] == [  # its own, gone; then the next day's
        "2026-10-09T00%3A00", "2026-10-10T00%3A00"]


@pytest.mark.parametrize("uuid_of_coords, grid_runs, expected", [
    ("0" * 32, (0,), "no clat for the fields' grid a27b8de618c411e4820ab5b098c6a5c0; runs tried: 2026100900 (grid 0000"),
    (ICON_UUID, (), "no clat for the fields' grid a27b8de618c411e4820ab5b098c6a5c0; runs tried: 2026100900 (none), "
                    "2026101000 (none), 2026100912 (none), 2026100812 (none)"),
])
def test_icon_coordinates_that_cant_be_found_are_a_retryable_failure(tmp_path, uuid_of_coords, grid_runs, expected):
    # Not NotPublished: that would count every hour as "not at the source" and leave the job green
    got, _, _ = in_worker(_icon_fetch, tmp_path, ["t2m"], 1, uuid_of_coords, grid_runs)
    assert got.startswith("UpstreamMissing: ") and expected in got, got


def test_icon_coordinates_must_number_the_fields_cells(tmp_path):
    got, _, _ = in_worker(_icon_fetch, tmp_path, ["t2m"], 1, ICON_UUID, (0,), 1000)
    assert got.startswith("UpstreamMissing: ") and "has 1000 cells, the fields 41252" in got, got


# ------------------------------------------------------------------ throttling


class Throttled(BaseHTTPRequestHandler):
    """503 SlowDown twice, then the body."""

    calls = 0

    def do_GET(self):
        Throttled.calls += 1
        if Throttled.calls <= 2:
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


def test_session_backs_off_on_slowdown_and_does_not_retry_404():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Throttled)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/x"
        s = retrying_session(attempts=4, backoff=0.01)
        r = s.get(url, timeout=5)
        assert (r.status_code, r.content, Throttled.calls) == (200, b"ok", 3)
        assert s.head(url, timeout=5).status_code == 404
    finally:
        server.shutdown()


def test_paced_session_spaces_requests():
    from wxtrend.net import PacedSession, paced_session

    t = [0.0]
    slept = []

    def sleep(d):
        slept.append(round(d, 6))
        t[0] += d

    class Inner:
        def get(self, url, **kw):
            return url

    s = PacedSession(Inner(), 4.0, clock=lambda: t[0], sleep=sleep)
    assert [s.get(f"u{i}") for i in range(3)] == ["u0", "u1", "u2"]
    assert slept == [4.0, 4.0]  # the first goes at once
    t[0] += 10  # idle longer than the interval: no wait
    s.get("u3")
    assert slept == [4.0, 4.0]
    # 60 requests a minute over 4 workers: each worker sends one every 4 s
    assert paced_session(60, workers=4).interval == 4.0


def test_fetch_messages_survives_merged_and_reordered_parts():
    blob = bytes(range(256)) * 4
    spans = [(10, 5), (300, 20), (900, None)]
    want = [blob[10:15], blob[300:320], blob[900:]]
    assert fetch_messages(FakeNomads({"https://x/f.grib2": ("", blob)}), "https://x/f.grib2", spans, "t") == want
    merged = FakeNomads({"https://x/f.grib2": ("", blob)}, apache_merge=True)
    assert fetch_messages(merged, "https://x/f.grib2", spans, "t") == want


def test_fetch_messages_refuses_a_truncated_part():
    class Short(FakeNomads):
        def get(self, url, headers=None, timeout=None, stream=False):
            r = super().get(url, headers, timeout, stream)
            r.content = r.content[:-3]
            r.headers["Content-Range"] = "bytes 10-16/1024"
            return r

    blob = bytes(range(256)) * 4
    with pytest.raises(UpstreamMissing, match="truncated"):
        fetch_messages(Short({"https://x/f.grib2": ("", blob)}), "https://x/f.grib2", [(10, 10)], "t")
