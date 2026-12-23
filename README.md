# Gunina WA Engine — 4-Layer WhatsApp AI & ERP Companion Platform

Multi-tenant SaaS backend for automating WhatsApp-based B2B order taking for Indian SMEs with two-way TallyPrime synchronization and a React Native companion app.

## Current Implementation Status
- **Phase 0 (Foundation):** Implemented — Native PostgreSQL + `pgvector` schema & Alembic migrations, FastAPI skeleton, JWT/Argon2 Auth & RBAC (`admin`, `manager`, `sales_rep`, `delivery_rider`, `dealer`), revocable Layer 3 Sync Agent device token auth, strict multi-tenant isolation, Docker Compose (app + worker + Redis), and automated tests.
- **Phase 1–4:** Planned (WhatsApp Gateway, Multimodal AI Brain, TallyPrime Windows Sync Agent, React Native Companion App).

## Local Prerequisites
- Native **PostgreSQL 16+** with **`pgvector`** extension installed on the host OS (PostgreSQL is **not** run in Docker).
- Python 3.12+ and `uv`.
- Docker (optional, for running `api`, `worker`, and `redis` containers against native host PostgreSQL).

## Setup
```bash
cp .env.example .env
# Populate JWT_SECRET_KEY, SECRETS_ENCRYPTION_KEY, and native DATABASE_URL in .env

createdb gunina_wa_dev
createdb gunina_wa_test
psql -d gunina_wa_dev -c "CREATE EXTENSION IF NOT EXISTS vector;"
psql -d gunina_wa_test -c "CREATE EXTENSION IF NOT EXISTS vector;"

cd backend
uv sync
uv run alembic upgrade head
```

## Run Locally
```bash
cd backend
uv run uvicorn app.main:app --reload --port 8000
```

## Run Tests & Lint
```bash
cd backend
uv run ruff check app tests
uv run pytest -v
```
