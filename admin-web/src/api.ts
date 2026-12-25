import { errorMessage } from "./lib.ts";

const BASE = (import.meta.env.VITE_API_BASE_URL as string | undefined) ?? "/api/v1";
const REFRESH_KEY = "gunina.admin.refresh";

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

// The access token lives only in memory; the refresh token in sessionStorage (cleared when
// the tab closes), so a stolen laptop with a closed browser holds no live session.
let accessToken: string | null = null;
let refreshing: Promise<boolean> | null = null;
let onSignedOut: (() => void) | null = null;

export function setSignedOutHandler(fn: () => void): void {
  onSignedOut = fn;
}

export function hasStoredSession(): boolean {
  return sessionStorage.getItem(REFRESH_KEY) !== null;
}

function storeTokens(t: TokenResponse): void {
  accessToken = t.access_token;
  sessionStorage.setItem(REFRESH_KEY, t.refresh_token);
}

export function clearSession(): void {
  accessToken = null;
  sessionStorage.removeItem(REFRESH_KEY);
}

async function refresh(): Promise<boolean> {
  const token = sessionStorage.getItem(REFRESH_KEY);
  if (!token) return false;
  const resp = await fetch(`${BASE}/auth/refresh`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ refresh_token: token }),
  });
  if (!resp.ok) {
    clearSession();
    return false;
  }
  storeTokens((await resp.json()) as TokenResponse);
  return true;
}

type Query = Record<string, string | number | boolean | undefined | null>;

async function request<T>(
  method: string,
  path: string,
  opts: { body?: unknown; query?: Query; retry?: boolean } = {},
): Promise<T> {
  const url = new URL(`${BASE}${path}`, window.location.origin);
  for (const [k, v] of Object.entries(opts.query ?? {})) {
    if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, String(v));
  }
  if (!accessToken && hasStoredSession()) {
    refreshing ??= refresh().finally(() => (refreshing = null));
    await refreshing;
  }
  const headers: Record<string, string> = {};
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  const resp = await fetch(url, {
    method,
    headers,
    body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
  });
  if (resp.status === 401 && opts.retry !== false && hasStoredSession()) {
    refreshing ??= refresh().finally(() => (refreshing = null));
    if (await refreshing) return request<T>(method, path, { ...opts, retry: false });
  }
  if (resp.status === 401) {
    clearSession();
    onSignedOut?.();
  }
  if (!resp.ok) {
    let payload: unknown = null;
    try {
      payload = await resp.json();
    } catch {
      /* not JSON */
    }
    throw new ApiError(resp.status, errorMessage(resp.status, payload));
  }
  if (resp.status === 204) return undefined as T;
  return (await resp.json()) as T;
}

// ---------------------------------------------------------------- types

export interface TokenResponse {
  access_token: string;
  refresh_token: string;
}
export type Role = "admin" | "manager" | "sales_rep" | "delivery_rider" | "dealer";
export interface UserRead {
  id: string;
  tenant_id: string;
  email: string;
  phone: string;
  full_name: string;
  role: Role;
  is_active: boolean;
}
export interface SyncAgentRead {
  id: string;
  device_name: string;
  agent_version: string | null;
  tally_version: string | null;
  last_heartbeat_at: string | null;
  is_revoked: boolean;
}
export interface HealthSummary {
  stale_agent_alert_minutes: number;
  stale_sync_agents: SyncAgentRead[];
  webhook_failures_24h: number;
  pending_approval_orders: number;
  failed_erp_writebacks: number;
  customer_updates_failed_24h: number;
  customer_updates_skipped_24h: number;
  last_customer_update_problem: string | null;
  tally_cancellations_pending: number;
}
export interface OrderRead {
  id: string;
  order_reference: string;
  customer_id: string;
  customer_name: string | null;
  status: string;
  total_amount: string;
  credit_limit_snapshot: string | null;
  exposure_snapshot: string | null;
  erp_sync_status: string;
  tally_voucher_id: string | null;
  created_at: string | null;
  cancelled_at: string | null;
  cancel_reason: string | null;
  tally_cancel_required: boolean;
}
export interface TaskRead {
  id: string;
  order_id: string | null;
  customer_id: string | null;
  task_type: string;
  status: string;
  notes: string | null;
  created_at: string;
  order_reference: string | null;
  order_status: string | null;
  customer_name: string | null;
  customer_phone: string | null;
}
export interface RegistrationRead {
  id: string;
  whatsapp_phone: string;
  status: "collecting" | "pending" | "registered" | "declined";
  shop_name: string | null;
  city: string | null;
  gstin: string | null;
  details: string | null;
  customer_id: string | null;
  decline_reason: string | null;
  created_at: string;
  decided_at: string | null;
}

export interface BotReply {
  key: string;
  placeholders: string[];
  max_length: number;
  default: { en: string; hi: string };
  custom: { en?: string; hi?: string };
}

export interface BusinessProfile {
  business_address: string | null;
  business_gstin: string | null;
}

export interface CustomerRead {
  id: string;
  // null: the ledger was deleted in Tally and a new ledger took its mobile number
  whatsapp_phone: string | null;
  name: string;
  tally_ledger_name: string | null;
  credit_limit: string;
  ledger_balance: string;
  last_synced_at: string | null;
  assigned_sales_rep_id: string | null;
  /** Bot reply language: "en" or "hi" (Hinglish); null until detected. */
  reply_language: "en" | "hi" | null;
  /** "auto" (detected), "customer" or "staff" (a choice detection won't override). */
  reply_language_source: "auto" | "customer" | "staff" | null;
  /** False once the ledger is no longer in Tally; the bot then treats the number as unregistered. */
  is_active: boolean;
}
export interface WhatsAppConfig {
  tenant_slug: string;
  wa_phone_number_id: string | null;
  has_access_token: boolean;
  has_app_secret: boolean;
  has_verify_token: boolean;
  order_update_template: string | null;
  template_language: string;
  hinglish_template: string | null;
  hinglish_template_language: string;
}

// ---------------------------------------------------------------- endpoints

export const api = {
  async login(tenant_slug: string, email: string, password: string): Promise<void> {
    const t = await request<TokenResponse>("POST", "/auth/login", {
      body: { tenant_slug, email, password },
      retry: false,
    });
    storeTokens(t);
  },
  async logout(): Promise<void> {
    const token = sessionStorage.getItem(REFRESH_KEY);
    clearSession();
    if (token) {
      await fetch(`${BASE}/auth/logout`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: token }),
      }).catch(() => undefined);
    }
  },
  me: () => request<UserRead>("GET", "/auth/me"),
  health: () => request<HealthSummary>("GET", "/admin/health-summary"),

  orders: (q: { status?: string; tally_cancel_required?: boolean; limit?: number } = {}) =>
    request<OrderRead[]>("GET", "/orders", { query: { limit: 200, ...q } }),
  cancelOrder: (id: string, reason: string) =>
    request<OrderRead>("POST", `/orders/${id}/cancel`, { body: { reason } }),
  tallyCancelDone: (id: string) => request<OrderRead>("POST", `/orders/${id}/tally-cancel-done`),
  requeueOrder: (id: string) => request<OrderRead>("POST", `/orders/${id}/erp-requeue`),

  approvals: () =>
    request<TaskRead[]>("GET", "/tasks", {
      query: { task_type: "credit_approval", status: "open", limit: 200 },
    }),
  approve: (id: string, notes?: string) =>
    request<unknown>("POST", `/tasks/${id}/approve`, { body: notes ? { notes } : {} }),
  reject: (id: string, notes?: string) =>
    request<unknown>("POST", `/tasks/${id}/reject`, { body: notes ? { notes } : {} }),

  customers: () => request<CustomerRead[]>("GET", "/customers", { query: { limit: 500 } }),
  salesReps: () => request<{ id: string; full_name: string }[]>("GET", "/sales-reps"),
  assignRep: (customerId: string, salesRepId: string | null) =>
    request<CustomerRead>("PUT", `/customers/${customerId}/sales-rep`, {
      body: { sales_rep_id: salesRepId },
    }),
  /** null hands the language back to automatic detection. */
  setReplyLanguage: (customerId: string, language: "en" | "hi" | null) =>
    request<CustomerRead>("PUT", `/customers/${customerId}/reply-language`, {
      body: { reply_language: language },
    }),

  users: () => request<UserRead[]>("GET", "/admin/users", { query: { limit: 500 } }),
  createUser: (body: {
    email: string;
    phone: string;
    full_name: string;
    password: string;
    role: Role;
  }) => request<UserRead>("POST", "/admin/users", { body }),
  updateUser: (id: string, body: Partial<Pick<UserRead, "full_name" | "phone" | "role" | "is_active">>) =>
    request<UserRead>("PATCH", `/admin/users/${id}`, { body }),
  resetPassword: (id: string, new_password: string) =>
    request<void>("POST", `/admin/users/${id}/reset-password`, { body: { new_password } }),

  whatsappConfig: () => request<WhatsAppConfig>("GET", "/admin/whatsapp-config"),
  saveWhatsappConfig: (body: {
    wa_phone_number_id: string;
    wa_access_token: string;
    wa_app_secret: string;
    wa_verify_token: string;
  }) => request<WhatsAppConfig>("PUT", "/admin/whatsapp-config", { body }),
  saveTemplates: (body: {
    order_update_template: string | null;
    template_language: string;
    hinglish_template: string | null;
    hinglish_template_language: string;
  }) => request<WhatsAppConfig>("PUT", "/admin/whatsapp-templates", { body }),

  syncAgents: () => request<SyncAgentRead[]>("GET", "/admin/sync-agents"),
  createSyncAgent: (device_name: string) =>
    request<{ agent: SyncAgentRead; device_token: string }>("POST", "/admin/sync-agents", {
      body: { device_name },
    }),
  revokeSyncAgent: (id: string) =>
    request<SyncAgentRead>("POST", `/admin/sync-agents/${id}/revoke`),
  creditSettings: () => request<{ exposure_max_days: number }>("GET", "/admin/credit-settings"),
  saveCreditSettings: (exposure_max_days: number) =>
    request<{ exposure_max_days: number }>("PUT", "/admin/credit-settings", {
      body: { exposure_max_days },
    }),
  registrations: (status: string) =>
    request<RegistrationRead[]>("GET", "/registrations", { query: { status } }),
  declineRegistration: (id: string, reason: string | null) =>
    request<RegistrationRead>("POST", `/registrations/${id}/decline`, { body: { reason } }),
  botReplies: () => request<BotReply[]>("GET", "/admin/bot-replies"),
  saveBotReply: (key: string, body: { en?: string; hi?: string }) =>
    request<BotReply>("PUT", `/admin/bot-replies/${encodeURIComponent(key)}`, { body }),
  businessProfile: () => request<BusinessProfile>("GET", "/admin/business-profile"),
  saveBusinessProfile: (body: BusinessProfile) =>
    request<BusinessProfile>("PUT", "/admin/business-profile", { body }),
};
