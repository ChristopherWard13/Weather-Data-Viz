"""Load and validate the shared configuration in ``config/`` at the repository root.

    config/site.json         map projection, view settings, pipeline settings
    config/fields.json       the canonical field catalog: labels, bands, encodings
    config/grids.json        display grids
    config/models/<id>.json  one model: source, cycles, hours, lags, the fields it
                             provides (with their GRIB search strings for Herbie
                             and NOMADS sources), its products

A **product** is a model on one display grid. It is the unit the pipeline
fetches and the site shows. The frontend bundles the same files, so every
tunable lives in one place. Derived quantities (retention window, fetch range)
are computed here rather than stored, so they can never disagree with the lags
they come from.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG_DIR = REPO_ROOT / "config"

DTYPES = {"uint8": 255, "uint16": 65535}

# How a model's files are fetched (see fetch.py):
#   herbie          Herbie reads a wgrib2-style .idx; each field has a search regex
#   ecmwf_opendata  ECMWF open data: an eccodes .index (JSON lines) next to each
#                   GRIB2 file; messages are picked from catalog.py's recipes
#   nomads          NCEP's NOMADS server: one or more GRIB2 files per hour, each
#                   with a wgrib2 .idx; each field names its file and a search
#                   regex. Requests are paced to stay inside NOMADS's rate limit
#   noaa_idx        NOAA files with a wgrib2 .idx on any host (HRRR, RRFS): the
#                   model names one message per GRIB variable (its file and a
#                   search regex), so recipes can read other steps of the run.
#                   Files on NOMADS are paced and read in one multi-range GET;
#                   elsewhere (AWS) each merged byte range is its own request
#   msc_files       MSC's Datamart (GDPS, HRDPS): one GRIB2 file per variable and hour,
#                   no index; the model maps each variable to its file
#   dwd_icon        DWD's open data (ICON): as msc_files, but each file is on
#                   ICON's icosahedral grid, whose cell coordinates come from
#                   the run's clat/clon files
ADAPTERS = ("herbie", "ecmwf_opendata", "nomads", "noaa_idx", "msc_files", "dwd_icon")
SEARCH_ADAPTERS = ("herbie", "nomads")  # fields carry a wgrib2 .idx search regex
FILE_ADAPTERS = ("msc_files", "dwd_icon")  # one file per variable and hour
IDX_FILE_ADAPTERS = ("nomads", "noaa_idx")  # an hour is one or more GRIB2 files, each with an .idx

NOMADS_HOST = "nomads.ncep.noaa.gov"

# What the private archive keeps of each run (see archive.py): "full" is every
# frame, for sources that keep runs less than a year; "f000" is the analysis
# hour only, for sources with a long archive of their own.
# A product may instead list field ids: every frame of those fields and nothing
# else, for a model whose fields come from sources with different retention.
ARCHIVE_MODES = ("full", "f000")

# What a model's "products" entry may hold. "regions" is the site's
# (web/src/config.ts checks it); a misspelled key is refused, not ignored.
# "files" is for noaa_idx models whose products read different files (RRFS's
# mainland and Hawaii): it replaces the source's files for that product.
PRODUCT_KEYS = {"grid", "regrid", "archive", "nodata", "regions", "files"}

_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")  # field and grid ids
_PRODUCT_ID_RE = re.compile(r"^[a-z][a-z0-9-]*$")  # model and product ids, e.g. nam-conus


class ConfigError(ValueError):
    pass


def on_nomads(url: str) -> bool:
    """Whether a file is on NOMADS, which limits requests a minute: its files are paced,
    read in one multi-range GET, and checked by directory listing."""
    return urlsplit(url).hostname == NOMADS_HOST


def run_total(fhr: int) -> str:
    """The window of a running total at ``fhr`` as wgrib2 words it: "0-6 hour", but
    "0-1 day" at whole days (F024, F048, ...)."""
    return f"0-{fhr // 24} day" if fhr % 24 == 0 else f"0-{fhr} hour"


@dataclass(frozen=True)
class Grid:
    """A regular lat/lon display grid. Rows run north to south, columns west to east."""

    id: str
    lat_min: float
    lat_max: float
    lon_min: float
    lon_max: float
    resolution: float

    @property
    def nx(self) -> int:
        return _steps(self.lon_max - self.lon_min, self.resolution) + 1

    @property
    def ny(self) -> int:
        return _steps(self.lat_max - self.lat_min, self.resolution) + 1


@dataclass(frozen=True)
class Band:
    """One stored layer: value = stored * scale + offset (in ``units``)."""

    name: str
    units: str
    dtype: str
    scale: float
    offset: float
    wrap: float | None = None  # e.g. 360 for directions: stored modulo, never clipped
    categories: tuple[str, ...] | None = None
    nodata: int | None = None  # the dtype's top value, reserved for missing samples

    @property
    def max_stored(self) -> int:
        """Largest stored value of a valid sample (one below ``nodata`` if the band has it)."""
        top = DTYPES[self.dtype]
        return top - 1 if self.nodata is not None else top

    @property
    def itemsize(self) -> int:
        return 1 if self.dtype == "uint8" else 2

    def with_nodata(self) -> Band:
        """This band with the dtype's top value reserved for missing samples.

        A wrapped band that uses every code (directions, 360/256°) gets one step
        fewer to free it (360/255°). The catalog's own band is left as it is: this
        is for products whose source doesn't fill their display grid."""
        if self.nodata is not None:
            return self
        top = DTYPES[self.dtype]
        full = self.wrap is not None and round(self.wrap / self.scale) > top
        return replace(self, nodata=top, scale=self.wrap / top if full else self.scale)

    def manifest(self) -> dict:
        out = {"name": self.name, "units": self.units, "dtype": self.dtype, "scale": self.scale, "offset": self.offset}
        if self.wrap is not None:
            out["wrap"] = self.wrap
        if self.categories is not None:
            out["categories"] = list(self.categories)
        if self.nodata is not None:
            out["nodata"] = self.nodata
        return out


@dataclass(frozen=True)
class FieldSpec:
    """A group of bands fetched together and stored in one file per hour.

    The label and bands come from the catalog; the search string and first
    hour come from the model that provides the field.
    """

    id: str
    label: str
    search: str | None  # .idx regex template; {f} = forecast hour, {a} = f - step (bucket start)
    min_fhr: int
    bands: tuple[Band, ...]
    file: str | None = None  # NOMADS sources: which of the model's files holds the field

    def search_for(self, fhr: int, step: int) -> str:
        if self.search is None:
            raise ValueError(f"{self.id} has no search string (only Herbie sources use one)")
        return self.search.format(f=fhr, a=fhr - step)

    def frame_bytes(self, nx: int, ny: int) -> int:
        return sum(b.itemsize for b in self.bands) * nx * ny


@dataclass(frozen=True)
class Model:
    """A forecast model and where its files are published."""

    id: str
    name: str  # display name, e.g. "GFS"
    adapter: str  # one of ADAPTERS
    index_url: str  # template for one hour's index file: {init:%Y%m%d}, {fhr}, {fhr:03d}, ...
    herbie_model: str | None = None  # Herbie's model template, e.g. "gfs"
    herbie_product: str | None = None  # Herbie's product, e.g. "pgrb2.0p25"
    herbie_member: str | None = None  # Herbie's ensemble member, e.g. "avg" (the GEFS mean)
    source: str | None = None  # Herbie source to fetch from, e.g. "aws"
    max_connections: int | None = None  # cap on concurrent requests to the source (None: no cap)
    files: tuple[tuple[str, str], ...] = ()  # IDX_FILE_ADAPTERS: (kind, GRIB2 URL template) per file of an hour
    # noaa_idx: (variable, file kind, .idx regex template) of the one message
    # holding each catalog.NOAA_KEYS variable. {f} is the hour of the file being
    # read, {total} the wording of a running total there (run_total).
    messages: tuple[tuple[str, str, str], ...] = ()
    requests_per_minute: int | None = None  # cap on requests to the source across all workers
    # ECMWF ensemble: (last step, index URL template) of each file holding the
    # ensemble's own mean ("em"), first match wins; and the number of perturbed
    # members whose mean the pipeline takes
    mean_files: tuple[tuple[int, str], ...] = ()
    members: int | None = None
    # Herbie sources with members to average (GEFS): one member's GRIB2 file,
    # with {member} for its name (p01, p02, ...) beside {init} and {fhr}. Each
    # file has a wgrib2 .idx beside it.
    member_url: str | None = None
    # False for models with no precipitation type (AIGFS, AIGEFS, HGEFS): their
    # recipes write type 5, "unspecified", and the site shows the untyped legend
    precip_type: bool = True
    # Per-file sources (FILE_ADAPTERS): every file's URL, with {file} for the
    # variable's own part, and that part per FILE_KEYS variable (both may use
    # {init:...} and {fhr}). The first variable must exist at every hour: its
    # file stands in for the hour where one URL is needed (index_url).
    file_url: str | None = None
    variables: tuple[tuple[str, str], ...] = ()
    # ICON: the {file} parts of the run's cell latitudes and longitudes
    grid_files: tuple[tuple[str, str], ...] = ()

    def index_url_for(self, init: datetime, fhr: int) -> str:
        """Where the hour's (first) index is published; it existing means the hour is posted.
        Per-file sources have no index: their first variable's file stands in (cycles.py
        checks every needed file for completeness)."""
        if self.variables:
            return self.var_url_for(self.variables[0][0], init, fhr)
        return self.index_url.format(init=init, fhr=fhr)

    def index_urls_for(self, init: datetime, fhr: int) -> list[str]:
        """Every index the hour needs: NOMADS models and RRFS split an hour across files, and the
        ECMWF ensemble's hours also need the file with ECMWF's mean for that step."""
        if self.files:
            return [self.file_url_for(kind, init, fhr) + ".idx" for kind, _ in self.files]
        if self.mean_files:
            return [self.index_url_for(init, fhr), self.mean_index_url_for(init, fhr)]
        return [self.index_url_for(init, fhr)]

    def mean_index_url_for(self, init: datetime, step: int) -> str:
        """The index of the file holding the ensemble's own mean at ``step``."""
        for last, template in self.mean_files:
            if step <= last:
                return template.format(init=init, fhr=step)
        raise ValueError(f"{self.id}: no mean file covers step {step}")

    def file_url_for(self, kind: str, init: datetime, fhr: int) -> str:
        return dict(self.files)[kind].format(init=init, fhr=fhr)

    def message_for(self, var: str, fhr: int) -> tuple[str, str]:
        """noaa_idx sources: (file kind, .idx regex) of the message holding ``var`` in hour ``fhr``'s files."""
        for name, kind, search in self.messages:
            if name == var:
                return kind, search.format(f=fhr, total=run_total(fhr))
        raise KeyError(f"{self.id}: no message for variable {var!r} in source.messages")

    def var_url_for(self, var: str, init: datetime, fhr: int) -> str:
        """Per-file sources: the file holding ``catalog.FILE_KEYS`` variable ``var`` at hour ``fhr``."""
        try:
            part = dict(self.variables)[var]
        except KeyError:
            raise KeyError(f"{self.id}: no file for variable {var!r} in source.variables") from None
        return self._file_url(part, init, fhr)

    def grid_url_for(self, name: str, init: datetime) -> str:
        """ICON: the run's file of cell latitudes (``clat``) or longitudes (``clon``)."""
        return self._file_url(dict(self.grid_files)[name], init, 0)

    def _file_url(self, part: str, init: datetime, fhr: int) -> str:
        if self.file_url is None:
            raise ValueError(f"{self.id}: no file_url (only per-file sources have one)")
        return self.file_url.format(init=init, fhr=fhr, file=part.format(init=init, fhr=fhr))

    @property
    def member_names(self) -> list[str]:
        """GEFS's perturbed members' file names, p01, p02, ... The control (c00) is left
        out, as GEFS's own mean (geavg) leaves it out: checked 2026-10-13 on 00Z
        2026-10-12 APCP, where the 30 members' mean matches geavg to its packing
        (0.05 mm at most) and adding the control makes points differ by up to 4.4 mm."""
        return [f"p{n:02d}" for n in range(1, (self.members or 0) + 1)]

    def member_url_for(self, member: str, init: datetime, fhr: int) -> str:
        if self.member_url is None:
            raise ValueError(f"{self.id}: no member_url")
        return self.member_url.format(member=member, init=init, fhr=fhr)


@dataclass(frozen=True)
class Product:
    """A model on one display grid: what the pipeline fetches and the site shows."""

    id: str
    model: Model
    grid: Grid
    cycle_interval_hours: int
    fhr_min: int
    fhr_max: int  # last displayed hour
    fhr_step: int
    model_max: int  # last hour the model outputs
    lags: tuple[int, ...]
    default_lag: int
    fields: tuple[FieldSpec, ...]  # catalog order, only the fields the model provides
    lookback_cycles: int
    workers: int
    retries: int
    regrid: bool = False  # the source isn't on the display grid's spacing: regrid.py instead of a crop
    archive: str | tuple[str, ...] = "f000"  # one of ARCHIVE_MODES, or the only fields to keep, whole
    nodata: bool = False  # the source doesn't fill the display grid: every band can hold missing samples

    @property
    def max_lag(self) -> int:
        return max(self.lags)

    @property
    def retained_runs(self) -> int:
        """Current run plus enough older runs to reach the longest lag."""
        return 1 + self.max_lag // self.cycle_interval_hours

    @property
    def display_hours(self) -> list[int]:
        return list(range(self.fhr_min, self.fhr_max + 1, self.fhr_step))

    @property
    def fetch_hours(self) -> list[int]:
        """Hours each run must provide.

        A run is shown as "current" for ``fhr_min..fhr_max`` and used as the
        older comparison run at ``f + L``, so it needs hours out to
        ``fhr_max + max_lag``, but never past the model's last hour. Showing a
        model's full range makes the two equal; comparisons that would need an
        hour past the older run's end are "unavailable".
        """
        last = min(self.fhr_max + self.max_lag, self.model_max)
        return list(range(self.fhr_min, last + 1, self.fhr_step))

    def field(self, field_id: str) -> FieldSpec:
        for f in self.fields:
            if f.id == field_id:
                return f
        raise KeyError(field_id)

    def fields_for_hour(self, fhr: int) -> list[FieldSpec]:
        """Fields that exist at this hour (accumulations start after F000)."""
        return [f for f in self.fields if fhr >= f.min_fhr]

    def search_for(self, fhr: int, field_ids: list[str] | None = None) -> str:
        """One regex selecting every needed GRIB message for this hour (Herbie sources)."""
        fields = [f for f in self.fields_for_hour(fhr) if field_ids is None or f.id in field_ids]
        return "|".join(f.search_for(fhr, self.fhr_step) for f in fields)

    def searches_by_file(self, fhr: int, field_ids: list[str] | None = None) -> dict[str, str]:
        """{file kind: regex} for this hour's needed messages (NOMADS sources), in the model's file order."""
        fields = [f for f in self.fields_for_hour(fhr) if field_ids is None or f.id in field_ids]
        out = {}
        for kind, _ in self.model.files:
            parts = [f.search_for(fhr, self.fhr_step) for f in fields if f.file == kind]
            if parts:
                out[kind] = "|".join(dict.fromkeys(parts))  # wind speed and direction share a regex
        return out


@dataclass(frozen=True)
class Config:
    """Everything under ``config/`` that the pipeline uses."""

    grids: dict[str, Grid]
    models: dict[str, Model]
    products: dict[str, Product]

    def product(self, product_id: str) -> Product:
        try:
            return self.products[product_id]
        except KeyError:
            raise ConfigError(f"unknown product {product_id!r}; configured: {', '.join(self.products)}") from None


def _steps(span: float, res: float) -> int:
    n = span / res
    if abs(n - round(n)) > 1e-6:
        raise ConfigError(f"span {span} is not a multiple of resolution {res}")
    return int(round(n))


def load_config(path: str | os.PathLike | None = None) -> Config:
    """Load the config directory (default: ``config/`` at the repo root, or $WXTREND_CONFIG)."""
    root = Path(path or os.environ.get("WXTREND_CONFIG") or DEFAULT_CONFIG_DIR)
    return parse_config(read_config(root))


def read_config(root: Path) -> dict:
    """The config files as one dict: ``{site, fields, grids, models: {id: model}}``."""

    def load(p: Path) -> dict:
        with open(p) as f:
            return json.load(f)

    return {
        "site": load(root / "site.json"),
        "fields": load(root / "fields.json"),
        "grids": load(root / "grids.json"),
        "models": {p.stem: load(p) for p in sorted((root / "models").glob("*.json"))},
    }


def _band(raw: dict) -> Band:
    cats = raw.get("categories")
    return Band(
        name=raw["name"],
        units=raw["units"],
        dtype=raw["dtype"],
        scale=float(raw["scale"]),
        offset=float(raw["offset"]),
        wrap=float(raw["wrap"]) if raw.get("wrap") is not None else None,
        categories=tuple(cats) if cats is not None else None,
        nodata=int(raw["nodata"]) if raw.get("nodata") is not None else None,
    )


def parse_config(raw: dict) -> Config:
    try:
        pipeline = raw["site"]["pipeline"]
        catalog = {fid: (f["label"], tuple(_band(b) for b in f["bands"])) for fid, f in raw["fields"].items()}
        grids = {
            gid: Grid(
                id=gid,
                lat_min=float(g["lat_min"]),
                lat_max=float(g["lat_max"]),
                lon_min=float(g["lon_min"]),
                lon_max=float(g["lon_max"]),
                resolution=float(g["resolution_deg"]),
            )
            for gid, g in raw["grids"].items()
        }
        models: dict[str, Model] = {}
        products: dict[str, Product] = {}
        for mid, m in raw["models"].items():
            src = m["source"]
            if src["adapter"] not in ADAPTERS:
                raise ConfigError(f"model {mid}: adapter must be one of {ADAPTERS}")
            herbie = src["adapter"] == "herbie"
            split = src["adapter"] in IDX_FILE_ADAPTERS
            noaa_idx = src["adapter"] == "noaa_idx"
            files = tuple(src["files"].items()) if split else ()
            mean_files = tuple(sorted((int(k), v) for k, v in src.get("mean_index_urls", {}).items()))
            if mean_files and src["adapter"] != "ecmwf_opendata":
                raise ConfigError(f"model {mid}: only ECMWF open-data sources take mean_index_urls")
            if "member_url" in src and not (herbie and "members" in src):
                raise ConfigError(f"model {mid}: member_url is for Herbie sources, beside \"members\"")
            if split and not files:
                raise ConfigError(f"model {mid}: a {'NOMADS' if not noaa_idx else 'noaa_idx'} source needs at least one file")
            if noaa_idx != ("messages" in src):
                raise ConfigError(f"model {mid}: a noaa_idx source, and only one, needs messages")
            messages = _messages(mid, src["messages"], files) if noaa_idx else ()
            per_file = src["adapter"] in FILE_ADAPTERS
            if per_file and not (src.get("file_url") and src.get("variables")):
                raise ConfigError(f"model {mid}: a per-file source needs file_url and variables")
            if not per_file and any(k in src for k in ("file_url", "variables", "grid_files")):
                raise ConfigError(f"model {mid}: file_url, variables and grid_files are for per-file sources")
            grid_files = tuple(src.get("grid_files", {}).items())
            if (src["adapter"] == "dwd_icon") != (sorted(k for k, _ in grid_files) == ["clat", "clon"]):
                raise ConfigError(f"model {mid}: an ICON source, and only one, needs grid_files clat and clon")
            model = Model(
                id=mid,
                name=m["name"],
                adapter=src["adapter"],
                # An hour split across files is posted when every file's .idx is: the first one stands in here.
                # Per-file sources have none (Model.index_url_for).
                index_url=files[0][1] + ".idx" if files else src["file_url"] if per_file else src["index_url"],
                herbie_model=src["herbie_model"] if herbie else None,
                herbie_product=src["herbie_product"] if herbie else None,
                herbie_member=src.get("herbie_member") if herbie else None,
                source=src["priority"] if herbie else None,
                max_connections=int(src["max_connections"]) if src.get("max_connections") else None,
                files=files,
                messages=messages,
                requests_per_minute=int(src["requests_per_minute"]) if "requests_per_minute" in src else None,
                mean_files=mean_files,
                members=int(src["members"]) if "members" in src else None,
                member_url=src.get("member_url"),
                precip_type=bool(m.get("precip_type", True)),
                file_url=src.get("file_url"),
                variables=tuple(src.get("variables", {}).items()),
                grid_files=grid_files,
            )
            models[mid] = model
            fields = _model_fields(mid, m["fields"], catalog, needs_search=src["adapter"] in SEARCH_ADAPTERS,
                                   files=[k for k, _ in files] if src["adapter"] == "nomads" else [])
            if not model.precip_type and "precip" not in m["fields"]:
                raise ConfigError(f"model {mid}: precip_type is false but the model has no precip field")
            fh = m["forecast_hours"]
            if not m["products"]:
                raise ConfigError(f"model {mid} has no products")
            for pid, p in m["products"].items():
                if pid in products:
                    raise ConfigError(f"product {pid} is defined by both {products[pid].model.id} and {mid}")
                if p["grid"] not in grids:
                    raise ConfigError(f"product {pid}: unknown grid {p['grid']!r}")
                if unknown := sorted(set(p) - PRODUCT_KEYS):
                    raise ConfigError(f"product {pid}: unknown settings {unknown}")
                archive = p.get("archive", "f000")
                nodata = p.get("nodata", False)
                if not isinstance(nodata, bool):
                    raise ConfigError(f"product {pid}: nodata must be true or false")
                own = model
                if "files" in p:
                    if not noaa_idx or [*p["files"]] != [k for k, _ in files]:
                        raise ConfigError(f"product {pid}: \"files\" is for noaa_idx models, and names each of the "
                                          f"source's files, in its order")
                    own_files = tuple(p["files"].items())
                    own = replace(model, files=own_files, index_url=own_files[0][1] + ".idx")
                products[pid] = Product(
                    id=pid,
                    model=own,
                    grid=grids[p["grid"]],
                    cycle_interval_hours=int(m["cycle_interval_hours"]),
                    fhr_min=int(fh["min"]),
                    fhr_max=int(fh["max"]),
                    fhr_step=int(fh["step"]),
                    model_max=int(fh["model_max"]),
                    lags=tuple(sorted(int(x) for x in m["lags_hours"])),
                    default_lag=int(m["default_lag_hours"]),
                    fields=tuple(replace(f, bands=tuple(b.with_nodata() for b in f.bands)) for f in fields)
                    if nodata else fields,
                    lookback_cycles=int(pipeline["lookback_cycles"]),
                    workers=min(int(pipeline["workers"]), model.max_connections or int(pipeline["workers"])),
                    retries=int(pipeline["retries"]),
                    regrid=bool(p.get("regrid", False)),
                    archive=tuple(archive) if isinstance(archive, list) else archive,
                    nodata=nodata,
                )
    except KeyError as e:
        raise ConfigError(f"missing config key: {e}") from e
    if not products:
        raise ConfigError("at least one model with a product is required")
    for fid, (_, bands) in catalog.items():
        _validate_field(fid, bands)
    for grid in grids.values():
        _validate_grid(grid)
    for product in products.values():
        _validate_product(product)
    return Config(grids=grids, models=models, products=products)


def _messages(model_id: str, raw: dict, files: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str, str], ...]:
    """A noaa_idx source's messages, checked: ``{variable: {"file": kind, "search": regex}}``."""
    kinds = [k for k, _ in files]
    out = []
    for var, spec in raw.items():
        where = f"model {model_id}: message {var}"
        if set(spec) != {"file", "search"}:
            raise ConfigError(f"{where} needs \"file\" and \"search\", nothing else")
        if spec["file"] not in kinds:
            raise ConfigError(f"{where}: \"file\" must be one of the source's files {kinds}")
        try:
            re.compile(spec["search"].format(f=6, total=run_total(6)))
        except (KeyError, IndexError, ValueError, re.error) as e:
            raise ConfigError(f"{where}: bad search template ({e}); it may use {{f}} and {{total}}") from e
        out.append((var, spec["file"], spec["search"]))
    if unread := [k for k in kinds if k not in {kind for _, kind, _ in out}]:
        raise ConfigError(f"model {model_id}: no message is read from files {unread}")
    return tuple(out)


def _model_fields(model_id: str, provided: dict, catalog: dict, needs_search: bool,
                  files: list[str]) -> tuple[FieldSpec, ...]:
    """The catalog fields this model provides, in catalog order."""
    unknown = sorted(set(provided) - set(catalog))
    if unknown:
        raise ConfigError(f"model {model_id}: fields not in fields.json: {unknown}")
    for fid, spec in provided.items():
        if needs_search != ("search" in spec):
            raise ConfigError(
                f"model {model_id}.{fid}: " + ("a Herbie or NOMADS source needs a search regex" if needs_search
                                               else "only Herbie and NOMADS sources take a search regex")
            )
        if files and spec.get("file") not in files:
            raise ConfigError(f"model {model_id}.{fid}: \"file\" must be one of the source's files {files}")
        if not files and "file" in spec:
            raise ConfigError(f"model {model_id}.{fid}: only NOMADS sources take a \"file\"")
    return tuple(
        FieldSpec(
            id=fid,
            label=label,
            search=provided[fid].get("search"),
            min_fhr=int(provided[fid].get("min_fhr", 0)),
            bands=bands,
            file=provided[fid].get("file"),
        )
        for fid, (label, bands) in catalog.items()
        if fid in provided
    )


def _validate_field(fid: str, bands: tuple[Band, ...]) -> None:
    if not _ID_RE.match(fid):
        raise ConfigError(f"field id {fid!r} must match {_ID_RE.pattern}")
    if not bands:
        raise ConfigError(f"field {fid} has no bands")
    if len({b.name for b in bands}) != len(bands):
        raise ConfigError(f"field {fid} has duplicate band names")
    for b in bands:
        where = f"{fid}.{b.name}"
        if b.dtype not in DTYPES:
            raise ConfigError(f"{where}: dtype must be one of {sorted(DTYPES)}")
        if b.scale <= 0:
            raise ConfigError(f"{where}: scale must be positive")
        if b.wrap is not None and b.offset != 0:
            raise ConfigError(f"{where}: wrapped bands must have offset 0")
        if b.nodata is not None:
            if b.nodata != DTYPES[b.dtype]:
                raise ConfigError(f"{where}: nodata must be the dtype's top value, {DTYPES[b.dtype]}")
            if b.wrap is not None and round(b.wrap / b.scale) > b.nodata:
                raise ConfigError(
                    f"{where}: a wrapped band uses {round(b.wrap / b.scale)} codes, so none is free for nodata"
                )


def _validate_grid(grid: Grid) -> None:
    if not _ID_RE.match(grid.id):
        raise ConfigError(f"grid id {grid.id!r} must match {_ID_RE.pattern}")
    if not (-90 <= grid.lat_min < grid.lat_max <= 90):
        raise ConfigError(f"grid {grid.id}: latitudes must satisfy -90 <= lat_min < lat_max <= 90")
    if not (grid.lon_min < grid.lon_max and grid.lon_max - grid.lon_min < 360):
        raise ConfigError(f"grid {grid.id}: longitudes must satisfy lon_min < lon_max, span < 360")
    grid.nx, grid.ny  # raises if not on the resolution grid


def _validate_product(product: Product) -> None:
    pid = product.id
    for kind, ident in (("model", product.model.id), ("product", pid)):
        if not _PRODUCT_ID_RE.match(ident):
            raise ConfigError(f"{kind} id {ident!r} must match {_PRODUCT_ID_RE.pattern}")
    if isinstance(product.archive, tuple):
        provided = [spec.id for spec in product.fields]
        unknown = [f for f in product.archive if f not in provided]
        if not product.archive or unknown or len(set(product.archive)) != len(product.archive):
            raise ConfigError(f"{pid}: an archive list names some of the model's fields, once each "
                              f"(not among them: {unknown})")
    elif product.archive not in ARCHIVE_MODES:
        raise ConfigError(f"{pid}: archive must be one of {ARCHIVE_MODES}, or a list of field ids")
    for f in product.fields:
        _validate_field(f.id, f.bands)
    if not product.lags:
        raise ConfigError(f"{pid}: lags_hours must not be empty")
    if product.default_lag not in product.lags:
        raise ConfigError(f"{pid}: default_lag_hours must be one of lags_hours")
    if product.fhr_step <= 0 or (product.fhr_max - product.fhr_min) % product.fhr_step:
        raise ConfigError(f"{pid}: forecast_hours max-min must be a multiple of step")
    if product.model_max < product.fhr_max:
        raise ConfigError(f"{pid}: forecast_hours model_max must be at least max")
    if product.model.max_connections is not None and product.model.max_connections < 1:
        raise ConfigError(f"{pid}: max_connections must be at least 1")
    if product.model.requests_per_minute is not None and product.model.requests_per_minute < 1:
        raise ConfigError(f"{pid}: requests_per_minute must be at least 1")
    if any(on_nomads(url) for _, url in product.model.files) and product.model.requests_per_minute is None \
            and product.model.adapter == "noaa_idx":
        raise ConfigError(f"{pid}: files on NOMADS need requests_per_minute")
    if product.model.mean_files and product.model.mean_files[-1][0] < product.model_max:
        raise ConfigError(f"{pid}: mean_index_urls must cover every step to model_max ({product.model_max})")
    if product.model.members is not None and product.model.members < 1:
        raise ConfigError(f"{pid}: members must be at least 1")
    try:
        when = datetime(2026, 1, 1, 12)
        product.model.index_urls_for(when, product.fhr_step)
        for last, _ in product.model.mean_files:
            product.model.mean_index_url_for(when, last)
        if product.model.member_url:
            product.model.member_url_for("p01", when, product.fhr_step)
        for var, _ in product.model.variables:
            product.model.var_url_for(var, when, product.fhr_step)
        for name, _ in product.model.grid_files:
            product.model.grid_url_for(name, when)
    except (KeyError, IndexError, ValueError) as e:
        raise ConfigError(f"{pid}: bad index_url or file template ({e}); it may use {{init:...}} and {{fhr}}") from e
    if product.model.variables and len({product.model.var_url_for(v, when, 6) for v, _ in product.model.variables}) \
            != len(product.model.variables):
        raise ConfigError(f"{pid}: two variables name the same file")
    for lag in product.lags:
        if lag <= 0 or lag % product.cycle_interval_hours or lag % product.fhr_step:
            raise ConfigError(
                f"{pid}: lag {lag} must be positive and a multiple of both the cycle "
                f"interval ({product.cycle_interval_hours} h) and the forecast-hour "
                f"step ({product.fhr_step} h)"
            )
    if not product.fields:
        raise ConfigError(f"{pid}: the model must provide at least one field")
    for f in product.fields:
        if f.search is None:
            continue
        try:
            f.search_for(product.fhr_step, product.fhr_step)
        except (KeyError, IndexError, ValueError) as e:
            raise ConfigError(f"{pid}.{f.id}: bad search template ({e}); escape literal braces as {{{{ }}}}") from e
