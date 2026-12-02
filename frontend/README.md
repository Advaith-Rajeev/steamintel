# SteamIntel chat

With the repo's PostgreSQL database and backend .env configured, activate the Python environment and run `uvicorn api:app --reload --port 8000` from the repo root. In a second terminal:

    cd frontend
    npm ci
    npm run dev

Use Node 22.12+ and open http://localhost:5173. No frontend .env is needed. Run `npm run build` to type-check and create the production bundle.

Demo: click a suggested question, expand **Show SQL** if the agent ran SQL, ask a follow-up, and click **New chat** to clear the server session. Suggestions and the catalog count come from the backend.

## Teammate handoff

This slice implements the main chat. Steam account linking and the separate recommendations conversation are open for the next contributor. Add the account controls to the header in index.html. In chat.ts, replace the null Steam ID passed to ask() with the currently linked ID. api.ts already accepts both modes and a Steam ID. Keep a separate session ID for recommendations, and pass the account's linked status to suggestions(). See ../docs/API.md for connect and refresh responses.
