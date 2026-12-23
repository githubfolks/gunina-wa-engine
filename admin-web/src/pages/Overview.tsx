import { useSession } from "../App.tsx";
import { api, type HealthSummary } from "../api.ts";
import { Badge, Card, ErrorAlert, Loading, PageHead, useLoad } from "../components/ui.tsx";
import { agentHealth, timeAgo } from "../lib.ts";

type Counts = {
  health: HealthSummary | null;
  approvals: number;
  failedWrites: number;
  tallyCancels: number;
};

async function loadCounts(isAdmin: boolean): Promise<Counts> {
  if (isAdmin) {
    const health = await api.health();
    return {
      health,
      approvals: health.pending_approval_orders,
      failedWrites: health.failed_erp_writebacks,
      tallyCancels: health.tally_cancellations_pending,
    };
  }
  // Managers can't read the admin health summary; count from their own endpoints.
  const [approvals, cancels, orders] = await Promise.all([
    api.approvals(),
    api.orders({ tally_cancel_required: true }),
    api.orders({ limit: 500 }),
  ]);
  return {
    health: null,
    approvals: approvals.length,
    failedWrites: orders.filter((o) => o.erp_sync_status === "failed").length,
    tallyCancels: cancels.length,
  };
}

function Tile({
  label,
  value,
  note,
  href,
  level,
}: {
  label: string;
  value: number;
  note: string;
  href?: string;
  level?: "warn" | "bad";
}) {
  const cls = `tile${value > 0 && level ? ` ${level}` : ""}`;
  const body = (
    <>
      <span className="tile-label">{label}</span>
      <span className="tile-value">{value}</span>
      <span className="tile-note">{note}</span>
    </>
  );
  return href ? (
    <a className={cls} href={href}>
      {body}
    </a>
  ) : (
    <div className={cls}>{body}</div>
  );
}

export function OverviewPage() {
  const { user } = useSession();
  const isAdmin = user.role === "admin";
  const { data, error, loading } = useLoad(() => loadCounts(isAdmin), [isAdmin]);

  return (
    <>
      <PageHead
        title={`Good ${greeting()}, ${user.full_name.split(" ")[0]}`}
        subtitle="What needs attention today."
      />
      <ErrorAlert error={error} />
      {loading && !data ? (
        <Loading />
      ) : data ? (
        <div className="stack">
          <div className="tiles">
            <Tile
              label="Waiting for credit approval"
              value={data.approvals}
              note="Orders over the customer's credit limit"
              href="#/approvals"
              level="warn"
            />
            <Tile
              label="Failed Tally writes"
              value={data.failedWrites}
              note="Fix in Tally, then requeue"
              href="#/orders?filter=failed"
              level="bad"
            />
            <Tile
              label="Cancel in Tally"
              value={data.tallyCancels}
              note="Cancelled here, Sales Order still in Tally"
              href="#/orders?filter=tally-cancel"
              level="warn"
            />
            {data.health && (
              <>
                <Tile
                  label="Updates not delivered (24h)"
                  value={
                    data.health.customer_updates_failed_24h +
                    data.health.customer_updates_skipped_24h
                  }
                  note={`${data.health.customer_updates_failed_24h} failed · ${data.health.customer_updates_skipped_24h} skipped`}
                  href="#/whatsapp"
                  level="bad"
                />
                <Tile
                  label="Messages the bot couldn't process (24h)"
                  value={data.health.webhook_failures_24h}
                  note="Customers got a fallback reply"
                  level="warn"
                />
              </>
            )}
          </div>

          {data.health && data.health.last_customer_update_problem && (
            <div className="alert warning">
              <strong>Latest undelivered customer update:</strong>{" "}
              {data.health.last_customer_update_problem}.{" "}
              <a href="#/whatsapp">Check WhatsApp settings</a>
            </div>
          )}

          {data.health && (
            <Card
              title="Tally sync agents"
              subtitle={`Marked offline after ${data.health.stale_agent_alert_minutes} minutes without contact`}
              actions={
                <a className="btn sm" href="#/tally">
                  Manage
                </a>
              }
            >
              {data.health.stale_sync_agents.length === 0 ? (
                <div className="row">
                  <Badge tone="success">All agents online</Badge>
                </div>
              ) : (
                <div className="stack">
                  {data.health.stale_sync_agents.map((a) => {
                    const h = agentHealth(a, data.health!.stale_agent_alert_minutes);
                    return (
                      <div key={a.id} className="row">
                        <Badge tone={h.tone}>{h.label}</Badge>
                        <span className="cell-main">{a.device_name}</span>
                        <span className="cell-sub">
                          last contact {timeAgo(a.last_heartbeat_at)}
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}
            </Card>
          )}
        </div>
      ) : null}
    </>
  );
}

function greeting(): string {
  const h = new Date().getHours();
  return h < 12 ? "morning" : h < 17 ? "afternoon" : "evening";
}
