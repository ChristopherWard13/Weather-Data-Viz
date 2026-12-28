"""Field math: unit conversions, derived quantities, band encoding, Δ, and domain cropping."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .config import Band, Grid

MS_TO_KT = 1.94384
MM_PER_IN = 25.4
EARTH_RADIUS_M = 6_371_000.0
EARTH_OMEGA = 7.2921e-5  # rotation rate, rad s-1


def uv_from_speed_direction(speed, direction) -> tuple[np.ndarray, np.ndarray]:
    """Earth-relative (u, v) from a wind's speed and the bearing it blows *from*
    (degrees from true north), in the speed's units."""
    speed, bearing = np.asarray(speed, dtype=np.float64), np.radians(direction)
    return -speed * np.sin(bearing), -speed * np.cos(bearing)


def speed_kt(u, v) -> np.ndarray:
    """Wind speed in knots from u/v components in m/s."""
    u = np.asarray(u, dtype=np.float64)
    v = np.asarray(v, dtype=np.float64)
    return np.hypot(u, v) * MS_TO_KT


def direction_from(u, v) -> np.ndarray:
    """Meteorological wind direction in degrees: where the wind blows FROM,
    clockwise from north (a westerly is 270). u/v are earth-relative."""
    u = np.asarray(u, dtype=np.float64)
    v = np.asarray(v, dtype=np.float64)
    return np.degrees(np.arctan2(-u, -v)) % 360.0


def lambert_rotation(lons, lov: float, latin1: float, latin2: float) -> np.ndarray:
    """Degrees that a Lambert conformal grid's north leans clockwise from true north, at each longitude.

        angle = n (λ − LoV),   n = sin φ₁ for one standard parallel

    It's 0 on the central meridian ``lov``, positive east of it and negative west."""
    p1, p2 = np.radians(latin1), np.radians(latin2)
    if np.isclose(latin1, latin2):
        n = np.sin(p1)
    else:
        n = np.log(np.cos(p1) / np.cos(p2)) / np.log(np.tan(np.pi / 4 + p2 / 2) / np.tan(np.pi / 4 + p1 / 2))
    return n * ((np.asarray(lons, dtype=np.float64) - lov + 180.0) % 360.0 - 180.0)


def rotate_to_earth(u, v, angle_deg) -> tuple[np.ndarray, np.ndarray]:
    """Earth-relative (eastward, northward) wind from grid-relative u/v, where the grid's
    north leans ``angle_deg`` clockwise from true north. The speed doesn't change."""
    a = np.radians(angle_deg)
    sin, cos = np.sin(a), np.cos(a)
    return u * cos + v * sin, v * cos - u * sin


def kelvin_to_f(k) -> np.ndarray:
    return (np.asarray(k, dtype=np.float64) - 273.15) * 9.0 / 5.0 + 32.0


def kelvin_to_c(k) -> np.ndarray:
    return np.asarray(k, dtype=np.float64) - 273.15


# Magnus formula constants over water (Alduchov and Eskridge 1996), T in °C
MAGNUS_A = 17.625
MAGNUS_B = 243.04


def dewpoint_magnus(t_k, rh_pct) -> np.ndarray:
    """Dew point (K) from temperature (K) and relative humidity (%), by the Magnus formula.

        γ = ln(RH / 100) + a T / (b + T),   Td = b γ / (a − γ)

    with T and Td in °C. RH is clipped to 1–100 %: ensemble-mean RH can
    exceed 100 % slightly, and 0 % has no dew point.
    """
    t_c = np.asarray(t_k, dtype=np.float64) - 273.15
    rh = np.clip(np.asarray(rh_pct, dtype=np.float64), 1.0, 100.0)
    gamma = np.log(rh / 100.0) + MAGNUS_A * t_c / (MAGNUS_B + t_c)
    return MAGNUS_B * gamma / (MAGNUS_A - gamma) + 273.15


def pa_to_hpa(pa) -> np.ndarray:
    return np.asarray(pa, dtype=np.float64) / 100.0


def mm_to_in(mm) -> np.ndarray:
    return np.asarray(mm, dtype=np.float64) / MM_PER_IN


def absolute_vorticity(u, v, grid: Grid) -> np.ndarray:
    """Absolute vorticity ζ + f (s⁻¹) from earth-relative u/v (m s⁻¹) on a display grid.

    Rows run north to south, as on every display grid. Relative vorticity in
    flux form on the sphere, with centred differences:

        ζ = (∂v/∂λ − ∂(u cos φ)/∂φ) / (R cos φ)

    which is ∂v/∂x − ∂u/∂y + (u/R) tan φ with dx = R cos φ Δλ. The outermost
    rows and columns have no centred difference, so they are NaN (nodata), and
    so is any point next to a NaN input.
    """
    u = np.asarray(u, dtype=np.float64)
    v = np.asarray(v, dtype=np.float64)
    if u.shape != v.shape or u.shape != (grid.ny, grid.nx):
        raise ValueError(f"u {u.shape} and v {v.shape} must both be the grid's shape ({grid.ny}, {grid.nx})")
    step = np.radians(grid.resolution)
    phi = np.radians(grid.lat_max - grid.resolution * np.arange(grid.ny))[:, None]
    cos = np.cos(phi)
    dv_dlam = (v[1:-1, 2:] - v[1:-1, :-2]) / (2 * step)
    ucos = u * cos
    ducos_dphi = (ucos[:-2, 1:-1] - ucos[2:, 1:-1]) / (2 * step)  # row j-1 is one step north
    out = np.full(u.shape, np.nan)
    out[1:-1, 1:-1] = (dv_dlam - ducos_dphi) / (EARTH_RADIUS_M * cos[1:-1]) + 2 * EARTH_OMEGA * np.sin(phi[1:-1])
    return out


# Vorticity from 3 km winds is mostly the couplets either side of thunderstorm
# updrafts, not the troughs the 500 mb map is for. On conus005, unsmoothed RRFS
# (2026-12-22 00Z F024) had 2,016 points past the encoding's ends (-272 to 289,
# against GFS's -52 to 79) and a 0.1-99.9 % range of -81 to 102 (GFS -22 to
# 56). So winds on grids finer than this scale are smoothed to it first. 0.15°
# halves the same wavelength (0.8°) as the centred difference on na025 does, so
# a regional map shows the detail a global one does: the range above becomes
# -17 to 51 with nothing clipped. At 0.1°, 59 of RRFS's points still clipped.
# (Over F000-F084 of that run, 16 points on five frames still reach -50.)
VORTICITY_SCALE_DEG = 0.15


def smooth_to_scale(values, resolution: float, scale: float = VORTICITY_SCALE_DEG) -> np.ndarray:
    """``values`` on a regular grid, smoothed by a Gaussian of standard deviation ``scale``
    degrees, or returned as they are on a grid no finer than that (na025).

    The Gaussian is 1-2-1 passes along each axis: n of them have variance n/2
    grid steps². A point with a missing neighbour (or at the grid's edge) skips
    that axis's pass, so missing points stay missing, none are added, and a field
    linear in latitude or longitude is unchanged right up to the edge.
    """
    if resolution >= scale:
        return values
    passes = round(2 * (scale / resolution) ** 2)
    out = np.array(values, dtype=np.float64)
    for a in (out, out.T):  # rows, then columns, in place
        for _ in range(passes):
            mean = (a[:-2] + 2 * a[1:-1] + a[2:]) / 4
            a[1:-1] = np.where(np.isnan(mean), a[1:-1], mean)
    return out


def accumulation_delta(total, earlier) -> np.ndarray:
    """Amount between two running totals, total(f) − total(f − 6). Small negative
    differences (packing noise) become 0."""
    return np.clip(np.asarray(total, dtype=np.float64) - np.asarray(earlier, dtype=np.float64), 0, None)


def snowfall_from_flag(amount, snow_share) -> np.ndarray:
    """Snowfall from a model with no snowfall field (GFS, each GEFS member): the
    6-h amount times the 6-h average snow flag (CSNOW "ave", the share of the
    window it was snowing), in the amount's units. The flag is averaged over
    time, not weighted by amount, so heavy rain then light snow counts part of
    the rain as snow. Negative packing noise becomes 0, the share stays in 0-1."""
    return np.clip(np.asarray(amount, dtype=np.float64), 0, None) * np.clip(np.asarray(snow_share, dtype=np.float64), 0, 1)


PTYPE_NONE, PTYPE_RAIN, PTYPE_SNOW, PTYPE_SLEET, PTYPE_FZRA, PTYPE_UNSPECIFIED = 0, 1, 2, 3, 4, 5
MEASURABLE_IN = 0.005  # below this the type is "none"


def _missing_where(codes: np.ndarray, amount) -> np.ndarray:
    """Type codes, with NaN where the amount is missing (outside a regional model):
    otherwise a missing point would be stored as rain or none."""
    missing = np.isnan(np.asarray(amount, dtype=np.float64))
    return np.where(missing, np.nan, codes) if missing.any() else codes


def classify_ptype(qpf_in, rain, snow, sleet, frzr, measurable: float = MEASURABLE_IN) -> np.ndarray:
    """Dominant precipitation type over the window.

    GFS's "ave" categorical fields are the fraction of the window each type
    was diagnosed. The largest fraction wins; ties go to the more impactful
    type (freezing rain > sleet > snow > rain). Where precipitation is below
    ``measurable`` inches the type is 0 (none); where it fell but no type was
    flagged, it is called rain.
    """
    stack = np.stack([np.asarray(x, dtype=np.float64) for x in (frzr, sleet, snow, rain)])
    codes = np.array([PTYPE_FZRA, PTYPE_SLEET, PTYPE_SNOW, PTYPE_RAIN], dtype=np.uint8)
    out = codes[np.argmax(stack, axis=0)]
    out = np.where(stack.max(axis=0) > 0, out, PTYPE_RAIN).astype(np.uint8)
    out[np.asarray(qpf_in) < measurable] = PTYPE_NONE
    return _missing_where(out, qpf_in)


def snow_share_ptype(qpf_in, liquid, snow, measurable: float = MEASURABLE_IN) -> np.ndarray:
    """Rain or snow from the snow share of the 6-hour amount (AIFS, ICON, and
    IFS before its overrides): snow where snowfall is at least half the
    liquid-equivalent total, else rain. ``liquid`` and ``snow`` are in the same
    units (water equivalent); below ``measurable`` inches the type is none."""
    liquid = np.asarray(liquid, dtype=np.float64)
    snow = np.asarray(snow, dtype=np.float64)
    out = np.where(snow >= 0.5 * liquid, PTYPE_SNOW, PTYPE_RAIN).astype(np.uint8)
    out[np.asarray(qpf_in) < measurable] = PTYPE_NONE
    return _missing_where(out, qpf_in)


def flag_ptype(qpf_in, late, early, late_flags, early_flags, liquid, snow, measurable: float = MEASURABLE_IN) -> np.ndarray:
    """HRRR's and RRFS's type over 6 hours, from instantaneous 0/1 flags (rain, snow, sleet,
    freezing rain) at f and f-3, each weighted by the 3 hours of precipitation ending
    then (``late``, ``early``). Ties go to the more impactful type, as in ``classify_ptype``.

    Two instants miss much of what falls between them: where neither has a flag, it's
    snow if the model's own 6-h ``snow`` is at least half of ``liquid``, else rain."""
    scores = [late * a + early * b for a, b in zip(late_flags, early_flags)]
    flagged = np.max(scores, axis=0) > 0
    return np.where(flagged, classify_ptype(qpf_in, *scores, measurable), snow_share_ptype(qpf_in, liquid, snow, measurable))


def unspecified_ptype(qpf_in, measurable: float = MEASURABLE_IN) -> np.ndarray:
    """Models with no type output (AIGFS, AIGEFS, HGEFS): "unspecified" where
    precipitation is measurable, else none. Never guessed from temperature."""
    out = np.where(np.asarray(qpf_in) >= measurable, PTYPE_UNSPECIFIED, PTYPE_NONE).astype(np.uint8)
    return _missing_where(out, qpf_in)


# ECMWF's instantaneous precipitation-type codes (GRIB2 code table 4.201,
# ECMWF local use): 1 rain, 3 freezing rain, 5 snow, 6 wet snow, 7 rain and
# snow, 8 ice pellets, 12 freezing drizzle.
ECMWF_FREEZING = (3, 12)
ECMWF_ICE_PELLETS = (8,)


def ecmwf_ptype_override(base, instants) -> np.ndarray:
    """IFS precipitation type: ``base`` (rain or snow from the snow share),
    overridden by freezing rain where any instantaneous ``ptype`` (at f, and
    at f − 3 where that step exists) says freezing rain or drizzle, else by
    sleet where any says ice pellets. Freezing rain wins a tie, as the more
    impactful type. Points with no precipitation (type none) stay none."""
    out = np.asarray(base).astype(np.uint8).copy()
    codes = [np.rint(np.nan_to_num(np.asarray(p, dtype=np.float64))).astype(int) for p in instants]
    sleet = np.zeros(out.shape, dtype=bool)
    frz = np.zeros(out.shape, dtype=bool)
    for c in codes:
        sleet |= np.isin(c, ECMWF_ICE_PELLETS)
        frz |= np.isin(c, ECMWF_FREEZING)
    wet = out != PTYPE_NONE
    out[wet & sleet] = PTYPE_SLEET
    out[wet & frz] = PTYPE_FZRA
    return out


def encode_band(values: np.ndarray, band: Band) -> np.ndarray:
    """Physical values -> stored integers for ``band``.

    Rounds to the nearest step. Wrapped bands (directions) are taken modulo the
    wrap; everything else is clipped to the valid range. A band with ``nodata``
    (frame format v3) stores NaN as that value and clips valid values to one
    below it. A band without ``nodata`` refuses NaN.
    """
    values = np.asarray(values, dtype=np.float64)
    missing = np.isnan(values)
    if missing.any() and band.nodata is None:
        raise ValueError(f"{band.name}: values contain NaN and the band has no nodata value; refusing to encode")
    q = np.rint((np.where(missing, band.offset, values) - band.offset) / band.scale)
    if band.wrap is not None:
        q = np.mod(q, round(band.wrap / band.scale))
    q = np.clip(q, 0, band.max_stored)
    if band.nodata is not None:
        q[missing] = band.nodata
    return q.astype(np.uint8 if band.dtype == "uint8" else np.uint16)


def decode_band(stored: np.ndarray, band: Band) -> np.ndarray:
    """Stored integers -> physical values; ``nodata`` samples become NaN."""
    stored = np.asarray(stored)
    values = stored.astype(np.float64) * band.scale + band.offset
    if band.nodata is not None:
        values[stored == band.nodata] = np.nan
    return values


def delta_kt(current: np.ndarray, older: np.ndarray) -> np.ndarray:
    """Δ|V| = current - older. Positive means the current run is faster.

    Inputs are usually uint8 frames; widen first so 10 - 200 is -190, not 66.
    """
    current = np.asarray(current)
    older = np.asarray(older)
    if current.shape != older.shape:
        raise ValueError(f"shape mismatch: {current.shape} vs {older.shape}")
    return current.astype(np.int16) - older.astype(np.int16)


@dataclass(frozen=True)
class CropResult:
    data: np.ndarray  # (ny, nx), row 0 = northernmost latitude
    lats: np.ndarray  # descending, north to south
    lons: np.ndarray  # ascending, west to east, in domain convention (-180..180)


def crop_to_domain(field: np.ndarray, lats: np.ndarray, lons: np.ndarray, grid: Grid) -> CropResult:
    """Crop a regular global lat/lon field to the display ``grid`` at native resolution.

    Works whatever the source orientation (latitude ascending or descending,
    longitude 0..360 or -180..180) and always returns rows north-to-south and
    columns west-to-east. Grid points are located by index arithmetic, never by
    float equality, and every selected point is checked against the expected
    coordinate.
    """
    field = np.asarray(field)
    lats = np.asarray(lats, dtype=np.float64)
    lons = np.asarray(lons, dtype=np.float64)
    if field.shape != (lats.size, lons.size):
        raise ValueError(f"field shape {field.shape} does not match coords ({lats.size}, {lons.size})")

    res = grid.resolution
    tol = res * 1e-3

    dlat = lats[1] - lats[0]
    dlon = lons[1] - lons[0]
    if abs(abs(dlat) - res) > tol or abs(dlon - res) > tol:
        raise ValueError(f"source grid spacing ({dlat}, {dlon}) does not match grid resolution {res}")

    want_lats = grid.lat_max - res * np.arange(grid.ny)
    want_lons = grid.lon_min + res * np.arange(grid.nx)

    rows = np.rint((want_lats - lats[0]) / dlat).astype(int)
    if rows.min() < 0 or rows.max() >= lats.size:
        raise ValueError("grid latitude range falls outside the source grid")

    n_lon = int(round(360.0 / res))
    if lons.size != n_lon:
        raise ValueError(f"expected a global longitude axis of {n_lon} points, got {lons.size}")
    cols = np.rint(((want_lons - lons[0]) % 360.0) / dlon).astype(int) % n_lon

    if not np.allclose(lats[rows], want_lats, atol=tol):
        raise AssertionError("latitude selection does not match the grid")
    got_lons = ((lons[cols] - want_lons + 180.0) % 360.0) - 180.0
    if not np.allclose(got_lons, 0.0, atol=tol):
        raise AssertionError("longitude selection does not match the grid")

    data = field[np.ix_(rows, cols)]
    return CropResult(data=np.ascontiguousarray(data), lats=want_lats, lons=want_lons)
