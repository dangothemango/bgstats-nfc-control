# BG Stats NFC Control

Serverless NFC sticker control plane for organizing board game shelves, launching custom mobile landing pages, timing table sessions, scoring games, posting live **Discord** play alerts (with optional **Twitch** live stream links), pushing plays to **BG Stats**, and mirroring catalog + play history to **Google Sheets** — designed for iPhone background NFC tag reading and deployed to your own AWS account via AWS CDK.

## Architecture (Phase 0 + Phase 1 + Phase 2)

```text
iPhone NFC Tap (https://nfc.example.com/t/<tagId>)
  or iOS Shortcut (POST /api/table/start | /api/table/end)
        │
        ▼
API Gateway HTTP API + ACM TLS + Route 53 (optional custom domain, e.g. nfc.example.com)
        │
        ▼
Web / API Lambda (Python 3.12 · FastAPI + Mangum + Jinja2)
  ├── Signed HttpOnly Cookie Auth (/auth/setup?token=...) & Bearer API auth
  ├── Stateful Tap Router (PRG 303 redirects for safe Safari reloads)
  └── Mobile UI (/t/{tagId}, /games/{id}, /plays/new, /sessions/{id}, /players)
        │
        ├──► BoardGameGeek XML API2 (game search autocomplete & cover art)
        ├──► Discord Bot REST API v10 (optional live play embed updated in place with
        │    final scores & duration; optional Twitch Helix live-stream link button)
        │
        └──► DynamoDB Single-Table (PK/SK + GSI1 + TTL + Streams)
                │
                └──► DynamoDB Stream ──► Sheets Sync Lambda ──► Google Sheets (Games, Shelves, Plays)
```

### Roadmap

- **Phase 0 (Done):** Python 3.12 project layout, `uv`, `ruff`, `pytest` + `moto`, local dev server, CDK infrastructure.
- **Phase 1 (Done):** 8-char tag provisioning (**Generate & Copy** + **Batch CSV** export), 3-tab mobile tag registration, BGG search autocomplete & cover art backgrounds, multi-game **Shelf Mode** with 5-minute sliding timeout (resets on shelf, game, and registration activity) + tap-again toggle + Undo, tagless library games, theme selector (`cyberpunk` / `8bit` / `classic`), `/debug` tools (including device sign-out / token rotation), game/shelf/tag removal, and DynamoDB Stream → Google Sheets one-way mirror.
- **Phase 2 (Done):** Frequent player management & quick-toggle chips (including live player editing on the Table Timer page), mutually exclusive game scoring modes (`Highest score wins`, `Lowest score wins`, `Win/loss only`), **tagless / ad-hoc play entry** (`/plays/new`), **Table Start/End NFC timers** with optional per-table **Play Location** names (inline-editable on `/admin/provision`) + Pause/Resume/Stop + JSON API for zero-tap iOS Shortcuts, mobile **Scorecard** with auto-rank & automatic winner selection (with manual override + **Reset to Auto**), `createPlay.html` deep-link handoff to BG Stats, play history with play removal (recalculates game/player stats), optional **Discord Bot** play-start/end notifications (edits the start message in place with scores, medals, and duration, plus optional **Twitch** live stream button), and Google Sheets `Plays` mirroring.
- **Phase 3 (Planned):** BGG collection status check (`in_bgg_collection`) during shelf assignment & registration, plus pluggable auto-add collection adapter.
- **Future:** Optional multi-user / family & guest access.

---

## Key Workflows

### 1. Players (`/players` & Inline `+ Add`)
- Add your regular group on `/players` and star **Default** players so they are pre-checked on every new play.
- Players sort automatically with defaults first, then by play count and recency.
- While setting up or playing a game on `/games/{id}`, `/plays/new`, or the live Table Timer page (`/sessions/{id}`), use the inline **+ Add** field to save and select a new player on the spot without losing your form state.

### 2. Tagless / Ad-Hoc Play Entry (`/plays/new`)
- Tap **Play** in the top bar (or **+ Log Play (No Tag Needed)** on Home) to log a friend's game or an unowned/untagged box.
- Search BGG via autocomplete or type any name, pick players, and either **Stage for Table Timer**, **Start Timer Now**, or jump directly to **Enter Scores Now**.
- Leave *"Also save this game to my library"* unchecked to keep unowned games out of your shelf catalog while still syncing the play to BG Stats and Google Sheets.

### 3. Table Start/End NFC Tags & Zero-Tap iOS Shortcuts
1. Register two NFC stickers as **Table Action** tags (`START_TIMER` and `END_TIMER`) and place them on opposite spots of your game table.
2. Optionally assign a **Play Location** (e.g., `Dining Table`, `Game Room`) to each `START_TIMER` tag. It auto-sets the location when starting a staged play or pre-fills `/plays/new`, and can be edited anytime on `/admin/provision`.
3. From any Game Landing Page or `/plays/new`, tap **Stage for Table Timer**.
4. Tap **Table Start** to start (or resume) the live clock; tap **Table End** when finished to stop the timer, compute duration in minutes, and open the mobile **Scorecard**.
5. Enter scores — winners are automatically selected based on the game's scoring mode (`Highest score wins`, `Lowest score wins`, or `Win/loss only`), with manual override and a **Reset to Auto** button. Save and tap **Send Play to BG Stats** (`createPlay.html` pre-fills game, players, scores, ranks, winner, duration, and location).
6. Completed plays can be removed from `/plays` or the completion screen (automatically recalculating game and player stats).

#### Zero-Tap iOS Shortcuts Setup (Optional for Fixed Table Stickers)
iPhone background NFC tags always prompt with a banner tap before opening Safari. Because the two fixed table stickers stay on your table, you can bind their hardware UIDs in Apple **Shortcuts → Automation → NFC** (with *Run Immediately* enabled) to call the JSON API silently with zero banner tap:

- **Table Start Shortcut:**
  - Action: **Get Contents of URL**
  - Method: `POST`
  - URL: `https://nfc.example.com/api/table/start`
  - Headers: `Authorization: Bearer <YOUR_OWNER_TOKEN>`
  - Optional: **Show Notification** with `message` from the JSON response.
- **Table End Shortcut:**
  - Action: **Get Contents of URL** (`POST https://nfc.example.com/api/table/end`, same `Authorization` header)
  - Follow with **Open URLs**: `https://nfc.example.com` + `redirect_url` from the JSON response so the Scorecard pops straight open!

### 4. Discord Bot, Twitch Live Alerts & AI Stream Titles (Optional)
- When configured, starting a table timer posts a live Discord embed with the player list, BGG link, cover thumbnail, and an optional **Watch Live on Twitch** button if your configured Twitch channel is currently live.
- Finishing the Scorecard edits that same Discord message in place with final scores, medals, and game length, and removes the live Twitch button.
- Deleting a play also deletes its corresponding Discord message (best-effort).
- **AI Suggested Stream Titles:** Automatically enabled in AWS Lambda (`AI_TITLES_ENABLED=true`) when `GEMINI_API_KEY` is configured. On play start when Discord is configured, Discord posts **immediately** and a background task (async `TitleWorkerFunction` Lambda on AWS, daemon thread locally) generates 3 distinct title options using BoardGameGeek game details (co-op/competitive mode, categories, mechanics, and summary) with automatic transient-error retries and exponential backoff (e.g., HTTP `429`/`503`/timeouts; never retries `400`/`401`/`403`/`404`), then edits the Discord embed in place once ready. Override models via `GEMINI_MODEL_ID` and `GEMINI_COACH_MODEL_ID` if desired.
  - Configure a pinned **Stream Title Style Guide** on `/settings` (voice rules, human-written example titles, banned clichés, one-click Twitch VOD import, automatic avoidance of past AI-generated phrasing, and an **AI Style Guide Assistant**; requires a paid API tier) so suggestions stay anchored to your real voice instead of copying old AI output. Results appear in the Discord embed under **Suggested Stream Titles** (or **Suggested Stream Title** for a single entry) while keeping the game name as the embed title.
- **Bot Setup:** Install the bot into your server using **Guild Install** and grant the target channel `View Channel`, `Send Messages`, and `Embed Links` permissions.

### 5. StreamElements `!bgg` Integration
- Point your StreamElements `!bgg` custom command at the public plain-text endpoint using `$(customapi ...)`:
  ```text
  $(customapi https://nfc.example.com/api/public/bgg)
  ```
- If you set `PUBLIC_BGG_TOKEN` in `.env` / SSM (`public-bgg-token`), append `?key=<YOUR_TOKEN>` to the URL above.
- Returns `Now playing <Game> — https://boardgamegeek.com/boardgame/<id>` while a timer is active (`RUNNING`, `PAUSED`, or `SCORING`), falls back to `Last played <Game> — ...` after completion, and returns `No game is currently on the table.` when idle. Responses are capped at 380 UTF-8 bytes without truncating the BGG URL.

---

## Local Development

### Prerequisites

- Python `3.12+`
- [`uv`](https://docs.astral.sh/uv/)
- Node.js (`npx`) and the AWS CLI (for deploying to AWS)

### Install Dependencies & Run Tests

```bash
uv sync --all-extras
uv run ruff check src infra scripts tests
uv run pytest -v
```

### Run Local Dev Server (In-Memory DynamoDB via `moto`)

```bash
uv run python scripts/dev_server.py
```

`scripts/dev_server.py` automatically loads an optional local `.env` file (gitignored) for `BGG_API_TOKEN`, `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, and `TWITCH_*` so you can test BGG autocomplete and Discord/Twitch alerts locally without touching AWS.

Open the pairing URL printed in the terminal (`http://127.0.0.1:8000/auth/setup?token=dev-local-token`) once in your browser to set the local auth cookie, then test:
- Unregistered tag: `http://127.0.0.1:8000/t/demo0001`
- Shelf tag (`Kallax A1`): `http://127.0.0.1:8000/t/shelf001`
- Game tag (`Cascadia`): `http://127.0.0.1:8000/t/game0001`
- Table Start / End tags: `http://127.0.0.1:8000/t/tblstart` and `http://127.0.0.1:8000/t/tblend01`
- Tagless / Ad-Hoc Play: `http://127.0.0.1:8000/plays/new`
- Provision tags & CSV export: `http://127.0.0.1:8000/admin/provision`

You can also run with `--no-auth` to skip pairing locally or `--empty` to start with a blank table.

---

## Deploying to AWS

### 1. Build the Lambda Deployment Bundle

```bash
uv run python scripts/build_lambda.py
```

This creates `dist/lambda_bundle/` containing only runtime dependencies and `bgstats_nfc/`.

### 2. Deploy the CDK Stack

Ensure your Route 53 hosted zone (e.g., `example.com`) exists in the target AWS account and region, then bootstrap (if needed) and deploy with your own domain via CDK context flags:

```bash
cd infra
npx aws-cdk bootstrap aws://<AWS_ACCOUNT_ID>/<AWS_REGION>
npx aws-cdk deploy \
  -c region=<AWS_REGION> \
  -c domain_name=nfc.example.com \
  -c hosted_zone_name=example.com
```

To avoid passing `-c` flags on every deploy without committing personal domain settings, save them in a gitignored `infra/cdk.context.json` file:

```json
{
  "domain_name": "nfc.example.com",
  "hosted_zone_name": "example.com"
}
```

Optional CDK context overrides:
- `-c enable_custom_domain=false` — skip Route 53 / ACM and use the default API Gateway invoke URL.
- `-c hosted_zone_id=<ZONE_ID>` — pass the hosted zone ID directly to skip Route 53 lookup.
- `-c ssm_prefix=/bgstats-nfc` — customize the SSM Parameter Store prefix (default: `/bgstats-nfc`).
- `-c shelf_mode_timeout_seconds=300` — customize the Shelf Mode sliding timeout in seconds (default: `300`).

### 3. Configure Secrets in AWS SSM Parameter Store

Generate a strong random owner token (e.g., `openssl rand -hex 32`) and store your parameters under `/bgstats-nfc` (or your custom `ssm_prefix`).

#### Option A: Sync from a local `.env` file

Use `scripts/sync_ssm_from_env.py`, which invokes the AWS CLI via temporary `0600` JSON files so secret values are never printed or passed in shell arguments:

```bash
# Preview what would be created
uv run python scripts/sync_ssm_from_env.py --env-file .env.prod --region <AWS_REGION> --dry-run

# Push parameters (add --overwrite to update existing ones, or --only KEY1 KEY2)
uv run python scripts/sync_ssm_from_env.py --env-file .env.prod --region <AWS_REGION>
```

Supported `.env` keys: `OWNER_API_TOKEN`, `BGG_API_TOKEN`, `GOOGLE_SHEET_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON`, `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, `TWITCH_CHANNEL`, `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`, `PUBLIC_BGG_TOKEN`, `GEMINI_API_KEY`, `GEMINI_MODEL_ID`, `GEMINI_COACH_MODEL_ID`.

#### Option B: Set parameters manually with the AWS CLI

```bash
# Required: owner authentication token for iPhone pairing & API Bearer auth
aws ssm put-parameter \
  --region <AWS_REGION> \
  --name /bgstats-nfc/owner-token \
  --type SecureString \
  --value "<YOUR_LONG_RANDOM_TOKEN>"

# Optional (needed for BGG search/artwork API access): BGG Application Bearer Token
aws ssm put-parameter \
  --region <AWS_REGION> \
  --name /bgstats-nfc/bgg-api-token \
  --type SecureString \
  --value "<YOUR_BGG_API_TOKEN>"

# Optional (needed for Google Sheets mirror): Spreadsheet ID from the Sheet URL
aws ssm put-parameter \
  --region <AWS_REGION> \
  --name /bgstats-nfc/google-sheet-id \
  --type String \
  --value "<YOUR_GOOGLE_SHEET_ID>"

# Optional (needed for Google Sheets mirror): Service Account JSON (share the Sheet with its client_email)
aws ssm put-parameter \
  --region <AWS_REGION> \
  --name /bgstats-nfc/google-service-account-json \
  --type SecureString \
  --value file://service-account.json

# Optional (Discord Bot play start/end notifications — edits start message in place with scores & length)
# Required bot channel permissions: View Channel, Send Messages, Embed Links
aws ssm put-parameter \
  --region <AWS_REGION> \
  --name /bgstats-nfc/discord-bot-token \
  --type SecureString \
  --value "<YOUR_DISCORD_BOT_TOKEN>"

aws ssm put-parameter \
  --region <AWS_REGION> \
  --name /bgstats-nfc/discord-channel-id \
  --type String \
  --value "<YOUR_DISCORD_CHANNEL_ID>"

# Optional (auto-include Twitch stream link on play start when live)
aws ssm put-parameter \
  --region <AWS_REGION> \
  --name /bgstats-nfc/twitch-channel \
  --type String \
  --value "<YOUR_TWITCH_CHANNEL_NAME>"

aws ssm put-parameter \
  --region <AWS_REGION> \
  --name /bgstats-nfc/twitch-client-id \
  --type SecureString \
  --value "<YOUR_TWITCH_CLIENT_ID>"

aws ssm put-parameter \
  --region <AWS_REGION> \
  --name /bgstats-nfc/twitch-client-secret \
  --type SecureString \
  --value "<YOUR_TWITCH_CLIENT_SECRET>"
```

*(Note: Google Sheets sync gracefully skips until both `google-sheet-id` and `google-service-account-json` are populated.)*

### 4. Pair Your iPhone & Provision Tags

1. Open `https://nfc.example.com/auth/setup?token=<YOUR_LONG_RANDOM_TOKEN>` in **iPhone Safari** once. This sets a long-lived `HttpOnly; Secure; SameSite=Lax` cookie so future NFC taps authenticate seamlessly.
2. Open `https://nfc.example.com/admin/provision` to generate and copy single 8-character tag URLs (**Generate & Copy**) or use **Generate Batch CSV** (1–500 tags) for batch writing in **NFC Tools Pro**.
3. Even before writing physical stickers, paste or visit `https://nfc.example.com/t/<any-8-char-id>` manually in Safari (or `/debug`) to test every shelf, game, and table timer workflow.
