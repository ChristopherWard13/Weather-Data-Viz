// Which products a region is offered: the one rule behind the model bar and its
// note, the fallback when a model can't show something, compare mode's
// partners, presentation slots, and links.
//
// The viewer picks a model; the region decides which of its products they get
// (RRFS has one for the mainland and one for Hawaii).
import { config, DEFAULT_PRODUCT, gridCovers, productById, type ProductConfig, type RegionConfig } from "./config";

/**
 * Does a product reach a region? Its grid has to cover the region's box, and
 * one limited to some regions (HRDPS) reaches only those and the states inside
 * them. A state isn't covered through its region's parent: "us" lists the
 * Mainland US view, not every region in it.
 */
export function reaches(p: Pick<ProductConfig, "grid" | "regions">, r: RegionConfig): boolean {
  if (!gridCovers(p.grid, r.box)) return false;
  return !p.regions || p.regions.includes(r.state ? r.parent! : r.id);
}

/** A model as offered for a region: the product to show, or why there's none. */
export interface Offer {
  model: string;
  name: string;
  /** The product to show, or null with `why`. */
  id: string | null;
  why: string | null;
}

/**
 * Every model for a region, in model-bar order. `lacks` says what else keeps a
 * product out ("no gust output"), or null. A model with several products is
 * one entry: a sibling that doesn't reach the region isn't worth a mention
 * when another does.
 */
export function offersIn(region: RegionConfig, lacks: (p: ProductConfig) => string | null, products = config.products): Offer[] {
  return [...new Set(products.map((p) => p.model))].map((model) => {
    const all = products.filter((p) => p.model === model);
    const here = all.filter((p) => reaches(p, region));
    const ok = here.find((p) => !lacks(p));
    const why = ok ? null : lacks(here[0] ?? all[0]) ?? `doesn't cover ${region.label}`;
    return { model, name: all[0].name, id: ok?.id ?? null, why };
  });
}

/** Two products of one model (or the same one)? */
export const sameModel = (a: string, b: string): boolean => a === b || productById(a)?.model === productById(b)?.model;

/** The product of `id`'s model among the usable ones: itself, or the sibling that covers this region. */
export function siblingIn(id: string | null, usable: string[]): string | null {
  if (!id) return null;
  return usable.includes(id) ? id : usable.find((u) => sameModel(u, id)) ?? null;
}

/**
 * What to show instead of a product that can't be: the same model's product
 * for this region, else the first usable one in its group, else GFS (or the
 * first usable).
 */
export function fallbackFor(id: string, usable: string[]): string | null {
  const group = productById(id)!.group;
  return siblingIn(id, usable)
    ?? usable.find((u) => productById(u)!.group === group)
    ?? (usable.includes(DEFAULT_PRODUCT) ? DEFAULT_PRODUCT : usable[0] ?? null);
}

/**
 * Where to go for a field no model outputs for the region in view (simulated
 * radar over all of North America): the region where the most models have it.
 */
export function regionWith(lacks: (p: ProductConfig) => string | null, products = config.products): RegionConfig | null {
  let best: RegionConfig | null = null, most = 0;
  for (const r of config.regions.filter((x) => !x.state)) {
    const n = offersIn(r, lacks, products).filter((o) => o.id).length;
    if (n > most) [best, most] = [r, n];
  }
  return best;
}
