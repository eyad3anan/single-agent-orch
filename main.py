import argparse
import os
import re
import sys
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.errors import GraphRecursionError
from langgraph.store.sqlite import SqliteStore

from support_agent import db
from support_agent.graph import build_graph, decide, open_ticket
from support_agent.models import MODEL_ERRORS, load_models
from support_agent.refund import dollars

ROOT = Path(__file__).parent
SUPPORT_DB = ROOT / "support.db"
CHECKPOINTS_DB = ROOT / "checkpoints.db"
MEMORY_DB = ROOT / "memory.db"


# Commands


def seed() -> None:
    if db.has_activity(SUPPORT_DB):
        answer = input("This erases the refunds and emails in support.db. Continue? [y/N] ")
        if answer.strip().lower() != "y":
            print("Nothing changed.")
            return
    db.seed(SUPPORT_DB, date.today())
    print(f"Created {len(db.SAMPLE_ORDERS)} sample orders in {SUPPORT_DB.name}.")


def new(email: str, ticket: str) -> None:
    try:
        start = open_ticket(ticket, email, date.today())
    except ValueError as e:
        sys.exit(str(e))
    with agent() as graph:
        work(graph, str(uuid4()), start)


def resume(thread_id: str) -> None:
    with agent() as graph:
        state = graph.get_state(thread_config(thread_id))
        if not state.values:
            sys.exit(f"No ticket has the ID {thread_id}.")
        if not state.next:
            print("This ticket is already finished.")
            return
        work(graph, thread_id, None)  # None continues from the last checkpoint


# Running a ticket


@contextmanager
def agent():
    load_dotenv(ROOT / ".env")
    missing = [key for key in ("GOOGLE_API_KEY", "GROQ_API_KEY") if not os.environ.get(key)]
    if missing:
        sys.exit(f"Missing from the .env file: {', '.join(missing)}. README.md explains how to add keys.")
    if not SUPPORT_DB.exists():
        sys.exit("There are no orders yet. Run this first: uv run main.py seed")
    with (
        SqliteSaver.from_conn_string(str(CHECKPOINTS_DB)) as checkpointer,
        SqliteStore.from_conn_string(str(MEMORY_DB)) as store,
    ):
        store.setup()
        yield build_graph(load_models(), SUPPORT_DB, store, checkpointer)


def thread_config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


def work(graph, thread_id: str, step) -> None:
    """Run the ticket, stopping at each review, until it is finished or the reviewer leaves."""
    config = thread_config(thread_id)
    how_to_resume = f"To continue: uv run main.py resume {thread_id}"
    print(f"Ticket {thread_id}")
    try:
        while True:
            for update in graph.stream(step, config, stream_mode="updates"):
                show_progress(update)
            waiting = graph.get_state(config).interrupts
            if not waiting:
                return
            step = ask_reviewer(graph, config, waiting[0].value)
            if step is None:
                print(f"\nPaused and saved. {how_to_resume}")
                return
    except (EOFError, KeyboardInterrupt):
        print(f"\nStopped and saved. {how_to_resume}")
    except GraphRecursionError:
        print(f"\nThe agent used all its steps without finishing, so this ticket needs a person. {how_to_resume}")
        sys.exit(1)
    except MODEL_ERRORS as e:
        print(f"\nThe model call failed: {clean(str(e))}\nProgress is saved. {how_to_resume}")
        sys.exit(1)


def show_progress(update: dict) -> None:
    for node, values in update.items():
        if node == "prepare":
            print(f"Triage: {values['route']}{' (suspicious)' if values['suspicious'] else ''}")
        elif node != "__interrupt__" and values:  # finish returns nothing
            for message in values.get("messages", []):
                show_message(message)


def show_message(message) -> None:
    if message.type == "tool":
        print(f"Observation: {clean(message.text)}")
    elif message.type == "ai":
        label = "Thought" if message.tool_calls or message.invalid_tool_calls else "Done"
        model = message.response_metadata.get("model_name")
        text = message.text if label == "Done" else thought(message)
        print(f"\n{label}: {clean(text)}{f'  [{model}]' if model else ''}")
        for call in message.tool_calls:
            args = ", ".join(f"{k}={v!r}" for k, v in call["args"].items())
            print(clean(f"Action: {call['name']}({args})"))


def thought(message) -> str:
    """The model's reasoning on one line. Some models send it apart from the text, and some send none."""
    blocks = (block.get("reasoning", "") for block in message.content_blocks if block["type"] == "reasoning")
    return " ".join((message.text or " ".join(blocks)).split()) or "(none given)"


# Review


def ask_reviewer(graph, config: dict, action: dict):
    """Show the planned action and return the step that carries out the decision, or None to leave."""
    show_review(action)
    while True:
        choice = input("\n[a]pprove  [e]dit  [r]eject  [q]uit and resume later: ").strip().lower()
        try:
            match choice:
                case "a":
                    decision = {"type": "approve"}
                case "e":
                    decision = {"type": "edit", "args": ask_edits(action)}
                case "r":
                    decision = {"type": "reject", "note": input("Note for the agent: ")}
                case "q":
                    return None
                case _:
                    raise ValueError("Type a, e, r or q.")
            return decide(graph, config, decision)
        except ValueError as e:
            print(e)


def show_review(action: dict) -> None:
    print("\n" + "=" * 60 + "\nREVIEW NEEDED")
    for label, value in review_rows(action):
        row(label, quoted(value) if label in ("Body", "Ticket") else value)


def review_rows(action: dict) -> list[tuple[str, str]]:
    """What the reviewer needs to see, as (label, value). The values are not cleaned."""
    args, order, result = action["args"], action["order"], action["calculation"]
    rows = [("Action", action["tool"])]
    if order:
        refunded = order["refunded_cents"]
        status = "nothing refunded yet" if refunded is None else f"refunded {dollars(refunded)}"
        paid = dollars(order["paid_cents"])
        rows.append(
            ("Order", f"{order['order_id']}  {order['product_name']} ({order['category']}), paid {paid}, {status}")
        )
    if action["tool"] == "issue_refund":
        rows += [
            ("Amount", dollars(args["amount_cents"])),
            ("Reason", args["reason"]),
            ("Rule", result["rule"]),
            ("Math", result["breakdown"]),
        ]
    else:
        rows += [("To", action["customer_email"]), ("Subject", args["subject"]), ("Body", args["body"])]
    return [*rows, ("Ticket", action["ticket"]), ("Warnings", "; ".join(action["warnings"]) or "none")]


def ask_edits(action: dict) -> dict:
    if action["tool"] == "issue_refund":
        return {"amount_cents": to_cents(input("New amount in dollars: "))}
    edits = {}
    if subject := input("New subject (Enter keeps it): ").strip():
        edits["subject"] = subject
    print("New body. Type a single . on its own line to finish, or as the first line to keep it.")
    lines = list(iter(input, "."))
    if lines:
        edits["body"] = "\n".join(lines)
    return edits


def to_cents(text: str) -> int:
    text = text.strip()
    if not re.fullmatch(r"\$?\d[\d,]*(\.\d{1,2})?", text, re.ASCII):
        raise ValueError("Type an amount like 100 or 137.98.")
    return int(Decimal(re.sub(r"[$,]", "", text)) * 100)


# Text from customers and models is not trusted: it must not be able to redraw or imitate the screen.


def clean(text: str) -> str:
    return "".join(c if c.isprintable() or c == "\n" else "?" for c in text)


def quoted(text: str) -> str:
    return "".join(f"\n  | {line}" for line in clean(text).split("\n"))


def row(label: str, value: str) -> None:
    text = value if value.startswith("\n  | ") else clean(value).replace("\n", " ")
    print(f"{label:<10}{text}")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Refund operations agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed", help="create the sample orders")
    new_parser = commands.add_parser("new", help="work on a new ticket")
    new_parser.add_argument("--email", required=True, help="the customer's email address")
    new_parser.add_argument("ticket", help="what the customer wrote, in quotes")
    resume_parser = commands.add_parser("resume", help="continue a saved ticket")
    resume_parser.add_argument("thread_id")
    args = parser.parse_args(argv)
    match args.command:
        case "seed":
            seed()
        case "new":
            new(args.email, args.ticket)
        case "resume":
            resume(args.thread_id)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # Windows uses an older encoding when output is redirected
    main()
