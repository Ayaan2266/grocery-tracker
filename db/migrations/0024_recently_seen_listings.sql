-- 0024_recently_seen_listings.sql
-- Tell a listing the store still shows from one it has stopped showing.
--
-- product_latest_price gives each product its most recent span, however old.
-- A listing the nightly run stopped finding (dropped by the store, or pushed
-- past the 48 results each search term returns) kept its last price for
-- good: on 2026-12-15, 14 of the 60 "milk" results had not been seen in the
-- latest run, the oldest since 2026-10-28, and four of them were the first
-- five, "cheapest", results. Basket totals and the "cheapest here" claim on
-- product pages added up the same rows.
--
-- The view gains recently_seen: the listing was seen in one of its store's
-- last three runs. On 2026-12-20, 28,042 of 89,152 listings were missing
-- from their store's latest run; 2,821 of them by only one to three nights,
-- mostly listings moving in and out of a term's 48 results, and 14,412 by
-- more than a month. Three runs keep the first kind priced instead of
-- flickering in and out of basket totals night by night, and drop the rest.
-- Runs, not days, so a store whose run failed does not turn every listing it
-- has stale; the site shows how fresh each store is separately. A store with
-- no run at all cannot have listings, but counts them as seen rather than
-- guess.
--
-- search_products sorts listings not recently seen after those that were,
-- within each tier of match, before in stock and price. Nothing is hidden:
-- the site labels them "Last seen" and leaves them out of totals.
--
-- The column goes at the end, as CREATE OR REPLACE VIEW requires, so it can
-- go in before or after the code that reads it: the site treats a row
-- without it as seen.
--
-- Everything else is 0017's view and 0022's function.

BEGIN;

-- security_invoker is repeated: CREATE OR REPLACE VIEW replaces the options.
CREATE OR REPLACE VIEW product_latest_price WITH (security_invoker = true) AS
SELECT p.id                AS product_id,
       p.retailer_sku,
       p.raw_name,
       p.brand,
       p.package_size,
       p.size_value,
       p.size_unit,
       s.id                AS store_id,
       s.store_code,
       s.label             AS store_label,
       r.banner_slug,
       r.name              AS retailer_name,
       o.last_confirmed_on AS observed_on,
       o.price_cents,
       o.was_price_cents,
       coalesce(b.unit_price_cents, o.unit_price_cents)       AS unit_price_cents,
       coalesce(b.comparison_unit, o.comparison_unit)         AS comparison_unit,
       coalesce(b.comparison_quantity, o.comparison_quantity) AS comparison_quantity,
       coalesce(b.unit_price_source, o.unit_price_source)     AS unit_price_source,
       o.in_stock,
       o.implied_regular_cents,
       b.product_id IS NOT NULL                               AS unit_price_backfilled,
       p.identity_key,
       p.substitute_key,
       p.image_url,
       coalesce(o.last_confirmed_on >= lr.since, true)        AS recently_seen
  FROM products p
  JOIN stores s    ON s.id = p.store_id
  JOIN retailers r ON r.id = s.retailer_id
 CROSS JOIN LATERAL (
       SELECT *
         FROM price_spans ps
        WHERE ps.product_id = p.id
        ORDER BY ps.first_observed_on DESC
        LIMIT 1
       ) o
  LEFT JOIN unit_price_backfill b ON b.product_id = o.product_id
                                 AND b.first_observed_on = o.first_observed_on
  -- One row per store: the oldest of its last three runs. About ten rows,
  -- from a few thousand runs in all.
  LEFT JOIN (SELECT store_id, min(run_on) AS since
               FROM (SELECT store_id, run_on,
                            row_number() OVER (PARTITION BY store_id ORDER BY run_on DESC) AS recency
                       FROM ingest_runs) runs
              WHERE recency <= 3
              GROUP BY store_id) lr ON lr.store_id = s.id;

-- search_products returns the view's rows, so it gains the column too.
CREATE OR REPLACE FUNCTION search_products(
    search_term text,
    store_ids integer[] DEFAULT NULL,
    sort_by text DEFAULT 'price',
    max_rows integer DEFAULT 61
) RETURNS SETOF product_latest_price
LANGUAGE plpgsql STABLE
SET search_path FROM CURRENT
AS $$
DECLARE
    words text[] := search_words(search_term);
    tokens text[] := ARRAY(
        SELECT t FROM regexp_split_to_table(lower(trim(coalesce(search_term, ''))), '\s+') AS t
         WHERE t <> '');
    filters text[] := '{}';
    token text;
    word text;
BEGIN
    IF cardinality(tokens) = 0 THEN
        RETURN;
    END IF;

    -- One ILIKE per word, written out as literals so the planner can take
    -- each to the trigram index on products.raw_name (0004).
    FOREACH token IN ARRAY tokens LOOP
        IF token ~ '[[:digit:]]' THEN
            filters := filters || format(
                'replace(lower(v.raw_name || '' '' || coalesce(v.package_size, '''')), '' '', '''') LIKE %L',
                '%' || search_like_escape(token) || '%');
        ELSE
            FOREACH word IN ARRAY search_words(token) LOOP
                filters := filters || format(
                    'v.raw_name ILIKE %L', '%' || search_like_escape(search_stem(word)) || '%');
            END LOOP;
        END IF;
    END LOOP;
    IF cardinality(filters) = 0 THEN
        -- Nothing but punctuation and stopwords: the whole term, as before.
        filters := ARRAY[format(
            'v.raw_name ILIKE %L', '%' || search_like_escape(trim(search_term)) || '%')];
    END IF;

    RETURN QUERY EXECUTE format(
        'SELECT v.* FROM product_latest_price v
          WHERE %s AND ($1 IS NULL OR v.store_id = ANY ($1))
          ORDER BY search_tier(v.raw_name, v.brand, $2),
                   NOT v.recently_seen,
                   NOT v.in_stock,
                   CASE WHEN $3 = ''value'' THEN v.comparison_unit END ASC NULLS LAST,
                   CASE WHEN $3 = ''value'' THEN v.unit_price_cents END ASC NULLS LAST,
                   v.price_cents, v.product_id
          LIMIT $4',
        array_to_string(filters, ' AND '))
    USING store_ids, words, sort_by, least(greatest(coalesce(max_rows, 61), 1), 601);
END
$$;

COMMIT;
