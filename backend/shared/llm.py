"""Model access through Semantic Kernel.

Two chat services are registered on one kernel:
- "router": gpt-6.1-terra, the AG-00 orchestrator: intent and skill planning, re-planning and the
  final answer (COMPOSER_SERVICE), plus the tool-calling web and MCP agents (TOOL_SERVICE)
- "main":   gpt-6.1-sol, the AG-01 knowledge agent on the Responses API (KNOWLEDGE_AGENT_SERVICE)
  and the SQL writer

JSON answers use json_object mode and are validated with pydantic, so the code does not
depend on strict structured-output support of a particular model version.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Protocol, TypeVar

from pydantic import BaseModel, ValidationError
from semantic_kernel import Kernel
from semantic_kernel.connectors.ai.open_ai import (
    AzureChatCompletion,
    AzureChatPromptExecutionSettings,
    AzureTextEmbedding,
)
from semantic_kernel.contents import ChatHistory
from semantic_kernel.exceptions import ServiceResponseException

from backend.shared.settings import Settings

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"


class LlmError(Exception):
    pass


class LlmClient(Protocol):
    async def complete_json(
        self,
        service: str,
        system: str,
        messages: list[dict[str, str]],
        model: type[T],
        *,
        reasoning_effort: str | None = None,
        max_tokens: int | None = None,
    ) -> T: ...

    async def embed(self, text: str) -> list[float]: ...


def _extract_json(text: str) -> str:
    text = text.strip()
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fenced:
        return fenced.group(1)
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if start != -1 and end > start else text


def parse_model(text: str, model: type[T]) -> T:
    try:
        return model.model_validate_json(_extract_json(text))
    except (ValidationError, json.JSONDecodeError) as exc:
        raise LlmError(f"Model output is not valid {model.__name__}: {exc}") from exc


def schema_instruction(model: type[BaseModel]) -> str:
    schema = json.dumps(model.model_json_schema(), ensure_ascii=False)
    return f"ตอบเป็น JSON object เดียวตาม JSON Schema นี้ ห้ามมีข้อความอื่น:\n{schema}"


class SemanticKernelLlm:
    def __init__(self, settings: Settings, ad_token_provider):
        self.settings = settings
        self.kernel = Kernel()
        # Semantic Kernel otherwise reads ./.env by itself; a stray AZURE_OPENAI_API_KEY there would be
        # sent together with the Entra token provider. Only Settings decides the configuration.
        common = dict(
            endpoint=settings.azure_openai_endpoint,
            api_version=settings.azure_openai_api_version,
            env_file_path=os.devnull,
        )
        if settings.azure_openai_api_key:
            common["api_key"] = settings.azure_openai_api_key.get_secret_value()
        else:
            common["ad_token_provider"] = ad_token_provider
        self.kernel.add_service(
            AzureChatCompletion(service_id="main", deployment_name=settings.main_deployment, **common)
        )
        self.kernel.add_service(
            AzureChatCompletion(service_id="router", deployment_name=settings.deployment("router"), **common)
        )
        self._embedding = (
            AzureTextEmbedding(service_id="embedding", deployment_name=settings.embedding_deployment, **common)
            if settings.embedding_deployment
            else None
        )

    def chat_service(self, service: str) -> AzureChatCompletion:
        return self.kernel.get_service(service)

    def responses(self, service: str):
        """Responses API of a service's deployment (function tools of gpt-6.1-sol work only there).

        Reuses the client Semantic Kernel built, so the endpoint, API version and Entra token are the
        same. The openai SDK sends /responses to {endpoint}/openai/responses even though that client
        was made for one deployment; the deployment goes in model= of each call. No SDK retries: the
        caller falls back to plain search at once, instead of waiting out a Retry-After of up to 120 s."""
        return self.chat_service(service).client.with_options(max_retries=0).responses

    def execution_settings(
        self,
        service: str,
        *,
        json_mode: bool = False,
        tools: bool = False,
        reasoning_effort: str | None = None,
        max_tokens: int | None = None,
        **kwargs,
    ) -> AzureChatPromptExecutionSettings:
        values = dict(service_id=service, max_completion_tokens=max_tokens or self.settings.main_max_tokens, **kwargs)
        if json_mode:
            values["response_format"] = {"type": "json_object"}
        effort = reasoning_effort or None  # an empty setting such as COMPOSER_REASONING_EFFORT= means "not set"
        if effort is None and service == "main":
            effort = self.settings.main_reasoning_effort
        if tools:
            # gpt-6.1 accepts function tools on chat completions only with reasoning effort "none"
            effort = self.settings.tool_reasoning_effort
        if effort in ("low", "medium", "high"):
            values["reasoning_effort"] = effort
        elif effort:  # values Semantic Kernel does not validate yet, such as "none" or "minimal"
            values["extra_body"] = {"reasoning_effort": effort}
        return AzureChatPromptExecutionSettings(**values)

    async def complete_json(self, service, system, messages, model, *, reasoning_effort=None, max_tokens=None):
        history = ChatHistory(system_message=f"{system}\n\n{schema_instruction(model)}")
        for m in messages:
            if m["role"] == "assistant":
                history.add_assistant_message(m["content"])
            else:
                history.add_user_message(m["content"])
        settings = self.execution_settings(service, json_mode=True, reasoning_effort=reasoning_effort, max_tokens=max_tokens)
        try:
            result = await self.chat_service(service).get_chat_message_content(history, settings)
        except ServiceResponseException as exc:
            # API errors (429 after the retries, 5xx, timeouts, content filter) get the same fallbacks as an
            # invalid answer: the router uses its fallback skill and the composer gives the L3 text
            cause = exc.__cause__ or exc
            raise LlmError(f"{service} call failed: {type(cause).__name__}: {str(cause)[:200]}") from exc
        if result is None or not result.content:
            raise LlmError("Empty model response")
        return parse_model(result.content, model)

    async def embed(self, text):
        if self._embedding is None:
            raise LlmError("EMBEDDING_DEPLOYMENT is not configured")
        vectors = await self._embedding.generate_embeddings([text])
        return [float(x) for x in vectors[0]]
