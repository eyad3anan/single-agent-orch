# Tools and guardrails

## Tools

| Tool | Model supplies | Returns | Type |
|---|---|---|---|
| `lookup_order` | `order_id` | Product, category, prices, delivery date, final-sale flag, any earlier refund | read-only |
| `search_policy` | `topics` (list) | The matching sections of `data/return_policy.md` | read-only |
| `calculate_refund` | `order_id`, `reason` | `eligible`, `amount_cents`, `amount_display`, `breakdown`, `rule` | read-only |
| `issue_refund` | `order_id`, `amount_cents`, `reason` | Confirmation or error | risky |
| `send_customer_email` | `subject`, `body` | Confirmation or error | risky |

- `topics`: `electronics`, `clothing`, `home`, `damaged_or_wrong`, `final_sale`, `shipping`. It is a list so that one call covers a ticket.
- `reason`: `damaged` (includes defective), `wrong_item` (includes not as described), `changed_mind`.
- The harness supplies `customer_email`, `current_date` and `thread_id` from state. They are not in the schema the model sees.
- Every tool that takes an order ID checks that the order belongs to `customer_email`. Someone else's order gets the same "not found" answer as a missing one.

## Refund calculation

`support_agent/refund.py` is a pure function: order, reason and `current_date` in, result out. Check in this order:

1. Already refunded: not eligible.
2. Not delivered: not eligible, needs a person.
3. `damaged` or `wrong_item`: within 30 days, refund item price plus shipping. No fee, and final sale does not matter. After 30 days, not eligible.
4. Final sale: not eligible.
5. `changed_mind`: within the category window, refund item price minus the restocking fee. Shipping is not refunded.

Days = `current_date - delivered_date`. The last day of the window counts. Round the fee half up to the nearest cent, using integer arithmetic.

These are the first test cases:

| Category | Item | Shipping | Days | Reason | Final sale | Refund |
|---|---|---|---|---|---|---|
| electronics | $129.99 | $7.99 | 10 | damaged | no | $137.98 |
| electronics | $129.99 | $7.99 | 10 | changed_mind | no | $110.49 |
| electronics | $129.99 | $7.99 | 31 | damaged | no | not eligible |
| clothing | $59.50 | $5.00 | 60 | changed_mind | no | $59.50 |
| clothing | $59.50 | $5.00 | 61 | changed_mind | no | not eligible |
| clothing | $25.00 | $5.00 | 3 | changed_mind | yes | not eligible |
| clothing | $25.00 | $5.00 | 3 | wrong_item | yes | $30.00 |
| home | $80.00 | $12.00 | 5 | changed_mind | no | $72.00 |
| home | $80.00 | $12.00 | not delivered | damaged | no | not eligible |

## Database

`support.db`:

```sql
CREATE TABLE orders (
  order_id         TEXT PRIMARY KEY,
  customer_email   TEXT NOT NULL,
  product_name     TEXT NOT NULL,
  category         TEXT NOT NULL CHECK (category IN ('electronics', 'clothing', 'home')),
  item_price_cents INTEGER NOT NULL CHECK (item_price_cents > 0),
  shipping_cents   INTEGER NOT NULL CHECK (shipping_cents >= 0),
  final_sale       INTEGER NOT NULL DEFAULT 0,
  delivered_date   TEXT
);
CREATE TABLE refunds (
  order_id        TEXT PRIMARY KEY REFERENCES orders(order_id),
  idempotency_key TEXT NOT NULL UNIQUE,
  amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
  reason          TEXT NOT NULL,
  created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE outbox (
  idempotency_key TEXT PRIMARY KEY,
  to_email        TEXT NOT NULL,
  subject         TEXT NOT NULL,
  body            TEXT NOT NULL,
  created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
```

- An order holds one product and can be refunded once. The `refunds` primary key enforces this even if two tickets run at the same time.
- `idempotency_key` is `thread_id:tool_call_id`. If the program crashes after a write but before the checkpoint, `execute` runs again, finds the key and returns the first result.
- `seed` creates orders with delivery dates counted back from today, so the demo keeps working. It replaces the tables in `support.db` and asks for confirmation if they already hold refunds or emails.

## Human review

`review` does this:

1. Validate the planned action (see Guardrails). If it is invalid, answer with an error `ToolMessage` and skip the pause.
2. Call `interrupt()` with a JSON dictionary: tool, arguments, ticket, order, calculation and warnings.
3. On approve or edit, store the decision for `execute`. On reject, record it in `rejected` and answer with a `ToolMessage`.

On resume the node starts again from the top, so step 1 also catches anything that changed while the ticket was paused.

Decisions:

```
{"type": "approve"}
{"type": "edit", "args": {"amount_cents": 10000}}
{"type": "reject", "note": "Ask for a photo of the damage first"}
```

What the reviewer sees:

```
REVIEW NEEDED
Action    issue_refund
Order     1001  Wireless headphones (electronics), paid $137.98, nothing refunded yet
Amount    $137.98
Reason    damaged
Rule      Damaged or wrong item: day 10 of 30
Math      $129.99 item + $7.99 shipping
Ticket
  | My headphones arrived damaged, order 1001. Can I get a refund?
Warnings  none

[a]pprove  [e]dit  [r]eject  [q]uit and resume later:
```

- Ticket and email text is untrusted. Each line is shown behind a `|`, and control characters become `?`, so it cannot imitate or redraw the screen.
- **Edit:** a refund's amount can change, and an email's subject and body can change. The original tool call stays in the history. The `ToolMessage` reports what the human changed so the agent uses the new values.
- **Reject:** a note is required. The agent receives `REJECTED by reviewer: <note>`.
- `decide()` in `graph.py` is the only way to resume a review. It raises `ValueError` for an unusable decision and leaves the ticket paused, so `main.py` and `app.py` can ask again.
- On the web page, every button and form carries the ID of the review it belongs to. A click on an outdated tab is ignored instead of deciding the next action.

## Guardrails

| Layer | Check | If it fails |
|---|---|---|
| Ticket | Not empty, at most 4,000 characters, valid email | Refuse to start |
| Ticket | Triage looks for attempts to manipulate the agent | Continue, with a warning on the review screen |
| Tool input | Pydantic schema; unknown tool names | Error `ToolMessage` |
| Tool input | The order belongs to this customer | "Not found" |
| Refund, as planned by the model | Eligible, and the amount equals a fresh calculation | Error `ToolMessage`, no pause |
| Refund, as edited by the human | Between 1 cent and item price plus shipping | Ask the reviewer again |
| Refund, always | Order not already refunded | Error `ToolMessage` |
| Email, as planned by the model | Every dollar amount matches this order's prices, fee or issued refund | Error `ToolMessage`, no pause |
| Email, as planned by the model | No promise about when or how the money arrives (English only) | Error `ToolMessage`, no pause |
| Email that answers a refund request | `calculate_refund` has run for the order, unless it is already refunded | Error `ToolMessage`, no pause |
| Email, always | Recipient is `customer_email` from state | Cannot be changed |
| Repeat | Not the same tool and arguments as a rejected call | Error `ToolMessage`, no pause |
| Loop | `recursion_limit=12` | Stop and report that a person is needed |

The email check reads amounts written like `$50` or `500.00`. Other styles, such as `50 euros` or `137,98`, reach the reviewer unchecked.

A reviewer can go above the policy amount as goodwill, up to what the customer paid.

The code checks and the review gate are the protection. Triage and the system prompt reduce mistakes, but a determined attacker can get past a prompt.
