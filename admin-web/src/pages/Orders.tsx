import { useState } from "react";
import { api, type OrderRead } from "../api.ts";
import {
  Badge,
  Card,
  Empty,
  ErrorAlert,
  Loading,
  Modal,
  PageHead,
  useAction,
  useLoad,
} from "../components/ui.tsx";
import { CANCELLABLE, erpStatus, formatDate, formatMoney, orderStatus } from "../lib.ts";

type Filter = "all" | "approval" | "active" | "failed" | "tally-cancel" | "cancelled";

const FILTERS: { id: Filter; label: string }[] = [
  { id: "all", label: "All" },
  { id: "approval", label: "Awaiting approval" },
  { id: "active", label: "In progress" },
  { id: "failed", label: "Failed in Tally" },
  { id: "tally-cancel", label: "Cancel in Tally" },
  { id: "cancelled", label: "Cancelled" },
];

const ACTIVE = new Set(["confirmed", "synced_to_tally", "packed", "dispatched"]);

function initialFilter(): Filter {
  const q = new URLSearchParams(window.location.hash.split("?")[1] ?? "");
  const f = q.get("filter") as Filter | null;
  return f && FILTERS.some((x) => x.id === f) ? f : "all";
}

async function loadOrders(filter: Filter): Promise<OrderRead[]> {
  switch (filter) {
    case "approval":
      return api.orders({ status: "pending_approval" });
    case "cancelled":
      return api.orders({ status: "cancelled" });
    case "tally-cancel":
      return api.orders({ tally_cancel_required: true });
    case "failed":
      return (await api.orders({ limit: 500 })).filter((o) => o.erp_sync_status === "failed");
    case "active":
      return (await api.orders({ limit: 500 })).filter((o) => ACTIVE.has(o.status));
    default:
      return api.orders();
  }
}

export function OrdersPage() {
  const [filter, setFilter] = useState<Filter>(initialFilter);
  const { data, error, loading, reload } = useLoad(() => loadOrders(filter), [filter]);
  const [cancelling, setCancelling] = useState<OrderRead | null>(null);
  const { busy, run } = useAction();

  return (
    <>
      <PageHead title="Orders" subtitle="Every WhatsApp order, its approval and its Tally status." />
      <div className="stack">
        <div className="row">
          <div className="segmented" role="tablist">
            {FILTERS.map((f) => (
              <button
                key={f.id}
                role="tab"
                aria-selected={filter === f.id}
                className={filter === f.id ? "on" : ""}
                onClick={() => setFilter(f.id)}
              >
                {f.label}
              </button>
            ))}
          </div>
        </div>
        {filter === "tally-cancel" && (
          <div className="alert info">
            These orders were cancelled after their Sales Order reached Tally. Cancel the Sales
            Order in Tally (Alt+X on the voucher), then mark it done here.
          </div>
        )}
        <ErrorAlert error={error} />
        <Card flush>
          {loading && !data ? (
            <Loading />
          ) : !data?.length ? (
            <Empty title="No orders here">Orders placed on WhatsApp appear in this list.</Empty>
          ) : (
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Order</th>
                    <th>Customer</th>
                    <th className="num">Amount</th>
                    <th>Status</th>
                    <th>Tally</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {data.map((o) => {
                    const st = orderStatus(o.status);
                    const erp = erpStatus(o.erp_sync_status);
                    return (
                      <tr key={o.id}>
                        <td>
                          <div className="cell-main mono">{o.order_reference}</div>
                          <div className="cell-sub">{formatDate(o.created_at)}</div>
                        </td>
                        <td>{o.customer_name ?? "—"}</td>
                        <td className="num">{formatMoney(o.total_amount)}</td>
                        <td>
                          <Badge tone={st.tone}>{st.label}</Badge>
                          {o.cancel_reason && <div className="cell-sub">{o.cancel_reason}</div>}
                        </td>
                        <td>
                          <Badge tone={erp.tone}>{erp.label}</Badge>
                          {o.tally_voucher_id && (
                            <div className="cell-sub mono">{o.tally_voucher_id}</div>
                          )}
                          {o.tally_cancel_required && (
                            <div>
                              <Badge tone="warning">Cancel in Tally</Badge>
                            </div>
                          )}
                        </td>
                        <td className="num">
                          <div className="row" style={{ justifyContent: "flex-end" }}>
                            {o.erp_sync_status === "failed" && o.status !== "cancelled" && (
                              <button
                                className="btn sm"
                                disabled={busy}
                                onClick={() =>
                                  run(() => api.requeueOrder(o.id), "Sent back to the Tally queue").then(
                                    (ok) => ok && reload(),
                                  )
                                }
                              >
                                Requeue
                              </button>
                            )}
                            {o.tally_cancel_required && (
                              <button
                                className="btn sm primary"
                                disabled={busy}
                                onClick={() =>
                                  run(() => api.tallyCancelDone(o.id), "Marked as cancelled in Tally").then(
                                    (ok) => ok && reload(),
                                  )
                                }
                              >
                                Done in Tally
                              </button>
                            )}
                            {CANCELLABLE.has(o.status) && (
                              <button className="btn sm danger" onClick={() => setCancelling(o)}>
                                Cancel
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      </div>
      {cancelling && (
        <CancelDialog
          order={cancelling}
          onClose={() => setCancelling(null)}
          onDone={() => {
            setCancelling(null);
            reload();
          }}
        />
      )}
    </>
  );
}

function CancelDialog({
  order,
  onClose,
  onDone,
}: {
  order: OrderRead;
  onClose: () => void;
  onDone: () => void;
}) {
  const [reason, setReason] = useState("");
  const { busy, run } = useAction();
  const inTally = order.erp_sync_status === "synced";
  return (
    <Modal
      title={`Cancel ${order.order_reference}?`}
      subtitle={`${order.customer_name ?? "The customer"} · ${formatMoney(order.total_amount)}`}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Keep order
          </button>
          <button
            className="btn danger-solid"
            disabled={busy || reason.trim().length < 3}
            onClick={() =>
              run(() => api.cancelOrder(order.id, reason.trim()), "Order cancelled").then(
                (ok) => ok && onDone(),
              )
            }
          >
            Cancel order
          </button>
        </>
      }
    >
      <label className="field">
        Reason
        <input
          autoFocus
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder="e.g. Customer called to cancel"
          maxLength={500}
        />
        <span className="field-hint">Kept in the audit log. The customer is told on WhatsApp.</span>
      </label>
      {inTally && (
        <div className="alert warning">
          This order is already in Tally as Sales Order{" "}
          <span className="mono">{order.tally_voucher_id}</span>. After cancelling here, cancel it
          in Tally too.
        </div>
      )}
    </Modal>
  );
}
