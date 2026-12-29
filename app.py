"""The web version of main.py, with the same agent and review rules. Run: uv run streamlit run app.py

Text from customers and models is only shown with st.text, which never formats it. Other elements read Markdown,
so a ticket could use them to imitate the page or load an image.
"""

from uuid import uuid4

import streamlit as st
from langgraph.errors import GraphRecursionError

import main
from support_agent import db
from support_agent.graph import MAX_TICKET_LENGTH, decide, open_ticket
from support_agent.models import MODEL_ERRORS
from support_agent.refund import dollars


def home(graph) -> None:
    with st.form("new"):
        st.subheader("New ticket")
        email = st.text_input("Customer email")
        ticket = st.text_area("What the customer wrote", max_chars=MAX_TICKET_LENGTH)
        if st.form_submit_button("Start", type="primary"):
            try:
                start = open_ticket(ticket, email, main.date.today())
            except ValueError as e:
                problem(str(e))
            else:
                thread_id = str(uuid4())
                st.query_params["ticket"] = thread_id
                run(graph, thread_id, start)

    if waiting := unfinished(graph):
        st.subheader("Unfinished tickets")
        for thread_id, description in waiting.items():
            left, right = st.columns([4, 1])
            left.text(description)
            if right.button("Open ticket", key=f"open-{thread_id}"):
                st.query_params["ticket"] = thread_id
                st.rerun()

    with db.connect(main.SUPPORT_DB) as conn:
        refunds = conn.execute("SELECT order_id, amount_cents, reason, created_at FROM refunds ORDER BY created_at DESC")
        refunds = [{**r, "amount_cents": dollars(r["amount_cents"])} for r in map(dict, refunds)]
        emails = conn.execute("SELECT to_email, subject, body, created_at FROM outbox ORDER BY created_at DESC")
        emails = [dict(r) for r in emails]
    for title, rows in (("Refunds", refunds), ("Emails", emails)):
        st.subheader(title)
        if rows:
            st.dataframe(rows, hide_index=True, column_config={"amount_cents": "amount", "created_at": "time (UTC)"})
        else:
            st.text("None yet.")


def unfinished(graph) -> dict[str, str]:
    """Tickets that are paused or stopped partway, by ID."""
    # shortcut: reads every ticket on each page load, keep a status column once there are hundreds.
    graph.checkpointer.setup()
    ids = [r[0] for r in graph.checkpointer.conn.execute("SELECT DISTINCT thread_id FROM checkpoints")]
    states = {i: graph.get_state(main.thread_config(i)) for i in ids}
    return {
        i: main.clean(f"{s.values['customer_email']}: {' '.join(s.values['ticket'].split())[:60]}  ({i[:8]})")
        for i, s in states.items()
        if s.next and "ticket" in s.values
    }


def ticket_page(graph, thread_id: str) -> None:
    if st.button("Back to all tickets"):
        st.query_params.clear()
        st.rerun()
    state = graph.get_state(main.thread_config(thread_id))
    if not state.values:
        st.text("No ticket has this ID.")
        return
    show("From", state.values["customer_email"])
    show("Ticket", state.values["ticket"])
    if state.interrupts:
        review(graph, thread_id, state.interrupts[0])
    elif state.next:
        problem(st.session_state.pop("failure", "This ticket stopped before it was finished."))
        if st.button("Continue", type="primary"):
            run(graph, thread_id, None)  # None continues from the last checkpoint
    else:
        st.success("This ticket is finished.")

    st.subheader("What the agent did")
    if state.values.get("summary"):
        show("Earlier steps", state.values["summary"])
    for message in state.values.get("messages", []):
        show_message(message)


def run(graph, thread_id: str, step) -> None:
    """Run the ticket until its next review or its end, showing each step, then redraw the page from the saved state."""
    try:
        with st.spinner("The agent is working..."):
            for update in graph.stream(step, main.thread_config(thread_id), stream_mode="updates"):
                for node, values in update.items():
                    if node != "__interrupt__" and values:
                        for message in values.get("messages", []):
                            show_message(message)
    except GraphRecursionError:
        st.session_state.failure = "The agent used all its steps without finishing, so this ticket needs a person."
    except MODEL_ERRORS as e:
        st.session_state.failure = f"The model call failed. Progress is saved.\n{e}"
    st.rerun()


def show_message(message) -> None:
    if message.type == "tool":
        show("Observation", message.text)
    elif message.type == "ai":
        done = not (message.tool_calls or message.invalid_tool_calls)
        show("Done" if done else "Thought", message.text if done else main.thought(message))
        for call in message.tool_calls:
            args = ", ".join(f"{k}={v!r}" for k, v in call["args"].items())
            show("Action", f"{call['name']}({args})")


def review(graph, thread_id: str, waiting) -> None:
    # The ID is part of every key, so a click on an outdated page is dropped instead of deciding the next action.
    action, key = waiting.value, waiting.id
    decision = None
    with st.container(border=True):
        st.subheader("Review needed")
        if action["warnings"]:
            st.warning("The ticket may be trying to manipulate the agent.")
        for label, value in main.review_rows(action):
            show(label, value)
        is_refund = action["tool"] == "issue_refund"
        if st.button("Approve refund" if is_refund else "Approve email", type="primary", key=f"approve-{key}"):
            decision = {"type": "approve"}
        with st.expander("Edit"), st.form(f"edit-{key}", border=False):
            if is_refund:
                amount = st.text_input("New amount in dollars")
                if st.form_submit_button("Issue edited refund"):
                    decision = {"type": "edit", "amount": amount}
            else:
                old = action["args"]
                new = {
                    "subject": st.text_input("Subject", old["subject"]),
                    "body": st.text_area("Body", old["body"], height=250),
                }
                if st.form_submit_button("Send edited email"):
                    decision = {"type": "edit", "args": {k: v for k, v in new.items() if v != old[k]}}
        with st.expander("Reject"), st.form(f"reject-{key}", border=False):
            note = st.text_area("Note for the agent")
            if st.form_submit_button("Reject"):
                decision = {"type": "reject", "note": note}

    if decision:
        try:
            if "amount" in decision:
                decision = {"type": "edit", "args": {"amount_cents": main.to_cents(decision["amount"])}}
            if decision.get("args") == {}:
                raise ValueError("Nothing was changed. To send it as it is, approve it.")
            step = decide(graph, main.thread_config(thread_id), decision)
        except ValueError as e:
            problem(str(e))
        else:
            run(graph, thread_id, step)


def show(label: str, value: str) -> None:
    left, right = st.columns([1, 5])
    left.caption(label)
    right.text(main.clean(value))


def problem(message: str) -> None:
    st.error("This needs your attention:")
    st.text(main.clean(message))


st.set_page_config(page_title="Refund agent")
st.title("Refund agent")
try:
    with main.agent() as graph:
        if thread_id := st.query_params.get("ticket"):
            ticket_page(graph, thread_id)
        else:
            home(graph)
except SystemExit as e:  # main.agent() stops the terminal program this way when keys or orders are missing
    problem(str(e))
