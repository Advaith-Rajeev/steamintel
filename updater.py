"""Refresh prices, review totals and Steam Deck status for loaded games from the Steam API.

Run after init.py has built the database. Safe to stop (Ctrl+C) and re-run at any time:
each batch is saved as it finishes, and games refreshed recently are skipped.

    python updater.py                    # every game not refreshed in the last 7 days (~25 min for all)
    python updater.py --limit 1000       # only the 1,000 most out-of-date games
    python updater.py --app-id 413150    # specific games, even if recently refreshed
    python updater.py --dry-run          # show what would change without saving
    python updater.py --batch-size 250   # first full run in ~10 min instead of ~25 (fewer, bigger requests)

To run it automatically overnight, see schedule_updater.py.
"""
import argparse
import os
import sys
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

import steam_api

load_dotenv()
DB_URL = os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/steamintel")

# Steam's steam_deck_compat_category -> game.steam_deck_status
DECK_STATUS = {0: "Unknown", 1: "Unsupported", 2: "Playable", 3: "Verified"}

# Same table as schema.sql, so databases built before this table existed still work.
REFRESH_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS game_refresh (
    app_id        INTEGER PRIMARY KEY REFERENCES game(app_id) ON DELETE CASCADE,
    refreshed_at  TIMESTAMPTZ NOT NULL,
    store_status  SMALLINT
)"""


def parse_item(item):
    """Turn one GetItems result into (price_usd, discount_pct, deck_status, review).

    None means "Steam didn't say": the updater keeps the current value instead of erasing it.
    """
    if item is None or item.get("success") != 1:
        return None, None, None, None  # delisted, region-locked or unknown app: change nothing

    price = discount = None
    option = item.get("best_purchase_option") or {}
    if item.get("is_free"):
        price, discount = 0.0, 0
    # skip bundles: their price covers several games, not this one
    elif "final_price_in_cents" in option and not option.get("bundleid") and option.get("included_game_count", 1) == 1:
        price = int(option["final_price_in_cents"]) / 100
        discount = int(option.get("discount_pct") or 0)

    deck = DECK_STATUS.get((item.get("platforms") or {}).get("steam_deck_compat_category"))

    review = None
    summary = (item.get("reviews") or {}).get("summary_filtered")
    if summary is not None:
        count = int(summary.get("review_count") or 0)
        review = (summary.get("percent_positive") if count else None, count)

    return price, discount, deck, review


def pick_games(cur, args):
    if args.app_id:
        cur.execute("SELECT app_id FROM game WHERE app_id = ANY(%s) ORDER BY app_id", (args.app_id,))
    else:
        # never-refreshed games first, then the oldest refreshes
        cur.execute("""
            SELECT g.app_id
            FROM game g
            LEFT JOIN game_refresh f ON f.app_id = g.app_id
            WHERE f.refreshed_at IS NULL OR f.refreshed_at < now() - make_interval(days => %s)
            ORDER BY f.refreshed_at NULLS FIRST, g.app_id
            LIMIT %s
        """, (args.stale_days, args.limit))
    return [row[0] for row in cur.fetchall()]


def save_batch(cur, app_ids, items, now):
    games, reviews, refreshed = [], [], []
    for app_id in app_ids:
        item = items.get(app_id)
        price, discount, deck, review = parse_item(item)
        if (price, deck) != (None, None):
            games.append((app_id, price, discount, deck))
        if review is not None:
            reviews.append((app_id, *review))
        refreshed.append((app_id, now, item.get("success") if item else None))

    # COALESCE keeps the current value wherever Steam returned nothing
    psycopg2.extras.execute_values(cur, """
        UPDATE game g
        SET price_usd         = COALESCE(v.price, g.price_usd),
            discount_pct      = COALESCE(v.discount, g.discount_pct),
            steam_deck_status = COALESCE(v.deck, g.steam_deck_status)
        FROM (VALUES %s) AS v(app_id, price, discount, deck)
        WHERE g.app_id = v.app_id
    """, games, template="(%s::int, %s::numeric, %s::smallint, %s::text)")

    # one review row per game; Steam's real totals replace the 100-review sample from the CSVs
    psycopg2.extras.execute_values(cur, """
        INSERT INTO review (app_id, review_score_pct, total_reviews) VALUES %s
        ON CONFLICT (app_id) DO UPDATE
        SET review_score_pct = EXCLUDED.review_score_pct, total_reviews = EXCLUDED.total_reviews
    """, reviews)

    psycopg2.extras.execute_values(cur, """
        INSERT INTO game_refresh (app_id, refreshed_at, store_status) VALUES %s
        ON CONFLICT (app_id) DO UPDATE
        SET refreshed_at = EXCLUDED.refreshed_at, store_status = EXCLUDED.store_status
    """, refreshed)

    return len(games), len(reviews), sum(1 for _, _, status in refreshed if status == 1)


def show_preview(conn, app_ids, items):
    # dry run: what's in the database now vs what Steam returned ("keep" = Steam gave nothing, value stays)
    with conn.cursor() as cur:
        cur.execute("""
            SELECT g.app_id, g.name, g.price_usd, g.steam_deck_status, r.review_score_pct, r.total_reviews
            FROM game g LEFT JOIN review r ON r.app_id = g.app_id
            WHERE g.app_id = ANY(%s) ORDER BY g.app_id
        """, (app_ids,))
        rows = cur.fetchall()
    fmt = "  {:<26} {:>15}  {:>22}  {:>26}"
    print(fmt.format("game", "price", "Steam Deck", "reviews (% positive)"))
    for app_id, name, price, deck, score, count in rows:
        new_price, _, new_deck, new_review = parse_item(items.get(app_id))
        old_rev = f"{score:.0f}% of {count:,}" if count is not None else "none"
        new_rev = f"{new_review[0]}% of {new_review[1]:,}" if new_review else "keep"
        print(fmt.format(
            (name or "")[:26],
            f"{price if price is not None else '-'} > {new_price if new_price is not None else 'keep'}",
            f"{deck} > {new_deck or 'keep'}",
            f"{old_rev} > {new_rev}"))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stale-days", type=int, default=7, help="refresh games older than this (default 7)")
    parser.add_argument("--limit", type=int, default=None, help="refresh at most this many games")
    parser.add_argument("--app-id", type=int, action="append", help="refresh this game (repeatable)")
    parser.add_argument("--dry-run", action="store_true", help="fetch and report, but save nothing")
    # each request takes ~1 s whatever its size (steam_api spaces requests 1 s apart), so bigger
    # batches mean fewer requests and a faster run; Steam accepts up to 250 games per request
    parser.add_argument("--batch-size", type=int, default=steam_api.ITEMS_BATCH,
                        help=f"games per request, 1-250 (default {steam_api.ITEMS_BATCH})")
    args = parser.parse_args()

    conn = psycopg2.connect(DB_URL)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(REFRESH_TABLE_SQL)
            app_ids = pick_games(cur, args)

        if not app_ids:
            print("Nothing to refresh: every game was refreshed within the last "
                  f"{args.stale_days} days. Use --stale-days 0 to refresh anyway.")
            return 0

        size = max(1, min(args.batch_size, 250))
        batches = [app_ids[i:i + size] for i in range(0, len(app_ids), size)]
        print(f"Refreshing {len(app_ids):,} games in {len(batches):,} requests"
              f"{' (dry run: nothing will be saved)' if args.dry_run else ''}...")

        totals = [0, 0, 0]
        for n, batch in enumerate(batches, 1):
            items = steam_api.get_store_items(batch)
            with conn.cursor() as cur:
                counts = save_batch(cur, batch, items, datetime.now(timezone.utc))
            if args.dry_run:
                conn.rollback()
                if n == 1:
                    show_preview(conn, batch[:8], items)
            else:
                conn.commit()  # save each batch, so stopping midway keeps the work done so far
            totals = [t + c for t, c in zip(totals, counts)]
            print(f"  batch {n}/{len(batches)}: {counts[2]}/{len(batch)} live on the store")

        would = "would be " if args.dry_run else ""
        print(f"Done{' (dry run, nothing saved)' if args.dry_run else ''}. "
              f"Games {would}updated: {totals[0]:,}, review rows {would}written: {totals[1]:,}, "
              f"live on the store: {totals[2]:,} of {len(app_ids):,}.")
        return 0
    except KeyboardInterrupt:
        conn.rollback()
        print("\nStopped. Batches already finished are saved; run again to continue.")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
