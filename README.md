# Email Reader + Reply Agent (Flask + Gmail API)

Monitors Gmail inbox, detects “website-related” emails, generates a reply via OpenAI LLM, and delivers replies using Gmail API.

## Setup

1. Create venv (if not already):
   - `python -m venv .venv`
2. Install dependencies:
   - `.venv\\Scripts\\python -m pip install -r requirements.txt`
3. Copy `.env.example` to `.env` and fill values.
4. Gmail OAuth:
   - Create a Google Cloud project.
   - Enable Gmail API.
   - OAuth consent screen: add your Google account as a **Test user** if the app is in Testing mode.
   - Create OAuth Client ID (**Web application** — not Desktop).
   - Under **Authorized redirect URIs**, add the exact URL shown on `http://127.0.0.1:5000/setup` (or set `OAUTH_REDIRECT_URI` in `.env` to that same string to avoid `redirect_uri_mismatch`).
   - Download the client JSON and use it in Setup as `client_secret.json` (or set `GOOGLE_CLIENT_SECRET_FILE`).
5. Use **Setup** in the app to authorize Gmail; tokens are saved to `data/token.json`.

## Run

`.venv\\Scripts\\python run.py`

To run only one poll cycle (no continuous loop), set `WORKER_ONCE=true` in `.env`.

## Admin / UI

- `GET /healthz`
- `POST /admin/trigger-poll`
- `GET /pending` (queued items when send is blocked or approval required)

## LLM Providers
- `LLM_PROVIDER=openai` (only supported)

API keys live in `.env`:
- OpenAI: set `LLM_API_KEY` (preferred) or `OPENAI_API_KEY` (alias)

## Tests

- `.venv\\Scripts\\python -m unittest discover -s tests`

