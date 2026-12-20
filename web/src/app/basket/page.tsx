import type { Metadata } from "next";
import type { CSSProperties } from "react";
import Link from "@/components/link";
import { Minus, Plus, X } from "lucide-react";

import { changeQuantity, clearBasket, removeFromBasket } from "@/app/basket/actions";
import { ProductPhoto } from "@/components/product-photo";
import { SearchForm } from "@/components/search-form";
import { SiteFooter } from "@/components/site-footer";
import { SiteHeader } from "@/components/site-header";
import { StoreDot, StoreScopeRow } from "@/components/store-scope";
import { readBasket } from "@/lib/basket-server";
import { buildBasketLines, rankTotals, summarizeBasket, type BasketLine, type BasketTotal } from "@/lib/basket-pricing";
import {
  getProducts,
  getSameItemCandidates,
  getSimilarCandidates,
} from "@/lib/queries";
import { loadScopedStores } from "@/lib/store-scope";
import { BANNER_SHORT, storeArea, storeName } from "@/lib/stores";
import { formatCents, formatDay, formatUnitPrice } from "@/lib/utils";

// One browser's cookie, so there is nothing here for a search engine.
export const metadata: Metadata = { title: "Basket | Loonie", robots: { index: false } };

type Store = {
  id: number;
  slug: string;
  name: string;
  area: string | null;
  /** Which of its banner's stores this is: index into STORE_MARKS. */
  mark: number;
  /** Its banner is at another store here too, so the cell names the place. */
  repeated: boolean;
};

type Line = BasketLine;

function QuantityControls({ productId, quantity }: { productId: number; quantity: number }) {
  return (
    <div className="qty-controls">
      <form action={changeQuantity}>
        <input type="hidden" name="productId" value={productId} />
        <input type="hidden" name="delta" value={-1} />
        <button type="submit" aria-label="One fewer"><Minus size={15} aria-hidden="true" /></button>
      </form>
      <span aria-label={`Quantity ${quantity}`}>{quantity}</span>
      <form action={changeQuantity}>
        <input type="hidden" name="productId" value={productId} />
        <input type="hidden" name="delta" value={1} />
        <button type="submit" aria-label="One more"><Plus size={15} aria-hidden="true" /></button>
      </form>
      <form action={removeFromBasket}>
        <input type="hidden" name="productId" value={productId} />
        <button type="submit" className="qty-remove" aria-label="Remove from basket"><X size={15} aria-hidden="true" /></button>
      </form>
    </div>
  );
}

type StoreTotal = BasketTotal & { store: Store };

/**
 * Store totals listed before the rest fold away: ten stores run a phone
 * screen long above the basket itself. Best first, so the fold hides the
 * dearest. One left over is shown rather than folded.
 */
const TOTALS_SHOWN = 5;

function coverageNote({ missing, outOfStock }: StoreTotal): string {
  const parts: string[] = [];
  if (missing > 0) parts.push(`Missing ${missing} item${missing === 1 ? "" : "s"}`);
  if (outOfStock > 0) parts.push(`${outOfStock} out of stock`);
  return parts.length > 0 ? parts.join(" · ") : "Has everything";
}

/** "Old Cheddar at Loblaws, the rest at Superstore": where the cheapest mix buys each product. */
function mixDescription(lines: Line[], storeName: (id: number) => string, incomplete: boolean): string {
  const byStore = new Map<number, string[]>();
  for (const line of lines) {
    if (!line.cheapest) continue;
    const names = byStore.get(line.cheapest.store_id) ?? [];
    names.push(line.product.raw_name);
    byStore.set(line.cheapest.store_id, names);
  }
  const groups = [...byStore.entries()].sort((a, b) => b[1].length - a[1].length);
  if (groups.length === 0) return "";
  if (groups.length === 1) return `${incomplete ? "Available items" : "Everything"} at ${storeName(groups[0][0])}`;
  const [main, ...others] = groups;
  const parts = others.map(([id, names]) => `${names.join(", ")} at ${storeName(id)}`);
  parts.push(main[1].length > 1 ? `the rest at ${storeName(main[0])}` : `${main[1][0]} at ${storeName(main[0])}`);
  return parts.join(", ");
}

function BasketSummary({
  lines,
  totals,
  bestComplete,
  mixTotal,
  mixMissing,
  storeName,
}: {
  lines: Line[];
  totals: StoreTotal[];
  bestComplete: StoreTotal | null;
  mixTotal: number;
  mixMissing: number;
  storeName: (id: number) => string;
}) {
  const top = Math.max(...totals.map((t) => t.total), 1);
  const saving = bestComplete ? bestComplete.total - mixTotal : 0;
  const mixNote = mixDescription(lines, storeName, mixMissing > 0);
  const ranked = rankTotals(totals);
  const row = (t: StoreTotal) => (
    <li key={t.store.id} className={bestComplete?.store.id === t.store.id ? "is-best" : undefined}>
      <StoreDot slug={t.store.slug} mark={t.store.mark} />
      <strong>{t.store.name}</strong>
      <small>{coverageNote(t)}</small>
      <span className="store-totals-amount">{formatCents(t.total)}</span>
      {t.store.area && <span className="store-totals-area">{t.store.area}</span>}
      <span className="store-totals-bar" aria-hidden="true">
        <span style={{ width: `${(t.total / top) * 100}%` }} />
      </span>
    </li>
  );
  // The rest fold behind a native disclosure, so it opens with JavaScript off.
  const folded = ranked.length - TOTALS_SHOWN > 1 ? ranked.slice(TOTALS_SHOWN) : [];
  return (
    <aside className="basket-summary" aria-label="Store totals">
      <h2>Store totals</h2>
      <ul className="store-totals">{ranked.slice(0, ranked.length - folded.length).map(row)}</ul>
      {folded.length > 0 && (
        <details className="store-totals-more">
          <summary>Show {folded.length} more stores</summary>
          <ul className="store-totals">{folded.map(row)}</ul>
        </details>
      )}
      {bestComplete ? (
        <div className="summary-card summary-best">
          <p className="section-label">Best single shop</p>
          <p className="summary-card-amount">
            {bestComplete.store.name} · {formatCents(bestComplete.total)}
          </p>
          <p>
            Everything on your list in one trip
            {bestComplete.store.area ? ` to ${bestComplete.store.name} ${bestComplete.store.area}` : ""}.
          </p>
        </div>
      ) : (
        <div className="summary-card">
          <p className="section-label">Best single shop</p>
          <p>No one store has everything in stock. The cheapest mix below covers what it can.</p>
        </div>
      )}
      <div className="summary-card summary-mix">
        <p className="section-label">{mixMissing > 0 ? "Cheapest available mix" : "Cheapest mix"}</p>
        <p className="summary-card-amount">
          {formatCents(mixTotal)}
          {saving > 0 && <> · saves {formatCents(saving)}</>}
        </p>
        {mixNote && <p>{mixNote}.</p>}
        {mixMissing > 0 && <p>{mixMissing} product{mixMissing === 1 ? " is" : "s are"} unavailable in the selected stores and excluded from this total.</p>}
      </div>
    </aside>
  );
}

function StoreCell({ line, store }: { line: Line; store: Store }) {
  const listing = line.byStore.get(store.id);
  const unavailable = line.outOfStock.get(store.id);
  const notSeen = line.notSeen.get(store.id);
  const isCheapest = listing && line.byStore.size > 1 && listing.price_cents === line.cheapest?.price_cents;
  return (
    <li className={isCheapest ? "store-cell is-cheapest" : "store-cell"} title={store.area ?? undefined}>
      <span className="store-cell-label">
        <span className="store-cell-name">
          <StoreDot slug={store.slug} mark={store.mark} />
          {store.name}
        </span>
        {store.repeated && store.area && <span className="store-cell-area">{store.area}</span>}
      </span>
      {listing ? (
        <span className="store-cell-price">
          <strong>{formatCents(listing.price_cents * line.quantity)}</strong>
          {line.quantity > 1 && <small>{formatCents(listing.price_cents)} each</small>}
        </span>
      ) : (
        <small className={unavailable ? "stock-label" : undefined}>
          {unavailable ? "Out of stock" : notSeen ? `Last seen ${formatDay(notSeen.observed_on)}` : "Not listed"}
        </small>
      )}
    </li>
  );
}

/**
 * "Similar for less": the cheapest different product with the same
 * description and size, when it beats this one's best unit price. A
 * suggestion only; the totals above never include it.
 */
function CheaperSimilar({ line }: { line: Line }) {
  const similar = line.cheaperSimilar;
  if (!similar) return null;
  const unit = formatUnitPrice(similar.unit_price_cents, similar.comparison_quantity, similar.comparison_unit);
  const ours = line.cheapest
    ? formatUnitPrice(line.cheapest.unit_price_cents, line.cheapest.comparison_quantity, line.cheapest.comparison_unit)
    : null;
  return (
    <p className="similar-hint">
      <span className="similar-hint-label">Similar for less</span>
      <ProductPhoto url={similar.image_url} variant="mini" />
      <Link href={`/product/${similar.product_id}`}>
        {[similar.brand, similar.raw_name].filter(Boolean).join(" ")}
      </Link>{" "}
      at {storeName(similar.banner_slug, similar.retailer_name, similar.store_label)} · {formatCents(similar.price_cents)}
      {unit && ours && <> · {unit} against {ours}</>}
    </p>
  );
}

function EmptyBasket() {
  return (
    <div className="empty-state basket-empty">
      <p>Your basket is empty.</p>
      <p>
        Search for groceries and tap <strong>Add to basket</strong>. Loonie then shows what the whole
        list costs at each store. Try <Link href="/?q=milk#prices">milk</Link> or{" "}
        <Link href="/?q=bread#prices">bread</Link>.
      </p>
    </div>
  );
}

export default async function BasketPage() {
  const basket = await readBasket();
  const ids = [...basket.keys()];
  const [scoped, products] = await Promise.all([loadScopedStores(), getProducts(ids)]);
  const items = (products.data ?? []).filter((p) => basket.has(p.product_id));
  const [listings, similarCandidates] = await Promise.all([
    getSameItemCandidates(items),
    getSimilarCandidates([
      ...new Set(items.map((p) => p.substitute_key).filter((k): k is string => !!k)),
    ]),
  ]);
  const error = scoped.error ?? products.error ?? listings.error;
  const foundIds = new Set(items.map((product) => product.product_id));
  const unavailableIds = ids.filter((id) => !foundIds.has(id));

  const lines = buildBasketLines(
    basket, items, listings.data ?? [], similarCandidates.data ?? [], scoped.storeIds,
  );

  // Every store in scope that carries any item in the list, in a stable order.
  // Built from the matched listings, not every candidate: a store whose only
  // candidate is a different product would show a column of "Not listed".
  const stores = new Map<number, Store>();
  const listed = (line: Line) => [...line.byStore.values(), ...line.outOfStock.values(), ...line.notSeen.values()];
  for (const listing of lines.flatMap(listed)) {
    stores.set(listing.store_id, {
      id: listing.store_id,
      slug: listing.banner_slug,
      name: BANNER_SHORT[listing.banner_slug] ?? listing.retailer_name,
      area: storeArea(listing.store_label),
      mark: scoped.marks.get(listing.store_id) ?? 0,
      repeated: false,
    });
  }
  const storeList = [...stores.values()].sort((a, b) => a.id - b.id);
  for (const store of storeList) store.repeated = storeList.some((s) => s.slug === store.slug && s.id !== store.id);
  // Up to five stores fit on one row; more split into two even rows (7 is 4 + 3).
  const columns = Math.max(1, storeList.length <= 5 ? storeList.length : Math.ceil(storeList.length / 2));

  const summary = summarizeBasket(lines, storeList.map((store) => store.id), unavailableIds.length);
  const totals: StoreTotal[] = summary.totals.map((total) => ({
    ...total,
    store: stores.get(total.storeId)!,
  }));
  const bestComplete = totals.find((total) => total.storeId === summary.bestComplete?.storeId) ?? null;
  const itemCount = lines.reduce((sum, line) => sum + line.quantity, 0);
  // Where each part of the cheapest mix is bought, place included: a mix can
  // span stores a long way apart.
  const storeName = (id: number) => {
    const store = stores.get(id);
    if (!store) return "another store";
    return store.area ? `${store.name} ${store.area}` : store.name;
  };

  return (
    <main>
      <div className="site-shell" id="top">
        <div className="hero-wrap hero-wrap-compact">
          <SiteHeader current="basket" />
          <div className="compact-search">
            <SearchForm compact />
          </div>
        </div>

        <article className="basket-page">
          <div className="section-heading">
            <div>
              <p className="section-label">Your basket</p>
              <h1>Where is your list cheapest?</h1>
              <p>
                {lines.length > 0
                  ? `${lines.length} product${lines.length === 1 ? "" : "s"} · ${itemCount} item${itemCount === 1 ? "" : "s"} · latest recorded prices`
                  : "Add groceries from any search and compare the total at each store."}
              </p>
            </div>
            {basket.size > 0 && (
              <form action={clearBasket}>
                <button type="submit" className="clear-search clear-basket">Empty basket</button>
              </form>
            )}
          </div>

          {error && (
            <div role="alert" className="data-alert">Price data is unavailable right now. Please try again soon.</div>
          )}

          {!error && unavailableIds.length > 0 && (
            <div role="status" className="data-alert">
              <p>Some products in your basket no longer have price data. They are excluded from totals.</p>
              {unavailableIds.map((id) => (
                <form key={id} action={removeFromBasket}>
                  <input type="hidden" name="productId" value={id} />
                  <button type="submit">Remove unavailable product {id}</button>
                </form>
              ))}
            </div>
          )}

          {!error && (basket.size === 0 ? (
            <EmptyBasket />
          ) : lines.length > 0 ? (
            <div className="basket-layout">
              <BasketSummary
                lines={lines}
                totals={totals}
                bestComplete={bestComplete}
                mixTotal={summary.mixTotal}
                mixMissing={summary.mixMissing}
                storeName={storeName}
              />
              <div className="basket-items">
                <ul className="basket-list">
                  {lines.map((line) => (
                    <li key={line.product.product_id} className="basket-item">
                      <div className="basket-item-head">
                        <div className="basket-item-title">
                          <ProductPhoto url={line.product.image_url} variant="thumb" />
                          <div className="row-text">
                            <h2>
                              <Link href={`/product/${line.product.product_id}`}>{line.product.raw_name}</Link>
                            </h2>
                            <p>{[line.product.brand, line.product.package_size].filter(Boolean).join(" · ") || "Grocery item"}</p>
                          </div>
                        </div>
                        <QuantityControls productId={line.product.product_id} quantity={line.quantity} />
                      </div>
                      <ul
                        className={storeList.length > 4 ? "store-cells is-many" : "store-cells"}
                        aria-label={`${line.product.raw_name} at each store`}
                        style={{ "--columns": columns } as CSSProperties}
                      >
                        {storeList.map((store) => (
                          <StoreCell key={store.id} line={line} store={store} />
                        ))}
                      </ul>
                      <CheaperSimilar line={line} />
                    </li>
                  ))}
                </ul>
                <p className="price-note">
                  Totals count the same item only: the product code the stores share, or the same brand,
                  name and package under another code. Similar items are suggestions and never counted.
                  Out-of-stock listings are left out. Prices are recorded snapshots, not checkout quotes.
                </p>
                <StoreScopeRow scoped={scoped} where="results" />
              </div>
            </div>
          ) : null)}
        </article>

        <SiteFooter />
      </div>
    </main>
  );
}
