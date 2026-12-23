# TODO: MVP

What is left before a first pilot client can go live. External accounts and keys are tracked
in [docs/INTEGRATIONS_TODO.md](docs/INTEGRATIONS_TODO.md); this list is the product and code
work. Status as of PR #5 (2026-12-23).

## P0: blockers for the pilot

- [ ] **Merge the PR stack (#1 → #5) into `main`.** `main` still has the critical order,
      sync and authorization bugs fixed in #1.
- [ ] **Tenant onboarding command.** There is no endpoint or script to create a tenant and its
      first admin; every admin endpoint needs an existing admin. Add a CLI
      (`python -m app.cli create-tenant --slug --name --admin-email`) that also prints next steps.
- [ ] **Live Tally test** at the pilot client: Sales Order import (GST, godown, units) and the
      sales invoice export (date range and filter are only tested with sample XML).
- [ ] **Live WhatsApp test** with a real phone: text, voice note, image, CONFIRM / CANCEL,
      credit approval, fulfilment updates, and the template path after 24h.
- [ ] **Mobile app builds.** Add `eas.json` (internal + production profiles), set
      `EXPO_PUBLIC_EAS_PROJECT_ID` and `EXPO_PUBLIC_API_BASE_URL`, upload FCM and APNs keys,
      and distribute to pilot staff.
- [ ] **Single-server production setup:** HTTPS reverse proxy in front of the Docker stack,
      `TRUSTED_PROXIES`, and backups of the `pgdata` and `media` volumes.

## P1: needed during the pilot

- [ ] **"Where is my order?"** Add an order-status intent so the bot answers with the latest
      order's status instead of treating it as unclear and escalating.
- [ ] **Cancel a confirmed order.** Today CANCEL only discards a draft. Add a staff endpoint and
      app action that cancels the order, tells the customer, and flags the Tally Sales Order
      for cancellation.
- [ ] **Admin setup without raw API calls.** WhatsApp config, template, users, sync agent
      tokens, credit settings and rep assignment are API-only. For the pilot, a documented
      script or `/docs` walkthrough for Gunina staff; later a small admin web page.
- [ ] **Customer list and rep assignment in the app.** `PUT /customers/{id}/sales-rep` exists
      but no screen uses it.
- [ ] **CI.** GitHub Actions running backend (with Postgres + pgvector), sync agent and mobile
      tests, ruff, tsc and `alembic check` on every PR.
- [ ] **Monitoring.** Error tracking (e.g. Sentry) for API and worker; uptime check on
      `/health`; alert on `GET /api/v1/admin/health-summary` problems.
- [ ] **WhatsApp opt-out.** Handle STOP / unsubscribe: mark the customer opted out and never
      send them templates.
- [ ] **Surface template failures.** A wrong or unapproved template name only writes
      `customer.order_update_failed` to the audit log; show it to admins (health summary or
      push).

## P2: after the MVP

- [ ] **Cloud media storage** (S3 / GCS) behind `MediaStorage`, needed for more than one API or
      worker server.
- [ ] **Invoice PDFs:** print from Tally on the client PC, or generate in the cloud from synced
      data. The cloud already accepts `pdf_base64`.
- [ ] **Deleted items and customers in Tally:** deactivate them in Gunina.
- [ ] **Partial and cancelled invoices:** adjust credit exposure instead of treating one invoice
      as covering the whole order for good.
- [ ] **Editable, multilingual bot replies** per tenant (today fixed English strings in code).
- [ ] **Customer self-registration** for WhatsApp numbers not yet in Tally (today they are
      turned away).
- [ ] **Push receipts:** remove dead Expo device tokens.
