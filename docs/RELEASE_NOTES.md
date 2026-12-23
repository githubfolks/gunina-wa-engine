# Release Notes & Requirement-to-Test Traceability (v0.1.0 MVP)

## Summary of Implemented Scope (Phases 0–5)
- **Layer 1 (`backend/`):** FastAPI direct Meta WhatsApp Cloud API gateway (`X-Hub-Signature-256` HMAC validation, idempotent `webhook_events`, async ARQ handoff, 2-step media download, outbound text & template dispatch).
- **Layer 2 (`backend/`):** Sarvam AI STT (`saaras:v4`) + Google Gemini Vision/LLM (`responseSchema` JSON) & 768-dim `embedContent` adapters, tenant-scoped PostgreSQL `pgvector` RAG, deterministic pricing (`BR-01`), concurrent credit-limit `pending_approval` gating (`BR-02`), and stale ERP snapshot handling (`BR-03`).
- **Layer 3 (`sync-agent/`):** Standalone Python Windows Sync Agent with TallyPrime HTTP Port `9000` XML export (Stock Items & Sundry Debtors) and idempotent Sales Order write-back, SQLite offline queue, and NSSM Windows Service installer.
- **Layer 4 (`mobile/`):** White-label React Native (Expo + TypeScript) companion app with dynamic tenant branding, RBAC screens (`Approvals`, `Orders`, `Tasks`, `Invoices`), and Expo/FCM push adapter.
- **Phase 5 Hardening:** Sliding-window rate limiting on auth & webhook endpoints, Admin stale-agent & operational health summary API (`/api/v1/admin/health-summary`), and server-side dealer invoice isolation.

## Requirement-to-Test Traceability

| Requirement / Rule | Implementation Area | Verification Evidence | Status |
| :--- | :--- | :--- | :--- |
| Native Host PostgreSQL + `pgvector` | `backend/app/core/database.py`, Alembic `11b8a1f6f7fe` & `23a0647767bc` | `test_health.py` (`/ready` verifies PG + `pgvector 0.8.2`) | Passed |
| Multi-Tenant Isolation & RBAC | `backend/app/api/deps.py`, `admin.py`, `mobile.py` | `test_auth_rbac.py`, `test_tenant_isolation.py`, `test_hardening_and_telemetry.py` | Passed |
| Layer 1 HMAC & Idempotency | `backend/app/api/v1/webhooks.py`, `whatsapp_service.py` | `test_whatsapp_gateway.py` (signature check, duplicate replay, media download) | Passed |
| BR-01 Verified Pricing Only + Stock Warning | `backend/app/services/rag_service.py`, `order_engine.py` | `test_ai_brain_and_orders.py` (`pgvector` RAG, unmapped SKU refusal, stock warning) | Passed |
| BR-02 Credit Limit → Pending Approval | `backend/app/services/order_engine.py`, `tasks.py` | `test_ai_brain_and_orders.py` (`pending_approval`, `sales_rep` `403`, `manager` approve → `queued`) | Passed |
| BR-03 Stale ERP Snapshot | `backend/app/services/order_engine.py` | `test_ai_brain_and_orders.py` (`is_stale_erp_snapshot = True`) | Passed |
| Layer 3 Two-Way TallyPrime Sync & Offline Queue | `backend/app/api/v1/sync.py`, `sync-agent/agent/*` | `test_sync_api.py` (`pending_approval` `409` block), `test_sync_agent.py` (zero duplicate vouchers on ACK retry) | Passed |
| Layer 4 White-Label Companion App | `mobile/App.tsx`, `mobile/src/*`, `backend/app/api/v1/mobile.py` | `test_mobile_api.py`, `cd mobile && npm run typecheck` | Passed |
| Operational Monitoring & Rate Limiting | `backend/app/core/rate_limit.py`, `admin.py` (`/health-summary`) | `test_hardening_and_telemetry.py` | Passed |

## Verification Status & Outstanding Live Checks
- **Development Complete & Local QA Passed:** All automated tests and linters pass locally against native PostgreSQL 18.4 + `pgvector 0.8.2`.
- **Unverified (Pending Staging / Live Credentials):**
  1. Live Meta WhatsApp Cloud API webhook & message dispatch with verified Meta Business Manager credentials.
  2. Live Sarvam AI & Gemini API calls with production API keys.
  3. Live Windows PC running TallyPrime HTTP Port `9000` and NSSM `install_service.ps1`.
  4. Live Docker Compose stack (`docker compose up`) and iOS/Android Expo device builds + push notifications.
