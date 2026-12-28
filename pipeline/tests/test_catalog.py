import numpy as np
import pytest

from wxtrend.catalog import (
    CATEGORICAL_VARS,
    FILE_KEYS,
    FILE_WINDOWS,
    GRIB_KEYS,
    IFS_THREE_HOURLY_UNTIL,
    MEAN_CHECK_FIELDS,
    MEAN_CHECKS,
    MEMBER_PRODUCTS,
    NOAA_KEYS,
    RECIPES,
    Need,
    file_inputs,
    grib_vars_for,
    needs_for,
    recipe,
    recipes_for,
)
from wxtrend.config import FILE_ADAPTERS, load_config
from wxtrend.fetch import match_grib_key

from .helpers import physical

CFG = load_config()
PRODUCTS = sorted(CFG.products.values(), key=lambda p: p.id)


@pytest.mark.parametrize("product", PRODUCTS, ids=lambda p: p.id)
def test_every_configured_field_has_a_recipe(product):
    recipes = recipes_for(product.model.id)
    assert {f.id for f in product.fields} <= set(recipes)
    # Per-file sources name their variables in FILE_KEYS and noaa_idx in NOAA_KEYS; the others are matched by GRIB_KEYS
    known = set(FILE_KEYS if product.model.adapter in FILE_ADAPTERS
                else NOAA_KEYS if product.model.adapter == "noaa_idx" else GRIB_KEYS)
    for fid, r in recipes.items():
        # A members need may name a product of each member's own messages
        assert {n.var for n in r.needs if not (n.kind == "members" and n.var in MEMBER_PRODUCTS)} <= known, fid


def test_member_products_are_made_from_grib_variables():
    for name, (inputs, _) in MEMBER_PRODUCTS.items():
        assert name not in GRIB_KEYS and set(inputs) <= set(GRIB_KEYS)


def test_every_model_has_recipes():
    assert set(CFG.models) <= set(RECIPES)


def _inputs(product, fhr, shape=(3, 4)):
    """Plausible physical inputs (water amounts in mm) for every need at this hour."""
    g = {}
    for n in needs_for(product.model.id, [f.id for f in product.fields_for_hour(fhr)], fhr):
        g[n.key] = np.full(shape, {
            "t2m": 273.15, "d2m": 273.15, "t850": 273.15, "mslet": 101325.0, "msl": 101325.0,
            "gh500": 5640.0, "ptype": 1.0,
        }.get(n.var, 1.0))
    return g


@pytest.mark.parametrize("product", PRODUCTS, ids=lambda p: p.id)
@pytest.mark.parametrize("fhr", [0, 6, 150])
def test_recipes_return_every_band(product, fhr):
    grid = product.grid
    shape = (grid.ny, grid.nx)
    g = _inputs(product, fhr, shape)
    for f in product.fields_for_hour(fhr):
        r = recipes_for(product.model.id)[f.id]
        out = r.compute({n.key: g[n.key] for n in r.needs_at(fhr)}, grid)
        assert set(out) == {b.name for b in f.bands}, f.id
        for v in out.values():
            assert np.asarray(v).shape == shape


def test_unit_conversions(product):
    grid = product.grid
    shape = (grid.ny, grid.nx)
    g = _inputs(product, 6, shape)
    gfs = RECIPES["gfs"]
    assert gfs["t2m"].compute(g, grid)["temp"][0, 0] == pytest.approx(32)
    assert gfs["t850"].compute(g, grid)["temp"][0, 0] == pytest.approx(0)
    assert gfs["hgt500"].compute(g, grid)["hgt"][0, 0] == pytest.approx(5640)
    assert gfs["mslp"].compute(g, grid)["mslp"][0, 0] == pytest.approx(1013.25)
    ecmwf = _inputs(CFG.product("ecmwf"), 6, shape)
    assert RECIPES["ecmwf"]["mslp"].compute(ecmwf, grid)["mslp"][0, 0] == pytest.approx(1013.25)
    assert RECIPES["ecmwf"]["gust"].compute(ecmwf, grid)["gust"][0, 0] == pytest.approx(1.94384)


def test_gfs_precip():
    fn = RECIPES["gfs"]["precip"].compute
    g = {k: np.ones((1, 1)) for k in ("crain", "csnow", "cicep", "cfrzr")}
    g["tp"] = np.full((1, 1), 25.4)
    out = fn(g, None)
    assert out["qpf"][0, 0] == pytest.approx(1.0)
    assert out["ptype"][0, 0] == 4  # all four flags tie -> freezing rain


def test_gfs_precip_clips_negative_packing_noise():
    fn = RECIPES["gfs"]["precip"].compute
    g = {k: np.zeros((1, 2)) for k in ("crain", "csnow", "cicep", "cfrzr")}
    g["tp"] = np.array([[-0.001, 0.0]])
    out = fn(g, None)
    assert out["qpf"].min() == 0 and out["ptype"].tolist() == [[0, 0]]


def test_ecmwf_precip_is_the_six_hour_difference_of_running_totals():
    # Running totals in mm at f and f-6, hand-computed 6-h amounts:
    #   point 0: 30.4 - 5.0 = 25.4 mm = 1.00 in, snow 20 of 25.4 -> snow
    #   point 1: 12.7 - 0.0 = 12.7 mm = 0.50 in, snow 2 of 12.7 -> rain
    #   point 2: packing noise (total went down) -> 0, none
    g = {
        "tp": np.array([[30.4, 12.7, 3.0]]), "tp@-6": np.array([[5.0, 0.0, 3.0001]]),
        "sf": np.array([[21.0, 2.0, 0.0]]), "sf@-6": np.array([[1.0, 0.0, 0.0]]),
        "ptype": np.array([[5.0, 1.0, 0.0]]),
    }
    out = RECIPES["aifs"]["precip"].compute(g, None)
    np.testing.assert_allclose(out["qpf"], [[1.0, 0.5, 0.0]], atol=1e-9)
    assert out["ptype"].tolist() == [[2, 1, 0]]
    ifs = RECIPES["ecmwf"]["precip"].compute(g, None)  # no freezing or pellet codes: same answer
    assert ifs["ptype"].tolist() == [[2, 1, 0]]


def test_ifs_precip_type_overrides_from_instantaneous_codes():
    base = {
        "tp": np.full((1, 4), 10.0), "tp@-6": np.zeros((1, 4)),
        "sf": np.zeros((1, 4)), "sf@-6": np.zeros((1, 4)),
    }
    # f: ice pellets, freezing drizzle, rain, freezing rain; f-3: freezing rain at point 0
    g = {**base, "ptype": np.array([[8.0, 12.0, 1.0, 3.0]]), "ptype@-3": np.array([[3.0, 0.0, 8.0, 8.0]])}
    out = RECIPES["ecmwf"]["precip"].compute(g, None)
    # 0: sleet at f, freezing rain at f-3 -> freezing rain wins; 1: freezing drizzle -> freezing rain;
    # 2: pellets at f-3 -> sleet; 3: freezing rain at f beats pellets at f-3
    assert out["ptype"].tolist() == [[4, 4, 3, 4]]
    # Beyond F144 there's no f-3 step; only the instant at f counts
    out = RECIPES["ecmwf"]["precip"].compute({**base, "ptype": np.array([[8.0, 12.0, 1.0, 3.0]])}, None)
    assert out["ptype"].tolist() == [[3, 4, 1, 4]]


def test_ifs_precip_needs_f_minus_3_only_where_ifs_posts_three_hourly():
    keys = lambda f: {n.key for n in needs_for("ecmwf", ["precip"], f)}  # noqa: E731
    assert keys(6) == {"tp", "sf", "tp@-6", "sf@-6", "ptype", "ptype@-3"}
    assert "ptype@-3" in keys(IFS_THREE_HOURLY_UNTIL)
    assert keys(IFS_THREE_HOURLY_UNTIL + 6) == {"tp", "sf", "tp@-6", "sf@-6", "ptype"}
    assert {n.key for n in needs_for("aifs", ["precip"], 6)} == {"tp", "sf", "tp@-6", "sf@-6"}


def test_ifs_gust_reads_the_parameter_published_at_each_hour():
    gust = lambda f: {n.key for n in needs_for("ecmwf", ["gust"], f)}  # noqa: E731
    assert gust(6) == gust(90) == gust(150) == gust(360) == {"fg10"}  # last 1 h, then last 6 h
    assert gust(96) == gust(144) == {"fg10_3h"}  # last 3 h
    out = RECIPES["ecmwf"]["gust"].compute({"fg10_3h": np.full((1, 1), 10.0)}, None)
    assert out["gust"][0, 0] == pytest.approx(19.4384)


def test_grib_vars_for():
    assert grib_vars_for("gfs", ["wspd250", "wdir250"]) == {"u250", "v250"}
    assert grib_vars_for("gfs", ["precip"]) == {"tp", "crain", "csnow", "cicep", "cfrzr"}
    assert grib_vars_for("gfs", ["vort500", "hgt500", "t850"]) == {"u500", "v500", "gh500", "t850"}
    assert grib_vars_for("ecmwf", ["gust", "mslp"]) == {"fg10", "msl"}
    assert grib_vars_for("ecmwf", ["gust"], 120) == {"fg10_3h"}


def test_gfs_recipes_read_one_step():
    # The Herbie adapter downloads one file per hour
    assert all(n.offset == 0 for r in RECIPES["gfs"].values() for n in r.needs)


@pytest.mark.parametrize(
    "attrs,coords,expected",
    [
        ({"GRIB_shortName": "u", "GRIB_typeOfLevel": "isobaricInhPa"}, {"isobaricInhPa": 250.0}, "u250"),
        ({"GRIB_shortName": "u", "GRIB_typeOfLevel": "isobaricInhPa"}, {"isobaricInhPa": 500.0}, "u500"),
        ({"GRIB_shortName": "u", "GRIB_typeOfLevel": "isobaricInhPa"}, {"isobaricInhPa": 300.0}, None),
        ({"GRIB_shortName": "gh", "GRIB_typeOfLevel": "isobaricInhPa"}, {"isobaricInhPa": 500.0}, "gh500"),
        ({"GRIB_shortName": "t", "GRIB_typeOfLevel": "isobaricInhPa"}, {"isobaricInhPa": 850.0}, "t850"),
        ({"GRIB_shortName": "2t", "GRIB_typeOfLevel": "heightAboveGround"}, {"heightAboveGround": 2.0}, "t2m"),
        ({"GRIB_shortName": "10u", "GRIB_typeOfLevel": "heightAboveGround"}, {"heightAboveGround": 10.0}, "u10"),
        ({"GRIB_shortName": "10fg", "GRIB_typeOfLevel": "heightAboveGround"}, {"heightAboveGround": 10.0}, "fg10"),
        ({"GRIB_shortName": "10fg3", "GRIB_typeOfLevel": "heightAboveGround"}, {"heightAboveGround": 10.0},
         "fg10_3h"),
        ({"GRIB_shortName": "mslet", "GRIB_typeOfLevel": "meanSea"}, {}, "mslet"),
        ({"GRIB_shortName": "msl", "GRIB_typeOfLevel": "meanSea"}, {"meanSea": 0.0}, "msl"),
        ({"GRIB_shortName": "prmsl", "GRIB_typeOfLevel": "meanSea"}, {}, "prmsl"),
        ({"GRIB_shortName": "2r", "GRIB_typeOfLevel": "heightAboveGround"}, {"heightAboveGround": 2.0}, "rh2m"),
        ({"GRIB_shortName": "tp", "GRIB_typeOfLevel": "surface"}, {}, "tp"),
        ({"GRIB_shortName": "ptype", "GRIB_typeOfLevel": "surface"}, {"surface": 0.0}, "ptype"),
        ({"GRIB_shortName": "t", "GRIB_typeOfLevel": "isobaricInhPa"}, {"isobaricInhPa": 2.0}, None),
    ],
)
def test_match_grib_key(attrs, coords, expected):
    assert match_grib_key(attrs, coords) == expected


def test_helper_physical_matches_bands(product):
    assert set(physical(product, "precip")) == {"qpf", "ptype"}


def test_noaa_ai_models_share_recipes_without_dew_point_gust_or_type():
    for mid in ("aigfs", "aigefs", "hgefs"):
        assert recipes_for(mid) is RECIPES["aigfs"]
        assert {f.id for f in CFG.product(mid).fields} == {
            "wspd250", "wdir250", "t2m", "wspd10", "wdir10", "mslp", "precip", "hgt500", "vort500", "t850"}
    r = RECIPES["aigfs"]
    assert r["mslp"].compute({"prmsl": np.array([[101325.0]])}, None)["mslp"][0, 0] == pytest.approx(1013.25)
    # 6-h APCP bucket in mm: 25.4 mm = 1 in, typed "unspecified"; a trace is dry; packing noise clips to 0
    out = r["precip"].compute({"tp": np.array([[25.4, 0.1, -0.01]])}, None)
    np.testing.assert_allclose(out["qpf"], [[1.0, 0.1 / 25.4, 0.0]])
    assert out["ptype"].tolist() == [[5, 0, 0]]


def test_gefs_dew_point_from_t_and_rh():
    # 20 °C at 50 %: Magnus gives 9.2611 °C (see test_fields), i.e. 48.67 °F
    out = RECIPES["gefs"]["d2m"].compute({"t2m": np.array([[293.15]]), "rh2m": np.array([[50.0]])}, None)
    assert out["dewpt"][0, 0] == pytest.approx(9.2611 * 9 / 5 + 32, abs=1e-3)


def test_gefs_precip_type_uses_the_six_hour_member_fractions_at_f():
    # Member-mean 6-h averaged flags: 0.4 of the window rain, 0.5 snow -> snow
    g = {"tp": np.array([[12.7]]), "crain": np.array([[0.4]]), "csnow": np.array([[0.5]]),
         "cicep": np.array([[0.0]]), "cfrzr": np.array([[0.1]])}
    out = RECIPES["gefs"]["precip"].compute(g, None)
    assert out["qpf"][0, 0] == pytest.approx(0.5) and out["ptype"][0, 0] == 2
    assert all(n.offset == 0 for n in RECIPES["gefs"]["precip"].needs)  # no f-3: the flags cover the window


@pytest.mark.parametrize("product", [p for p in PRODUCTS if "precip" in {f.id for f in p.fields}], ids=lambda p: p.id)
def test_precip_type_flag_matches_the_recipe(product):
    # config "precip_type": false (the site's untyped legend) exactly when the recipe writes type 5
    g = _inputs(product, 6)
    g.update({k: np.full((3, 4), 10.0) for k in ("tp", "tp@-6") if k in g})  # 10 mm: measurable
    if "tp@-6" in g:
        g["tp@-6"] = np.zeros((3, 4))
    r = recipes_for(product.model.id)["precip"]
    ptype = r.compute({n.key: g[n.key] for n in r.needs_at(6)}, product.grid)["ptype"]
    assert (ptype == 5).all() == (not product.model.precip_type)
    assert (ptype == 5).any() == (not product.model.precip_type)


@pytest.mark.parametrize("product", PRODUCTS, ids=lambda p: p.id)
def test_ensemble_kinds_only_where_the_adapter_reads_them(product):
    kinds = {n.kind for r in recipes_for(product.model.id).values() for n in r.needs}
    if product.model.adapter == "nomads":
        assert kinds == {"fc"}  # one message per variable and step
    if product.model.adapter == "herbie":
        assert kinds <= {"fc", "members"}  # members: GEFS's files, one per member
        assert ("members" in kinds) == bool(product.model.member_url)
    assert ("members" in kinds) == bool(product.model.members)
    assert ("em" in kinds) == bool(product.model.mean_files)
    # Every averaged ensemble is checked against its own mean: ECMWF's em, GEFS's geavg
    assert (product.model.id in MEAN_CHECKS) == ("members" in kinds)
    assert (product.model.id in MEAN_CHECK_FIELDS) == (product.model.adapter == "herbie" and "members" in kinds)


def test_ecmwf_ens_reads_members_for_the_surface_and_ecmwfs_mean_aloft():
    r = RECIPES["ecmwf-ens"]
    kinds = {fid: {(n.key, n.kind) for n in rec.needs} for fid, rec in r.items()}
    assert kinds["t2m"] == {("t2m", "members")} and kinds["d2m"] == {("d2m", "members")}
    assert kinds["wspd10"] == kinds["wdir10"] == {("u10", "members"), ("v10", "members")}
    assert kinds["precip"] == {("tp", "members"), ("sf", "members"), ("tp@-6", "members"), ("sf@-6", "members")}
    assert kinds["mslp"] == {("msl", "em")} and kinds["hgt500"] == {("gh500", "em")}
    assert kinds["t850"] == {("t850", "em")} and kinds["wspd250"] == {("ws250", "em")}
    assert "vort500" not in r and "wdir250" not in r and "gust" not in r
    assert r["wspd250"].compute({"ws250": np.array([[51.4444]])}, None)["speed"][0, 0] == pytest.approx(100, abs=1e-3)
    # Member-mean totals (mm): 12.7 mm in the window, 8 of it snow -> 0.5 in of snow
    g = {"tp": np.array([[20.7]]), "tp@-6": np.array([[8.0]]), "sf": np.array([[9.0]]), "sf@-6": np.array([[1.0]])}
    out = r["precip"].compute(g, None)
    assert out["qpf"][0, 0] == pytest.approx(0.5) and out["ptype"][0, 0] == 2


def test_one_input_cant_be_read_two_ways(monkeypatch):
    monkeypatch.setitem(RECIPES, "mixed", {
        "a": recipe((Need("msl", kind="members"),), lambda g, _: {}),
        "b": recipe((Need("msl", kind="em"),), lambda g, _: {}),
    })
    with pytest.raises(ValueError, match="msl is read as both members and em"):
        needs_for("mixed", ["a", "b"], 6)
    with pytest.raises(ValueError, match="kind"):
        Need("msl", kind="mean")


# ------------------------------------------------------------------ snowfall (decision 15)


def test_gfs_snowfall_is_the_snow_flag_times_the_bucket():
    # 25.4 mm (1 in) with snow flagged half the window -> 0.5 in of snow; noise and stray flags clip
    g = {"tp": np.array([[25.4, 25.4, -0.01, 12.7]]), "csnow": np.array([[0.5, 0.0, 1.0, 1.2]])}
    out = RECIPES["gfs"]["snow"].compute(g, None)
    np.testing.assert_allclose(out["sf"], [[0.5, 0.0, 0.0, 0.5]], atol=1e-9)
    assert {n.key for n in RECIPES["gfs"]["snow"].needs} == {"tp", "csnow"}  # read for precip already


def test_ecmwf_snowfall_is_the_six_hour_difference_of_its_own_snowfall():
    # Running snowfall totals (mm): 21 - 1 = 20 mm = 0.787 in; packing noise -> 0
    g = {"sf": np.array([[21.0, 3.0]]), "sf@-6": np.array([[1.0, 3.0001]])}
    for model in ("ecmwf", "aifs", "ecmwf-ens"):
        out = RECIPES[model]["snow"].compute(g, None)
        np.testing.assert_allclose(out["sf"], [[20 / 25.4, 0.0]], atol=1e-9)


def test_snowfall_reads_nothing_more_where_type_already_reads_it():
    for model in ("gfs", "ecmwf", "aifs", "ecmwf-ens"):
        with_snow = {n.key for n in needs_for(model, ["precip", "snow"], 12)}
        assert with_snow == {n.key for n in needs_for(model, ["precip"], 12)}, model


def test_gefs_snowfall_is_the_mean_of_each_members_product():
    # 30 members: 15 with 1 in of liquid all snow, 15 with 0.2 in of rain.
    # The members' snowfall averages 0.5 in; the product of the means would say 0.6 x 0.5 = 0.3.
    tp = np.array([25.4] * 15 + [5.08] * 15)
    csnow = np.array([1.0] * 15 + [0.0] * 15)
    _, product = MEMBER_PRODUCTS["snow_tp"]
    snow_tp = np.mean([product({"tp": t, "csnow": c}) for t, c in zip(tp, csnow)])
    out = RECIPES["gefs"]["snow"].compute({"snow_tp": np.array([[snow_tp]])}, None)
    assert out["sf"][0, 0] == pytest.approx(0.5)
    assert tp.mean() / 25.4 * csnow.mean() == pytest.approx(0.3)
    assert [(n.key, n.kind) for n in RECIPES["gefs"]["snow"].needs] == [("snow_tp", "members")]


# ------------------------------------------------------------------ per-file sources: GDPS, ICON


@pytest.mark.parametrize("product", [p for p in PRODUCTS if p.model.variables], ids=lambda p: p.id)
def test_per_file_models_map_exactly_the_variables_their_recipes_read(product):
    files = dict(product.model.variables)
    read = {v for f in product.fields for n in recipes_for(product.model.id)[f.id].needs for v in file_inputs(n.var, files)}
    assert read == {v for v, _ in product.model.variables}  # a file for each, and no file left unread
    assert read <= set(FILE_KEYS)
    assert all(window in FILE_WINDOWS for *_, window in FILE_KEYS.values())
    assert {n.kind for f in product.fields for n in recipes_for(product.model.id)[f.id].needs} == {"fc"}
    # The first variable stands in for the hour (Model.index_url_for), so it must exist at F000
    first = product.model.variables[0][0]
    assert all(f.min_fhr == 0 for f in product.fields if first in {n.var for n in recipes_for(product.model.id)[f.id].needs})


def test_winds_come_from_speed_and_direction_only_where_thats_what_is_published():
    assert file_inputs("u10", {"ws10", "wd10"}) == ("ws10", "wd10") == file_inputs("v10", {"ws10", "wd10"})
    assert file_inputs("u10", {"u10", "v10", "ws10"}) == ("u10",)
    assert file_inputs("t2m", {"ws10"}) == ("t2m",)
    assert file_inputs("v500", dict(CFG.product("hrdps").model.variables)) == ("ws500", "wd500")
    assert file_inputs("v500", dict(CFG.product("gdps").model.variables)) == ("v500",)


def test_gdps_precip_type_is_the_largest_six_hour_amount():
    # mm in the 6 hours: mostly snow; a rain/freezing-rain tie (freezing rain wins); nothing measurable
    g = {"tp6": np.array([[25.4, 10.0, 0.05]]), "rain6": np.array([[5.4, 4.0, 0.05]]),
         "sf6": np.array([[20.0, 2.0, 0.0]]), "icep6": np.array([[0.0, 0.0, 0.0]]),
         "fzra6": np.array([[0.0, 4.0, 0.0]])}
    out = RECIPES["gdps"]["precip"].compute(g, None)
    np.testing.assert_allclose(out["qpf"], [[1.0, 10 / 25.4, 0.05 / 25.4]])
    np.testing.assert_array_equal(out["ptype"], [[2, 4, 0]])
    np.testing.assert_allclose(RECIPES["gdps"]["snow"].compute(g, None)["sf"], [[20 / 25.4, 2 / 25.4, 0]])
    assert {n.key for n in RECIPES["gdps"]["snow"].needs} == {"sf6"}  # its own 6-h snow, read for type anyway


def test_file_windows_tell_a_bucket_from_a_running_total():
    # GDPS's 6-h bucket and ICON's running total at F012; a last-hour maximum; an instant
    assert FILE_WINDOWS[FILE_KEYS["tp6"][3]] == FILE_WINDOWS["6h"] and FILE_WINDOWS["6h"][1](12) == (6, 12)
    assert FILE_KEYS["tp"][3] == "since_t0" and FILE_WINDOWS["since_t0"][1](12) == (0, 12)
    assert FILE_WINDOWS[FILE_KEYS["vmax10"][3]][0] == "max" and FILE_WINDOWS["last_hour"][1](84) == (83, 84)
    assert FILE_WINDOWS["instant"][1](0) == (0, 0)


def test_gdps_gust_is_instantaneous_and_heights_are_gpm():
    assert [n.var for n in RECIPES["gdps"]["gust"].needs] == ["i10fg"]  # decision 16
    assert RECIPES["gdps"]["hgt500"].compute({"gh500": np.array([[5640.0]])}, None)["hgt"][0, 0] == 5640


def test_icon_amounts_are_six_hour_differences_of_its_totals():
    # tot_prec 27.4 - 2 = 25.4 mm; snow (16 - 1) + (3 - 0) = 18 mm, over half: snow.
    # Second point: 5 mm of rain, no snow; third: packing noise only.
    g = {"tp": np.array([[27.4, 7.0, 1.0]]), "tp@-6": np.array([[2.0, 2.0, 1.0001]]),
         "snow_gsp": np.array([[16.0, 1.0, 0.5]]), "snow_gsp@-6": np.array([[1.0, 1.0, 0.5001]]),
         "snow_con": np.array([[3.0, 0.0, 0.0]]), "snow_con@-6": np.array([[0.0, 0.0, 0.0]])}
    out = RECIPES["icon"]["precip"].compute(g, None)
    np.testing.assert_allclose(out["qpf"], [[1.0, 5 / 25.4, 0.0]], atol=1e-9)
    np.testing.assert_array_equal(out["ptype"], [[2, 1, 0]])
    np.testing.assert_allclose(RECIPES["icon"]["snow"].compute(g, None)["sf"], [[18 / 25.4, 0, 0]], atol=1e-9)
    with_snow = {n.key for n in needs_for("icon", ["precip", "snow"], 12)}
    assert with_snow == {n.key for n in needs_for("icon", ["precip"], 12)}  # snowfall reads nothing more


def test_icon_heights_from_geopotential_and_gust_is_the_last_hours_maximum():
    assert RECIPES["icon"]["hgt500"].compute({"z500": np.array([[55308.0]])}, None)["hgt"][0, 0] == pytest.approx(
        55308 / 9.80665)
    assert [n.var for n in RECIPES["icon"]["gust"].needs] == ["vmax10"]
    assert FILE_KEYS["vmax10"][3] == "last_hour" and FILE_KEYS["i10fg"][3] == "instant"


# ------------------------------------------------------------------ noaa_idx: HRRR, RRFS


@pytest.mark.parametrize("model_id", ["hrrr", "rrfs"])
def test_noaa_idx_models_name_one_message_for_each_variable_their_recipes_read(model_id):
    model = CFG.models[model_id]
    product = next(p for p in PRODUCTS if p.model.id == model_id)
    recipes = recipes_for(model_id)
    read = {n.var for f in product.fields for n in recipes[f.id].needs}
    assert read == {v for v, *_ in model.messages} and read <= set(NOAA_KEYS)
    assert {f.id for f in product.fields} == set(recipes)
    assert all(NOAA_KEYS[v][3] in FILE_WINDOWS for v in read)


def test_regional_amounts_reach_back_six_hours_and_types_three():
    keys = lambda fid, f: {n.key for n in RECIPES["hrrr"][fid].needs_at(f)}  # noqa: E731
    assert keys("snow", 6) == {"sf"} and keys("snow", 9) == {"sf", "sf@-6"}  # F000 has no totals
    flags = {"rain_now", "snow_now", "icep_now", "fzra_now"}
    assert keys("precip", 6) == {"tp", "tp@-3", "sf"} | flags | {f"{v}@-3" for v in flags}
    assert keys("precip", 9) == keys("precip", 6) | {"tp@-6", "sf@-6"}
    # Their flags are codes; GFS's and GEFS's are fractions, and still averaged when regridded
    assert flags <= CATEGORICAL_VARS and not {"crain", "csnow", "cicep", "cfrzr"} & CATEGORICAL_VARS


def test_regional_precipitation_by_hand():
    a = lambda *v: np.array([v], dtype=float)  # noqa: E731
    dry = {f"{v}{o}": a(0, 0) for v in ("icep_now", "fzra_now") for o in ("", "@-3")}
    # Totals (mm) at f-6, f-3 and f. First point: 10 mm of rain, then 2.7 of snow. Second: 2.7, then 10.
    g = {"tp@-6": a(5, 5), "tp@-3": a(15, 7.7), "tp": a(17.7, 17.7), "sf": a(4, 11), "sf@-6": a(1, 1),
         "rain_now": a(0, 0), "rain_now@-3": a(1, 1), "snow_now": a(1, 1), "snow_now@-3": a(0, 0), **dry}
    out = RECIPES["hrrr"]["precip"].compute(g, None)
    np.testing.assert_allclose(out["qpf"], [[0.5, 0.5]])  # 12.7 mm
    assert out["ptype"].tolist() == [[1, 2]]
    np.testing.assert_allclose(RECIPES["rrfs"]["snow"].compute(g, None)["sf"], [[3 / 25.4, 10 / 25.4]])
    # At F006 there's no earlier total: the first 3 hours are the total at F003 itself
    first = {k: v for k, v in g.items() if k not in ("tp@-6", "sf@-6")}
    np.testing.assert_allclose(RECIPES["hrrr"]["precip"].compute(first, None)["qpf"], [[17.7 / 25.4] * 2])
