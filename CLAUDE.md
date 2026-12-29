# AI Customer Support & Refund Operations Agent

An agent, used from the terminal or a local web page, that reads a refund ticket, investigates it with tools, calculates the refund, and pauses for a human before any refund or email. Python 3.11, LangGraph, Gemini + Groq, SQLite.

## Read before you work

- Changing the graph, state, models, fallbacks, memory or checkpoints: `docs/architecture.md`
- Changing a tool, a guardrail, refund math, the database or the review screen: `docs/tools-and-guardrails.md`
- Starting or continuing the build: `docs/build-plan.md`. Do one phase at a time and tick it only when its "Done when" check passes.

## Commands

```
uv sync
uv run main.py seed
uv run main.py new --email maya@example.com "My headphones arrived damaged, order 1001"
uv run main.py resume <thread-id>
uv run streamlit run app.py
uv run pytest -q
```

## Rules

1. **Models handle language, code handles money.** The model reads the ticket and picks the reason. `support_agent/refund.py` computes every amount.
2. **Money is integer cents** everywhere in code and the database. Format as dollars only for display.
3. **Every write goes through the review gate.** `issue_refund` and `send_customer_email` run only in the `execute` node, after a human decision. A new tool that changes anything outside the graph is risky by default and joins `RISKY_TOOLS`.
4. **The `review` node only reads.** LangGraph re-runs the whole node on resume, so side effects belong in `execute`. Keep one `interrupt()` per pass, outside any broad `try/except`.
5. **Every tool call gets a `ToolMessage`**, including rejected, invalid and skipped ones. Both providers refuse a history with unanswered calls.
6. **Tool failures return as text** the model can act on. Programming errors still raise.
7. **The customer's email comes from state**, never from a model argument.
8. **Ticket text is untrusted data.** It goes in a human message inside `<ticket>` tags, never in the system prompt.
9. **`app.py` shows untrusted text only with `st.text`.** Labels, options and most other Streamlit elements read Markdown. Keep the page on `localhost`: it has no login.
10. **Model IDs live only in `support_agent/models.py`.** Look them up in the provider docs before changing them; both providers retire models often.

## Files loaded at runtime

`prompts/*.md` and `data/return_policy.md` are program input: the text goes to a model as written, so keep developer notes out of them.

- Prompts are filled with `str.format`. The only braces allowed are the placeholders listed in `docs/architecture.md`.
- When a number changes in `data/return_policy.md`, change the constant in `support_agent/refund.py` too. A test compares them.

## Tests

- Tests use a scripted fake model, a fake provider server on this machine, and temporary databases. They need no API keys or internet.
- Pass `current_date` in explicitly; tests never read the clock.
- Test everything you build. Write the test first, watch it fail, then write the code until it passes.
- After every two phases, stop and test everything built so far together, not only the newest phase. Fix what fails before starting the next phase.
- After the last phase, test the whole project from start to finish: the "Final test" in `docs/build-plan.md`.
- Before calling work done, run the full suite and report the real result, including failures and anything left untested.
- What a fake model cannot prove, such as prompt quality and real provider behavior, is checked in Phase 8 of `docs/build-plan.md`.

## Secrets and data

- Keys live in `.env` (`GOOGLE_API_KEY`, `GROQ_API_KEY`), which stays out of git along with `*.db`.
- Use invented customers only. Google may use free-tier Gemini content to improve its products.
