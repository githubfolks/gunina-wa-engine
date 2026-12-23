# PROJECT CONTEXT & DEVELOPMENT SPECIFICATION

**Document:** PROJECT_CONTEXT.md  
**Version:** 1.1  
**Purpose:** Software Project Development Context — 4-Layer WhatsApp AI & ERP Companion Platform  
**Applicability:** SaaS, Mobile, AI/ML, APIs, On-Premise Integration & Automation

---

# 1. PROJECT OVERVIEW

## 1.1 Project Identity

- **Project Name:** 4-Layer WhatsApp AI & ERP Companion Platform
- **Project Type:** SaaS / Mobile / API / AI / Desktop Sync Agent
- **Project Status:** New
- **Business Domain:** B2B / SME Order Automation & Distribution (India)
- **Target Audience:** Indian SMEs (Distributors, Wholesalers, Manufacturers), Field Sales Reps, Delivery Riders, and Retail Dealers
- **Project Owner:** [To be identified]

## 1.2 Project Objective

The primary objective is to develop a reliable, scalable, secure, and commercially viable software solution that automates WhatsApp-based order taking for Indian SMEs by bridging multimodal AI inputs directly with legacy on-premise accounting software—starting with **TallyPrime** (with **two-way write-back**), followed by Busy and Marg ERP—and a React Native companion mobile app.

The development approach must prioritize:
- Correct understanding of business requirements.
- Business accuracy and functional correctness (strictly quoting verified catalog prices and policies).
- Production-ready implementation.
- Maintainable and extensible architecture.
- Optimized development time and operational costs (avoiding third-party BSP monthly markups).
- Security, reliability, and performance.
- High-quality user experience across WhatsApp and mobile.
- Long-term commercial viability.

## 1.3 Requirement Understanding

1. **Problem Solved:** Indian SMEs receive unstructured orders via WhatsApp (Hindi/Hinglish voice notes, handwritten slips, bill photos) while managing inventory, credit limits, and invoicing on offline Windows PCs running TallyPrime.
2. **Primary Users:** Customers/retailers (via WhatsApp), business owners/admins (back-office), field sales reps, delivery riders, and retail dealers (via companion mobile app).
3. **Primary Workflows:** Inbound WhatsApp message ingestion → AI transcription/vision parsing → Catalog/policy validation via `pgvector` RAG & ERP snapshot → Credit limit check → Pending-approval task (if over limit) or confirmed order → Real-time React Native mobile app task creation & push notification → Two-way TallyPrime sync (stock/ledger pull + Sales Order/voucher write-back).
4. **Expected Inputs & Outputs:**
   - *Inputs:* WhatsApp text, `.ogg` voice notes, images of handwritten lists/bills, local TallyPrime XML/ODBC data.
   - *Outputs:* Structured JSON order payloads, verified WhatsApp replies, TallyPrime order/voucher XML write-backs, PDF invoices, push notifications, and actionable mobile app tasks.
5. **External Systems:** Meta WhatsApp Cloud API, OpenAI Whisper / Sarvam AI / Bhashini, GPT-4o / Gemini Vision, PostgreSQL + `pgvector`, TallyPrime (MVP; Busy/Marg in future phases), FCM / APNs.
6. **Constraints:** Must run without third-party WhatsApp BSP markups; local TallyPrime sync must operate reliably on Windows PCs with intermittent internet connectivity.

---

# 2. BUSINESS REQUIREMENTS

## 2.1 Business Analysis

- **Business Objectives:** Reduce manual order entry errors, accelerate order-to-dispatch cycles, eliminate double data entry via TallyPrime write-back, eliminate WhatsApp BSP markup fees, and provide real-time visibility to field staff and dealers.
- **Stakeholders:** SME Owners, Sales/Operations Managers, Field Sales Reps, Delivery Riders, Retail Dealers, End Customers.
- **User Roles:**
  - *Customer:* Places orders and checks prices/invoices via WhatsApp.
  - *Manager / Admin / Authorized Approver:* Reviews and approves/rejects pending-approval orders that exceed customer credit limits.
  - *Field Sales Rep:* Views customer ledgers, tracks assigned orders, follows up on leads.
  - *Delivery Rider:* Views dispatch queue, updates delivery status, captures proof of delivery.
  - *Retail Dealer / Distributor:* Views order history, credit limits, and downloads invoices.
- **Revenue & Cost Considerations:** Direct Meta Cloud API integration avoids per-message/monthly BSP markups. Cloud AI API usage (Whisper/Sarvam/GPT-4o/Gemini) represents the primary variable operational cost.
- **Operational Dependencies:** Availability of the client’s office Windows PC for two-way TallyPrime syncing; stable Meta Business Manager verification for WhatsApp Cloud API.
- **Business Constraints:** Strict adherence to live catalog pricing and customer credit limits synced from TallyPrime.
- **Success Metrics:** Order parsing accuracy, webhook response latency, percentage of orders processed without manual intervention, TallyPrime write-back success rate, and ERP sync uptime.

## 2.2 Business Rules

All business rules must be explicitly documented and enforced:

- **BR-01 (Verified Pricing Only):**
  - *Input:* Customer requests item pricing or places an order via WhatsApp.
  - *Expected Behaviour:* The AI orchestrator must strictly quote verified catalog prices and store policies retrieved from `pgvector` and the latest TallyPrime sync.
  - *Validation:* Cross-check every quoted item against active catalog SKUs.
  - *Exception Handling:* If an item is not found or price is unavailable, escalate to human staff or request clarification; do not invent prices or unauthorized discounts.
- **BR-02 (Credit Limit Exceeded — Pending-Approval Task):**
  - *Input:* Customer confirms an order whose total (plus existing ledger balance) exceeds their synced TallyPrime credit limit.
  - *Expected Behaviour:* Do **not** auto-block or silently drop the order; create the order in a `Pending Approval` state and immediately generate a **pending-approval task** inside the companion mobile app (with push notification) for authorized staff/managers to review and approve or reject.
  - *Validation:* Compare `current_ledger_balance + order_total > credit_limit`.
  - *Exception Handling:* Hold TallyPrime voucher write-back and dispatch tasks until the pending-approval task is explicitly approved. Notify the customer via WhatsApp that their order has been received and is awaiting approval.
- **BR-03 (Stale ERP Data Handling):**
  - *Input:* Local Windows PC has not synced for more than the configured threshold (default: >5 minutes).
  - *Expected Behaviour:* Proceed using the last successfully synced snapshot while flagging the timestamp for internal staff visibility. Queue outbound TallyPrime write-backs until the PC reconnects.

*Note: Never invent unconfirmed business rules (e.g., exact GST rounding rules, partial fulfillment policies, or discount approval thresholds). Document these as open questions in Section 15.*

## 2.3 Business Accuracy

- Technical implementation must never override established business rules.
- Financial values (prices, quantities, totals, credit limits) must use appropriate decimal precision and rounding.
- Status transitions (`Draft` → `Pending Approval` [if over credit limit] → `Approved/Confirmed` → `Synced to Tally` → `Packed` → `Dispatched` → `Delivered`) must follow defined workflows.
- Multi-tenant data ownership and role-based authorization must be strictly enforced.

---

# 3. REQUIREMENTS SPECIFICATION

## 3.1 Functional Requirements

### Module 1: Messaging Gateway (Layer 1 — Python / FastAPI + Meta WhatsApp Cloud API)
- **Purpose:** Direct, low-latency messaging pipeline with WhatsApp without third-party BSP markups.
- **Features:** Webhook verification, inbound message parsing (text, `.ogg` audio, images, PDFs), outbound message/template dispatch, media downloading.
- **Validation Rules:** Validate Meta’s `X-Hub-Signature-256` header on every incoming request; enforce idempotency keys to ignore retried duplicate webhooks.
- **Processing Logic:** Built in **Python (FastAPI)** to acknowledge Meta webhooks quickly and push payloads to an asynchronous queue for Layer 2 processing.
- **Dependencies:** Meta WhatsApp Cloud API, message queue/worker system.
- **Acceptance Criteria:** Receives and acknowledges text, voice, and image payloads reliably with zero duplicate order triggers.

### Module 2: Multimodal AI Brain (Layer 2 — Indian Input Processing)
- **Purpose:** Convert unstructured, multilingual Indian business inputs into validated order actions.
- **Features:**
  - *Voice & Audio Transcription:* Route WhatsApp `.ogg` voice notes through OpenAI Whisper, Sarvam AI, or Bhashini to transcribe Hindi, Hinglish, and regional dialects into clean text.
  - *Image/Document Parsing:* Route photos of handwritten order lists or printed bills through GPT-4o or Gemini Vision with **strict JSON schema output** to extract item names, quantities, units, and prices.
  - *Business Guardrails & Orchestration:* Use LangGraph (or a custom state machine) connected to **`pgvector`** (PostgreSQL) to manage multi-turn conversations and enforce verified catalog/policy grounding.
- **Error Conditions:** Low-confidence transcription, blurry/unreadable handwritten image, unmapped SKU, or upstream AI API timeout.
- **Acceptance Criteria:** Outputs valid schema-compliant JSON for legible bills/lists and refuses to quote unverified prices.

### Module 3: Legacy & Local Software Bridge (Layer 3 — Two-Way TallyPrime Sync Agent)
- **Purpose:** Provide **two-way synchronization** between the cloud platform and offline Windows PCs running **TallyPrime** (MVP priority; Busy and Marg ERP connectors scheduled for subsequent phases).
- **Features:**
  - Lightweight background Windows service written in **Python or C#**.
  - **Inbound Sync (ERP → Cloud, every 5 minutes):** Reads Tally XML/ODBC data to push stock levels, customer credit limits, ledger balances, and PDF invoices to the cloud backend.
  - **Outbound Write-Back (Cloud → ERP):** Pulls approved/confirmed orders from the cloud queue and creates **Sales Orders / Vouchers directly inside TallyPrime** via Tally XML API, returning the Tally voucher reference ID and sync status back to the cloud.
- **Validation & Safety:** Write-backs must be idempotent (keyed by cloud `order_id` to prevent duplicate vouchers in TallyPrime) and strictly gated so orders in `Pending Approval` state are **never** written back until approved.
- **Error Conditions:** Local internet outage, TallyPrime closed/unresponsive, invalid ledger/item mapping, XML validation rejection, authentication token expiry.
- **Acceptance Criteria:** Silently installs and auto-restarts on Windows reboot; queues both inbound deltas and outbound write-backs automatically during outages and reconciles on recovery with zero duplicate vouchers.

### Module 4: Custom Companion Mobile App (Layer 4 — React Native)
- **Purpose:** Operational visibility, credit-limit approvals, and task execution for internal staff and channel partners.
- **Features:**
  - Modular white-label **React Native** codebase supporting client-specific branding.
  - Role-based logins (Manager/Admin, Field Sales Rep, Delivery Rider, Retail Dealer).
  - Real-time push notifications (FCM/APNs) and automatic actionable task creation immediately upon WhatsApp AI order confirmation—including **Pending Approval tasks** when a customer exceeds their credit limit.
  - Live sync status indicator showing whether a confirmed order has been written back to TallyPrime.
- **Acceptance Criteria:** Confirmed WhatsApp orders and over-limit pending-approval orders appear as actionable tasks with push alerts inside the appropriate staff role’s app within seconds.

## 3.2 Non-Functional Requirements

- **Performance:** Webhook ingestion should acknowledge Meta requests in under 2 seconds; standard text responses should return within ~3–5 seconds (voice/image latency depends on upstream AI APIs).
- **Scalability:** Multi-tenant architecture isolating each SME’s `pgvector` embeddings, catalog, WhatsApp credentials, and ERP sync tokens.
- **Availability:** Cloud services (Layers 1, 2, backend APIs) target high uptime with graceful degradation if a client’s local Windows PC (Layer 3) goes offline.
- **Reliability:** Idempotent webhook handling, idempotent TallyPrime voucher write-back, offline sync queueing on Windows Agent, and retry mechanisms for outbound notifications.
- **Security:** TLS/HTTPS encryption in transit, token-based device authentication for the Windows Sync Agent, RBAC on mobile app, and Meta webhook signature verification.
- **Maintainability:** Unified Python backend across Layer 1 & Layer 2; modular separation across all 4 layers with version-controlled migrations and white-label React Native configuration.

## 3.3 User Experience Requirements

- **WhatsApp Interface:** Clear, concise conversational prompts in the customer’s preferred language/script; explicit confirmation summary before finalizing any order; clear status notice if routed for credit approval.
- **Mobile App:** Clean role-specific dashboards, one-tap Approve/Reject actions for pending-approval credit tasks, clear Tally write-back status badges, loading/empty/error states, and offline-friendly PDF invoice viewing.

---

# 4. TECHNICAL ARCHITECTURE

## 4.1 Technology Selection

| Layer | Component | Selected Stack | Reasoning |
| :--- | :--- | :--- | :--- |
| **Layer 1** | Messaging Gateway | **Python (FastAPI)** + Meta Cloud API | Unified Python ecosystem with Layer 2 AI stack; fast async webhook handling; avoids BSP monthly markups. |
| **Layer 2** | Voice Transcription | OpenAI Whisper / Sarvam AI / Bhashini | Accurate handling of Hindi, Hinglish, and regional Indian dialects. |
| **Layer 2** | Vision / Doc Parsing | GPT-4o / Gemini Vision | Strong OCR/understanding of handwritten slips with strict JSON schema output. |
| **Layer 2** | Orchestration & RAG | LangGraph (or custom state machine) + **`pgvector`** | Deterministic state management; consolidated PostgreSQL database reduces infrastructure cost and simplifies transactional joins with catalog/order tables. |
| **Layer 3** | Windows Sync Agent | Python or C# (Windows Service) | Lightweight native background execution; **two-way TallyPrime XML/ODBC** access (MVP). |
| **Layer 4** | Companion Mobile App | **React Native** | Cross-platform white-label modularity for iOS and Android with shared JS/TS ecosystem. |

## 4.2 Architecture Design

An **event-driven, modular 4-layer architecture**:
1. **Ingestion Layer (Cloud — FastAPI):** Meta WhatsApp Cloud API webhooks enqueue incoming events.
2. **AI Processing Layer (Cloud — Python):** Asynchronous workers execute speech-to-text, vision parsing, `pgvector` RAG lookup, credit-limit evaluation, and LLM state transitions.
3. **Edge Two-Way Sync Layer (On-Premise):** Windows Sync Agent polls **TallyPrime** every 5 minutes to push deltas/PDFs to the cloud **and** pulls approved orders to write back Sales Orders/Vouchers into TallyPrime.
4. **Presentation Layer (Mobile — React Native):** Cross-platform app consumes REST/WebSocket APIs and receives FCM/APNs push notifications.

## 4.3 Architecture Documentation

Maintain diagrams for:
- 4-Layer System Architecture
- Webhook-to-Mobile-Task-to-Tally-Write-Back Data Flow
- PostgreSQL + `pgvector` Multi-Tenant Schema
- Windows Sync Agent Auth, Two-Way Queue & Idempotency Flow
- RBAC & Push Notification Routing

## 4.4 Scalability

- Stateless Layer 1 FastAPI webhook servers behind a load balancer.
- Queue-based async workers for Layer 2 AI calls to prevent blocking.
- Tenant-scoped HNSW/IVFFlat indexes in `pgvector`.
- Delta-only inbound sync and batched outbound voucher write-backs for Layer 3 to minimize bandwidth and lock contention in TallyPrime.

---

# 5. DATABASE & DATA MANAGEMENT

## 5.1 Database Design

Core PostgreSQL + `pgvector` entities (all scoped by `tenant_id` for multi-tenancy):
- `tenants` (SME config, WhatsApp credentials reference, sync settings, ERP type)
- `users` & `roles` (RBAC for Admin/Approver, Field Sales, Delivery Rider, Retail Dealer)
- `customers` (WhatsApp phone, Tally ledger ID/name, credit limit, current balance)
- `catalog_items` (SKU, Tally stock item name, price, unit, stock level, `vector` embedding column via `pgvector`)
- `orders` & `order_items` (source channel, raw input reference, structured JSON, status including `pending_approval`, `tally_voucher_id`, `erp_sync_status`)
- `invoices` (metadata and object storage link to synced PDF invoices)
- `tasks` (task type e.g. `credit_approval` / `dispatch` / `delivery`, assigned staff role/user, order link, status, proof of delivery)
- `webhook_events` (idempotency log, signature validation status)
- `sync_logs` (agent heartbeat, sync direction `inbound`/`outbound`, timestamp, records synced, error state)

## 5.2 Data Integrity

- Unique constraints on Meta message IDs to enforce webhook idempotency.
- Unique external reference IDs sent to TallyPrime XML to prevent duplicate voucher creation during retries.
- Foreign key enforcement between orders, customers, and tasks.
- Transactional updates in PostgreSQL when converting a confirmed WhatsApp draft into an active order, mobile task, and outbound Tally write-back job.

## 5.3 Data Management

- **Data Ownership:** Each SME tenant owns their customer, catalog, order, and invoice data.
- **Sensitive Data Classification:** WhatsApp media/voice notes, customer financial ledgers, and credit limits must be encrypted in transit and access-controlled.
- **Retention & Backup:** Automated PostgreSQL backups; configurable retention policy for raw WhatsApp audio/image files.

## 5.4 Database Changes

All schema changes (including `pgvector` migrations) must be version-controlled through migrations; no manual production schema edits.

---

# 6. API & THIRD-PARTY INTEGRATIONS

## 6.1 API Development

- Consistent REST endpoints in **FastAPI** (versioned, e.g., `/api/v1/...`) for React Native mobile app, admin config, and Layer 3 Windows Sync Agent inbound/outbound sync.
- Standard pagination, filtering, rate limiting, and structured error responses.
- Separate authentication mechanisms: JWT/OAuth for mobile app users; scoped revocable device tokens for Layer 3 Windows Sync Agents.

## 6.2 Third-Party Integrations

Verify latest official docs, pricing, and limits prior to implementation for:
- **Meta WhatsApp Cloud API** (templates, session window rules, media download TTL)
- **OpenAI Whisper / Sarvam AI / Bhashini** (audio format `.ogg` support, dialect coverage, per-minute cost)
- **GPT-4o / Gemini Vision** (structured JSON output support, token limits, latency)
- **TallyPrime XML/ODBC** (local port access, Sales Order / Voucher XML schema variations across TallyPrime releases; Busy/Marg deferred to post-MVP)
- **FCM / APNs** (push notification delivery)

## 6.3 Integration Reliability

- Validate Meta `X-Hub-Signature-256` on all webhooks.
- Implement idempotency, exponential backoff retries (where safe), and request tracing across Layer 1 → Layer 2 → Layer 4 → Layer 3 write-back.
- Implement offline local queueing inside the Windows Sync Agent for both inbound reads and outbound TallyPrime write-backs.

---

# 7. SECURITY & COMPLIANCE

- **Authentication & Authorization:** Role-based access control (RBAC) for React Native mobile users (restricting credit-approval actions strictly to authorized roles); device-specific revocable tokens for Layer 3 Sync Agents.
- **Webhook & API Security:** Signature verification (`X-Hub-Signature-256`), input validation, rate limiting, SQL injection prevention, and secure media handling.
- **Encryption:** HTTPS/TLS for all API and ERP sync traffic; encryption at rest for stored credentials, tokens, and PDF invoices.
- **Secrets Management:** Never hardcode Meta tokens, AI API keys, or ERP credentials in source control.
- **Compliance:** Account for applicable Indian data protection and privacy guidelines (e.g., DPDP Act considerations for customer phone numbers, voice notes, and invoice records) and Meta WhatsApp Business Messaging Policies.

---

# 8. DEVELOPMENT STANDARDS

- **Code Quality:** Modular, readable, testable, production-oriented code aligned with SOLID, DRY, KISS, and Separation of Concerns.
- **Configuration Management:** Use environment variables and secure secret managers; support client-specific React Native branding via configuration rather than forked codebases.
- **Error Handling & Logging:** Centralized structured logging across FastAPI webhook ingestion, AI orchestration, two-way TallyPrime sync, and mobile APIs—never logging access tokens, secrets, or unnecessary sensitive payloads.

---

# 9. AI-ASSISTED DEVELOPMENT WORKFLOW

Follow the controlled 8-phase lifecycle:
1. **Phase 1 — Requirement Analysis:** Confirm TallyPrime release versions, regional dialects, and tax/rounding rules. (*Deliverable: Requirement Analysis Document*)
2. **Phase 2 — Solution Planning:** Finalize FastAPI service layout, PostgreSQL + `pgvector` schema, React Native white-label structure, and Tally XML write-back templates. (*Deliverable: Solution Design Document*)
3. **Phase 3 — Development Planning:** Break into Layer 1, Layer 2, Layer 3 (TallyPrime two-way), and Layer 4 sprint tasks with acceptance criteria. (*Deliverable: Development Plan*)
4. **Phase 4 — Implementation:** Build one logical layer/module at a time with automated tests.
5. **Phase 5 — Testing & Verification:** Unit, integration, webhook replay, AI accuracy, credit-limit approval flow, and TallyPrime two-way sync tests.
6. **Phase 6 — Code Review:** Security, business rule compliance, error handling, and cost review.
7. **Phase 7 — Deployment:** Cloud deployment, CI/CD, Windows Agent installer packaging, and React Native app store builds.
8. **Phase 8 — Documentation & Handover:** Setup, TallyPrime connector guides, API docs, and known limitations.

---

# 10. TESTING STRATEGY

## 10.1 Testing Requirements

- **Layer 1 (FastAPI):** Webhook signature rejection, duplicate/retried message idempotency, malformed payload handling.
- **Layer 2 (AI + `pgvector`):** Accuracy tests on Hindi/Hinglish `.ogg` voice notes, handwritten/low-light order photos, strict JSON schema adherence, and adversarial tests ensuring AI refuses to invent prices.
- **Layer 3 (TallyPrime Two-Way):** XML/ODBC read accuracy, 5-minute sync cadence, idempotent Sales Order/Voucher write-back (no duplicates on retry), rejection of `pending_approval` orders from write-back, network drop/recovery queueing, Windows service auto-restart.
- **Layer 4 (React Native):** Role-based permission isolation (Approver vs Sales Rep vs Rider vs Dealer), pending-approval task Approve/Reject workflow, push notification latency, task state transitions.

## 10.2 Test Data

- Use anonymized real-world samples of handwritten Indian order lists, Hinglish voice notes, and a sandbox TallyPrime company file for testing; never use synthetic fallback data in production.

## 10.3 Test Completion

A module is only complete when all defined acceptance criteria and verification tests pass.

---

# 11. DEVOPS & DEPLOYMENT

- Environments: Development, Testing, Staging, Production.
- Containerized cloud services (FastAPI Layer 1, Python Layer 2 workers, PostgreSQL + `pgvector`) with CI/CD pipelines.
- Packaged Windows installer for the Layer 3 TallyPrime Sync Agent with silent install and auto-update support.
- Automated build pipelines for white-label React Native mobile releases.
- Monitoring & Alerting: Track webhook failure rates, AI API latency/cost spikes, failed TallyPrime write-backs, and stale ERP sync agents (no heartbeat >15 minutes).

---

# 12. PERFORMANCE & OPTIMIZATION

- Measure webhook acknowledgment time (<2s target), AI end-to-end turnaround, `pgvector` query latency, inbound sync payload sizes, and TallyPrime XML write-back duration.
- Optimize based on real telemetry; use delta-sync for TallyPrime inbound reads and non-blocking async queueing for outbound voucher creation.

---

# 13. COST & COMMERCIAL VIABILITY

- **Cost Savings:** Direct Meta Cloud API integration eliminates third-party BSP monthly markups; consolidating vector search into PostgreSQL (`pgvector`) avoids separate vector DB hosting costs.
- **Variable Cost Monitoring:** Track per-order AI costs (Whisper/Sarvam transcription minutes + GPT-4o/Gemini Vision tokens + LLM orchestrator tokens) and optimize routing.
- **Vendor Lock-in Mitigation:** Keep transcription (Whisper/Sarvam/Bhashini) and vision/LLM providers behind clean adapter interfaces.

---

# 14. DOCUMENTATION & CHANGE MANAGEMENT

Record all changes to:
- TallyPrime XML inbound/outbound mappings (and future Busy/Marg adapters)
- Strict JSON extraction schemas
- Catalog/`pgvector` RAG grounding rules
- Credit-limit approval workflow rules
- API contracts and database migrations
- Security and Meta policy updates

---

# 15. ASSUMPTIONS, RISKS & OPEN QUESTIONS

## Assumptions
- MVP SMEs operate **TallyPrime** on a Windows PC with internet access for periodic syncing and XML port access enabled.
- Each SME tenant can complete Meta Business verification to obtain direct WhatsApp Cloud API credentials.

## Risks
- **AI Accuracy Risk:** Poor lighting, messy handwriting, or heavy background noise in voice notes may degrade extraction accuracy.
- **TallyPrime Write-Back Risk:** Unmatched ledger/stock item names, locked TallyPrime data files, or schema differences across TallyPrime versions may cause voucher write-back failures.
- **ERP Availability Risk:** If a client turns off their office Windows PC, live stock/credit data become stale and outbound write-backs are delayed.
- **Cost Risk:** High volumes of unoptimized voice/vision API calls could inflate per-order unit costs.

## Open Questions
- Which exact TallyPrime voucher type should be created on write-back in v1 (e.g., **Sales Order** only vs. **Sales Invoice**)?
- Which specific staff roles in the React Native app are authorized to approve/reject `pending_approval` credit-limit tasks?
- What are the exact GST/tax rounding rules and partial fulfillment policies when stock is lower than requested quantity?
- Which STT provider should be primary for MVP (OpenAI Whisper vs. Sarvam AI vs. Bhashini)?

---

# 16. PROJECT COMPLETION CRITERIA

The project can be declared complete only when:
1. All 4 layers (FastAPI WhatsApp Gateway, Multimodal AI Brain + `pgvector`, Two-Way TallyPrime Windows Sync Agent, React Native Companion Mobile App) are implemented and integrated.
2. Business rules (verified pricing, credit-limit `pending_approval` task creation, gated TallyPrime write-back, stale-sync handling) are verified.
3. Acceptance criteria are satisfied across all user roles.
4. Automated tests (unit, integration, webhook, AI schema, two-way TallyPrime sync) pass.
5. Critical defects are resolved and security requirements are verified.
6. Documentation, Windows installer, and deployment procedures are validated.

---

# 17. CONTINUOUS IMPROVEMENT

- Periodically review AI extraction error logs to fine-tune prompts and Hindi/Hinglish glossary terms.
- Monitor per-tenant AI token spend and tune model routing to reduce operational costs.
- Prepare adapter roadmap for Busy and Marg ERP following TallyPrime MVP stabilization.
- Keep Meta Cloud API versions, AI SDKs, FastAPI, PostgreSQL/`pgvector`, and React Native dependencies updated.

---

# 18. FINAL DEVELOPMENT PRINCIPLE

The AI development agent must behave as an experienced software architect, business analyst, senior developer, QA engineer, and DevOps engineer—prioritizing verified business accuracy, strict catalog grounding, safe two-way TallyPrime write-back, production-ready security, and the simplest architecture that satisfies the 4-layer platform requirements.

**Primary objective: Deliver correct, secure, maintainable and commercially viable software with maximum development efficiency and minimum avoidable rework.**