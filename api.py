"""SteamIntel web API: what the frontend calls. Wraps tool.py (the Gemini agent and its tools).

    uvicorn api:app --reload --port 8000

Then open http://localhost:8000/docs for every endpoint, its parameters and a "Try it out" button.
The Gemini and Steam keys stay here on the server (.env); the frontend never sees them.
The app is built around the chat: everything the user asks goes through /api/chat.
"""
import os
import random
import threading
import time
import uuid
from datetime import date
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

import steam_api
import tool

app = FastAPI(title="SteamIntel API", version="2.0",
              description="Ask questions about the Steam catalog in plain English; the AI writes and runs the SQL.")
app.add_middleware(
    CORSMiddleware,  # lets the frontend's dev server (another port) call this API from the browser
    allow_origins=os.getenv("FRONTEND_ORIGINS", "http://localhost:5173,http://localhost:3000").split(","),
    allow_methods=["*"], allow_headers=["*"],
)

SESSION_IDLE_SECONDS = 3600  # chats untouched for an hour are forgotten
_sessions = {}  # session_id -> {"history", "mode", "touched", "lock"}
_sessions_lock = threading.Lock()


def _rows(sql, params=None, limit=tool.MAX_ROWS):
    return tool._query(sql, params, max_rows=limit)


def _checked_steam_id(steam_id):
    if steam_id is not None and not steam_api.STEAM_ID64.fullmatch(steam_id):
        raise HTTPException(400, "steam_id must be a 17-digit SteamID64 (from /api/steam/connect).")
    return steam_id


# ---------------------------------------------------------------- chat

class ContextTurn(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(..., min_length=1, max_length=4000)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000, examples=["What are the top 5 rated RPGs under $20?"])
    session_id: Optional[str] = Field(None, description="Leave out to start a new chat; send back the returned "
                                                        "session_id to continue it.")
    mode: Literal["chat", "recommend"] = Field("chat", description='"recommend" for the "Give me recommendations" '
                                                                   "chat. Fixed when the chat starts.")
    steam_id: Optional[str] = Field(None, description="The linked account's SteamID64, if the user linked one. "
                                                      "Without it, nothing from any Steam library is used.")
    context: Optional[list[ContextTurn]] = Field(None, max_length=16, description=(
        'Only for a new chat: earlier turns from a saved chat ("Continue in a new chat"), oldest first. '
        "The AI gets them as background. Ignored when session_id continues an existing chat."))


def _carried_history(turns):
    # earlier turns go in as one plain-text message (plus a short reply so the roles keep alternating);
    # replaying them as real turns would need the old tool calls, which the server no longer has
    transcript = "\n\n".join(("User: " if t.role == "user" else "SteamIntel: ") + t.text for t in turns)
    return [tool.types.Content(role="user", parts=[tool.types.Part(
                text="This chat continues an earlier conversation. Use it as context for my next questions:\n\n"
                     + transcript)]),
            tool.types.Content(role="model", parts=[tool.types.Part(
                text="Got it. I'll use that conversation as context.")])]


@app.post("/api/chat", tags=["chat"])
def chat(req: ChatRequest):
    """Ask SteamIntel anything about Steam games. Gemini writes and runs SQL against the database and answers.

    Returns the answer (Markdown), the session_id and mode of the chat, and which tools ran (incl. the SQL).
    Takes 2-15 seconds; show a loading state.
    """
    steam_id = _checked_steam_id(req.steam_id)
    now = time.time()
    with _sessions_lock:
        for sid in [s for s, v in _sessions.items() if now - v["touched"] > SESSION_IDLE_SECONDS]:
            del _sessions[sid]
        is_new = req.session_id not in _sessions
        session_id = str(uuid.uuid4()) if is_new else req.session_id
        session = _sessions.setdefault(session_id, {
            "history": _carried_history(req.context) if is_new and req.context else [],
            "mode": req.mode, "touched": now, "lock": threading.Lock()})
        session["touched"] = now
    trace = []
    with session["lock"]:  # one question at a time per chat
        try:
            reply = tool.run_agent(req.message, session["history"], trace=trace,
                                   steam_id=steam_id, mode=session["mode"])
        except Exception as e:
            raise HTTPException(502, f"The AI model failed to answer: {e}")
    return {"session_id": session_id, "mode": session["mode"], "reply": reply, "tool_calls": trace}


@app.delete("/api/chat/{session_id}", tags=["chat"])
def end_chat(session_id: str):
    """Forget a chat (a "New chat" button)."""
    with _sessions_lock:
        _sessions.pop(session_id, None)
    return {"ok": True}


# ---------------------------------------------------------------- suggested prompts

def _suggestion_data():
    # real names to fill the prompts with, so they show off this catalog (cached for an hour)
    cached = tool._cache_get("suggestion_data")
    if cached != "MISS":
        return cached
    tags = [r["name"] for r in _rows("""
        SELECT t.name FROM tag t JOIN game_tag gt ON gt.tag_id = t.tag_id
        JOIN review r ON r.app_id = gt.app_id AND r.total_reviews >= 1000
        -- leave out tags too generic to be interesting, and content warnings (they're tags on Steam too)
        WHERE t.name NOT IN ('Singleplayer', 'Multiplayer', 'Indie', 'Action', 'Adventure', 'Casual', '2D', '3D', 'Free to Play',
                             'Sexual Content', 'Nudity', 'NSFW', 'Hentai', 'Mature', 'Gore', 'Violent', 'Blood')
        GROUP BY t.name ORDER BY COUNT(*) DESC LIMIT 40""", limit=None)]
    on_sale = [r["name"] for r in _rows("""
        SELECT g.name FROM game g JOIN review r ON r.app_id = g.app_id
        WHERE g.discount_pct >= 30 AND r.total_reviews >= 20000 AND r.review_score_pct >= 85
        ORDER BY r.total_reviews DESC LIMIT 20""", limit=None)]
    loved = [r["name"] for r in _rows("""
        SELECT g.name FROM game g JOIN review r ON r.app_id = g.app_id
        WHERE r.total_reviews >= 50000 AND r.review_score_pct >= 90
        ORDER BY r.total_reviews DESC LIMIT 30""", limit=None)]
    data = {"tags": tags, "on_sale": on_sale, "loved": loved}
    tool._cache["suggestion_data"] = (time.time() + 3600, data)
    return data


@app.get("/api/suggestions", tags=["chat"])
def suggestions(mode: Literal["chat", "recommend"] = "chat",
                linked: bool = Query(False, description="Has the user linked a Steam account?"),
                count: int = Query(4, ge=1, le=12)):
    """Example prompts for the start of a chat, like the suggestions under a new Claude chat.
    Freshly picked each call, using real tags and games from the database. Clicking one should send it.
    In recommend mode with a linked account, the first one is always the library-based "what next" prompt."""
    d = _suggestion_data()
    pick = lambda xs, k=1: random.sample(xs, k) if len(xs) >= k else (xs * k)[:k]
    t1, t2, t3 = pick(d["tags"], 3)
    year = date.today().year - 1  # last full year
    first = []
    if mode == "recommend":
        pool = [f"Recommend games like {pick(d['loved'])[0]}",
                f"I love {t1} games. What should I try under $20?",
                f"Suggest a highly rated {t2} game that's on sale right now",
                "Recommend a co-op game for 4 friends with great reviews",
                "Games like Minecraft that are on Steam",
                f"A relaxing {t3} game I can play in short sessions",
                "A great story-driven game under $15",
                f"Hidden gem {t1} games with fewer than 5,000 reviews",
                "A short game I can finish in a weekend",
                "Free-to-play games that are actually good",
                "A Steam Deck Verified game for a long flight"]
        if linked:
            first = ["What should I play next, based on my Steam library?"]
            pool += ["Find something on sale that fits what I usually play",
                     "Which genres do I play most, and what am I missing out on?"]
    else:
        pool = [f"What's the average price of {t1} games compared to {t2} games?",
                f"Which {t1} games released in {year} have the best reviews?",
                "Which developers have released the most games rated over 90%?",
                "What are the best-rated Steam Deck Verified games under $10?",
                f"How many new {t2} games came out each year since 2020?",
                f"Is {pick(d['on_sale'])[0]} a good deal right now compared to similar games?",
                "Which tags have the highest average review scores?",
                "What are the top 5 highest-rated RPGs under $20 from last year?",
                f"What are the most-reviewed {t3} games on Steam?",
                f"Which {t2} games are discounted right now and still rated over 90%?",
                "Which publishers have the highest average review scores?",
                "How has the average price of new games changed since 2015?",
                f"What's the best free-to-play {t1} game?",
                "Which games have the most reviews on Steam?"]
    picked = first + random.sample(pool, max(0, min(count - len(first), len(pool))))
    return {"mode": mode, "suggestions": picked[:count]}


# ---------------------------------------------------------------- Steam account

class ConnectRequest(BaseModel):
    profile: str = Field(..., max_length=300, examples=["https://steamcommunity.com/profiles/76561199133081910/",
                                                        "76561199133081910"])


def _account_info(steam_id):
    key = os.getenv("STEAM_API_KEY")
    if not key:
        raise HTTPException(503, "The server has no Steam API key (STEAM_API_KEY in .env), so accounts can't be linked.")
    player = steam_api.get_player_summary(key, steam_id)
    if player is None:
        raise HTTPException(404, "No Steam account with that ID.")
    games = steam_api.get_owned_games(key, steam_id)
    public = player.get("communityvisibilitystate") == 3
    return {
        "steam_id": steam_id,
        "persona_name": player.get("personaname"),
        "avatar_url": player.get("avatarfull"),
        "profile_url": player.get("profileurl"),
        "profile_public": public,
        "games_visible": bool(games),
        "game_count": len(games),
        "message": None if games else
        "Linked, but your game list is private, so recommendations can't use it yet. In Steam: Profile > "
        "Edit Profile > Privacy Settings > set 'Game details' to Public.",
    }


@app.post("/api/steam/connect", tags=["steam account"])
def connect_steam(req: ConnectRequest):
    """Link a Steam account from whatever the user pasted: their profile link
    (steamcommunity.com/profiles/<id>/ or a custom steamcommunity.com/id/<name>/) or the 17-digit ID.

    Returns the account (name, avatar, whether its game list is visible). The frontend stores steam_id
    (e.g. in localStorage) and sends it with every /api/chat request. Nothing is stored on the server.
    """
    try:
        steam_id = steam_api.parse_steam_profile(req.profile, os.getenv("STEAM_API_KEY"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _account_info(steam_id)


@app.get("/api/steam/account/{steam_id}", tags=["steam account"])
def steam_account(steam_id: str):
    """Re-check a stored link when the app opens (name and avatar may have changed, or the game list
    may have become private). Unlinking is purely on the frontend: forget the steam_id."""
    return _account_info(_checked_steam_id(steam_id))


# ---------------------------------------------------------------- status

@app.get("/api/health", tags=["system"])
def health():
    """Is the API up and can it reach the database? Call it when the app opens."""
    try:
        games = _rows("SELECT COUNT(*) AS n FROM game")[0]["n"]
        return {"ok": True, "database": "connected", "games": games, "model": tool.MODEL}
    except Exception as e:
        raise HTTPException(503, f"Database unreachable: {e}")


@app.get("/api/stats", tags=["system"])
def stats():
    """Catalog size and data freshness, e.g. for a line under the welcome message."""
    return _rows("""
        SELECT (SELECT COUNT(*) FROM game) AS games,
               (SELECT COUNT(*) FROM tag) AS tags,
               (SELECT MAX(refreshed_at) FROM game_refresh) AS last_refreshed
    """)[0]


# ---------------------------------------------------------------- the app itself

# Serve the built frontend (frontend/dist, made by `npm run build`) from this same server, so the whole app
# is one address (http://localhost:8000) and running it needs no Node. Mounted last, so /api/* and /docs win.
_DIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frontend", "dist")
if os.path.isfile(os.path.join(_DIST, "index.html")):
    from fastapi.staticfiles import StaticFiles
    app.mount("/", StaticFiles(directory=_DIST, html=True), name="app")
