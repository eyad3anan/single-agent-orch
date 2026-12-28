"""Tools the model can call, and the checks that run on every call."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import date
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
_BY_NAME = {t.name: t for t in TOOLS}


def run_tool(name: str, args: dict, ctx: Context) -> str:
    """Run one tool call. Mistakes the model can fix come back as ERROR text; bugs still raise."""
    if name not in _BY_NAME:
        return f"ERROR: There is no tool named {name}. Available tools: {', '.join(_BY_NAME)}."
    try:
        return _BY_NAME[name].invoke({**args, "ctx": ctx})
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(map(str, p['loc']))}: {p['msg']}" for p in e.errors())
        return f"ERROR: Invalid arguments. {problems}"
    except ToolException as e:
        return f"ERROR: {e}"
