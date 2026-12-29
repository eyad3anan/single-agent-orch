"""Refund rules from data/return_policy.md. All amounts are integer cents."""

from datetime import date

# category: (return window in days, restocking fee in percent)
CHANGED_MIND = {"electronics": (30, 15), "clothing": (60, 0), "home": (30, 10)}
DAMAGED_OR_WRONG_DAYS = 30


def dollars(cents: int) -> str:
    return f"${cents // 100:,}.{cents % 100:02d}"


def restocking_fee(order) -> int:
    fee_percent = CHANGED_MIND[order["category"]][1]
    return (order["item_price_cents"] * fee_percent + 50) // 100  # rounds half a cent up


def calculate_refund(order, reason: str, current_date: date) -> dict:
    """`order` is an orders row plus `refunded_cents`, which is None if never refunded."""
    if reason not in ("damaged", "wrong_item", "changed_mind"):
        raise ValueError(f"Unknown reason: {reason}")

    if order["refunded_cents"] is not None:
        return _not_eligible(f"Already refunded {dollars(order['refunded_cents'])}")

    delivered = order["delivered_date"]
    days = (current_date - date.fromisoformat(delivered)).days if delivered else -1
    if days < 0:
        return _not_eligible("Not delivered yet; a person needs to follow up")

    item, shipping = order["item_price_cents"], order["shipping_cents"]

    if reason != "changed_mind":
        rule = f"Damaged or wrong item: day {days} of {DAMAGED_OR_WRONG_DAYS}"
        if days > DAMAGED_OR_WRONG_DAYS:
            return _not_eligible(rule)
        return _eligible(item + shipping, f"{dollars(item)} item + {dollars(shipping)} shipping", rule)

    if order["final_sale"]:
        return _not_eligible("Final sale: no change-of-mind returns")

    window, fee_percent = CHANGED_MIND[order["category"]]
    rule = f"Change of mind, {order['category']}: day {days} of {window}"
    if days > window:
        return _not_eligible(rule)
    fee = restocking_fee(order)
    breakdown = f"{dollars(item)} item"
    if fee:
        breakdown += f" - {dollars(fee)} restocking fee ({fee_percent}%)"
    return _eligible(item - fee, breakdown, rule)


def _eligible(amount: int, breakdown: str, rule: str) -> dict:
    return {
        "eligible": True,
        "amount_cents": amount,
        "amount_display": dollars(amount),
        "breakdown": breakdown,
        "rule": rule,
    }


def _not_eligible(rule: str) -> dict:
    return {**_eligible(0, "", rule), "eligible": False}
