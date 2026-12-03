# SteamIntel chat

With the repo's PostgreSQL database and backend .env configured, activate the Python environment and run `uvicorn api:app --reload --port 8000` from the repo root. In a second terminal:

    cd frontend
    npm ci
    npm run dev

Use Node 22.12+ and open http://localhost:5173. No frontend .env is needed. If the backend runs somewhere other than http://localhost:8000, put `VITE_API_URL=http://host:port` in `frontend/.env.local` (and add the frontend's address to `FRONTEND_ORIGINS` in the backend .env). Run `npm run build` to type-check and create the production bundle.

Demo: click a suggested question, expand **Show SQL** if the agent ran SQL, ask a follow-up, and click **New chat** to clear the server session. Suggestions and the catalog count come from the backend.

## What's in it

- **Main chat** (`chat.ts`): questions go to `POST /api/chat`; answers render as Markdown with a **Show SQL** section.
- **Steam account** (header button): paste a profile link or SteamID64. The account is kept in `localStorage` and its `steam_id` is sent with every question. It's refreshed from `GET /api/steam/account/{steam_id}` when the page opens.
- **Get recommendations**: starts a chat in `recommend` mode. Without a linked account it first offers to link one, or to continue without.
- **Saved chats** (`history.ts`, left sidebar): after each answer the conversation's HTML is gzip-compressed (the browser's `CompressionStream`) and stored base64-encoded in `localStorage`, up to 30 chats. Saved chats are read-only, because the server forgets its side of a chat once you leave it.
- **Continue in a new chat**: on a saved chat, starts a new chat that shows the old messages and sends up to 16 earlier turns as `context` with its first question, so the AI picks up where it left off.
