# Pilot manual test checklist

Run this before a pilot client goes live, and again after any release during the pilot. Each
check says what to do and what should happen. Tick it, or write what happened instead in the
Notes column.

Most sections can run first against the fake Tally (see
[sync-agent/devtools/README.md](../sync-agent/devtools/README.md)) and the WhatsApp simulator
(see [backend/devtools/README.md](../backend/devtools/README.md)). Checks marked **[real Tally]**
or **[real WhatsApp]** need the live service and only pass once run against it.

## 0. Before you start

| | Setup | Notes |
|---|---|---|
| [ ] | Backend running (Docker or local), admin console reachable, you can sign in as admin. | |
| [ ] | Staff users created in the console: one **admin**, one **manager**, one **sales rep** (gets escalations and fulfilment tasks), one **dealer** user. | |
| [ ] | Mobile app installed on at least one staff phone and signed in. | |
| [ ] | WhatsApp connected under **WhatsApp** in the console. For [real WhatsApp] checks: Meta test number or the client's number, webhook verified. | |
| [ ] | Sync agent token created under **Tally sync**; the agent is running against fake Tally or the client's Tally. | |
| [ ] | Two test phones on WhatsApp: **Phone A** is a customer in Tally (its number in the ledger's mobile field), **Phone B** is not in Tally. | |
| [ ] | Phone A's customer has a credit limit, and you know its current Tally balance. | |

## 1. Tally sync

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | Start the agent and wait one sync cycle. | Console → **Tally** shows the agent online, with a recent heartbeat. | |
| [ ] | Read the agent's log for the cycle. | The sync report's catalog and customer counts match Tally (customers: only ledgers with a mobile number). | |
| [ ] | From Phone A, ask the price of 2–3 items. | The selling rate in force today in Tally, per unit. | |
| [ ] | Order an item with no selling rate in Tally. | Not priced as free: it is refused or left for staff to confirm. | |
| [ ] | Order an item whose name contains `&` or Hindi text. | Matched, and the name shows correctly in the summary. | |
| [ ] | Open **Customers**. | Sundry Debtors with a mobile number are listed with credit limit and balance; ledgers without a number are skipped. | |
| [ ] | **[real Tally]** Change an item's selling rate in Tally, wait one cycle. | The next price answer and order summary use the new rate. | |
| [ ] | Delete (or with fake Tally, remove from `stock_items.xml`) one item and one customer ledger, wait one cycle. | The item can't be ordered; the customer shows **Not in Tally** under **Customers** and the bot offers that number registration. Restoring both brings them back next cycle. | |
| [ ] | Create a new ledger with the deleted customer's mobile number, wait two cycles. | The first cycle's sync log names both ledgers; after the next one the new ledger is listed with the number, the old one shows **Moved to new ledger**, and the bot greets the number as the new ledger. | |
| [ ] | Stop the agent for longer than the stale-agent alert time (15 min by default). | Admins get a "sync agent offline" alert; the console overview flags the agent. Restarting clears it. | |

## 2. WhatsApp basics

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | From **Phone B**, send "hi". | "Welcome! This WhatsApp number isn't registered with us yet…" in English and Hinglish, asking for shop name, city and GSTIN. No order is created. | |
| [ ] | From Phone B, send "ok", then "Test Shop, Jaipur, <a GSTIN>". | "ok" gets asked again for the details; the details get "Thank you, Test Shop!…". Managers get a push and a **New customer** task (app), and the request shows under **Customers → Registration requests**. Another message gets "Your registration is with our team…". | |
| [ ] | Create a Sundry Debtors ledger with Phone B's mobile in Tally (fake: add it to `debtors.xml`), wait one cycle. | Phone B gets "Your account is ready…"; the task closes and the request leaves the list. "hi" from Phone B now opens the menu. | |
| [ ] | From a third number, register, then **Decline** it in the console. | The shop gets "Sorry, we couldn't register this number…"; the task is closed as rejected. | |
| [ ] | In the console under **Bot replies**, change the welcome text (English) and save. Try a text with a placeholder removed. | Phone A's next "hi" gets the new text; another tenant's customers don't. The broken text is refused with the placeholders it needs. **Reset to default** brings back the original. | |
| [ ] | From **Phone A**, send "hi" (also try "menu", "namaste"). | Welcome message with a **Menu** button. The menu lists Place an order, Repeat last order, My orders, My balance, My bills, Talk to our team, Language. | |
| [ ] | Tap **Place an order**. | Instructions on how to send a list (type, voice note or photo). | |
| [ ] | Send "Hindi" (or pick Hinglish under **Language**). | "Theek hai, ab hum Hinglish mein reply karenge." All later replies are in Hinglish. | |
| [ ] | Send "English". | Replies switch back to English. | |
| [ ] | Use a fresh customer and write the first order in Hinglish or Devanagari. | The bot switches to Hinglish by itself and remembers it. | |
| [ ] | On the console's **Customers** page, change that customer's reply language. | The next reply uses the language set by staff. | |
| [ ] | Tap **Talk to our team**. | "I've asked our team to get in touch…"; an escalation task appears for the sales reps, with a push notification. | |

## 3. Placing an order

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | Type an order with 2–3 catalog items and quantities. | Order summary at catalog rates, subtotal "+ GST as applicable", **Confirm / Edit / Cancel** buttons. | |
| [ ] | Tap **Confirm**. | "Order ORD-… is confirmed and queued for dispatch." Order appears in the console and the app. | |
| [ ] | Tap **Confirm** on the same summary again. | "That order summary is no longer open…". No second order. | |
| [ ] | Send an order as a **voice note** (Hindi or Hinglish). | Same summary as for typed text, with the right items and quantities. | |
| [ ] | Send a **photo of a handwritten list**. | Summary with the items from the photo. | |
| [ ] | Include an item that is not in the catalog. | "I could not match these item(s)…" naming it; the rest of the order is still summarised. | |
| [ ] | Order more than the synced stock of an item. | "Low stock notice" with requested and available quantity; you can still confirm. | |
| [ ] | Ask a price ("ghee ka rate kya hai"). | Catalog rate per unit; never an invented price. | |
| [ ] | Ask something the bot has no policy for. | "I don't have a verified policy on file for that…" and staff get an escalation. | |
| [ ] | Send a blurry photo or unclear message. | "Your message/image was slightly unclear…". | |
| [ ] | Type **CONFIRM** or **CANCEL** instead of tapping. | Works the same as the buttons. | |

### Editing and cancelling a draft

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | On a summary, tap **Edit**, then send "ghee 5 kar do". | Only that line changes; "Updated order." with a new summary. | |
| [ ] | Send "oil hatao" (remove an item). | That line is removed. | |
| [ ] | Send "add 2 sugar". | Line added at the catalog rate. | |
| [ ] | Send an edit as a voice note. | Applied the same as typed. | |
| [ ] | Send an unclear edit ("thoda kam karo"). | "I'm not sure what to change…"; the draft is unchanged. | |
| [ ] | Remove every item. | "You removed every item, so this order has been cancelled." | |
| [ ] | Send a complete new list while a draft is open. | The new list replaces the draft. | |
| [ ] | Tap a button on an older summary after sending a newer one. | "That button is from an earlier order summary…". | |
| [ ] | Leave a draft unconfirmed for more than 24 h, then tap **Confirm**. | "Your earlier draft order has expired, so nothing was placed." | |
| [ ] | Change a rate in Tally while a draft is open, sync, then confirm. | "Prices have changed since your last summary" with the updated order, before placing it. | |

### Repeat last order

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | Menu → **Repeat last order**. | "Repeat of order ORD-… at today's rates" with a new summary. | |
| [ ] | Repeat an order containing an item since made inactive. | Item listed under "Left out (no longer available)". | |
| [ ] | Repeat from a customer with no earlier order. | "I couldn't find an earlier order to repeat…". | |

## 4. Credit approval

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | From Phone A, confirm an order that takes the customer over the credit limit (Tally balance + unbilled orders + this order). | "…awaiting credit approval. We will notify you once approved." Managers get a push and a credit approval task. | |
| [ ] | As a **sales rep**, try to approve it. | Refused: only managers and admins can approve. | |
| [ ] | As a **manager**, approve it in the app or console. | The customer gets "Good news: your order … has been approved…". The order goes to Tally on the next cycle. | |
| [ ] | Place another over-limit order; manager rejects it. | Customer gets "…could not be approved on credit…". Nothing is written to Tally. | |
| [ ] | Stop the agent until the customer's Tally data is older than the stale threshold (5 min by default), then place an order. | In the app's **Orders** screen the order carries a **Stale ERP Snapshot** badge. | |

## 5. Writing orders to Tally

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | Confirm an order, wait one cycle. | A Sales Order with the order number appears in Tally (fake Tally logs `Sales Order ORD-… created`). Console shows it as synced. | |
| [ ] | **[real Tally]** Open the Sales Order in Tally. | Correct party, items, quantities, units, rates and godown. | |
| [ ] | Stop Tally (fake: Ctrl+C), confirm an order, wait a cycle, start Tally again. | The order waits while Tally is closed, then is written once Tally is back. Never twice. | |
| [ ] | Fake Tally `mode reject`, confirm an order. | The order shows as failed in the console with Tally's error. After `mode normal`, **Requeue** writes it. | |
| [ ] | Fake Tally `mode lose-response`, confirm an order. | Shown as "outcome unknown": check Tally before requeueing. It is **not** re-sent by itself. | |
| [ ] | Fake Tally `mode no-company`. | No catalog or customer changes; orders are not written. Back to `normal` and it recovers. | |
| [ ] | Restart the agent PC (or the agent) during a sync. | No duplicate Sales Orders; anything mid-write is flagged for review. | |

## 6. Fulfilment

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | As the sales rep the dispatch task is assigned to, open it in the app and mark it **packed**. | Order status: packed. | |
| [ ] | Mark it **dispatched**, then **delivered**. | Status moves forward each time. It can't move backwards or skip a closed task. | |
| [ ] | As a different sales rep, try to update the same task. | Refused: "This task is not assigned to you". | |
| [ ] | As a manager, open the app's **Customers** tab, search for Phone A's customer and tap **Change Rep** to move it to another sales rep. | The card shows the new rep; that customer's open dispatch and escalation tasks now show for the new rep. **Not assigned** removes the rep. | |
| [ ] | As a sales rep, open **Customers**. | Opens on **Mine** (customers assigned to you), with balance, credit limit and a Call button. No **Change Rep** button. | |
| [ ] | From Phone A, menu → **My orders**. | The 3 latest orders from the last 30 days with their current status. | |
| [ ] | From a customer with no orders in 30 days, ask "My orders". | "I couldn't find any orders from your number in the last 30 days…". | |

## 7. Cancelling a confirmed order

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | As admin or manager, cancel a confirmed order (not yet in Tally) with a reason. | Customer gets "Your order … has been cancelled…". Open tasks for it close. | |
| [ ] | Cancel an order already written to Tally. | Flagged **Cancel in Tally**; it stays flagged until staff cancel it in Tally and mark it done in the console. | |
| [ ] | Try to cancel a delivered order. | Not allowed (handled with a credit note in Tally). | |

## 8. Invoices, balance and bills

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | Invoice a synced order (fake: `fake_tally invoice ORD-…`; real: make a Sales invoice against the Sales Order in Tally). Wait a cycle. | The invoice appears in the console and app, linked to the order. The order no longer counts toward credit exposure. | |
| [ ] | Invoice only part of a synced order (fake: `fake_tally invoice ORD-… --item "<item>=<qty>"`; real: bill fewer units against the Sales Order). Wait two cycles, then Menu → **My balance**. | "Orders placed but not billed yet" still includes the unbilled part of that order (quantity left × the order's rate), not the whole order or nothing. | |
| [ ] | Cancel that invoice (fake: `fake_tally cancel-invoice <number>`; real: cancel the voucher in Tally). Wait two cycles. | The bill is gone from the app and **My bills**; the whole order counts as not billed again. | |
| [ ] | Menu → **My balance**. | Tally outstanding, orders not billed yet, and the time Tally was last read. | |
| [ ] | Ask in Hinglish: "kitna baaki hai". | The same balance reply. | |
| [ ] | Menu → **My bills**. | The 5 latest bills with number, date and amount; the PDF of the latest is attached. | |
| [ ] | Ask for one bill by number ("bill 12 bhejo"). | That bill's PDF. A wrong number gets "I couldn't find bill …". | |
| [ ] | Open the bill copy PDF. | Items, quantities, rates, charges (GST, freight, discount, round-off) and total match the invoice. Marked as a copy, not the tax invoice. | |
| [ ] | Enter your business address and GSTIN under **Tally sync → Bill copy details**; give a stock item an HSN code, a customer ledger a GSTIN and address, and an item a Hindi name in Tally. Wait one cycle and open a new bill copy. | Your address and GSTIN at the top; the customer's GSTIN and address under "To"; an HSN column; Hindi names printed in Devanagari, not "?". | |
| [ ] | **[real Tally]** Compare 3 bill copies with Tally's printouts: one plain, one with a discount, one with freight. | Lines, charges and total match. | |
| [ ] | In the app, open **Invoices** as a dealer user. | Only that dealer's invoices are visible. | |

## 9. Messages after 24 hours and opt-out

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | **[real WhatsApp]** Approve or cancel an order more than 24 h after the customer's last message. | The customer gets the approved order-update template instead of a free-text message. | |
| [ ] | **[real WhatsApp]** With a Hinglish template also set (**WhatsApp → Order update template**), do the same for a customer whose bot language is Hinglish. | That customer gets the Hinglish template, with the status in Hinglish; an English customer still gets the first one. | |
| [ ] | Do the same with no approved template configured. | Nothing is sent; the console overview shows a skipped update with the reason, so staff can phone. | |
| [ ] | From Phone A, send **STOP**. | "You will no longer receive order update messages…". Later approvals and cancellations are not messaged, and are logged as skipped. | |
| [ ] | After STOP, send an order. | Ordering still works. | |
| [ ] | Send **START**. | "Order update messages are turned back on." | |

## 10. Media and resilience

| | Do this | Expected | Notes |
|---|---|---|---|
| [ ] | Send a file over 25 MB, or an unsupported file. | "Sorry, we couldn't open the photo or voice note…"; staff are notified. | |
| [ ] | **[real WhatsApp]** Send the same message twice quickly / let Meta retry a webhook. | Handled once: one reply, one order. | |
| [ ] | Make the AI service unavailable (invalid key on a test server) and send an order. | "Sorry, we couldn't process your message just now…" and an escalation task. Nothing is guessed. | |
| [ ] | Check `/health` and the console overview after the run. | Healthy; failed or skipped customer updates in the last 24 h are listed with their reasons. | |

## Sign-off

| Run against | Fake Tally / real Tally (release): | WhatsApp: test number / client number |
|---|---|---|
| Date | | |
| Tested by | | |
| Failures logged | | |
| Go / no-go | | |
