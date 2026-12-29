"""Which model does which job, and which one takes over when it fails."""

import logging
from typing import Literal

import groq
import httpx2
from langchain_core.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelError,
    ModelRateLimitError,
    ModelTimeoutError,
    OutputParserException,
)
from langchain_core.runnables import RunnableLambda
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq
from pydantic import BaseModel, ValidationError

from support_agent.tools import TOOLS

TIMEOUT = 15  # seconds; an overloaded provider can use all of it on every turn before the backup starts

# Expected whenever Gemini continues a ticket Groq worked on, and it would print over the review screen.
logging.getLogger("langchain_google_genai.chat_models").addFilter(
    lambda record: not record.getMessage().startswith("Dropping reasoning block")
)

# Errors that switch to the backup. A bad key or bad request is left out so that it fails loudly.
# LangChain does not convert every provider error, so the libraries' own errors are listed too.
PROVIDER_DOWN = (
    ModelRateLimitError,
    ModelTimeoutError,
    ModelConnectionError,
    ModelAPIError,
    groq.RateLimitError,
    groq.APIConnectionError,
    groq.InternalServerError,
    httpx2.TransportError,  # Gemini timeouts and failed connections
)

# Every way a model call can fail, including a bad key.
MODEL_ERRORS = (ModelError, groq.APIError, httpx2.TransportError)


class Triage(BaseModel):
    route: Literal["refund", "question"]
    suspicious: bool


CAUTIOUS = Triage(route="refund", suspicious=True)


# One attempt each, so the backup starts at once. Gemini counts attempts and Groq counts retries.
def _gemini(model: str):
    return ChatGoogleGenerativeAI(model=model, max_retries=1, timeout=TIMEOUT)


def _groq(model: str):
    return ChatGroq(model=model, max_retries=0, timeout=TIMEOUT)


def _groq_agent(model: str):
    """Groq answers a tool call the model wrote badly with a 400. That is worth a backup; other 400s are our bugs."""
    bound = _groq(model).bind_tools(TOOLS)

    def invoke(messages):
        try:
            return bound.invoke(messages)
        except groq.BadRequestError as e:
            if "tool_use_failed" not in str(e):
                raise
            raise ModelAPIError(str(e)) from e

    return RunnableLambda(invoke)


def _with_backup(primary, backup):
    return primary.with_fallbacks([backup], exceptions_to_handle=PROVIDER_DOWN)


def load_models() -> dict:
    """Models by role. The triage result's `route` is the role that handles the ticket."""

    def sorter(model):
        return model.with_structured_output(Triage, method="json_schema")

    return {
        "summarizer": _with_backup(_groq("openai/gpt-oss-20b"), _gemini("gemini-3.5-flash-lite")),
        "triage": _with_backup(sorter(_groq("openai/gpt-oss-20b")), sorter(_gemini("gemini-3.5-flash-lite"))),
        "refund": _with_backup(
            _groq_agent("openai/gpt-oss-120b"), _gemini("gemini-3.5-flash-lite").bind_tools(TOOLS)
        ),
        "question": _with_backup(
            _gemini("gemini-3.5-flash-lite").bind_tools(TOOLS), _groq_agent("openai/gpt-oss-20b")
        ),
    }


def triage(model, messages) -> Triage:
    """Sort a ticket. If no usable answer comes back, pick the stronger model and warn the reviewer."""
    try:
        result = model.invoke(messages)
    except (*PROVIDER_DOWN, OutputParserException, ValidationError):
        return CAUTIOUS
    except groq.BadRequestError as e:
        if "json_validate_failed" not in str(e):  # Groq's code for a model that produced bad JSON
            raise
        return CAUTIOUS
    return result if isinstance(result, Triage) else CAUTIOUS
