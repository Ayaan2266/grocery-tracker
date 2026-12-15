import assert from "node:assert/strict";
import { test } from "node:test";

import {
  badgeFor,
  biggestDrop,
  chartPoints,
  dailyPrices,
  dayNumber,
  daysAtPrice,
  isoDay,
  latestDeal,
  latestSpan,
  pickExample,
  priceLog,
  rangePercent,
  rangeStats,
  suggestedLines,
  summarize,
  windowSpans,
  type Span,
} from "./history.ts";

function span(first: string, last: string, price: number): Span {
  return {
    first_observed_on: first,
    last_confirmed_on: last,
    price_cents: price,
    was_price_cents: null,
    in_stock: true,
  };
}

test("day numbers round-trip", () => {
  assert.equal(isoDay(dayNumber("2026-09-24")), "2026-09-24");
  assert.equal(dayNumber("2026-09-25") - dayNumber("2026-09-24"), 1);
});

test("a single day of history is new, not a verdict", () => {
  assert.equal(summarize([span("2026-09-24", "2026-09-24", 500)], 500)?.kind, "new");
});

test("no history reads null", () => {
  assert.equal(summarize([], 500), null);
});

test("an unchanged price is steady", () => {
  const verdict = summarize([span("2026-09-21", "2026-09-24", 500)], 500);
  assert.equal(verdict?.kind, "steady");
  assert.equal(verdict?.daysTracked, 4);
  assert.equal(verdict?.since, "2026-09-21");
});

test("typical is weighted by days, not by rows", () => {
  // $5.00 for 10 days, $3.00 for 1 day, $6.00 for 1 day.
  const spans = [
    span("2026-09-01", "2026-09-10", 500),
    span("2026-09-11", "2026-09-11", 300),
    span("2026-09-12", "2026-09-12", 600),
  ];
  const verdict = summarize(spans, 600);
  assert.equal(verdict?.typical, 500);
  assert.equal(verdict?.lowest, 300);
  assert.equal(verdict?.highest, 600);
  assert.equal(verdict?.kind, "above");
});

test("today's price is placed against the history", () => {
  const spans = [span("2026-09-01", "2026-09-20", 500), span("2026-09-21", "2026-09-24", 399)];
  assert.equal(summarize(spans, 399)?.kind, "lowest");
  assert.equal(summarize(spans, 450)?.kind, "below");
  assert.equal(summarize(spans, 500)?.kind, "typical");
});

test("the usual price is typical, not the lowest, even when nothing was cheaper", () => {
  // $1.25 for 62 days, one day at $2.17: today's $1.25 is the normal price.
  const spans = [
    span("2026-10-01", "2026-10-31", 125),
    span("2026-11-01", "2026-11-01", 217),
    span("2026-11-02", "2026-12-02", 125),
  ];
  const verdict = summarize(spans, 125);
  assert.equal(verdict?.kind, "typical");
  assert.equal(badgeFor(spans, 125), null);
});

test("the graph has a point at each span edge, one line per series", () => {
  const points = chartPoints([
    { key: "a", spans: [span("2026-09-21", "2026-09-23", 500), span("2026-09-24", "2026-09-24", 450)] },
    { key: "b", spans: [span("2026-09-22", "2026-09-24", 480)] },
  ]);
  assert.deepEqual(
    points.map((p) => [isoDay(p.day), p.a, p.b]),
    [
      ["2026-09-21", 500, null],
      ["2026-09-22", 500, 480],
      ["2026-09-23", 500, 480],
      ["2026-09-24", 450, 480],
    ],
  );
});

test("a day a product went unseen is null, not a price", () => {
  const points = chartPoints([
    { key: "a", spans: [span("2026-09-21", "2026-09-21", 500), span("2026-09-23", "2026-09-23", 500)] },
    { key: "b", spans: [span("2026-09-22", "2026-09-22", 480)] },
  ]);
  assert.deepEqual(
    points.map((p) => p.a),
    [500, null, 500],
  );
});

test("windowing clips spans to the last N days", () => {
  const clipped = windowSpans(
    [span("2026-09-01", "2026-09-20", 500), span("2026-09-21", "2026-09-30", 450)],
    "2026-09-30",
    14,
  );
  assert.deepEqual(
    clipped.map((s) => [s.first_observed_on, s.last_confirmed_on, s.price_cents]),
    [
      ["2026-09-17", "2026-09-20", 500],
      ["2026-09-21", "2026-09-30", 450],
    ],
  );
});

test("daily prices carry a span across its days and leave unseen days empty", () => {
  const values = dailyPrices(
    [span("2026-09-24", "2026-09-26", 500), span("2026-09-28", "2026-09-30", 450)],
    "2026-09-30",
    7,
  );
  assert.deepEqual(values, [500, 500, 500, null, 450, 450, 450]);
});

test("badges read the verdict in a few words", () => {
  const spans = [span("2026-09-21", "2026-09-26", 619), span("2026-09-27", "2026-09-30", 599)];
  assert.deepEqual(badgeFor(spans, 599), { label: "Lowest in 10 days", tone: "good" });
  assert.deepEqual(badgeFor([span("2026-09-21", "2026-09-30", 500)], 500), {
    label: "Steady price",
    tone: "neutral",
  });
  assert.equal(badgeFor([span("2026-09-30", "2026-09-30", 500)], 500), null);
});

test("range positions are clamped and survive a flat range", () => {
  assert.equal(rangePercent(599, 599, 619), 0);
  assert.equal(rangePercent(609, 599, 619), 50);
  assert.equal(rangePercent(700, 599, 619), 100);
  assert.equal(rangePercent(500, 500, 500), 50);
});

test("the latest span and the latest deal are found by date, not by order", () => {
  const sale = { ...span("2026-09-25", "2026-09-27", 549), was_price_cents: 644 };
  const hidden = { ...span("2026-09-10", "2026-09-12", 199), implied_regular_cents: 230 };
  const spans = [span("2026-09-28", "2026-09-30", 644), sale, hidden, span("2026-09-21", "2026-09-24", 644)];
  assert.equal(latestSpan(spans)?.first_observed_on, "2026-09-28");
  assert.deepEqual(latestDeal(spans), { span: sale, regular: 644, declared: true });
  assert.deepEqual(latestDeal([hidden]), { span: hidden, regular: 230, declared: false });
  assert.equal(latestDeal([span("2026-09-21", "2026-09-24", 644)]), null);
});

// Burnbrae eggs at Loblaws, as recorded: on sale, then out of stock, then regular.
const eggs: Span[] = [
  { ...span("2026-09-21", "2026-09-22", 444), was_price_cents: 698 },
  { ...span("2026-09-23", "2026-09-23", 444), was_price_cents: 698, in_stock: false },
  span("2026-09-24", "2026-09-27", 698),
];

test("days at a price add up across spans", () => {
  assert.equal(daysAtPrice(eggs, 698), 4);
  assert.equal(daysAtPrice(eggs, 444), 3);
  assert.equal(daysAtPrice(eggs, 100), 0);
});

test("the price log reads like the history, labelled", () => {
  assert.deepEqual(priceLog(eggs), [
    { from: "2026-09-21", to: "2026-09-22", price: 444, note: "sale", regular: 698 },
    { from: "2026-09-23", to: "2026-09-23", price: 444, note: "out", regular: null },
    { from: "2026-09-24", to: "2026-09-27", price: 698, note: null, regular: null },
  ]);
});

test("the log merges spans that read the same, but not across an unseen day", () => {
  const log = priceLog([
    span("2026-09-21", "2026-09-22", 500),
    span("2026-09-23", "2026-09-24", 500),
    span("2026-09-26", "2026-09-27", 500),
    { ...span("2026-09-28", "2026-09-28", 450), implied_regular_cents: 520 },
  ]);
  assert.deepEqual(
    log.map((e) => [e.from, e.to, e.price, e.note]),
    [
      ["2026-09-21", "2026-09-24", 500, null],
      ["2026-09-26", "2026-09-27", 500, null],
      ["2026-09-28", "2026-09-28", 450, "usual"],
    ],
  );
});

test("the example is the in-stock listing whose price moved most", () => {
  const steady = { id: 1, price: 399, inStock: true, spans: [span("2026-09-21", "2026-09-27", 399)] };
  const moved = { id: 2, price: 698, inStock: true, spans: eggs };
  const movedButOut = { id: 3, price: 199, inStock: false, spans: [span("2026-09-21", "2026-09-22", 250), span("2026-09-23", "2026-09-27", 199)] };
  assert.equal(pickExample([steady, movedButOut, moved]), 2);
  assert.equal(pickExample([steady, movedButOut]), 1);
  assert.equal(pickExample([]), null);
  // A tie on movement goes to the cheaper listing.
  assert.equal(pickExample([{ ...moved, id: 4, price: 800 }, moved]), 2);
});

test("a graph starts with the page's own line and the cheapest store of each other chain", () => {
  const series = [
    { key: "own", primary: true, current: 125, group: "zehrs" },
    { key: "zehrs2", current: 100, group: "zehrs" },
    { key: "lob1", current: 125, group: "loblaw" },
    { key: "lob2", current: 120, group: "loblaw" },
    { key: "rcss", current: 125, group: "superstore" },
    { key: "fort", current: 199, group: "fortinos" },
    { key: "gone", group: "nofrills" },
  ];
  assert.deepEqual(suggestedLines(series, 4), ["own", "lob2", "rcss", "fort"], "one per other chain, in order");
  assert.deepEqual(
    suggestedLines(series, 6),
    ["own", "zehrs2", "lob2", "rcss", "fort", "gone"],
    "a chain with no price still gets its line before a second store of a chain shown",
  );
  assert.deepEqual(
    suggestedLines(series.slice(0, 4), 4),
    ["own", "zehrs2", "lob1", "lob2"],
    "too few chains: the cheapest of the rest fill the room",
  );
  assert.deepEqual(suggestedLines([{ key: "own", primary: true }], 4), ["own"]);
});

test("range stats: now, lowest, a day-weighted average and highest, with when", () => {
  const spans = [
    span("2026-09-24", "2026-10-01", 217),
    span("2026-10-02", "2026-10-20", 125),
    // Split on a value the graph does not show: still one stretch at $1.25.
    span("2026-10-21", "2026-11-07", 125),
  ];
  const stats = rangeStats(spans)!;
  assert.equal(stats.current, 125);
  assert.equal(stats.lowest, 125);
  assert.equal(stats.highest, 217);
  assert.equal(stats.average, Math.round((217 * 8 + 125 * 37) / 45));
  assert.deepEqual([stats.lowestFrom, stats.lowestTo], ["2026-10-02", "2026-11-07"]);
  assert.deepEqual([stats.highestFrom, stats.highestTo], ["2026-09-24", "2026-10-01"]);
  assert.equal(rangeStats([]), null);
});

test("range stats: the latest stretch at a price, not one before a gap", () => {
  const spans = [span("2026-09-01", "2026-09-05", 300), span("2026-09-06", "2026-09-09", 400), span("2026-09-12", "2026-09-14", 300)];
  const stats = rangeStats(spans)!;
  assert.deepEqual([stats.lowestFrom, stats.lowestTo], ["2026-09-12", "2026-09-14"]);
});

test("the biggest drop is the largest fall between back-to-back prices", () => {
  const spans = [span("2026-09-01", "2026-09-05", 300), span("2026-09-06", "2026-09-09", 250), span("2026-09-10", "2026-09-12", 400), span("2026-09-13", "2026-09-14", 200)];
  assert.deepEqual(biggestDrop(spans), { day: "2026-09-13", from: 400, to: 200 });
  assert.equal(biggestDrop([span("2026-09-01", "2026-09-05", 300), span("2026-09-06", "2026-09-09", 350)]), null);
});
