# Gunina WA Engine — 4-Layer WhatsApp AI & ERP Companion Platform

Multi-tenant SaaS platform automating WhatsApp-based B2B order taking for Indian SMEs with two-way TallyPrime synchronization and a white-label React Native companion mobile app.

## Implemented Architecture (Phases 0–4)
- **Layer 1 (`backend/`):** FastAPI + direct Meta WhatsApp Cloud API gateway (`X-Hub-Signature-256` HMAC validation, idempotent `webhook_events`, async ARQ handoff, 2-step media download, outbound text & template dispatch).
- **Layer 2 (`backend/`):** Multimodal AI Brain (Sarvam AI `saaras:v4` STT for Hindi/Hinglish `.ogg` audio + Google Gemini `generateContent` structured JSON & `embedContent` 768-dim vectors), tenant-scoped PostgreSQL `pgvector` RAG, deterministic pricing (`BR-01`), concurrent credit-limit `pending_approval` gating (`BR-02`), and stale ERP snapshot handling (`BR-03`).
- **Layer 3 (`sync-agent/`):** Standalone Python Windows Sync Agent with TallyPrime HTTP Port `9000` XML export (Stock Items & Sundry Debtors) and idempotent Sales Order write-back, persistent SQLite offline queue, and NSSM Windows Service installer (`sync-agent/windows/install_service.ps1`). Client setup: [docs/TALLY_SYNC_AGENT_SETUP.md](docs/TALLY_SYNC_AGENT_SETUP.md).
- **Layer 4 (`mobile/`):** White-label React Native (Expo + TypeScript) companion app with dynamic tenant branding, RBAC screens (`Approvals`, `Orders` with Tally write-back badges, `Tasks`, `Invoices` PDF download), and FCM/APNs push token registration.

## Local Prerequisites
- For development: native **PostgreSQL 16+** with **`pgvector`** on the host OS, Python 3.12+ with `uv`, Node.js 20+.
- For deployment: Docker with Compose (see [Run with Docker](#run-with-docker)).

## Quick Start
```bash
# 1. Database & Backend
cp .env.example .env
createdb gunina_wa_dev && createdb gunina_wa_test
psql -d gunina_wa_dev -c "CREATE EXTENSION IF NOT EXISTS vector;"
psql -d gunina_wa_test -c "CREATE EXTENSION IF NOT EXISTS vector;"
cd backend && uv sync && uv run alembic upgrade head
uv run ruff check app tests && uv run pytest -v
# No Meta account? Chat with the bot from a terminal: see backend/devtools/README.md

# 2. Windows Sync Agent
cd ../sync-agent && uv sync
uv run ruff check agent tests && uv run pytest -v
# No TallyPrime? Run a fake one on port 9000: see sync-agent/devtools/README.md
uv run python -m devtools.fake_tally

# 3. Mobile Companion App
cd ../mobile && npm install && npm run typecheck

# 4. Admin console (proxies /api to the Docker API on :8010; set API_PROXY_TARGET to change)
cd ../admin-web && npm install && npm run dev
```

CI (`.github/workflows/ci.yml`) runs all four projects' lint, type checks and tests on every
pull request.

## Run with Docker

`docker-compose.yml` runs the whole backend: Postgres with pgvector, Redis, a one-off
`migrate` job (`alembic upgrade head`), the API, the ARQ worker and the **admin console**
(nginx, which also proxies `/api` to the API). The API and worker start only after migrations
succeed.

```bash
cp .env.example .env     # fill in JWT_SECRET_KEY, SECRETS_ENCRYPTION_KEY, POSTGRES_PASSWORD, API keys
docker compose up -d --build
open http://127.0.0.1:${ADMIN_PORT:-8080}          # admin console (same origin as the API)
docker compose logs -f api worker
```

### Onboard a client

```bash
docker compose run --rm -it api python -m app.cli create-tenant \
  --slug sharma-traders --name "Sharma Traders" \
  --admin-email owner@sharma.in --admin-phone +919800000001 --admin-name "R. Sharma"
```

The admin password is prompted for (or generated and printed once without `-it`). The admin
then signs in to the console and sets up WhatsApp, the order-update template, users and the
Tally sync agent token from there.

`docker compose exec api python -m app.cli preflight [--tenant <slug>]` checks the server's
settings, the database and Redis, and each tenant's WhatsApp connection, template, sync agent
and catalog, and exits 1 while anything fails. The full go-live sequence is in
[docs/GO_LIVE.md](docs/GO_LIVE.md).

### HTTPS and backups

- `DOMAIN=admin.example.com docker compose --profile tls up -d` adds Caddy on ports 80/443 with
  an automatic Let's Encrypt certificate. Point Meta's webhook at
  `https://<domain>/api/v1/webhooks/whatsapp/<tenant_slug>`.
- `deploy/backup.sh /srv/backups` dumps Postgres and archives the media volume (keeps 14 of
  each) and prints the restore commands. Run it daily from cron; with `BACKUP_REMOTE` set to
  an rclone remote it also copies each backup off the server.
- Set `SENTRY_DSN` to send errors (never request bodies, headers, query strings or local
  variables) to Sentry.

- `DATABASE_URL` and `REDIS_URL` in `.env` are ignored inside Docker; Compose points them at the
  `db` and `redis` containers.
- The admin console (`127.0.0.1:$ADMIN_PORT`) and API (`127.0.0.1:$API_PORT`) are published on
  localhost only; public traffic goes through Caddy (or your own TLS proxy in front of the
  admin port). The Docker network is pinned to `10.89.47.0/24` with fixed addresses for nginx
  and Caddy, so rate limits see real client IPs and the header can't be spoofed.
- Data lives in the `pgdata`, `redisdata` and `media` volumes. Back up `pgdata`; `media` holds
  voice notes, images and invoice PDFs (local storage until a cloud backend exists, see
  [docs/INTEGRATIONS_TODO.md](docs/INTEGRATIONS_TODO.md)).
- Deploying a new version: `git pull && docker compose up -d --build` (migrations run first).
