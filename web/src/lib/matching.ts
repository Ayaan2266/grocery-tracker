/**
 * Which listings are the same item, and which are only similar.
 *
 * No imports, so `npm test` can run it on plain Node without a bundler.
 *
 * Every store shares most product codes, and a shared code is the same item.
 * ingest/match.py adds two keys to every listing (db/migrations/0009):
 *
 *   identity_key    brand + name words + exact package. Equal keys at two
 *                   stores are the same product listed under different codes,
 *                   as with No Name canola oil 946 ml at Superstore.
 *   substitute_key  name words + pack count + size, any brand. Equal keys are
 *                   similar products: Neilson 2% Milk 4 L and Beatrice
 *                   Partly Skimmed Milk 2% 4 L. Never the same item, never
 *                   priced into a basket as one.
 *
 * An identity key that two codes share at one store cannot say which of them
 * another store's listing is (Heinz Tomato Ketchup 750 mL has two codes at the
 * same No Frills, at different prices), so it is ignored and only the shared
 * code counts.
 *
 * Items sold by weight have a substitute key and no identity key. Their shelf
 * price is for one piece of whatever weight the store estimates, so only the
 * price per 100 g compares, and that figure is the API's own: it can stay on
 * the regular price during a sale the store does not mark (the README's unit
 * price section). So a weighed item is listed as similar, with that caveat,
 * and is never offered as a cheaper alternative in the basket.
 */

/** Substitute keys of weighed items start with this (ingest/match.py). */
export const WEIGHED_KEY_PREFIX = "weighed|";

export function isWeighedKey(key: string | null | undefined): boolean {
  return !!key && key.startsWith(WEIGHED_KEY_PREFIX);
}

export type Listing = {
  product_id: number;
  store_id: number;
  retailer_sku: string;
  price_cents: number;
  unit_price_cents: number | null;
  in_stock: boolean;
  identity_key?: string | null;
  substitute_key?: string | null;
  recently_seen?: boolean;
};

/**
 * Whether the store still shows this listing: it was in one of the store's
 * last three nightly runs (db/migrations/0024). One that is not keeps only its last known
 * price, which is no basis for a total, a "cheapest" or a suggestion. A row
 * from a database without the column counts as seen.
 */
export function recentlySeen(listing: { recently_seen?: boolean }): boolean {
  return listing.recently_seen !== false;
}

/** Identity keys that more than one product code holds at the same store. */
export function ambiguousIdentityKeys(listings: Listing[]): Set<string> {
  const codeAt = new Map<string, string>();
  const ambiguous = new Set<string>();
  for (const listing of listings) {
    if (!listing.identity_key) continue;
    const slot = `${listing.store_id}|${listing.identity_key}`;
    const code = codeAt.get(slot);
    if (code === undefined) codeAt.set(slot, listing.retailer_sku);
    else if (code !== listing.retailer_sku) ambiguous.add(listing.identity_key);
  }
  return ambiguous;
}

export type SameItem<T> = {
  listing: T;
  /** True when the store lists it under the same product code. */
  byCode: boolean;
};

/**
 * At most one listing per store that is the same item as `product`, itself
 * included: the one with its product code, or else the one with its identity
 * key when that key is unambiguous.
 *
 * `candidates` must hold every listing with the product's identity key, not
 * just some of them, or an ambiguous key can look unambiguous.
 */
export function sameItemListings<T extends Listing>(product: T, candidates: T[]): SameItem<T>[] {
  const everything = [product, ...candidates];
  const ambiguous = ambiguousIdentityKeys(everything);
  const key =
    product.identity_key && !ambiguous.has(product.identity_key) ? product.identity_key : null;

  const byStore = new Map<number, SameItem<T>>();
  for (const listing of everything) {
    const current = byStore.get(listing.store_id);
    if (listing.retailer_sku === product.retailer_sku) {
      if (!current?.byCode) byStore.set(listing.store_id, { listing, byCode: true });
    } else if (key !== null && listing.identity_key === key && current === undefined) {
      byStore.set(listing.store_id, { listing, byCode: false });
    }
  }
  return [...byStore.values()];
}

/**
 * In-stock listings similar to `product`, cheapest by unit price first: the
 * same description, size and pack under another brand or code. Leaves out
 * the listings in `sameItem`.
 */
export function similarListings<T extends Listing>(
  product: T,
  candidates: T[],
  sameItem: Set<number>,
  limit = 6,
): T[] {
  if (!product.substitute_key) return [];
  const byUnitPrice = (a: T, b: T) =>
    (a.unit_price_cents ?? Number.POSITIVE_INFINITY) - (b.unit_price_cents ?? Number.POSITIVE_INFINITY) ||
    a.price_cents - b.price_cents;
  return candidates
    .filter(
      (listing) =>
        listing.substitute_key === product.substitute_key &&
        listing.in_stock &&
        recentlySeen(listing) &&
        !sameItem.has(listing.product_id) &&
        listing.retailer_sku !== product.retailer_sku,
    )
    .sort(byUnitPrice)
    .slice(0, limit);
}
