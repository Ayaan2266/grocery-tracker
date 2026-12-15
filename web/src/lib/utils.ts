const money = new Intl.NumberFormat("en-CA", { style: "currency", currency: "CAD" });

/** Prices are stored as integer cents. Format at the edge, never in the DB. */
export function formatCents(cents: number | null): string {
  if (cents === null) return "—";
  return money.format(cents / 100);
}

/** "28,016": a whole number with thousands separators. */
export function formatCount(n: number): string {
  return n.toLocaleString("en-CA");
}

/** "$1.56/100g". Returns null when there is no unit price to show. */
export function formatUnitPrice(
  cents: number | null,
  quantity: number | null,
  unit: string | null,
): string | null {
  if (cents === null || quantity === null || !unit) return null;
  const amount = formatCents(cents);
  return unit === "ea" ? `${amount} each` : `${amount}/${quantity}${unit}`;
}

/** "Sep 22" for an ISO date, without dragging in a date library. */
export function formatDay(iso: string): string {
  const [year, month, day] = iso.split("-").map(Number);
  return new Date(Date.UTC(year, month - 1, day)).toLocaleDateString("en-CA", {
    month: "short",
    day: "numeric",
    timeZone: "UTC",
  });
}

/**
 * Map.groupBy, for code that also runs in the browser: Safari has it only from
 * 17.4 and Chrome from 117, Next supports older ones (Safari 16.4) and does not
 * polyfill it there. Groups keep the order items arrive in.
 */
export function groupBy<T, K>(items: Iterable<T>, key: (item: T) => K): Map<K, T[]> {
  const groups = new Map<K, T[]>();
  for (const item of items) {
    const k = key(item);
    const group = groups.get(k);
    if (group) group.push(item);
    else groups.set(k, [item]);
  }
  return groups;
}
