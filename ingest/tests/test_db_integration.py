"""Integration tests for the write path, against a real Postgres.

Skipped unless INGEST_TEST_DATABASE_URL is set. CI provides one; locally:

    docker run --rm -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgres:16
    export INGEST_TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres

Everything runs inside a throwaway schema that is dropped afterwards, so the
target database is left as it was found.

These exist because the rest of the suite mocks the database, and mocks cannot
tell you whether the SQL is valid, whether the types line up, or whether
ON CONFLICT DO NOTHING really leaves a historical price alone. That last one is
the guarantee the whole project rests on, so it gets checked for real.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ingest import db
from ingest.normalize import NormalizedPrice

psycopg = pytest.importorskip("psycopg")

DATABASE_URL = os.environ.get("INGEST_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="INGEST_TEST_DATABASE_URL is not set")

MIGRATIONS = Path(__file__).resolve().parents[2] / "db" / "migrations"
DAY = date(2026, 9, 21)


SPANS_MIGRATION = "0006_store_price_changes_only.sql"


def apply_migrations(connection, *, before: str | None = None, after: str | None = None) -> None:
    """Apply migrations in order: those after `after` and before `before`, if given."""
    with connection.cursor() as cur:
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if before is not None and path.name >= before:
                break
            if after is not None and path.name <= after:
                continue
            cur.execute(path.read_text(encoding="utf-8"))
    connection.commit()


@pytest.fixture
def schema_conn():
    """A connection whose search_path points at a fresh, disposable schema."""
    schema = f"ingest_test_{uuid.uuid4().hex[:12]}"
    connection = psycopg.connect(DATABASE_URL, autocommit=False)
    try:
        with connection.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{schema}"')
            # public and extensions come along because pg_trgm's operator
            # class lives in whichever of them the host installed it into:
            # `extensions` on Supabase, `public` on a plain Postgres. The
            # migration deliberately does not qualify it for that reason.
            cur.execute(f'SET search_path TO "{schema}", public, extensions')
        connection.commit()
        yield connection
    finally:
        connection.rollback()
        with connection.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        connection.commit()
        connection.close()


@pytest.fixture
def conn(schema_conn):
    # Every migration in order, so a new one is exercised here the day it
    # lands rather than the day it breaks production.
    apply_migrations(schema_conn)
    return schema_conn


def make_row(
    index: int, price_cents: int = 500, *, in_stock: bool | None = None
) -> NormalizedPrice:
    return NormalizedPrice(
        retailer_sku=f"SKU{index:06d}_EA",
        raw_name=f"Product {index}",
        brand="Neilson",
        package_size="4 L",
        size_value=Decimal("4") if index % 3 else None,
        size_unit="L" if index % 3 else None,
        price_cents=price_cents,
        was_price_cents=price_cents + 100 if index % 4 == 0 else None,
        unit_price_cents=None,
        comparison_unit=None,
        comparison_quantity=None,
        unit_price_source="none",
        in_stock=index % 10 != 0 if in_stock is None else in_stock,
    )


def history(conn, retailer_sku: str, store_code: str = "3131") -> list[tuple[date, int]]:
    """One product's rebuilt daily series from the price_observations view."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT o.observed_on, o.price_cents
              FROM price_observations o
              JOIN products p ON p.id = o.product_id
              JOIN stores s   ON s.id = p.store_id
             WHERE p.retailer_sku = %s AND s.store_code = %s
             ORDER BY o.observed_on
            """,
            (retailer_sku, store_code),
        )
        return cur.fetchall()


def spans(conn, retailer_sku: str, store_code: str = "3131") -> list[tuple[date, date, int]]:
    """One product's stored rows."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT ps.first_observed_on, ps.last_confirmed_on, ps.price_cents
              FROM price_spans ps
              JOIN products p ON p.id = ps.product_id
              JOIN stores s   ON s.id = p.store_id
             WHERE p.retailer_sku = %s AND s.store_code = %s
             ORDER BY ps.first_observed_on
            """,
            (retailer_sku, store_code),
        )
        return cur.fetchall()


def test_migrations_seed_every_verified_store(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT s.store_code, r.banner_slug, s.postal_code
              FROM stores s JOIN retailers r ON r.id = s.retailer_id
             ORDER BY s.id
        """)
        assert cur.fetchall() == [
            ("3131", "nofrills", "L4K 0C1"),
            ("1032", "loblaw", "L3P 1W2"),
            ("0552", "zehrs", "L9P 1N2"),
            ("1436", "fortinos", "M6A 3B4"),
            ("1033", "superstore", "M3J 3N4"),
            ("1007", "loblaw", "M5B 1L1"),
            ("6791", "nofrills", "M5B 0E8"),
            ("3643", "nofrills", "M5A 4T9"),
            ("1077", "superstore", "M3C 1V4"),
            ("2800", "superstore", "M9N 2A7"),
        ]


def test_every_store_has_coordinates_in_canada(conn) -> None:
    """The site measures "stores near me" from these; a store without them is
    placed by its postal-code area instead, a few kilometres out."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT r.banner_slug || '/' || s.store_code, s.lat, s.lng
              FROM stores s JOIN retailers r ON r.id = s.retailer_id
             ORDER BY s.id
        """)
        rows = cur.fetchall()
    assert rows
    for key, lat, lng in rows:
        assert lat is not None and lng is not None, f"{key} has no coordinates"
        # The same box web/src/lib/postal.ts accepts as Canada.
        assert 41.5 <= lat <= 84 and -142 <= lng <= -52, f"{key} is not in Canada: {lat},{lng}"


def test_every_targeted_store_has_a_row(conn) -> None:
    """A store in targets.json with no row fails preflight and costs a night."""
    from ingest.run import load_targets

    for target in load_targets().stores:
        db.resolve_store_id(conn, target.banner, target.store_code)


class TestDropStoresOutsideOntario:
    """0018. Winnipeg and Gatineau go, with everything they held; nothing else does."""

    DROP_MIGRATION = "0018_drop_stores_outside_ontario.sql"
    STORES = (("nofrills", "3131"), ("superstore", "1516"), ("maxi", "8711"))

    @pytest.fixture
    def dropped(self, schema_conn):
        apply_migrations(schema_conn, before=self.DROP_MIGRATION)
        for banner, code in self.STORES:
            store_id = db.resolve_store_id(schema_conn, banner, code)
            for day in (DAY, DAY + timedelta(days=1)):
                db.write_store_observations(schema_conn, store_id, [make_row(1), make_row(2)], day)
        with schema_conn.cursor() as cur:
            # One correction per store, as 0008 wrote for the stores it found.
            cur.execute(
                """
                INSERT INTO unit_price_backfill
                    (product_id, first_observed_on, unit_price_cents, comparison_unit,
                     comparison_quantity, unit_price_source)
                SELECT DISTINCT ON (p.store_id) p.id, %s, 16, 'ml', 100, 'derived'
                  FROM products p ORDER BY p.store_id, p.id
                """,
                (DAY,),
            )
        schema_conn.commit()

        with schema_conn.cursor() as cur:
            cur.execute((MIGRATIONS / self.DROP_MIGRATION).read_text(encoding="utf-8"))
        schema_conn.commit()
        apply_migrations(schema_conn, after=self.DROP_MIGRATION)
        return schema_conn

    def counts(self, conn) -> dict[str, int]:
        with conn.cursor() as cur:
            result = {}
            for table in ("products", "price_spans", "unit_price_backfill", "ingest_runs"):
                cur.execute(f"SELECT count(*) FROM {table}")
                result[table] = cur.fetchone()[0]
            return result

    def test_only_the_ontario_store_keeps_its_history(self, dropped) -> None:
        assert self.counts(dropped) == {
            "products": 2,
            "price_spans": 2,
            "unit_price_backfill": 1,
            "ingest_runs": 2,
        }
        assert spans(dropped, "SKU000001_EA") == [(DAY, DAY + timedelta(days=1), 500)]

    def test_the_stores_and_maxi_are_gone(self, dropped) -> None:
        with dropped.cursor() as cur:
            cur.execute("SELECT store_code FROM stores WHERE store_code IN ('1516', '8711')")
            assert cur.fetchall() == []
            cur.execute("SELECT banner_slug FROM retailers ORDER BY banner_slug")
            assert [row[0] for row in cur.fetchall()] == [
                "fortinos",
                "loblaw",
                "nofrills",
                "superstore",
                "zehrs",
            ]

    def test_history_is_append_only_again_afterwards(self, dropped) -> None:
        with dropped.cursor() as cur, pytest.raises(psycopg.errors.RaiseException):
            cur.execute("DELETE FROM price_spans")
        dropped.rollback()
        with dropped.cursor() as cur, pytest.raises(psycopg.errors.RaiseException):
            cur.execute("DELETE FROM unit_price_backfill")


def test_a_batch_writes_products_and_observations(conn) -> None:
    store_id = db.resolve_store_id(conn, "nofrills", "3131")
    rows = [make_row(i) for i in range(50)]

    result = db.write_store_observations(conn, store_id, rows, DAY)

    assert result.errors == []
    assert result.products_written == 50
    assert result.observations_recorded == 50
    assert result.observations_already_present == 0

    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM products WHERE store_id = %s", (store_id,))
        assert cur.fetchone()[0] == 50
        cur.execute(
            """
            SELECT count(*) FROM price_observations o
              JOIN products p ON p.id = o.product_id
             WHERE p.store_id = %s AND o.observed_on = %s
        """,
            (store_id, DAY),
        )
        assert cur.fetchone()[0] == 50


def test_a_same_day_rerun_never_overwrites_a_price(conn) -> None:
    """The guarantee the entire project rests on."""
    store_id = db.resolve_store_id(conn, "nofrills", "3131")
    db.write_store_observations(conn, store_id, [make_row(i) for i in range(20)], DAY)

    # Same products, same day, different prices.
    changed = [make_row(i, price_cents=999) for i in range(20)]
    result = db.write_store_observations(conn, store_id, changed, DAY)

    assert result.observations_recorded == 0
    assert result.observations_already_present == 20

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT o.price_cents FROM price_observations o
              JOIN products p ON p.id = o.product_id
             WHERE p.store_id = %s AND o.observed_on = %s
        """,
            (store_id, DAY),
        )
        assert [r[0] for r in cur.fetchall()] == [500], "a historical price was overwritten"


def test_a_later_day_appends(conn) -> None:
    store_id = db.resolve_store_id(conn, "nofrills", "3131")
    db.write_store_observations(conn, store_id, [make_row(i) for i in range(20)], DAY)

    result = db.write_store_observations(
        conn, store_id, [make_row(i, price_cents=999) for i in range(20)], date(2026, 9, 22)
    )

    assert result.observations_recorded == 20
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT o.observed_on, o.price_cents FROM price_observations o
              JOIN products p ON p.id = o.product_id
             WHERE p.store_id = %s AND p.retailer_sku = %s ORDER BY o.observed_on
        """,
            (store_id, "SKU000001_EA"),
        )
        assert cur.fetchall() == [(DAY, 500), (date(2026, 9, 22), 999)]


def test_product_metadata_is_refreshed_on_a_later_run(conn) -> None:
    """Names get re-worded upstream; identity is not history."""
    store_id = db.resolve_store_id(conn, "nofrills", "3131")
    db.write_store_observations(conn, store_id, [make_row(1)], DAY)

    renamed = make_row(1)
    object.__setattr__(renamed, "raw_name", "2% Milk, Partly Skimmed")
    db.write_store_observations(conn, store_id, [renamed], date(2026, 9, 22))

    with conn.cursor() as cur:
        cur.execute(
            "SELECT raw_name FROM products WHERE store_id = %s AND retailer_sku = %s",
            (store_id, "SKU000001_EA"),
        )
        assert cur.fetchone()[0] == "2% Milk, Partly Skimmed"


def test_duplicate_skus_in_one_batch_do_not_abort_the_statement(conn) -> None:
    """ON CONFLICT DO UPDATE cannot touch the same row twice in one statement."""
    store_id = db.resolve_store_id(conn, "nofrills", "3131")

    result = db.write_store_observations(
        conn, store_id, [make_row(1), make_row(1), make_row(2)], DAY
    )

    assert result.errors == []
    assert result.products_written == 2


def test_a_batch_larger_than_one_chunk_is_written_whole(conn) -> None:
    store_id = db.resolve_store_id(conn, "nofrills", "3131")
    count = db.CHUNK_SIZE + 250

    result = db.write_store_observations(conn, store_id, [make_row(i) for i in range(count)], DAY)

    assert result.errors == []
    assert result.observations_recorded == count


def test_a_failed_later_chunk_rolls_back_everything_and_reports_zero_writes(conn) -> None:
    store_id = db.resolve_store_id(conn, "nofrills", "3131")
    rows = [make_row(i) for i in range(db.CHUNK_SIZE + 1)]
    rows[-1] = replace(rows[-1], price_cents=2**31)

    result = db.write_store_observations(conn, store_id, rows, DAY)

    assert result.errors
    assert result.products_written == result.observations_recorded == result.spans_opened == 0
    assert result.observations_already_present == 0
    assert conn.execute("SELECT count(*) FROM products").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM price_spans").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM ingest_runs").fetchone()[0] == 0


def test_a_write_is_a_handful_of_round_trips_not_two_per_product(conn) -> None:
    """The reason for batching: 16 minutes of round trips nearly timed out a run."""
    store_id = db.resolve_store_id(conn, "nofrills", "3131")
    rows = [make_row(i) for i in range(500)]

    calls = 0
    original = psycopg.Cursor.execute

    def counting(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        return original(self, *args, **kwargs)

    psycopg.Cursor.execute = counting
    try:
        db.write_store_observations(conn, store_id, rows, DAY)
    finally:
        psycopg.Cursor.execute = original

    assert calls <= 10, f"{calls} round trips for 500 products; row-at-a-time would be 1000"


class TestRowLevelSecurity:
    """The anon key ships to every browser, so anything it can do, anyone can.

    web/src/lib/supabase.ts describes this security model in a comment. These
    tests are what make the comment true rather than aspirational.
    """

    def test_anon_can_read_every_table(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1)], DAY)

        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            for table in (
                "retailers",
                "stores",
                "products",
                "price_spans",
                "ingest_runs",
                "price_observations",
            ):
                cur.execute(f"SELECT count(*) FROM {table}")
                assert cur.fetchone()[0] > 0, f"anon cannot read {table}"

    def test_anon_cannot_insert(self, conn) -> None:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(
                    "INSERT INTO retailers (name, banner_slug, parent_company)"
                    " VALUES ('x', 'x', 'x')"
                )

    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE price_spans SET price_cents = 1",
            "UPDATE price_spans SET last_confirmed_on = last_confirmed_on + 1",
            "UPDATE ingest_runs SET products_observed = 0",
        ],
    )
    def test_anon_cannot_rewrite_a_price(self, conn, statement: str) -> None:
        """The one thing in the project that cannot be regenerated."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1)], DAY)

        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(statement)

    @pytest.mark.parametrize("table", ["price_spans", "ingest_runs"])
    def test_anon_cannot_delete_history(self, conn, table: str) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1)], DAY)

        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(f"DELETE FROM {table}")

    def test_the_daily_view_cannot_be_written_through(self, conn) -> None:
        """price_observations is a view now; a write through it has nowhere to go."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1)], DAY)

        with conn.cursor() as cur, pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
            cur.execute("UPDATE price_observations SET price_cents = 1")

    def test_rls_is_enabled_on_every_table(self, conn) -> None:
        """A table with RLS off is readable and writable by anyone granted it."""
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT tablename, rowsecurity FROM pg_tables
                 WHERE schemaname = current_schema()
                 ORDER BY tablename
                """
            )
            rows = dict(cur.fetchall())

        assert rows, "no tables found in the test schema"
        assert all(rows.values()), f"RLS off on: {[t for t, on in rows.items() if not on]}"

    def test_the_owner_still_writes(self, conn) -> None:
        """Ingestion connects as the owner, which bypasses RLS by design."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        result = db.write_store_observations(conn, store_id, [make_row(1)], DAY)
        assert result.errors == []
        assert result.observations_recorded == 1


class TestViews:
    """The views the frontend reads: 0004, repointed at price_spans by 0006."""

    def test_latest_price_returns_one_row_per_product(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        rows = [make_row(i) for i in range(10)]
        db.write_store_observations(conn, store_id, rows, DAY)
        db.write_store_observations(
            conn,
            store_id,
            [make_row(i, price_cents=999) for i in range(10)],
            date(2026, 9, 22),
        )

        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM product_latest_price")
            assert cur.fetchone()[0] == 10, "one row per product, not per observation"

    def test_latest_price_carries_the_newest_observation(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1)], DAY)
        db.write_store_observations(
            conn, store_id, [make_row(1, price_cents=999)], date(2026, 9, 22)
        )

        with conn.cursor() as cur:
            cur.execute(
                "SELECT observed_on, price_cents FROM product_latest_price WHERE retailer_sku = %s",
                ("SKU000001_EA",),
            )
            assert cur.fetchone() == (date(2026, 9, 22), 999)

    def test_latest_price_joins_the_banner_through(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "loblaw", "1032")
        db.write_store_observations(conn, store_id, [make_row(1)], DAY)

        with conn.cursor() as cur:
            cur.execute(
                "SELECT banner_slug, store_code FROM product_latest_price WHERE retailer_sku = %s",
                ("SKU000001_EA",),
            )
            assert cur.fetchone() == ("loblaw", "1032")

    def test_coverage_counts_days_not_rows(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        for day in (DAY, date(2026, 9, 22), date(2026, 9, 23)):
            db.write_store_observations(conn, store_id, [make_row(i) for i in range(4)], day)

        with conn.cursor() as cur:
            cur.execute(
                "SELECT products, observations, days, first_day, last_day FROM ingest_coverage"
            )
            products, observations, days, first_day, last_day = cur.fetchone()

        assert (products, observations, days) == (4, 12, 3)
        assert (first_day, last_day) == (DAY, date(2026, 9, 23))

    def test_coverage_agrees_with_the_rebuilt_daily_series(self, conn) -> None:
        """observations is summed from ingest_runs, so it must match what the view expands to."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(i) for i in range(10)], DAY)
        # A same-day re-run that finds five more products than the first run did.
        db.write_store_observations(conn, store_id, [make_row(i) for i in range(15)], DAY)
        db.write_store_observations(
            conn, store_id, [make_row(i, price_cents=600) for i in range(12)], date(2026, 9, 22)
        )

        with conn.cursor() as cur:
            cur.execute("SELECT observations FROM ingest_coverage")
            observations = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM price_observations")
            assert observations == cur.fetchone()[0] == 15 + 12

    def test_both_views_run_as_the_invoker(self, conn) -> None:
        """Without security_invoker a view runs as its owner and bypasses RLS.

        The owner here is the role that writes the data, so the view would be a
        hole straight through every policy 0003 added.
        """
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.relname, c.reloptions
                  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = current_schema()
                   AND c.relkind = 'v'
                 ORDER BY c.relname
                """
            )
            views = dict(cur.fetchall())

        assert set(views) == {
            "ingest_coverage",
            "price_change_counts",
            "price_changes",
            "price_changes_live",
            "price_observations",
            "product_latest_price",
        }
        for name, options in views.items():
            assert options and "security_invoker=true" in options, (
                f"{name} does not run as the invoker"
            )

    def test_anon_can_read_every_view(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1)], DAY)

        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            cur.execute("SELECT count(*) FROM product_latest_price")
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT products FROM ingest_coverage")
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT count(*) FROM price_observations")
            assert cur.fetchone()[0] == 1

    def test_latest_price_narrows_products_before_reading_prices(self, conn) -> None:
        """A search must not read every span ever stored.

        0004's DISTINCT ON could not push the search filter beneath it, so each
        search read the whole history table. The LATERAL form reads one span
        per matching product, through the primary key.
        """
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(i) for i in range(50)], DAY)

        with conn.cursor() as cur:
            cur.execute("SET LOCAL enable_seqscan = off")
            cur.execute(
                "EXPLAIN SELECT * FROM product_latest_price WHERE raw_name ILIKE %s",
                ("%Product 7%",),
            )
            plan = "\n".join(row[0] for row in cur.fetchall())

        # The search narrows products first, then looks up one span per match.
        # 0004's shape joined every span and filtered afterwards, so neither
        # line appears in its plan.
        assert "idx_products_raw_name_trgm" in plan
        assert "Index Cond: (product_id = p.id)" in plan


class TestPriceSpans:
    """Storing changes only, 0006. The daily series must come back exactly."""

    D1, D2, D3, D4 = (date(2026, 9, d) for d in (21, 22, 23, 24))

    def test_an_unchanged_price_extends_one_row(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        results = [
            db.write_store_observations(conn, store_id, [make_row(i) for i in range(5)], day)
            for day in (self.D1, self.D2, self.D3)
        ]

        assert [r.observations_recorded for r in results] == [5, 5, 5]
        assert [r.spans_opened for r in results] == [5, 0, 0]
        assert spans(conn, "SKU000001_EA") == [(self.D1, self.D3, 500)]
        assert history(conn, "SKU000001_EA") == [(self.D1, 500), (self.D2, 500), (self.D3, 500)]

    def test_a_changed_price_opens_a_new_row(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1)], self.D1)
        result = db.write_store_observations(conn, store_id, [make_row(1, 450)], self.D2)

        assert result.spans_opened == 1
        assert spans(conn, "SKU000001_EA") == [(self.D1, self.D1, 500), (self.D2, self.D2, 450)]

    def test_any_changed_value_counts_as_a_change(self, conn) -> None:
        """Going out of stock at the same price is still history worth keeping."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1, in_stock=True)], self.D1)
        db.write_store_observations(conn, store_id, [make_row(1, in_stock=False)], self.D2)

        assert len(spans(conn, "SKU000001_EA")) == 2

    def test_a_price_that_returns_is_not_merged_across_the_change(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        for day, price in ((self.D1, 500), (self.D2, 399), (self.D3, 500)):
            db.write_store_observations(conn, store_id, [make_row(1, price)], day)

        assert history(conn, "SKU000001_EA") == [(self.D1, 500), (self.D2, 399), (self.D3, 500)]
        assert len(spans(conn, "SKU000001_EA")) == 3

    def test_a_product_missing_from_a_run_is_not_reported_that_day(self, conn) -> None:
        """Unchanged and unobserved are different things. The store ran on D2
        without seeing products 5-9, so D2 must not appear in their history."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(i) for i in range(10)], self.D1)
        db.write_store_observations(conn, store_id, [make_row(i) for i in range(5)], self.D2)
        db.write_store_observations(conn, store_id, [make_row(i) for i in range(10)], self.D3)

        assert history(conn, "SKU000007_EA") == [(self.D1, 500), (self.D3, 500)]
        assert spans(conn, "SKU000007_EA") == [(self.D1, self.D1, 500), (self.D3, self.D3, 500)]
        # Seen every night: still one row.
        assert spans(conn, "SKU000002_EA") == [(self.D1, self.D3, 500)]

    def test_a_night_a_store_did_not_run_is_bridged_but_not_claimed(self, conn) -> None:
        """A failed night leaves no ingest_runs row for that store, so one row can
        cover it and the rebuilt series still skips it. Runs are per store:
        another store running on D2 must not make this one's D2 appear."""
        nofrills = db.resolve_store_id(conn, "nofrills", "3131")
        superstore = db.resolve_store_id(conn, "superstore", "1033")
        for day in (self.D1, self.D2, self.D3):
            db.write_store_observations(conn, nofrills, [make_row(1)], day)
        for day in (self.D1, self.D3):
            db.write_store_observations(conn, superstore, [make_row(1)], day)

        assert spans(conn, "SKU000001_EA", "1033") == [(self.D1, self.D3, 500)]
        assert history(conn, "SKU000001_EA", "1033") == [(self.D1, 500), (self.D3, 500)]

    def test_a_same_day_rerun_with_the_previous_price_does_not_overlap_rows(self, conn) -> None:
        """D2's first write opened a row at 450. A re-run that sees yesterday's
        500 again must not stretch the D1 row over the D2 one."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1)], self.D1)
        db.write_store_observations(conn, store_id, [make_row(1, 450)], self.D2)
        rerun = db.write_store_observations(conn, store_id, [make_row(1)], self.D2)

        assert rerun.observations_already_present == 1
        assert spans(conn, "SKU000001_EA") == [(self.D1, self.D1, 500), (self.D2, self.D2, 450)]

    def test_a_same_day_rerun_leaves_an_extended_row_as_written(self, conn) -> None:
        """D2 extended the D1 row. A re-run on D2 that sees a different price
        must neither overwrite D2 nor open a second row covering D2."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1)], self.D1)
        db.write_store_observations(conn, store_id, [make_row(1)], self.D2)
        rerun = db.write_store_observations(conn, store_id, [make_row(1, 450)], self.D2)

        assert rerun.observations_already_present == 1
        assert spans(conn, "SKU000001_EA") == [(self.D1, self.D2, 500)]
        assert history(conn, "SKU000001_EA") == [(self.D1, 500), (self.D2, 500)]

    def test_an_empty_batch_records_no_run(self, conn) -> None:
        """A store that returned nothing is a failed fetch, not a night on which
        every product vanished, so it must not split every span in the store."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1)], self.D1)
        db.write_store_observations(conn, store_id, [], self.D2)
        db.write_store_observations(conn, store_id, [make_row(1)], self.D3)

        assert spans(conn, "SKU000001_EA") == [(self.D1, self.D3, 500)]
        assert history(conn, "SKU000001_EA") == [(self.D1, 500), (self.D3, 500)]

    def test_a_day_before_the_latest_run_is_refused(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1)], self.D2)

        result = db.write_store_observations(conn, store_id, [make_row(1, 450)], self.D1)

        assert result.errors and "forward only" in result.errors[0]
        assert history(conn, "SKU000001_EA") == [(self.D2, 500)]

    def test_a_steady_week_costs_one_row_per_product(self, conn) -> None:
        """The point of the change: 17,500 rows a night was ~2.9 MB a night."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        week = [date(2026, 9, 21 + offset) for offset in range(7)]
        for day in week:
            db.write_store_observations(conn, store_id, [make_row(i) for i in range(100)], day)

        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM price_spans")
            assert cur.fetchone()[0] == 100
            cur.execute("SELECT count(*) FROM price_observations")
            assert cur.fetchone()[0] == 700


class TestAppendOnly:
    """The trigger from 0006. It binds the owner too, which is what ingestion runs as."""

    @pytest.fixture
    def written(self, conn):
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        for day in (date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23)):
            db.write_store_observations(conn, store_id, [make_row(1)], day)
        return conn

    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE price_spans SET price_cents = 1",
            "UPDATE price_spans SET was_price_cents = 1",
            "UPDATE price_spans SET implied_regular_cents = 1",
            "UPDATE price_spans SET first_observed_on = first_observed_on - 1",
            "UPDATE price_spans SET last_confirmed_on = last_confirmed_on - 1",
            "DELETE FROM price_spans",
            "TRUNCATE price_spans",
        ],
    )
    def test_the_owner_cannot_rewrite_history(self, written, statement: str) -> None:
        with written.cursor() as cur, pytest.raises(psycopg.errors.RaiseException):
            cur.execute(statement)

    def test_the_owner_can_move_a_confirmation_forward(self, written) -> None:
        """The one UPDATE the nightly write needs."""
        with written.cursor() as cur:
            cur.execute("UPDATE price_spans SET last_confirmed_on = last_confirmed_on + 1")
            assert cur.rowcount == 1


class TestSpansBackfill:
    """0006 converts the daily table already in Supabase. Checked on a copy.

    D1-D4: nofrills ran every night. Loblaws' D3 failed, so it has no rows
    that night. Each product exercises one rule of the conversion.
    """

    D1, D2, D3, D4 = (date(2026, 9, d) for d in (21, 22, 23, 24))

    DAILY = {
        # sku: (store_code, {day: (price_cents, in_stock)})
        "STEADY_EA": ("3131", {21: (500, True), 22: (500, True), 23: (500, True), 24: (500, True)}),
        "DIPS_EA": ("3131", {21: (500, True), 22: (500, True), 23: (450, True), 24: (500, True)}),
        "GAP_EA": ("3131", {21: (300, True), 23: (300, True), 24: (300, True)}),
        "STOCK_EA": ("3131", {21: (200, True), 22: (200, False), 23: (200, False)}),
        "FAILED_NIGHT_EA": ("1032", {21: (700, True), 22: (700, True), 24: (700, True)}),
    }

    EXPECTED_SPANS = {
        "STEADY_EA": [(D1, D4, 500)],
        "DIPS_EA": [(D1, D2, 500), (D3, D3, 450), (D4, D4, 500)],
        "GAP_EA": [(D1, D1, 300), (D3, D4, 300)],
        "STOCK_EA": [(D1, D1, 200), (D2, D3, 200)],
        "FAILED_NIGHT_EA": [(D1, D4, 700)],
    }

    @pytest.fixture
    def migrated(self, schema_conn):
        apply_migrations(schema_conn, before=SPANS_MIGRATION)
        with schema_conn.cursor() as cur:
            for sku, (store_code, days) in self.DAILY.items():
                cur.execute(
                    """
                    INSERT INTO products (store_id, retailer_sku, raw_name)
                    SELECT id, %s, %s FROM stores WHERE store_code = %s
                    RETURNING id
                    """,
                    (sku, sku, store_code),
                )
                product_id = cur.fetchone()[0]
                for day, (price_cents, in_stock) in days.items():
                    cur.execute(
                        """
                        INSERT INTO price_observations
                            (product_id, price_cents, comparison_unit, comparison_quantity,
                             unit_price_source, in_stock, observed_on)
                        VALUES (%s, %s, NULL, NULL, 'none', %s, %s)
                        """,
                        (product_id, price_cents, in_stock, date(2026, 9, day)),
                    )
            # Every nofrills product is absent from loblaw and vice versa,
            # so "the store ran" is exactly "some product has a row that night".
        schema_conn.commit()

        with schema_conn.cursor() as cur:
            cur.execute((MIGRATIONS / SPANS_MIGRATION).read_text(encoding="utf-8"))
        schema_conn.commit()
        # Whatever came after 0006, so the nightly write below runs against
        # the schema production has, not the one 0006 left.
        apply_migrations(schema_conn, after=SPANS_MIGRATION)
        return schema_conn

    def test_daily_rows_become_the_expected_spans(self, migrated) -> None:
        actual = {
            sku: spans(migrated, sku, store_code) for sku, (store_code, _days) in self.DAILY.items()
        }
        assert actual == self.EXPECTED_SPANS

    def test_every_store_day_becomes_a_run(self, migrated) -> None:
        with migrated.cursor() as cur:
            cur.execute(
                """
                SELECT s.store_code, r.run_on, r.products_observed
                  FROM ingest_runs r JOIN stores s ON s.id = r.store_id
                 ORDER BY s.store_code, r.run_on
                """
            )
            assert cur.fetchall() == [
                ("1032", self.D1, 1),
                ("1032", self.D2, 1),
                ("1032", self.D4, 1),
                ("3131", self.D1, 4),
                ("3131", self.D2, 3),
                ("3131", self.D3, 4),
                ("3131", self.D4, 3),
            ]

    def test_the_view_rebuilds_the_original_table_exactly(self, migrated) -> None:
        columns = (
            "product_id, price_cents, was_price_cents, unit_price_cents, comparison_unit,"
            " comparison_quantity, unit_price_source, in_stock, observed_on"
        )
        with migrated.cursor() as cur:
            cur.execute(f"SELECT {columns} FROM price_observations_daily_v1 ORDER BY 1, 9")
            original = cur.fetchall()
            cur.execute(f"SELECT {columns} FROM price_observations ORDER BY 1, 9")
            assert cur.fetchall() == original
        assert len(original) == sum(len(days) for _store, days in self.DAILY.values())

    def test_the_archive_is_closed_to_the_public_api(self, migrated) -> None:
        with migrated.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT count(*) FROM price_observations_daily_v1")

    def test_the_next_night_continues_converted_history(self, migrated) -> None:
        """Converted spans and nightly writes follow the same rule, so the first
        run after the migration extends what the migration built."""
        loblaws = db.resolve_store_id(migrated, "loblaw", "1032")
        # The values the backfill fixture stored for this product on D4.
        row = replace(
            make_row(0, 700, in_stock=True),
            retailer_sku="FAILED_NIGHT_EA",
            raw_name="FAILED_NIGHT_EA",
            was_price_cents=None,
        )

        result = db.write_store_observations(migrated, loblaws, [row], date(2026, 9, 25))

        assert result.errors == []
        assert result.spans_opened == 0
        assert spans(migrated, "FAILED_NIGHT_EA", "1032") == [(self.D1, date(2026, 9, 25), 700)]


class TestImpliedRegularPrice:
    """0007. The regular price behind a deal the API does not mark as one."""

    D1, D2 = date(2026, 9, 24), date(2026, 9, 25)

    def deal(self, price_cents: int = 150, implied: int | None = 230) -> NormalizedPrice:
        """Mango Nectar, 960 ml: $1.50 on the shelf, no wasPrice, API says $2.30."""
        return NormalizedPrice(
            retailer_sku="MANGO_EA",
            raw_name="Mango Nectar",
            brand=None,
            package_size="960 ml",
            size_value=Decimal(960),
            size_unit="ml",
            price_cents=price_cents,
            was_price_cents=None,
            unit_price_cents=16,
            comparison_unit="ml",
            comparison_quantity=Decimal(100),
            unit_price_source="derived",
            in_stock=True,
            implied_regular_cents=implied,
        )

    def test_it_is_stored_and_read_back_through_every_view(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "superstore", "1033")
        db.write_store_observations(conn, store_id, [self.deal()], self.D1)

        with conn.cursor() as cur:
            cur.execute("SELECT implied_regular_cents FROM price_spans")
            assert cur.fetchone()[0] == 230
            cur.execute("SELECT implied_regular_cents, was_price_cents FROM product_latest_price")
            assert cur.fetchone() == (230, None), "kept apart from the declared was price"
            cur.execute("SELECT implied_regular_cents FROM price_observations")
            assert cur.fetchone()[0] == 230

    def test_anon_can_read_it(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "superstore", "1033")
        db.write_store_observations(conn, store_id, [self.deal()], self.D1)

        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            cur.execute("SELECT implied_regular_cents FROM product_latest_price")
            assert cur.fetchone()[0] == 230

    def test_an_unchanged_deal_extends_its_row(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "superstore", "1033")
        for day in (self.D1, self.D2):
            db.write_store_observations(conn, store_id, [self.deal()], day)

        assert spans(conn, "MANGO_EA", "1033") == [(self.D1, self.D2, 150)]

    def test_the_deal_ending_opens_a_new_row(self, conn) -> None:
        """Same shelf price, but the API no longer implies a higher regular one:
        the deal is over, and that is a change worth keeping."""
        store_id = db.resolve_store_id(conn, "superstore", "1033")
        db.write_store_observations(conn, store_id, [self.deal()], self.D1)
        result = db.write_store_observations(conn, store_id, [self.deal(implied=None)], self.D2)

        assert result.spans_opened == 1
        assert len(spans(conn, "MANGO_EA", "1033")) == 2


class TestUnitPriceBackfill:
    """0008. Unit prices for spans written before the shelf-price code ran.

    Checked on a copy shaped like production on 2026-09-24: stub-era spans
    with no unit price, API-first spans from the morning of 2026-09-23, and
    spans from 2026-09-24 that must be left exactly as they are.
    """

    BACKFILL_MIGRATION = "0008_unit_price_backfill.sql"
    D21, D23, D24 = date(2026, 9, 21), date(2026, 9, 23), date(2026, 9, 24)

    # sku: (package_size, size parsed by Python?, first_observed_on, price_cents,
    #       stored unit_price_cents, comparison_unit, comparison_quantity, source)
    SPANS = {
        # Stub era: no unit price, and no size_value either -- the stub parser
        # wrote NULL next to a readable package size.
        "MANGO_EA": ("960 ml", False, D21, 150, None, None, None, "none"),
        "COLA_EA": ("12x355.0 ml", False, D21, 1099, None, None, None, "none"),
        "RICE_EA": ("8 kg", True, D21, 1999, None, None, None, "none"),
        # API first: an undeclared deal priced at the regular rate, and a
        # per-1000 g figure. Both have a package size, so both are re-derived.
        "NECTAR_EA": ("960 ml", True, D23, 150, 24, "ml", 100, "api"),
        "TURKEY_EA": ("175 g", True, D23, 633, 3618, "g", 1000, "api"),
        # API first with no readable size: the API's figure is all there is,
        # rescaled from per 10 ml onto per 100 ml.
        "SPRAY_EA": ("1 sh", False, D23, 499, 12, "ml", 10, "api"),
        # Nothing to work with at all.
        "FOIL_EA": ("30 m", False, D21, 499, None, None, None, "none"),
        # Written by today's code: left alone.
        "BREAD_EA": ("675 g", True, D24, 297, 44, "g", 100, "derived"),
    }

    @pytest.fixture
    def migrated(self, schema_conn):
        from ingest.normalize import parse_package_size

        apply_migrations(schema_conn, before=self.BACKFILL_MIGRATION)
        with schema_conn.cursor() as cur:
            store_id = db.resolve_store_id(schema_conn, "nofrills", "3131")
            for run_on in (self.D21, self.D23, self.D24):
                cur.execute(
                    "INSERT INTO ingest_runs (store_id, run_on) VALUES (%s, %s)", (store_id, run_on)
                )
            for sku, (pkg, parsed, day, price, unit, cu, cq, source) in self.SPANS.items():
                size = parse_package_size(pkg) if parsed else None
                cur.execute(
                    """
                    INSERT INTO products
                        (store_id, retailer_sku, raw_name, package_size, size_value, size_unit)
                    VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
                    """,
                    (store_id, sku, sku, pkg, size[0] if size else None, size[1] if size else None),
                )
                cur.execute(
                    """
                    INSERT INTO price_spans
                        (product_id, first_observed_on, last_confirmed_on, price_cents,
                         unit_price_cents, comparison_unit, comparison_quantity, unit_price_source)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (cur.fetchone()[0], day, day, price, unit, cu, cq, source),
                )
        schema_conn.commit()
        apply_migrations(schema_conn, after="0007_implied_regular_price.sql")
        return schema_conn

    def latest(self, conn) -> dict[str, tuple]:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT retailer_sku, unit_price_cents, comparison_unit, comparison_quantity,
                       unit_price_source, unit_price_backfilled
                  FROM product_latest_price
                """
            )
            return {sku: rest for sku, *rest in cur.fetchall()}

    def test_every_span_gets_what_todays_code_would_have_stored(self, migrated) -> None:
        from ingest.normalize import derive_unit_price, parse_package_size

        latest = self.latest(migrated)
        for sku in ("MANGO_EA", "COLA_EA", "RICE_EA", "NECTAR_EA", "TURKEY_EA"):
            pkg, _parsed, _day, price, *_rest = self.SPANS[sku]
            size_value, size_unit = parse_package_size(pkg)
            expected = derive_unit_price(price, size_value, size_unit)
            assert latest[sku] == [
                expected.cents,
                expected.unit,
                expected.quantity,
                "derived",
                True,
            ], sku

    def test_the_undeclared_deal_is_priced_at_the_shelf_price_not_the_regular_one(
        self, migrated
    ) -> None:
        """Mango Nectar, $1.50 for 960 ml: 16c/100 ml, not the API's 24c."""
        assert self.latest(migrated)["NECTAR_EA"][0] == 16

    def test_an_api_figure_with_no_size_is_rescaled_onto_the_common_basis(self, migrated) -> None:
        assert self.latest(migrated)["SPRAY_EA"] == [120, "ml", 100, "api", True]

    def test_a_span_with_nothing_to_go_on_keeps_no_unit_price(self, migrated) -> None:
        assert self.latest(migrated)["FOIL_EA"] == [None, None, None, "none", False]

    def test_spans_from_the_shelf_price_code_are_untouched(self, migrated) -> None:
        assert self.latest(migrated)["BREAD_EA"] == [44, "g", 100, "derived", False]

    def test_stored_prices_are_not_rewritten(self, migrated) -> None:
        with migrated.cursor() as cur:
            cur.execute(
                """
                SELECT p.retailer_sku, s.unit_price_cents, s.unit_price_source
                  FROM price_spans s JOIN products p ON p.id = s.product_id
                 WHERE p.retailer_sku IN ('MANGO_EA', 'NECTAR_EA')
                 ORDER BY 1
                """
            )
            assert cur.fetchall() == [("MANGO_EA", None, "none"), ("NECTAR_EA", 24, "api")]

    def test_the_daily_view_carries_the_correction_on_every_day(self, migrated) -> None:
        with migrated.cursor() as cur:
            cur.execute(
                """
                SELECT o.observed_on, o.unit_price_cents, o.unit_price_backfilled
                  FROM price_observations o JOIN products p ON p.id = o.product_id
                 WHERE p.retailer_sku = 'MANGO_EA'
                """
            )
            assert cur.fetchall() == [(self.D21, 16, True)]

    def test_the_correction_is_frozen(self, migrated) -> None:
        with migrated.cursor() as cur, pytest.raises(psycopg.errors.RaiseException):
            cur.execute("UPDATE unit_price_backfill SET unit_price_cents = 1")
        migrated.rollback()
        with migrated.cursor() as cur, pytest.raises(psycopg.errors.RaiseException):
            cur.execute("DELETE FROM unit_price_backfill")

    def test_anon_reads_it_through_the_views_and_cannot_write_it(self, migrated) -> None:
        with migrated.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            cur.execute("SELECT count(*) FROM product_latest_price WHERE unit_price_backfilled")
            assert cur.fetchone()[0] == 6
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(
                    "INSERT INTO unit_price_backfill VALUES (1, '2026-09-21', 1, 'g', 100, 'api')"
                )


@pytest.mark.parametrize(
    "package_size",
    [
        "500 g",
        "1.89 l",
        "4 L",
        " 454 g ",
        "12x355.0 ml",
        "6 x 710 ml",
        "2×1.25 l",
        "1 ea",
        "2.27 kg",
        "0.5 kg",
        "160x9.0 ml",
        "3 m",
        "40 sh",
        "",
        "approx 450 g",
        "450g",
        "1.5KG",
        "12 x 0 ml",
        "500\u00a0g",
        "1\u202fl",
        "6\u2009x\u2009710 ml",
    ],
)
def test_the_sql_parser_in_0008_agrees_with_normalize(schema_conn, package_size) -> None:
    """0008 refuses to run if its SQL parser disagrees with the Python one on a
    size Python parsed; and where Python parses nothing, it must not either."""
    from ingest.normalize import parse_package_size

    apply_migrations(schema_conn, before="0008_unit_price_backfill.sql")
    parsed = parse_package_size(package_size)
    with schema_conn.cursor() as cur:
        store_id = db.resolve_store_id(schema_conn, "nofrills", "3131")
        cur.execute("INSERT INTO ingest_runs (store_id, run_on) VALUES (%s, %s)", (store_id, DAY))
        cur.execute(
            """
            INSERT INTO products (store_id, retailer_sku, raw_name, package_size, size_value,
                                  size_unit)
            VALUES (%s, 'X_EA', 'X', %s, %s, %s) RETURNING id
            """,
            (store_id, package_size, *(parsed or (None, None))),
        )
        cur.execute(
            """
            INSERT INTO price_spans (product_id, first_observed_on, last_confirmed_on,
                                     price_cents)
            VALUES (%s, %s, %s, 1000)
            """,
            (cur.fetchone()[0], DAY, DAY),
        )
    schema_conn.commit()

    apply_migrations(schema_conn, after="0007_implied_regular_price.sql")

    with schema_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM unit_price_backfill")
        assert cur.fetchone()[0] == (1 if parsed else 0)


def test_0008_refuses_to_run_when_the_parsers_disagree(schema_conn) -> None:
    apply_migrations(schema_conn, before="0008_unit_price_backfill.sql")
    with schema_conn.cursor() as cur:
        store_id = db.resolve_store_id(schema_conn, "nofrills", "3131")
        cur.execute(
            """
            INSERT INTO products (store_id, retailer_sku, raw_name, package_size, size_value,
                                  size_unit)
            VALUES (%s, 'X_EA', 'X', '1 l', 999, 'ml')
            """,
            (store_id,),
        )
    schema_conn.commit()

    with pytest.raises(psycopg.errors.RaiseException, match="disagrees"):
        apply_migrations(schema_conn, after="0007_implied_regular_price.sql")
    schema_conn.rollback()
    with schema_conn.cursor() as cur:
        cur.execute("SELECT to_regclass('unit_price_backfill')")
        assert cur.fetchone()[0] is None, "nothing may be left behind"


def test_the_schema_check_names_the_missing_migration(schema_conn) -> None:
    apply_migrations(schema_conn, before="0017_product_images.sql")
    with pytest.raises(db.SchemaOutOfDate, match="image_url.*0017"):
        db.check_schema(schema_conn)


def test_the_schema_check_still_refuses_a_much_older_database(schema_conn) -> None:
    apply_migrations(schema_conn, before="0009_product_match_keys.sql")
    with pytest.raises(db.SchemaOutOfDate, match="identity_key"):
        db.check_schema(schema_conn)


def test_refreshing_price_changes_before_0023_is_reported_not_raised(schema_conn) -> None:
    """The night is already written by then, so a missing migration must not fail it."""
    apply_migrations(schema_conn, before="0023_price_changes_table.sql")
    assert db.refresh_price_changes(schema_conn) is None
    with schema_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM price_changes")
        assert cur.fetchone()[0] == 0, "the connection is usable afterwards"


def test_the_schema_check_passes_once_every_migration_is_applied(conn) -> None:
    db.check_schema(conn)


class TestMatchKeys:
    """0009. The nightly write stores ingest/match.py's keys with the product."""

    def milk(self, sku: str, brand: str, name: str) -> NormalizedPrice:
        return replace(
            make_row(1),
            retailer_sku=sku,
            brand=brand,
            raw_name=name,
            package_size="4 l",
            size_value=Decimal(4000),
            size_unit="ml",
        )

    def test_keys_are_written_and_read_back_through_the_view(self, conn) -> None:
        nofrills = db.resolve_store_id(conn, "nofrills", "3131")
        superstore = db.resolve_store_id(conn, "superstore", "1033")
        db.write_store_observations(conn, nofrills, [self.milk("N_EA", "Neilson", "2% Milk")], DAY)
        db.write_store_observations(
            conn, superstore, [self.milk("B_EA", "Beatrice", "Partly Skimmed Milk 2%")], DAY
        )

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT retailer_sku, identity_key, substitute_key
                  FROM product_latest_price ORDER BY retailer_sku
                """
            )
            rows = cur.fetchall()
        assert rows == [
            ("B_EA", "beatrice|2% milk|1|4000ml", "2% milk|1|4000ml"),
            ("N_EA", "neilson|2% milk|1|4000ml", "2% milk|1|4000ml"),
        ]

    def test_keys_follow_a_renamed_product(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [self.milk("N_EA", "Neilson", "2% Milk")], DAY)
        renamed = self.milk("N_EA", "Neilson", "2% Microfiltered Milk")
        db.write_store_observations(conn, store_id, [renamed], date(2026, 9, 22))

        with conn.cursor() as cur:
            cur.execute("SELECT substitute_key FROM products WHERE retailer_sku = 'N_EA'")
            assert cur.fetchone()[0] == "2% microfiltered milk|1|4000ml"

    def test_a_package_that_does_not_parse_gets_no_keys(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        weighed = replace(make_row(1), retailer_sku="STEAK_KG", package_size=None)
        db.write_store_observations(conn, store_id, [weighed], DAY)

        with conn.cursor() as cur:
            cur.execute("SELECT identity_key, substitute_key FROM products")
            assert cur.fetchone() == (None, None)

    def test_a_weighed_item_gets_a_substitute_key_and_no_identity_key(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        weighed = replace(
            make_row(1),
            retailer_sku="STEAK_KG",
            raw_name="Sirloin Tip Steak, Club Pack",
            brand=None,
            package_size="",
            comparison_unit="g",
            comparison_quantity=Decimal(100),
        )
        # An unparsed package with no unit price by weight gets nothing, as before.
        unmeasured = replace(
            make_row(2), retailer_sku="OTHER_KG", package_size="", comparison_unit=None
        )
        db.write_store_observations(conn, store_id, [weighed, unmeasured], DAY)

        with conn.cursor() as cur:
            cur.execute(
                "SELECT retailer_sku, identity_key, substitute_key FROM products ORDER BY 1"
            )
            assert cur.fetchall() == [
                ("OTHER_KG", None, None),
                ("STEAK_KG", None, "weighed|sirloin steak tip|g"),
            ]

    def test_anon_can_read_the_keys(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [self.milk("N_EA", "Neilson", "2% Milk")], DAY)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            cur.execute("SELECT identity_key FROM product_latest_price")
            assert cur.fetchone()[0] == "neilson|2% milk|1|4000ml"


def test_stores_run_on_finds_only_that_days_runs(conn) -> None:
    nofrills = db.resolve_store_id(conn, "nofrills", "3131")
    loblaws = db.resolve_store_id(conn, "loblaw", "1032")
    db.write_store_observations(conn, nofrills, [make_row(1)], DAY)

    assert db.stores_run_on(conn, [nofrills, loblaws], DAY) == {nofrills}
    assert db.stores_run_on(conn, [nofrills, loblaws], DAY + timedelta(days=1)) == set()


class TestPriceChanges:
    """What changed overnight, 0016: the price-changes page reads these views.

    Since 0023 the views read a table the nightly run fills, so each read here
    refreshes it first, as the run does after its last store.
    """

    D1, D2, D3 = (date(2026, 9, d) for d in (21, 22, 23))

    @staticmethod
    def changes(conn) -> list[tuple]:
        db.refresh_price_changes(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT retailer_sku, store_code, changed_on, previous_price_cents, price_cents,
                       change_cents, change_percent
                  FROM price_changes
                 ORDER BY store_code, retailer_sku
                """
            )
            return cur.fetchall()

    def test_drops_and_rises_since_the_previous_run(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(
            conn, store_id, [make_row(1, 500), make_row(2, 500), make_row(3, 500)], self.D1
        )
        db.write_store_observations(
            conn, store_id, [make_row(1, 400), make_row(2, 550), make_row(3, 500)], self.D2
        )

        assert self.changes(conn) == [
            ("SKU000001_EA", "3131", self.D2, 500, 400, -100, Decimal("-20.0")),
            ("SKU000002_EA", "3131", self.D2, 500, 550, 50, Decimal("10.0")),
        ], "the unchanged product is not a change"

    def test_only_the_latest_run_counts(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1, 500)], self.D1)
        db.write_store_observations(conn, store_id, [make_row(1, 400)], self.D2)
        db.write_store_observations(conn, store_id, [make_row(1, 400)], self.D3)

        assert self.changes(conn) == [], "Tuesday's drop is not news on Wednesday"

    def test_a_listing_that_was_missing_last_night_is_not_a_change(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1, 500), make_row(2, 500)], self.D1)
        db.write_store_observations(conn, store_id, [make_row(2, 500)], self.D2)
        db.write_store_observations(conn, store_id, [make_row(1, 300), make_row(2, 500)], self.D3)

        assert self.changes(conn) == []

    def test_a_night_the_store_did_not_run_is_bridged(self, conn) -> None:
        """The previous run is the store's, not the calendar's: a failed night is skipped."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1, 500)], self.D1)
        db.write_store_observations(conn, store_id, [make_row(1, 450)], self.D3)

        assert [c[3:6] for c in self.changes(conn)] == [(500, 450, -50)]

    def test_out_of_stock_and_same_price_changes_are_left_out(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(
            conn,
            store_id,
            [make_row(1, 500, in_stock=True), make_row(2, 500, in_stock=False)],
            self.D1,
        )
        db.write_store_observations(
            conn,
            store_id,
            # 1 goes out of stock at a new price; 2 comes back at the same one.
            [make_row(1, 300, in_stock=False), make_row(2, 500, in_stock=True)],
            self.D2,
        )

        assert self.changes(conn) == []

    def test_each_store_is_read_at_its_own_latest_run(self, conn) -> None:
        nofrills = db.resolve_store_id(conn, "nofrills", "3131")
        loblaws = db.resolve_store_id(conn, "loblaw", "1032")
        db.write_store_observations(conn, nofrills, [make_row(1, 500)], self.D1)
        db.write_store_observations(conn, nofrills, [make_row(1, 400)], self.D2)
        db.write_store_observations(conn, loblaws, [make_row(1, 500)], self.D2)
        db.write_store_observations(conn, loblaws, [make_row(1, 600)], self.D3)

        assert [(c[1], c[2], c[5]) for c in self.changes(conn)] == [
            ("1032", self.D3, 100),
            ("3131", self.D2, -100),
        ]

    def test_counts_tally_drops_and_rises_per_store(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        tonight = {1: 400, 2: 450, 3: 600, 4: 500, 5: 500}
        db.write_store_observations(conn, store_id, [make_row(i, 500) for i in tonight], self.D1)
        db.write_store_observations(
            conn, store_id, [make_row(i, price) for i, price in tonight.items()], self.D2
        )

        db.refresh_price_changes(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT store_id, changed_on, drops, rises FROM price_change_counts")
            assert cur.fetchall() == [(store_id, self.D2, 2, 1)]

    def test_the_page_reads_what_the_last_refresh_stored(self, conn) -> None:
        """0023: the views read a table, so a night shows up when the run stores it."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1, 500), make_row(2, 500)], self.D1)
        db.write_store_observations(conn, store_id, [make_row(1, 400), make_row(2, 500)], self.D2)
        assert db.refresh_price_changes(conn) == 1

        db.write_store_observations(conn, store_id, [make_row(1, 400), make_row(2, 450)], self.D3)
        with conn.cursor() as cur:
            cur.execute("SELECT retailer_sku, changed_on FROM price_changes")
            assert cur.fetchall() == [("SKU000001_EA", self.D2)], "not refreshed yet"

        assert db.refresh_price_changes(conn) == 1
        with conn.cursor() as cur:
            cur.execute("SELECT retailer_sku, changed_on FROM price_changes")
            assert cur.fetchall() == [("SKU000002_EA", self.D3)], "the old night is replaced"

    def test_the_stored_changes_match_the_live_view(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        tonight = {1: 400, 2: 450, 3: 600, 4: 500}
        db.write_store_observations(conn, store_id, [make_row(i, 500) for i in tonight], self.D1)
        db.write_store_observations(
            conn, store_id, [make_row(i, price) for i, price in tonight.items()], self.D2
        )
        db.refresh_price_changes(conn)

        with conn.cursor() as cur:
            cur.execute("SELECT * FROM price_changes ORDER BY product_id")
            stored = cur.fetchall()
            cur.execute("SELECT * FROM price_changes_live ORDER BY product_id")
            assert stored == cur.fetchall()
            assert len(stored) == 3

    def test_only_the_owner_can_refresh_or_read_the_live_view(self, conn) -> None:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT refresh_price_changes()")
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("SELECT count(*) FROM price_changes_live")
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("DELETE FROM price_change_rows")
        conn.rollback()

    def test_anon_can_read_both_views(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1, 500)], self.D1)
        db.write_store_observations(conn, store_id, [make_row(1, 400)], self.D2)

        db.refresh_price_changes(conn)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            cur.execute("SELECT count(*) FROM price_changes")
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT drops FROM price_change_counts")
            assert cur.fetchone()[0] == 1

    def test_the_views_cannot_be_written_through(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(conn, store_id, [make_row(1, 500)], self.D1)
        db.write_store_observations(conn, store_id, [make_row(1, 400)], self.D2)

        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            with pytest.raises(psycopg.errors.Error):
                cur.execute("UPDATE price_changes SET price_cents = 1")


class TestProductImages:
    """0017. The store's photo link is kept with the product and reaches both views."""

    PHOTO = "https://digital.loblaws.ca/PCX/SKU000001_EA/en/1/SKU000001_en_1_400.png"
    NEW_PHOTO = "https://digital.loblaws.ca/PCX/SKU000001_EA/en/2/SKU000001_en_2_400.png"
    D1, D2 = date(2026, 9, 21), date(2026, 9, 22)

    @staticmethod
    def image(conn, view: str = "product_latest_price") -> list[tuple]:
        with conn.cursor() as cur:
            cur.execute(f"SELECT retailer_sku, image_url FROM {view} ORDER BY retailer_sku")
            return cur.fetchall()

    def test_the_link_is_written_and_read_back_through_the_view(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(
            conn, store_id, [replace(make_row(1), image_url=self.PHOTO), make_row(2)], self.D1
        )
        assert self.image(conn) == [("SKU000001_EA", self.PHOTO), ("SKU000002_EA", None)]

    def test_the_link_follows_the_store_photo(self, conn) -> None:
        """Identity, not history: tonight's photo replaces last night's, prices untouched."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(
            conn, store_id, [replace(make_row(1), image_url=self.PHOTO)], self.D1
        )
        db.write_store_observations(
            conn, store_id, [replace(make_row(1), image_url=self.NEW_PHOTO)], self.D2
        )

        assert self.image(conn) == [("SKU000001_EA", self.NEW_PHOTO)]
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM price_spans")
            assert cur.fetchone()[0] == 1, "a new photo is not a price change"

    def test_the_price_changes_view_carries_the_link(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(
            conn, store_id, [replace(make_row(1, 500), image_url=self.PHOTO)], self.D1
        )
        db.write_store_observations(
            conn, store_id, [replace(make_row(1, 400), image_url=self.PHOTO)], self.D2
        )
        db.refresh_price_changes(conn)
        assert self.image(conn, "price_changes") == [("SKU000001_EA", self.PHOTO)]

    def test_anon_can_read_the_link(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        db.write_store_observations(
            conn, store_id, [replace(make_row(1), image_url=self.PHOTO)], self.D1
        )
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            cur.execute("SELECT image_url FROM product_latest_price")
            assert cur.fetchone()[0] == self.PHOTO


class TestSearch:
    """search_products and search_suggestion (0020), which the search box calls."""

    def stock(self, conn, store_code: str, *listings: tuple[str, int]) -> int:
        """One night at a store: each listing's name and shelf price."""
        banner = "nofrills" if store_code == "3131" else "loblaw"
        store_id = db.resolve_store_id(conn, banner, store_code)
        rows = [
            replace(make_row(i), raw_name=name, price_cents=price, in_stock=True)
            for i, (name, price) in enumerate(listings)
        ]
        result = db.write_store_observations(conn, store_id, rows, DAY)
        assert result.errors == []
        return store_id

    def search(self, conn, term: str, store_ids: list[int] | None = None) -> list[str]:
        with conn.cursor() as cur:
            cur.execute("SELECT raw_name FROM search_products(%s, %s)", (term, store_ids))
            return [name for (name,) in cur.fetchall()]

    def suggestion(self, conn, term: str) -> str | None:
        with conn.cursor() as cur:
            cur.execute("SELECT search_suggestion(%s)", (term,))
            return cur.fetchone()[0]

    def test_milk_comes_before_what_only_mentions_milk(self, conn) -> None:
        """The cheapest "milk" used to be a chocolate bar."""
        self.stock(
            conn,
            "3131",
            ("Milk Chocolate Bar", 129),
            ("Buttermilk", 200),
            ("Chocolate Milk", 299),
            ("Oat Milk Alternative, Original", 449),
            ("2% Milk", 655),
            ("Partly Skimmed Milk 2% M.F.", 799),
        )
        assert self.search(conn, "milk") == [
            "2% Milk",  # milk, cheapest first
            "Partly Skimmed Milk 2% M.F.",
            "Chocolate Milk",  # a kind of milk
            "Milk Chocolate Bar",  # milk is in it, but it is a bar
            "Oat Milk Alternative, Original",
            "Buttermilk",  # only inside a longer word
        ]

    def test_a_list_of_ingredients_is_not_named_for_the_first_one(self, conn) -> None:
        self.stock(
            conn,
            "3131",
            ("Banana, Sweet Potato, and Blueberry Strained Organic Baby Food", 100),
            ("Apple, Banana & Blueberry Strained Baby Food", 109),
            ("Bananas, Bunch", 169),
        )
        assert self.search(conn, "banana")[0] == "Bananas, Bunch"

    def test_a_fruit_followed_by_more_fruit_is_a_blend(self, conn) -> None:
        self.stock(
            conn,
            "3131",
            ("Banana, Sweet Potato Blueberry", 100),
            ("Apple, Banana, Kale with Hemp Seed", 129),
            ("Apple, Sweet Potato, Blueberry with Coconut Oil", 129),
            ("Bananas, Bunch", 169),
            ("Apple, Paula Red", 199),
            ("Greek Yogurt, Banana, Blended, 2% MF", 599),
        )
        assert self.search(conn, "banana")[0] == "Bananas, Bunch"
        assert self.search(conn, "apple")[0] == "Apple, Paula Red"
        assert self.search(conn, "yogurt") == ["Greek Yogurt, Banana, Blended, 2% MF"]
        with conn.cursor() as cur:
            cur.execute(
                "SELECT search_tier(%s, NULL, search_words('yogurt'))",
                ("Greek Yogurt, Banana, Blended, 2% MF",),
            )
            # A kind of yogurt (Greek), not a blend named for something else.
            assert cur.fetchone()[0] == 1, "a flavour after the comma is not a blend"

    def test_cheese_is_found_by_its_kind(self, conn) -> None:
        self.stock(
            conn,
            "3131",
            ("Macaroni & Cheese Classic Cheddar", 199),
            ("Mild Cheddar Cheese", 699),
            ("Cheddar Crackers", 299),
        )
        assert self.search(conn, "cheddar") == [
            "Mild Cheddar Cheese",
            "Macaroni & Cheese Classic Cheddar",
            "Cheddar Crackers",
        ]

    def test_two_words_in_the_order_written_beat_the_same_words_reversed(self, conn) -> None:
        self.stock(conn, "3131", ("Chocolate Milk", 299), ("Milk Chocolate Bar", 349))
        assert self.search(conn, "milk chocolate") == ["Milk Chocolate Bar", "Chocolate Milk"]
        assert self.search(conn, "chocolate milk") == ["Chocolate Milk", "Milk Chocolate Bar"]

    def test_what_is_in_stock_comes_first(self, conn) -> None:
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        rows = [
            replace(make_row(0), raw_name="2% Milk", price_cents=125, in_stock=False),
            replace(make_row(1), raw_name="2% Milk", price_cents=599, in_stock=True),
            replace(make_row(2), raw_name="Chocolate Milk", price_cents=99, in_stock=True),
        ]
        assert db.write_store_observations(conn, store_id, rows, DAY).errors == []
        with conn.cursor() as cur:
            cur.execute("SELECT price_cents, in_stock FROM search_products('milk')")
            # The best match first, in stock before out of stock; then a kind of milk.
            assert cur.fetchall() == [(599, True), (125, False), (99, True)]

    def test_listings_not_seen_lately_come_after_those_that_were(self, conn) -> None:
        """A listing the store stopped showing kept its last price as if current (0024)."""
        store_id = db.resolve_store_id(conn, "nofrills", "3131")
        gone = replace(make_row(0), raw_name="2% Milk", price_cents=125, in_stock=True)
        here = replace(make_row(1), raw_name="2% Milk", price_cents=599, in_stock=True)
        assert db.write_store_observations(conn, store_id, [gone, here], DAY).errors == []

        def seen() -> list[tuple[int, bool]]:
            with conn.cursor() as cur:
                cur.execute("SELECT price_cents, recently_seen FROM search_products('milk')")
                return cur.fetchall()

        # Missing for two of the store's last three runs: still seen lately.
        for night in (1, 2):
            day = DAY + timedelta(days=night)
            assert db.write_store_observations(conn, store_id, [here], day).errors == []
        assert seen() == [(125, True), (599, True)]
        # Missing from all three: cheaper, but after the one that was seen.
        assert (
            db.write_store_observations(conn, store_id, [here], DAY + timedelta(days=3)).errors
            == []
        )
        assert seen() == [(599, True), (125, False)]

    def test_recently_seen_is_relative_to_each_stores_own_run(self, conn) -> None:
        """A store whose run failed last night does not turn all its listings stale."""
        ran = self.stock(conn, "3131", ("2% Milk", 599))
        db.write_store_observations(
            conn,
            ran,
            [replace(make_row(0), raw_name="2% Milk", price_cents=599, in_stock=True)],
            DAY + timedelta(days=1),
        )
        missed = self.stock(conn, "1032", ("2% Milk", 655))
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            cur.execute("SELECT store_id, recently_seen FROM product_latest_price ORDER BY 1")
            assert cur.fetchall() == sorted([(ran, True), (missed, True)])

    def test_singular_and_plural_find_each_other(self, conn) -> None:
        self.stock(conn, "3131", ("Banana Chips", 249), ("Bananas, Bunch", 169), ("Berries", 499))
        assert self.search(conn, "banana") == ["Bananas, Bunch", "Banana Chips"]
        assert self.search(conn, "bananas") == ["Bananas, Bunch", "Banana Chips"]
        assert self.search(conn, "berry") == ["Berries"]

    def test_every_word_must_match_in_any_order(self, conn) -> None:
        self.stock(
            conn, "3131", ("Boneless Skinless Chicken Breasts", 1499), ("Chicken Thighs", 999)
        )
        assert self.search(conn, "breast chicken") == ["Boneless Skinless Chicken Breasts"]

    def test_a_number_or_percent_sign_is_matched_literally(self, conn) -> None:
        self.stock(conn, "3131", ("50% Less Fat Cheddar", 899), ("Mild Cheddar Cheese", 699))
        assert self.search(conn, "50%") == ["50% Less Fat Cheddar"]
        assert self.search(conn, "5_%") == []

    def test_stores_out_of_scope_are_left_out(self, conn) -> None:
        here = self.stock(conn, "3131", ("2% Milk", 655))
        self.stock(conn, "1032", ("2% Milk", 599))
        with conn.cursor() as cur:
            cur.execute("SELECT store_id FROM search_products('milk', %s)", ([here],))
            assert [store for (store,) in cur.fetchall()] == [here]

    def test_a_misspelled_word_is_corrected_to_one_a_name_contains(self, conn) -> None:
        self.stock(
            conn, "3131", ("Bananas, Bunch", 169), ("Banana Chips", 249), ("Chocolate Milk", 299)
        )
        assert self.suggestion(conn, "banaana") == "banana"
        assert self.suggestion(conn, "chocolate milkk") == "chocolate milk"

    def test_nothing_is_suggested_for_a_search_that_matches_or_resembles_nothing(
        self, conn
    ) -> None:
        self.stock(conn, "3131", ("Bananas, Bunch", 169))
        assert self.suggestion(conn, "banana") is None
        assert self.suggestion(conn, "zqxjv") is None

    def test_anon_can_search(self, conn) -> None:
        self.stock(conn, "3131", ("Bananas, Bunch", 169))
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE anon")
            cur.execute("SELECT raw_name FROM search_products('banana')")
            assert cur.fetchall() == [("Bananas, Bunch",)]
            cur.execute("SELECT search_suggestion('banaana')")
            assert cur.fetchone()[0] == "bananas"
