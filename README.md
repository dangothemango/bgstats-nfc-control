# BG Stats NFC Control

Serverless NFC sticker control plane for organizing board game shelves, launching custom mobile landing pages, timing table sessions, scoring games, pushing plays to **BG Stats**, and mirroring catalog + play history to **Google Sheets** — designed for iPhone background NFC tag reading and deployed via AWS CDK in `us-east-1` (`nfc.dangorman.io`).

## Architecture (Phase 0 + Phase 1 + Phase 2)

```text
iPhone NFC Tap (https://nfc.dangorman.io/t/<tagId>)
  or iOS Shortcut (POST /api/table/start | /api/table/end)
        │
        ▼
API Gateway HTTP API + ACM TLS + Route 53 (nfc.dangorman.io)
        │
        ▼
Web / API Lambda (Python 3.12 · FastAPI + Mangum + Jinja2)
  ├── Signed HttpOnly Cookie Auth (/auth/setup?token=...) & Bearer API auth
  ├── Stateful Tap Router (PRG 303 redirects for safe Safari reloads)
  └── Mobile UI (/t/{tagId}, /games/{id}, /plays/new, /sessions/{id}, /players)
        │
        ├──► BoardGameGeek XML API2 (game search autocomplete & cover art)
        │
        └──► DynamoDB Single-Table (PK/SK + GSI1 + TTL + Streams)
                │
                └──► DynamoDB Stream ──► Sheets Sync Lambda ──► Google Sheets (Games, Shelves, Plays)
```

### Roadmap

- **Phase 0 (Done):** Python 3.12 project layout, `uv`, `ruff`, `pytest` + `moto`, local dev server, CDK skeleton.
- **Phase 1 (Done):** Collision-free 8-char tag provisioning + CSV export, 3-tab mobile tag registration, BGG search autocomplete & cover art backgrounds, multi-game **Shelf Mode** with 5-minute sliding timeout + tap-again toggle + Undo, tagless library games, theme selector (`cyberpunk` / `8bit` / `classic`), `/debug` tools, and DynamoDB Stream → Google Sheets one-way mirror.
- **Phase 2 (Done):** Frequent player management & quick-toggle chips, staged play sessions, **tagless / ad-hoc play entry** (`/plays/new` for unowned or untagged games, with optional Table timers), **Table Start/End NFC timers** (Pause/Resume/Stop + JSON API for zero-tap iOS Shortcuts), mobile **Scorecard** with auto-rank & winner resolution, `createPlay.html` deep-link handoff to BG Stats, play history, and Google Sheets `Plays` mirroring.
- **Phase 3 (Planned):** BGG collection status check (`in_bgg_collection`) during shelf assignment & registration, plus pluggable auto-add collection adapter.
- **Future:** Optional multi-user / family & guest access (per-user device pairing and scoped shelf/play state).

---

## Phase 2 Workflows

### 1. Players (`/players` & Inline `+ Add`)
- Add your regular group on `/players` and star **Default** players so they are pre-checked on every new play.
- Players sort automatically with defaults first, then by play count and recency.
- While setting up a game on `/games/{id}` or `/plays/new`, use the inline **+ Add** field to save and select a new player on the spot without losing your form state.

### 2. Tagless / Ad-Hoc Play Entry (`/plays/new`)
- Tap **Play** in the top bar (or **+ Log Play (No Tag Needed)** on Home) to log a friend's game or an unowned/untagged box.
- Search BGG via autocomplete or type any name, pick players, and either **Stage for Table Timer**, **Start Timer Now**, or jump directly to **Enter Scores Now**.
- Leave *"Also save this game to my library"* unchecked to keep unowned games out of your shelf catalog while still syncing the play to BG Stats and Google Sheets.

### 3. Table Start/End NFC Tags & Zero-Tap iOS Shortcuts
1. Register two NFC stickers as **Table Action** tags (`START_TIMER` and `END_TIMER`) and place them on opposite spots of your game table.
2. From any Game Landing Page or `/plays/new`, tap **Stage for Table Timer**.
3. Tap **Table Start** to start (or resume) the live clock; tap **Table End** when finished to stop the timer, compute duration in minutes, and open the mobile **Scorecard**.
4. Enter scores, check/adjust Winner & Start Player, save, and tap **Send Play to BG Stats** (`createPlay.html` pre-fills game, players, scores, ranks, winner, duration, and location).

#### Zero-Tap iOS Shortcuts Setup (Optional for Fixed Table Stickers)
iPhone background NFC tags always prompt with a banner tap before opening Safari. Because the two fixed table stickers stay on your table, you can bind their hardware UIDs in Apple **Shortcuts → Automation → NFC** (with *Run Immediately* enabled) to call the JSON API silently with zero banner tap:

- **Table Start Shortcut:**
  - Action: **Get Contents of URL**
  - Method: `POST`
  - URL: `https://nfc.dangorman.io/api/table/start`
  - Headers: `Authorization: Bearer <YOUR_OWNER_TOKEN>`
  - Optional: **Show Notification** with `message` from the JSON response.
- **Table End Shortcut:**
  - Action: **Get Contents of URL** (`POST https://nfc.dangorman.io/api/table/end`, same `Authorization` header)
  - Follow with **Open URLs**: `https://nfc.dangorman.io` + `redirect_url` from the JSON response so the Scorecard pops straight open!

---

## Local Development

### Prerequisites

- Python `3.12+`
- [`uv`](https://docs.astral.sh/uv/)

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

Open the pairing URL printed in the terminal (`http://127.0.0.1:8000/auth/setup?token=dev-local-token`) once in your browser to set the local auth cookie, then test:
- Unregistered tag: `http://127.0.0.1:8000/t/demo0001`
- Shelf tag (`Kallax A1`): `http://127.0.0.1:8000/t/shelf001`
- Game tag (`Cascadia`): `http://127.0.0.1:8000/t/game0001`
- Table Start / End tags: `http://127.0.0.1:8000/t/tblstart` and `http://127.0.0.1:8000/t/tblend01`
- Tagless / Ad-Hoc Play: `http://127.0.0.1:8000/plays/new`
- Provision tags & CSV export: `http://127.0.0.1:8000/admin/provision`

You can also run with `--no-auth` to skip pairing locally or `--empty` to start with a blank table.

---

## Deploying to AWS (`us-east-1`, `nfc.dangorman.io`)

### 1. Build the Lambda Deployment Bundle

```bash
uv run python scripts/build_lambda.py
```

This creates `dist/lambda_bundle/` containing only runtime dependencies and `bgstats_nfc/`.

### 2. Deploy the CDK Stack

Ensure your Route 53 hosted zone for `dangorman.io` is in the target AWS account (`us-east-1`), then bootstrap (if needed) and deploy:

```bash
cd infra
npx aws-cdk bootstrap aws://$AWS_ACCOUNT_ID/us-east-1
npx aws-cdk deploy
```

*(If deploying to a test account without `dangorman.io` in Route 53, pass `-c enable_custom_domain=false`.)*

### 3. Configure Secrets in AWS SSM Parameter Store

Generate a strong random owner token (e.g., `openssl rand -hex 32`) and store your SSM parameters under `/bgstats-nfc`:

```bash
# Required: owner authentication token for iPhone pairing & API Bearer auth
aws ssm put-parameter \
  --region us-east-1 \
  --name /bgstats-nfc/owner-token \
  --type SecureString \
  --value "<YOUR_LONG_RANDOM_TOKEN>"

# Optional (needed for BGG search/artwork API access): BGG Application Bearer Token
aws ssm put-parameter \
  --region us-east-1 \
  --name /bgstats-nfc/bgg-api-token \
  --type SecureString \
  --value "<YOUR_BGG_API_TOKEN>"

# Optional (needed for Google Sheets mirror): Spreadsheet ID from the Sheet URL
aws ssm put-parameter \
  --region us-east-1 \
  --name /bgstats-nfc/google-sheet-id \
  --type String \
  --value "<YOUR_GOOGLE_SHEET_ID>"

# Optional (needed for Google Sheets mirror): Service Account JSON (share the Sheet with its client_email)
aws ssm put-parameter \
  --region us-east-1 \
  --name /bgstats-nfc/google-service-account-json \
  --type SecureString \
  --value file://service-account.json

# Optional (Discord Bot play start/end notifications — edits start message in place with scores & length)
# Required bot channel permissions: Send Messages, Embed Links
aws ssm put-parameter \
  --region us-east-1 \
  --name /bgstats-nfc/discord-bot-token \
  --type SecureString \
  --value "<YOUR_DISCORD_BOT_TOKEN>"

aws ssm put-parameter \
  --region us-east-1 \
  --name /bgstats-nfc/discord-channel-id \
  --type String \
  --value "<YOUR_DISCORD_CHANNEL_ID>"

# Optional (auto-include Twitch stream link on play start when live)
aws ssm put-parameter \
  --region us-east-1 \
  --name /bgstats-nfc/twitch-channel \
  --type String \
  --value "<YOUR_TWITCH_CHANNEL_NAME>"

aws ssm put-parameter \
  --region us-east-1 \
  --name /bgstats-nfc/twitch-client-id \
  --type SecureString \
  --value "<YOUR_TWITCH_CLIENT_ID>"

aws ssm put-parameter \
  --region us-east-1 \
  --name /bgstats-nfc/twitch-client-secret \
  --type SecureString \
  --value "<YOUR_TWITCH_CLIENT_SECRET>"
```

*(Note: Google Sheets sync gracefully skips until both `google-sheet-id` and `google-service-account-json` are populated.)*

### 4. Pair Your iPhone & Provision Tags

1. Open `https://nfc.dangorman.io/auth/setup?token=<YOUR_LONG_RANDOM_TOKEN>` in **iPhone Safari** once. This sets a long-lived `HttpOnly; Secure; SameSite=Lax` cookie so future NFC taps authenticate seamlessly.
2. Open `https://nfc.dangorman.io/admin/provision` to generate and copy unique 8-character tag URLs or export a CSV for batch writing in **NFC Tools Pro**.
3. Even before writing physical stickers, paste or visit `https://nfc.dangorman.io/t/<any-8-char-id>` manually in Safari (or `/debug`) to test every shelf, game, and table timer workflow.
