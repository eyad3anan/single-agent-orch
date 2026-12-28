import pytest

import main
from support_agent import db


@pytest.fixture
def path(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "SUPPORT_DB", tmp_path / "support.db")
    return tmp_path / "support.db"


def refund(path):
    with db.connect(path) as conn:
        conn.execute("INSERT INTO refunds (order_id, idempotency_key, amount_cents, reason) VALUES ('1001', 'k', 1, 'damaged')")


def count(path, table):
    with db.connect(path) as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_seed_creates_orders_and_repeats_without_asking(path, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("should not ask"))
    main.main(["seed"])
    main.main(["seed"])
    assert count(path, "orders") == 7


@pytest.mark.parametrize("answer, left", [("n", 1), ("", 1), ("y", 0)])
def test_seed_asks_before_erasing_activity(path, monkeypatch, answer, left):
    main.main(["seed"])
    refund(path)
    monkeypatch.setattr("builtins.input", lambda _: answer)
    main.main(["seed"])
    assert count(path, "refunds") == left
