// Razorpay Checkout (test mode) for an order the API has just created: opens the modal, verifies
// the payment with the API, then hands back the order id. Shared by checkout and group checkout.
import { api, ApiError, errorMessage, type OrderStart } from "./api";
import { toast } from "./toast";

declare global {
  interface Window {
    Razorpay?: new (opts: Record<string, unknown>) => { open: () => void; on: (e: string, cb: () => void) => void };
  }
}

function loadRazorpay(): Promise<void> {
  if (window.Razorpay) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = "https://checkout.razorpay.com/v1/checkout.js";
    s.onload = () => resolve();
    s.onerror = () => reject(new Error("Couldn't load Razorpay"));
    document.body.appendChild(s);
  });
}

export async function payOnline(start: OrderStart, onPaid: (orderId: string) => void, onDismiss: () => void): Promise<void> {
  if (!start.razorpay) return;
  try {
    await loadRazorpay();
  } catch {
    toast("Couldn't open Razorpay", "Check your connection, or switch to cash on delivery.");
    return;
  }
  const rz = start.razorpay;
  const modal = new window.Razorpay!({
    key: rz.key_id,
    amount: rz.amount_paise,
    currency: "INR",
    order_id: rz.order_id,
    name: rz.name,
    description: rz.description,
    prefill: rz.prefill,
    theme: { color: "#7B5CFF" },
    handler: async (resp: { razorpay_payment_id: string; razorpay_signature: string }) => {
      try {
        await api(`/orders/${start.order.id}/verify`, { body: resp });
        onPaid(start.order.id);
      } catch (err) {
        if (err instanceof ApiError && err.code === "already_paid") {
          // A second payment for an order already paid: the order stands, this one goes back.
          toast("Already paid", errorMessage(err));
          onPaid(start.order.id);
          return;
        }
        toast("Payment not confirmed", errorMessage(err));
      }
    },
    modal: { ondismiss: onDismiss },
  });
  modal.open();
}
