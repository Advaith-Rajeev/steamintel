"""Keep the database current from the Steam API: prices, review totals, Steam Deck status, user tags,
and games released after the September 2025 dataset.

Run after init.py has built the database. Safe to stop (Ctrl+C) and re-run at any time:
each batch is saved as it finishes, and games refreshed recently are skipped.

    python updater.py                    # every game not refreshed in the last 7 days (~25 min for all)
    python updater.py --limit 1000       # only the 1,000 most out-of-date games
    python updater.py --app-id 413150    # specific games, even if recently refreshed
    python updater.py --dry-run          # show what would change without saving
    python updater.py --batch-size 250   # full run in ~10 min instead of ~25 (fewer, bigger requests)
    python updater.py --no-discover      # skip looking for newly released games

Finding new games needs STEAM_API_KEY in .env; everything else works without a key.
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
from names import company_key

load_dotenv()
DB_URL = os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/steamintel")

# Steam's steam_deck_compat_category -> game.steam_deck_status
DECK_STATUS = {0: "Unknown", 1: "Unsupported", 2: "Playable", 3: "Verified"}

# Same table as schema.sql, so databases built before this table (or its newest column) existed still work.
REFRESH_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS game_refresh (
    app_id            INTEGER PRIMARY KEY REFERENCES game(app_id) ON DELETE CASCADE,
    refreshed_at      TIMESTAMPTZ NOT NULL,
    store_status      SMALLINT,
    tags_refreshed_at TIMESTAMPTZ
);
ALTER TABLE game_refresh ADD COLUMN IF NOT EXISTS tags_refreshed_at TIMESTAMPTZ;
"""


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


def sync_tags(cur):
    """Make the tag table hold Steam's user tags ("Farming Sim", "Cozy", ...). Returns their IDs.

    Databases built from the CSVs (before this change) have Steam *categories* ("Co-op",
    "Steam Achievements") in tag instead. Their IDs overlap with real tag IDs but mean something
    else, so if any row doesn't match Steam's tag list, the old rows and their links are cleared.
    """
    tags = steam_api.get_tag_list()
    cur.execute("SELECT tag_id, name FROM tag")
    stale = [row for row in cur.fetchall() if tags.get(row[0]) != row[1]]
    cleared = False
    if stale:
        cur.execute("SELECT count(*) FROM tag")
        if len(stale) == cur.fetchone()[0]:  # nothing matches: old categories, not renamed tags
            cur.execute("TRUNCATE tag CASCADE")  # CASCADE also empties game_tag
            cur.execute("UPDATE game_refresh SET tags_refreshed_at = NULL")  # every game needs its real tags
            cleared = True
        else:  # a few tags renamed or removed by Steam: drop just those
            cur.execute("DELETE FROM tag WHERE tag_id = ANY(%s)", ([r[0] for r in stale],))
    psycopg2.extras.execute_values(cur, """
        INSERT INTO tag (tag_id, name) VALUES %s
        ON CONFLICT (tag_id) DO UPDATE SET name = EXCLUDED.name
    """, list(tags.items()))
    cur.execute("SELECT setval(pg_get_serial_sequence('tag', 'tag_id'), (SELECT MAX(tag_id) FROM tag))")
    return set(tags), cleared


def _release_date(item):
    rel = item.get("release") or {}
    ts = rel.get("original_steam_release_date") or rel.get("steam_release_date")  # original if re-released
    return datetime.fromtimestamp(ts, timezone.utc).date() if ts else None  # None = coming soon


def _company_ids(cur, table, id_col):
    cur.execute(f"SELECT {id_col}, name FROM {table}")
    return {company_key(name): id_ for id_, name in cur.fetchall()}


def _company_id(cur, table, id_col, ids, name):
    # reuse the existing row for the same company ("Valve" == "Valve Corporation"), else add one
    key = company_key(name)
    if key not in ids:
        cur.execute(f"INSERT INTO {table} (name) VALUES (%s) ON CONFLICT (name) DO NOTHING RETURNING {id_col}", (name,))
        row = cur.fetchone()
        if row is None:  # exact name already there (it maps to a different key only in odd cases)
            cur.execute(f"SELECT {id_col} FROM {table} WHERE name = %s", (name,))
            row = cur.fetchone()
        ids[key] = row[0]
    return ids[key]


def discover_new_games(conn, args, known_tags):
    """Add games that are on Steam but not in the database (released after September 2025)."""
    api_key = os.getenv("STEAM_API_KEY")
    if not api_key:
        print("Skipping new-game discovery: set STEAM_API_KEY in .env to enable it.")
        return 0
    with conn.cursor() as cur:
        cur.execute("SELECT app_id FROM game")
        have = {row[0] for row in cur.fetchall()}
    new_ids = sorted(set(steam_api.get_all_game_ids(api_key)) - have)[:args.max_new]
    print(f"New games on Steam since the dataset: {len(new_ids):,}")
    if not new_ids or args.dry_run:
        return 0

    with conn.cursor() as cur:
        devs = _company_ids(cur, "developer", "developer_id")
        pubs = _company_ids(cur, "publisher", "publisher_id")
        cur.execute("SELECT lower(name), genre_id FROM genre")
        genres = dict(cur.fetchall())
        cur.execute("SELECT tag_id, lower(name) FROM tag")
        tag_names = dict(cur.fetchall())
    conn.rollback()

    added = 0
    size = max(1, min(args.batch_size, 250))
    for n in range(0, len(new_ids), size):
        batch = new_ids[n:n + size]
        items = steam_api.get_store_items(batch, details=True)
        live = [a for a in batch if (items.get(a) or {}).get("success") == 1 and items[a].get("name")]
        with conn.cursor() as cur:
            for app_id in live:
                item = items[app_id]
                price, discount, deck, _ = parse_item(item)
                cur.execute("""
                    INSERT INTO game (app_id, name, release_date, price_usd, discount_pct, steam_deck_status)
                    VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (app_id) DO NOTHING
                """, (app_id, item["name"], _release_date(item), price, discount or 0, deck or "Unknown"))
                info = item.get("basic_info") or {}
                for d in {x["name"] for x in info.get("developers", []) if x.get("name")}:
                    cur.execute("INSERT INTO game_developer VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                (app_id, _company_id(cur, "developer", "developer_id", devs, d)))
                for p in {x["name"] for x in info.get("publishers", []) if x.get("name")}:
                    cur.execute("INSERT INTO game_publisher VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                (app_id, _company_id(cur, "publisher", "publisher_id", pubs, p)))
                # Steam's genres are also user tags ("Action", "RPG", "Indie"), so a new game's
                # genres are its tags whose names match a genre in our table
                for t in item.get("tags") or []:
                    genre_id = genres.get(tag_names.get(t["tagid"]))
                    if genre_id:
                        cur.execute("INSERT INTO game_genre VALUES (%s, %s) ON CONFLICT DO NOTHING", (app_id, genre_id))
            save_batch(cur, live, items, datetime.now(timezone.utc), known_tags)  # reviews, tags, refresh row
        conn.commit()
        added += len(live)
        print(f"  new games batch {n // size + 1}/{-(-len(new_ids) // size)}: added {len(live)}/{len(batch)}")
    return added


def pick_games(cur, args):
    """[(app_id, tags_due)] for the games to refresh. tags_due: their tags are over --tag-days old."""
    due = "(f.tags_refreshed_at IS NULL OR f.tags_refreshed_at < now() - make_interval(days => %(tag_days)s))"
    if args.app_id:
        cur.execute(f"""SELECT g.app_id, {due} FROM game g LEFT JOIN game_refresh f ON f.app_id = g.app_id
                        WHERE g.app_id = ANY(%(ids)s) ORDER BY g.app_id""",
                    {"tag_days": args.tag_days, "ids": args.app_id})
    else:
        # never-refreshed games first, then the oldest refreshes
        cur.execute(f"""
            SELECT g.app_id, {due}
            FROM game g
            LEFT JOIN game_refresh f ON f.app_id = g.app_id
            WHERE f.refreshed_at IS NULL OR f.refreshed_at < now() - make_interval(days => %(stale_days)s)
            ORDER BY f.refreshed_at NULLS FIRST, g.app_id
            LIMIT %(limit)s
        """, {"tag_days": args.tag_days, "stale_days": args.stale_days, "limit": args.limit})
    return cur.fetchall()


def save_batch(cur, app_ids, items, now, known_tags, with_tags=True):
    # with_tags: the request asked Steam for tags, so replace each live game's tags and note when
    games, reviews, refreshed, tagged, tag_links = [], [], [], [], []
    for app_id in app_ids:
        item = items.get(app_id)
        live = bool(item) and item.get("success") == 1
        price, discount, deck, review = parse_item(item)
        if (price, deck) != (None, None):
            games.append((app_id, price, discount, deck))
        if review is not None:
            reviews.append((app_id, *review))
        if with_tags and live:
            tagged.append(app_id)  # a live game with no tags gets its old tags cleared, which is correct
            tag_links += [(app_id, t["tagid"]) for t in item.get("tags") or [] if t["tagid"] in known_tags]
        # tags count as checked even for delisted games (Steam has none to give), or they'd be
        # "due" forever and cost an extra request every run; their old tags are left in place
        refreshed.append((app_id, now, item.get("success") if item else None, now if with_tags else None))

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

    # a game's tags are replaced as a set: Steam's current top tags, not old ones plus new ones
    if tagged:
        cur.execute("DELETE FROM game_tag WHERE app_id = ANY(%s)", (tagged,))
        psycopg2.extras.execute_values(cur, "INSERT INTO game_tag (app_id, tag_id) VALUES %s ON CONFLICT DO NOTHING",
                                       tag_links)

    # tags_refreshed_at only moves when this batch fetched tags; otherwise the old time is kept
    psycopg2.extras.execute_values(cur, """
        INSERT INTO game_refresh (app_id, refreshed_at, store_status, tags_refreshed_at) VALUES %s
        ON CONFLICT (app_id) DO UPDATE
        SET refreshed_at = EXCLUDED.refreshed_at, store_status = EXCLUDED.store_status,
            tags_refreshed_at = COALESCE(EXCLUDED.tags_refreshed_at, game_refresh.tags_refreshed_at)
    """, refreshed, template="(%s, %s, %s, %s::timestamptz)")

    return len(games), len(reviews), sum(1 for r in refreshed if r[2] == 1)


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
    parser.add_argument("--no-discover", action="store_true", help="don't look for newly released games")
    parser.add_argument("--max-new", type=int, default=None, help="add at most this many new games per run")
    parser.add_argument("--tag-days", type=int, default=7,
                        help="re-fetch a game's user tags only if they're older than this (default 7)")
    args = parser.parse_args()

    conn = psycopg2.connect(DB_URL)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(REFRESH_TABLE_SQL)
            known_tags, cleared = sync_tags(cur)
            if args.dry_run:
                conn.rollback()
        if cleared and not args.dry_run:
            print("The tag table held Steam categories from the CSVs; replaced them with Steam's user tags.\n"
                  "Games get their tags as they're refreshed. For all of them now, run:\n"
                  "  python updater.py --stale-days 0 --batch-size 250")

        if not args.no_discover and not args.app_id:
            discover_new_games(conn, args, known_tags)

        with conn, conn.cursor() as cur:
            picked = pick_games(cur, args)
        if not picked:
            print("Nothing to refresh: every game was refreshed within the last "
                  f"{args.stale_days} days. Use --stale-days 0 to refresh anyway.")
            return 0

        # A request either asks for tags or doesn't, so games whose tags are due go in their own
        # batches; the rest get smaller responses and skip rewriting 20 tag rows each.
        size = max(1, min(args.batch_size, 250))
        app_ids = [a for a, _ in picked]
        with_tags = [a for a, due in picked if due]
        without = [a for a, due in picked if not due]
        batches = ([(with_tags[i:i + size], True) for i in range(0, len(with_tags), size)]
                   + [(without[i:i + size], False) for i in range(0, len(without), size)])
        print(f"Refreshing {len(app_ids):,} games in {len(batches):,} requests "
              f"({len(with_tags):,} also get their user tags, as they're over {args.tag_days} days old)"
              f"{' (dry run: nothing will be saved)' if args.dry_run else ''}...")

        totals = [0, 0, 0]
        for n, (batch, tags) in enumerate(batches, 1):
            items = steam_api.get_store_items(batch, tags=tags)
            with conn.cursor() as cur:
                counts = save_batch(cur, batch, items, datetime.now(timezone.utc), known_tags, with_tags=tags)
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
