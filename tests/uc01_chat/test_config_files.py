"""Checks that the AI Search index definition, settings and PIS/model fallbacks fit together."""

import json

import pytest

from azure.search.documents.indexes.models import LexicalAnalyzerName, SearchIndex

from backend.shared.llm import SemanticKernelLlm
from backend.shared.auth.pis import PisClient
from backend.shared.settings import Settings
from tests.conftest import ROOT

INDEX_PATH = ROOT / "infra" / "search" / "idx-uc01.json"


def load_index() -> dict:
    return json.loads(INDEX_PATH.read_text(encoding="utf-8"))


def test_index_definition_deserializes():
    index = SearchIndex(load_index())
    fields = {f.name: f for f in index.fields}
    assert fields["vector"].vector_search_profile_name == index.vector_search.profiles[0].name
    assert index.vector_search.profiles[0].algorithm_configuration_name == index.vector_search.algorithms[0].name
    assert fields["vector"].vector_search_dimensions == 3072  # text-embedding-3-large
    assert fields["content"].analyzer_name == LexicalAnalyzerName.TH_MICROSOFT
    assert index.semantic_search.default_configuration_name == "default"


def test_index_has_every_field_the_backend_uses():
    s = Settings(_env_file=None)
    fields = {f["name"]: f for f in load_index()["fields"]}
    assert fields[s.search_field_id]["key"] is True
    for name in [s.search_field_content, s.search_field_title, s.search_field_url, s.search_field_page,
                 s.search_field_sheet, s.search_field_cell, s.search_vector_field]:
        assert name in fields, name
    for name in [s.search_field_filepath, s.search_field_knowledge_group, s.search_field_share_uc,
                 s.search_field_share_with, s.search_field_status]:
        assert fields[name]["filterable"] is True, name
    assert fields[s.search_field_share_with]["type"].startswith("Collection") == s.search_field_share_with_is_collection
    assert fields[s.search_field_knowledge_group]["type"].startswith("Collection") == s.search_field_knowledge_group_is_collection
    semantic = [c["name"] for c in load_index()["semantic"]["configurations"]]
    assert s.search_semantic_config in semantic


async def test_without_pis_dev_uses_dev_department_but_production_does_not():
    dev = Settings(_env_file=None, auth_mode="entra", dev_department_code="20101234")
    prod = Settings(_env_file=None, auth_mode="entra", dev_department_code="20101234", app_env="prod")
    assert await PisClient(dev).department_code("a@example.com") == "20101234"
    assert await PisClient(prod).department_code("a@example.com") is None


def test_openai_uses_api_key_only_when_set():
    base = dict(_env_file=None, azure_openai_endpoint="https://example.openai.azure.com/", main_deployment="m")
    with_key = SemanticKernelLlm(Settings(**base, azure_openai_api_key="test-key"), ad_token_provider=None)
    assert with_key.chat_service("main").client.api_key == "test-key"

    async def token_provider():
        return "token"

    with_entra = SemanticKernelLlm(Settings(**base), ad_token_provider=token_provider)
    assert with_entra.chat_service("main").client.api_key != "test-key"


@pytest.mark.parametrize(
    "tool_effort,main_effort,tools,expected_field,expected_extra",
    [
        ("none", "high", True, None, {"reasoning_effort": "none"}),  # tools: gpt-6.1 needs "none"
        ("none", "high", False, "high", None),  # answers keep MAIN_REASONING_EFFORT
        ("", "", True, None, None),  # models without reasoning: nothing is sent
        ("low", None, True, "low", None),
    ],
)
def test_reasoning_effort_for_tool_agents(tool_effort, main_effort, tools, expected_field, expected_extra):
    settings = Settings(
        _env_file=None,
        azure_openai_endpoint="https://example.openai.azure.com/",
        main_deployment="m",
        main_reasoning_effort=main_effort or None,
        tool_reasoning_effort=tool_effort or None,
        azure_openai_api_key="test-key",
    )
    values = SemanticKernelLlm(settings, ad_token_provider=None).execution_settings("main", tools=tools)
    assert values.reasoning_effort == expected_field
    assert values.extra_body == expected_extra


@pytest.mark.parametrize(
    "service,effort,max_tokens,expected_effort,expected_tokens",
    [
        ("router", "low", 4000, "low", 4000),  # the composer's own settings
        ("main", "", None, "high", 2000),  # COMPOSER_REASONING_EFFORT= on sol falls back to MAIN_REASONING_EFFORT
        ("router", "", None, None, 2000),  # empty on terra sends nothing
    ],
)
def test_reasoning_effort_and_token_limit_per_call(service, effort, max_tokens, expected_effort, expected_tokens):
    settings = Settings(
        _env_file=None, azure_openai_endpoint="https://example.openai.azure.com/", main_deployment="m",
        main_reasoning_effort="high", main_max_tokens=2000, azure_openai_api_key="test-key",
    )
    values = SemanticKernelLlm(settings, ad_token_provider=None).execution_settings(
        service, json_mode=True, reasoning_effort=effort, max_tokens=max_tokens
    )
    assert values.reasoning_effort == expected_effort and values.extra_body is None
    assert values.max_completion_tokens == expected_tokens


def test_model_roles_default_to_terra_for_ag00_and_sol_for_ag01():
    s = Settings(_env_file=None, main_deployment="sol", router_deployment="terra")
    assert s.composer_service == "router" and s.deployment(s.composer_service) == "terra"
    assert s.knowledge_agent_enabled and s.deployment(s.knowledge_agent_service) == "sol"
    assert s.tool_service == "router"
    assert s.knowledge_agent_timeout_seconds + 5 <= s.skill_timeout_seconds
    assert Settings(_env_file=None, main_deployment="sol").deployment("router") == "sol"


def test_responses_api_reuses_the_kernel_client():
    settings = Settings(
        _env_file=None, azure_openai_endpoint="https://example.openai.azure.com/", main_deployment="sol",
        azure_openai_api_key="test-key",
    )
    responses = SemanticKernelLlm(settings, ad_token_provider=None).responses("main")
    client = responses._client
    # the client was made for one deployment, but /responses is not under /deployments/
    assert str(client._prepare_url("/responses")) == "https://example.openai.azure.com/openai/responses"
    assert client.max_retries == 0 and client.api_key == "test-key"  # the seed is the retry


async def test_complete_json_passes_the_call_options_and_turns_api_errors_into_llm_errors():
    from semantic_kernel.contents import ChatMessageContent
    from semantic_kernel.exceptions import ServiceResponseException

    from backend.shared.llm import LlmError
    from backend.shared.models import ComposerOutput

    settings = Settings(
        _env_file=None, azure_openai_endpoint="https://example.openai.azure.com/", main_deployment="sol",
        router_deployment="terra", azure_openai_api_key="test-key",
    )
    llm = SemanticKernelLlm(settings, ad_token_provider=None)
    seen = []

    async def answer(history, execution_settings):
        seen.append(execution_settings)
        return ChatMessageContent(role="assistant", content='{"answer": "ok", "sufficient": true}')

    service = llm.chat_service("router")
    object.__setattr__(service, "get_chat_message_content", answer)
    out = await llm.complete_json("router", "s", [{"role": "user", "content": "q"}], ComposerOutput,
                                  reasoning_effort="low", max_tokens=4000)
    assert out.answer == "ok"
    assert seen[0].reasoning_effort == "low" and seen[0].max_completion_tokens == 4000
    assert seen[0].response_format == {"type": "json_object"}

    async def throttled(history, execution_settings):
        raise ServiceResponseException("service failed", RuntimeError("429 Too Many Requests"))

    object.__setattr__(service, "get_chat_message_content", throttled)
    with pytest.raises(LlmError):
        await llm.complete_json("router", "s", [{"role": "user", "content": "q"}], ComposerOutput)


@pytest.mark.parametrize("enabled", [True, False])
async def test_services_wire_the_knowledge_agent_and_the_composer(enabled):
    from backend.uc01_chat.knowledge import KnowledgeSkill
    from backend.uc01_chat.knowledge_agent import KnowledgeAgentSkill
    from backend.uc01_chat.services import build_services
    from tests.conftest import DEV_ACL_PATH

    settings = Settings(
        _env_file=None, azure_openai_endpoint="https://example.openai.azure.com/", azure_openai_api_key="test-key",
        main_deployment="sol", router_deployment="terra", search_endpoint="https://example.search.windows.net",
        search_index_documents="idx", acl_static_config_path=str(DEV_ACL_PATH), knowledge_agent_enabled=enabled,
        composer_reasoning_effort="medium",
    )
    services = await build_services(settings)
    try:
        agent = services.orchestrator.agents["knowledge"]
        if enabled:
            assert isinstance(agent, KnowledgeAgentSkill) and agent.deployment == "sol"
        else:
            assert type(agent) is KnowledgeSkill
        assert services.orchestrator.composer.service == "router"
        assert services.orchestrator.composer.max_tokens == settings.composer_max_tokens
        assert services.orchestrator.composer.reasoning_effort == "medium"
    finally:
        await services.close()
