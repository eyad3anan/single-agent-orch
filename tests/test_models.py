"""Routing and fallbacks, using the real provider libraries against a fake server on this machine."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fakes import act, call
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from support_agent import models
from support_agent.models import CAUTIOUS, Triage, load_models, triage

HI = [HumanMessage("Hi")]
PRIMARY = {"triage": "groq", "summarizer": "groq", "refund": "groq", "question": "gemini"}
OTHER = {"groq": "gemini", "gemini": "groq"}


class Providers:
    """`behavior[provider]` is "ok", "slow" or an HTTP status. `calls` records (provider, model)."""

    def __init__(self):
        self.behavior, self.calls, self.bodies = {"groq": "ok", "gemini": "ok"}, [], []
        self.error, self.answer = "nope", '{"route": "question", "suspicious": false}'
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                provider = "groq" if "chat/completions" in self.path else "gemini"
                model = body["model"] if provider == "groq" else self.path.split("models/")[1].split(":")[0]
                fake.calls.append((provider, model))
                fake.bodies.append(body)
                behavior = fake.behavior[provider]
                if behavior == "slow":
                    time.sleep(1.5)
                status = behavior if isinstance(behavior, int) else 200
                reply = fake.reply(provider) if status == 200 else {"error": {"message": fake.error, "code": status}}
                data = json.dumps(reply).encode()
                try:
                    self.send_response(status)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(data)))
                    if status == 429:
                        self.send_header("retry-after", "30")
                    self.end_headers()
                    self.wfile.write(data)
                except ConnectionError:
                    pass  # the client gave up waiting

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def reply(self, provider):
        if provider == "groq":
            return {"id": "1", "object": "chat.completion", "created": 1, "model": "m", "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": self.answer}}]}
        return {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": self.answer}]}}]}


@pytest.fixture
def providers(monkeypatch):
    fake = Providers()
    monkeypatch.setenv("GOOGLE_API_KEY", "test")
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GROQ_API_BASE", fake.url)
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", fake.url)
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.mark.parametrize("role, model", [
    ("triage", "openai/gpt-oss-20b"),
    ("summarizer", "openai/gpt-oss-20b"),
    ("refund", "openai/gpt-oss-120b"),
    ("question", "gemini-3.5-flash-lite"),
])
def test_each_role_uses_its_own_model_once(providers, role, model):
    load_models()[role].invoke(HI)
    assert providers.calls == [(PRIMARY[role], model)]


@pytest.mark.parametrize("role, backup", [
    ("triage", "gemini-3.5-flash-lite"),
    ("summarizer", "gemini-3.5-flash-lite"),
    ("refund", "gemini-3.5-flash-lite"),
    ("question", "openai/gpt-oss-20b"),
])
@pytest.mark.parametrize("status", [429, 500, 503])
def test_backup_takes_over_at_once(providers, role, backup, status):
    primary = PRIMARY[role]
    providers.behavior[primary] = status
    started = time.monotonic()
    load_models()[role].invoke(HI)
    assert [p for p, _ in providers.calls] == [primary, OTHER[primary]]
    assert providers.calls[-1][1] == backup
    assert time.monotonic() - started < 5  # does not wait for the 30 second retry-after


@pytest.mark.parametrize("role", ["triage", "refund", "question"])
def test_timeout_triggers_the_backup(providers, monkeypatch, role):
    monkeypatch.setattr(models, "TIMEOUT", 0.4)
    providers.behavior[PRIMARY[role]] = "slow"
    load_models()[role].invoke(HI)
    assert providers.calls[-1][0] == OTHER[PRIMARY[role]]


@pytest.mark.parametrize("role, variable", [("triage", "GROQ_API_BASE"), ("question", "GOOGLE_GEMINI_BASE_URL")])
def test_unreachable_provider_triggers_the_backup(providers, monkeypatch, role, variable):
    monkeypatch.setenv(variable, "http://127.0.0.1:1")
    load_models()[role].invoke(HI)
    assert [p for p, _ in providers.calls] == [OTHER[PRIMARY[role]]]


@pytest.mark.parametrize("role", ["triage", "refund", "question"])
@pytest.mark.parametrize("status", [400, 401, 403])
def test_bad_key_or_request_is_not_hidden(providers, role, status):
    providers.behavior[PRIMARY[role]] = status
    with pytest.raises(Exception):
        load_models()[role].invoke(HI)
    assert [p for p, _ in providers.calls] == [PRIMARY[role]]


def test_tools_are_bound_on_both_providers(providers):
    model = load_models()["refund"]
    model.invoke(HI)
    providers.behavior["groq"] = 500
    model.invoke(HI)
    for body in (providers.bodies[0], providers.bodies[-1]):
        assert "issue_refund" in json.dumps(body["tools"])


def test_gemini_takes_over_when_groq_writes_a_broken_tool_call(providers):
    providers.behavior["groq"], providers.error = 400, "Failed to call a function. code: tool_use_failed"
    load_models()["refund"].invoke(HI)
    assert [p for p, _ in providers.calls] == ["groq", "gemini"]


@pytest.mark.parametrize("role", ["refund", "question"])
def test_gemini_can_continue_a_ticket_groq_started(providers, role):
    providers.behavior["groq"] = 429
    started = act(call("lookup_order", order_id="1001"))
    started.response_metadata = {"model_provider": "groq"}
    load_models()[role].invoke([*HI, started, ToolMessage("found", tool_call_id=started.tool_calls[0]["id"])])
    [part] = [p for c in providers.bodies[-1]["contents"] for p in c["parts"] if "functionCall" in p]
    assert part["thoughtSignature"] == "skip_thought_signature_validator"  # Gemini refuses unsigned calls


def test_switching_providers_prints_nothing_on_the_review_screen(providers, caplog):
    started = AIMessage([{"type": "reasoning", "reasoning": "Hm"}], tool_calls=[call("lookup_order", order_id="1001")])
    started.response_metadata = {"model_provider": "groq"}
    load_models()["question"].invoke([*HI, started, ToolMessage("found", tool_call_id=started.tool_calls[0]["id"])])
    assert not caplog.records


def test_geminis_own_signature_is_kept(providers):
    started = act(call("lookup_order", order_id="1001"))
    call_id = started.tool_calls[0]["id"]
    started.additional_kwargs = {"__gemini_function_call_thought_signatures__": {call_id: "cmVhbA=="}}
    load_models()["question"].invoke([*HI, started, ToolMessage("found", tool_call_id=call_id)])
    [part] = [p for c in providers.bodies[-1]["contents"] for p in c["parts"] if "functionCall" in p]
    assert part["thoughtSignature"] == "cmVhbA=="


def test_triage_reads_the_answer(providers):
    providers.answer = '{"route": "question", "suspicious": true}'
    assert triage(load_models()["triage"], HI) == Triage(route="question", suspicious=True)


@pytest.mark.parametrize("answer", ["not json", "{}", '{"route": "party", "suspicious": false}', ""])
def test_unusable_triage_answer_is_cautious(providers, answer):
    providers.answer = answer
    assert triage(load_models()["triage"], HI) == CAUTIOUS == Triage(route="refund", suspicious=True)


def test_triage_is_cautious_when_both_providers_are_down(providers):
    providers.behavior.update(groq=429, gemini=503)
    assert triage(load_models()["triage"], HI) == CAUTIOUS


def test_triage_is_cautious_when_groq_rejects_its_own_json(providers):
    providers.behavior["groq"], providers.error = 400, "json_validate_failed"
    assert triage(load_models()["triage"], HI) == CAUTIOUS


def test_triage_does_not_hide_a_bad_key(providers):
    providers.behavior["groq"] = 401
    with pytest.raises(Exception):
        triage(load_models()["triage"], HI)
