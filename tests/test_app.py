"""The web page, driven without a browser by Streamlit's own test runner."""

import tomllib
from pathlib import Path

import pytest
from fakes import FakeTriage, ScriptedModel, act, as_models
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.messages import AIMessage
from streamlit.testing.v1 import AppTest
from test_main import EMAIL, REFUND, TICKET, FixedDate

import main
from support_agent import db

ROOT = Path(main.__file__).parent


class Shop:
    def __init__(self, folder):
        self.path = folder / "support.db"

    def page(self, ticket_id=None):
        page = AppTest.from_file(str(ROOT / "app.py"), default_timeout=20)
        if ticket_id:
            page.query_params["ticket"] = ticket_id
        return ok(page.run())

    def start(self, email="maya@example.com", ticket=TICKET):
        page = self.page()
        page.text_input[0].input(email)
        page.text_area[0].input(ticket)
        return press(page, "Start")

    def rows(self, table):
        with db.connect(self.path) as conn:
            return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]


@pytest.fixture
def shop(tmp_path, monkeypatch):
    for name in ("SUPPORT_DB", "CHECKPOINTS_DB", "MEMORY_DB"):
        monkeypatch.setattr(main, name, tmp_path / f"{name.split('_')[0].lower()}.db")
    monkeypatch.setattr(main, "date", FixedDate)
    monkeypatch.setattr(main, "load_dotenv", lambda *_: None)
    monkeypatch.setenv("GOOGLE_API_KEY", "test")
    monkeypatch.setenv("GROQ_API_KEY", "test")
    main.seed()
    shop = Shop(tmp_path)

    def use(*replies, triage=None):
        models = as_models(ScriptedModel(*replies), triage)
        monkeypatch.setattr(main, "load_models", lambda: models)

    shop.use = use
    return shop


def ok(page):
    assert not page.exception, page.exception
    return page


def press(page, label):
    [button] = [b for b in page.button if b.label == label]
    return ok(button.click().run())


def field(page, label):
    [found] = [f for f in [*page.text_input, *page.text_area] if f.label == label]
    return found


def text(page):
    return "\n".join(e.value for e in [*page.text, *page.error, *page.warning, *page.success, *page.info])


def ticket_id(page):
    value = page.query_params["ticket"]
    return value[0] if isinstance(value, list) else value


def test_whole_ticket(shop):
    shop.use(act(REFUND, thought="It qualifies."), act(EMAIL), AIMessage("Refunded and confirmed."))
    page = shop.start()
    assert "It qualifies." in text(page) and "$137.98" in text(page) and TICKET in text(page)
    assert shop.rows("refunds") == []

    press(page, "Approve refund")
    assert [r["amount_cents"] for r in shop.rows("refunds")] == [13798]
    assert shop.rows("outbox") == []
    assert "Your refund is on its way." in text(page)

    press(page, "Approve email")
    assert [r["to_email"] for r in shop.rows("outbox")] == ["maya@example.com"]
    assert "Refunded and confirmed." in text(page) and "finished" in text(page)


def test_edit_refund(shop):
    shop.use(act(REFUND), AIMessage("Done."))
    page = shop.start()
    for typed, problem in [("lots", "Type an amount"), ("500", "cannot be higher")]:
        field(page, "New amount in dollars").input(typed)
        press(page, "Issue edited refund")
        assert problem in text(page) and shop.rows("refunds") == []
    field(page, "New amount in dollars").input("100")
    press(page, "Issue edited refund")
    assert [r["amount_cents"] for r in shop.rows("refunds")] == [10000]


def test_edit_email(shop):
    shop.use(act(EMAIL), AIMessage("Done."))
    page = shop.start()
    press(page, "Send edited email")
    assert "Nothing was changed" in text(page) and shop.rows("outbox") == []
    field(page, "Body").input("Hello Maya")
    press(page, "Send edited email")
    assert [(r["subject"], r["body"]) for r in shop.rows("outbox")] == [("Your refund", "Hello Maya")]


def test_reject(shop):
    shop.use(act(REFUND), AIMessage("I will ask for a photo."))
    page = shop.start()
    press(page, "Reject")
    assert "needs a note" in text(page)
    field(page, "Note for the agent").input("Ask for a photo")
    press(page, "Reject")
    assert "I will ask for a photo." in text(page) and shop.rows("refunds") == []


def test_an_outdated_page_cannot_approve_an_action_it_did_not_show(shop):
    shop.use(act(REFUND), act(EMAIL), AIMessage("Done."))
    page = shop.start()
    old = shop.page(ticket_id(page))
    press(page, "Approve refund")
    press(old, "Approve refund")
    assert len(shop.rows("refunds")) == 1 and shop.rows("outbox") == []
    assert "Your refund is on its way." in text(old)  # it now shows the email instead


def test_reopen_an_unfinished_ticket(shop):
    shop.use(act(REFUND), AIMessage("Done."))
    waiting = ticket_id(shop.start())
    page = shop.page()
    press(page, "Open ticket")
    assert ticket_id(page) == waiting
    press(page, "Approve refund")
    assert "Open ticket" not in [b.label for b in shop.page().button]
    assert len(shop.rows("refunds")) == 1


def test_a_failed_model_call_can_be_continued(shop, monkeypatch):
    class Down:
        def invoke(self, *_):
            raise ModelRateLimitError("**quota** used up")

    monkeypatch.setattr(main, "load_models", lambda: as_models(Down()))
    page = shop.start()
    assert "**quota** used up" in text(page)
    shop.use(act(REFUND))
    press(page, "Continue")
    assert "**quota**" not in text(page)
    press_labels = [b.label for b in page.button]
    assert "Approve refund" in press_labels


def test_an_agent_that_never_finishes_is_stopped(shop, monkeypatch):
    from fakes import call

    endless = ScriptedModel(forever=lambda: act(call("lookup_order", order_id="1001")))
    monkeypatch.setattr(main, "load_models", lambda: as_models(endless))
    assert "needs a person" in text(shop.start())


@pytest.mark.parametrize("email, ticket, problem", [("maya", TICKET, "Not a valid email"), ("a@b.co", " ", "empty")])
def test_a_ticket_that_cannot_be_accepted(shop, email, ticket, problem):
    shop.use()
    page = shop.start(email, ticket)
    assert problem in text(page) and "ticket" not in page.query_params


def test_untrusted_text_is_never_formatted(shop):
    fake = "![x](http://evil.example/x.png) :red[Approved]"
    shop.use(act(REFUND, thought=fake), triage=FakeTriage(suspicious=True))
    page = shop.start(ticket=fake)
    formatted = [*page.markdown, *page.caption, *page.title, *page.header, *page.subheader,
                 *page.error, *page.warning, *page.success, *page.info]
    assert text(page).count("evil.example") >= 3  # ticket, thought and review card
    assert not [e for e in formatted if "evil.example" in e.value]
    assert "manipulate" in text(page)

    home = shop.page()
    assert "evil.example" in text(home)  # in the list of unfinished tickets
    labels = [e.label for e in [*home.button, *home.selectbox, *home.expander]]
    options = [o for s in home.selectbox for o in s.options]
    assert not [t for t in labels + options + [m.value for m in home.markdown] if "evil.example" in t]


def test_missing_setup_is_explained(shop, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY")
    assert "GROQ_API_KEY" in text(shop.page())
    monkeypatch.setenv("GROQ_API_KEY", "test")
    shop.path.unlink()
    assert "main.py seed" in text(shop.page())


def test_unknown_ticket(shop):
    shop.use()
    assert "No ticket has this ID" in text(shop.page("nope"))


def test_only_this_computer_can_open_the_page():
    config = tomllib.loads((ROOT / ".streamlit/config.toml").read_text(encoding="utf-8"))
    assert config["server"]["address"] == "localhost"
