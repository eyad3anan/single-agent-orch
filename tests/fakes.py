from itertools import count

from langchain_core.messages import AIMessage, ToolMessage

from support_agent.models import Triage

_ids = count(1)


def call(name, **args):
    return {"name": name, "args": args, "id": f"call-{next(_ids)}", "type": "tool_call"}


def act(*calls, thought="Thinking."):
    return AIMessage(thought, tool_calls=list(calls))


class ScriptedModel:
    """Plays back replies in order; a single reply given as `forever` repeats without end."""

    def __init__(self, *replies, forever=None):
        self.replies, self.forever, self.seen = list(replies), forever, []

    def invoke(self, messages, config=None):
        _check_history(messages)
        self.seen.append(messages)
        assert len(self.seen) <= 50, "the loop is not being stopped"
        return self.forever() if self.forever else self.replies.pop(0)


class FakeTriage:
    def __init__(self, route="refund", suspicious=False):
        self.result, self.seen = Triage(route=route, suspicious=suspicious), []

    def invoke(self, messages, config=None):
        self.seen.append(messages)
        return self.result


class FakeSummarizer:
    """Plays back summaries in order; an exception is raised instead of returned."""

    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def invoke(self, messages, config=None):
        self.seen.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return AIMessage(reply)


def as_models(model, triage=None, summarizer=None):
    """The same scripted model for both routes."""
    return {
        "triage": triage or FakeTriage(),
        "refund": model,
        "question": model,
        "summarizer": summarizer or FakeSummarizer(),
    }


def _check_history(messages):
    """Real providers reject a history where a tool call has no result right after it."""
    waiting = set()
    for m in messages:
        if isinstance(m, ToolMessage):
            assert m.tool_call_id in waiting, f"result without a call: {m}"
            waiting.remove(m.tool_call_id)
        else:
            assert not waiting, f"calls without a result: {waiting}"
            if isinstance(m, AIMessage):
                waiting = {c["id"] for c in [*m.tool_calls, *m.invalid_tool_calls]}
    assert not waiting, f"calls without a result: {waiting}"
