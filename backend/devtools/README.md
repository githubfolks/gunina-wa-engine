# Testing the WhatsApp bot without Meta

`wa_sim` lets you chat with the bot from a terminal. You type as the customer, and the bot's
replies (text, buttons, menus, bill PDFs, templates) print as a chat. No Meta app, phone or
public URL is needed.

It runs two things in one process:

- **The customer's phone.** What you type goes to the backend's webhook in Meta's format,
  signed with the tenant's app secret the way Meta signs it, so the signature check runs too.
- **Meta's Graph API.** A stub on port 9200 receives everything the bot sends. It also serves
  the voice notes and photos you send, so the worker downloads them the way it would from Meta.

The AI services are real: typed orders need the Gemini key, voice notes the Sarvam key. Menu
taps, CONFIRM / CANCEL, STOP / START, language changes and unregistered numbers work without
them. Without keys, an order gets the "Sorry, we couldn't process your message" reply and
an escalation.

## Setup

1. **Point the backend at the stub.** In the root `.env`, for both the API and the worker:
   ```
   META_GRAPH_API_BASE_URL=http://127.0.0.1:9200
   ```
   With Docker, use `http://host.docker.internal:9200` and run the simulator with
   `--host 0.0.0.0 --public-url http://host.docker.internal:9200` (on Linux, also add
   `extra_hosts: ["host.docker.internal:host-gateway"]` to the api and worker services).
   Restart the API and worker. While this is set, real WhatsApp messages are not sent:
   development only.
2. **Configure the tenant's WhatsApp** on the console's **WhatsApp** page:
   - Phone number ID: `100000000000001` (the simulator's default, or pass `--phone-number-id`)
   - Access token: anything of 10 or more characters
   - App secret: anything of 10 or more characters; give the same value to the simulator
   - Verify token: anything of 8 or more characters
3. **Have a customer** with the WhatsApp number you will chat as: synced from Tally (or the
   fake Tally, see `sync-agent/devtools/README.md`) with that number as the ledger's mobile.

## Run

```bash
cd backend
uv run python -m devtools.wa_sim --tenant <slug> --phone 919000000001 \
  --app-secret <app secret> --api http://127.0.0.1:8000
```

Set `--api` to where the API listens (Docker publishes it on `API_PORT`, for example
`http://127.0.0.1:8010`). `WA_SIM_APP_SECRET` can replace `--app-secret`.

```
919000000001 > hi
  bot: Namaste! How can we help you today?
      Tap Menu below, or just send your order as a message, voice note or photo.
        (Menu, tap with /tap N)
        [1] Place an order - Type it, send a voice note or a photo of your list
        [2] Repeat last order - Same items as your last order, at today's rates
        ...
919000000001 > /tap 3
  (tapped My orders)
  bot: I couldn't find any orders from your number in the last 30 days. ...
```

## In the browser

Add `--web` to chat in a browser instead of the terminal (`--phone` becomes optional):

```bash
uv run python -m devtools.wa_sim --web --tenant <slug> --app-secret <app secret> \
  --api http://127.0.0.1:8000 --phone 919000000001
```

Then open http://127.0.0.1:9200/. The page looks like a phone chat:

- Type in the box and press Enter to send as the customer. Change the number at the top to chat
  as someone else (numbers used before are suggested).
- Reply buttons show under the bot's message; a menu opens as a sheet. Tap to send the reply.
  Buttons on older messages still work, for testing "That button is from an earlier order summary".
- **+** attaches a voice note, photo or document; for a photo or document, the text box becomes
  the caption.
- Bill PDFs show as cards that open the file; order-update templates show their name and
  parameters.
- Each message you send shows whether the backend accepted it. Refusals are explained (wrong app
  secret, unknown tenant, phone number ID mismatch), and "typing…" turns into a hint if no reply
  comes within 45 seconds.
- **⋮** delivers the last message again (a Meta retry: it should show "duplicate") or clears
  the chat on the page only.

The page and the Graph API stub share one port, so the backend setup is the same as for the
terminal. With Docker, run with `--host 0.0.0.0 --public-url http://host.docker.internal:9200`
and still open http://127.0.0.1:9200/, or run the simulator inside the stack (next section). Anyone who can reach that port can message the bot as
any customer, so keep the default `--host 127.0.0.1` outside Docker.

## In the Docker stack

`docker-compose.yml` has an optional `wa-sim` service (profile `sim`) that runs the browser
simulator next to the API and worker. It uses the backend image with `backend/devtools` mounted
read-only, so the production image stays free of dev tools. In `.env`:

```
META_GRAPH_API_BASE_URL=http://wa-sim:9200
WA_SIM_TENANT=<tenant slug>
WA_SIM_APP_SECRET=<the tenant's WhatsApp app secret>
# WA_SIM_PORT=9200            host port for the chat page
# WA_SIM_PHONE_NUMBER_ID=...  if the tenant's phone number ID isn't 100000000000001
```

```bash
docker compose --profile sim up -d --build
open http://127.0.0.1:9200/
docker compose logs -f wa-sim
```

Without `--profile sim` the service doesn't start. Remove the `META_GRAPH_API_BASE_URL` line
and recreate the API and worker to send real WhatsApp messages again.

## Commands

| Command | Does |
|---|---|
| any text | Sends it as a message from the customer |
| `/tap N` | Taps option N of the latest buttons or list |
| `/tap N K` | Taps option N of an older one, K back (tests "That button is from an earlier order summary") |
| `/voice FILE` | Sends a voice note (`.ogg`, `.mp3`, `.m4a`...) |
| `/image FILE [caption]` | Sends a photo, e.g. a handwritten order list |
| `/doc FILE [caption]` | Sends a document |
| `/resend` | Delivers the last webhook again, as Meta does on retries: the backend must ignore it |
| `/phone NUMBER` | Switches to another customer number (e.g. an unregistered one) |
| `/wait [SECONDS]` | Waits for messages the bot sends later, e.g. after a manager approves an order |
| `/help`, `/quit` | |

Messages the bot sends while you are not waiting (a staff approval, a cancellation) print as
they arrive. Bill PDFs are saved to `./wa_sim_media/` (`--media-dir`).

## Scripted runs

`--script FILE` runs the file's lines as input, one by one, waiting for the replies to each,
then exits. Lines starting with `#` are skipped. Each run starts with no chat history, so
begin with a message that brings up the buttons you will tap:

```
# menu.txt
hi
/tap 3
STOP
START
```

```bash
uv run python -m devtools.wa_sim --tenant <slug> --phone 919000000001 --script menu.txt
```

## Troubleshooting

| Message | Cause |
|---|---|
| `webhook refused (403)` | `--app-secret` differs from the tenant's app secret |
| `webhook refused (404)` | No active tenant with that `--tenant` slug |
| `webhook refused (503)` | The tenant has no app secret set |
| `the backend ignored the message` | `--phone-number-id` differs from the tenant's phone number ID |
| `no reply within 45s` | The worker isn't running, or `META_GRAPH_API_BASE_URL` doesn't point at the stub for the worker |
| "This WhatsApp number isn't registered with us yet" | No customer with this number: sync it from Tally (or finish the registration and add the ledger) |
