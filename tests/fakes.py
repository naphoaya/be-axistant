import asyncio
import json

from openai.types.responses import (
    Response,
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
    ResponseReasoningItem,
    ResponseUsage,
)
from openai.types.responses.response_usage import OutputTokensDetails

from backend.shared.llm import LlmError


class FakeLlm:
    """Returns queued responses per service; each item is a pydantic model instance or an exception."""

    def __init__(self, responses: dict[str, list] | None = None, vector: list[float] | None = None):
        self.responses = {k: list(v) for k, v in (responses or {}).items()}
        self.calls: list[tuple[str, str, list[dict], str]] = []
        self.options: list[dict] = []  # reasoning_effort and max_tokens of each call
        self.vector = vector or [0.1, 0.2, 0.3]

    async def complete_json(self, service, system, messages, model, **options):
        self.calls.append((service, system, messages, model.__name__))
        self.options.append(options)
        queue = self.responses.get(model.__name__) or self.responses.get(service) or []
        if not queue:
            raise LlmError(f"No fake response for {model.__name__}")
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def embed(self, text):
        return self.vector


# Responses API ------------------------------------------------------------------------------------


def reasoning(n: int = 0) -> ResponseReasoningItem:
    return ResponseReasoningItem(type="reasoning", id=f"rs_{n}", summary=[], encrypted_content=f"ENCRYPTED-{n}")


def search_call(query: str, call_id: str = "call_1", name: str = "search_documents", **extra) -> ResponseFunctionToolCall:
    arguments = json.dumps({"query": query, **extra}, ensure_ascii=False)
    return ResponseFunctionToolCall(
        type="function_call", id=f"fc_{call_id}", call_id=call_id, name=name, arguments=arguments, status="completed"
    )


def final(selected: list[str], coverage: str = "complete", notes: str = "", missing: str = "") -> ResponseOutputMessage:
    text = json.dumps({"selected": selected, "coverage": coverage, "notes": notes, "missing": missing}, ensure_ascii=False)
    return text_message(text)


def text_message(text: str) -> ResponseOutputMessage:
    return ResponseOutputMessage(
        type="message",
        id="msg_1",
        role="assistant",
        status="completed",
        content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
    )


def response(*output, status: str = "completed", n: int = 0) -> Response:
    usage = ResponseUsage.model_construct(
        input_tokens=100, output_tokens=20, total_tokens=120,
        output_tokens_details=OutputTokensDetails.model_construct(reasoning_tokens=5),
    )
    return Response.model_construct(id=f"resp_{n}", status=status, output=list(output), usage=usage)


class FakeResponses:
    """Scripted Responses API: each create() returns the next step (a Response, an exception, or a
    coroutine function for slow steps) and records its keyword arguments."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self.steps:
            raise AssertionError("No scripted Responses step left")
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        if callable(step):
            return await step()
        return step


def slow(seconds: float, result):
    async def step():
        await asyncio.sleep(seconds)
        return result

    return step
