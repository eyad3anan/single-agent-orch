"""The agent loop: prepare -> agent -> tools -> agent -> ... -> end."""

import re
from datetime import date
from html import escape
from pathlib import Path
from typing import Annotated, TypedDict

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from support_agent.tools import RISKY_TOOLS, Context, run_tool

SYSTEM_PROMPT = (Path(__file__).parent.parent / "prompts" / "system_prompt.md").read_text(encoding="utf-8")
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
    order_id: str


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


def build_context(state: State) -> list[AnyMessage]:
    system = SYSTEM_PROMPT.format(
        current_date=state["current_date"],
        customer_email=state["customer_email"],
        customer_history=state["customer_history"],
    )
    # Escaped so that ticket text cannot close the tag and pose as something else.
    ticket = f"<ticket>\n{escape(state['ticket'], quote=False)}\n</ticket>"
    return [SystemMessage(system), HumanMessage(ticket), *state.get("messages", [])]


def build_graph(model, db_path: Path, checkpointer=None):
    """`model` takes a list of messages and returns an AIMessage. Tools are already bound to it."""

    def prepare(state: State) -> State:
        # shortcut: fixed values, until triage (phase 5) and customer memory (phase 6) exist
        return {"route": "refund", "suspicious": False, "customer_history": "none"}

    def agent(state: State) -> State:
        return {"messages": [model.invoke(build_context(state))]}

    def tools(state: State, config: RunnableConfig) -> State:
        message = state["messages"][-1]
        update: State = {"messages": []}
        for call in message.tool_calls:
            if call["name"] in RISKY_TOOLS:
                # shortcut: refused outright, until the review step (phase 4) exists
                result = f"ERROR: {call['name']} needs human review, which is not available."
            else:
                result = run_tool(call["name"], call["args"], Context(
                    db_path=db_path,
                    customer_email=state["customer_email"],
                    current_date=date.fromisoformat(state["current_date"]),
                    idempotency_key=f"{config['configurable']['thread_id']}:{call['id']}",
                ))
                if call["name"] == "lookup_order" and not result.startswith("ERROR"):
                    update["order_id"] = call["args"]["order_id"]
            update["messages"].append(ToolMessage(result, tool_call_id=call["id"]))
        for call in message.invalid_tool_calls:
            update["messages"].append(
                ToolMessage("ERROR: The tool arguments were not valid JSON.", tool_call_id=call["id"] or "")
            )
        return update

    def after_agent(state: State) -> str:
        message = state["messages"][-1]
        return "tools" if message.tool_calls or message.invalid_tool_calls else END

    graph = StateGraph(State)
    graph.add_node(prepare)
    graph.add_node(agent)
    graph.add_node(tools)
    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "agent")
    graph.add_conditional_edges("agent", after_agent, ["tools", END])
    graph.add_edge("tools", "agent")
    return graph.compile(checkpointer=checkpointer).with_config(recursion_limit=RECURSION_LIMIT)
