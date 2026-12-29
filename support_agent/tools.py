"""Tools the model can call, and the checks that run on every call."""

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from langchain_core.tools import InjectedToolArg, ToolException, tool
from pydantic import Field, ValidationError

from support_agent import db, refund

POLICY = Path(__file__).parent.parent / "data" / "return_policy.md"

# topic the model asks for: heading in the policy document
TOPICS = {
    "electronics": "Electronics",
    "clothing": "Clothing",
    "home": "Home",
    "damaged_or_wrong": "Damaged or Wrong Items",
    "final_sale": "Final Sale",
    "shipping": "Shipping",
}

Topic = Literal[tuple(TOPICS)]
Reason = Literal["damaged", "wrong_item", "changed_mind"]


@dataclass(frozen=True)
class Context:
    """Values from the graph state. The model never sees or sets them."""

    db_path: Path
    customer_email: str
    current_date: date
    idempotency_key: str


Injected = Annotated[Context, InjectedToolArg]


def _owned_order(conn, order_id: str, ctx: Context) -> dict:
    order = db.get_order(conn, order_id, ctx.customer_email)
    if order is None:
        raise ToolException(f"Order {order_id} was not found for this customer.")
    return order


@tool
def lookup_order(order_id: str, ctx: Injected) -> str:
    """Get one of this customer's orders: product, category, prices, delivery date, final-sale status and any refund."""
    with db.connect(ctx.db_path) as conn:
        order = _owned_order(conn, order_id, ctx)
    refunded = order["refunded_cents"]
    return json.dumps({
        "order_id": order["order_id"],
        "product_name": order["product_name"],
        "category": order["category"],
        "item_price": refund.dollars(order["item_price_cents"]),
        "shipping": refund.dollars(order["shipping_cents"]),
        "final_sale": bool(order["final_sale"]),
        "delivered_date": order["delivered_date"],
        "refunded": None if refunded is None else refund.dollars(refunded),
    })


@tool
def search_policy(topics: Annotated[list[Topic], Field(min_length=1)], ctx: Injected) -> str:
    """Read the return policy sections for the given topics. Ask for every topic you need in one call."""
    intro, *sections = POLICY.read_text(encoding="utf-8").split("\n## ")
    by_heading = {section.split("\n", 1)[0]: section.strip() for section in sections}
    return "\n\n".join([intro.strip(), *(f"## {by_heading[TOPICS[topic]]}" for topic in topics)])


@tool
def calculate_refund(order_id: str, reason: Reason, ctx: Injected) -> str:
    """Work out whether an order can be refunded and the exact amount. Use this for every refund amount."""
    with db.connect(ctx.db_path) as conn:
        order = _owned_order(conn, order_id, ctx)
    return json.dumps(refund.calculate_refund(order, reason, ctx.current_date))


@tool
def issue_refund(order_id: str, amount_cents: Annotated[int, Field(gt=0)], reason: Reason, ctx: Injected) -> str:
    """Refund an order. Use the amount_cents returned by calculate_refund. A human reviews this first."""
    with db.connect(ctx.db_path) as conn:
        order = _owned_order(conn, order_id, ctx)
        paid = order["item_price_cents"] + order["shipping_cents"]
        if amount_cents > paid:
            raise ToolException(f"The refund is more than the customer paid ({refund.dollars(paid)}).")
        try:
            conn.execute(
                "INSERT INTO refunds (order_id, idempotency_key, amount_cents, reason) VALUES (?, ?, ?, ?)",
                (order_id, ctx.idempotency_key, amount_cents, reason),
            )
        except sqlite3.IntegrityError:
            existing = conn.execute("SELECT * FROM refunds WHERE order_id = ?", (order_id,)).fetchone()
            if existing is None:
                raise
            if existing["idempotency_key"] != ctx.idempotency_key:
                raise ToolException(f"Order {order_id} was already refunded {refund.dollars(existing['amount_cents'])}.")
            amount_cents = existing["amount_cents"]  # same call replayed after a crash
    return f"Refund of {refund.dollars(amount_cents)} issued for order {order_id}."


@tool
def send_customer_email(
    subject: Annotated[str, Field(min_length=1, max_length=200)],
    body: Annotated[str, Field(min_length=1, max_length=4000)],
    ctx: Injected,
) -> str:
    """Email this customer. The address is filled in for you. A human reviews this first."""
    with db.connect(ctx.db_path) as conn:
        conn.execute(
            """INSERT INTO outbox (idempotency_key, to_email, subject, body) VALUES (?, ?, ?, ?)
               ON CONFLICT (idempotency_key) DO NOTHING""",
            (ctx.idempotency_key, ctx.customer_email, subject, body),
        )
    return f"Email sent to {ctx.customer_email}."


TOOLS = [lookup_order, search_policy, calculate_refund, issue_refund, send_customer_email]
RISKY_TOOLS = {"issue_refund", "send_customer_email"}
# what a reviewer may change on each risky tool
EDITABLE = {"issue_refund": {"amount_cents"}, "send_customer_email": {"subject", "body"}}
_BY_NAME = {t.name: t for t in TOOLS}


def run_tool(name: str, args: dict, ctx: Context) -> str:
    """Run one tool call. Mistakes the model can fix come back as ERROR text; bugs still raise."""
    if name not in _BY_NAME:
        return f"ERROR: There is no tool named {name}. Available tools: {', '.join(_BY_NAME)}."
    try:
        return _BY_NAME[name].invoke({**args, "ctx": ctx})
    except ValidationError as e:
        return f"ERROR: {_explain(e)}"
    except ToolException as e:
        return f"ERROR: {e}"


def _explain(e: ValidationError) -> str:
    return "Invalid arguments. " + "; ".join(f"{'.'.join(map(str, p['loc']))}: {p['msg']}" for p in e.errors())


# English only: a promise in another language reaches the reviewer unchecked.
PROMISE = re.compile(
    r"payment method|original (?:card|payment)|business days?"
    r"|\b(?:credit|refund|money|funds)\b[^.\n]{0,80}\b(?:soon|shortly|appear|arrive|reflect\w*)\b",
    re.IGNORECASE,
)


def check_plan(name: str, args: dict, order_id: str | None, ctx: Context) -> str | None:
    """Say what is wrong with a risky call the model planned, or None if a human may see it."""
    try:
        args = _BY_NAME[name].tool_call_schema.model_validate(args).model_dump()
    except ValidationError as e:
        return _explain(e)
    order = find_order(args.get("order_id", order_id), ctx)

    if name == "issue_refund":
        if order is None:
            return f"Order {args['order_id']} was not found for this customer."
        result = refund.calculate_refund(order, args["reason"], ctx.current_date)
        if not result["eligible"]:
            return f"This order cannot be refunded. {result['rule']}."
        if args["amount_cents"] != result["amount_cents"]:
            return f"amount_cents must be {result['amount_cents']} for reason {args['reason']}."

    if name == "send_customer_email":
        text = f"{args['subject']}\n{args['body']}"
        problems = []
        known = set()
        if order:
            known = {order["item_price_cents"], order["shipping_cents"], refund.restocking_fee(order), order["refunded_cents"]}
        for amount in re.findall(r"\$\s*\d[\d,]*(?:\.\d+)?|\d[\d,]*\.\d{2}\b", text):
            if Decimal(re.sub(r"[$,\s]", "", amount)) * 100 not in known:
                problems.append(f"The email mentions {amount}, which is not a price, fee or issued refund on this order.")
        if promise := PROMISE.search(text):
            problems.append(f'The email says "{promise[0]}". Nobody knows when or how the money arrives, so leave that out.')
        return " ".join(problems) or None
    return None


def find_order(order_id: str | None, ctx: Context) -> dict | None:
    with db.connect(ctx.db_path) as conn:
        return db.get_order(conn, order_id, ctx.customer_email)


def check_edit(name: str, args: dict, edits: dict, paid_cents: int | None) -> None:
    """Raise ValueError if a reviewer's edit cannot be used."""
    if not edits or not set(edits) <= EDITABLE[name]:
        raise ValueError(f"You can edit: {', '.join(sorted(EDITABLE[name]))}.")
    try:
        _BY_NAME[name].tool_call_schema.model_validate({**args, **edits})
    except ValidationError as e:
        raise ValueError(_explain(e)) from e
    if name == "issue_refund" and int(edits["amount_cents"]) > paid_cents:
        raise ValueError(f"The customer paid {refund.dollars(paid_cents)}, so the refund cannot be higher.")
