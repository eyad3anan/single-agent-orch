import re
from datetime import date, timedelta
from pathlib import Path

import pytest

from support_agent.refund import CHANGED_MIND, DAMAGED_OR_WRONG_DAYS, calculate_refund, dollars

TODAY = date(2026, 12, 28)
POLICY = Path(__file__).parent.parent / "data" / "return_policy.md"


def order(category="electronics", item=12999, shipping=799, days=10, final_sale=0, refunded=None):
    delivered = None if days is None else (TODAY - timedelta(days=days)).isoformat()
    return {
        "category": category,
        "item_price_cents": item,
        "shipping_cents": shipping,
        "final_sale": final_sale,
        "delivered_date": delivered,
        "refunded_cents": refunded,
    }


# The table in docs/tools-and-guardrails.md. None means not eligible.
@pytest.mark.parametrize(
    "category, item, shipping, days, reason, final_sale, expected",
    [
        ("electronics", 12999, 799, 10, "damaged", 0, 13798),
        ("electronics", 12999, 799, 10, "changed_mind", 0, 11049),
        ("electronics", 12999, 799, 31, "damaged", 0, None),
        ("clothing", 5950, 500, 60, "changed_mind", 0, 5950),
        ("clothing", 5950, 500, 61, "changed_mind", 0, None),
        ("clothing", 2500, 500, 3, "changed_mind", 1, None),
        ("clothing", 2500, 500, 3, "wrong_item", 1, 3000),
        ("home", 8000, 1200, 5, "changed_mind", 0, 7200),
        ("home", 8000, 1200, None, "damaged", 0, None),
    ],
)
def test_documented_examples(category, item, shipping, days, reason, final_sale, expected):
    result = calculate_refund(order(category, item, shipping, days, final_sale), reason, TODAY)
    assert result["eligible"] is (expected is not None)
    assert result["amount_cents"] == (expected or 0)


@pytest.mark.parametrize("category, last_day", [("electronics", 30), ("home", 30)])
def test_last_day_of_window_counts(category, last_day):
    assert calculate_refund(order(category, days=last_day), "changed_mind", TODAY)["eligible"]
    assert not calculate_refund(order(category, days=last_day + 1), "changed_mind", TODAY)["eligible"]


def test_last_day_for_damaged_items_counts():
    assert calculate_refund(order(days=30), "damaged", TODAY)["eligible"]


def test_already_refunded_is_not_eligible():
    assert not calculate_refund(order(refunded=13798), "damaged", TODAY)["eligible"]


def test_delivery_date_in_the_future_counts_as_not_delivered():
    assert not calculate_refund(order(days=-1), "damaged", TODAY)["eligible"]


def test_half_cent_fee_rounds_up():
    # 15% of $0.10 is 1.5 cents, so the fee is 2 cents.
    assert calculate_refund(order(item=10), "changed_mind", TODAY)["amount_cents"] == 8


def test_unknown_reason_raises():
    with pytest.raises(ValueError):
        calculate_refund(order(), "because", TODAY)


def test_result_explains_itself():
    result = calculate_refund(order(), "changed_mind", TODAY)
    assert result["amount_display"] == "$110.49"
    assert result["breakdown"] == "$129.99 item - $19.50 restocking fee (15%)"
    assert result["rule"] == "Change of mind, electronics: day 10 of 30"


def test_dollars():
    assert [dollars(5), dollars(13798), dollars(123456789)] == ["$0.05", "$137.98", "$1,234,567.89"]


def test_policy_document_matches_constants():
    found = {}
    for section in POLICY.read_text(encoding="utf-8").split("\n## ")[1:]:
        window = re.search(r"Return window: (\d+) days", section)
        fee = re.search(r"Restocking fee: (\d+)%", section)
        if window and fee:
            found[section.split("\n")[0].lower()] = (int(window[1]), int(fee[1]))
    assert found == {**CHANGED_MIND, "damaged or wrong items": (DAMAGED_OR_WRONG_DAYS, 0)}
