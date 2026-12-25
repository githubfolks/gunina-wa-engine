# Go-live runbook: first pilot client

The order to take a pilot client live on one server, from an empty machine to signed-off
checks. Each step links to the detailed guide; this page is the sequence and what "done"
means. Accounts and keys are listed in [INTEGRATIONS_TODO.md](INTEGRATIONS_TODO.md).

Run `python -m app.cli preflight` (step 4) after any change to the server or the tenant: it
reports what is still missing and exits 1 while anything fails.

## 1. Server and domain

- A Linux server with Docker (2 vCPU and 4 GB RAM is plenty for a pilot), ports 80 and 443
  open, and a DNS name pointing at it, e.g. `orders.example.com`.
- Clone the repo to `/srv/gunina` and create `.env` from `.env.example`:
  - `APP_ENV=production`, `APP_DEBUG=false`
  - `JWT_SECRET_KEY`: `openssl rand -hex 32`
  - `SECRETS_ENCRYPTION_KEY`:
    `python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
    Keep a copy in a password manager: losing or changing it makes the stored WhatsApp
    credentials unreadable.
  - `POSTGRES_PASSWORD`: `openssl rand -hex 24`
  - `META_GRAPH_API_BASE_URL=https://graph.facebook.com`; no `WA_SIM_*` lines (those are
    for the simulator only)
  - Media (voice notes, photos, bill PDFs): the default `MEDIA_STORAGE_BACKEND=local` keeps
    them on a Docker volume, which is right for one server. With more than one API or worker
    server, use `MEDIA_STORAGE_BACKEND=s3` and the `S3_*` values (a private bucket on AWS S3,
    Cloudflare R2, Google Cloud Storage or MinIO; see `.env.example`).
- Start it with HTTPS:

  ```bash
  DOMAIN=orders.example.com docker compose --profile tls up -d --build
  ```

  Done when `https://orders.example.com/health` answers and the admin console loads at
  `https://orders.example.com/`.

## 2. AI and monitoring keys

- `GEMINI_API_KEY` (orders, edits, questions) and `SARVAM_API_KEY` (voice notes). Without
  them every order message gets the apology reply.
- `SENTRY_DSN`, plus an external uptime check on `https://<domain>/health`.
- Recreate the API and worker after editing `.env`: `docker compose up -d api worker`.

## 3. Backups

```bash
rclone config        # add a remote for object storage or another host, e.g. "offsite"
crontab -e
30 2 * * * cd /srv/gunina && BACKUP_REMOTE=offsite:gunina-backups deploy/backup.sh /srv/backups >> /var/log/gunina-backup.log 2>&1
```

Done when one backup has run and its two files are on the remote. Do one restore into a
scratch database before the pilot starts (the restore commands are printed by the script).

The script archives the local media volume. With `MEDIA_STORAGE_BACKEND=s3` the media are in
the bucket instead: turn on the bucket's versioning or replication there.

## 4. Tenant

```bash
docker compose run --rm -it api python -m app.cli create-tenant \
  --slug <slug> --name "<Business name>" \
  --admin-email <email> --admin-phone <phone> --admin-name "<Name>"
docker compose exec api python -m app.cli preflight --tenant <slug>
```

Sign in to the console as that admin and add the managers and sales reps.
Under **Tally sync → Bill copy details**, enter the business address and GSTIN printed on
bill copies. **Bot replies** can change any message the bot sends (optional).

## 5. Tally at the client

1. Before visiting: run `sync-agent/devtools/tally_capture.py` against an Educational mode
   TallyPrime with the client's data (or a copy) and replay the captures with the fake
   Tally ([sync-agent/devtools/README.md](../sync-agent/devtools/README.md)). This catches
   export-format surprises before the live test.
2. At the client, follow [TALLY_SYNC_AGENT_SETUP.md](TALLY_SYNC_AGENT_SETUP.md) steps 1–8:
   Tally's connectivity server, Sales Orders, masters, the agent token from the console, the
   agent as a Windows service.
3. Done when preflight shows the agent connected and the catalog and customer counts match
   Tally. Writing an order to Tally (GST, godown, units) is checked in step 7.

## 6. WhatsApp

1. In Meta: the client's number, a permanent System User token, the app secret and a verify
   token ([INTEGRATIONS_TODO.md §1](INTEGRATIONS_TODO.md#1-meta-whatsapp-cloud-api-core-no-orders-without-it)).
2. Save all four on the console's WhatsApp page, then set the webhook to
   `https://<domain>/api/v1/webhooks/whatsapp/<slug>` and subscribe to **messages**.
3. Submit the order-update template and save its name once approved
   ([WHATSAPP_ORDER_UPDATE_TEMPLATE.md](WHATSAPP_ORDER_UPDATE_TEMPLATE.md)).
4. Done when preflight passes for the tenant (a missing template is a warning until it is
   approved) and "hi" from a phone gets the menu.

## 7. Pilot checklist

Run [PILOT_TEST_CHECKLIST.md](PILOT_TEST_CHECKLIST.md) on the live system: the AI checks
that the simulator run couldn't do (see
[the simulator run](pilot-test-runs/2026-12-25-simulator.md)), then every **[real Tally]**
and **[real WhatsApp]** check, on Android and iPhone. Record the run under
`docs/pilot-test-runs/` and fill in the sign-off table.

## 8. Mobile app for staff

1. `cd mobile && eas init`, then set `EXPO_PUBLIC_EAS_PROJECT_ID` in `eas.json` (`build.base.env`).
2. In `eas.json`, set `EXPO_PUBLIC_API_BASE_URL` to `https://<domain>/api/v1` for the
   `preview` and `production` profiles (they still say `example.com`).
3. Upload the FCM V1 key (Android) and APNs key (iOS) with `eas credentials`.
4. `eas build --profile preview --platform android` and share the APK with pilot staff;
   iPhone users need TestFlight (`--profile production`, then `eas submit`).
5. Done when a rep signs in and gets a push for a new order on a real phone.

## 9. Go live

- `preflight` shows no failures, the checklist is signed off, a backup has been restored once.
- Tell the client's customers the WhatsApp number; watch the console's overview and Sentry
  for the first days.
- Updating later: `git pull && docker compose --profile tls up -d --build` (migrations run
  first), then `preflight` again.
