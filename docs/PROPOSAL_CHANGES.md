# What changed since the proposal

Our Phase 1 proposal described what we planned to build. SteamIntel is now finished, and building it
taught us a few things, so some parts work differently. The ER diagram can't be changed anymore, so
this page explains the differences in plain terms. Each one says what we planned, what we built, and
why.

---

## The data

### We added live data from Steam
**Planned:** load the Steam dataset once and use it as-is.
**Built:** we load the dataset, then a program called the *updater* fetches fresh information from
Steam every night.
**Why:** the dataset is a snapshot from September 2025, and it had gaps:
- About 1 in 4 games had no price in US dollars.
- Review counts stopped at 100 per game, so "top rated" lists were full of ties at 100%.
- No game had a Steam Deck rating.
- Nothing released after September 2025 was in it.

The updater fixes all four. It also added about 65,000 games the dataset was missing.

### Tags are Steam's real user tags
**Planned:** tags were listed as one of our data objects, but they weren't drawn in the ER diagram.
**Built:** a `tag` table and a `game_tag` table that links games to tags, set up the same way as
genres. Each game has its top 20 tags, the ones Steam players voted for, like "Farming Sim", "Cozy"
or "Souls-like".
**Why:** "Find games similar to Stardew Valley" (example request #4) needs tags. The dataset didn't
include them, so we get them from Steam.

### The main table is called `game`
**Planned:** the ER diagram called it "Applications".
**Built:** it's called `game`, as in the rest of the proposal.
**Why:** the dataset's "applications" include DLC, demos and software. We only keep games.

### Written player reviews, not just scores
**Planned:** reviews were only a score and a count.
**Built:** we kept those, and added a `player_review` table with a few written reviews per game: up
to 3 positive and 2 negative English reviews that other players voted most helpful. About 147,000 of
them cover 59,000 games.
**Why:** users ask "what do players say about this game?", and a score can't answer that. The text
comes from the dataset's review sample (up to September 2025), because Steam doesn't let programs
download review text anymore. The AI says so when it quotes them, and links the game's live reviews.

### One extra table for bookkeeping
**Built:** a table called `game_refresh` records when each game was last updated from Steam, and
whether it's still for sale.
**Why:** so the updater knows what's out of date. It isn't part of the data model.

---

## The AI agent

### The AI is Google Gemini
**Planned:** Claude or Hugging Face.
**Built:** Google Gemini (`gemini-3.5-flash-lite`).
**Why:** it has a free tier for students. The model we tried first, `gemini-2.5-flash`, no longer
accepts new accounts.

### All six planned tools, plus three more
**Planned:** `get_database_schema`, `execute_sql`, `fetch_cache`, `get_metadata`, `get_userLib` and
`find_reccomendations`.
**Built:** all six, with the same names, and:
- `get_user_profile`: your taste profile (below), so the AI can explain its picks.
- `find_similar_games`: games that share the most Steam tags with one you name, best reviewed first.
  It answers "games like Stardew Valley" without a Steam account.
- `get_reviews`: the written player reviews for a game.

### The cache is built into the program instead of Redis
**Planned:** store cached results in Redis, a separate database program.
**Built:** the cache is kept in the program's own memory.
**Why:** the app runs on your own computer for one person at a time, so a separate program added
setup work without any benefit. The cache works the same way from the outside, so Redis could be
swapped in later.

### Recommendations use a "taste profile" instead of vectors
**Planned:** cache "probable preference vectors."
**Built:** a *taste profile*: the genres and tags you play most, weighted by your playtime, saved
for an hour.
**Why:**
- The vectors would have needed a 4.9 GB download and a database extension.
- A profile can explain itself ("recommended because you play Cozy and Farming Sim games"), and
  vectors can't.

### Your game library comes from Steam's website or from your PC
**Planned:** read the library "from Valve's servers or your local computer files."
**Built:** both. In the app, you link your Steam account and it asks Steam for every game you own.
The terminal version (`python tool.py`) can also read the Steam app's files on your computer.
**Note:** the files on your computer only list games you've played on that PC. The app never reads
them, because they belong to whoever runs it, who may not be the person chatting.

### Answers link every game
**Built:** every game in an answer links to its Steam store page. Games with non-English names get
an English translation in parentheses. Developers and publishers are only named when you ask.
**Why:** so you can go straight from an answer to the game, and answers stay short.

---

## The app

### A local app in its own window, instead of a Steam extension
**Planned:** "a desktop extension or application that co-runs with Steam," with a TypeScript
frontend.
**Built:** a TypeScript app that runs on your own computer. One command (`python start.py`) starts
the database and the AI, and opens SteamIntel in its own window, without browser tabs or an address
bar. It can be installed with its own Start menu or Dock icon, and an **Open Steam** button launches
the Steam app.
**Why:** Steam has no way to add extensions to its app, so SteamIntel runs next to Steam instead.
Building it as a web page means it works the same on Windows and Mac.

### Everything is a chat
**Planned:** users ask questions instead of using search filters.
**Built:** the whole app is a chat, with two tabs:
- **Steam Catalog Explorer:** questions about games, prices, reviews and trends, for both personas.
- **Get Recommendations:** picks for you, from your Steam library or from what you describe.

Under the question box, a wheel of suggested questions shows what you can ask. They change each time
and use real tags and games from the database.
**Why:** Steam's store already has filters. Asking in plain English is the point of the project.

### Users link their own Steam account
**Planned:** read "your" library, meaning one person's.
**Built:** you paste your Steam profile link or ID to link your account, and your library is used
only for your own chats. The link is kept in your browser, not on a server. Without a link, you can
still get recommendations by describing what you like ("games like Minecraft").

### Chats are saved
**Built:** each chat is saved in your browser after its first answer, up to 30 chats. Saved chats
are read-only, but **Continue in a new chat** starts a new chat that remembers the old one.
**Why:** the proposal didn't cover this. We added it so you can come back to an answer later.

### The frontend talks to a web API
**Built:** the app talks to the AI through a small web API (`api.py`, see [API.md](API.md)). The
same program serves the app itself, so there's only one thing to run.

---

## Setup

### API keys go in `.env`, with a setup wizard
**Planned:** "API keys will be stored in .env files."
**Built:** they are. A setup wizard (`python init.py --setup-only`) installs everything, asks only
for what `.env` is missing, tests each key and the database login, creates the database, and saves
the answers.

### The database ships ready-made
**Planned:** each person loads the dataset themselves.
**Built:** one command downloads the finished database (about 50 MB) and loads it in about a minute.
Building it from scratch, with the dataset plus Steam, takes over 30 minutes, mostly because Steam
limits how fast it can be asked.

---

## Rules we added
The proposal didn't cover these. We decided them while testing.

- **"Top rated" means at least 500 reviews,** unless you ask for something else. Without this rule,
  small games with a few dozen reviews take over the list at 100%.
- **Average prices leave out free games.** Otherwise free games pull every average toward $0.
- **Games no longer for sale stay in the database,** but they're left out of recommendations.
- **Company names are merged when they're the same company.** "CAPCOM Co., Ltd." and "Capcom" count
  as one developer. Separate studios, like Ubisoft Montreal and Ubisoft Toronto, stay separate.
- **The AI can only read the database.** It writes its own SQL, so it connects through an account
  that's allowed to read and nothing else. Even if it wrote a command to delete data, the database
  would refuse.
