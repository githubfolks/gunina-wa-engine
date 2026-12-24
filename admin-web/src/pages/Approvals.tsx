import { useState } from "react";
import { api, type TaskRead } from "../api.ts";
import {
  Card,
  Empty,
  ErrorAlert,
  Loading,
  Modal,
  PageHead,
  useAction,
  useLoad,
} from "../components/ui.tsx";
import { formatDate } from "../lib.ts";

type Decision = { task: TaskRead; kind: "approve" | "reject" };

export function ApprovalsPage() {
  const { data, error, loading, reload } = useLoad(() => api.approvals());
  const [decision, setDecision] = useState<Decision | null>(null);

  return (
    <>
      <PageHead
        title="Credit approvals"
        subtitle="Orders that would take a customer over their credit limit. Approving sends them to Tally."
      />
      <ErrorAlert error={error} />
      <Card flush>
        {loading && !data ? (
          <Loading />
        ) : !data?.length ? (
          <Empty title="Nothing waiting">New over-limit orders will show up here.</Empty>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Order</th>
                  <th>Customer</th>
                  <th>Why</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {data.map((t) => (
                  <tr key={t.id}>
                    <td>
                      <div className="cell-main mono">{t.order_reference ?? "—"}</div>
                      <div className="cell-sub">{formatDate(t.created_at)}</div>
                    </td>
                    <td>
                      <div className="cell-main">{t.customer_name ?? "—"}</div>
                      <div className="cell-sub">{t.customer_phone}</div>
                    </td>
                    <td className="cell-sub" style={{ maxWidth: 360 }}>
                      {t.notes}
                    </td>
                    <td className="num">
                      <div className="row" style={{ justifyContent: "flex-end" }}>
                        <button className="btn sm danger" onClick={() => setDecision({ task: t, kind: "reject" })}>
                          Reject
                        </button>
                        <button className="btn sm primary" onClick={() => setDecision({ task: t, kind: "approve" })}>
                          Approve
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
      {decision && (
        <DecisionDialog
          decision={decision}
          onClose={() => setDecision(null)}
          onDone={() => {
            setDecision(null);
            reload();
          }}
        />
      )}
    </>
  );
}

function DecisionDialog({
  decision,
  onClose,
  onDone,
}: {
  decision: Decision;
  onClose: () => void;
  onDone: () => void;
}) {
  const [notes, setNotes] = useState("");
  const { busy, run } = useAction();
  const approve = decision.kind === "approve";
  const ref = decision.task.order_reference ?? "this order";
  return (
    <Modal
      title={approve ? `Approve ${ref}?` : `Reject ${ref}?`}
      subtitle={
        approve
          ? "The order goes to Tally and the customer's sales rep gets a dispatch task."
          : "The order is closed. The customer is told our team will contact them."
      }
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Back
          </button>
          <button
            className={`btn ${approve ? "primary" : "danger-solid"}`}
            disabled={busy}
            onClick={() =>
              run(
                () =>
                  approve
                    ? api.approve(decision.task.id, notes.trim() || undefined)
                    : api.reject(decision.task.id, notes.trim() || undefined),
                approve ? "Order approved" : "Order rejected",
              ).then((ok) => ok && onDone())
            }
          >
            {approve ? "Approve" : "Reject"}
          </button>
        </>
      }
    >
      <label className="field">
        Note <span className="field-hint">Optional, kept with the task</span>
        <input value={notes} onChange={(e) => setNotes(e.target.value)} maxLength={1000} />
      </label>
    </Modal>
  );
}
