# System architecture

The three parts (FastAPI backend, Tally sync agent, Expo mobile app) and the external services
they use.

```mermaid
flowchart LR
    CUST["Customer / dealer<br/>(WhatsApp)"]
    STAFF["Sales reps, admins, dealers<br/>(mobile app)"]

    subgraph EXT["External services"]
        META["Meta WhatsApp Cloud API"]
        GEM["Google Gemini<br/>order extraction + embeddings"]
        SARVAM["Sarvam<br/>speech-to-text"]
        EXPO["Expo Push"]
    end

    subgraph MOB["mobile/ - Expo React Native"]
        APP["Screens: Approvals, Orders,<br/>Tasks, Invoices, Login<br/>(secure-store tokens)"]
    end

    subgraph CLOUD["backend/ - FastAPI (multi-tenant)"]
        direction TB
        subgraph API["REST API /api/v1"]
            WH["webhooks<br/>signature check, tenant by tenant_slug"]
            AUTH["auth<br/>JWT + rotating refresh tokens"]
            MOBAPI["mobile + tasks<br/>fulfilment steps, approvals,<br/>escalations, invoices"]
            ADMIN["admin<br/>users, templates, credit-settings,<br/>health-summary, policies"]
            SYNCAPI["sync<br/>inbound catalog / customers / invoices,<br/>outbound orders + ack"]
        end

        subgraph WORK["ARQ worker"]
            ORCH["ai_orchestrator<br/>draft, confirm, price/expiry checks,<br/>retry + fail_event"]
            EMBJ["embedding_service<br/>catalog & policy embeddings"]
        end

        subgraph SVC["Services"]
            RAG["rag_service<br/>catalog match"]
            ENG["order_engine<br/>pricing, credit exposure,<br/>approval gate"]
            UPD["customer_updates<br/>text in 24h, else template"]
            ESC["escalation_service"]
            NOTIF["notification / push_service"]
            SYNCSVC["sync_service<br/>upserts, invoice-to-order links"]
        end

        PG[("PostgreSQL + pgvector<br/>tenants, users, catalog, customers,<br/>orders, tasks, invoices,<br/>webhook_events, audit_logs")]
        REDIS[("Redis<br/>job queue, rate limits")]
        MEDIA[("Media storage<br/>voice notes, images, invoice PDFs")]
    end

    subgraph SITE["Client's Windows PC"]
        AGENT["sync-agent/ - Windows service<br/>cycle every 5 min"]
        QUEUE[("SQLite offline queue")]
        TALLY["TallyPrime<br/>XML server :9000"]
    end

    CUST <--> META
    META -->|"webhook POST"| WH
    WH -->|"store event"| PG
    WH -->|"enqueue wa-event:id"| REDIS
    REDIS --> ORCH
    ORCH -->|"download media"| META
    ORCH --> MEDIA
    ORCH -->|"voice"| SARVAM
    ORCH -->|"extract items"| GEM
    ORCH --> RAG
    RAG -->|"vector search"| PG
    RAG -->|"query embedding"| GEM
    ORCH --> ENG
    ENG --> PG
    ORCH -->|"replies"| META
    ORCH --> ESC

    STAFF --> APP
    APP -->|"HTTPS + JWT"| AUTH
    APP --> MOBAPI
    MOBAPI --> PG
    MOBAPI --> UPD
    MOBAPI -->|"signed PDF link"| MEDIA
    UPD -->|"order updates"| META
    ESC --> NOTIF
    ENG -->|"credit approval task"| NOTIF
    NOTIF --> EXPO
    EXPO --> APP
    ADMIN --> PG
    ADMIN -->|"enqueue embeddings"| REDIS
    SYNCAPI -->|"enqueue embeddings"| REDIS
    REDIS --> EMBJ
    EMBJ -->|"embed text"| GEM
    EMBJ --> PG

    AGENT <-->|"stock items, debtors,<br/>sales invoices, write Sales Orders"| TALLY
    AGENT --- QUEUE
    AGENT -->|"HTTPS, agent token<br/>(outbound connections only)"| SYNCAPI
    SYNCAPI --> SYNCSVC
    SYNCSVC --> PG
```
