# AI Customer Support & Refund Operations Agent

An automated support operator for refund requests. It reads a customer's ticket, looks up the order, checks the return policy, works out the exact refund, then stops and asks you before it moves money or emails anyone.

> **Status:** in progress. The refund math, database, tools, agent loop, human review, checkpoints, model routing, fallbacks and memory work in tests, but have not run against the real Gemini and Groq services yet. The `new` and `resume` commands are not built yet, so only `seed` runs today. Progress is tracked in [docs/build-plan.md](docs/build-plan.md).

## What happens to a ticket

1. **Investigate.** The agent looks up the order in SQLite and reads the relevant policy sections.
2. **Evaluate.** Python code checks the dates and rules and calculates the amount to the cent.
3. **Pause.** The planned refund appears in your terminal. You approve, edit or reject it.
4. **Finish.** The agent issues the refund and drafts a confirmation email, which you also review. If you rejected the refund, it reads your note and changes its plan.

You can close the program during a pause and resume later with the thread ID.

Refunds and emails are simulated: they are rows in a local database. No payment or email service is connected.

## Setup

You need [uv](https://docs.astral.sh/uv/) and two API keys:

- Gemini: https://aistudio.google.com/apikey
- Groq: https://console.groq.com/keys

Create a `.env` file in this folder:

```
GOOGLE_API_KEY=your-gemini-key
GROQ_API_KEY=your-groq-key
```

Then:

```
uv sync
uv run main.py seed
uv run main.py new --email maya@example.com "My headphones arrived damaged, order 1001. Can I get a refund?"
```

To continue a paused ticket:

```
uv run main.py resume <thread-id>
```

## Where each concept lives

| Concept | How this project uses it | Code |
|---|---|---|
| Agent loop | The model calls a tool, reads the result, and repeats until it is done | `graph.py` |
| ReAct pattern | One short written thought, then an action, then an observation | `system_prompt.md`, `graph.py` |
| Tool calling | Five tools with Pydantic-checked inputs | `tools.py` |
| Human in the loop | `interrupt()` pauses the graph for approve, edit or reject | `review` node in `graph.py` |
| Model routing | Triage picks a strong or a fast model for each ticket | `models.py` |
| Model fallbacks | If one provider fails, the other takes the call | `models.py` |
| State | One typed dictionary shared by every node | `graph.py` |
| Checkpoints | `SqliteSaver` saves the state after every step | `checkpoints.db` |
| Short-term memory | Messages in one ticket's thread, summarized when long | `memory.py` |
| Long-term memory | `SqliteStore` keeps past outcomes for each customer across tickets | `memory.py`, `memory.db` |
| Guardrails | Checks on the ticket, tool inputs, planned actions and loop length | `tools.py`, `graph.py` |

## Project layout

```
main.py                     terminal commands and the review screen
support_agent/
  graph.py                  state, nodes and wiring
  models.py                 model routing and fallbacks
  tools.py                  tools and their checks
  memory.py                 summaries and customer history
  refund.py                 refund math, no model involved
  db.py                     tables and sample orders
prompts/
  system_prompt.md          main agent instructions
  triage_prompt.md          sorts incoming tickets
  summarizer_prompt.md      shortens long histories
data/
  return_policy.md          the company return policy
docs/
  architecture.md           graph, models, memory, checkpoints
  tools-and-guardrails.md   tools, safety checks, review screen
  build-plan.md             build phases and their checks
tests/
```
