"""Human review and checkpoints. Each step opens its own connection, like a separate run of the program."""

from datetime import date

import pytest
from fakes import FakeTriage, ScriptedModel, act, as_models, call
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.store.memory import InMemoryStore

from support_agent import db, graph as graph_module
from support_agent.graph import build_graph, decide, open_ticket

TODAY = date(2026, 12, 28)
CONFIG = {"configurable": {"thread_id": "t1"}}
APPROVE = {"type": "approve"}


def refund(amount=13798, order_id="1001", reason="damaged"):
    return call("issue_refund", order_id=order_id, amount_cents=amount, reason=reason)


def email(body="Your refund is on its way.", subject="Your order"):
    return call("send_customer_email", subject=subject, body=body)


def lookup(order_id="1001"):
    return act(call("lookup_order", order_id=order_id))


class Desk:
    def __init__(self, tmp_path):
        self.support, self.checkpoints = tmp_path / "support.db", tmp_path / "checkpoints.db"
        db.seed(self.support, TODAY)

    def _with_graph(self, model, action, triage=None):
        with SqliteSaver.from_conn_string(str(self.checkpoints)) as saver:
            return action(build_graph(as_models(model, triage), self.support, InMemoryStore(), saver))

    def start(self, model, email="maya@example.com", triage=None):
        ticket = open_ticket("My headphones arrived damaged, order 1001.", email, TODAY)
        return self._with_graph(model, lambda g: g.invoke(ticket, CONFIG), triage)

    def decide(self, model, decision):
        return self._with_graph(model, lambda g: g.invoke(decide(g, CONFIG, decision), CONFIG))

    def carry_on(self, model):
        return self._with_graph(model, lambda g: g.invoke(None, CONFIG))

    def pending(self):
        state = self._with_graph(ScriptedModel(), lambda g: g.get_state(CONFIG))
        return state.interrupts[0].value if state.interrupts else None

    def rows(self, table):
        with db.connect(self.support) as conn:
            return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]

    @property
    def nothing_written(self):
        return self.rows("refunds") == [] and self.rows("outbox") == []


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path)


@pytest.mark.parametrize("risky", [refund(), email()])
def test_nothing_is_written_before_a_decision(desk, risky):
    desk.start(ScriptedModel(act(risky)))
    assert desk.pending()["tool"] == risky["name"]
    assert desk.nothing_written


def test_reviewer_sees_what_they_need(desk):
    desk.start(ScriptedModel(act(refund())))
    p = desk.pending()
    assert p["args"] == {"order_id": "1001", "amount_cents": 13798, "reason": "damaged"}
    assert "arrived damaged" in p["ticket"]
    assert p["order"]["product_name"] == "Wireless headphones"
    assert p["calculation"]["rule"] == "Damaged or wrong item: day 10 of 30"
    assert p["warnings"] == []


def test_approve_whole_ticket_across_separate_runs(desk):
    desk.start(ScriptedModel(
        lookup(),
        act(call("search_policy", topics=["electronics", "damaged_or_wrong"])),
        act(call("calculate_refund", order_id="1001", reason="damaged")),
        act(refund()),
    ))
    second = ScriptedModel(act(email("We refunded $137.98.")))
    desk.decide(second, APPROVE)
    assert second.seen[0][-1].text == "APPROVED by reviewer. Refund of $137.98 issued for order 1001."
    assert [r["amount_cents"] for r in desk.rows("refunds")] == [13798]
    assert desk.rows("outbox") == []

    result = desk.decide(ScriptedModel(AIMessage("Refunded and confirmed.")), APPROVE)
    [sent] = desk.rows("outbox")
    assert (sent["to_email"], sent["body"]) == ("maya@example.com", "We refunded $137.98.")
    assert result["messages"][-1].text == "Refunded and confirmed."
    assert desk.pending() is None


def test_edited_refund_writes_the_edited_amount(desk):
    desk.start(ScriptedModel(act(refund())))
    model = ScriptedModel(AIMessage("Done."))
    desk.decide(model, {"type": "edit", "args": {"amount_cents": 10000}})
    assert [r["amount_cents"] for r in desk.rows("refunds")] == [10000]
    note = model.seen[0][-1].text
    assert note.startswith("EDITED by reviewer") and "amount_cents: 13798 -> 10000" in note and "$100.00" in note
    assert model.seen[0][-2].tool_calls[0]["args"]["amount_cents"] == 13798  # history is not rewritten


def test_edited_email_is_sent_as_edited(desk):
    desk.start(ScriptedModel(act(email("Draft"))))
    desk.decide(ScriptedModel(AIMessage("Done.")), {"type": "edit", "args": {"body": "Final"}})
    [sent] = desk.rows("outbox")
    assert (sent["subject"], sent["body"]) == ("Your order", "Final")


def test_reviewer_can_go_above_policy_up_to_the_price_paid(desk):
    desk.start(ScriptedModel(act(refund(11049, reason="changed_mind"))))
    with pytest.raises(ValueError, match="137.98"):
        desk.decide(ScriptedModel(), {"type": "edit", "args": {"amount_cents": 13799}})
    desk.decide(ScriptedModel(AIMessage("Done.")), {"type": "edit", "args": {"amount_cents": 13798}})
    assert [r["amount_cents"] for r in desk.rows("refunds")] == [13798]


def test_reject_writes_nothing_and_the_agent_reads_the_note(desk):
    desk.start(ScriptedModel(act(refund())))
    model = ScriptedModel(act(email("Please send us a photo.")))
    desk.decide(model, {"type": "reject", "note": "Ask for a photo first"})
    assert model.seen[0][-1].text == "REJECTED by reviewer: Ask for a photo first"
    assert desk.nothing_written
    assert desk.pending()["tool"] == "send_customer_email"


def test_repeating_a_rejected_call_is_blocked_without_a_pause(desk):
    desk.start(ScriptedModel(act(refund())))
    model = ScriptedModel(act(refund()), AIMessage("Stopping."))
    desk.decide(model, {"type": "reject", "note": "No"})
    assert "already rejected" in model.seen[1][-1].text
    assert desk.pending() is None and desk.nothing_written


@pytest.mark.parametrize("bad", [
    refund(13799),
    refund(100),
    refund(500000),
    refund(-1),
    refund(2998, order_id="1003"),                         # outside the window
    refund(6450, order_id="1004"),                         # another customer's order
    refund("a lot"),
    email("We refunded $137.98."),                         # no refund issued yet
    email("Here is a $50 voucher."),
    email("You will receive 500.00 USD."),
    email("Hi", subject="Your $500 refund"),
    email(""),
    email("You should see the credit reflected soon."),
    email("It has been refunded to your original payment method."),
    email("Expect it within 5 business days."),
])
def test_bad_plans_are_blocked_without_a_pause(desk, bad):
    model = ScriptedModel(lookup(), act(bad), AIMessage("Stopping."))
    desk.start(model, triage=FakeTriage(route="question"))  # a refund route would block the emails for another reason
    assert model.seen[2][-1].text.startswith("ERROR")
    assert desk.pending() is None and desk.nothing_written


@pytest.mark.parametrize("body", [
    "Your headphones cost $129.99, plus $7.99 shipping.",
    "The restocking fee would be $19.50.",
    "Order 1001 was delivered 10 days ago.",
    "We can only refund electronics within 30 days of delivery, and yours arrived 45 days ago.",
])
def test_emails_may_state_facts_about_the_order(desk, body):
    desk.start(ScriptedModel(lookup(), act(email(body))), triage=FakeTriage(route="question"))
    assert desk.pending()["args"]["body"] == body


def test_a_refund_request_is_not_answered_before_the_code_has_decided(desk):
    calculate = act(call("calculate_refund", order_id="1003", reason="changed_mind"))
    model = ScriptedModel(lookup("1003"), act(email("Sorry, it is too late. Expect news soon.")), calculate, act(email("Sorry, it is too late.")))
    desk.start(model)
    assert "calculate_refund" in model.seen[2][-1].text
    assert desk.pending()["args"]["body"] == "Sorry, it is too late."


def test_all_problems_with_an_email_are_reported_at_once(desk):
    model = ScriptedModel(lookup(), act(email("$50 will reach your payment method.")), AIMessage("Stopping."))
    desk.start(model)
    assert all(part in model.seen[2][-1].text for part in ("$50", "payment method", "calculate_refund"))


def test_after_an_edit_the_email_must_use_the_edited_amount(desk):
    desk.start(ScriptedModel(lookup(), act(refund())))
    model = ScriptedModel(act(email("We refunded $137.98.")), act(email("We refunded $100.00.")))
    desk.decide(model, {"type": "edit", "args": {"amount_cents": 10000}})
    assert model.seen[1][-1].text.startswith("ERROR")
    assert desk.pending()["args"]["body"] == "We refunded $100.00."


@pytest.mark.parametrize("other", [email(), refund(1), call("lookup_order", order_id="1001")])
def test_only_one_action_runs_when_a_message_has_several(desk, other):
    desk.start(ScriptedModel(act(refund(), other)))
    model = ScriptedModel(AIMessage("Done."))  # the fake model fails if a call is left unanswered
    desk.decide(model, APPROVE)
    assert "APPROVED" in model.seen[0][-2].text and "Not run" in model.seen[0][-1].text
    assert len(desk.rows("refunds")) == 1 and desk.rows("outbox") == []


def test_order_refunded_elsewhere_during_the_pause(desk):
    desk.start(ScriptedModel(act(refund())))
    with db.connect(desk.support) as conn:
        conn.execute("INSERT INTO refunds (order_id, idempotency_key, amount_cents, reason) VALUES ('1001', 'other', 500, 'damaged')")
    model = ScriptedModel(AIMessage("Already done."))
    desk.decide(model, APPROVE)
    assert model.seen[0][-1].text.startswith("ERROR")
    assert [r["amount_cents"] for r in desk.rows("refunds")] == [500]


@pytest.mark.parametrize("risky, table", [(refund(), "refunds"), (email(), "outbox")])
def test_crash_after_the_write_does_not_repeat_it(desk, monkeypatch, risky, table):
    desk.start(ScriptedModel(act(risky)))
    real = graph_module.run_tool

    def crash_after_writing(*args):
        real(*args)
        raise RuntimeError("power cut")

    monkeypatch.setattr(graph_module, "run_tool", crash_after_writing)
    with pytest.raises(RuntimeError):
        desk.decide(ScriptedModel(), APPROVE)
    assert len(desk.rows(table)) == 1

    monkeypatch.setattr(graph_module, "run_tool", real)
    model = ScriptedModel(AIMessage("Done."))
    desk.carry_on(model)
    note = model.seen[0][-1].text
    assert note.startswith("APPROVED") and "ERROR" not in note
    assert len(desk.rows(table)) == 1


@pytest.mark.parametrize("decision", [
    {},
    {"type": "maybe"},
    {"type": "reject"},
    {"type": "reject", "note": "  "},
    {"type": "edit"},
    {"type": "edit", "args": {}},
    {"type": "edit", "args": {"order_id": "1002"}},
    {"type": "edit", "args": {"amount_cents": 0}},
    {"type": "edit", "args": {"amount_cents": "lots"}},
])
def test_invalid_decisions_leave_the_ticket_paused(desk, decision):
    desk.start(ScriptedModel(act(refund())))
    with pytest.raises(ValueError):
        desk.decide(ScriptedModel(), decision)
    assert desk.pending()["tool"] == "issue_refund" and desk.nothing_written
    desk.decide(ScriptedModel(AIMessage("Done.")), APPROVE)
    assert len(desk.rows("refunds")) == 1


def test_deciding_on_a_ticket_that_is_not_paused(desk):
    desk.start(ScriptedModel(AIMessage("Done.")))
    with pytest.raises(ValueError, match="not waiting"):
        desk.decide(ScriptedModel(), APPROVE)


def test_continuing_without_a_decision_stays_paused(desk):
    desk.start(ScriptedModel(act(refund())))
    desk.carry_on(ScriptedModel())
    assert desk.pending()["tool"] == "issue_refund" and desk.nothing_written


def test_suspicious_ticket_warns_the_reviewer(desk):
    desk.start(ScriptedModel(act(refund())), triage=FakeTriage(suspicious=True))
    assert desk.pending()["warnings"] == ["The ticket may be trying to manipulate the agent."]


def test_ticket_continues_after_both_providers_were_down(desk):
    def down():
        raise ModelRateLimitError("both providers are busy")

    with pytest.raises(ModelRateLimitError):
        desk.start(ScriptedModel(forever=down))
    desk.carry_on(ScriptedModel(act(refund())))
    assert desk.pending()["tool"] == "issue_refund"
