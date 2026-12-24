/**
 * Fulfilment steps for a dispatch task. The sales rep moves the order forward one step at a
 * time; the task closes when the order is delivered. Free of React Native imports so it can
 * be unit tested with plain Node.
 */

export type FulfilmentStep = "packed" | "dispatched" | "delivered";

const NEXT_STEP: Record<string, FulfilmentStep> = {
  confirmed: "packed",
  synced_to_tally: "packed",
  packed: "dispatched",
  dispatched: "delivered",
};

const LABELS: Record<FulfilmentStep, string> = {
  packed: "Mark Packed",
  dispatched: "Mark Dispatched",
  delivered: "Mark Delivered",
};

/** The next step for an order in ``orderStatus``, or null if there is none. */
export function nextFulfilmentStep(orderStatus: string | null | undefined): FulfilmentStep | null {
  return (orderStatus && NEXT_STEP[orderStatus]) || null;
}

export function stepLabel(step: FulfilmentStep): string {
  return LABELS[step];
}

/** WhatsApp phone numbers are stored as digits with country code, e.g. 919811100001. */
export function telUrl(phone: string): string {
  return `tel:+${phone.replace(/\D/g, "")}`;
}
