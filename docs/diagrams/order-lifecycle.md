# Order lifecycle

From a customer's WhatsApp message to delivery and the Tally invoice. Order status is shown as
`status / erp_sync_status`.

```mermaid
sequenceDiagram
    autonumber
    actor C as Customer (WhatsApp)
    participant M as Meta Cloud API
    participant API as Backend API
    participant W as ARQ worker
    participant AI as Gemini / Sarvam
    participant DB as PostgreSQL
    actor MG as Manager (app)
    actor R as Sales rep (app)
    participant A as Sync agent
    participant T as TallyPrime

    %% ---------- Draft ----------
    C->>M: "2 bag atta, 5 ghee" (text / voice / image)
    M->>API: POST /webhooks/whatsapp/{tenant_slug}
    API->>DB: store webhook_event (dedupe by message id)
    API->>W: enqueue wa-event:{id}
    W->>M: download media (if any)
    W->>AI: speech-to-text, extract items
    W->>DB: match catalog (pgvector), price items
    alt unmapped or unpriced items
        W->>M: ask customer to clarify
    else all items matched
        W->>DB: save draft on conversation (prices, created_at)
        W->>M: order summary + "reply CONFIRM to place,<br/>or CANCEL to discard"
    end
    M->>C: summary

    %% ---------- Confirm ----------
    C->>M: "CONFIRM" (or "CANCEL")
    M->>API: webhook
    API->>W: enqueue
    alt customer cancels
        W->>DB: clear draft (no order created)
        W->>M: draft cancelled, send a new list anytime
    else draft older than 24h
        W->>M: draft expired, please re-order
    else prices changed since summary
        W->>M: new summary, confirm again
    else low-confidence confirmation
        W->>M: ask again (no order placed)
    else confirmed
        W->>DB: lock conversation, compute credit exposure<br/>(ledger balance + orders Tally doesn't count yet)
        alt exposure + order > credit limit
            W->>DB: order pending_approval / not_ready<br/>+ credit_approval task (manager)
            W-->>MG: push: approval needed
            W->>M: order received, awaiting approval
        else within limit
            W->>DB: order confirmed / queued<br/>+ dispatch task (customer's rep)
            W-->>R: push: new order
            W->>M: order confirmed (ORD-...)
        end
    end
    M->>C: reply

    %% ---------- Approval ----------
    opt credit approval
        alt approved
            MG->>API: POST /tasks/{id}/approve
            API->>DB: order confirmed / queued + dispatch task
            API->>M: text (within 24h) or template
        else rejected
            MG->>API: POST /tasks/{id}/reject
            API->>DB: order rejected / not_ready
            API->>M: text or template (skipped + audited if neither)
        end
        M->>C: approval / rejection update
    end

    %% ---------- Write to Tally ----------
    loop every 5 min
        A->>API: GET /sync/outbound/orders (queued only)
        API-->>A: orders
        A->>T: import Sales Order (ORD- reference)
        alt Tally accepted
            A->>API: POST /sync/outbound/orders/{ref}/ack synced + voucher id
            API->>DB: synced_to_tally / synced
        else Tally rejected
            A->>API: ack failed
            API->>DB: erp failed (admin can erp-requeue)
        else Tally closed / internet down
            A->>A: keep in SQLite queue, retry next cycle
        end
    end

    %% ---------- Fulfilment ----------
    R->>API: advance task: packed
    API->>DB: order packed
    API->>M: status update to customer
    R->>API: advance task: dispatched
    API->>DB: order dispatched
    API->>M: status update to customer
    R->>API: advance task: delivered
    API->>DB: order delivered, dispatch task completed
    API->>M: status update to customer
    M->>C: packed / dispatched / delivered

    %% ---------- Invoice ----------
    Note over T: Accountant makes Sales Invoice<br/>against the Sales Order
    loop every 5 min
        A->>T: export debtors + last 7 days of sales invoices
        A->>API: POST /sync/inbound/customers (new ledger balance)
        A->>API: POST /sync/inbound/invoices (refs ORD-...)
        API->>DB: upsert invoice by GUID, set order.invoiced_at
    end
    Note over DB: Order leaves credit exposure once a customer sync<br/>after invoiced_at carries it in the ledger balance<br/>(or after exposure_max_days, default 30)
    Note over C,API: Dealer sees the invoice in the app<br/>(PDF button only if a PDF exists)
```

Not shown: a message that keeps failing is retried up to 5 times, then the customer gets a
fallback reply and an escalation task goes to their rep (all reps if none is assigned).
