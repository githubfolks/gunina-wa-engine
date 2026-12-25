import { APP_CONFIG } from "../config/env";
import type {
  CustomerLedger,
  InvoiceDownloadLink,
  InvoiceItem,
  OrderItemSummary,
  SalesRepOption,
  TaskItem,
  TenantBranding,
  TokenPair,
  UserProfile,
} from "../types/api";

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function request<T>(
  path: string,
  options: {
    method?: "GET" | "POST" | "PATCH" | "PUT";
    token?: string | null;
    body?: unknown;
  } = {}
): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };
  if (options.token) {
    headers.Authorization = `Bearer ${options.token}`;
  }

  const resp = await fetch(`${APP_CONFIG.apiBaseUrl}${path}`, {
    method: options.method ?? "GET",
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });

  if (!resp.ok) {
    let detail = `Request failed (${resp.status})`;
    try {
      const errBody = (await resp.json()) as { detail?: string };
      if (errBody.detail) {
        detail = errBody.detail;
      }
    } catch {
      // keep default message
    }
    throw new ApiError(detail, resp.status);
  }

  if (resp.status === 204) {
    return undefined as T;
  }
  return (await resp.json()) as T;
}

export const apiClient = {
  getBranding: (tenantSlug: string) =>
    request<TenantBranding>(`/mobile/branding/${encodeURIComponent(tenantSlug)}`),

  login: (tenantSlug: string, email: string, password: string) =>
    request<TokenPair>("/auth/login", {
      method: "POST",
      body: { tenant_slug: tenantSlug, email, password },
    }),

  refresh: (refreshToken: string) =>
    request<TokenPair>("/auth/refresh", {
      method: "POST",
      body: { refresh_token: refreshToken },
    }),

  logout: (refreshToken: string) =>
    request<void>("/auth/logout", {
      method: "POST",
      body: { refresh_token: refreshToken },
    }),

  me: (token: string) => request<UserProfile>("/auth/me", { token }),

  registerDeviceToken: (token: string, fcmToken: string) =>
    request<void>("/mobile/device-tokens", {
      method: "POST",
      token,
      body: { fcm_token: fcmToken },
    }),

  unregisterDeviceToken: (token: string, fcmToken: string) =>
    request<void>("/mobile/device-tokens/unregister", {
      method: "POST",
      token,
      body: { fcm_token: fcmToken },
    }),

  listOrders: (token: string, status?: string) =>
    request<OrderItemSummary[]>(
      status ? `/orders?status=${encodeURIComponent(status)}` : "/orders",
      { token }
    ),

  listTasks: (token: string, params?: { task_type?: string; status?: string }) => {
    const qs = new URLSearchParams();
    if (params?.task_type) qs.set("task_type", params.task_type);
    if (params?.status) qs.set("status", params.status);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return request<TaskItem[]>(`/tasks${suffix}`, { token });
  },

  approveCreditTask: (token: string, taskId: string, notes?: string) =>
    request<{ task: TaskItem; order: OrderItemSummary }>(`/tasks/${taskId}/approve`, {
      method: "POST",
      token,
      body: notes ? { notes } : {},
    }),

  rejectCreditTask: (token: string, taskId: string, notes?: string) =>
    request<{ task: TaskItem; order: OrderItemSummary }>(`/tasks/${taskId}/reject`, {
      method: "POST",
      token,
      body: notes ? { notes } : {},
    }),

  /** Move a dispatch task's order one step forward; the task closes on "delivered". */
  advanceFulfilment: (
    token: string,
    taskId: string,
    orderStatus: "packed" | "dispatched" | "delivered",
    notes?: string
  ) =>
    request<TaskItem>(`/tasks/${taskId}/status`, {
      method: "PATCH",
      token,
      body: { order_status: orderStatus, notes },
    }),

  /** Close an escalation task once the customer has been helped. */
  resolveEscalation: (token: string, taskId: string, notes: string) =>
    request<TaskItem>(`/tasks/${taskId}/status`, {
      method: "PATCH",
      token,
      body: { status: "completed", notes },
    }),

  /** All customers, read 500 at a time (the API's largest page). */
  listCustomers: async (token: string): Promise<CustomerLedger[]> => {
    const pageSize = 500;
    const all: CustomerLedger[] = [];
    for (let offset = 0; ; offset += pageSize) {
      const page = await request<CustomerLedger[]>(
        `/customers?limit=${pageSize}&offset=${offset}`,
        { token }
      );
      all.push(...page);
      if (page.length < pageSize) return all;
    }
  },

  /** Active sales reps (admins and managers only). */
  listSalesReps: (token: string) => request<SalesRepOption[]>("/sales-reps", { token }),

  /** Assign the customer to a rep, or with null unassign; their open tasks follow. */
  assignSalesRep: (token: string, customerId: string, salesRepId: string | null) =>
    request<CustomerLedger>(`/customers/${encodeURIComponent(customerId)}/sales-rep`, {
      method: "PUT",
      token,
      body: { sales_rep_id: salesRepId },
    }),

  listInvoices: (token: string) => request<InvoiceItem[]>("/invoices", { token }),

  /** Short-lived signed URL the system browser can open without an Authorization header. */
  createInvoiceDownloadUrl: async (token: string, invoiceId: string): Promise<string> => {
    const link = await request<InvoiceDownloadLink>(
      `/invoices/${encodeURIComponent(invoiceId)}/download-link`,
      { method: "POST", token }
    );
    return `${APP_CONFIG.apiBaseUrl}${link.download_path}`;
  },
};
