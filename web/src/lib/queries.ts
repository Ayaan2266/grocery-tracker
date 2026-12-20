import { getSupabase, MISSING_CREDENTIALS } from "./supabase.ts";
import { fetchAll, type QueryResult } from "./pagination.ts";
import type { Deal, Direction, PriceChange, PriceChangeCount, Sort } from "./changes.ts";
import type { Span } from "./history.ts";

/**
 * One row of `product_latest_price`: a product carrying its most recent
 * observation. The view exists because PostgREST cannot order and limit an
 * embedded resource per parent, which is what "latest price per product"
 * needs. Created in db/migrations/0004_product_latest_price.sql, redefined over
 * price_spans with the same columns in 0006_store_price_changes_only.sql.
 */
export type LatestPrice = {
  product_id: number;
  retailer_sku: string;
  raw_name: string;
  brand: string | null;
  package_size: string | null;
  size_value: number | null;
  size_unit: string | null;
  store_id: number;
  store_code: string;
  store_label: string | null;
  banner_slug: string;
  retailer_name: string;
  observed_on: string;
  price_cents: number;
  was_price_cents: number | null;
  unit_price_cents: number | null;
  comparison_unit: string | null;
  comparison_quantity: number | null;
  unit_price_source: "api" | "derived" | "none";
  in_stock: boolean;
  /**
   * The regular price behind a deal the store does not mark as a sale,
   * rebuilt from its own unit price. Approximate, and inferred rather than
   * declared, so it is never shown as `was_price_cents`. Absent (not just
   * null) on a database without migration 0007.
   */
  implied_regular_cents?: number | null;
  /**
   * True when the unit price was worked out by migration 0008 for a price
   * recorded before 2026-09-24, rather than stored with it.
   */
  unit_price_backfilled?: boolean;
  /**
   * Cross-store matching keys from ingest/match.py; see lib/matching.ts.
   * Absent on a database without migration 0009, null where the package
   * size does not parse.
   */
  identity_key?: string | null;
  substitute_key?: string | null;
  /**
   * The store's photo at 400 px; see lib/images.ts. Absent on a database
   * without migration 0017, null when the store has none.
   */
  image_url?: string | null;
  /**
   * Seen in one of its store's last three nightly runs. False when the store has
   * stopped showing it, so price_cents is only its last known price; see
   * lib/matching.ts recentlySeen. Absent on a database without migration 0024.
   */
  recently_seen?: boolean;
};

export type Coverage = {
  products: number;
  observations: number;
  days: number;
  first_day: string | null;
  last_day: string | null;
};

/**
 * A query either returns rows or explains why it could not.
 *
 * Swallowing the error and rendering an empty list would make "the anon key
 * cannot read this table" look identical to "no products matched", and those
 * take very different fixes.
 */
export type Result<T> = QueryResult<T>;

/** `%` and `_` are wildcards in ILIKE, so a search for "50%" must not mean "50 anything". */
function escapeLikePattern(term: string): string {
  return term.replace(/[\\%_]/g, (match) => `\\${match}`);
}

export type SortOrder = "price" | "value";

export const PAGE_SIZE = 60;
/** A "Show more" link can ask for at most this many rows in one request. */
export const MAX_RESULTS = 600;

export type SearchPage = {
  rows: LatestPrice[];
  hasMore: boolean;
  /**
   * The spelling that was searched instead, when the search as typed found
   * nothing and a close one did: "banaana" finds bananas as "banana".
   */
  correctedTo?: string;
};

/** PostgREST's code for "no such function": migration 0020 is not applied. */
const FUNCTION_NOT_FOUND = "PGRST202";

/**
 * One page of search results, best match first, then cheapest.
 *
 * search_products (db/migrations/0020_search_relevance.sql) ranks the
 * matches: "milk" puts milk before chocolate milk, and chocolate milk
 * before milk chocolate bars and buttermilk. Within each rank, "price" is
 * the shelf price. "value" is the unit price, which puts a 4 L jug and a
 * 1 L carton on the same scale, grouped by unit so grams, millilitres and
 * each never compete; products with no unit price go last.
 *
 * A search that finds nothing is tried once more with its misspelled words
 * corrected (search_suggestion), and says so in `correctedTo`.
 *
 * Asks for one row more than it shows, which is how "Show more" knows there
 * is more without a second count query. `storeIds` limits the results to
 * those stores; null searches every store.
 */
export async function searchProducts(
  term: string,
  {
    sort = "price",
    limit = PAGE_SIZE,
    storeIds = null,
  }: { sort?: SortOrder; limit?: number; storeIds?: number[] | null } = {},
): Promise<Result<SearchPage>> {
  const trimmed = term.trim();
  if (!trimmed) return { data: { rows: [], hasMore: false }, error: null };

  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const capped = Math.min(Math.max(limit, 1), MAX_RESULTS);
  const ranked = (searchTerm: string) =>
    supabase.rpc("search_products", {
      search_term: searchTerm,
      store_ids: storeIds,
      sort_by: sort,
      max_rows: capped + 1,
    });
  const page = (rows: LatestPrice[], correctedTo?: string): SearchPage => ({
    rows: rows.slice(0, capped),
    hasMore: rows.length > capped,
    ...(correctedTo ? { correctedTo } : {}),
  });

  const first = await ranked(trimmed);
  if (first.error?.code === FUNCTION_NOT_FOUND) {
    return legacySearch(trimmed, sort, capped, storeIds);
  }
  if (first.error) return { data: null, error: first.error.message };
  const rows = (first.data ?? []) as LatestPrice[];
  if (rows.length > 0) return { data: page(rows), error: null };

  const suggestion = await supabase.rpc("search_suggestion", { search_term: trimmed });
  if (suggestion.error) return { data: null, error: suggestion.error.message };
  const corrected = typeof suggestion.data === "string" ? suggestion.data : null;
  if (!corrected || corrected === trimmed.toLowerCase()) return { data: page([]), error: null };

  const second = await ranked(corrected);
  if (second.error) return { data: null, error: second.error.message };
  return { data: page((second.data ?? []) as LatestPrice[], corrected), error: null };
}

/**
 * The search before migration 0020: the term anywhere in the name, cheapest
 * first. Only for a database without search_products, so the site keeps
 * working whichever of the code and the migration goes out first.
 */
async function legacySearch(
  trimmed: string,
  sort: SortOrder,
  capped: number,
  storeIds: number[] | null,
): Promise<Result<SearchPage>> {
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  let query = supabase
    .from("product_latest_price")
    .select("*")
    .ilike("raw_name", `%${escapeLikePattern(trimmed)}%`);
  if (storeIds !== null) query = query.in("store_id", storeIds);
  query =
    sort === "value"
      ? query
          .order("comparison_unit", { ascending: true, nullsFirst: false })
          .order("unit_price_cents", { ascending: true, nullsFirst: false })
          .order("price_cents", { ascending: true })
      : query.order("price_cents", { ascending: true });
  const { data, error } = await query.order("product_id").limit(capped + 1);

  if (error) return { data: null, error: error.message };
  const rows = (data ?? []) as LatestPrice[];
  return { data: { rows: rows.slice(0, capped), hasMore: rows.length > capped }, error: null };
}

/** One product with its latest price, or null when there is no such product. */
export async function getProduct(productId: number): Promise<Result<LatestPrice | null>> {
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const { data, error } = await supabase
    .from("product_latest_price")
    .select("*")
    .eq("product_id", productId)
    .maybeSingle();

  if (error) return { data: null, error: error.message };
  return { data: (data as LatestPrice) ?? null, error: null };
}

/**
 * Latest prices for products, by id. Used by the basket, which stores ids.
 */
export async function getProducts(productIds: number[]): Promise<Result<LatestPrice[]>> {
  if (productIds.length === 0) return { data: [], error: null };
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const { data, error } = await supabase
    .from("product_latest_price")
    .select("*")
    .in("product_id", productIds);

  if (error) return { data: null, error: error.message };
  return { data: (data ?? []) as LatestPrice[], error: null };
}

/**
 * PostgREST `in` list with every value quoted. Match keys contain "." and
 * "|", and quoting is what keeps a "." from being read as syntax.
 */
function inList(values: string[]): string {
  return `(${values.map((v) => `"${v.replace(/["\\]/g, "\\$&")}"`).join(",")})`;
}

/**
 * Every listing that may be the same item as one of these products: each
 * store's listing of their product codes, plus every listing that shares one
 * of their identity keys. lib/matching.ts decides which of them are.
 *
 * Every Loblaw banner runs on the same PCX platform, so an identical product
 * usually carries the same code at each one that stocks it. When it does not
 * (Superstore lists some national-brand and No Name items under its own
 * codes), the identity key finds it. A product no other store carries simply
 * comes back once, and the page shows no comparison rather than a wrong one.
 */
export async function getSameItemCandidates(
  products: LatestPrice[],
): Promise<Result<LatestPrice[]>> {
  if (products.length === 0) return { data: [], error: null };
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const skus = [...new Set(products.map((p) => p.retailer_sku))];
  const keys = [...new Set(products.map((p) => p.identity_key).filter((k): k is string => !!k))];
  const [bySku, byKey] = await Promise.all([
    fetchAll<LatestPrice>((from, to) =>
      supabase.from("product_latest_price").select("*").in("retailer_sku", skus)
        .order("product_id").range(from, to),
    ),
    keys.length > 0
      ? fetchAll<LatestPrice>((from, to) =>
          supabase.from("product_latest_price").select("*").filter("identity_key", "in", inList(keys))
            .order("product_id").range(from, to),
        )
      : Promise.resolve({ data: [], error: null }),
  ]);
  const error = bySku.error ?? byKey.error;
  if (error) return { data: null, error };

  const unique = new Map<number, LatestPrice>();
  for (const row of [...(bySku.data ?? []), ...(byKey.data ?? [])] as LatestPrice[]) {
    unique.set(row.product_id, row);
  }
  return { data: [...unique.values()], error: null };
}

/** Listings that share a substitute key: similar items, never the same one. */
export async function getSimilarCandidates(keys: string[]): Promise<Result<LatestPrice[]>> {
  if (keys.length === 0) return { data: [], error: null };
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  return fetchAll<LatestPrice>((from, to) =>
    supabase.from("product_latest_price").select("*")
      .filter("substitute_key", "in", inList(keys))
      .order("product_id").range(from, to),
  );
}

/**
 * One stretch of unchanged values for one product, from `price_spans`.
 *
 * Read directly rather than through the daily `price_observations` view: a
 * year of one item at three stores is over a thousand daily rows, which is
 * past Supabase's default response cap, while the same history as spans is a
 * few dozen rows.
 */
export type PriceSpan = Span & { product_id: number };

/**
 * Spans that overlap the days since `sinceIso`, for many products at once:
 * the search rows' sparklines and badges.
 *
 * Chunks of 30 products run in parallel, and each is paginated so a longer
 * window never silently loses its older rows.
 */
export async function getRecentHistory(
  productIds: number[],
  sinceIso: string,
): Promise<Result<PriceSpan[]>> {
  if (productIds.length === 0) return { data: [], error: null };
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const chunks: number[][] = [];
  for (let i = 0; i < productIds.length; i += 30) chunks.push(productIds.slice(i, i + 30));
  const responses = await Promise.all(
    chunks.map((ids) => fetchAll<PriceSpan>((from, to) =>
      supabase
        .from("price_spans")
        .select("*")
        .in("product_id", ids)
        .gte("last_confirmed_on", sinceIso)
        .order("first_observed_on", { ascending: false })
        .order("product_id").range(from, to),
    )),
  );
  const failed = responses.find((r) => r.error);
  if (failed?.error) return { data: null, error: failed.error };
  return { data: responses.flatMap((r) => (r.data ?? []) as PriceSpan[]), error: null };
}

export async function getPriceHistory(productIds: number[]): Promise<Result<PriceSpan[]>> {
  if (productIds.length === 0) return { data: [], error: null };
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  return fetchAll<PriceSpan>((from, to) => supabase
    .from("price_spans")
    .select("*")
    .in("product_id", productIds)
    .order("first_observed_on", { ascending: true })
    .order("product_id").range(from, to));
}

/** One store that is ingested every night. */
export type StoreInfo = {
  id: number;
  store_code: string;
  /** "Real Canadian Superstore - Toronto Don Mills": banner, then place. */
  label: string | null;
  postal_code: string | null;
  /** Where the store is, when known. Null until filled in; see lib/store-scope.ts. */
  lat: number | null;
  lng: number | null;
  banner_slug: string;
  retailer_name: string;
};

type StoreRow = {
  id: number;
  store_code: string;
  label: string | null;
  postal_code: string | null;
  lat: number | null;
  lng: number | null;
  retailers: { banner_slug: string; name: string } | { banner_slug: string; name: string }[] | null;
};

/** The stores Loonie checks, in the order they were added. */
export async function getStores(): Promise<Result<StoreInfo[]>> {
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const { data, error } = await supabase
    .from("stores")
    .select("id, store_code, label, postal_code, lat, lng, retailers(banner_slug, name)")
    .eq("active", true)
    .order("id");

  if (error) return { data: null, error: error.message };
  const stores = ((data ?? []) as StoreRow[]).flatMap((row) => {
    const retailer = Array.isArray(row.retailers) ? row.retailers[0] : row.retailers;
    if (!retailer) return [];
    return [
      {
        id: row.id,
        store_code: row.store_code,
        label: row.label,
        postal_code: row.postal_code,
        lat: row.lat,
        lng: row.lng,
        banner_slug: retailer.banner_slug,
        retailer_name: retailer.name,
      },
    ];
  });
  return { data: stores, error: null };
}

/** One store's nightly run: when it finished and how many listings it saw. */
export type IngestRun = {
  store_id: number;
  run_on: string;
  products_observed: number;
  recorded_at: string;
};

/**
 * Each store's most recent run. The latest 120 runs cover fifteen stores for
 * more than a week, so a store missing here has not run in that long, or has
 * never run (getCheckedStoreIds tells the two apart).
 */
export async function getLatestRuns(): Promise<Result<IngestRun[]>> {
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const { data, error } = await supabase
    .from("ingest_runs")
    .select("store_id, run_on, products_observed, recorded_at")
    .order("run_on", { ascending: false })
    .order("recorded_at", { ascending: false })
    .limit(120);

  if (error) return { data: null, error: error.message };
  const latest = new Map<number, IngestRun>();
  for (const run of (data ?? []) as IngestRun[]) {
    if (!latest.has(run.store_id)) latest.set(run.store_id, run);
  }
  return { data: [...latest.values()], error: null };
}

/**
 * Which of these stores have ever been checked. A store with no recent run is
 * either new, waiting for its first night, or has stopped being checked; only
 * the second is a problem. One small request per store, and only for stores
 * missing from getLatestRuns.
 */
export async function getCheckedStoreIds(storeIds: number[]): Promise<Result<number[]>> {
  if (storeIds.length === 0) return { data: [], error: null };
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const responses = await Promise.all(
    storeIds.map((id) => supabase.from("ingest_runs").select("store_id").eq("store_id", id).limit(1)),
  );
  const failed = responses.find((r) => r.error);
  if (failed?.error) return { data: null, error: failed.error.message };
  return {
    data: responses.flatMap((r) => ((r.data ?? []) as { store_id: number }[]).map((row) => row.store_id)),
    error: null,
  };
}

/**
 * How many rows a store's run wrote on a day: listings whose price, sale or
 * stock changed, plus listings seen for the first time. Counted by the
 * database, so it never meets the 1,000-row response cap.
 */
export async function getChangeCount(storeId: number, day: string): Promise<Result<number>> {
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const { count, error } = await supabase
    .from("price_spans")
    .select("product_id, products!inner(store_id)", { count: "exact", head: true })
    .eq("first_observed_on", day)
    .eq("products.store_id", storeId);

  if (error) return { data: null, error: error.message };
  return { data: count ?? 0, error: null };
}

export async function getCoverage(): Promise<Result<Coverage | null>> {
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const { data, error } = await supabase
    .from("ingest_coverage")
    .select("*")
    .maybeSingle();

  if (error) return { data: null, error: error.message };
  return { data: (data as Coverage) ?? null, error: null };
}

/**
 * Every store's drop and rise counts for the night it last ran: one row per
 * store, so a dozen rows whatever the night was like (price_change_counts,
 * db/migrations/0016; read from a table the nightly run fills since 0023).
 */
export async function getPriceChangeCounts(): Promise<Result<PriceChangeCount[]>> {
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const { data, error } = await supabase
    .from("price_change_counts")
    .select("store_id, changed_on, drops, rises")
    .order("store_id");
  if (error) return { data: null, error: error.message };
  return { data: (data ?? []) as PriceChangeCount[], error: null };
}

export const CHANGES_PAGE_SIZE = 40;

/** Codes of items sold by weight, as a LIKE pattern: they end in "_KG". */
const WEIGHED_PATTERN = "%\\_KG";

export type PriceChangePage = {
  rows: PriceChange[];
  hasMore: boolean;
  /** Every change matching the filters, for "N match"; null if the count was not returned. */
  total: number | null;
};

/**
 * One page of a night's price changes, biggest first: the largest drop by
 * percentage for "down", the largest rise for "up", then by amount, then by
 * product so the order is stable across pages. `storeIds` limits it to those
 * stores; null reads every store. `weighed` keeps only items sold by weight
 * (true) or only packaged ones (false); left out, it reads both. `deal` keeps
 * the changes the store does or does not explain (Deal in lib/changes.ts) and
 * `minPercent` the ones at least that large. `sort` reorders the page by
 * tonight's price or by name instead (Sort in lib/changes.ts). Asks for one row more than it
 * shows, like searchProducts, so "Show more" needs no count; the exact count
 * comes back too, for the filtered total.
 */
export type PriceChangeOptions = {
  day: string;
  direction: Direction;
  storeIds: number[] | null;
  limit?: number;
  weighed?: boolean;
  deal?: Deal | null;
  minPercent?: number | null;
  sort?: Sort;
};

export async function getPriceChanges({
  day,
  direction,
  storeIds,
  limit = CHANGES_PAGE_SIZE,
  weighed,
  deal = null,
  minPercent = null,
  sort = "change",
}: PriceChangeOptions): Promise<Result<PriceChangePage>> {
  const supabase = getSupabase();
  if (!supabase) return { data: null, error: MISSING_CREDENTIALS };

  const capped = Math.min(Math.max(limit, 1), MAX_RESULTS);
  const ascending = direction === "down";
  let query = supabase.from("price_changes").select("*", { count: "exact" }).eq("changed_on", day);
  query = direction === "down" ? query.lt("change_cents", 0) : query.gt("change_cents", 0);
  if (storeIds !== null) query = query.in("store_id", storeIds);
  // The same rule as isWeighed (lib/changes.ts), in SQL LIKE: "\_" is a
  // literal underscore, not "any one character".
  if (weighed === true) query = query.like("retailer_sku", WEIGHED_PATTERN);
  if (weighed === false) query = query.not("retailer_sku", "like", WEIGHED_PATTERN);
  // The same rules as changeReason (lib/changes.ts), for one direction each.
  if (deal === "sale") query = query.not("was_price_cents", "is", null);
  if (deal === "ended") query = query.not("previous_was_price_cents", "is", null).is("was_price_cents", null);
  if (deal === "unmarked") {
    query = direction === "down"
      ? query.is("was_price_cents", null)
      : query.or("previous_was_price_cents.is.null,was_price_cents.not.is.null");
  }
  if (minPercent !== null) {
    query = direction === "down" ? query.lte("change_percent", -minPercent) : query.gte("change_percent", minPercent);
  }
  if (sort === "price-asc" || sort === "price-desc") {
    query = query.order("price_cents", { ascending: sort === "price-asc" }).order("raw_name");
  } else if (sort === "name-asc" || sort === "name-desc") {
    query = query.order("raw_name", { ascending: sort === "name-asc" }).order("price_cents");
  } else {
    query = query.order("change_percent", { ascending }).order("change_cents", { ascending });
  }
  const { data, error, count } = await query.order("product_id").limit(capped + 1);

  if (error) return { data: null, error: error.message };
  const rows = (data ?? []) as PriceChange[];
  return { data: { rows: rows.slice(0, capped), hasMore: rows.length > capped, total: count ?? null }, error: null };
}
