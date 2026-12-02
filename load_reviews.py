"""Load written player reviews (excerpts) from the dataset's reviews.csv into player_review.

    python load_reviews.py [path/to/steam_dataset_2025_csv]

Keeps, per game, the English reviews other players voted most helpful: up to 3 positive and
2 negative, each trimmed to about 1,000 characters. That's enough for the agent to answer "what do
players say about X?" without shipping all 1 million reviews (the ready-made database stays small).
Safe to re-run: it replaces what was loaded before. data_import_script.py runs it as its last step.
"""
import os
import re
import sys
from pathlib import Path

import pandas as pd
import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

load_dotenv()
DB_URL = os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/steamintel")
DATA_DIR = Path(sys.argv[1] if len(sys.argv) > 1 else os.getenv("DATA_DIR", "data/steam_dataset_2025_csv"))

KEEP = {True: 3, False: 2}  # per game: positive, negative
MIN_CHARS = 60              # skip "10/10" and "good game": nothing to quote
MAX_CHARS = 1000

# Same table as schema.sql, so databases built before it existed get it too.
TABLE_SQL = """
CREATE TABLE IF NOT EXISTS player_review (
    recommendation_id  TEXT PRIMARY KEY,
    app_id             INTEGER NOT NULL REFERENCES game(app_id) ON DELETE CASCADE,
    voted_up           BOOLEAN NOT NULL,
    review_text        TEXT NOT NULL,
    helpful_votes      INTEGER NOT NULL DEFAULT 0,
    playtime_hours     NUMERIC(8,1),
    posted_on          DATE
);
CREATE INDEX IF NOT EXISTS idx_player_review_game ON player_review (app_id);
"""

_BBCODE = re.compile(r"\[/?[a-z0-9*]+(?:=[^\]]*)?\]", re.IGNORECASE)  # Steam's [h1], [b], [url=...]


def clean(text):
    text = " ".join(_BBCODE.sub(" ", str(text)).split())  # drop markup, collapse whitespace and newlines
    if len(text) <= MAX_CHARS:
        return text
    cut = text[:MAX_CHARS].rsplit(" ", 1)[0]  # end on a whole word
    return cut.rstrip(",;:-") + "…"


def best_reviews(path, game_ids):
    """The most helpful candidates per (game, positive/negative), read in chunks to save memory."""
    cols = ["recommendationid", "appid", "language", "review_text", "voted_up", "votes_up",
            "weighted_vote_score", "author_playtime_at_review", "timestamp_created"]
    kept = []
    for chunk in pd.read_csv(path, usecols=cols, chunksize=200_000):
        chunk = chunk[(chunk["language"] == "english") & chunk["appid"].isin(game_ids)]
        chunk = chunk[chunk["review_text"].fillna("").str.len() >= MIN_CHARS].copy()
        chunk["voted_up"] = chunk["voted_up"].astype(str).str.lower().isin(["true", "t", "1"])
        # most helpful first: Steam's helpfulness score, then raw helpful votes
        chunk = chunk.sort_values(["weighted_vote_score", "votes_up"], ascending=False)
        rank = chunk.groupby(["appid", "voted_up"]).cumcount()
        kept.append(chunk[rank < chunk["voted_up"].map(KEEP)])
    # a game's reviews can span chunks, so pick the overall best once more
    allc = pd.concat(kept).sort_values(["weighted_vote_score", "votes_up"], ascending=False)
    rank = allc.groupby(["appid", "voted_up"]).cumcount()
    return allc[rank < allc["voted_up"].map(KEEP)]


def main():
    path = DATA_DIR / "reviews.csv"
    if not path.exists():
        print(f"Error: {path.resolve()} not found.")
        return 1
    conn = psycopg2.connect(DB_URL)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(TABLE_SQL)
            cur.execute("SELECT app_id FROM game")
            game_ids = {r[0] for r in cur.fetchall()}
        print("Picking the most helpful English reviews per game from reviews.csv...")
        best = best_reviews(path, game_ids)
        rows = [(str(r.recommendationid), int(r.appid), bool(r.voted_up), clean(r.review_text),
                 int(r.votes_up or 0),
                 round(r.author_playtime_at_review / 60, 1) if pd.notna(r.author_playtime_at_review) else None,
                 pd.to_datetime(r.timestamp_created, unit="s").date() if pd.notna(r.timestamp_created) else None)
                for r in best.itertuples()]
        with conn, conn.cursor() as cur:
            cur.execute("TRUNCATE player_review")  # replace, so re-running never duplicates
            psycopg2.extras.execute_values(cur, "INSERT INTO player_review VALUES %s ON CONFLICT DO NOTHING",
                                           rows, page_size=5000)
            cur.execute("SELECT COUNT(*), COUNT(DISTINCT app_id) FROM player_review")
            n, games = cur.fetchone()
        print(f"Loaded {n:,} review excerpts for {games:,} games.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
