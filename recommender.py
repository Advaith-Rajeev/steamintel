# Builds a taste profile from the user's Steam library and scores unowned games against it.
# Plain Python + SQL, no LLM: the same library always gives the same profile, and tool.py caches it.
#
# Every function takes `run(sql, params) -> list of dict rows`, so this file doesn't need its own
# database connection (tool.py passes its read-only one).

import math
from datetime import datetime, timezone

PROFILE_GAMES = 30      # how many of the user's games shape the profile
PROFILE_FEATURES = 15   # how many genres/tags the profile keeps
RECENT_BOOST = 2.0      # playtime in the last 2 weeks counts this much more than older playtime
MIN_FEATURE = 0.05      # drop genres/tags under 5% of the top one's weight (noise like "Single-player")
MIN_MATCH = 0.15        # don't recommend games covering under 15% of the profile, however well reviewed


def _game_weight(hours_total, hours_recent):
    # log so 1,000 hours of one game doesn't drown out everything else
    return math.log1p(hours_total) + RECENT_BOOST * math.log1p(hours_recent)


def build_profile(run, library, recent_hours):
    """Weighted genres/tags the user plays most, plus the price they usually play at.

    library: [{"appid", "name", "playtime_hours"}] from get_userLib.
    recent_hours: {appid: hours played in the last 2 weeks}.
    Returns a JSON-safe dict, or None if none of the user's games are in the database.
    """
    weights = {g["appid"]: _game_weight(g["playtime_hours"], recent_hours.get(g["appid"], 0))
               for g in library}
    if not any(weights.values()):
        weights = dict.fromkeys(weights, 1.0)  # nothing played yet: treat every owned game equally

    # only games that are in our database can contribute genres/tags
    in_db = {r["app_id"]: r for r in run(
        "SELECT app_id, name, price_usd FROM game WHERE app_id = ANY(%s)", (list(weights),))}
    top = sorted((a for a in in_db if weights[a] > 0), key=weights.get, reverse=True)[:PROFILE_GAMES]
    if not top:
        return None

    # Weight each genre/tag by how much the user plays games that have it, times how rare it is
    # across the catalog (IDF). Without the rarity factor, "Single-player" and "Indie" top every
    # profile because nearly every game has them, and they say little about taste.
    rows = run("""
        WITH features AS (
            SELECT gg.app_id, 'genre' AS kind, ge.genre_id AS id, ge.name
            FROM game_genre gg JOIN genre ge ON ge.genre_id = gg.genre_id
            UNION ALL
            SELECT gt.app_id, 'tag', t.tag_id, t.name
            FROM game_tag gt JOIN tag t ON t.tag_id = gt.tag_id
        ),
        catalog AS (
            SELECT kind, id, COUNT(*) AS n FROM features GROUP BY kind, id
        )
        SELECT f.app_id, f.kind, f.id, f.name,
               LN((SELECT COUNT(*) FROM game)::float8 / c.n) AS idf
        FROM features f JOIN catalog c USING (kind, id)
        WHERE f.app_id = ANY(%s)
    """, (top,))

    scores = {}
    for r in rows:
        key = (r["kind"], r["id"], r["name"])
        scores[key] = scores.get(key, 0.0) + weights[r["app_id"]] * r["idf"]
    best = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:PROFILE_FEATURES]
    if not best:
        return None
    peak = best[0][1]

    priced = [(float(in_db[a]["price_usd"]), weights[a]) for a in top if in_db[a]["price_usd"] is not None]
    typical_price = (round(sum(p * w for p, w in priced) / sum(w for _, w in priced), 2)
                     if priced and sum(w for _, w in priced) else None)

    return {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "based_on": [in_db[a]["name"] for a in top[:10]],
        "features": [{"kind": k, "id": i, "name": n, "weight": round(s / peak, 3)}
                     for (k, i, n), s in best if s / peak >= MIN_FEATURE],
        "typical_price_usd": typical_price,
        "owned_app_ids": list(weights),
    }


def recommend(run, profile, limit=10, max_price_usd=None, min_reviews=100):
    """Unowned games ranked by how well their genres/tags match the profile, adjusted for quality.

    score = match (share of the profile's weight the game covers, 0-1)
          x review score (% positive)
          x confidence (grows with review count, full at 1,000+ reviews)
    so a perfect match with 3 reviews doesn't beat a strong match with 50,000.
    """
    feats = profile["features"]
    total_weight = sum(f["weight"] for f in feats)
    return run("""
        WITH profile AS (
            SELECT * FROM unnest(%(kinds)s::text[], %(ids)s::int[], %(names)s::text[], %(weights)s::float8[])
                AS p(kind, id, name, weight)
        ),
        features AS (
            SELECT app_id, 'genre' AS kind, genre_id AS id FROM game_genre WHERE genre_id = ANY(%(genre_ids)s)
            UNION ALL
            SELECT app_id, 'tag', tag_id FROM game_tag WHERE tag_id = ANY(%(tag_ids)s)
        ),
        matches AS (
            SELECT f.app_id, SUM(p.weight) / %(total_weight)s AS match,
                   (array_agg(p.name ORDER BY p.weight DESC))[1:3] AS because
            FROM features f JOIN profile p USING (kind, id)
            WHERE NOT (f.app_id = ANY(%(owned)s))
            GROUP BY f.app_id
        )
        SELECT g.app_id, g.name, g.price_usd, g.steam_deck_status,
               r.review_score_pct, r.total_reviews,
               ROUND((m.match * 100)::numeric, 1) AS match_pct,
               ROUND((m.match * r.review_score_pct / 100.0
                      * LEAST(1.0, LN(1 + r.total_reviews) / LN(1001)))::numeric, 4) AS score,
               m.because
        FROM matches m
        JOIN game g   ON g.app_id = m.app_id
        JOIN review r ON r.app_id = m.app_id
        -- store_status 1 = live on the store; anything else (e.g. 15) means Steam no longer sells it.
        -- No game_refresh row = not checked yet, so it's kept.
        LEFT JOIN game_refresh f ON f.app_id = m.app_id
        WHERE m.match >= %(min_match)s
          AND COALESCE(f.store_status, 1) = 1
          AND r.total_reviews >= %(min_reviews)s
          AND (%(max_price)s::numeric IS NULL OR g.price_usd <= %(max_price)s)
        ORDER BY score DESC, r.total_reviews DESC
        LIMIT %(limit)s
    """, {
        "kinds": [f["kind"] for f in feats], "ids": [f["id"] for f in feats],
        "names": [f["name"] for f in feats], "weights": [f["weight"] for f in feats],
        "genre_ids": [f["id"] for f in feats if f["kind"] == "genre"],
        "tag_ids": [f["id"] for f in feats if f["kind"] == "tag"],
        "total_weight": total_weight, "owned": profile["owned_app_ids"],
        "min_reviews": min_reviews, "min_match": MIN_MATCH, "max_price": max_price_usd, "limit": limit,
    })


def similar_to(run, app_id, limit=10, min_reviews=100, max_price_usd=None, on_sale_only=False):
    """Games sharing the most Steam user tags with app_id ("games like X"), best-reviewed first among
    equally similar ones. Each row has shared_tags (how many) and shared (which).

    Needs no Steam account: the tags describe the game, not the user. Delisted games are left out.
    """
    return run("""
        WITH mine AS (SELECT tag_id FROM game_tag WHERE app_id = %(id)s)
        SELECT g.app_id, g.name, g.price_usd, g.discount_pct, g.steam_deck_status,
               r.review_score_pct, r.total_reviews,
               COUNT(*) AS shared_tags,
               (array_agg(t.name ORDER BY t.name))[1:8] AS shared
        FROM game_tag gt
        JOIN mine m   ON m.tag_id = gt.tag_id
        JOIN tag t    ON t.tag_id = gt.tag_id
        JOIN game g   ON g.app_id = gt.app_id
        JOIN review r ON r.app_id = g.app_id
        LEFT JOIN game_refresh f ON f.app_id = g.app_id
        WHERE gt.app_id <> %(id)s
          AND r.total_reviews >= %(min_reviews)s
          AND COALESCE(f.store_status, 1) = 1
          AND (%(max_price)s::numeric IS NULL OR g.price_usd <= %(max_price)s)
          AND (NOT %(on_sale)s OR g.discount_pct > 0)
        GROUP BY g.app_id, g.name, g.price_usd, g.discount_pct, g.steam_deck_status,
                 r.review_score_pct, r.total_reviews
        ORDER BY shared_tags DESC, r.review_score_pct DESC NULLS LAST, r.total_reviews DESC
        LIMIT %(limit)s
    """, {"id": app_id, "min_reviews": min_reviews, "max_price": max_price_usd,
          "on_sale": on_sale_only, "limit": limit})
