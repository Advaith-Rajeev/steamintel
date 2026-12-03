# SteamIntel API: what the frontend calls

Run the backend, then open **http://localhost:8000/docs**: every endpoint with its parameters, example
responses and a "Try it out" button.

```bash
uvicorn api:app --reload --port 8000
```

- **Base URL:** `http://localhost:8000`. Everything is JSON.
- **The keys stay on the backend.** The Gemini and Steam keys are in the backend's `.env`; the frontend
  never sends or sees them.
- **CORS** allows `http://localhost:5173` (Vite) and `http://localhost:3000` by default. Another dev port?
  Set `FRONTEND_ORIGINS=http://localhost:4200` (comma-separated) in the backend's `.env`.
- **Errors** come back as an HTTP status with `{"detail": "..."}`. The detail is written to be shown to the
  user as-is.

## Chat

### `POST /api/chat`
```json
{"message": "What are the top 5 rated RPGs under $20?",
 "session_id": null,
 "mode": "chat",
 "steam_id": null}
```
- `session_id`: leave out for a new chat. Send back the returned one to continue it.
- `mode`: `"chat"` for the main chat, `"recommend"` for the "Give me recommendations" chat. It's fixed when
  a chat starts.
- `steam_id`: the linked account's ID, if the user linked one (see below). Without it, no Steam library is used.
- `context` (optional, new chats only): earlier turns to carry over, e.g. from a saved chat's "Continue in a
  new chat" button. A list of up to 16 `{"role": "user" | "assistant", "text": "..."}` (4,000 characters
  each), oldest first. The AI gets them as background for the new chat. Ignored when `session_id` continues
  an existing chat.

Returns:
```json
{"session_id": "c812d1c6-...", "mode": "chat",
 "reply": "Here are the top 5 ... (Markdown)",
 "tool_calls": [{"tool": "execute_sql", "args": {"sql_query": "SELECT ..."}, "ok": true}]}
```
- `reply` is **Markdown**. Render it.
- It takes **2-15 seconds**.
- `tool_calls[].args.sql_query` is the SQL the AI wrote and ran.
- 502 means the AI failed to answer. 400 means a bad `steam_id`.

### `DELETE /api/chat/{session_id}`
Forget a chat, e.g. for a "New chat" button. Chats are also forgotten after an hour idle.

### `GET /api/suggestions?mode=chat&linked=false&count=4`
Returns example prompts for the start of a chat, built from real tags and games in the database:
`{"mode": "chat", "suggestions": ["Which Survival games released in 2025 have the best reviews?", ...]}`.
- `mode=recommend` gives recommendation prompts. With `linked=true`, these include library-based ones
  like "What should I play next, based on my Steam library?".
- Each call picks a different set. `count` is 1-12 (default 4).

## Steam account

### `POST /api/steam/connect`
```json
{"profile": "https://steamcommunity.com/profiles/76561199133081910/"}
```
`profile` accepts any of these:
- a profile link
- just the 17-digit ID
- a custom link (`steamcommunity.com/id/name`)

Returns:
```json
{"steam_id": "76561199133081910", "persona_name": "sxu", "avatar_url": "https://...jpg",
 "profile_url": "https://steamcommunity.com/profiles/76561199133081910/",
 "profile_public": true, "games_visible": true, "game_count": 5, "message": null}
```
- **400:** it couldn't find an ID in what was pasted.
- **404:** no such account.
- **503:** the server has no Steam key.
- If `games_visible` is false, show `message`. It tells the user how to make their game list public.
- Nothing is stored on the server. **The frontend keeps `steam_id`** (e.g. in `localStorage`) and sends it
  with every chat request. To unlink, forget it.

### `GET /api/steam/account/{steam_id}`
The same response as connect. Call it when the app opens, to refresh the name and avatar of a stored link.

## Status

| Method | Path | Returns |
|---|---|---|
| GET | `/api/health` | `{"ok", "database", "games", "model"}`. Call it on startup and show an error if it fails. |
| GET | `/api/stats` | `{"games", "tags", "last_refreshed"}`, e.g. "215,492 games · updated Dec 2". |
