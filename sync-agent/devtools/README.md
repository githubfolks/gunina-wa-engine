# Testing the sync agent without TallyPrime

`fake_tally` stands in for TallyPrime's XML server on port 9000. Run the real sync agent and
backend against it to try the whole order → Tally → invoice → WhatsApp loop on a Mac or Linux
machine, with no Tally licence.

```bash
cd sync-agent
uv run python -m devtools.fake_tally            # serves on http://127.0.0.1:9000
```

## What it does

| The agent asks | Fake Tally answers |
|---|---|
| Stock items, Sundry Debtors | `stock_items.xml`, `debtors.xml` from the data folder |
| Sales invoices for a date range | Uncancelled vouchers from `sales_invoices.xml` in the range, plus invoices you made with the `invoice` command |
| Import a Sales Order | Checks it the way Tally would (party ledger, stock items, units, godown), stores it and returns Tally's import response, or a `LINEERROR` |

Invoicing a stored order also adds the bill to that customer's closing balance in the debtors
export, so the "outstanding balance" reply changes as it would with real Tally.

It does **not** run TDL (the export filters in the agent's requests), and it does not reduce
stock. Passing here shows the agent, cloud and WhatsApp flows work. It does not show that real
Tally accepts the agent's requests: for that, see [Capture real Tally output](#capture-real-tally-output).

## End-to-end with the backend

1. Start the backend (see the root README), sign in to the admin console and create an agent
   token under **Tally sync → New agent token**.
2. In `debtors.xml`, change one customer's `LEDGERMOBILE` to the WhatsApp number you will test
   from (or copy the folder and use `--data-dir`).
3. Start the fake Tally with the company name the agent will send:
   ```bash
   uv run python -m devtools.fake_tally --company "Demo Traders"
   ```
4. Point the agent at it in `sync-agent/.env`, with a short interval for testing:
   ```
   CLOUD_API_BASE_URL=http://127.0.0.1:8000/api/v1
   SYNC_AGENT_TOKEN=<token from step 1>
   TALLY_XML_URL=http://127.0.0.1:9000
   TALLY_COMPANY_NAME=Demo Traders
   SYNC_INTERVAL_SECONDS=20
   ```
   and run it: `uv run python -m agent.runner`. The catalog and customers appear in the admin
   console after the first cycle.
5. Place and confirm an order over WhatsApp, or with the WhatsApp simulator
   ([backend/devtools/README.md](../../backend/devtools/README.md)). On the next cycle
   the fake Tally logs `Sales Order ORD-… created`.
6. Invoice it, as the dealer would in Tally:
   ```bash
   uv run python -m devtools.fake_tally invoice ORD-1A2B3C4D5E6F --freight 100 --discount 50
   ```
   On the next cycle the invoice reaches the cloud: the order stops counting toward credit
   exposure, and the customer can ask for the bill copy and their balance.

## Commands

Run these in another terminal while the server is running (`--url` if not on port 9000):

```bash
uv run python -m devtools.fake_tally state                  # stored orders, invoices, mode
uv run python -m devtools.fake_tally invoice <order> [--freight N] [--discount N] [--date YYYY-MM-DD]
uv run python -m devtools.fake_tally invoice <order> --item "Desi Ghee 1L=2"   # bill part of it
uv run python -m devtools.fake_tally cancel-invoice <number>   # as cancelling it in Tally
uv run python -m devtools.fake_tally mode <mode> [--delay SECONDS]
uv run python -m devtools.fake_tally reset                  # forget orders and invoices
```

Server options: `--port`, `--data-dir`, `--state` (default `./fake_tally_state.json`),
`--company`, `--godown` (repeatable; default `Main Location`), `--gst-rate` (default 18,
split into CGST and SGST), `--mode`, `--delay`, `-v`.

## Failure modes

| Mode | What it tests |
|---|---|
| `normal` | A working Tally |
| `reject` | Every Sales Order import is refused: the agent reports the order to the cloud as failed |
| `lose-response` | The order is created, then the connection drops: the agent must mark it "outcome unknown" and never re-send it |
| `slow` | Replies after `--delay` seconds (30 by default, past the agent's 20 s timeout) |
| `no-company` | Tally is open but the company is not loaded: exports are empty, imports fail |

**Tally closed:** stop the server (Ctrl+C). Orders wait in the agent's queue. Start it again
and they are written on the next cycle. Stored orders and invoices are kept in the state file
across restarts, as they would be in Tally.

## Capture real Tally output

The sample files were written by hand. To test against what Tally really returns, run the
capture script once on a Windows PC with TallyPrime open, the company loaded and the XML server
enabled. Educational mode is enough, since it only exports:

```bash
uv run python -m devtools.tally_capture --company "Your Company" --out captured
```

It sends the agent's own export requests, saves Tally's replies and reports how many rows the
agent could read from each. Zero rows or a parse error there is a real compatibility problem to
fix in `agent/tally_xml.py`. Then, on any machine:

```bash
uv run python -m devtools.fake_tally --data-dir captured --company "Your Company"
```

Captured files hold real names, phone numbers and amounts. `captured/` is git-ignored: commit
captures only from a demo company.

Imports are not captured. To check that Tally accepts the agent's Sales Orders, use
Educational mode on the 1st, 2nd or 31st of a month (or set the PC's date to one of those),
then follow the checklist in [TALLY_SYNC_AGENT_SETUP.md](../../docs/TALLY_SYNC_AGENT_SETUP.md).
