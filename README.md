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

# 2. Windows Sync Agent
cd ../sync-agent && uv sync
uv run ruff check agent tests && uv run pytest -v

# 3. Mobile Companion App
cd ../mobile && npm install && npm run typecheck
```

## Run with Docker

`docker-compose.yml` runs the whole backend: Postgres with pgvector, Redis, a one-off
`migrate` job (`alembic upgrade head`), the API and the ARQ worker. The API and worker start
only after migrations succeed.

```bash
cp .env.example .env     # fill in JWT_SECRET_KEY, SECRETS_ENCRYPTION_KEY, POSTGRES_PASSWORD, API keys
docker compose up -d --build
curl http://127.0.0.1:${API_PORT:-8000}/health
docker compose logs -f api worker
```

- `DATABASE_URL` and `REDIS_URL` in `.env` are ignored inside Docker; Compose points them at the
  `db` and `redis` containers.
- Only the API is published, on `127.0.0.1:$API_PORT`. Put a TLS reverse proxy in front of it
  (Meta webhooks need HTTPS) and set `TRUSTED_PROXIES` to the proxy's address.
- Data lives in the `pgdata`, `redisdata` and `media` volumes. Back up `pgdata`; `media` holds
  voice notes, images and invoice PDFs (local storage until a cloud backend exists, see
  [docs/INTEGRATIONS_TODO.md](docs/INTEGRATIONS_TODO.md)).
- Deploying a new version: `git pull && docker compose up -d --build` (migrations run first).
