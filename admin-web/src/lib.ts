// Pure helpers: no DOM, no React, so they run under `node --test`.

export type Tone = "neutral" | "info" | "success" | "warning" | "danger";

/** A readable message from a FastAPI error body (string detail or validation list). */
export function errorMessage(status: number, payload: unknown): string {
  const detail = (payload as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail) && detail.length) {
    return detail
      .map((d: { loc?: unknown[]; msg?: string }) => {
        const field = (d.loc ?? []).filter((p) => p !== "body").join(".");
        return field ? `${field}: ${d.msg ?? "invalid"}` : (d.msg ?? "invalid");
      })
      .join("; ");
  }
  if (status === 403) return "You don't have permission to do that.";
  if (status === 404) return "Not found.";
  if (status >= 500) return "The server had a problem. Try again in a moment.";
  return `Request failed (${status}).`;
}

const inr = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  maximumFractionDigits: 2,
});

export function formatMoney(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? inr.format(n) : String(value);
}

export function formatDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleString("en-IN", {
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function timeAgo(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return "never";
  const secs = Math.round((now.getTime() - new Date(iso).getTime()) / 1000);
  if (secs < 60) return "just now";
  const mins = Math.round(secs / 60);
  if (mins < 60) return `${mins} min ago`;
  const hours = Math.round(mins / 60);
  if (hours < 48) return `${hours} h ago`;
  return `${Math.round(hours / 24)} days ago`;
}

const ORDER_STATUS: Record<string, { label: string; tone: Tone }> = {
  pending_approval: { label: "Awaiting approval", tone: "warning" },
  confirmed: { label: "Confirmed", tone: "info" },
  synced_to_tally: { label: "In Tally", tone: "info" },
  packed: { label: "Packed", tone: "info" },
  dispatched: { label: "Dispatched", tone: "info" },
  delivered: { label: "Delivered", tone: "success" },
  rejected: { label: "Rejected", tone: "danger" },
  cancelled: { label: "Cancelled", tone: "neutral" },
  draft: { label: "Draft", tone: "neutral" },
};

export function orderStatus(status: string): { label: string; tone: Tone } {
  return ORDER_STATUS[status] ?? { label: status.replace(/_/g, " "), tone: "neutral" };
}

const ERP_STATUS: Record<string, { label: string; tone: Tone }> = {
  not_ready: { label: "Not sent", tone: "neutral" },
  queued: { label: "Queued", tone: "info" },
  synced: { label: "In Tally", tone: "success" },
  failed: { label: "Failed", tone: "danger" },
};

export function erpStatus(status: string): { label: string; tone: Tone } {
  return ERP_STATUS[status] ?? { label: status, tone: "neutral" };
}

/** Orders staff may cancel (mirrors the backend's CANCELLABLE_STATUSES). */
export const CANCELLABLE = new Set([
  "pending_approval",
  "confirmed",
  "synced_to_tally",
  "packed",
  "dispatched",
]);

export function agentHealth(
  agent: { is_revoked: boolean; last_heartbeat_at: string | null },
  staleMinutes: number,
  now: Date = new Date(),
): { label: string; tone: Tone } {
  if (agent.is_revoked) return { label: "Revoked", tone: "neutral" };
  if (!agent.last_heartbeat_at) return { label: "Never connected", tone: "warning" };
  const ageMin = (now.getTime() - new Date(agent.last_heartbeat_at).getTime()) / 60000;
  return ageMin > staleMinutes
    ? { label: "Offline", tone: "danger" }
    : { label: "Online", tone: "success" };
}

export const ROLE_LABELS: Record<string, string> = {
  admin: "Admin",
  manager: "Manager",
  sales_rep: "Sales rep",
  delivery_rider: "Delivery rider",
  dealer: "Dealer",
};

/** Template names Meta accepts and the backend validates. */
export function isValidTemplateName(name: string): boolean {
  return /^[a-z0-9_]+$/.test(name);
}

export function webhookUrl(origin: string, slug: string): string {
  return `${origin.replace(/\/$/, "")}/api/v1/webhooks/whatsapp/${slug}`;
}
