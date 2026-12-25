# Tally gateway (TallyPrime Cloud Access)

For the Gunina team. Most clients don't need this: the sync agent runs on the PC with
TallyPrime (or on its network) and talks to Tally's port 9000 directly. The gateway is for a
client whose TallyPrime runs where the agent can't be installed, such as **TallyPrime Cloud
Access**.

## Before you use it

- **A tunnel to TallyPrime's port 9000 must exist.** The gateway doesn't create one. Ask Tally
  or the client's Tally partner whether Cloud Access (or TallyPrime on AWS) offers a way to
  reach the XML port from outside, and how that connection is authenticated. Tally has said
  that syncing with local applications isn't available on Cloud Access today, so this may
  not be possible yet. Without a tunnel, stop here.
- **Get a security review** of the gateway and the tunnel before the first client uses it.
  Points for the review are at the end of this page.

## How it works

```
office PC                 Gunina server                    Tally's side
sync agent  --HTTPS-->  Caddy  -->  tally-gateway  --tunnel-->  TallyPrime :9000
            Bearer token          checks the token
                                  and the request
```

The agent runs on any Windows PC at the client (the agent's service as usual), with
`TALLY_XML_URL` pointing at the gateway instead of `http://127.0.0.1:9000`. Every request
carries the client's gateway token. The gateway:

1. refuses the request unless the token matches that client's route (only a SHA-256 of the
   token is stored on the server);
2. refuses anything except the agent's own requests: its three exports (stock items, Sundry
   Debtors ledgers, sales invoices) with their exact collection definitions, and imports that
   **create Sales Order vouchers**. Altering or deleting anything, creating masters, other
   reports and any other TDL are refused, and so are DOCTYPE and entity declarations;
3. forwards what's left to the client's tunnel and returns Tally's reply.

Refusals are logged with the reason, never with the request body.

## Set up a client

1. **Make a token** for the client (on the Gunina server):

   ```bash
   TOKEN=$(openssl rand -hex 32)
   echo "$TOKEN"                                  # give this to whoever installs the agent
   printf %s "$TOKEN" | sha256sum | cut -d' ' -f1  # goes into TALLY_GATEWAY_ROUTES
   ```

2. **Add a route** to `TALLY_GATEWAY_ROUTES` in `.env`. The route name is lowercase letters,
   digits and dashes. `upstream_headers` is optional, for a tunnel that authenticates its
   callers (Cloudflare Access service tokens, for example):

   ```
   TALLY_GATEWAY_ROUTES={"sharma-traders":{"upstream":"https://tally-sharma.example-tunnel.net","token_sha256":"<hash from step 1>","upstream_headers":{"CF-Access-Client-Id":"...","CF-Access-Client-Secret":"..."}}}
   ```

3. **Start the gateway** next to the TLS front door:

   ```bash
   docker compose --profile tls --profile tally-gateway up -d
   docker compose logs -f tally-gateway
   ```

   Caddy sends `https://$DOMAIN/tally/*` to the gateway (2 MB request limit).

4. **Configure the agent** on the client's PC (the setup guide's step 6) with:

   ```
   TALLY_XML_URL=https://<your Gunina domain>/tally/sharma-traders
   TALLY_GATEWAY_TOKEN=<token from step 1>
   ```

   The agent only sends the token over `https://`. Run its test (step 7): the stock and
   customer counts should match Tally.

To stop a client, remove its route and restart the gateway. To rotate a token, put the new
hash in the route, restart, and update the agent's `.env`.

## Troubleshooting

| Agent log says | Meaning |
|---|---|
| `TallyPrime HTTP error (401)` | Wrong or missing `TALLY_GATEWAY_TOKEN`, or the route name in `TALLY_XML_URL` doesn't match. |
| `TallyPrime HTTP error (403)` | The gateway refused the request: its log says why. An agent newer than the server can send a field the gateway doesn't know yet: update the server first. |
| `TallyPrime HTTP error (502)` | The gateway can't reach the tunnel, or the tunnel can't reach Tally (company closed, Tally not running). |

## For the security review

- Allowed requests are defined in `backend/app/tally_gateway/policy.py`. The tests in
  `backend/tests/test_tally_gateway.py` check that the agent's real requests pass and that
  writes, other exports and TDL are refused.
- An allowed Sales Order import can still create orders for any ledger and item. The token
  is as powerful as the agent itself: keep it in the agent's `.env` only.
- Exports read stock, customers (with balances, GSTINs and addresses) and recent invoices.
- The tunnel itself must not be reachable without its own authentication, or the gateway can
  be bypassed. Prefer a tunnel that only accepts the gateway (service token or mTLS).
- No rate limit is applied by the gateway; the agent sends a few requests every sync cycle.
