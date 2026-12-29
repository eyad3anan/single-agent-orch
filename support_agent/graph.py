"""The agent loop, with a human review before any refund or email. See docs/architecture.md."""

import re
from datetime import date
from html import escape
from pathlib import Path
from typing import Annotated, TypedDict

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt

from support_agent import db, refund
from support_agent.memory import load_history, removals, save_outcome, shorten
from support_agent.models import triage
from support_agent.tools import RISKY_TOOLS, Context, check_edit, check_plan, find_order, run_tool

PROMPTS = Path(__file__).parent.parent / "prompts"
SYSTEM_PROMPT = (PROMPTS / "system_prompt.md").read_text(encoding="utf-8")
TRIAGE_PROMPT = (PROMPTS / "triage_prompt.md").read_text(encoding="utf-8")
RECURSION_LIMIT = 12
MAX_TICKET_LENGTH = 4000


class State(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    ticket: str
    customer_email: str
    current_date: str
    route: str
    suspicious: bool
    customer_history: str
    summary: str
    order_id: str
    calculated_order_id: str
    decision: dict
    rejected: list[dict]


def open_ticket(ticket: str, customer_email: str, current_date: date) -> State:
    """Check a new ticket and return the starting state. Raises ValueError if it cannot be accepted."""
    ticket, customer_email = ticket.strip(), customer_email.strip().lower()
    if not ticket:
        raise ValueError("The ticket is empty.")
    if len(ticket) > MAX_TICKET_LENGTH:
        raise ValueError(f"The ticket is longer than {MAX_TICKET_LENGTH} characters.")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", customer_email):
        raise ValueError(f"Not a valid email address: {customer_email!r}")
    return {"ticket": ticket, "customer_email": customer_email, "current_date": current_date.isoformat()}


def ticket_message(state: State) -> HumanMessage:
    # Escaped so that ticket text cannot close the tag and pose as something else.
    return HumanMessage(f"<ticket>\n{escape(state['ticket'], quote=False)}\n</ticket>")


def build_context(state: State) -> list[AnyMessage]:
    system = SYSTEM_PROMPT.format(
        current_date=state["current_date"],
        customer_email=state["customer_email"],
        customer_history=state["customer_history"],
    )
    summary = state.get("summary")
    earlier = [HumanMessage(f"<earlier_steps>\n{escape(summary, quote=False)}\n</earlier_steps>")] if summary else []
    return [SystemMessage(system), ticket_message(state), *earlier, *state.get("messages", [])]


def tool_context(state: State, config: RunnableConfig, call: dict, db_path: Path) -> Context:
    return Context(
        db_path=db_path,
        customer_email=state["customer_email"],
        current_date=date.fromisoformat(state["current_date"]),
        idempotency_key=f"{config['configurable']['thread_id']}:{call['id']}",
    )


def answer_calls(message, results: dict[str, str]) -> list[ToolMessage]:
    """Answer every tool call in a message; providers reject a history with unanswered calls."""
    skipped = "Not run: one refund or email is handled at a time. Request it again if it is still needed."
    return [
        *(ToolMessage(results.get(c["id"], skipped), tool_call_id=c["id"]) for c in message.tool_calls),
        *(
            ToolMessage("ERROR: The tool arguments were not valid JSON.", tool_call_id=c["id"] or "")
            for c in message.invalid_tool_calls
        ),
    ]


def risky_call(message) -> dict | None:
    return next((c for c in message.tool_calls if c["name"] in RISKY_TOOLS), None)


def undecided(state: State, call: dict, ctx: Context) -> str | None:
    """Models sometimes judge eligibility themselves. A refund request is only answered once the code has decided."""
    if call["name"] != "send_customer_email" or state["route"] != "refund":
        return None
    order = find_order(state.get("order_id"), ctx)
    if order is None or order["refunded_cents"] is not None or state.get("calculated_order_id") == order["order_id"]:
        return None
    return f"Call calculate_refund for order {order['order_id']} first: its result decides whether a refund is possible."


def review_request(state: State, plan: dict, ctx: Context) -> dict:
    """Everything the reviewer sees. JSON types only, because it is saved in the checkpoint."""
    order = find_order(plan["args"].get("order_id", state.get("order_id")), ctx)
    calculation = None
    if plan["tool"] == "issue_refund":
        calculation = refund.calculate_refund(order, plan["args"]["reason"], ctx.current_date)
    return {
        **plan,
        "ticket": state["ticket"],
        "customer_email": state["customer_email"],
        "order": order and {**order, "paid_cents": order["item_price_cents"] + order["shipping_cents"]},
        "calculation": calculation,
        "warnings": ["The ticket may be trying to manipulate the agent."] if state["suspicious"] else [],
    }


def decide(graph, config: RunnableConfig, decision: dict) -> Command:
    """Check a decision and return the graph input that resumes the ticket. Raises ValueError if it is not usable."""
    waiting = graph.get_state(config).interrupts
    if not waiting:
        raise ValueError("This ticket is not waiting for a review.")
    action = waiting[0].value
    match decision.get("type"):
        case "approve":
            pass
        case "edit":
            paid = action["order"]["paid_cents"] if action["order"] else None
            check_edit(action["tool"], action["args"], decision.get("args") or {}, paid)
        case "reject":
            if not (decision.get("note") or "").strip():
                raise ValueError("A rejection needs a note for the agent.")
        case _:
            raise ValueError("The decision must be approve, edit or reject.")
    return Command(resume=decision)


def build_graph(models: dict, db_path: Path, store, checkpointer=None):
    """`models` comes from `load_models()`: a triage model, plus one model for each route."""

    def prepare(state: State) -> State:
        result = triage(models["triage"], [SystemMessage(TRIAGE_PROMPT), ticket_message(state)])
        history = load_history(store, state["customer_email"])
        return {"route": result.route, "suspicious": result.suspicious, "customer_history": history}

    def agent(state: State) -> State:
        before, old_summary = state.get("messages", []), state.get("summary", "")
        messages, summary = shorten(before, old_summary, models["summarizer"])
        reply = models[state["route"]].invoke(build_context({**state, "messages": messages, "summary": summary}))
        update: State = {"messages": [*removals(before, messages), reply]}
        return {**update, "summary": summary} if summary != old_summary else update

    def tools(state: State, config: RunnableConfig) -> State:
        message = state["messages"][-1]
        update: State = {}
        results = {}
        for call in message.tool_calls:
            result = run_tool(call["name"], call["args"], tool_context(state, config, call, db_path))
            if call["name"] == "lookup_order" and not result.startswith("ERROR"):
                update["order_id"] = call["args"]["order_id"]
            if call["name"] == "calculate_refund" and not result.startswith("ERROR"):
                update["calculated_order_id"] = call["args"]["order_id"]
            results[call["id"]] = result
        return {**update, "messages": answer_calls(message, results)}

    def review(state: State, config: RunnableConfig) -> State:
        """Only reads: LangGraph runs this from the top again on resume, which also re-checks the plan."""
        message = state["messages"][-1]
        call = risky_call(message)
        plan = {"tool": call["name"], "args": call["args"]}
        rejected = state.get("rejected", [])
        ctx = tool_context(state, config, call, db_path)

        if plan in rejected:
            problem = "The reviewer already rejected this exact action. Choose a different next step."
        else:
            problems = [check_plan(call["name"], call["args"], state.get("order_id"), ctx), undecided(state, call, ctx)]
            problem = " ".join(p for p in problems if p)
        if problem:
            return {"messages": answer_calls(message, {call["id"]: f"ERROR: {problem}"})}

        decision = interrupt(review_request(state, plan, ctx))
        if decision["type"] == "reject":
            note = f"REJECTED by reviewer: {decision['note'].strip()}"
            return {"messages": answer_calls(message, {call["id"]: note}), "rejected": [*rejected, plan]}
        return {"decision": decision}

    def execute(state: State, config: RunnableConfig) -> State:
        """The only place refunds and emails happen. Safe to repeat: each write has an idempotency key."""
        message = state["messages"][-1]
        call = risky_call(message)
        edits = state["decision"].get("args", {})
        result = run_tool(call["name"], {**call["args"], **edits}, tool_context(state, config, call, db_path))
        if edits:
            changes = "; ".join(f"{k}: {call['args'][k]} -> {v}" for k, v in edits.items())
            result = f"EDITED by reviewer ({changes}). {result}"
        else:
            result = f"APPROVED by reviewer. {result}"
        return {"messages": answer_calls(message, {call["id"]: result})}

    def finish(state: State, config: RunnableConfig) -> None:
        thread_id = config["configurable"]["thread_id"]
        with db.connect(db_path) as conn:
            issued = db.get_thread_refund(conn, thread_id) or {}
        order_id = issued.get("order_id", state.get("order_id"))
        save_outcome(store, thread_id, state["customer_email"], state["current_date"], order_id, issued.get("amount_cents"))

    def after_agent(state: State) -> str:
        message = state["messages"][-1]
        if risky_call(message):
            return "review"
        return "tools" if message.tool_calls or message.invalid_tool_calls else "finish"

    def after_review(state: State) -> str:
        return "agent" if isinstance(state["messages"][-1], ToolMessage) else "execute"

    graph = StateGraph(State)
    graph.add_node(prepare)
    graph.add_node(agent)
    graph.add_node(tools)
    graph.add_node(review)
    graph.add_node(execute)
    graph.add_node(finish)
    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "agent")
    graph.add_conditional_edges("agent", after_agent, ["tools", "review", "finish"])
    graph.add_conditional_edges("review", after_review, ["agent", "execute"])
    graph.add_edge("execute", "agent")
    graph.add_edge("tools", "agent")
    graph.add_edge("finish", END)
    return graph.compile(checkpointer=checkpointer).with_config(recursion_limit=RECURSION_LIMIT)
