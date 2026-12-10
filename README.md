# BG Stats NFC Control

Serverless NFC sticker control plane for organizing board game shelves, launching custom mobile landing pages, pushing plays to **BG Stats**, and mirroring catalog state to **Google Sheets** — designed for iPhone background NFC tag reading and deployed via AWS CDK in `us-east-1` (`nfc.dangorman.io`).

## Architecture (Phase 0 + Phase 1)

```text
iPhone NFC Tap (https://nfc.dangorman.io/t/<tagId>)
        │
        ▼
API Gateway HTTP API + ACM TLS + Route 53 (nfc.dangorman.io)
        │
        ▼
Web / API Lambda (Python 3.12 · FastAPI + Mangum + Jinja2)
  ├── Signed HttpOnly Cookie Auth (/auth/setup?token=...) & Bearer API auth
  ├── Stateful Tap Router (PRG 303 redirects for safe Safari reloads)
  └── Mobile UI (/t/{tagId}, /register/{tagId}, /games/{id}, /admin/provision)
        │
        ▼
DynamoDB Single-Table (PK/SK + GSI1 + TTL + Streams)
        │
        └──► DynamoDB Stream ──► Sheets Sync Lambda ──► Google Sheets (read-only mirror)
```

### Roadmap

- **Phase 0 (Done):** Python 3.12 project layout, `uv`, `ruff`, `pytest` + `moto`, local dev server, CDK skeleton.
- **Phase 1 (Done):** Collision-free 8-char tag provisioning + CSV export, 3-tab mobile tag registration, multi-game **Shelf Mode** with 5-minute sliding timeout + tap-again toggle + Undo, custom **Game Landing Page** with BG Stats `addPlay.html` handoff, and DynamoDB Stream → Google Sheets one-way mirror.
- **Phase 2 (Next):** Frequent player selector, staged play sessions, **tagless / ad-hoc play entry** (log plays for unowned or untagged games directly from the web UI, optionally using Table timers), Table Start/End NFC timers, mobile Scorecard, and `createPlay.html` deep link push.
- **Phase 3 (Planned):** BGG XML API2 search/metadata (including quick search during ad-hoc tagless play entry) + collection status check and pluggable auto-add adapter.
- **Future:** Optional multi-user / family & guest access (per-user device pairing and scoped shelf/play state).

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
- Tag provisioning & CSV export: `http://127.0.0.1:8000/admin/provision`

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
```

*(Note: Google Sheets sync gracefully skips until both `google-sheet-id` and `google-service-account-json` are populated.)*

### 4. Pair Your iPhone & Provision Tags

1. Open `https://nfc.dangorman.io/auth/setup?token=<YOUR_LONG_RANDOM_TOKEN>` in **iPhone Safari** once. This sets a long-lived `HttpOnly; Secure; SameSite=Lax` cookie so future NFC taps authenticate seamlessly.
2. Open `https://nfc.dangorman.io/admin/provision` to generate batches of random 8-character tag URLs, step through them with **Copy & Next**, or export a CSV for batch writing in **NFC Tools Pro**.
3. Even before writing physical stickers, paste or visit `https://nfc.dangorman.io/t/<any-id>` manually in Safari to test every shelf and game workflow.
