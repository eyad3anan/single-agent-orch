from datetime import date

import pytest
from fakes import FakeSummarizer, ScriptedModel, act, as_models, call
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.store.sqlite import SqliteStore

from support_agent import db, memory
from support_agent.graph import build_graph, decide, open_ticket

TODAY = date(2026, 12, 28)
TICKET = "My headphones arrived damaged, order 1001."
REFUND = call("issue_refund", order_id="1001", amount_cents=13798, reason="damaged")


class Desk:
    """Opens every database again for each step, like a separate run of the program."""

    def __init__(self, tmp_path):
        self.dir = tmp_path
        db.seed(tmp_path / "support.db", TODAY)

    def _run(self, model, summarizer, thread, action):
        with (
            SqliteSaver.from_conn_string(str(self.dir / "checkpoints.db")) as saver,
            SqliteStore.from_conn_string(str(self.dir / "memory.db")) as store,
        ):
            store.setup()
            models = as_models(model, summarizer=summarizer)
            graph = build_graph(models, self.dir / "support.db", store, saver)
            return action(graph, {"configurable": {"thread_id": thread}})

    def start(self, model, thread="t1", email="maya@example.com", summarizer=None):
        ticket = open_ticket(TICKET, email, TODAY)
        return self._run(model, summarizer, thread, lambda g, c: g.invoke(ticket, c))

    def decide(self, model, decision, thread="t1", summarizer=None):
        return self._run(model, summarizer, thread, lambda g, c: g.invoke(decide(g, c, decision), c))


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path)


def investigation(*then):
    return ScriptedModel(
        act(call("lookup_order", order_id="1001"), thought="Find the order."),
        act(call("search_policy", topics=["electronics", "damaged_or_wrong"])),
        act(call("calculate_refund", order_id="1001", reason="damaged")),
        *then,
    )


# Short-term memory


def test_normal_ticket_is_never_summarized(desk):
    summarizer = FakeSummarizer()
    email = call("send_customer_email", subject="Your refund", body="We refunded $137.98.")
    desk.start(investigation(act(REFUND)), summarizer=summarizer)
    desk.decide(ScriptedModel(act(email)), {"type": "approve"}, summarizer=summarizer)
    desk.decide(ScriptedModel(AIMessage("Done.")), {"type": "approve"}, summarizer=summarizer)
    assert summarizer.seen == []


def test_long_history_shrinks_and_keeps_what_matters(desk, monkeypatch):
    monkeypatch.setattr(memory, "MAX_HISTORY_TOKENS", 100)
    summarizer = FakeSummarizer("Order 1001 is headphones.", "Order 1001, policy read.")
    more = act(call("search_policy", topics=["shipping"]))
    model = investigation(more, AIMessage("Done."))  # the fake model fails if a call loses its result
    result = desk.start(model, summarizer=summarizer)

    last = model.seen[-1]
    assert TICKET in last[1].text
    assert "<earlier_steps>" in last[2].text and "Order 1001, policy read." in last[2].text
    assert len([m for m in last if isinstance(m, AIMessage)]) == memory.KEEP_TURNS
    assert '"amount_cents": 13798' in last[-3].text and "## Shipping" in last[-1].text  # newest turns are untouched

    first_request = summarizer.seen[0][1].text
    assert "Find the order." in first_request
    assert "lookup_order" in first_request and "Wireless headphones" in first_request
    assert "Order 1001 is headphones." in summarizer.seen[1][1].text  # builds on the last summary
    assert result["summary"] == "Order 1001, policy read."
    assert len(result["messages"]) == 5  # two turns with their results, plus the answer


@pytest.mark.parametrize("bad", [ModelRateLimitError("busy"), "", "  "])
def test_failed_summary_keeps_the_full_history(desk, monkeypatch, bad):
    monkeypatch.setattr(memory, "MAX_HISTORY_TOKENS", 100)
    model = investigation(AIMessage("Done."))
    result = desk.start(model, summarizer=FakeSummarizer(bad, bad))
    assert len(result["messages"]) == 7 and "summary" not in result
    assert "Wireless headphones" in str(model.seen[-1])


def test_rejection_still_counts_after_summarizing(desk, monkeypatch):
    monkeypatch.setattr(memory, "MAX_HISTORY_TOKENS", 1)
    summaries = ["s"] * 9
    desk.start(ScriptedModel(act(REFUND)))
    model = ScriptedModel(
        act(call("lookup_order", order_id="1001")),
        act(call("search_policy", topics=["shipping"])),
        act(REFUND | {"id": "again"}),
        AIMessage("Stopping."),
    )
    desk.decide(model, {"type": "reject", "note": "No"}, summarizer=FakeSummarizer(*summaries))
    assert "REJECTED" not in str(model.seen[3][3:])  # the note itself was summarized away
    assert "already rejected" in model.seen[3][-1].text


# Long-term memory


def history_in(model):
    [line] = [x for x in model.seen[0][0].text.splitlines() if x.startswith("- Earlier tickets")]
    return line.split(": ", 1)[1]


def next_ticket(desk, thread="t2", email="maya@example.com"):
    model = ScriptedModel(AIMessage("Done."))
    desk.start(model, thread, email)
    return history_in(model)


def test_first_ticket_has_no_history(desk):
    assert next_ticket(desk) == "none"


def test_next_ticket_sees_the_refund(desk):
    desk.start(investigation(act(REFUND)))
    desk.decide(ScriptedModel(AIMessage("Done.")), {"type": "edit", "args": {"amount_cents": 10000}})
    assert next_ticket(desk) == "2026-12-28 order 1001: refunded $100.00"


def test_rejected_refund_is_remembered_as_no_refund(desk):
    desk.start(investigation(act(REFUND)))
    desk.decide(ScriptedModel(AIMessage("Done.")), {"type": "reject", "note": "No"})
    assert next_ticket(desk) == "2026-12-28 order 1001: no refund"


def test_paused_ticket_is_not_remembered_yet(desk):
    desk.start(investigation(act(REFUND)))
    assert next_ticket(desk) == "none"


def test_old_refund_is_not_credited_to_a_later_ticket(desk):
    desk.start(investigation(act(REFUND)))
    desk.decide(ScriptedModel(AIMessage("Done.")), {"type": "approve"})
    desk.start(ScriptedModel(act(call("lookup_order", order_id="1001")), AIMessage("Already refunded.")), "t2")
    history = next_ticket(desk, "t3")
    assert history.count("refunded $137.98") == 1 and history.count("no refund") == 1


@pytest.mark.parametrize("other", ["liam@example.com", "maya@example.co", "' or 1=1 --@example.com".replace(" ", "")])
def test_history_never_appears_for_another_customer(desk, other):
    desk.start(investigation(act(REFUND)))
    desk.decide(ScriptedModel(AIMessage("Done.")), {"type": "approve"})
    assert next_ticket(desk, email=other) == "none"


def test_customer_with_a_quote_in_their_address(desk):
    next_ticket(desk, "t1", "o'brien@example.com")
    assert next_ticket(desk, "t2", "o'brien@example.com") == "2026-12-28 no order: no refund"


def test_history_is_capped(desk):
    for i in range(7):
        next_ticket(desk, f"t{i}")
    assert next_ticket(desk, "last").count("no refund") == memory.HISTORY_TICKETS
