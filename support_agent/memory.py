"""Short-term memory (one ticket's messages) and long-term memory (a customer's past tickets)."""

import json
from pathlib import Path

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, RemoveMessage, SystemMessage
from langchain_core.messages.utils import count_tokens_approximately

from support_agent import refund
from support_agent.models import PROVIDER_DOWN

SUMMARIZER_PROMPT = (Path(__file__).parent.parent / "prompts" / "summarizer_prompt.md").read_text(encoding="utf-8")
MAX_HISTORY_TOKENS = 3000  # Groq's free tier allows about 8,000 tokens a minute
KEEP_TURNS = 2  # a turn is one AI message plus the results of its tool calls
HISTORY_TICKETS = 5
TICKETS = ("tickets",)


def shorten(messages: list[AnyMessage], summary: str, summarizer) -> tuple[list[AnyMessage], str]:
    """Move older turns into the summary if the history is long. Changes nothing if that fails."""
    turns = [i for i, m in enumerate(messages) if isinstance(m, AIMessage)]
    if len(turns) <= KEEP_TURNS or count_tokens_approximately(messages) <= MAX_HISTORY_TOKENS:
        return messages, summary
    cut = turns[-KEEP_TURNS]
    request = f"Current summary:\n{summary or 'none'}\n\nOlder messages:\n" + "\n".join(map(_as_text, messages[:cut]))
    try:
        shorter = summarizer.invoke([SystemMessage(SUMMARIZER_PROMPT), HumanMessage(request)]).text.strip()
    except PROVIDER_DOWN:
        shorter = ""
    return (messages[cut:], shorter) if shorter else (messages, summary)


def removals(before: list[AnyMessage], after: list[AnyMessage]) -> list[RemoveMessage]:
    """Tell the graph state to delete the messages that `shorten` dropped."""
    return [RemoveMessage(id=m.id) for m in before[: len(before) - len(after)]]


def _as_text(message: AnyMessage) -> str:
    if isinstance(message, AIMessage):
        calls = [f"Action: {c['name']} {json.dumps(c['args'])}" for c in message.tool_calls]
        return "\n".join([f"Thought: {message.text}", *calls])
    return f"Result: {message.text}"


def save_outcome(store, thread_id: str, customer_email: str, day: str, order_id: str | None, refund_cents: int | None):
    """Remember how a ticket ended. Holds database facts only, so a ticket cannot plant instructions."""
    store.put(TICKETS, thread_id, {
        "customer_email": customer_email,
        "date": day,
        "order_id": order_id,
        "refund_cents": refund_cents,
    })


def load_history(store, customer_email: str) -> str:
    """This customer's latest tickets as one line of text."""
    items = store.search(TICKETS, filter={"customer_email": customer_email}, limit=HISTORY_TICKETS)
    return "; ".join(_describe(item.value) for item in items) or "none"


def _describe(ticket: dict) -> str:
    order = f"order {ticket['order_id']}" if ticket["order_id"] else "no order"
    cents = ticket["refund_cents"]
    return f"{ticket['date']} {order}: {'no refund' if cents is None else f'refunded {refund.dollars(cents)}'}"
