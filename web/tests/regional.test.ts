// The regional models (Phase 5) on the site, tested against configs like theirs:
// they aren't in the model bar yet, so nothing here reads them from config/.
import { describe, expect, it } from "vitest";
import { pairFor } from "../src/alignment";
import { windowFor, windowHours } from "../src/accum";
import { config, productById, regionById, type ProductConfig } from "../src/config";
import { fallbackFor, offersIn, reaches, regionWith, sameModel, siblingIn } from "../src/offer";
import { compareSource, covers, firstGap, fitHour, frameGap, planFrame, totalsGap, type Product } from "../src/sources";
import { defaultState, parseState } from "../src/state";
import { UTC_ZONE } from "../src/time";
import { axisOf, timesEvery } from "../src/timeaxis";
import { offeredItems } from "../src/views";

const T = (iso: string) => new Date(`${iso}:00:00Z`);
const like = (id: string, model: string, name: string, grid: string, max: number, extra: Partial<ProductConfig> = {}): ProductConfig => ({
  ...productById("gfs")!, id, model, name, grid, group: "Regional", fhr: { min: 0, max, step: 3 },
  fields: [...productById("gfs")!.fields, "refc"], ...extra,
});
const noRadar = productById("gfs")!.fields;
const HRRR = like("hrrr", "hrrr", "HRRR", "conus005", 48);
const RRFS = like("rrfs-conus", "rrfs", "RRFS", "conus005", 84);
const RRFS_HI = like("rrfs-hi", "rrfs", "RRFS", "hi0025", 84);
const HRDPS = like("hrdps", "hrdps", "HRDPS", "conus005", 48, { regions: ["northwest", "nplains", "midwest", "northeast", "us"], fields: noRadar });
const ALL = [...config.products, HRRR, RRFS, RRFS_HI, HRDPS];
const region = (id: string) => regionById(id)!;
const any = () => null;
const radar = (p: ProductConfig) => (p.fields.includes("refc") ? null : "no radar output");

/** Run `fn` with the regional models in the model bar. */
function withRegionals(fn: () => void): void {
  config.products.push(HRRR, RRFS, RRFS_HI, HRDPS);
  try {
    fn();
  } finally {
    config.products.splice(-4);
  }
}

describe("where a product is offered", () => {
  it("covers every state from the mainland grid, and Hawaii only from its own", () => {
    for (const r of config.regions) {
      const mainland = r.id !== "na" && r.id !== "hawaii" && r.parent !== "hawaii";
      expect(reaches(HRRR, r), r.id).toBe(mainland);
      expect(reaches(RRFS_HI, r), r.id).toBe(r.id === "hawaii");
      expect(reaches(productById("gfs")!, r), r.id).toBe(true);
    }
  });

  it("limits HRDPS to its regions and the states inside them", () => {
    for (const id of ["us", "northeast", "midwest", "ny", "wa", "mi"]) expect(reaches(HRDPS, region(id)), id).toBe(true);
    for (const id of ["southeast", "splains", "southwest", "tx", "fl", "co", "na", "hawaii"]) expect(reaches(HRDPS, region(id)), id).toBe(false);
  });

  it("shows RRFS as one model, whose product the region picks", () => {
    const rrfs = (id: string) => offersIn(region(id), any, ALL).filter((o) => o.name === "RRFS");
    expect(rrfs("us")).toEqual([{ model: "rrfs", name: "RRFS", id: "rrfs-conus", why: null }]);
    expect(rrfs("hawaii")).toMatchObject([{ id: "rrfs-hi" }]);
    expect(rrfs("na")).toEqual([{ model: "rrfs", name: "RRFS", id: null, why: "doesn't cover North America" }]);
  });

  it("says why the product for this region is missing, not that its sibling is elsewhere", () => {
    const down = (p: ProductConfig) => (p.id === "rrfs-conus" ? "data couldn't be loaded" : null);
    expect(offersIn(region("us"), down, ALL).find((o) => o.model === "rrfs")).toMatchObject({ id: null, why: "data couldn't be loaded" });
    expect(offersIn(region("hawaii"), down, ALL).find((o) => o.model === "rrfs")!.id).toBe("rrfs-hi");
  });

  it("changes nothing for the live models: each covers every region", () => {
    for (const r of config.regions) expect(offersIn(r, any).map((o) => o.id)).toEqual(config.products.map((p) => p.id));
  });

  it("falls back to the same model first, then its group, then GFS", () => withRegionals(() => {
    const usable = (id: string) => offersIn(region(id), any).flatMap((o) => o.id ?? []);
    expect(fallbackFor("rrfs-conus", usable("hawaii"))).toBe("rrfs-hi");
    expect(fallbackFor("rrfs-hi", usable("tx"))).toBe("rrfs-conus");
    expect(fallbackFor("hrdps", usable("tx"))).toBe("hrrr");
    expect(fallbackFor("hrrr", usable("hawaii"))).toBe("rrfs-hi");
    expect(fallbackFor("hrrr", usable("na"))).toBe("gfs");
    expect(fallbackFor("gfs", usable("na"))).toBe("gfs");
    expect(siblingIn("rrfs-conus", usable("hawaii"))).toBe("rrfs-hi"); // a compare partner follows too
    expect(siblingIn("hrdps", usable("hawaii"))).toBeNull();
    expect(sameModel("rrfs-conus", "rrfs-hi")).toBe(true);
    expect(sameModel("gfs", "ecmwf")).toBe(false);
  }));

  it("sends a field no model has here to the region where the most have it", () => {
    expect(offersIn(region("na"), radar, ALL).some((o) => o.id)).toBe(false);
    expect(regionWith(radar, ALL)!.id).toBe("us");
    expect(regionWith(() => "nothing", ALL)).toBeNull();
  });
});

describe("simulated radar's place in the sidebar", () => {
  it("isn't offered while no model in the bar outputs it", () => {
    expect(config.products.some((p) => p.fields.includes("refc"))).toBe(false); // on until the regionals launch
    expect(offeredItems().map((i) => i.id)).not.toContain("radar");
    expect(offeredItems()).toHaveLength(8);
    expect(parseState("?v=radar").view).toBe("jet"); // as any unknown view
  });

  it("appears with the first that does, under Surface, after the fields that have number keys", () => withRegionals(() => {
    const items = offeredItems();
    expect(items.at(-1)).toMatchObject({ id: "radar", group: "Surface", fields: ["refc"] });
    expect(items.slice(0, 8)).toEqual(offeredItems([productById("gfs")!]));
    expect(parseState("?m=hrrr&r=us&v=radar")).toMatchObject({ view: "radar", product: "hrrr", mode: "fcst" });
  }));
});

/** A loaded product with runs, and which 6-h amounts each lacks. */
function loaded(cfg: ProductConfig, runs: string[], lacks: number[] = []): Product {
  const hours = Array.from({ length: cfg.fhr.max / cfg.fhr.step + 1 }, (_, i) => i * cfg.fhr.step);
  return {
    cfg,
    manifest: {
      display_hours: hours, latest: runs[0], fields: { precip: { min_fhr: 6 }, mslp: { min_fhr: 0 } },
      runs: runs.map((id) => ({ id, hours: { precip: hours.filter((h) => h >= 6 && !lacks.includes(h)) } })),
    },
  } as unknown as Product;
}

describe("3-hourly frames", () => {
  const hrrr = loaded(HRRR, ["2026101400", "2026101318"]);
  const gfs = loaded(productById("gfs")!, ["2026101400", "2026101318"]);

  it("fit a time to the frames a model has", () => {
    expect([fitHour(hrrr, 21), fitHour(hrrr, 22), fitHour(hrrr, 60), fitHour(hrrr, -6)]).toEqual([21, 21, 48, 0]);
    expect([fitHour(gfs, 21), fitHour(gfs, 18)]).toEqual([24, 18]);
    expect([covers(gfs, 21), covers(hrrr, 51)]).toEqual([true, false]);
    expect(frameGap(hrrr, { currentInit: T("2026-10-14T00"), currentFhr: 60 }, UTC_ZONE)).toMatch(/^ends .*16 Oct/);
    expect(frameGap(hrrr, { currentInit: T("2026-10-14T00"), currentFhr: -6 }, UTC_ZONE)).toMatch(/^starts .*14 Oct/);
  });

  it("compare with a 6-hourly model at the same valid time or not at all", () => {
    const at = (fhr: number, choice: string) => compareSource(gfs, pairFor(T("2026-10-14T00"), fhr, 24), choice);
    expect(at(24, "latest").src).toMatchObject({ run: "2026101400", fhr: 24 });
    for (const choice of ["latest", "same", "2026101318"]) {
      expect(at(21, choice), choice).toEqual({ src: null, why: "its frames are every 6 h" });
    }
    // The other way round, every 6-hourly time is one of the 3-hourly model's, until its run ends
    expect(compareSource(hrrr, pairFor(T("2026-10-14T00"), 42, 24), "latest").src).toMatchObject({ run: "2026101400", fhr: 42 });
    expect(compareSource(hrrr, pairFor(T("2026-10-14T00"), 54, 24), "latest")).toEqual({ src: null, why: "no run reaches it" });
  });

  it("trend against the older run at the same valid time", () => {
    const plan = planFrame({ ...defaultState("t2m", "gfs"), mode: "trend" }, hrrr, null, pairFor(T("2026-10-14T00"), 21, 6));
    expect(plan.older).toMatchObject({ run: "2026101318", fhr: 27 });
  });

  it("loop beside a 6-hourly model through the frames both have", () => {
    const axis = axisOf([{ start: T("2026-10-14T00"), end: T("2026-10-16T00") }], 3);
    const hours = (from: string, step: number) => timesEvery({ start: T(from), end: axis.end }, step, T("2026-10-14T00")).map((t) => t.getUTCHours());
    expect(hours("2026-10-15T03", 6)).toEqual([6, 12, 18, 0]);
    expect(hours("2026-10-15T12", 3)).toEqual([12, 15, 18, 21, 0]);
    // Before the model's own start, still in step with it
    expect(timesEvery({ start: T("2026-10-13T21"), end: T("2026-10-14T06") }, 6, T("2026-10-14T00"))).toEqual([T("2026-10-14T00"), T("2026-10-14T06")]);
  });

  it("add totals from 6-h amounts that don't overlap, at odd steps too", () => {
    const init = T("2026-10-14T00");
    const at = (h: number, period: "24h" | "total") => windowFor(period, new Date(init.getTime() + h * 3600e3), init);
    // F009 covers F003 to F009, so a total there starts 3 h into the run
    expect(windowHours(init, at(27, "total"))).toEqual([9, 15, 21, 27]);
    expect(at(27, "total")).toMatchObject({ from: T("2026-10-14T03"), hours: 24 });
    expect(windowHours(init, at(24, "total"))).toEqual([6, 12, 18, 24]);
    expect(windowHours(init, at(33, "24h"))).toEqual([15, 21, 27, 33]);
    expect(at(21, "24h")).toMatchObject({ from: T("2026-10-14T03"), hours: 18 });
    expect(at(3, "total").hours).toBe(0); // no whole 6 hours yet
    // An older run sums the same hours
    expect(windowHours(T("2026-10-13T18"), at(27, "total"))).toEqual([15, 21, 27, 33]);
    for (const h of [9, 12, 27, 33, 48]) {
      const hours = windowHours(init, at(h, "total"));
      hours.slice(1).forEach((x, i) => expect(x - hours[i]).toBe(6));
    }
  });

  it("stop totals before a missing amount", () => {
    expect(firstGap(loaded(HRRR, ["2026101400"]), "2026101400", "precip")).toBeNull();
    expect(firstGap(loaded(HRRR, ["2026101400"], [21]), "2026101400", "precip")).toMatchObject({ fhr: 21, reach: T("2026-10-14T18") });
    expect(firstGap(loaded(HRRR, ["2026101400"], [6]), "2026101400", "precip")).toMatchObject({ fhr: 6, reach: T("2026-10-14T00") });
    const s = { ...defaultState("precip", "gfs"), period: "total" as const };
    expect(totalsGap(s, loaded(HRRR, ["2026101400"], [33]), null, "2026101400")!.reach).toEqual(T("2026-10-15T06"));
    // 6-hourly, as before: the frame before the gap
    expect(firstGap(loaded(productById("gfs")!, ["2026101400"], [18]), "2026101400", "precip")!.reach).toEqual(T("2026-10-14T12"));
  });
});
