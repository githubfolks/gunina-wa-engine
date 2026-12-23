import { useMemo, useState } from "react";
import { api, type CustomerRead } from "../api.ts";
import { Card, Empty, ErrorAlert, Loading, PageHead, useAction, useLoad } from "../components/ui.tsx";
import { formatMoney, timeAgo } from "../lib.ts";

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
        c.whatsapp_phone.includes(q) ||
        (c.tally_ledger_name ?? "").toLowerCase().includes(q),
    );
  }, [customers, query]);

  return (
    <>
      <PageHead
        title="Customers"
        subtitle="Synced from Tally's Sundry Debtors. Assign each customer a sales rep for their tasks and escalations."
        actions={
          <input
            placeholder="Search name, ledger or phone"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            style={{ width: 260 }}
          />
        }
      />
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
                </tr>
              </thead>
              <tbody>
                {shown.map((c) => (
                  <tr key={c.id}>
                    <td>
                      <div className="cell-main">{c.name}</div>
                      <div className="cell-sub">
                        {!c.tally_ledger_name
                          ? "Not linked to Tally · "
                          : c.tally_ledger_name !== c.name
                            ? `Ledger: ${c.tally_ledger_name} · `
                            : ""}
                        synced {timeAgo(c.last_synced_at)}
                      </div>
                    </td>
                    <td className="mono">+{c.whatsapp_phone}</td>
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
