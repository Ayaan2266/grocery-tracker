/**
 * Price-history maths for the product page: the graph's points and the "is
 * this a good price?" verdict.
 *
 * No imports, so `npm test` can run it on plain Node without a bundler.
 *
 * History arrives as spans (see db/migrations/0006): one row per unbroken
 * stretch of identical values, first_observed_on .. last_confirmed_on.
 */

export type Span = {
  first_observed_on: string;
  last_confirmed_on: string;
  price_cents: number;
  was_price_cents: number | null;
  implied_regular_cents?: number | null;
  in_stock: boolean;
};

const DAY_MS = 86_400_000;

/** Whole days since 1970-01-01 for an ISO date, in UTC. */
export function dayNumber(iso: string): number {
  const [year, month, day] = iso.split("-").map(Number);
  return Date.UTC(year, month - 1, day) / DAY_MS;
}

/** The ISO date for a day number. */
export function isoDay(day: number): string {
  return new Date(day * DAY_MS).toISOString().slice(0, 10);
}

function spanDays(span: Span): number {
  return dayNumber(span.last_confirmed_on) - dayNumber(span.first_observed_on) + 1;
}

export type VerdictKind = "new" | "steady" | "lowest" | "below" | "typical" | "above";

export type Verdict = {
  kind: VerdictKind;
  lowest: number;
  highest: number;
  /** The middle daily price: a day-weighted median. */
  typical: number;
  /** Calendar days from the first day seen to the last, inclusive. */
  daysTracked: number;
  since: string;
};

/**
 * How today's price compares with everything recorded for this listing.
 *
 * Weighted by days, so a price that held for three weeks counts for more
 * than a one-day blip. Returns null when there is no history at all.
 */
export function summarize(spans: Span[], current: number): Verdict | null {
  if (spans.length === 0) return null;

  const first = Math.min(...spans.map((s) => dayNumber(s.first_observed_on)));
  const last = Math.max(...spans.map((s) => dayNumber(s.last_confirmed_on)));
  const prices = spans.map((s) => s.price_cents);
  const lowest = Math.min(...prices);
  const highest = Math.max(...prices);

  const byPrice = [...spans].sort((a, b) => a.price_cents - b.price_cents);
  const total = byPrice.reduce((sum, s) => sum + spanDays(s), 0);
  let seen = 0;
  let typical = byPrice[0].price_cents;
  for (const span of byPrice) {
    seen += spanDays(span);
    if (seen * 2 >= total) {
      typical = span.price_cents;
      break;
    }
  }

  const daysTracked = last - first + 1;
  const base = { lowest, highest, typical, daysTracked, since: isoDay(first) };

  if (daysTracked < 2) return { kind: "new", ...base };
  if (lowest === highest) return { kind: "steady", ...base };
  // Only a price under the usual one is a low. A price that has held for
  // weeks is "typical" even when it is also the lowest seen, so a one-day
  // spike cannot make the normal price read as a deal.
  if (current <= lowest && current < typical) return { kind: "lowest", ...base };
  if (current < typical) return { kind: "below", ...base };
  if (current > typical) return { kind: "above", ...base };
  return { kind: "typical", ...base };
}

export type Series = { key: string; spans: Span[] };

export type ChartPoint = { day: number } & Record<string, number | null>;

/**
 * Points for a step graph with one line per series.
 *
 * Every span contributes its first and last day, so a price that held for a
 * fortnight draws as a flat line rather than a slope. At each of those days a
 * series has the price of the span covering it, or null when it was not seen
 * that day; the graph bridges nulls, so a day a product went unseen does not
 * break its line.
 */
export function chartPoints(series: Series[]): ChartPoint[] {
  const days = new Set<number>();
  for (const { spans } of series) {
    for (const span of spans) {
      days.add(dayNumber(span.first_observed_on));
      days.add(dayNumber(span.last_confirmed_on));
    }
  }

  return [...days]
    .sort((a, b) => a - b)
    .map((day) => {
      const point: ChartPoint = { day };
      for (const { key, spans } of series) {
        const covering = spans.find(
          (s) => dayNumber(s.first_observed_on) <= day && day <= dayNumber(s.last_confirmed_on),
        );
        point[key] = covering ? covering.price_cents : null;
      }
      return point;
    });
}

/** Lines a price graph starts with. More than this reads as a tangle. */
export const CHART_DEFAULT_LINES = 4;

/** The most lines a reader can tick on at once, the page's own included. */
export const CHART_MAX_LINES = 5;

type Line = { key: string; primary?: boolean; current?: number; group?: string };

/**
 * The keys of the lines a graph starts with, at most `max`: the page's own
 * listing, then the cheapest store of each other chain (`group`), then the
 * cheapest of the rest while there is room. A line with no latest price comes
 * last. Keys come back in the series' own order, so the chips never reshuffle.
 */
export function suggestedLines<T extends Line>(series: T[], max: number): string[] {
  const price = (s: T) => s.current ?? Number.MAX_SAFE_INTEGER;
  const ranked = [...series].sort(
    (a, b) => Number(b.primary ?? false) - Number(a.primary ?? false) || price(a) - price(b),
  );
  const kept = new Set<T>();
  const chains = new Set<string>();
  for (const s of ranked) {
    const chain = s.group ?? s.key;
    if (kept.size < max && !chains.has(chain)) {
      kept.add(s);
      chains.add(chain);
    }
  }
  for (const s of ranked) if (kept.size < max) kept.add(s);
  return series.filter((s) => kept.has(s)).map((s) => s.key);
}

export type RangeStats = {
  /** The price on the last day in range. */
  current: number;
  lowest: number;
  highest: number;
  /** Day-weighted mean, to the cent: a price that held for three weeks counts for more than a one-day blip. */
  average: number;
  /** The most recent unbroken stretch at the lowest price. */
  lowestFrom: string;
  lowestTo: string;
  /** The most recent unbroken stretch at the highest price. */
  highestFrom: string;
  highestTo: string;
};

/**
 * The most recent run of back-to-back spans at `price`. Spans also split on
 * values the graph does not show, such as a unit price, so a run can be
 * several spans long.
 */
function latestRunAt(sorted: Span[], price: number): { from: string; to: string } {
  let end = -1;
  for (let i = sorted.length - 1; i >= 0; i -= 1) {
    if (sorted[i].price_cents === price) {
      end = i;
      break;
    }
  }
  let start = end;
  while (
    start > 0 &&
    sorted[start - 1].price_cents === price &&
    dayNumber(sorted[start - 1].last_confirmed_on) + 1 >= dayNumber(sorted[start].first_observed_on)
  ) {
    start -= 1;
  }
  return { from: sorted[start].first_observed_on, to: sorted[end].last_confirmed_on };
}

/**
 * Now, lowest, average and highest for one listing's spans (already clipped
 * to the range shown). Null when there are none.
 */
export function rangeStats(spans: Span[]): RangeStats | null {
  if (spans.length === 0) return null;
  const sorted = [...spans].sort((a, b) => a.first_observed_on.localeCompare(b.first_observed_on));
  const prices = sorted.map((s) => s.price_cents);
  const lowest = Math.min(...prices);
  const highest = Math.max(...prices);
  let total = 0;
  let days = 0;
  for (const s of sorted) {
    total += s.price_cents * spanDays(s);
    days += spanDays(s);
  }
  const low = latestRunAt(sorted, lowest);
  const high = latestRunAt(sorted, highest);
  return {
    current: latestSpan(sorted)!.price_cents,
    lowest,
    highest,
    average: Math.round(total / days),
    lowestFrom: low.from,
    lowestTo: low.to,
    highestFrom: high.from,
    highestTo: high.to,
  };
}

/** The biggest single drop in a listing's price, for the graph's one callout. */
export function biggestDrop(spans: Span[]): { day: string; from: number; to: number } | null {
  const sorted = [...spans].sort((a, b) => a.first_observed_on.localeCompare(b.first_observed_on));
  let best: { day: string; from: number; to: number } | null = null;
  for (let i = 1; i < sorted.length; i += 1) {
    const from = sorted[i - 1].price_cents;
    const to = sorted[i].price_cents;
    if (to < from && (!best || from - to >= best.from - best.to)) {
      best = { day: sorted[i].first_observed_on, from, to };
    }
  }
  return best;
}

/** The span covering a day, for the graph's tooltip. */
export function spanOn(spans: Span[], day: number): Span | undefined {
  return spans.find(
    (s) => dayNumber(s.first_observed_on) <= day && day <= dayNumber(s.last_confirmed_on),
  );
}

/**
 * The spans covering the `days` days ending on `endIso`, clipped to that
 * window. Used for the search rows, which only fetch recent history.
 */
export function windowSpans(spans: Span[], endIso: string, days: number): Span[] {
  const end = dayNumber(endIso);
  const start = end - days + 1;
  return spans
    .filter((s) => dayNumber(s.last_confirmed_on) >= start && dayNumber(s.first_observed_on) <= end)
    .map((s) => ({
      ...s,
      first_observed_on: isoDay(Math.max(dayNumber(s.first_observed_on), start)),
      last_confirmed_on: isoDay(Math.min(dayNumber(s.last_confirmed_on), end)),
    }));
}

/**
 * One value per day for the `days` days ending on `endIso`: the price that
 * day, or null when the product was not seen. The input to a sparkline.
 */
export function dailyPrices(spans: Span[], endIso: string, days: number): (number | null)[] {
  const end = dayNumber(endIso);
  const out: (number | null)[] = [];
  for (let day = end - days + 1; day <= end; day += 1) {
    out.push(spanOn(spans, day)?.price_cents ?? null);
  }
  return out;
}

export type Badge = { label: string; tone: "good" | "neutral" | "bad" };

/** A one-line verdict for a search row, from recent history only. */
export function badgeFor(spans: Span[], current: number): Badge | null {
  const verdict = summarize(spans, current);
  if (!verdict) return null;
  switch (verdict.kind) {
    case "lowest":
      return { label: `Lowest in ${verdict.daysTracked} days`, tone: "good" };
    case "below":
      return { label: "Below typical", tone: "good" };
    case "above":
      return { label: "Above typical", tone: "bad" };
    case "steady":
      return { label: "Steady price", tone: "neutral" };
    default:
      return null;
  }
}

/** Where a price sits between low and high, as a percentage from 0 to 100. */
export function rangePercent(price: number, low: number, high: number): number {
  if (high <= low) return 50;
  return Math.min(100, Math.max(0, ((price - low) / (high - low)) * 100));
}

/** The most recent span: the one today's price comes from. */
export function latestSpan(spans: Span[]): Span | undefined {
  let latest: Span | undefined;
  for (const span of spans) {
    if (!latest || span.last_confirmed_on > latest.last_confirmed_on) latest = span;
  }
  return latest;
}

export type Deal = {
  span: Span;
  regular: number;
  /** True when the store printed the regular price; false when it is inferred. */
  declared: boolean;
};

/** The most recent stretch sold below a regular price, for the graph's deal tag. */
export function latestDeal(spans: Span[]): Deal | null {
  let found: Deal | null = null;
  for (const span of spans) {
    const regular = span.was_price_cents ?? span.implied_regular_cents ?? null;
    if (regular === null || regular <= span.price_cents) continue;
    if (!found || span.last_confirmed_on > found.span.last_confirmed_on) {
      found = { span, regular, declared: span.was_price_cents !== null };
    }
  }
  return found;
}

/** Days a listing sat at a price, across all its spans. */
export function daysAtPrice(spans: Span[], price: number): number {
  return spans.filter((s) => s.price_cents === price).reduce((sum, s) => sum + spanDays(s), 0);
}

export type LogEntry = {
  from: string;
  to: string;
  price: number;
  /** "sale": the store's own was-price. "usual": an inferred regular price. "out": listed but out of stock. */
  note: "sale" | "usual" | "out" | null;
  regular: number | null;
};

/**
 * The history as a reader would tell it: oldest first, one line per stretch
 * of the same shown price and label. Spans also split on values the log does
 * not show, such as a unit price, so back-to-back spans that read the same
 * are merged. A day the listing went unseen still starts a new line.
 */
export function priceLog(spans: Span[]): LogEntry[] {
  const sorted = [...spans].sort((a, b) => a.first_observed_on.localeCompare(b.first_observed_on));
  const out: LogEntry[] = [];
  for (const s of sorted) {
    const wasPrice = s.was_price_cents ?? null;
    const implied = s.implied_regular_cents ?? null;
    const note: LogEntry["note"] = !s.in_stock
      ? "out"
      : wasPrice !== null && wasPrice > s.price_cents
        ? "sale"
        : implied !== null && implied > s.price_cents
          ? "usual"
          : null;
    const regular = note === "sale" ? wasPrice : note === "usual" ? implied : null;
    const last = out[out.length - 1];
    if (
      last &&
      dayNumber(s.first_observed_on) === dayNumber(last.to) + 1 &&
      last.price === s.price_cents &&
      last.note === note &&
      last.regular === regular
    ) {
      last.to = s.last_confirmed_on;
      continue;
    }
    out.push({ from: s.first_observed_on, to: s.last_confirmed_on, price: s.price_cents, note, regular });
  }
  return out;
}

export type Candidate = { id: number; price: number; inStock: boolean; spans: Span[] };

/**
 * The listing that best shows the verdict at work: in stock, with the most
 * distinct prices in its history, then the most changes, then the cheapest.
 */
export function pickExample(candidates: Candidate[]): number | null {
  const score = (c: Candidate) => [
    c.inStock ? 1 : 0,
    new Set(c.spans.map((s) => s.price_cents)).size,
    c.spans.length,
    -c.price,
  ];
  // Compare scores left to right: the first place they differ decides.
  const beats = (a: number[], b: number[]) => {
    const i = a.findIndex((v, k) => v !== b[k]);
    return i !== -1 && a[i] > b[i];
  };
  let best: { id: number; score: number[] } | null = null;
  for (const c of candidates) {
    const s = score(c);
    if (!best || beats(s, best.score)) best = { id: c.id, score: s };
  }
  return best?.id ?? null;
}
