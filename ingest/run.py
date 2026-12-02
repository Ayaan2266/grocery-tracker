"""Ingestion entry point.

    python -m ingest.run --dry-run    # fetch and normalize, write nothing
    python -m ingest.run              # write to Postgres

Exit codes:
    0  every targeted store ingested
    1  at least one store failed
    2  HTTP 403 -- stop signal, see AccessDenied in sources/loblaw.py
    3  --fallback had to run the night itself: every store ingested, but the
       on-time start did not happen or did not finish
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from ingest.config import ConfigError, load_settings
from ingest.normalize import (
    DISAGREEMENT_TOLERANCE,
    NormalizedPrice,
    normalize_entry,
    unit_price_disagreement,
)
from ingest.sources.loblaw import (
    AccessDenied,
    IngestError,
    LoblawClient,
)

log = logging.getLogger("ingest")

TARGETS_PATH = Path(__file__).parent / "targets.json"

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_ACCESS_DENIED = 2
EXIT_FALLBACK_RAN = 3

# When Supabase starts the night on time: '10 7 * * *' in db/ops/nightly_dispatch.sql,
# and the same cron in .github/workflows/ingest.yml asks GitHub for its fallback.
# test_run.py holds all three to the same time.
ON_TIME_START_UTC = time(7, 10)


@dataclass(frozen=True)
class StoreTarget:
    banner: str
    store_code: str
    label: str

    @property
    def key(self) -> str:
        return f"{self.banner}/{self.store_code}"


@dataclass
class Targets:
    stores: list[StoreTarget]
    canary_terms: tuple[str, ...]
    search_terms: list[str]


@dataclass
class StoreOutcome:
    target: StoreTarget
    fetched: int = 0
    normalized: int = 0
    skipped_no_price: int = 0
    on_sale: int = 0
    unit_priced: int = 0
    unit_price_mismatches: int = 0
    # Deals with no wasPrice whose regular price was inferred and stored.
    implied_deals: int = 0
    recorded: int = 0
    already_present: int = 0
    # Rows actually added: price changes, new products, and products back after
    # a run without them. Everything else in `recorded` extended a span.
    spans_opened: int = 0
    error: str | None = None
    rows: list[NormalizedPrice] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.error is None


def load_targets(path: Path = TARGETS_PATH) -> Targets:
    """Load the store and term list. Terms are flattened and de-duplicated."""
    raw = json.loads(path.read_text(encoding="utf-8"))

    stores = [
        StoreTarget(
            banner=entry["banner"],
            store_code=str(entry["store_code"]),
            label=entry.get("label", ""),
        )
        for entry in raw["stores"]
    ]

    seen: dict[str, None] = {}
    for group in raw["search_terms"].values():
        for term in group:
            cleaned = term.strip()
            if cleaned:
                seen.setdefault(cleaned, None)

    return Targets(
        stores=stores,
        canary_terms=tuple(raw.get("canary_terms", ())),
        search_terms=list(seen),
    )


def ingest_store(
    client: LoblawClient,
    target: StoreTarget,
    terms: list[str],
    canary_terms: tuple[str, ...],
    observed_on: date,
) -> StoreOutcome:
    """Fetch and normalize one store. Does not write."""
    outcome = StoreOutcome(target=target)

    # Canary first. A bad storeId returns 200 with zero results, so without
    # this an empty night is indistinguishable from a working store that had
    # nothing in stock.
    try:
        client.verify_store(
            target.banner, target.store_code, terms=canary_terms, on_date=observed_on
        )
    except AccessDenied:
        raise
    except IngestError as exc:
        outcome.error = str(exc)
        log.error("%s canary failed: %s", target.key, exc)
        return outcome

    by_sku: dict[str, NormalizedPrice] = {}
    for term in terms:
        try:
            response = client.search(target.banner, target.store_code, term, on_date=observed_on)
        except AccessDenied:
            # AccessDenied subclasses IngestError, so without this it would be
            # recorded as a per-store failure and the loop would move on to the
            # next store -- still hitting an API that has just told us to stop,
            # and exiting 1 instead of 2. Let it reach main().
            raise
        except IngestError as exc:
            outcome.error = str(exc)
            log.error("%s term %r failed: %s", target.key, term, exc)
            return outcome

        outcome.fetched += len(response.results)
        for entry in response.results:
            row = normalize_entry(entry)
            if row is None:
                outcome.skipped_no_price += 1
                continue
            # The same SKU surfaces under several search terms. One observation
            # per product per day is what the schema's unique constraint wants,
            # so collapse here rather than relying on ON CONFLICT to absorb it.
            by_sku[row.retailer_sku] = row

    outcome.rows = list(by_sku.values())
    outcome.normalized = len(outcome.rows)
    if not outcome.rows:
        outcome.error = "store search returned no usable prices after canary verification"
        log.error("%s: %s", target.key, outcome.error)
        return outcome
    outcome.on_sale = sum(1 for row in outcome.rows if row.on_sale)
    outcome.unit_priced = sum(1 for row in outcome.rows if row.unit_price_cents is not None)

    # Stored unit prices follow the shelf price, so a disagreement no longer
    # corrupts anything. It is counted because its size is informative: the
    # baseline is deals the API prices at the regular rate, and a jump well past
    # it means a packageSize parsing wrong or the API changing what it tracks.
    gaps = (unit_price_disagreement(row) for row in outcome.rows)
    outcome.unit_price_mismatches = sum(
        1 for gap in gaps if gap is not None and gap > DISAGREEMENT_TOLERANCE
    )
    outcome.implied_deals = sum(1 for row in outcome.rows if row.implied_regular_cents)
    if outcome.implied_deals:
        log.info(
            "%s: %d deal(s) with no wasPrice; the regular price the API implies is stored",
            target.key,
            outcome.implied_deals,
        )
    if outcome.unit_price_mismatches:
        log.info(
            "%s: %d row(s) where the API's unit price disagrees with the shelf price by "
            "more than %.0f%% -- mostly deals it prices at the regular rate",
            target.key,
            outcome.unit_price_mismatches,
            DISAGREEMENT_TOLERANCE * 100,
        )

    if outcome.skipped_no_price > outcome.normalized:
        log.warning(
            "%s: %d entries had no usable price vs %d that did -- check whether the "
            "`prices` field was renamed upstream",
            target.key,
            outcome.skipped_no_price,
            outcome.normalized,
        )

    return outcome


def print_summary(outcomes: list[StoreOutcome], *, dry_run: bool) -> None:
    mode = "DRY RUN (nothing written)" if dry_run else "WROTE TO POSTGRES"
    print(f"\n{'=' * 79}\n{mode}\n{'=' * 79}")
    header = (
        f"{'store':<30}{'fetched':>8}{'kept':>7}{'sale':>6}{'unit':>7}"
        f"{'new':>6}{'rows':>6}{'dup':>6}"
    )
    print(header)
    print("-" * 79)
    for outcome in outcomes:
        label = outcome.target.label or outcome.target.key
        if not outcome.ok:
            print(f"{label:<30}{'FAILED':>33}")
            continue
        print(
            f"{label:<30}{outcome.fetched:>8}{outcome.normalized:>7}"
            f"{outcome.on_sale:>6}{outcome.unit_priced:>7}"
            f"{outcome.recorded:>6}{outcome.spans_opened:>6}{outcome.already_present:>6}"
        )
    print("-" * 79)
    print(
        f"{'total':<30}{sum(o.fetched for o in outcomes):>8}"
        f"{sum(o.normalized for o in outcomes):>7}"
        f"{sum(o.on_sale for o in outcomes):>6}"
        f"{sum(o.unit_priced for o in outcomes):>7}"
        f"{sum(o.recorded for o in outcomes):>6}"
        f"{sum(o.spans_opened for o in outcomes):>6}"
        f"{sum(o.already_present for o in outcomes):>6}"
    )
    mismatches = sum(o.unit_price_mismatches for o in outcomes)
    if mismatches:
        print(f"\n  {mismatches} row(s) where the API's unit price disagrees with the shelf price")
    for outcome in outcomes:
        if not outcome.ok:
            print(f"\n  {outcome.target.key}: {outcome.error}")


def redact_password(message: str, database_url: str) -> str:
    """Replace the connection-string password wherever it appears in a message.

    Belt and braces alongside withholding parse errors entirely. Driver errors
    quote all sorts of context, and anything this function returns is headed
    for a CI log that anyone can read.
    """
    match = re.search(r"://[^:/@\s]+:([^@\s]+)@", database_url)
    if match and match.group(1):
        for password in (match.group(1), unquote(match.group(1))):
            message = message.replace(password, "***")
    return message


def preflight(database_url: str, stores: list[StoreTarget]) -> str | None:
    """Prove the database is writable before spending any API requests on it.

    Returns None when everything resolves, or a message describing what is
    wrong. Costs about a second.

    Without this, a bad DATABASE_URL or a missing migration is only discovered
    after the whole night has been fetched -- 500-odd requests against an
    undocumented API we have no permission to use, thrown away because of a
    typo in a secret. Resolving every target store also catches the case where
    targets.json names a store that no migration has added yet.
    """
    from ingest import db

    try:
        with db.connect(database_url) as conn:
            db.check_schema(conn)
            for target in stores:
                db.resolve_store_id(conn, target.banner, target.store_code)
    except (db.UnknownStore, db.SchemaOutOfDate) as exc:
        return str(exc)
    except db.psycopg.ProgrammingError:
        # psycopg quotes the offending part of the connection string, which is
        # almost always the password. Never echo it: Actions logs on a public
        # repo are public, and GitHub only masks exact matches of the whole
        # secret, not fragments of it.
        return (
            "DATABASE_URL is malformed -- most likely an unencoded character in the "
            "password. Percent-encode % as %25, # as %23, @ as %40, : as %3A, / as %2F. "
            "The underlying error is withheld because it quotes the connection string."
        )
    except db.psycopg.Error as exc:
        return f"cannot connect to Postgres: {redact_password(str(exc), database_url)}"
    return None


def already_ran(database_url: str, stores: list[StoreTarget], observed_on: date) -> bool:
    """True when every store already has a run recorded for `observed_on`.

    The nightly run is started on time from Supabase (db/ops/nightly_dispatch.sql)
    and again, hours late, by GitHub's own schedule as a fallback. This makes the
    second one free: it stops before a single API request. A partial night, with
    any store missing, runs again in full; a same-day re-run of a store that did
    finish only confirms what it already recorded.

    Any database error means "not known to have run", so the night goes ahead.
    """
    from ingest import db

    try:
        with db.connect(database_url) as conn:
            ids = [db.resolve_store_id(conn, s.banner, s.store_code) for s in stores]
            done = db.stores_run_on(conn, ids, observed_on)
    except (db.UnknownStore, db.psycopg.Error) as exc:
        log.warning(
            "could not check for an earlier run today, running anyway: %s", type(exc).__name__
        )
        return False
    return len(done) == len(set(ids))


def utc_now() -> datetime:
    return datetime.now(UTC)


def is_last_nights_fallback(now: datetime) -> bool:
    """True when a --fallback run fired after midnight UTC but before the on-time start.

    GitHub fires its schedule hours late: 9 to 13 hours most nights, 21 on
    2026-12-01. A fallback that late has crossed into the next UTC day before that
    day's on-time start, so it belongs to the night before, not to today.
    """
    return now.time() < ON_TIME_START_UTC


def positive_int(raw: str) -> int:
    value = int(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m ingest.run", description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and normalize without writing to Postgres. No DATABASE_URL needed.",
    )
    parser.add_argument(
        "--store",
        action="append",
        metavar="BANNER/CODE",
        help="Limit to one store, e.g. --store nofrills/3131. Repeatable.",
    )
    parser.add_argument(
        "--limit",
        type=positive_int,
        metavar="N",
        help="Use only the first N search terms. For smoke tests, not for nightly runs.",
    )
    parser.add_argument(
        "--once-per-day",
        action="store_true",
        help="Do nothing if every store already has a run recorded today. The nightly "
        "workflow passes this, so its late fallback costs no API requests.",
    )
    parser.add_argument(
        "--fallback",
        action="store_true",
        help="This is the late fallback run: --once-per-day, and if the night still "
        f"had to be run, run it and then exit {EXIT_FALLBACK_RAN} so the job fails and "
        "someone is told the on-time start did not happen.",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Debug logging.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    # httpx logs a line per request at INFO. A full night is 500+ requests,
    # which buries the canary results and the summary in the Actions log.
    if not args.verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)

    try:
        settings = load_settings(require_database=not args.dry_run)
    except ConfigError as exc:
        log.error("%s", exc)
        return EXIT_FAILURE

    targets = load_targets()
    stores = targets.stores
    if args.store:
        wanted = set(args.store)
        unknown = wanted - {s.key for s in stores}
        if unknown:
            log.error("no store in targets.json matched %s", sorted(unknown))
            return EXIT_FAILURE
        stores = [s for s in stores if s.key in wanted]

    terms = targets.search_terms[: args.limit] if args.limit else targets.search_terms
    observed_on = date.today()

    log.info(
        "ingesting %d store(s) x %d term(s) at %.1fs/request -- roughly %.1f min",
        len(stores),
        len(terms),
        settings.rate_limit_seconds,
        (len(stores) * (len(terms) + 1) * settings.rate_limit_seconds) / 60,
    )

    if not args.dry_run:
        assert settings.database_url is not None
        problem = preflight(settings.database_url, stores)
        if problem:
            log.error("preflight failed, no API requests made -- fix this first:\n  %s", problem)
            return EXIT_FAILURE
        log.info("preflight ok: database reachable, %d store(s) resolved", len(stores))
        once = args.once_per_day or args.fallback
        if once and already_ran(settings.database_url, stores, observed_on):
            log.info("every store already has a run for %s; nothing to do", observed_on)
            return EXIT_OK
        # Today's night is not done, but tonight's on-time start may not have
        # happened yet. Running it now would collect it hours early and raise a
        # false alarm, so a late fallback only checks on the night it was for.
        last_night = observed_on - timedelta(days=1)
        if (
            args.fallback
            and is_last_nights_fallback(utc_now())
            and already_ran(settings.database_url, stores, last_night)
        ):
            log.info(
                "this fallback fired after midnight UTC, before tonight's on-time start; "
                "every store already has a run for %s, the night it was for; nothing to do",
                last_night,
            )
            return EXIT_OK

    outcomes: list[StoreOutcome] = []
    access_denied = False
    with LoblawClient(
        settings.pcx_api_key, rate_limit_seconds=settings.rate_limit_seconds
    ) as client:
        for target in stores:
            log.info("=> %s (%s)", target.key, target.label)
            try:
                outcomes.append(
                    ingest_store(client, target, terms, targets.canary_terms, observed_on)
                )
            except AccessDenied as exc:
                # Never retried, never worked around. Abandon the whole run.
                log.error("ACCESS DENIED: %s", exc)
                access_denied = True
                break

    if not args.dry_run:
        _write(settings.database_url, outcomes, observed_on)

    print_summary(outcomes, dry_run=args.dry_run)
    if access_denied:
        return EXIT_ACCESS_DENIED
    if not all(o.ok for o in outcomes):
        return EXIT_FAILURE
    if args.fallback and not args.dry_run:
        # The night is recorded, so nothing is lost, but it was recorded hours
        # late, and the start that should have made this run unnecessary is
        # broken. A failed job is what sends someone an email.
        log.error(
            "the late fallback had to run the night: the on-time start from Supabase "
            "did not arrive or did not finish. Check net._http_response "
            "(db/ops/nightly_dispatch.sql); a 401 there means github_dispatch_token "
            "has expired."
        )
        return EXIT_FALLBACK_RAN
    return EXIT_OK


def _write(database_url: str | None, outcomes: list[StoreOutcome], observed_on: date) -> None:
    # Imported here so that --dry-run works without psycopg being able to
    # reach a database, and without importing it at all.
    from ingest import db

    assert database_url is not None
    try:
        connection = db.connect(database_url)
    except db.psycopg.Error as exc:
        # Preflight makes this unlikely, but the database can go away mid-run.
        # Record it against every store and return, so print_summary still runs
        # and the night's work is at least visible in the log.
        message = (
            "DATABASE_URL is malformed; check the connection string"
            if isinstance(exc, db.psycopg.ProgrammingError)
            else redact_password(str(exc), database_url)
        )
        log.error("could not connect to Postgres, nothing written: %s", message)
        for outcome in outcomes:
            if outcome.ok:
                outcome.error = f"database unavailable: {message}"
        return

    with connection as conn:
        for outcome in outcomes:
            if not outcome.ok or not outcome.rows:
                continue
            try:
                store_id = db.resolve_store_id(
                    conn, outcome.target.banner, outcome.target.store_code
                )
            except (db.UnknownStore, db.psycopg.Error) as exc:
                conn.rollback()
                outcome.error = redact_password(str(exc), database_url)
                log.error("%s: %s", outcome.target.key, outcome.error)
                continue

            result = db.write_store_observations(conn, store_id, outcome.rows, observed_on)
            outcome.recorded = result.observations_recorded
            outcome.already_present = result.observations_already_present
            outcome.spans_opened = result.spans_opened
            if result.errors:
                outcome.error = "; ".join(result.errors)

        _refresh_price_changes(conn, database_url)


def _refresh_price_changes(conn: Any, database_url: str) -> None:
    """Store the night's price changes for the site, once every store is written.

    The prices are committed by now, so nothing here can lose them: a failure
    is logged and the page keeps the previous night's changes until the next
    run, or until refresh_price_changes() is called by hand.
    """
    from ingest import db

    try:
        stored = db.refresh_price_changes(conn)
    except db.psycopg.Error as exc:
        log.error(
            "could not store the night's price changes; the price-changes page is one "
            "night behind until `SELECT refresh_price_changes()` is run: %s",
            redact_password(str(exc), database_url),
        )
        return
    if stored is None:
        log.warning(
            "refresh_price_changes() is missing: apply db/migrations/0023_price_changes_table.sql"
        )
    else:
        log.info("stored %d price change(s) for the price-changes page", stored)


if __name__ == "__main__":
    sys.exit(main())
