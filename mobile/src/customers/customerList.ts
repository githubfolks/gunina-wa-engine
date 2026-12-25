/**
 * Searching and filtering the customer list. Free of React Native imports so it can be unit
 * tested with plain Node.
 */

export interface CustomerRow {
  id: string;
  name: string;
  tally_ledger_name: string | null;
  whatsapp_phone: string | null;
  assigned_sales_rep_id?: string | null;
  is_active?: boolean;
}

export type CustomerFilter = "all" | "mine" | "unassigned";

function digits(value: string): string {
  return value.replace(/\D/g, "");
}

/** Matches name, Tally ledger name or phone (ignoring spaces, dashes and +). */
export function matchesQuery(customer: CustomerRow, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  if (customer.name.toLowerCase().includes(q)) return true;
  if (customer.tally_ledger_name?.toLowerCase().includes(q)) return true;
  const qDigits = digits(q);
  return qDigits.length >= 3 && !!customer.whatsapp_phone && digits(customer.whatsapp_phone).includes(qDigits);
}

export function filterCustomers<T extends CustomerRow>(
  customers: T[],
  query: string,
  filter: CustomerFilter,
  myUserId: string | null
): T[] {
  return customers.filter((c) => {
    if (filter === "mine" && (!myUserId || c.assigned_sales_rep_id !== myUserId)) return false;
    if (filter === "unassigned" && c.assigned_sales_rep_id) return false;
    return matchesQuery(c, query);
  });
}

/** Label for the customer's rep: the rep's name, "You", "Not assigned", or a fallback when
 * the rep isn't in the list (sales reps can't load the list of reps). */
export function repLabel(
  repId: string | null | undefined,
  reps: { id: string; full_name: string }[],
  myUserId: string | null
): string {
  if (!repId) return "Not assigned";
  if (repId === myUserId) return "You";
  return reps.find((r) => r.id === repId)?.full_name ?? "Another rep";
}

/** Indian-style amount, e.g. "125000.50" -> "Rs.1,25,000.50". */
export function formatRupees(amount: string): string {
  const n = Number(amount);
  if (!Number.isFinite(n)) return `Rs.${amount}`;
  const sign = n < 0 ? "-" : "";
  const [whole, frac] = Math.abs(n).toFixed(2).split(".");
  const last3 = whole.slice(-3);
  const rest = whole.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, ",");
  const grouped = rest ? `${rest},${last3}` : last3;
  return `${sign}Rs.${grouped}${frac === "00" ? "" : `.${frac}`}`;
}
