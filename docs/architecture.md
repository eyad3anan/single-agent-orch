# Architecture

Claims marked **[tested]** were checked on 2026-12-28 with fake models or a local fake server, using langgraph 1.3.6, langgraph-checkpoint-sqlite 3.2.0, langchain-google-genai 4.6.1 and langchain-groq 1.2.1.

## Graph

```
START -> prepare -> agent --(read-only tool)--> tools ----> agent
                      |
                      +-----(risky tool)------> review --(approve / edit)--> execute -> agent
                      |                            |
                      |                            +--(reject / invalid)--> agent
                      |
                      +-----(no tool call)----> finish -> END
```

| Node | Does | Writes outside the graph |
|---|---|---|
| `prepare` | Runs triage, loads customer history | no |
| `agent` | Summarizes if the history is long, builds the context, calls the model | no |
| `tools` | Runs read-only tools and returns their results or errors | no |
| `review` | Checks the planned action, then calls `interrupt()` | no |
| `execute` | Runs the approved or edited action | refund and outbox rows |
| `finish` | Saves the outcome to long-term memory | memory row |

`open_ticket()` checks the ticket and email and builds the starting state before the graph runs.

Routing after `agent`: if any call in the message is in `RISKY_TOOLS`, go to `review`. `review` handles the first risky call. Every other call in that message gets a `ToolMessage` saying it did not run and can be requested again.

Routing after `review`: if it added a `ToolMessage` (rejected or invalid), go to `agent`. Otherwise go to `execute`.

## State

| Key | Holds |
|---|---|
| `messages` | AI and tool messages, with the `add_messages` reducer |
| `ticket` | The original ticket text; never summarized |
| `customer_email` | Lowercased, from the `--email` option |
| `current_date` | ISO date fixed when the ticket is opened |
| `route` | `refund` or `question`, from triage |
| `suspicious` | True if triage saw an attempt to manipulate the agent |
| `customer_history` | Text built from long-term memory |
| `summary` | Summary of messages that were removed |
| `order_id` | Set when `lookup_order` succeeds |
| `calculated_order_id` | Set when `calculate_refund` succeeds |
| `decision` | The latest human decision |
| `rejected` | Rejected `{tool, args}` pairs |

State holds JSON types and LangChain messages only, so the checkpointer can save it.

`current_date` is fixed at the start so a ticket opened on the last eligible day stays eligible if the reviewer answers the next morning.

## Context for each model call

Built fresh on every `agent` turn, in this order:

1. System message: `prompts/system_prompt.md` with `{current_date}`, `{customer_email}` and `{customer_history}` filled in.
2. Human message: the ticket inside `<ticket>` tags, with `<`, `>` and `&` escaped so it cannot close the tag.
3. Human message: the summary inside `<earlier_steps>` tags, if there is one.
4. The remaining `messages`.

`triage_prompt.md` and `summarizer_prompt.md` have no placeholders. Their input goes in a human message.

Orders and policy text enter only through tools.

## ReAct loop and its limit

The system prompt asks for one short sentence of reasoning before each tool call. The terminal prints it as the Thought, then the tool call as the Action and the result as the Observation.

`recursion_limit=12`, passed in the run config:

- The normal path reaches the refund review on step 9: `prepare`, then agent and tools three times (order, policy, calculation), then `agent`, then `review`. That leaves room for one extra tool round. **[tested]**
- Each resume gets a fresh budget. **[tested]**
- At the limit LangGraph raises `GraphRecursionError`. The saved state remains. **[tested]** `main.py` catches it and reports that the ticket needs a person.

Adding a node or a tool round to the normal path uses up this margin. Recount before doing it.

## Model routing

| Role | Primary | Fallback |
|---|---|---|
| Triage | Groq `openai/gpt-oss-20b` | Gemini `gemini-3.5-flash-lite` |
| Agent, `refund` route | Groq `openai/gpt-oss-120b` | Gemini `gemini-3.5-flash-lite` |
| Agent, `question` route | Gemini `gemini-3.5-flash-lite` | Groq `openai/gpt-oss-20b` |
| Summarizer | Groq `openai/gpt-oss-20b` | Gemini `gemini-3.5-flash-lite` |

Triage returns structured output: `route` and `suspicious`. If triage fails on both providers or returns something invalid, use `route="refund"` and `suspicious=True`. That picks the stronger model and warns the reviewer.

The route selects a model, not permissions. Both routes have the same tools and the same review gate.

These models were listed as available on 2026-12-28, and each Gemini model here has a free tier. Many tutorials still use `gemini-2.5-flash` and `llama-3.3-70b-versatile`. Google has deprecated the first, and Groq ended free and developer access to the second.

On 2026-12-29 Groq's free tier allowed 100 requests per day for `openai/gpt-oss-120b`, about 16 refund tickets **[tested live]**.

- Gemini models: https://ai.google.dev/gemini-api/docs/models
- Groq models: https://console.groq.com/docs/models

## Model fallbacks

Bind tools to each model first, then join them:

```python
primary.bind_tools(TOOLS).with_fallbacks(
    [backup.bind_tools(TOOLS)], exceptions_to_handle=PROVIDER_DOWN
)
```

`PROVIDER_DOWN` needs classes from three places, because LangChain does not convert every provider error **[tested]**:

- `langchain_core.exceptions`: `ModelRateLimitError`, `ModelTimeoutError`, `ModelConnectionError`, `ModelAPIError`
- `groq`: `RateLimitError`, `APIConnectionError` (includes timeouts), `InternalServerError`
- `httpx2`: `TransportError`, which is how Gemini reports timeouts and failed connections

A bad API key or malformed request is left out on purpose. It should fail loudly instead of being hidden by the fallback.

Each provider gets one attempt with a 15-second timeout, so the backup starts at once. That is `max_retries=1` for Gemini, which counts attempts, and `max_retries=0` for Groq, which counts retries and may wait up to 60 seconds before one.

Groq answers a badly written tool call with a 400 whose code is `tool_use_failed`. `models.py` turns only that 400 into an error the fallback handles.

`gemini-helium` was the first choice for refunds. Its free tier allows 20 requests per day, about three tickets, and it was often overloaded **[tested live 2026-12-29]**. Going back to it needs one more change: Gemini refuses tool calls from other models unless they carry a placeholder "thought signature", and LangChain adds that only when the model name has a version number.

A thread can switch providers partway through. The Gemini adapter handles tool calls that came from another model.

If both providers fail, the run stops with its state saved, and `resume` continues it. **[tested]** If Groq is the backup and its model writes a malformed tool call, Groq answers with a 400 error, which stops the run in the same way.

## Short-term memory

This is `messages` within one thread. Before each model call, `shorten()` in `memory.py` estimates its size with `count_tokens_approximately`. Above 3,000 tokens it:

1. Keeps the last two turns. A turn is one AI message plus its tool results, so no call loses its result.
2. Sends the older messages and the current summary to the summarizer.
3. Stores the new `summary` and deletes the older messages with `RemoveMessage`.

If the summarizer fails or returns nothing, the full history stays and the ticket continues. A normal ticket never reaches the threshold. **[tested]**

The threshold is low because Groq's rate limit page lists 8,000 tokens per minute for these models. With the longest ticket allowed, one request is about 5,300 tokens. A ticket makes several requests, so a full ticket on Groq alone can still reach the limit within a minute; the run then stops with its state saved. Your account's limits are at https://console.groq.com/settings/limits.

A wrong number in a summary cannot change a refund, because `review` recalculates the amount from the database.

## Long-term memory

`SqliteStore` from `langgraph.store.sqlite`, saved in `memory.db`. Call `store.setup()` once at startup.

- One item per ticket: namespace `("tickets",)`, key = `thread_id`. Saving a ticket twice is harmless, and two tickets for one customer cannot overwrite each other.
- Value: `customer_email`, `date`, `order_id`, `refund_cents`. `load_history()` filters on `customer_email`. The email is not in the namespace because namespace labels cannot contain a period. **[tested]**
- `finish` writes it from state and the database. No model text is stored, so a ticket cannot plant instructions for later.
- `prepare` turns the five latest tickets into `customer_history`. A ticket appears there only after it has finished.

History is background for tone and for spotting patterns. Eligibility comes from the orders database.

## Checkpoints

`SqliteSaver` in `checkpoints.db`, keyed by `thread_id`. `new` creates a UUID and prints it. A separate process can resume a paused thread. **[tested]**

`resume` looks at the saved state:

- Waiting at an interrupt: show the review screen, then `decide(graph, config, decision)`.
- Stopped by an error: `invoke(None, config)`.
- Finished or unknown thread: say so and exit.
