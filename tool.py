#Alvin Ng, 10/21/2026
#
# SteamIntel agent: Gemini decides which tool to call, we run it, and send the result back.
#
# Setup:
#   pip install -r requirements.txt
#   .env needs: GEMINI_API_KEY, DATABASE_URL
#   optional:   GEMINI_MODEL, AGENT_DATABASE_URL (read-only account, created by init.py),
#               STEAM_API_KEY + STEAM_ID (library from Steam's servers; without them, the
#               local Steam install's files are used)

import os, json, time, contextvars
import psycopg2, psycopg2.extras, psycopg2.pool
from dotenv import load_dotenv
import steam_api, steam_local, recommender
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
MAX_HISTORY_TURNS = 8  # questions kept per conversation; older ones are dropped before each Gemini call

client = genai.Client()  # reads GEMINI_API_KEY from the environment
# AGENT_DATABASE_URL is the read-only account from init.py: Postgres itself then refuses writes.
# Each connection is also opened read-only, a second layer that works with the normal account too.
# A small pool rather than one connection: the web API (api.py) answers several requests at once,
# and a psycopg2 connection mustn't be used by two threads at the same time.
DB_URL = os.getenv("AGENT_DATABASE_URL") or os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/steamintel")
_pool = psycopg2.pool.ThreadedConnectionPool(1, 8, DB_URL)
_cache = {}  # key -> (expires_at, value); lives in memory, empties when the program exits
# The Steam account of the question being answered. A context variable, not a global, because the web
# API answers several users at once (one thread each) and each must see only their own account.
_NOT_SET = object()  # terminal use: fall back to .env's STEAM_ID
_steam_account = contextvars.ContextVar("steam_account", default=_NOT_SET)

SYSTEM_PROMPT = f"""You are SteamIntel, an assistant that answers questions about the Steam catalog
by querying a PostgreSQL database. Call get_database_schema before writing SQL if you have not yet.
Notes about the data:
- Every row in game is a game (no DLC, demos or software). The catalog was collected in September 2025;
  prices, review totals and steam_deck_status may be newer: game_refresh.refreshed_at says when each
  game was last updated from Steam (no row = still the September 2025 snapshot).
  Games released after September 2025 have been added from Steam too.
- game.price_usd is the current price in dollars, after any discount. 0 means free. NULL means Steam
  isn't selling it (mostly unreleased "coming soon" games), so leave NULL out of price filters and averages.
- Average or typical prices: use price_usd > 0 (paid games only) unless the user asks to include free
  games, and say that free games were left out.
- game_refresh.store_status = 1 means the game is on the Steam store now; any other value means it was
  delisted. For games to buy or play, leave delisted ones out (keep games with no game_refresh row).
- tag holds Steam's user tags (e.g. "Farming Sim", "Cozy", "Roguelike", "Souls-like"), each game's top 20.
  Use tags for questions about themes, styles or "games like X"; genre holds Steam's broad genres.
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
For recommendations from the user's library, use find_reccomendations; to explain why, use
get_user_profile. For "games like X", use find_similar_games.
For what players think of a game ("what do people say about X", "is X worth it", "what do people
complain about"), use get_reviews: summarize the common points in your own words, quote at most a short
phrase or two, give the overall score, say the excerpts are a sample from up to September 2025, and
link all_reviews_url for the latest reviews. Never make up review content.
Answer what Steam's own store search can't: comparisons, rankings, averages, trends and analysis
across the catalog. Don't invent games or numbers: everything you state should come from a tool result.
Formatting the answer (it's shown as Markdown):
- Link every game you name to its store page: [Game Name](https://store.steampowered.com/app/<app_id>).
  Select app_id in your queries so you can.
- If a game's name isn't in English, add an English translation in parentheses right after the link,
  e.g. [<original name>](<store link>) (<English translation>). Skip this for names already in English.
- Don't mention developers or publishers unless the user asks about them.
Write only SELECT queries. Answer concisely and show the numbers you used."""


def _query(sql, params=None, max_rows=MAX_ROWS):
    # every DB tool goes through here so a failed query can't leave the connection stuck
    # in an aborted transaction (which would make every later query fail too)
    conn = _pool.getconn()
    try:
        if not conn.readonly:
            conn.set_session(readonly=True)  # the agent can only read, never modify the DB
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SET statement_timeout = 10000")
            cur.execute(sql, params)
            rows = cur.fetchall() if max_rows is None else cur.fetchmany(max_rows)
            return [dict(r) for r in rows]
    finally:
        conn.rollback()  # end the read-only transaction, and clear it if the query failed
        _pool.putconn(conn)


def _to_json(rows):
    return json.dumps(rows, default=str)  # default=str handles dates and Decimals


# Returning the db schema so the LLM knows valid tables and columns
def get_database_schema() -> str:
    """Return every table in the database with its columns and data types."""
    cached = _cache_get("schema")
    if cached != "MISS":
        return cached

    tables = {}
    for r in _query("""
            SELECT table_name, column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = 'public'
            ORDER BY table_name, ordinal_position
        """, max_rows=None):
        tables.setdefault(r["table_name"], []).append(f"{r['column_name']} {r['data_type']}")
    result = "\n".join(f"{t}({', '.join(cols)})" for t, cols in tables.items())
    store_cache("schema", result, ttl_seconds=24 * 3600)  # schema only changes when the DB is rebuilt
    return result


# Querying parameterized searches in the database through SQL
def execute_sql(sql_query: str) -> str:
    """Run a read-only SQL SELECT query against the Steam database and return up to 50 rows as JSON."""
    key = "sql:" + " ".join(sql_query.split())  # same query with different whitespace hits the same entry
    cached = _cache_get(key)
    if cached != "MISS":
        return cached
    result = _to_json(_query(sql_query))
    store_cache(key, result)
    return result


def _cache_get(key):
    entry = _cache.get(key)
    if entry is None or entry[0] < time.time():
        _cache.pop(key, None)
        return "MISS"
    return entry[1]


# A data structure used to store cached searches, profiles, preferences, etc
def fetch_cache(key: str) -> str:
    """Look up a previously cached result (e.g. 'userlib', 'profile') by key. Returns 'MISS' if not cached."""
    # 'userlib' and 'profile' mean the current user's; other users' entries are never returned
    if key in ("userlib", "profile"):
        key = _user_key(key)
    elif key.startswith("user:") and not key.startswith(_user_key("")):
        return "MISS"
    return _cache_get(key)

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


def _account():
    """The Steam account the current question is about: (steam_id or None, local_files_allowed).

    Web users (api.py) link their own account, so only that ID is used, and the local Steam files are
    never read: they'd be the files of whoever runs the server. In the terminal (python tool.py), the
    STEAM_ID in .env and this PC's Steam files are the user's own.
    """
    linked = _steam_account.get()
    if linked is _NOT_SET:
        return os.getenv("STEAM_ID"), True
    return linked, False


def _user_key(name):
    # per-account cache keys, so one user's library or profile is never served to another
    return f"user:{_account()[0] or 'none'}:{name}"


def _library():
    # {"source", "games": [{appid, name, playtime_hours, recent_hours}]}, most played first; cached.
    # Steam's servers when STEAM_API_KEY + a Steam ID are available (every owned game); otherwise, or if
    # that fails or the profile is private, the local Steam install when allowed (games played on this PC).
    cached = _cache_get(_user_key("userlib"))
    if cached != "MISS":
        return json.loads(cached)

    key = os.getenv("STEAM_API_KEY")
    steam_id, local_allowed = _account()
    games, source = [], None
    if key and steam_id:
        try:
            recent = {g["appid"]: g.get("playtime_2weeks", 0) / 60 for g in steam_api.get_recently_played(key, steam_id)}
            games = [{"appid": g["appid"], "name": g.get("name"), "playtime_hours": round(g["playtime_forever"] / 60, 1),
                      "recent_hours": round(recent.get(g["appid"], 0), 1)}
                     for g in steam_api.get_owned_games(key, steam_id)]
            source = "steam_web_api"
        except Exception as e:
            print(f"  [library] Steam Web API failed ({e})")
    if not games and local_allowed:
        games = [{"appid": g["appid"], "name": g["name"], "playtime_hours": round(g["playtime_minutes"] / 60, 1),
                  "recent_hours": round(g["playtime_2weeks_minutes"] / 60, 1)}
                 for g in steam_local.read_library(steam_id)]
        source = "local_steam_files" if games else None
        # the local files only name installed games; fill in the rest from the database
        missing = [g["appid"] for g in games if not g["name"]]
        if missing:
            names = {r["app_id"]: r["name"] for r in _query(
                "SELECT app_id, name FROM game WHERE app_id = ANY(%s)", (missing,), max_rows=None)}
            for g in games:
                g["name"] = g["name"] or names.get(g["appid"])

    library = {"source": source, "games": sorted(games, key=lambda g: g["playtime_hours"], reverse=True)}
    store_cache(_user_key("userlib"), json.dumps(library))
    return library


_NO_LIBRARY = ("No Steam library: the user hasn't linked a Steam account, or their game list is private. "
               "Recommend from what they tell you instead (e.g. with find_similar_games), and mention that "
               "linking their Steam account lets you tailor picks to what they play.")


# Valve's cloud servers or your local computer files to determine what's in your
    # steam library and information about your recently played games, etc.
def get_userLib() -> str:
    """Get the user's Steam games with total and last-2-weeks playtime, most played first, and where the
    list came from: 'steam_web_api' (every owned game) or 'local_steam_files' (games played on this PC)."""
    library = _library()
    if not library["games"]:
        return _NO_LIBRARY
    return json.dumps(library)


def _profile():
    # the full profile (with owned app IDs) for recommender.recommend; built once, then cached
    cached = _cache_get(_user_key("profile"))
    if cached != "MISS":
        return json.loads(cached)

    library = _library()["games"]
    if not library:
        return None
    recent = {g["appid"]: g["recent_hours"] for g in library}

    profile = recommender.build_profile(lambda sql, params: _query(sql, params, max_rows=None), library, recent)
    if profile is not None:
        store_cache(_user_key("profile"), json.dumps(profile))  # same 1-hour lifetime as the cached library
    return profile


# The user's taste profile: the "probable preference vector" from the proposal, cached for quick lookups
def get_user_profile() -> str:
    """Get the user's taste profile: the genres/tags they play most (weighted 0-1), which of their games
    it is based on, and the price they usually play at. Use it to explain recommendations."""
    profile = _profile()
    if profile is None:
        return _NO_LIBRARY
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
        return _NO_LIBRARY

    key = _user_key(f"recs:{limit}:{max_price_usd}:{min_reviews}")
    cached = _cache_get(key)
    if cached != "MISS":
        return cached
    result = _to_json(recommender.recommend(
        _query, profile, limit=min(int(limit), MAX_ROWS),
        max_price_usd=None if max_price_usd is None else float(max_price_usd), min_reviews=int(min_reviews)))
    store_cache(key, result)
    return result


def find_similar_games(game_name: str, limit: int = 10, max_price_usd: Optional[float] = None,
                       min_reviews: int = 100, on_sale_only: bool = False) -> str:
    """Find games similar to a named game by the Steam user tags they share ("games like Stardew Valley"),
    best-reviewed first among equally similar ones. Works without a linked Steam account.
    If the game isn't on Steam (e.g. Minecraft), this says so: then pick tags that describe it
    (e.g. Sandbox, Survival, Crafting, Open World) and search the tag table with execute_sql.

    Args:
        game_name: the game to match, e.g. "Stardew Valley".
        limit: how many games to return (max 50).
        max_price_usd: only games at or below this price; leave out for no price limit.
        min_reviews: skip games with fewer reviews than this.
        on_sale_only: only games discounted right now.
    """
    found = _find_game(game_name)
    if not found:
        return f"'{game_name}' isn't in the Steam catalog (it may not be sold on Steam)."
    rows = recommender.similar_to(_query, found["app_id"], limit=min(int(limit), MAX_ROWS),
                                  min_reviews=int(min_reviews), on_sale_only=bool(on_sale_only),
                                  max_price_usd=None if max_price_usd is None else float(max_price_usd))
    return _to_json({"matched_game": found, "similar": rows})


def _find_game(game_name):
    # the best-known game with that name: exact match first, then the most-reviewed partial match
    found = _query("""
        SELECT g.app_id, g.name FROM game g LEFT JOIN review r ON r.app_id = g.app_id
        WHERE g.name ILIKE %(like)s
        ORDER BY lower(g.name) = lower(%(name)s) DESC, r.total_reviews DESC NULLS LAST LIMIT 1
    """, {"name": game_name.strip(), "like": f"%{game_name.strip()}%"})
    return found[0] if found else None


def get_reviews(game_name: str, sentiment: str = "both", limit: int = 5) -> str:
    """Get written player reviews of a game, to answer "what do players say / like / complain about?".
    Returns the game's overall score and review count from Steam, plus excerpts: the English reviews
    other players voted most helpful (up to 3 positive and 2 negative per game), each with whether it
    recommends the game, helpful votes, the reviewer's playtime and the date.
    The excerpts are a sample collected up to September 2025, not every review and not the newest.

    Args:
        game_name: the game, e.g. "Stardew Valley".
        sentiment: "positive", "negative" or "both".
        limit: how many excerpts to return (max 5).
    """
    found = _find_game(game_name)
    if not found:
        return f"'{game_name}' isn't in the Steam catalog (it may not be sold on Steam)."
    app_id = found["app_id"]
    want = {"positive": [True], "negative": [False]}.get(str(sentiment).lower(), [True, False])
    summary = _query("SELECT review_score_pct, total_reviews FROM review WHERE app_id = %s", (app_id,))
    excerpts = _query("""
        SELECT voted_up AS recommends, helpful_votes, playtime_hours, posted_on, review_text
        FROM player_review WHERE app_id = %s AND voted_up = ANY(%s)
        ORDER BY voted_up DESC, helpful_votes DESC LIMIT %s
    """, (app_id, want, max(1, min(int(limit), 5))))
    return _to_json({
        "game": found,
        "overall": summary[0] if summary else None,
        "excerpts": excerpts,
        "note": ("No written reviews stored for this game." if not excerpts else
                 "Sample of the most helpful English reviews, collected up to September 2025."),
        "all_reviews_url": f"https://store.steampowered.com/app/{app_id}/#app_reviews_hash",
    })


TOOLS = [get_database_schema, execute_sql, fetch_cache, get_metadata, get_userLib, get_user_profile,
         find_reccomendations, find_similar_games, get_reviews]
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


def _trim_history(history):
    # Every Gemini call re-sends the whole conversation, so long chats get slow and hit free-tier
    # limits. Keep the last MAX_HISTORY_TURNS questions, cutting only at the start of a question
    # (a user text message), never between a tool call and its result.
    starts = [i for i, c in enumerate(history)
              if c.role == "user" and any(p.text for p in (c.parts or []))]
    if len(starts) > MAX_HISTORY_TURNS:
        del history[:starts[-MAX_HISTORY_TURNS]]


_RECOMMEND_MODE = """
This conversation is for game recommendations. Use both what the user tells you (games they like,
budget, mood, platform) and, if they've linked Steam, their library: get_user_profile shows their taste,
find_reccomendations ranks unowned games against it, find_similar_games handles "games like X".
Don't recommend games they already own. Give a one-line reason for each pick."""


def _system_prompt(mode, steam_id):
    if _steam_account.get() is _NOT_SET:  # terminal use: the .env account, as before
        account = ""
    elif steam_id:
        account = "\nThe user has linked their Steam account, so their library and taste profile are available."
    else:
        account = ("\nThe user hasn't linked a Steam account: don't call get_userLib, get_user_profile or "
                   "find_reccomendations. For personal picks, work from what they tell you, and suggest "
                   "linking their Steam account if they want picks based on what they play.")
    return SYSTEM_PROMPT + account + (_RECOMMEND_MODE if mode == "recommend" else "")


def run_agent(user_input, history, trace=None, steam_id=_NOT_SET, mode="chat"):
    # the inference call lives here, not as a tool: Gemini picks tools, we run them and send results back.
    # trace: optional list that gets {"tool", "args", "ok"} for each tool call (the web API returns it)
    # steam_id: the web user's linked Steam ID, or None if they haven't linked one (api.py always
    #   passes it); left out in the terminal, where .env's STEAM_ID is the user's own.
    # mode: "chat" (questions about Steam) or "recommend" (the "Give me recommendations" chat)
    token = _steam_account.set(steam_id)  # what get_userLib and friends see during this question
    try:
        return _run(user_input, history, trace, _system_prompt(mode, steam_id))
    finally:
        _steam_account.reset(token)


def _run(user_input, history, trace, system_prompt):
    history.append(types.Content(role="user", parts=[types.Part(text=user_input)]))
    _trim_history(history)
    config = types.GenerateContentConfig(
        system_instruction=system_prompt,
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
            ok = True
            try:
                output = TOOL_FUNCTIONS[call.name](**(call.args or {}))
            except Exception as e:
                ok = False
                output = f"ERROR: {e}"  # let the model see the error and retry (e.g. fix bad SQL)
            if trace is not None:
                trace.append({"tool": call.name, "args": dict(call.args or {}), "ok": ok})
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
