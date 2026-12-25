# API integrations: TODO before go-live

Everything outside this codebase that must be set up or built before the system can run in
production. Platform items are done once; per-client items are done for every tenant.
Setting names are environment variables in the backend `.env` unless marked otherwise.

Legend: **[setup]** an account, key or console step · **[build]** code still to write ·
**[verify]** exists in code but not yet tested against the real service.

## 1. Meta WhatsApp Cloud API (core: no orders without it)

Platform (once):
- [ ] **[setup]** Create a Meta Business account and a Meta app with the WhatsApp product.
- [ ] **[setup]** Complete Meta business verification (needed for production sending limits).
- [ ] **[setup]** Decide who owns the app: one Gunina app for all clients (recommended), or each
      client's own app. The backend supports both: credentials are stored per tenant.
- [ ] **[setup]** Pick a Graph API version and set `META_GRAPH_API_VERSION` (default `v22.0`).

Per client:
- [ ] **[setup]** Register the client's WhatsApp business number and display name; note its
      **Phone number ID**.
- [ ] **[setup]** Create a **permanent System User access token** with
      `whatsapp_business_messaging` and `whatsapp_business_management`. Temporary 24-hour tokens
      will stop the bot overnight.
- [ ] **[setup]** Choose a webhook **verify token** and copy the app's **App secret**.
- [ ] **[setup]** Save all four in the admin console (*WhatsApp → Connection*; stored encrypted).
- [ ] **[setup]** In the Meta app, set the webhook callback URL to
      `https://<api-domain>/api/v1/webhooks/whatsapp/<tenant_slug>`, verify it, and subscribe
      to the **messages** field.
- [ ] **[setup]** Create and get approval for the order-update template
      (see [WHATSAPP_ORDER_UPDATE_TEMPLATE.md](WHATSAPP_ORDER_UPDATE_TEMPLATE.md)), then save it
      in the admin console (*WhatsApp → Order update template*). Without it, updates sent more than 24h after
      the customer's last message are skipped (and logged).
- [ ] **[verify]** End to end with a real phone: text, voice note, image, Confirm / Edit /
      Cancel buttons and the menu (Android and iPhone), credit approval, a bill PDF arriving,
      and the approval message after 24h (template path).

## 2. Google Gemini (order extraction and catalog search)

- [ ] **[setup]** Create a Google AI Studio / Cloud project with billing; create an API key and
      set `GEMINI_API_KEY`.
- [ ] **[setup]** Confirm the models are available on that key: `GEMINI_LLM_MODEL`
      (default `gemini-2.5-flash`) and `GEMINI_EMBEDDING_MODEL` (default `gemini-embedding-001`,
      768 dimensions to match `EMBEDDING_DIMENSION`).
- [ ] **[setup]** Raise rate limits / quota for expected message volume; set a billing alert.
- [ ] **[verify]** After the first catalog sync, check that embeddings are filled for every item.
      Without them only exact SKU or name matches work, so most typed orders can't be matched.
- [ ] **[verify]** Extraction accuracy on real Hindi / Hinglish / regional order messages,
      including draft edits ("ghee 5 kar do"), balance and bill questions and the `language`
      field used for Hinglish replies; tune `AI_MIN_CONFIDENCE` if needed.

## 3. Sarvam AI (voice notes to text)

- [ ] **[setup]** Create a Sarvam account and API key; set `SARVAM_API_KEY`.
      Without it, every voice note fails: the customer gets a fallback reply and an
      escalation task goes to their rep.
- [ ] **[verify]** `SARVAM_STT_MODEL` (default `saaras:v4`) and `SARVAM_STT_MODE`
      (default `codemix`) against real customer voice notes; check the audio formats WhatsApp
      sends (OGG/Opus) are accepted.

## 4. Push notifications (Expo, for the mobile app)

- [ ] **[setup]** Create an Expo account and EAS project; set `EXPO_PUBLIC_EAS_PROJECT_ID`
      for the mobile build. Without it the app gets no push token.
- [ ] **[setup]** Android: create a Firebase project, add the app, and upload the FCM V1
      service-account key to EAS (`eas credentials`).
- [ ] **[setup]** iOS: Apple Developer account and an APNs key uploaded to EAS.
- [ ] **[build]** Optional hardening: enable Expo's "enhanced push security" and send an access
      token from the backend (`push_service.py` currently sends without one).
- [ ] **[build]** Handle Expo push **receipts** to remove dead device tokens (today only the
      immediate send response is checked).
- [ ] **[verify]** Push on a real Android and iOS device: new order, credit approval,
      escalation, agent offline.

## 5. Media and invoice storage

- [ ] **[build]** Add a cloud storage backend (S3, GCS or Azure Blob) behind the
      `MediaStorage` interface. Only `MEDIA_STORAGE_BACKEND=local` exists today, which loses files
      when a container is replaced and can't be shared by several API/worker instances.
- [ ] **[setup]** Create the bucket (private), credentials, and a retention / lifecycle rule for
      voice notes and images.
- [x] **[build]** Invoice PDFs: the cloud generates a "bill copy" from the item and charge
      lines the sync agent sends (`backend/app/services/bill_pdf.py`). An uploaded PDF
      (`pdf_base64`) still takes priority.

## 6. TallyPrime (via the sync agent)

Per client (see [TALLY_SYNC_AGENT_SETUP.md](TALLY_SYNC_AGENT_SETUP.md)):
- [ ] **[setup]** Turn on Tally's connectivity server (port 9000) and Order Processing.
- [ ] **[setup]** Mobile numbers, credit limits and standard selling rates in Tally masters.
- [ ] **[setup]** Provision an agent token and install the Windows service. Use the current
      agent: it sends the invoice lines that bill copies are built from.
- [ ] **[verify]** **Sales invoice export against a live TallyPrime**: the date range and the
      "sales, not cancelled" filter have only been tested with sample XML.
- [ ] **[verify]** Sales Order import on the client's TallyPrime release (GST, godown, units).
- [ ] **[verify]** Bill copies against Tally's printout for a few real bills (one with a
      discount, one with freight): item lines, charges and total.
- [x] **[build]** Items and customers deleted in Tally are deactivated in Gunina; a new
      ledger can take a deleted ledger's mobile number.

## 7. Infrastructure services

- [ ] **[setup]** PostgreSQL 15+ with the **pgvector** extension; set `DATABASE_URL`; run
      `alembic upgrade head`; set up daily backups.
- [ ] **[setup]** Redis (managed or self-hosted) for the job queue and shared rate limits; set
      `REDIS_URL` and keep `RATE_LIMIT_BACKEND=redis`. Run the ARQ worker as its own process.
- [ ] **[setup]** Generate strong `JWT_SECRET_KEY` and `SECRETS_ENCRYPTION_KEY` (32+ chars,
      kept in a secrets manager). Changing the encryption key later makes stored WhatsApp
      credentials unreadable.
- [ ] **[setup]** Public HTTPS domain for the API (Meta webhooks require HTTPS); set
      `TRUSTED_PROXIES` to the load balancer's addresses so rate limits see real client IPs.
- [ ] **[setup]** Mobile build: set `EXPO_PUBLIC_API_BASE_URL` to the production API.
- [x] **[build]** Error tracking: optional Sentry for the API and worker (`SENTRY_DSN`; no
      request bodies, headers, query strings or local variables are sent).
- [ ] **[setup]** Create the Sentry project and set `SENTRY_DSN`; add an external uptime check
      on `https://<domain>/health` and alerts on `GET /api/v1/admin/health-summary`.

## Suggested order

1. Infrastructure (7) and storage (5)
2. Gemini (2) and Sarvam (3)
3. WhatsApp for one pilot client (1)
4. Tally agent at the pilot client (6)
5. Push (4)
6. Pilot go-live checks, then the next clients
