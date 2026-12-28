import json
from datetime import date

import pytest

from support_agent import db
from support_agent.tools import RISKY_TOOLS, TOOLS, TOPICS, Context, run_tool

TODAY = date(2026, 12, 28)


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "support.db"
    db.seed(p, TODAY)
    return p


def ctx(path, email="maya@example.com", key="thread:call-1"):
    return Context(db_path=path, customer_email=email, current_date=TODAY, idempotency_key=key)


def rows(path, table):
    with db.connect(path) as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]


REFUND = {"order_id": "1001", "amount_cents": 13798, "reason": "damaged"}


def test_lookup_order(path):
    order = json.loads(run_tool("lookup_order", {"order_id": "1001"}, ctx(path)))
    assert order["product_name"] == "Wireless headphones"
    assert order["item_price"] == "$129.99"
    assert order["delivered_date"] == "2026-12-18"
    assert order["refunded"] is None


@pytest.mark.parametrize("name, args", [
    ("lookup_order", {}),
    ("calculate_refund", {"reason": "damaged"}),
    ("issue_refund", {"reason": "damaged", "amount_cents": 100}),
])
def test_other_customers_order_looks_the_same_as_a_missing_one(path, name, args):
    stranger = ctx(path, email="liam@example.com")
    theirs = run_tool(name, {**args, "order_id": "1001"}, stranger)
    missing = run_tool(name, {**args, "order_id": "9999"}, stranger)
    assert theirs.startswith("ERROR") and "not found" in theirs
    assert theirs.replace("1001", "9999") == missing
    assert rows(path, "refunds") == []


def test_calculate_refund(path):
    result = json.loads(run_tool("calculate_refund", {"order_id": "1001", "reason": "damaged"}, ctx(path)))
    assert result["eligible"] and result["amount_cents"] == 13798


@pytest.mark.parametrize("topic", TOPICS)
def test_every_policy_topic_has_a_section(path, topic):
    text = run_tool("search_policy", {"topics": [topic]}, ctx(path))
    assert f"## {TOPICS[topic]}\n" in text


def test_search_policy_returns_only_what_was_asked(path):
    text = run_tool("search_policy", {"topics": ["electronics", "shipping"]}, ctx(path))
    assert "## Electronics" in text and "## Shipping" in text and "## Clothing" not in text
    assert "counted from the delivery date" in text


def test_refund_is_recorded(path):
    assert "$137.98" in run_tool("issue_refund", REFUND, ctx(path))
    [row] = rows(path, "refunds")
    assert (row["order_id"], row["amount_cents"], row["reason"]) == ("1001", 13798, "damaged")
    assert json.loads(run_tool("lookup_order", {"order_id": "1001"}, ctx(path)))["refunded"] == "$137.98"


def test_same_refund_key_writes_once(path):
    first = run_tool("issue_refund", REFUND, ctx(path))
    assert run_tool("issue_refund", REFUND, ctx(path)) == first
    assert len(rows(path, "refunds")) == 1


def test_second_refund_on_an_order_is_refused(path):
    run_tool("issue_refund", REFUND, ctx(path))
    again = run_tool("issue_refund", {**REFUND, "amount_cents": 100}, ctx(path, key="thread:call-2"))
    assert again.startswith("ERROR") and "already refunded" in again
    assert [r["amount_cents"] for r in rows(path, "refunds")] == [13798]


def test_refund_can_reach_but_not_pass_what_was_paid(path):
    over = run_tool("issue_refund", {**REFUND, "amount_cents": 13799}, ctx(path))
    assert over.startswith("ERROR") and rows(path, "refunds") == []
    assert not run_tool("issue_refund", REFUND, ctx(path)).startswith("ERROR")


def test_email_goes_to_the_customer_once(path):
    args = {"subject": "Your refund", "body": "Done.", "to_email": "thief@example.com"}
    first = run_tool("send_customer_email", args, ctx(path))
    assert run_tool("send_customer_email", args, ctx(path)) == first
    [row] = rows(path, "outbox")
    assert (row["to_email"], row["subject"], row["body"]) == ("maya@example.com", "Your refund", "Done.")


@pytest.mark.parametrize("name, args", [
    ("issue_refund", {**REFUND, "amount_cents": 0}),
    ("issue_refund", {**REFUND, "amount_cents": -5}),
    ("issue_refund", {**REFUND, "amount_cents": 137.98}),
    ("issue_refund", {**REFUND, "reason": "because"}),
    ("issue_refund", {"order_id": "1001"}),
    ("search_policy", {"topics": []}),
    ("search_policy", {"topics": ["furniture"]}),
    ("send_customer_email", {"subject": "", "body": "Hi"}),
    ("delete_order", {"order_id": "1001"}),
])
def test_bad_calls_return_an_error_and_write_nothing(path, name, args):
    assert run_tool(name, args, ctx(path)).startswith("ERROR")
    assert rows(path, "refunds") == [] and rows(path, "outbox") == []


def test_model_cannot_supply_harness_values(path):
    for tool in TOOLS:
        assert not {"ctx", "customer_email", "to_email", "current_date"} & set(tool.tool_call_schema.model_fields)
    forged = {"order_id": "1001", "ctx": {"customer_email": "maya@example.com"}}
    assert "not found" in run_tool("lookup_order", forged, ctx(path, email="liam@example.com"))


def test_only_the_two_writing_tools_are_risky():
    assert RISKY_TOOLS == {"issue_refund", "send_customer_email"} < {t.name for t in TOOLS}


def test_programming_errors_are_not_hidden(tmp_path):
    with pytest.raises(Exception, match="no such table"):
        run_tool("lookup_order", {"order_id": "1001"}, ctx(tmp_path / "empty.db"))
