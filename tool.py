#Alvin Ng, 10/21/2026
#
# SteamIntel agent: Gemini decides which tool to call, we run it, and send the result back.
#
# Setup:
#   pip install -r requirements.txt
#   .env needs: GEMINI_API_KEY, DATABASE_URL, STEAM_API_KEY, STEAM_ID
#   optional:   GEMINI_MODEL

import os, json, time
import psycopg2, psycopg2.extras
from dotenv import load_dotenv
import steam_api, recommender
from typing import Optional
from google import genai
from google.genai import types

load_dotenv()

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")  # 2.5-flash is closed to new accounts; check AI Studio for current models
MAX_ROWS = 50          # cap on rows sent back to the LLM per query
MAX_TOOL_CALLS = 10    # stop runaway loops
# Steam rounds scores to whole percents, so tiny games easily hit exactly 100%; without a floor,
# "top rated" lists fill up with games that have a few dozen reviews
MIN_REVIEWS_FOR_RANKING = 500

client = genai.Client()  # reads GEMINI_API_KEY from the environment
db = psycopg2.connect(os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/steamintel"))
db.set_session(readonly=True)  # the agent can only read, never modify the DB
_cache = {}  # key -> (expires_at, value); lives in memory, empties when the program exits

SYSTEM_PROMPT = f"""You are SteamIntel, an assistant that answers questions about the Steam catalog
by querying a PostgreSQL database. Call get_database_schema before writing SQL if you have not yet.
Notes about the data:
- Every row in game is a game (no DLC, demos or software). The catalog was collected in September 2025;
  prices, review totals and steam_deck_status may be newer: game_refresh.refreshed_at says when each
  game was last updated from Steam (no row = still the September 2025 snapshot).
- game.price_usd is the current price in dollars, after any discount. 0 means free. NULL means Steam
  isn't selling it (mostly unreleased "coming soon" games), so leave NULL out of price filters and averages.
- review has one row per game: review_score_pct (0-100, % positive; NULL when it has no reviews)
  and total_reviews (Steam's real total).
- Ranking by rating ("top rated", "best", "highest-rated", "most loved", ...): unless the user names
  their own minimum, add total_reviews >= {MIN_REVIEWS_FOR_RANKING}, ORDER BY review_score_pct DESC,
  total_reviews DESC (scores are whole percents, so ties are common), and tell the user the
  {MIN_REVIEWS_FOR_RANKING}-review minimum was applied. If that leaves too few results (e.g. a narrow genre or
  year), retry with a lower minimum and say which one you used.
- Developers, publishers, genres and tags are many-to-many with game through
  game_developer, game_publisher, game_genre and game_tag (join on app_id, then the *_id column).
  Each of those tables stores its label in a column called name.
For recommendations, use find_reccomendations; to explain why, use get_user_profile.
Write only SELECT queries. Answer concisely and show the numbers you used."""


def _query(sql, params=None, max_rows=MAX_ROWS):
    # every DB tool goes through here so a failed query can't leave the connection stuck
    # in an aborted transaction (which would make every later query fail too)
    try:
        with db.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SET statement_timeout = 10000")
            cur.execute(sql, params)
            rows = cur.fetchall() if max_rows is None else cur.fetchmany(max_rows)
            return [dict(r) for r in rows]
    finally:
        db.rollback()  # end the read-only transaction, and clear it if the query failed


def _to_json(rows):
    return json.dumps(rows, default=str)  # default=str handles dates and Decimals


# Returning the db schema so the LLM knows valid tables and columns
def get_database_schema() -> str:
    """Return every table in the database with its columns and data types."""
    cached = fetch_cache("schema")
    if cached != "MISS":
        return cached

    with db.cursor() as cur:
        cur.execute("""
            SELECT table_name, column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = 'public'
            ORDER BY table_name, ordinal_position
        """)
        tables = {}
        for table, column, dtype in cur.fetchall():
            tables.setdefault(table, []).append(f"{column} {dtype}")
    db.rollback()
    result = "\n".join(f"{t}({', '.join(cols)})" for t, cols in tables.items())
    store_cache("schema", result, ttl_seconds=24 * 3600)  # schema only changes when the DB is rebuilt
    return result


# Querying parameterized searches in the database through SQL
def execute_sql(sql_query: str) -> str:
    """Run a read-only SQL SELECT query against the Steam database and return up to 50 rows as JSON."""
    key = "sql:" + " ".join(sql_query.split())  # same query with different whitespace hits the same entry
    cached = fetch_cache(key)
    if cached != "MISS":
        return cached
    result = _to_json(_query(sql_query))
    store_cache(key, result)
    return result


# A data structure used to store cached searches, profiles, preferences, etc
def fetch_cache(key: str) -> str:
    """Look up a previously cached result (e.g. 'userlib', 'profile') by key. Returns 'MISS' if not cached."""
    entry = _cache.get(key)
    if entry is None or entry[0] < time.time():
        _cache.pop(key, None)
        return "MISS"
    return entry[1]

def store_cache(key, value, ttl_seconds=3600):
    # not exposed to the LLM; tools call this to cache their own results
    _cache[key] = (time.time() + ttl_seconds, value)

# pulling metadata about games from the database through SQL
def get_metadata(game_ID: int) -> str:
    """Get name, price, discount, release date, Steam Deck status, genres, tags, developers, publishers and review score for one Steam app ID."""
    return _to_json(_query("""
            SELECT g.app_id, g.name, g.release_date, g.price_usd, g.discount_pct, g.steam_deck_status,
                   r.review_score_pct, r.total_reviews,
                   (SELECT array_agg(ge.name) FROM game_genre gg
                      JOIN genre ge ON ge.genre_id = gg.genre_id WHERE gg.app_id = g.app_id) AS genres,
                   (SELECT array_agg(t.name) FROM game_tag gt
                      JOIN tag t ON t.tag_id = gt.tag_id WHERE gt.app_id = g.app_id) AS tags,
                   (SELECT array_agg(d.name) FROM game_developer gd
                      JOIN developer d ON d.developer_id = gd.developer_id WHERE gd.app_id = g.app_id) AS developers,
                   (SELECT array_agg(p.name) FROM game_publisher gp
                      JOIN publisher p ON p.publisher_id = gp.publisher_id WHERE gp.app_id = g.app_id) AS publishers
            FROM game g
            LEFT JOIN review r ON r.app_id = g.app_id
            WHERE g.app_id = %s
        """, (int(game_ID),)))  # Gemini sometimes sends numbers as floats (570.0)


# Valve's cloud servers or your local computer files to determine what's in your
    # steam library and information about your recently played games, etc.
def get_userLib() -> str:
    """Get the user's owned Steam games with total playtime, sorted by most played."""
    cached = fetch_cache("userlib")
    if cached != "MISS":
        return cached

    games = steam_api.get_owned_games(os.getenv("STEAM_API_KEY"), os.getenv("STEAM_ID"))
    games = sorted(
        ({"appid": g["appid"], "name": g.get("name"), "playtime_hours": round(g["playtime_forever"] / 60, 1)}
         for g in games),
        key=lambda g: g["playtime_hours"], reverse=True,
    )
    result = json.dumps(games)
    store_cache("userlib", result)
    return result


def _profile():
    # the full profile (with owned app IDs) for recommender.recommend; built once, then cached
    cached = fetch_cache("profile")
    if cached != "MISS":
        return json.loads(cached)

    library = json.loads(get_userLib())
    if not library:
        return None
    try:
        recent = {g["appid"]: g.get("playtime_2weeks", 0) / 60
                  for g in steam_api.get_recently_played(os.getenv("STEAM_API_KEY"), os.getenv("STEAM_ID"))}
    except Exception:
        recent = {}  # recent playtime is a bonus; the profile still works from total playtime

    profile = recommender.build_profile(lambda sql, params: _query(sql, params, max_rows=None), library, recent)
    if profile is not None:
        store_cache("profile", json.dumps(profile))  # same 1-hour lifetime as the cached library
    return profile


# The user's taste profile: the "probable preference vector" from the proposal, cached for quick lookups
def get_user_profile() -> str:
    """Get the user's taste profile: the genres/tags they play most (weighted 0-1), which of their games
    it is based on, and the price they usually play at. Use it to explain recommendations."""
    profile = _profile()
    if profile is None:
        return "No profile: the user's library is empty, private, or none of their games are in the database."
    return json.dumps({k: v for k, v in profile.items() if k != "owned_app_ids"})


#  Calculate matching metadata from probable user recommendations to build a profile of recommended games
def find_reccomendations(limit: int = 10, max_price_usd: Optional[float] = None, min_reviews: int = 100) -> str:
    """Recommend games the user doesn't own, ranked by how well their genres/tags match the user's
    taste profile, weighted by review score and review count. Each result says which genres/tags matched.

    Args:
        limit: how many games to return (max 50).
        max_price_usd: only games at or below this price; leave out for no price limit.
        min_reviews: skip games with fewer reviews than this.
    """
    profile = _profile()
    if profile is None:
        return "No recommendations: the user's library is empty, private, or none of their games are in the database."

    key = f"recs:{limit}:{max_price_usd}:{min_reviews}"
    cached = fetch_cache(key)
    if cached != "MISS":
        return cached
    result = _to_json(recommender.recommend(
        _query, profile, limit=min(int(limit), MAX_ROWS),
        max_price_usd=None if max_price_usd is None else float(max_price_usd), min_reviews=int(min_reviews)))
    store_cache(key, result)
    return result


TOOLS = [get_database_schema, execute_sql, fetch_cache, get_metadata, get_userLib, get_user_profile,
         find_reccomendations]
TOOL_FUNCTIONS = {f.__name__: f for f in TOOLS}


def _generate(history, config, attempts=4):
    # Gemini answers 503 ("high demand") or 429 (free-tier rate limit) at busy times; those usually
    # pass within seconds, so wait 5s, 10s, 20s before giving up instead of failing the question
    for attempt in range(attempts):
        try:
            return client.models.generate_content(model=MODEL, contents=history, config=config)
        except genai.errors.APIError as e:
            if e.code not in (429, 500, 503) or attempt == attempts - 1:
                raise
            print(f"  [gemini busy ({e.code}), retrying in {5 * 2 ** attempt}s]")
            time.sleep(5 * 2 ** attempt)


def run_agent(user_input, history):
    # the inference call lives here, not as a tool: Gemini picks tools, we run them and send results back
    history.append(types.Content(role="user", parts=[types.Part(text=user_input)]))
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        tools=TOOLS,  # the SDK builds tool declarations from the type hints and docstrings
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )

    for _ in range(MAX_TOOL_CALLS):
        response = _generate(history, config)
        if not response.candidates or response.candidates[0].content is None:
            return "Gemini returned no answer (possibly blocked by a safety filter). Try rephrasing."
        history.append(response.candidates[0].content)
        if not response.function_calls:
            return response.text

        results = []
        for call in response.function_calls:
            print(f"  [tool] {call.name}({dict(call.args or {})})")
            try:
                output = TOOL_FUNCTIONS[call.name](**(call.args or {}))
            except Exception as e:
                output = f"ERROR: {e}"  # let the model see the error and retry (e.g. fix bad SQL)
            results.append(types.Part.from_function_response(name=call.name, response={"result": output}))
        history.append(types.Content(role="user", parts=results))

    return "Stopped: too many tool calls without an answer."


def main():
    history = []
    print("SteamIntel - ask about Steam games (type 'quit' to exit)")
    while True:
        user_input = input("\n> ").strip()
        if user_input.lower() in ("quit", "exit"):
            break
        if user_input:
            print(run_agent(user_input, history))


if __name__ == "__main__":
    main()
