# TODO: MVP

What is left before a first pilot client can go live. External accounts and keys are tracked
in [docs/INTEGRATIONS_TODO.md](docs/INTEGRATIONS_TODO.md); this list is the product and code
work. Status as of the `feat/mvp-pilot-readiness` branch (2026-12-23).

## P0: blockers for the pilot

- [ ] **Merge the PR stack (#1 → #5) into `main`.** `main` still has the critical order,
      sync and authorization bugs fixed in #1.
- [x] **Tenant onboarding command.** `python -m app.cli create-tenant` creates the tenant and
      its first admin (password prompted, or generated and shown once) and prints next steps.
- [ ] **Live Tally test** at the pilot client: Sales Order import (GST, godown, units) and the
      sales invoice export (date range and filter are only tested with sample XML).
- [ ] **Live WhatsApp test** with a real phone: text, voice note, image, CONFIRM / CANCEL,
      credit approval, fulfilment updates, and the template path after 24h.
- [ ] **Mobile app builds.** Done: `eas.json` (preview APK + production profiles), bundle IDs
      from env. Still to do: create the EAS project, set `EXPO_PUBLIC_EAS_PROJECT_ID` and the
      real API URLs in `eas.json`, upload FCM and APNs keys, distribute to pilot staff.
- [ ] **Single-server production setup.** Done: Caddy TLS profile, trusted-proxy wiring with
      fixed addresses, `deploy/backup.sh`. Still to do: a server, a domain pointing at it, and
      a daily cron for the backup with an off-server copy.

## P1: needed during the pilot

- [x] **"Where is my order?"** The bot lists the customer's 3 latest orders from the last 30
      days with their status.
- [x] **Cancel a confirmed order.** Admins and managers cancel from the console with a reason;
      the customer is told, open tasks close, and an order already in Tally (or written there
      while being cancelled) is flagged "Cancel in Tally" until staff confirm. Cancelling in
      Tally itself is still manual.
- [x] **Admin console** (`admin-web/`, light theme): overview, approvals, orders (cancel,
      requeue, Tally cancellations), customers with rep assignment, users, WhatsApp connection
      and template, sync agent tokens, credit settings.
- [ ] **Customer list and rep assignment in the mobile app.** Available in the admin console;
      a mobile screen is optional.
- [x] **CI.** `.github/workflows/ci.yml` (backend with pgvector Postgres, sync agent, mobile,
      admin console). First real run happens on the PR.
- [ ] **Monitoring.** Done: optional Sentry for API and worker (`SENTRY_DSN`, no bodies,
      headers, query strings or variables sent). Still to do: create the Sentry project and an
      external uptime check on `https://<domain>/health`.
- [x] **Buttons and welcome menu.** Order summaries carry Confirm / Edit / Cancel buttons tied
      to that draft (a stale or repeated tap never places an order); "hi", "menu" etc. and
      unclear messages open a menu: Place an order, Repeat last order, My orders, Talk to our
      team. Taps are handled without the AI; typed CONFIRM / CANCEL still work.
- [x] **Edit a draft in place.** "Ghee 5 kar do", "oil hatao", "2 aur sugar" (typed or a
      voice note) change just those lines and re-price from Tally; a change that can't be
      applied leaves the draft as it was. A complete new list still replaces the draft.
- [x] **Hinglish replies.** Every bot message is in English or Hinglish. The language is
      detected from the customer's messages (Devanagari or Gemini's `language` field) and
      remembered; the customer switches with "Hindi" / "English" or the menu's Language row,
      and staff can fix it on the console's Customers page. A choice is never overridden by
      detection.
- [x] **Balance and bills on WhatsApp.** "Kitna baaki hai" / the menu's My balance shows the
      Tally outstanding, orders not billed yet and when Tally was last read. "Last bill bhejo"
      / My bills lists the 5 latest bills (or the one asked for by number) and sends its PDF
      when one has been uploaded. Most bills have no PDF until the P2 invoice PDF item is done.
- [ ] **Check edits with real Gemini output** in the pilot: whether Hinglish edits come back
      as `modify_order` rather than a new list (the prompt asks for it; tests use a stub).
- [x] **WhatsApp opt-out.** STOP / UNSUBSCRIBE opts out of order updates (START opts back in);
      skipped updates are logged with the reason.
- [x] **Surface template failures.** Health summary and the console overview show failed and
      skipped customer updates in the last 24h with the latest reason.

- [ ] **Confirm TallyPrime cloud support** before onboarding a client on Tally's cloud
      products. Ask Tally or a Tally partner: on TallyPrime on AWS and on TallyPrime Cloud
      Access, can a customer's Windows service on the hosted machine reach TallyPrime's HTTP
      port 9000? If yes, the agent works unchanged. Tally on a hosting provider's Windows
      server already works if the agent can be installed there (see the setup guide's
      "Tally in the cloud" section).

## P2: after the MVP

- [ ] **Cloud media storage** (S3 / GCS) behind `MediaStorage`, needed for more than one API or
      worker server.
- [x] **Invoice PDFs.** The sync agent now sends each bill's item and charge lines; the cloud
      generates a "bill copy" PDF from them (marked as not the tax invoice, total = Tally's)
      for WhatsApp and the app. An uploaded PDF (`pdf_base64`) still takes priority. Bills
      synced before the agent update get lines on the next sync within the lookback window.
- [ ] **Bill copy details:** distributor address and GSTIN, customer GSTIN and HSN codes
      (not synced today), and a Unicode font for Devanagari item names (shown as "?").
- [ ] **Deleted items and customers in Tally:** deactivate them in Gunina.
- [ ] **Partial and cancelled invoices:** adjust credit exposure instead of treating one invoice
      as covering the whole order for good.
- [ ] **Hinglish order-update template.** Updates sent after the 24h window use the tenant's
      one approved template and its language. A Hinglish customer still gets the English
      template; register a Hinglish template with Meta and pick it per customer.
- [ ] **Editable bot replies per tenant.** All texts are in `backend/app/services/bot_text.py`
      (English and Hinglish); a tenant can't change them yet.
- [ ] **Customer self-registration** for WhatsApp numbers not yet in Tally (today they are
      turned away).
- [ ] **Push receipts:** remove dead Expo device tokens.
- [ ] **Remote connection for TallyPrime Cloud Access** (only if a client needs it and Tally
      confirms the agent can't run there): point the agent at a tunnel to TallyPrime's port 9000
      (`TALLY_XML_URL` already accepts any URL; the agent would also need to send a credential),
      with a gateway in front that authenticates the agent, allows only the requests it sends (exports, Sales Order import) and blocks other
      writes and embedded TDL, following Tally's tunnel and WebSocket integration guidance.
      Several days of work plus a security review.
