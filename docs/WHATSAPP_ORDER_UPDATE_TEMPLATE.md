# WhatsApp order-update template

Gunina messages customers when a manager approves or rejects an order that needed credit
approval.

WhatsApp only allows free-text business messages within **24 hours** of the customer's last
message. Approvals often take longer than that. After 24 hours, WhatsApp only delivers
messages that use a **template Meta has approved**. Without a template, the update is not
sent: it is recorded in the audit log (`customer.order_update_skipped`) so staff can phone
the customer instead.

## 1. Create the template in Meta

In **WhatsApp Manager → Message templates → Create template**:

| Field | Value |
|---|---|
| Category | **Utility** |
| Name | e.g. `order_update` (lowercase letters, digits and underscores) |
| Language | The language your customers use, e.g. English (`en`) |
| Body | Must contain exactly two variables, in this order: `{{1}}` = order reference, `{{2}}` = status |

Example body:

> Update on your order {{1}}: it has been {{2}}. Reply to this message if you have any questions.

Gunina fills `{{2}}` with:

- `approved and will be dispatched soon`
- `could not be approved; our team will contact you`

Submit it and wait for Meta's approval (usually minutes, sometimes up to a day).

## 2. Tell Gunina the template name

A tenant admin sets it once in the admin console: **WhatsApp → Order update template**, with
the name exactly as approved (e.g. `order_update`) and its language code (e.g. `en`).

(API: `PUT /api/v1/admin/whatsapp-templates` with
`{"order_update_template": "order_update", "template_language": "en"}`.)

`GET /api/v1/admin/whatsapp-config` shows the current setting. Send
`"order_update_template": null` to stop using a template.

## What the customer receives

| When the decision is made | Message sent |
|---|---|
| Within 24h of the customer's last WhatsApp message | Free-text message with order reference and amount |
| Later, template configured | The approved template |
| Later, no template | Nothing. The skipped update is logged for staff follow-up |
