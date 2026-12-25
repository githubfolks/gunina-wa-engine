# Pilot test run: simulator and fake Tally, 2026-12-25

The [pilot test checklist](../PILOT_TEST_CHECKLIST.md) run against the local Docker stack, with the
[WhatsApp simulator](../../backend/devtools/README.md) in place of Meta and the
[fake Tally](../../sync-agent/devtools/README.md) in place of TallyPrime. Checks that need the live
services are still open: this run does not replace them.

| Result | Checks |
|---|---|
| Pass | 60 |
| Blocked: needs Gemini / Sarvam keys | 19 |
| Not run: needs real WhatsApp, Tally, staff devices or a dealer user | 5 |
| Partial: passes on the fake Tally, needs real Tally | 1 |
| Fail | 0 |

## Findings

1. **Typed CONFIRM / CANCEL depend on the AI.** Order summaries tell the customer to "reply CONFIRM or
   CANCEL", but typed replies are classified by Gemini. When Gemini is down or the key is missing, a
   customer who types CONFIRM gets the "couldn't process your message" apology, while the buttons still
   work. Suggested fix: handle the exact words CONFIRM and CANCEL before calling the AI, like STOP and START.
2. **On AI failure, a language just detected is lost.** The bot detects Devanagari on arrival, but the
   AI failure handling rolls back the transaction, so the language isn't saved and the apology goes out in
   English. Minor: with a working AI the language is saved.

Neither blocks the pilot. No other defects were found in the checks that could run.

## Setup

- Docker stack on `main` at `833d038`, `META_GRAPH_API_BASE_URL` pointed at the simulator, tenant
  `demo-traders` with simulator WhatsApp settings. No Gemini or Sarvam key.
- Fake Tally (`sync-agent/captured/demo-traders/`, git-ignored) and the sync agent on a 30 s interval.
- A test customer, **Pilot Test Store** (919811100099), added as a ledger in the fake Tally, with one
  seeded past order so "Repeat last order" could stand in for AI-parsed orders. The four demo
  customers were not used.
- Staff actions (approve, reject, cancel, fulfilment, language, templates) through the API as the
  demo tenant's admin, manager and sales reps.
- Some timings forced in the database: a draft's creation time (expiry), the customer's last message
  time (24 h window), an old order's date (no recent orders).
- The stale-agent alert fired late because the Mac slept for 45 minutes during the wait; see section 1.

## Results


### 1. Tally sync

| Check | Result | Evidence |
|---|---|---|
| Changed selling rate and stock in Tally reach the cloud | Pass | Desi Ghee 645 -> 655, Toor Dal stock 500 -> 5 Kg in fake Tally |
| Next summary uses the new rate | Pass | Repeat of order ORD-PILOTSEED001 at today's rates. Left out (no longer available): Sugar 50Kg Bag Order Summary (verified catalog rates): - Toor Dal 1Kg (TOOR-1K): 10 Kg x Rs.165.00 = Rs.1650.00 - Desi Ghee 1L (GHEE-1L): 4 Nos x Rs.655.00 = Rs.2620.00 - Salt & Spice Combo Box (COMBO-BOX): 1 Box x Rs.480.00 = Rs.480.00 Subtotal: Rs.4750.00 (+ GST as applicable)  Low stock notice: - Toor Dal 1Kg: requested 10 Kg, curre |
| Item with no selling rate is not priced as free | Pass | Repeat of order ORD-PILOTSEED001 at today's rates. Left out (no longer available): Sugar 50Kg Bag Order Summary (verified catalog rates): - Toor Dal 1Kg (TOOR-1K): 10 Kg x Rs.165.00 = Rs.1650.00 - Desi Ghee 1L (GHEE-1L): 4 Nos x Rs.655.00 = Rs.2620.00 - Salt & Spice Combo Box (COMBO-BOX): 1 Box x Rs.480.00 = Rs.480.00 Subtotal: Rs.4750.00 (+ GST as applicable)  Low stock notice: - Toor Dal 1Kg: requested 10 Kg, curre |
| Item name with & shows correctly | Pass | Repeat of order ORD-PILOTSEED001 at today's rates. Left out (no longer available): Sugar 50Kg Bag Order Summary (verified catalog rates): - Toor Dal 1Kg (TOOR-1K): 10 Kg x Rs.165.00 = Rs.1650.00 - Desi Ghee 1L (GHEE-1L): 4 Nos x Rs.655.00 = Rs.2620.00 - Salt & Spice Combo Box (COMBO-BOX): 1 Box x Rs.480.00 = Rs.480.00 Subtotal: Rs.4750.00 (+ GST as applicable)  Low stock notice: - Toor Dal 1Kg: requested 10 Kg, curre |
| Agent shows online with a recent heartbeat | Pass | ['t', 'f'] |
| Agent offline over 15 min: admins alerted, overview flags it | Pass | Last heartbeat 09:58 UTC; alert sent 10:59:34 UTC at the first 5-minutely check after the Mac woke from sleep (lid closed 10:14-10:59 UTC; the 10:15 check was due a minute after it slept). Overview listed fake-tally-dev as offline. |
| Restarting the agent clears it | Pass | After restart: heartbeat 11:14:43 UTC, stale_alert_sent_at cleared, overview no longer lists fake-tally-dev. First cycle wrote the order placed while it was down. |

### 2. WhatsApp basics

| Check | Result | Evidence |
|---|---|---|
| Unregistered number says hi | Pass | Your WhatsApp number is not yet linked to a registered account. Please contact our sales desk for assistance.  Aapka WhatsApp number abhi kisi registered account se juda nahi hai. Kripya hamare sales desk se sampark karein. |
| 'hi' opens the welcome menu | Pass | Namaste! How can we help you today? \| rows: ['Place an order', 'Repeat last order', 'My orders', 'My balance', 'My bills', 'Talk to our team', 'Language / Bhasha'] |
| 'menu' opens the welcome menu | Pass | Namaste! How can we help you today? \| rows: ['Place an order', 'Repeat last order', 'My orders', 'My balance', 'My bills', 'Talk to our team', 'Language / Bhasha'] |
| 'namaste' opens the welcome menu | Pass | Namaste! How can we help you today? \| rows: ['Place an order', 'Repeat last order', 'My orders', 'My balance', 'My bills', 'Talk to our team', 'Language / Bhasha'] |
| Tap Place an order | Pass | Send your item list with quantities, for example: Desi Ghee 1L 10 tin. You can type it, send a voice note, or send a photo of a handwritten list. |
| Switch to Hinglish | Pass | Theek hai, ab hum Hinglish mein reply karenge. \| then menu: Namaste! Aaj hum aapki kya madad kar sakte hain? |
| Switch back to English | Pass | Okay, we'll reply in English from now on. |
| Language detected from a Devanagari message | Blocked | Detection runs on arrival, but the AI call that follows fails (no Gemini key) and its rollback also undoes the saved language; the apology came in English. Observation: on AI failure the apology ignores a just-detected language. |
| Staff set reply language on Customers page | Pass | PUT 200; next menu: Namaste! How can we help you today? |
| Escalation push notification to sales reps | Not run | No staff device registered for push; the task was created (above). |
| Talk to our team opens (or adds to) an escalation for the sales reps | Pass | Reply: "I've asked our team to get in touch…". Added to the customer's open escalation task (one open escalation per customer, by design): notes end with 'Customer: Talk to our team'. |

### 3. Placing an order

| Check | Result | Evidence |
|---|---|---|
| Repeat from a customer with no earlier order | Pass | I couldn't find an earlier order to repeat. Send your item list to place a new order. |
| Typed order with 2-3 items | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Voice note order | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Photo of a handwritten list | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Item not in the catalog | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Price question | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Question with no policy | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Blurry photo / unclear message | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Edit: 'ghee 5 kar do' | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Edit: 'oil hatao' | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Edit: 'add 2 sugar' | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Edit as a voice note | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Unclear edit | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Remove every item | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| New list replaces the draft | Blocked | Needs the Gemini (or Sarvam) API key; none is set in .env. |
| Repeat last order | Pass | Repeat of order ORD-PILOTSEED001 at today's rates. Left out (no longer available): Sugar 50Kg Bag Order Summary (verified catalog rates): - Toor Dal 1Kg (TOOR-1K): 10 Kg x Rs.165.00 = Rs.1650.00 - Desi Ghee 1L (GHEE-1L): 4 Nos x Rs.655.00 = Rs.2620.00 - Salt & Spice Combo Box (COMBO-BOX): 1 Box x Rs.480.00 = Rs.480.00 Subtotal: Rs.4750.00 (+ GST as applicable)  Low stock notice: - Toor Dal 1Kg: requested 10 Kg, curre |
| Order more than the synced stock: low stock notice | Pass | Repeat of order ORD-PILOTSEED001 at today's rates. Left out (no longer available): Sugar 50Kg Bag Order Summary (verified catalog rates): - Toor Dal 1Kg (TOOR-1K): 10 Kg x Rs.165.00 = Rs.1650.00 - Desi Ghee 1L (GHEE-1L): 4 Nos x Rs.655.00 = Rs.2620.00 - Salt & Spice Combo Box (COMBO-BOX): 1 Box x Rs.480.00 = Rs.480.00 Subtotal: Rs.4750.00 (+ GST as applicable)  Low stock notice: - Toor Dal 1Kg: requested 10 Kg, curre |
| Item since made unorderable is listed as left out | Pass | Repeat of order ORD-PILOTSEED001 at today's rates. Left out (no longer available): Sugar 50Kg Bag Order Summary (verified catalog rates): - Toor Dal 1Kg (TOOR-1K): 10 Kg x Rs.165.00 = Rs.1650.00 - Desi Ghee 1L (GHEE-1L): 4 Nos x Rs.655.00 = Rs.2620.00 - Salt & Spice Combo Box (COMBO-BOX): 1 Box x Rs.480.00 = Rs.480.00 Subtotal: Rs.4750.00 (+ GST as applicable)  Low stock notice: - Toor Dal 1Kg: requested 10 Kg, curre |
| Summary has Confirm / Edit / Cancel | Pass | ['Confirm', 'Edit', 'Cancel'] |
| Tap Edit asks what to change | Pass | Tell me what to change, for example: "ghee 5 kar do", "oil hatao" or "add 2 sugar". You can type it or send a voice note. Or send a complete new list to replace this order. |
| Tap Confirm places the order | Pass | Order ORD-0D2CFD2778B2 (Rs.4750.00 + GST as applicable) is confirmed and queued for dispatch. |
| Tap Confirm again on the same summary | Pass | That order summary is no longer open (it was already placed, cancelled or has expired).   (Menu, tap with /tap N)   [1] Place an order - Type it, send a voice note or a photo of your list   [2] Repeat last order - Same items as your last order, at today's rates   [3] My orders - Status of your recent orders   [4] My balance - How much is outstanding on your account   [5] My bills - Your recent bills, with a PDF where |
| Typed CANCEL | Blocked | Typed replies are classified by Gemini (no key here), so the bot apologised. Finding: summaries say 'reply CONFIRM or CANCEL', but with the AI down that fails while the buttons still work; a keyword fast path would fix it. Sorry, we couldn't process your message just now. Our team has been notified and will get back to you shortly. |
| Typed CONFIRM | Blocked | Typed replies are classified by Gemini (no key here), so the bot apologised. Finding: summaries say 'reply CONFIRM or CANCEL', but with the AI down that fails while the buttons still work; a keyword fast path would fix it. Sorry, we couldn't process your message just now. Our team has been notified and will get back to you shortly. |
| Draft left over 24 h, then Confirm | Pass | Your earlier draft order has expired, so nothing was placed. Please send your item list again. |
| Rate changes while a draft is open, then Confirm | Pass | Prices have changed since your last summary. Updated order: Order Summary (verified catalog rates): - Desi Ghee 1L (GHEE-1L): 4 Nos x Rs.665.00 = Rs.2660.00 - Salt & Spice Combo Box (COMBO-BOX): 1 Box x Rs.480.00 = Rs.480.00 - Toor Dal 1Kg (TOOR-1K): 10 Kg x Rs.165.00 = Rs.1650.00 Subtotal: Rs.4790.00 (+ GST as applicable)  Low stock notice: - Toor Dal 1Kg: requested 10 Kg, currently synced stock 5.000 Kg. Tap Edit t |
| Button on an older summary | Pass | That button is from an earlier order summary. Please use the buttons on your latest summary. |

### 4. Credit approval

| Check | Result | Evidence |
|---|---|---|
| Over-limit order waits for credit approval | Pass | Order ORD-02A7CC89797E (Rs.4790.00 + GST as applicable) has been received and is awaiting credit approval. We will notify you once approved. \| task: ['c522f9c2-4648-4b0d-a9dd-bf5b8a9f0dce', 'manager'] |
| Managers get a push for the approval | Not run | No staff device registered. |
| Sales rep cannot approve | Pass | HTTP 403 {"detail":"Insufficient permissions for this operation"} |
| Manager approves: customer told, order goes to Tally | Pass | HTTP 200; customer got: Good news: your order ORD-02A7CC89797E (Rs.4790.00 + GST as applicable) has been approved and will be dispatched soon.; in Tally 1x |
| Manager rejects: customer told, nothing written | Pass | HTTP 200; customer got: Sorry, your order ORD-8271D0F9FDE6 could not be approved on credit. Our team will contact you to discuss it.; in Tally 0x |
| Order placed on Tally data older than 5 min is flagged | Pass | Order ORD-78A0BA0F9D03 (Rs.4790.00 + GST as applicable) is confirmed and queued for dispatch. \| ORD-78A0BA0F9D03 is_stale_erp_snapshot=t |

### 5. Writing orders to Tally

| Check | Result | Evidence |
|---|---|---|
| Confirmed orders become Sales Orders in Tally | Pass | ['ORD-0D2CFD2778B2']: erp ['synced'], in fake Tally {'ORD-0D2CFD2778B2': 1} |
| Sales Order content in Tally (party, items, units, rates, godown) | Partial | Fake Tally accepted it after checking party, items, units and godown: Pilot Test Store, [('Toor Dal 1Kg', '10.000', 'Kg', '165.00'), ('Desi Ghee 1L', '4.000', 'Nos', '655.00'), ('Salt & Spice Combo Box', '1.000', 'Box', '480.00')]. Real Tally still needed. |
| Tally closed: order waits, then is written once | Pass | ORD-F8A3B1C05BFF: while closed erp=queued; after reopen erp=synced, in Tally 1x |
| Tally rejects the import; requeue writes it | Pass | ORD-BD3347AFA445: failed=True, requeue HTTP 200, then erp=synced, in Tally 1x |
| Lost response: outcome unknown, never re-sent | Pass | ORD-B257C1F5BF70: created in Tally, response dropped. Agent logged 'Unknown TallyPrime outcome'; cloud sync log: 'Outcome unknown: … Check whether Sales Order ORD-B257C1F5BF70 exists in TallyPrime before requeueing'. Order failed, still 1x in Tally after another cycle. |
| Company not open: not written; recovers | Pass | ORD-72FBEA93769D: while company closed erp=failed (requeued by admin: True); after: erp=synced, in Tally 1x |
| Restart the agent mid-sync | Not run | Can't time a restart inside a write reliably; covered by the agent's tests (test_sync_agent_regressions). |

### 6. Fulfilment

| Check | Result | Evidence |
|---|---|---|
| My orders with no orders in 30 days | Pass | I couldn't find any orders from your number in the last 30 days. Send your item list anytime to place a new order. |
| A different sales rep can't update the task | Pass | rep assigned (HTTP 200); Meena: HTTP 403 {"detail":"This task is not assigned to you"} |
| My orders shows current status | Pass | Lists the 3 latest orders with their current status: 'not approved' (rejected), 'confirmed, being prepared' x2. The packed order wasn't among the 3 latest for this test customer; its status changes were checked via the API (next row). |
| Packed -> dispatched -> delivered | Pass | [('packed', 200, 'packed'), ('dispatched', 200, 'dispatched'), ('delivered', 200, 'delivered')] |
| Can't move backwards or update a closed task | Pass | HTTP 409 {"detail":"Task is already completed"} |

### 7. Cancelling a confirmed order

| Check | Result | Evidence |
|---|---|---|
| Cancel a confirmed order not yet in Tally | Pass | HTTP 200; customer got: Your order ORD-D6A73F0DB2DC has been cancelled. Please contact us if you have any questions.; open tasks left: 0 |
| Cancelled order is not written to Tally afterwards | Pass | ORD-D6A73F0DB2DC in Tally 0x after the agent restarted |
| Cancel an order already in Tally: flagged until marked done | Pass | ORD-F8A3B1C05BFF: cancel HTTP 200, flag true; mark done HTTP 200, flag now false |
| Cancel a delivered order is refused | Pass | ORD-0D2CFD2778B2: HTTP 409 {"detail":"Orders in status delivered cannot be cancelled"} |

### 8. Invoices, balance and bills

| Check | Result | Evidence |
|---|---|---|
| Invoice in Tally reaches the cloud, linked to the order | Pass | bill 1 Rs 5664.00 for ORD-0D2CFD2778B2: cloud row ['1', '5664.00', '30dc8014-538c-4bc9-9dc4-b45b13574da2'], order invoiced_at set: t |
| My balance | Pass | Outstanding as per our books: Rs.10664.00 Orders placed but not billed yet: Rs.23910.00 (+ GST as applicable) (As per Tally on 25 Dec 2026, 03:27 PM. Payments made after that may not show yet.) |
| Balance asked in Hinglish ('kitna baaki hai') | Blocked | Free-text questions go through the AI (no Gemini key). |
| My bills lists bills and attaches the latest PDF | Pass | Your recent bills: - Bill 1 (25 Dec 2026): Rs.5664.00 The PDF of bill 1 is attached below. [document Bill-1.pdf] Bill 1   saved to /private/tmp/claude-501/s/087525000916/scratchpad/pilot/wa_media/sim-media-1-Bill-1.pdf \| PDF received: /private/tmp/claude-501/s/087525000916/scratchpad/pilot/wa_media/sim-media-1-Bill-1.pdf |
| Ask for one bill by number | Blocked | Free text, needs the AI (no Gemini key). |
| Bill copy PDF matches the invoice | Pass | Bill-1.pdf matches the fake Tally invoice line for line: Toor Dal 10 Kg 1,650.00; Desi Ghee 4 Nos 2,620.00; Salt & Spice 1 Box 480.00; Freight 100.00; Discount -50.00; CGST/SGST 432.00 each; Total Rs. 5,664.00. Marked 'BILL COPY … not a tax invoice'. |
| Dealer sees only their own invoices in the app | Not run | No dealer user in the demo tenant. |

### 9. Messages after 24 hours and opt-out

| Check | Result | Evidence |
|---|---|---|
| STOP | Pass | You will no longer receive order update messages from us. You can still message us to order anytime. Reply START to turn updates back on. |
| Ordering still works after STOP | Pass | Order ORD-A1DDC5C17DDF (Rs.4790.00 + GST as applicable) is confirmed and queued for dispatch. |
| Opted-out customer is not messaged; skip is logged | Pass | messages sent: 0; audit: ['customer.order_update_skipped', '{"reason": "Customer opted out of WhatsApp updates (replied STOP)", "message": "Your order ORD-A1DDC5C17DDF has been cancelled. Please contact us if you have any questions."}'] |
| START | Pass | Order update messages are turned back on. Reply STOP to turn them off. |
| After 24 h with no template: nothing sent, skip logged | Pass | messages sent: 0; audit: ['customer.order_update_skipped', '{"reason": "Customer last wrote over 24h ago and no order-update template is configured", "message": "Your order ORD-DA93F81B8CD7 has been cancelled. Please contact us if you have any questions."}'] |
| After 24 h with a template: the template is sent | Pass | template config HTTP 200; sent: [('template', 'order_update', ['ORD-85B956D816E1', 'cancelled'])] |
| Template delivered by Meta to a real phone | Not run | Needs real WhatsApp. |

### 10. Media and resilience

| Check | Result | Evidence |
|---|---|---|
| File over 25 MB | Pass | Sorry, we couldn't open the photo or voice note you sent (files must be under 25 MB). Please send it again, or type your order as a message. Our team has also been notified. |
| Same webhook delivered twice is handled once | Pass | replies to the redelivery: 0 |
| AI service unavailable | Pass | Apology sent: "Sorry, we couldn't process your message just now…"; message added to the customer's open escalation task ('2 tin mustard oil bhejo', automatic: ai_failed). |
| /health and the overview after the run | Pass | /health {'status': 'ok', 'service': 'gunina-wa-engine'}; health-summary: {"stale_agent_alert_minutes": 15, "stale_sync_agents": "1 items", "webhook_failures_24h": 6, "pending_approval_orders": 1, "failed_erp_writebacks": 2, "customer_updates_failed_24h": 0, "customer_updates_skipped_24h": 2, "last_customer_update_problem": "Customer last wrote over 24h ago and no order-update template is configured", "tally_cancellat |

## Still to do

- **With Gemini and Sarvam keys:** the 19 blocked checks (typed, voice and photo orders, edits, price
  and policy questions, typed CONFIRM / CANCEL, Hinglish balance and bill requests, language detection).
- **[real Tally]:** Sales Order content on the client's TallyPrime release, and bill copies against
  Tally's printouts.
- **[real WhatsApp]:** the order-update template delivered to a phone, Meta's redelivery, and how
  messages look on a phone.
- **Not run here:** push notifications to staff devices, a dealer user's invoice view, and an agent
  restart in the middle of a write (covered by the agent's automated tests).

## Sign-off

| Run against | Fake Tally (sample data) / WhatsApp simulator |
|---|---|
| Date | 2026-12-25 |
| Tested by | Claude Code, automated driver |
| Failures logged | 0 (2 findings above) |
| Go / no-go | Not a go-live decision: live-service checks still open |
