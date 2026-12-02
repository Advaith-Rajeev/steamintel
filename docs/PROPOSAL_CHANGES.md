# What changed since the proposal

Our Phase 1 proposal described what we planned to build. Building it taught us a few things, so some
parts work differently now. The ER diagram can't be changed anymore, so this page explains the
differences in plain terms. Each one says what we planned, what we built, and why.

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

## How it works

### The AI is Google Gemini
**Planned:** Claude or Hugging Face.
**Built:** Google Gemini (`gemini-3.5-flash-lite`).
**Why:** it has a free tier for students. The model we tried first, `gemini-2.5-flash`, no longer
accepts new accounts.

### The cache is built into the program instead of Redis
**Planned:** store cached results in Redis, a separate database program.
**Built:** the cache is kept in the program's own memory.
**Why:** the app runs for one person at a time, so a separate program added setup work without any
benefit. The cache works the same way from the outside, so Redis could be swapped in later.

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
**Built:** both. With a Steam key, the app asks Steam for every game you own. Without one, it reads
the Steam app's files on your computer.
**Note:** the files on your computer only list games you've played on that PC.

### The frontend talks to a web API
**Planned:** a TypeScript frontend, possibly a desktop app that runs alongside Steam.
**Built:** a web API that any frontend can connect to. Our TypeScript frontend is being built on it,
and the whole app is a chat: there are no search filters or browse pages. That's the point of the
project, since Steam's store already has filters.

### Users link their own Steam account
**Planned:** read "your" library, meaning one person's.
**Built:** each user pastes their Steam profile link or ID to link their account. Their library is
used only for their own chats. Without a link, they can still get recommendations by describing what
they like ("games like Minecraft").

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
