import { useEffect, useState } from "react";
import { api, type SyncAgentRead } from "../api.ts";
import {
  Badge,
  Card,
  CopyButton,
  Empty,
  ErrorAlert,
  Loading,
  Modal,
  PageHead,
  useAction,
  useLoad,
} from "../components/ui.tsx";
import { agentHealth, timeAgo } from "../lib.ts";

const STALE_MINUTES = 15;

export function TallyPage() {
  return (
    <>
      <PageHead
        title="Tally sync"
        subtitle="The sync agent runs on the PC with TallyPrime. It sends stock, customers and invoices, and writes approved orders into Tally."
      />
      <div className="stack">
        <AgentsCard />
        <CreditCard />
        <BillDetailsCard />
      </div>
    </>
  );
}

function AgentsCard() {
  const { data, error, loading, reload } = useLoad(() => api.syncAgents());
  const [creating, setCreating] = useState(false);
  const [revoking, setRevoking] = useState<SyncAgentRead | null>(null);
  const { busy, run } = useAction();

  return (
    <Card
      title="Sync agents"
      subtitle="One per Tally company. Setup steps: docs/TALLY_SYNC_AGENT_SETUP.md"
      actions={
        <button className="btn primary sm" onClick={() => setCreating(true)}>
          New agent token
        </button>
      }
      flush
    >
      <ErrorAlert error={error} />
      {loading && !data ? (
        <Loading />
      ) : !data?.length ? (
        <Empty title="No agents yet">Create a token, then install the agent on the Tally PC.</Empty>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Device</th>
                <th>Status</th>
                <th>Last contact</th>
                <th>Versions</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {data.map((a) => {
                const h = agentHealth(a, STALE_MINUTES);
                return (
                  <tr key={a.id}>
                    <td className="cell-main">{a.device_name}</td>
                    <td>
                      <Badge tone={h.tone}>{h.label}</Badge>
                    </td>
                    <td>{timeAgo(a.last_heartbeat_at)}</td>
                    <td className="cell-sub">
                      Agent {a.agent_version ?? "—"} · Tally {a.tally_version ?? "—"}
                    </td>
                    <td className="num">
                      {!a.is_revoked && (
                        <button className="btn sm danger" disabled={busy} onClick={() => setRevoking(a)}>
                          Revoke
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {creating && (
        <CreateAgentDialog
          onClose={() => {
            setCreating(false);
            reload();
          }}
        />
      )}
      {revoking && (
        <Modal
          title={`Revoke ${revoking.device_name}?`}
          subtitle="The agent stops syncing immediately. Orders wait in the cloud until a new agent connects."
          onClose={() => setRevoking(null)}
          footer={
            <>
              <button className="btn" onClick={() => setRevoking(null)}>
                Cancel
              </button>
              <button
                className="btn danger-solid"
                disabled={busy}
                onClick={() =>
                  run(() => api.revokeSyncAgent(revoking.id), "Agent revoked").then((ok) => {
                    setRevoking(null);
                    if (ok) reload();
                  })
                }
              >
                Revoke
              </button>
            </>
          }
        />
      )}
    </Card>
  );
}

function CreateAgentDialog({ onClose }: { onClose: () => void }) {
  const [name, setName] = useState("");
  const [token, setToken] = useState<string | null>(null);
  const { busy, run } = useAction();

  if (token) {
    return (
      <Modal
        title="Agent token created"
        subtitle="Copy it now: it is shown only once. Put it in SYNC_AGENT_TOKEN in the agent's .env file."
        onClose={onClose}
        footer={
          <button className="btn primary" onClick={onClose}>
            I've saved it
          </button>
        }
      >
        <div className="secret">
          <span className="mono" style={{ flex: 1 }}>
            {token}
          </span>
          <CopyButton text={token} />
        </div>
      </Modal>
    );
  }
  return (
    <Modal
      title="New agent token"
      subtitle="Name it after the PC it will run on."
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Cancel
          </button>
          <button
            className="btn primary"
            disabled={busy || name.trim().length < 2}
            onClick={() =>
              run(async () => setToken((await api.createSyncAgent(name.trim())).device_token))
            }
          >
            Create token
          </button>
        </>
      }
    >
      <label className="field">
        Device name
        <input value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. accounts-pc" autoFocus />
      </label>
    </Modal>
  );
}

function CreditCard() {
  const { data, error, reload } = useLoad(() => api.creditSettings());
  const [days, setDays] = useState("");
  const { busy, run } = useAction();
  useEffect(() => {
    if (data) setDays(String(data.exposure_max_days));
  }, [data]);
  const n = Number(days);
  const valid = Number.isInteger(n) && n >= 1 && n <= 365;

  return (
    <Card
      title="Credit exposure"
      subtitle="A customer's exposure is their Tally outstanding plus orders Tally doesn't count yet. An order in Tally counts until its invoice syncs, or at most this many days."
    >
      <ErrorAlert error={error} />
      <div className="row" style={{ alignItems: "flex-end" }}>
        <label className="field" style={{ width: 220 }}>
          Maximum days
          <input type="number" min={1} max={365} value={days} onChange={(e) => setDays(e.target.value)} />
          <span className="field-hint">1–365, default 30</span>
        </label>
        <button
          className="btn primary"
          disabled={busy || !valid || n === data?.exposure_max_days}
          onClick={() => run(() => api.saveCreditSettings(n), "Credit setting saved").then((ok) => ok && reload())}
        >
          Save
        </button>
      </div>
    </Card>
  );
}

const GSTIN_PATTERN = /^[0-9]{2}[A-Z0-9]{13}$/;

function BillDetailsCard() {
  const { data, error, reload } = useLoad(() => api.businessProfile());
  const [address, setAddress] = useState("");
  const [gstin, setGstin] = useState("");
  const { busy, run } = useAction();
  useEffect(() => {
    if (data) {
      setAddress(data.business_address ?? "");
      setGstin(data.business_gstin ?? "");
    }
  }, [data]);
  const cleanGstin = gstin.replace(/\s+/g, "").toUpperCase();
  const valid = cleanGstin === "" || GSTIN_PATTERN.test(cleanGstin);
  const changed =
    address.trim() !== (data?.business_address ?? "") || cleanGstin !== (data?.business_gstin ?? "");

  return (
    <Card
      title="Bill copy details"
      subtitle="Printed at the top of the bill copies customers get on WhatsApp and in the app. Customer GSTINs, addresses and HSN codes come from Tally."
    >
      <ErrorAlert error={error} />
      <label className="field">
        Business address
        <textarea rows={3} maxLength={500} value={address} onChange={(e) => setAddress(e.target.value)} />
      </label>
      <div className="row" style={{ alignItems: "flex-end" }}>
        <label className="field" style={{ width: 260 }}>
          GSTIN
          <input value={gstin} maxLength={20} onChange={(e) => setGstin(e.target.value)} placeholder="e.g. 08ABCDE1234F1Z5" />
          <span className="field-hint">{valid ? "15 characters; leave empty to hide" : "Not a valid GSTIN"}</span>
        </label>
        <button
          className="btn primary"
          disabled={busy || !valid || !changed}
          onClick={() =>
            run(
              () => api.saveBusinessProfile({ business_address: address.trim() || null, business_gstin: cleanGstin || null }),
              "Bill copy details saved",
            ).then((ok) => ok && reload())
          }
        >
          Save
        </button>
      </div>
    </Card>
  );
}
