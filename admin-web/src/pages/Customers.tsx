import { useMemo, useState } from "react";
import { api, type CustomerRead, type RegistrationRead } from "../api.ts";
import { Badge, Card, Empty, ErrorAlert, Loading, Modal, PageHead, useAction, useLoad } from "../components/ui.tsx";
import { formatMoney, timeAgo } from "../lib.ts";

const LANGUAGE_NAMES = { en: "English", hi: "Hinglish" } as const;

/** The select shows a language only when someone chose it; otherwise "Automatic". */
function languageChoice(c: CustomerRead): "" | "en" | "hi" {
  return c.reply_language && c.reply_language_source !== "auto" ? c.reply_language : "";
}

export function CustomersPage() {
  const { data, error, loading, reload } = useLoad(() =>
    Promise.all([api.customers(), api.salesReps()]),
  );
  const [query, setQuery] = useState("");
  const { busy, run } = useAction();

  const [customers, reps] = data ?? [[], []];
  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return customers;
    return customers.filter(
      (c: CustomerRead) =>
        c.name.toLowerCase().includes(q) ||
        (c.whatsapp_phone ?? "").includes(q) ||
        (c.tally_ledger_name ?? "").toLowerCase().includes(q),
    );
  }, [customers, query]);

  return (
    <>
      <PageHead
        title="Customers"
        subtitle="Synced from Tally's Sundry Debtors. Assign each customer a sales rep for their tasks and escalations, and choose the language the WhatsApp bot replies in."
        actions={
          <input
            placeholder="Search name, ledger or phone"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            style={{ width: 260 }}
          />
        }
      />
      <RegistrationsCard />
      <ErrorAlert error={error} />
      <Card flush>
        {loading && !data ? (
          <Loading />
        ) : !shown.length ? (
          <Empty title={query ? "No matches" : "No customers yet"}>
            {query ? "Try another search." : "Customers arrive with the first Tally sync."}
          </Empty>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Customer</th>
                  <th>WhatsApp</th>
                  <th className="num">Outstanding</th>
                  <th className="num">Credit limit</th>
                  <th>Sales rep</th>
                  <th>Bot language</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((c) => (
                  <tr key={c.id}>
                    <td>
                      <div className="cell-main">
                        {c.name}
                        {!c.is_active && (
                          <span
                            style={{ marginLeft: 8 }}
                            title="This ledger is no longer in Tally's Sundry Debtors, so the WhatsApp bot treats the number as unregistered. It comes back if the ledger is restored."
                          >
                            <Badge tone="neutral">Not in Tally</Badge>
                          </span>
                        )}
                      </div>
                      <div className="cell-sub">
                        {!c.tally_ledger_name
                          ? "Not linked to Tally · "
                          : c.tally_ledger_name !== c.name
                            ? `Ledger: ${c.tally_ledger_name} · `
                            : ""}
                        synced {timeAgo(c.last_synced_at)}
                      </div>
                    </td>
                    <td className="mono">
                      {c.whatsapp_phone ? (
                        `+${c.whatsapp_phone}`
                      ) : (
                        <span
                          className="cell-sub"
                          title="This ledger was deleted in Tally and a new ledger now uses its mobile number. Its orders and bills stay here."
                        >
                          Moved to new ledger
                        </span>
                      )}
                    </td>
                    <td className="num">{formatMoney(c.ledger_balance)}</td>
                    <td className="num">{formatMoney(c.credit_limit)}</td>
                    <td>
                      <select
                        aria-label={`Sales rep for ${c.name}`}
                        value={c.assigned_sales_rep_id ?? ""}
                        disabled={busy}
                        onChange={(e) =>
                          run(
                            () => api.assignRep(c.id, e.target.value || null),
                            e.target.value ? "Sales rep assigned" : "Sales rep removed",
                          ).then((ok) => ok && reload())
                        }
                      >
                        <option value="">Unassigned (all reps)</option>
                        {reps.map((r) => (
                          <option key={r.id} value={r.id}>
                            {r.full_name}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td>
                      <select
                        aria-label={`Bot language for ${c.name}`}
                        value={languageChoice(c)}
                        disabled={busy}
                        onChange={(e) => {
                          const value = e.target.value as "" | "en" | "hi";
                          run(
                            () => api.setReplyLanguage(c.id, value || null),
                            value ? `Replies in ${LANGUAGE_NAMES[value]}` : "Language set to automatic",
                          ).then((ok) => ok && reload());
                        }}
                      >
                        <option value="">
                          Automatic
                          {c.reply_language_source === "auto" && c.reply_language
                            ? ` (now ${LANGUAGE_NAMES[c.reply_language]})`
                            : ""}
                        </option>
                        <option value="en">English</option>
                        <option value="hi">Hinglish</option>
                      </select>
                      {c.reply_language_source === "customer" && (
                        <div className="cell-sub">Chosen by customer</div>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </>
  );
}

/** WhatsApp numbers not in Tally that asked to register: staff create the ledger in Tally
 * (it's linked at the next sync) or decline. */
function RegistrationsCard() {
  const { data, error, reload } = useLoad(() => api.registrations("pending"));
  const [declining, setDeclining] = useState<RegistrationRead | null>(null);
  const [reason, setReason] = useState("");
  const { busy, run } = useAction();
  if (!data?.length && !error) return null;

  return (
    <Card
      title="Registration requests"
      subtitle="Shops not in Tally that asked to order on WhatsApp. Create each one's ledger in Tally under Sundry Debtors with this mobile number: the next sync links it and tells the shop it can order."
      actions={<Badge tone="warning">{data?.length ?? 0} waiting</Badge>}
      flush
    >
      <ErrorAlert error={error} />
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Shop</th>
              <th>WhatsApp</th>
              <th>GSTIN</th>
              <th>Asked</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {(data ?? []).map((r) => (
              <tr key={r.id}>
                <td>
                  <div className="cell-main">{r.shop_name}</div>
                  <div className="cell-sub">{r.city ?? "City not given"}</div>
                </td>
                <td className="mono">+{r.whatsapp_phone}</td>
                <td className="mono">{r.gstin ?? "—"}</td>
                <td>{timeAgo(r.created_at)}</td>
                <td>
                  <button className="btn" onClick={() => setDeclining(r)}>
                    Decline
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {declining && (
        <Modal
          title={`Decline ${declining.shop_name ?? "this shop"}?`}
          subtitle="The shop is told on WhatsApp that it couldn't be registered and to contact your sales desk."
          onClose={() => setDeclining(null)}
          footer={
            <>
              <button className="btn" onClick={() => setDeclining(null)}>
                Cancel
              </button>
              <button
                className="btn danger"
                disabled={busy}
                onClick={() =>
                  run(() => api.declineRegistration(declining.id, reason.trim() || null), "Request declined").then((ok) => {
                    if (ok) {
                      setDeclining(null);
                      setReason("");
                      reload();
                    }
                  })
                }
              >
                Decline
              </button>
            </>
          }
        >
          <label className="field">
            Reason (for your records, optional)
            <input value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
          </label>
        </Modal>
      )}
    </Card>
  );
}
