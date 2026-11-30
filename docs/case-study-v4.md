# Case study draft: Platter v4, "Order together"

*Draft for virajdomadia.com. Not published.*

**One line:** a shared cart on one link, so a table of friends orders from their own phones, one person pays, and the same link turns into everyone's live tracking page.

## The problem
Group food orders today happen in a chat: someone collects "what do you want?" messages, retypes them into one phone, and forwards screenshots of the tracking page. I wanted the order itself to leave the one phone, without adding accounts, a new realtime service or any running cost.

## What I built
- **One link, no accounts.** `/o/{code}`, where the code is 128 random bits. Friends open it, type a name, and add dishes. A random cookie (stored only as a hash) makes the browser a member, so you can change only your own dishes.
- **Live on every phone** over the same Server-Sent Events bus that already moves riders on the map. An item added on one phone shows on the other in about a second (measured with two browser sessions: 0.3 to 1.3 s).
- **The host pays once.** Checkout makes one ordinary order, with each dish tagged with whoever added it. The link then becomes the tracking page for everyone, with "yours" on your own dishes, but never the bill, the note or anyone's phone number.

## The engineering that had to be right
1. **Many phones writing at once.** Cart lines are rows with one atomic upsert (`qty = qty + d`), not a JSON cart rewritten by whoever saved last. Test: 20 concurrent adds of the same dish from two phones end at exactly 20, and both phones show identical carts.
2. **An add racing checkout.** Every write takes the group's row lock through one conditional update, and checkout takes the same row `for update` and closes the cart in the order's own transaction. So a dish added at the moment the host taps Checkout is either in the order or refused with a clear 409, never left behind in a cart nobody can see. Two taps on Checkout make one order. Both are tested with real concurrent requests.
3. **Privacy by construction.** The member's view of the order is its own response model, so a field it doesn't declare (payment, totals, note, address text, phone) can't reach a member's phone by accident. A test walks the JSON of the response and the stream frames looking for them.
4. **Guessing doesn't work.** Unknown and revoked links give the same 404, and every lookup counts against a per-IP limit. Test: 1 000 random codes, 120 × 404, then the limiter, never a hit.
5. **Time without timers.** Carts expire 1 h after their last change (3 h at most), and tracking links a day after delivery. Expiry is computed from timestamps on each read, so there's no job to run, and a fake clock tests it.

## Numbers
- Two-phone sync: 0.3 to 1.3 s (cart polled every second); a dish switched off is struck on both phones in 0.8 s.
- 19 new API tests (208 in the suite), plus a real two-browser check on a 390 px phone viewport.
- Running cost per group order: ₹0. Postgres is the only moving part.

## What I'd do next
Split the bill per person (the data already knows whose dish is whose), and wake the cart stream with `LISTEN/NOTIFY` like the order streams if carts ever get busy.
