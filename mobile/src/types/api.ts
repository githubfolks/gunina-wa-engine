export type UserRole = "admin" | "manager" | "sales_rep" | "delivery_rider" | "dealer";

export interface UserProfile {
  id: string;
  tenant_id: string;
  email: string;
  phone: string;
  full_name: string;
  role: UserRole;
  is_active: boolean;
}

export interface TokenPair {
  access_token: string;
  refresh_token: string;
  token_type: string;
}

export interface TenantBranding {
  tenant_slug: string;
  tenant_name: string;
  branding: {
    primary_color?: string;
    app_name?: string;
    logo_url?: string;
  };
}

export interface OrderItemSummary {
  id: string;
  order_reference: string;
  customer_id: string;
  status: string;
  subtotal: string;
  tax_amount: string;
  total_amount: string;
  credit_limit_snapshot: string | null;
  exposure_snapshot: string | null;
  is_stale_erp_snapshot: boolean;
  erp_sync_status: string;
  tally_voucher_id: string | null;
}

export interface TaskItem {
  id: string;
  order_id: string | null; // null for escalation tasks
  customer_id: string | null;
  task_type: "credit_approval" | "dispatch" | "delivery" | "escalation" | string;
  assigned_role: string;
  assigned_user_id: string | null;
  status: "open" | "approved" | "rejected" | "completed" | string;
  notes: string | null;
  created_at: string;
  order_reference: string | null;
  order_status: string | null;
  customer_name: string | null;
  customer_phone: string | null;
}

export interface CustomerLedger {
  id: string;
  whatsapp_phone: string | null;
  name: string;
  tally_ledger_name: string | null;
  credit_limit: string;
  ledger_balance: string;
  last_synced_at: string | null;
  assigned_sales_rep_id: string | null;
  reply_language: "en" | "hi" | null;
  /** False when the ledger is no longer in Tally. */
  is_active: boolean;
}

export interface InvoiceItem {
  id: string;
  customer_id: string;
  order_id: string | null;
  tally_voucher_no: string;
  invoice_date: string;
  amount: string;
  /** False until a PDF copy has been uploaded; the invoice data still syncs without one. */
  has_pdf: boolean;
}

export interface InvoiceDownloadLink {
  download_path: string;
  expires_in_seconds: number;
}

export interface SalesRepOption {
  id: string;
  full_name: string;
}
