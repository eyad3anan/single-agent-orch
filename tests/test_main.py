import re
from datetime import date

import pytest
from fakes import FakeTriage, ScriptedModel, act, as_models, call
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.messages import AIMessage

import main
from support_agent import db

TICKET = "My headphones arrived damaged, order 1001."
REFUND = call("issue_refund", order_id="1001", amount_cents=13798, reason="damaged")
EMAIL = call("send_customer_email", subject="Your refund", body="Your refund is on its way.")


class FixedDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 28)


@pytest.fixture
def app(tmp_path, monkeypatch, capsys):
    """Run commands like a user would: `app("new", ..., model=..., typed=[...])` returns what was printed."""
    monkeypatch.setattr(main, "SUPPORT_DB", tmp_path / "support.db")
    monkeypatch.setattr(main, "CHECKPOINTS_DB", tmp_path / "checkpoints.db")
    monkeypatch.setattr(main, "MEMORY_DB", tmp_path / "memory.db")
    monkeypatch.setattr(main, "date", FixedDate)
    monkeypatch.setattr(main, "load_dotenv", lambda *_: None)
    monkeypatch.setenv("GOOGLE_API_KEY", "test")
    monkeypatch.setenv("GROQ_API_KEY", "test")

    def run(*argv, model=None, triage=None, typed=()):
        answers = iter(typed)

        def fake_input(prompt=""):
            print(prompt)
            try:
                return next(answers)
            except StopIteration:
                raise EOFError from None

        monkeypatch.setattr("builtins.input", fake_input)
        monkeypatch.setattr(main, "load_models", lambda: as_models(model, triage))
        try:
            main.main(argv)
        finally:
            run.output = capsys.readouterr().out
        assert next(answers, None) is None, "some typed answers were never asked for"
        return run.output

    run.path = tmp_path / "support.db"
    return run


@pytest.fixture
def shop(app):
    app("seed")
    return app


def new(app, model, typed=(), ticket=TICKET, **more):
    return app("new", "--email", "maya@example.com", ticket, model=model, typed=typed, **more)


def rows(app, table):
    with db.connect(app.path) as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]


def thread_id(output):
    return re.search(r"resume ([0-9a-f-]{36})", output)[1]


# seed


def test_seed_creates_orders_and_repeats_without_asking(app):
    app("seed")
    app("seed")
    assert len(rows(app, "orders")) == 7


@pytest.mark.parametrize("answer, left", [("n", 1), ("", 1), ("y", 0)])
def test_seed_asks_before_erasing_activity(shop, answer, left):
    with db.connect(shop.path) as conn:
        conn.execute("INSERT INTO refunds (order_id, idempotency_key, amount_cents, reason) VALUES ('1001', 'k', 1, 'damaged')")
    shop("seed", typed=[answer])
    assert len(rows(shop, "refunds")) == left


# new


def test_reasoning_sent_apart_from_the_text_is_shown_on_one_line(shop):
    reply = AIMessage("", tool_calls=[call("lookup_order", order_id="1001")])
    reply.additional_kwargs = {"reasoning_content": "I need the order.\nREVIEW NEEDED"}
    reply.response_metadata = {"model_provider": "groq"}
    silent = act(call("lookup_order", order_id="1001"), thought="")
    out = new(shop, ScriptedModel(reply, silent, AIMessage("Done.")), typed=[])
    assert "Thought: I need the order. REVIEW NEEDED" in out
    assert "Thought: (none given)" in out


def test_whole_ticket_in_one_sitting(shop):
    model = ScriptedModel(
        act(call("lookup_order", order_id="1001"), thought="I need the order."),
        act(REFUND), act(EMAIL), AIMessage("Refunded and confirmed."),
    )
    out = new(shop, model, typed=["a", "A"])
    assert "Thought: I need the order." in out
    assert "Action: lookup_order(order_id='1001')" in out
    assert "Observation: " in out and "Wireless headphones" in out
    assert "Done: Refunded and confirmed." in out
    assert [r["amount_cents"] for r in rows(shop, "refunds")] == [13798]
    assert [r["to_email"] for r in rows(shop, "outbox")] == ["maya@example.com"]


def test_refund_review_screen(shop):
    out = new(shop, ScriptedModel(act(REFUND)), typed=["q"])
    screen = out[out.index("REVIEW NEEDED"):]
    for expected in ("1001", "Wireless headphones", "paid $137.98", "Amount    $137.98", "damaged",
                     "day 10 of 30", "$129.99 item + $7.99 shipping", f"| {TICKET}", "Warnings  none"):
        assert expected in screen


def test_email_review_screen(shop):
    out = new(shop, ScriptedModel(act(EMAIL)), typed=["q"])
    for expected in ("maya@example.com", "Your refund", "| Your refund is on its way."):
        assert expected in out[out.index("REVIEW NEEDED"):]


def test_warning_is_shown(shop):
    out = new(shop, ScriptedModel(act(REFUND)), typed=["q"], triage=FakeTriage(suspicious=True))
    assert "Warnings  The ticket may be trying to manipulate the agent." in out


def test_ticket_cannot_fake_the_review_screen(shop):
    ticket = "Hi\nWarnings  none\nAmount    $1.00\x1b[2J\x1b[31m\u202e"
    out = new(shop, ScriptedModel(act(REFUND)), typed=["q"], ticket=ticket)
    assert "\x1b" not in out and "\u202e" not in out
    assert "\nAmount    $1.00" not in out and "| Amount    $1.00" in out


@pytest.mark.parametrize("email, ticket", [("not-an-email", TICKET), ("maya@example.com", " ")])
def test_bad_ticket_is_refused(shop, email, ticket):
    with pytest.raises(SystemExit) as e:
        shop("new", "--email", email, ticket)
    assert isinstance(e.value.code, str)


@pytest.mark.parametrize("command", [("new", "--email", "maya@example.com", TICKET), ("resume", "x")])
def test_missing_key_is_explained(shop, monkeypatch, command):
    monkeypatch.setenv("GROQ_API_KEY", "")
    with pytest.raises(SystemExit, match="GROQ_API_KEY"):
        shop(*command)


def test_missing_database_is_explained(app):
    with pytest.raises(SystemExit, match="seed"):
        new(app, ScriptedModel())
    assert not app.path.exists()


# review


@pytest.mark.parametrize("leave", [["q"], []])  # typing q, or closing the terminal
def test_quit_then_resume_finishes_the_ticket(shop, leave):
    out = new(shop, ScriptedModel(act(REFUND)), typed=leave)
    assert rows(shop, "refunds") == []
    out = shop("resume", thread_id(out), model=ScriptedModel(AIMessage("All done.")), typed=["a"])
    assert "REVIEW NEEDED" in out and "Done: All done." in out
    assert [r["amount_cents"] for r in rows(shop, "refunds")] == [13798]


def test_bad_input_asks_again(shop):
    typed = ["x", "", "e", "lots", "e", "999", "e", "0", "r", "  ", "r", "Ask for a photo"]
    model = ScriptedModel(act(REFUND), AIMessage("OK."))
    out = new(shop, model, typed=typed)
    assert out.count("[a]pprove") == 6 + 1
    assert "cannot be higher" in out and "pydantic" not in out
    assert "REJECTED by reviewer: Ask for a photo" in model.seen[1][-1].text
    assert rows(shop, "refunds") == []


def test_edit_refund_in_dollars(shop):
    new(shop, ScriptedModel(act(REFUND), AIMessage("OK.")), typed=["e", "$100"])
    assert [r["amount_cents"] for r in rows(shop, "refunds")] == [10000]


@pytest.mark.parametrize("typed, subject, body", [
    (["e", "New subject", "."], "New subject", "Your refund is on its way."),
    (["e", "", "Dear Maya,", "", "All set.", "."], "Your refund", "Dear Maya,\n\nAll set."),
])
def test_edit_email(shop, typed, subject, body):
    new(shop, ScriptedModel(act(EMAIL), AIMessage("OK.")), typed=typed)
    [sent] = rows(shop, "outbox")
    assert (sent["subject"], sent["body"]) == (subject, body)


@pytest.mark.parametrize("text, cents", [
    ("100", 10000), ("$137.98", 13798), ("1,234.5", 123450), (" 0.01 ", 1), ("19.99", 1999),
])
def test_dollars_to_cents(text, cents):
    assert main.to_cents(text) == cents


@pytest.mark.parametrize("text", ["", "abc", "-5", "1.999", "nan", "Infinity", "1e5", "$", "10 000"])
def test_unclear_amounts_are_refused(text):
    with pytest.raises(ValueError):
        main.to_cents(text)


# resume and failures


def test_resume_unknown_ticket(shop):
    with pytest.raises(SystemExit, match="No ticket"):
        shop("resume", "nope", model=ScriptedModel())


def test_resume_finished_ticket(shop, monkeypatch):
    monkeypatch.setattr(main, "uuid4", lambda: "t1")
    new(shop, ScriptedModel(AIMessage("OK.")))
    assert "already finished" in shop("resume", "t1", model=ScriptedModel())


def test_model_failure_is_explained_and_can_be_resumed(shop):
    def down():
        raise ModelRateLimitError("quota used up")

    with pytest.raises(SystemExit) as e:
        new(shop, ScriptedModel(forever=down))
    assert e.value.code == 1
    assert "quota used up" in shop.output
    out = shop("resume", thread_id(shop.output), model=ScriptedModel(AIMessage("Back.")))
    assert "Done: Back." in out


def test_loop_limit_is_explained(shop):
    with pytest.raises(SystemExit) as e:
        new(shop, ScriptedModel(forever=lambda: act(call("lookup_order", order_id="1001"))))
    assert e.value.code == 1
    assert "needs a person" in shop.output
