# Connecting TallyPrime to Gunina (Sync Agent setup)

This guide connects a client's **TallyPrime installed on a Windows PC** (standalone, or a
TallyPrime Server / remote Windows machine) to Gunina. Allow about an hour per client.

Who does what:

- **Gunina implementation team:** creates the agent token (step 4) and checks the result (step 8).
- **The client's Tally user or IT person:** prepares Tally (steps 1–3) and installs the agent
  (steps 5–7). They need Windows administrator rights on the Tally PC.

## How it works

A small program, the *Sync Agent*, runs as a Windows service on the PC where TallyPrime runs.
Every 5 minutes it:

1. reads **stock items** (name, unit, stock, selling rate) and **customers** (Sundry Debtors:
   mobile number, credit limit, outstanding balance) from Tally and sends them to Gunina;
2. collects WhatsApp orders that are confirmed and approved, and creates them in Tally as
   **Sales Orders**;
3. reads **sales invoices** from the last 7 days (number, date, party, total, and the Sales
   Orders they were made against) and sends them to Gunina, so customers see them in the app.

The agent only makes outgoing HTTPS connections, so no firewall ports or router changes are
needed. If Tally is closed or the internet is down, nothing is lost: orders wait in a local
queue and go through on the next successful cycle.

**TallyPrime must be running, with the right company open,** for data to move. If the agent
cannot reach Gunina for about 15 minutes, the client's admins get an "agent offline" notification
in the Gunina app.

## Before you start

| Need | Detail |
|---|---|
| TallyPrime | Licensed edition. Educational mode only accepts vouchers dated the 1st, 2nd or 31st, so most orders will fail to import. |
| Windows PC | The PC where TallyPrime runs (or one on the same network), switched on during business hours. |
| Python 3.12+ and `uv` | Install Python from python.org (tick "Add to PATH"), then run `pip install uv`. |
| NSSM | Download from nssm.cc and put `nssm.exe` in a folder on PATH, e.g. `C:\Windows`. |
| Agent token | From the Gunina team (step 4). |

### Tally in the cloud

The agent has to run where it can reach TallyPrime's port 9000: on the Tally machine or on its
network. It only makes outgoing HTTPS connections to Gunina, so nothing needs to reach in.
Before onboarding a client who uses Tally in the cloud, find out which kind they have:

| Tally setup | Supported? |
|---|---|
| Tally installed on a cloud Windows server or remote desktop from a hosting provider | **Yes**, if the agent can be installed on that server (or a machine on its network). Some providers lock servers down: ask them first. Then follow this guide as for an office PC. |
| TallyPrime on AWS (Tally's own AWS hosting) | **Not verified yet.** Ask Tally or the client's Tally partner whether a customer's Windows service can run on the hosted machine and reach TallyPrime's HTTP port 9000. |
| TallyPrime Cloud Access (Tally's managed service) | **Only through the Gunina Tally gateway.** The agent can't be installed there, so it runs on an office PC and reaches Tally through a tunnel and the gateway ([TALLY_GATEWAY.md](TALLY_GATEWAY.md)). Tell the Gunina team: it needs a tunnel to TallyPrime's port 9000 that Tally or the client's Tally partner confirms, and a security review before the first client. |

## Step 1 – Turn on Tally's connectivity server

1. In TallyPrime press **F1 (Help) → Settings → Connectivity**.
2. Open **Client/Server configuration** and set:
   - **TallyPrime acts as:** `Server` (or `Both`)
   - **Enable ODBC:** `Yes`
   - **Port:** `9000`
3. Save and **restart TallyPrime**.
4. Check it works: on the same PC, open `http://localhost:9000` in a browser. You should see
   *TallyPrime Server is Running*.

If port 9000 is already used by other software, choose another port and use it in step 6.

## Step 2 – Enable Sales Orders

The agent creates WhatsApp orders as Sales Order vouchers.

1. Open the company and press **F11 (Company Features)**.
2. Under Inventory, set **Enable Order Processing** to `Yes`.
3. Make sure the voucher type **Sales Order** exists and is active
   (Gateway → Alter → Voucher Types).

**When invoicing a WhatsApp order, make the Sales Invoice against its Sales Order** (pick the
`ORD-...` order in the invoice's *Order No(s)* field). Gunina counts an order towards the
customer's credit limit until it sees an invoice for it. An invoice made without picking the
order still syncs, but the order keeps counting for up to 30 days (see
[Known limitations](#known-limitations)).

## Step 3 – Prepare masters

The agent can only send what Tally holds, so check these before going live.

**Stock items: selling rates (required)**

Gunina quotes customers the item's **standard selling rate** from Tally. Items without one
are synced (stock is visible) but **cannot be ordered on WhatsApp**: the customer is told the
price is not available and staff follow up.

1. Open a stock item in Alter mode and press **F12 (Configure)**.
2. Set **Provide Standard Buying and Selling Rates** (and **Alter standard rates**) to `Yes`.
3. Under **Standard Rates → Selling Price**, enter the rate with an *Applicable From* date.

You can schedule future price changes: a rate takes effect on its *Applicable From* date.
Price Levels and price lists are not used.

**Stock items: SKU (recommended)**

If an item has a **Part No.**, it is used as the item code. Otherwise the item name is used.
Pick one approach before going live and don't change Part Nos or names afterwards: a changed
code shows up in Gunina as a new item, and drafts that customers have not yet confirmed for
the old item will fail.

**Godown**

Orders are booked to the godown **Main Location**, batch **Primary Batch**. If the company's
godown has another name, set `TALLY_DEFAULT_GODOWN` in step 6.

**Customers (Sundry Debtors ledgers)**

Gunina recognises a WhatsApp customer by mobile number, so for each customer ledger under
**Sundry Debtors**:

- enter the **Mobile No.** (Indian numbers with or without +91 are fine); customers without a
  valid mobile or phone number are skipped;
- set the **credit limit**. Today a blank or zero limit means **every** WhatsApp order from
  that customer needs manager approval in the app;
- give each customer its own number. If a second ledger uses a number that already belongs to
  another ledger, Gunina skips it and the sync log says which ledger to fix.

**GST details for bill copies (recommended)**

Customers can ask the bot for a copy of a bill. It shows what Tally has:

- the **HSN/SAC code** of each stock item (its GST details);
- each customer ledger's **GSTIN** and **mailing address** (with state and PIN code);
- the GSTIN printed on the bill itself, when the invoice carries one.

Your own business address and GSTIN aren't in Tally's XML export: enter them in the admin
console under *Tally sync → Bill copy details*.

**New customers from WhatsApp**

A number that isn't in Tally can ask to register: the bot collects the shop's name, city and
GSTIN and staff get a *New customer* task (and see it under *Customers → Registration
requests*). Create the ledger under **Sundry Debtors** with that mobile number; the next sync
links it and the bot tells the shop it can order. Staff can also decline a request.

## Step 4 – Create the agent token (Gunina team)

An admin of the client's Gunina account creates the token in the admin console:
**Tally sync → New agent token**, named after the PC (e.g. `accounts-pc`).

The token is **shown only once**. Send it to the client by a secure channel. If it is lost or
leaked, click **Revoke** on that agent and create a new one. (API: `POST /api/v1/admin/sync-agents`
and `POST /api/v1/admin/sync-agents/{agent_id}/revoke`.)

## Step 5 – Install the agent files

Open **PowerShell as Administrator** on the Tally PC:

```powershell
# 1. Copy the sync-agent folder (agent\, windows\, pyproject.toml, uv.lock, .env.example)
#    into the install folder:
New-Item -ItemType Directory -Force C:\ProgramData\GuninaTallySyncAgent
# ... copy files ...

# 2. Install the agent's dependencies into a private environment
cd C:\ProgramData\GuninaTallySyncAgent
uv sync --no-dev
```

## Step 6 – Configure

In `C:\ProgramData\GuninaTallySyncAgent`, copy `.env.example` to `.env` and edit it:

| Setting | Value |
|---|---|
| `CLOUD_API_BASE_URL` | Provided by Gunina, e.g. `https://api.<your-domain>/api/v1` |
| `SYNC_AGENT_TOKEN` | The token from step 4 |
| `TALLY_XML_URL` | `http://127.0.0.1:9000` (change the port if you changed it in step 1; use the Tally PC's address if the agent runs on another PC) |
| `TALLY_COMPANY_NAME` | The company name **exactly** as shown in TallyPrime |
| `TALLY_DEFAULT_GODOWN` | Godown for orders (default `Main Location`) |
| `SYNC_INTERVAL_SECONDS` | `300` (5 minutes) is recommended |
| `INVOICE_LOOKBACK_DAYS` | Optional, default `7`: how many days of sales invoices each cycle re-reads (1–90). Raise it for the first sync to bring in older invoices, then set it back. |

The `.env` file holds the agent's password, so keep it out of shared folders and backups that
others can read.

**One agent per company.** A client with several Tally companies needs one install
(separate folder, token and service name) per company.

## Step 7 – Test, then install as a service

First run the agent in the foreground with TallyPrime open:

```powershell
cd C:\ProgramData\GuninaTallySyncAgent
.\.venv\Scripts\python.exe -m agent.runner
```

Within a minute you should see `Sync cycle completed: SyncCycleReport(...)` with
`inbound_catalog_synced` and `inbound_customers_synced` above zero. Press **Ctrl+C** to stop.

Then install it as a Windows service that starts automatically:

```powershell
cd C:\ProgramData\GuninaTallySyncAgent
powershell -ExecutionPolicy Bypass -File .\windows\install_service.ps1
```

Also set the PC's power plan so it **never sleeps** during business hours, or the agent stops
with it.

Logs are written to `C:\ProgramData\GuninaTallySyncAgent\logs\`.

## Step 8 – Go-live checks (Gunina team)

- [ ] `GET /api/v1/admin/health-summary` lists no stale sync agents.
- [ ] Spot-check 5 items in Gunina: prices match Tally's current selling rates; stock looks right.
- [ ] Spot-check 3 customers: mobile number, credit limit and outstanding balance match Tally.
- [ ] Place a test WhatsApp order from a test customer, confirm it, and check that a Sales Order
      appears in Tally within 5 minutes, with the right party, items, quantities, rates and
      godown. Its reference is the Gunina order reference (`ORD-...`).
- [ ] Close TallyPrime, place another test order, reopen Tally: the order should arrive on the
      next cycle without being created twice.
- [ ] Invoice the test order in Tally against its Sales Order. Within 5 minutes the invoice
      should appear in the customer's *Invoices* screen (without a PDF button), and the agent
      log's "Sync cycle completed" line should show `inbound_invoices_synced=1` or more.

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| Log shows `TallyPrime unavailable` | Tally closed, company not open, or connectivity server off (step 1). Orders wait and retry automatically. |
| Items have price 0 / "price not available" on WhatsApp | No standard selling rate in force for that item (step 3). Rates dated in the future don't count yet. |
| Customer gets "number not linked to a registered account" | Ledger has no mobile number, isn't under Sundry Debtors, or the number differs from the one on WhatsApp. |
| Order shows **failed** write-back in Gunina | Tally rejected the voucher: usually Order Processing off (step 2), wrong godown name, or the item/ledger was renamed. Fix it, then click **Requeue** on the order in the admin console (*Orders → Failed in Tally*). |
| Order marked failed with "outcome unknown" | The connection dropped while Tally was saving it. **Check Tally for the voucher before requeueing**, or it may be created twice. |
| Admins got "Tally sync agent offline" | PC off or asleep, service stopped, or no internet. Check *Services → GuninaTallySyncAgent* and the log files. |
| Invoice missing from the app | It is older than `INVOICE_LOOKBACK_DAYS`, the party ledger isn't a customer in Gunina (check the sync log for "Customer not found"), or two Gunina customers share that ledger name. Cancelled invoices are skipped. |
| Customer is held for credit approval although Tally shows room | An order already in Tally still counts until its invoice syncs **and** the next customer sync brings the new balance (one cycle later). Invoice against the Sales Order, or lower the window in the admin console (*Tally sync → Credit exposure*). |
| Service won't start | Check `logs\stderr.log`. Common causes: missing or mistyped `.env` value, or the token was revoked. |

## Known limitations

- **Bill copies, not Tally's invoice PDF.** Tally's XML interface can't produce PDFs, so the
  cloud prints a *bill copy* from the bill's lines (marked as not the tax invoice, with Tally's
  total). It shows GSTINs, addresses and HSN codes when Tally has them. A PDF uploaded for an
  invoice is sent instead.
- **Credit exposure** is the Tally outstanding balance plus the part of each Gunina order that
  Tally doesn't count yet. An order counts for what is still unbilled: for each item, the
  ordered quantity minus what invoices made against the Sales Order have billed (once a later
  customer sync includes those invoices), at the order's rate. It stops counting after 30 days
  in Tally even if no invoice is seen (change it in the admin console under *Tally sync →
  Credit exposure*, `exposure_max_days` 1–365). Orders that never reached Tally always count.
- **Cancelled or deleted invoices:** an invoice that disappears from Tally within the agent's
  look-back window (`INVOICE_LOOKBACK_DAYS`, 7 by default) is marked cancelled at the next
  cycle: it leaves the app and *My bills*, and its order counts again. One cancelled after it
  has left that window isn't noticed.
- **What can keep an order counting longer than it should:** an invoice made without picking
  the Sales Order, an item billed in a different unit than ordered (e.g. boxes for pieces), or
  an item name changed between the order and the invoice. The order then counts until the
  30-day cut-off; that can mean an extra credit approval, never a missed one.
- **Items or customers deleted in Tally** are deactivated in Gunina at the next sync cycle:
  items can no longer be ordered, and the bot treats the customer's number as unregistered
  (the console marks them *Not in Tally*). A customer is also deactivated when the ledger
  moves out of Sundry Debtors or its mobile number is removed. Restoring them in Tally brings
  them back. If one cycle would remove more than half of the active items or customers (and
  more than 10), nothing is changed and the sync log shows why: that usually means the wrong
  company is open in Tally.
- **A new ledger with the mobile of a deleted one** takes the number one cycle after the old
  ledger is deactivated (the first cycle logs a clash naming both ledgers). The old customer
  keeps its orders and bills without a number (the console shows *Moved to new ledger*), and
  the audit log records the move. Two ledgers that are both in Tally never share a number:
  the second is skipped and the sync log names both; fix the mobile in Tally.
- **TallyPrime Cloud Access** (and possibly TallyPrime on AWS) is connected through the Gunina
  Tally gateway ([TALLY_GATEWAY.md](TALLY_GATEWAY.md)), which allows only the agent's own
  exports and Sales Order imports. It depends on a tunnel to Tally's port 9000 that Tally
  hasn't confirmed for Cloud Access yet, and it needs a security review before a client uses
  it. Tally on a hosting provider's Windows server works without it if the agent can be
  installed there (see [Tally in the cloud](#tally-in-the-cloud)).
- **GST details** (HSN codes, ledger GSTINs and addresses) are read from the fields TallyPrime
  uses in its XML export, older and TallyPrime 3 layouts both; they have only been tested
  with sample XML. Check a few bill copies against Tally's printout at go-live.
