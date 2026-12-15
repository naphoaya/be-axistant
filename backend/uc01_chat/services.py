"""Builds the UC01 agents once at start-up from Settings."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from backend.shared.mcp_runner import McpAgentRunner
from backend.shared.services import Services, build_shared
from backend.shared.settings import Settings
from backend.uc01_chat.analytical import AnalyticalSkill, AzureSqlExecutor
from backend.uc01_chat.composer import Composer
from backend.uc01_chat.external import ExternalSkill
from backend.uc01_chat.knowledge import KnowledgeSkill
from backend.uc01_chat.knowledge_agent import KnowledgeAgentSkill
from backend.uc01_chat.orchestrator import Orchestrator, Skill
from backend.uc01_chat.router import Router
from backend.uc01_chat.skills import SkillRegistry
from backend.uc01_chat.tables import BlobTables, LocalTables, TablesExecutor
from backend.uc01_chat.web_search import WebSearchRunner
from backend.uc01_chat.websites import PageFetcher, WebsiteAgentRunner, load_websites

logger = logging.getLogger(__name__)


def tables_executor(settings: Settings, container_client) -> TablesExecutor | None:
    """DuckDB over the tables of a local folder, or of the processed store."""
    if settings.tables_local_dir:
        source = LocalTables(settings.tables_local_dir)
        where = settings.tables_local_dir
    elif container_client is not None:
        cache = settings.tables_cache_dir or str(Path(tempfile.gettempdir()) / "axistant-tables")
        source = BlobTables(container_client, cache, settings.tables_refresh_seconds)
        where = f"container {settings.content_container}"
    else:
        return None
    logger.info("Analytical tables from %s", where)
    return TablesExecutor(
        source,
        max_rows=settings.sql_max_rows,
        timeout_seconds=settings.sql_timeout_seconds,
        schema_doc_path=settings.tables_schema_doc_path,
        memory_limit=settings.tables_memory_limit,
    )


async def build_services(settings: Settings) -> Services:
    shared = await build_shared(settings)
    llm = shared.llm
    registry = SkillRegistry.from_file(settings.skills_config_path)
    runner = McpAgentRunner(llm, shared.credential)

    agents: dict[str, Skill] = {}
    if shared.search_client is not None:
        retriever = KnowledgeSkill(settings, shared.search_client, llm)
        if settings.knowledge_agent_enabled:
            service = settings.knowledge_agent_service
            agents["knowledge"] = KnowledgeAgentSkill(
                settings, retriever, llm.responses(service), settings.deployment(service)
            )
            logger.info("Knowledge agent (AG-01) on %s", settings.deployment(service))
        else:
            agents["knowledge"] = retriever

    internal_mcp = [s for s in settings.mcp_servers if s.kind == "internal" and s.allowed_tools]
    if settings.analytical_backend == "sql" and settings.sql_enabled:
        agents["analytical"] = AnalyticalSkill(settings, llm, executor=AzureSqlExecutor(settings))
    elif settings.analytical_backend == "tables":
        executor = tables_executor(settings, shared.content.container_client if shared.content else None)
        if executor is not None:
            agents["analytical"] = AnalyticalSkill(settings, llm, executor=executor, backend="tables")
        else:
            logger.warning("ANALYTICAL_BACKEND=tables needs TABLES_LOCAL_DIR or the processed store (CONTENT_*)")
    elif settings.analytical_backend == "mcp" and internal_mcp:
        agents["analytical"] = AnalyticalSkill(settings, llm, mcp_runner=runner, backend="mcp")

    websites = load_websites(settings.external_websites_path) if settings.external_websites_path else []
    web_runner = None
    if websites:
        fetcher = PageFetcher(
            timeout=settings.external_fetch_timeout_seconds, max_chars=settings.external_page_max_chars
        )
        web_runner = WebsiteAgentRunner(llm, fetcher, settings.external_max_fetches)
        logger.info("External websites whitelisted: %d", len(websites))
    web_search = None
    if web_runner and settings.external_web_search:
        service = settings.tool_service
        web_search = WebSearchRunner(llm.responses(service), settings.deployment(service))
        logger.info("Web Search for refused websites on %s", settings.deployment(service))
    if web_runner or any(s.kind == "external" and s.allowed_tools for s in settings.mcp_servers):
        agents["external"] = ExternalSkill(settings, runner, web_runner, websites, web_search)

    logger.info("Agents available: %s", ", ".join(sorted(agents)) or "none")
    orchestrator = Orchestrator(
        registry=registry,
        router=Router(llm, registry, settings.max_skills),
        composer=Composer(
            llm,
            settings.answer_evidence_max_chars,
            service=settings.composer_service,
            reasoning_effort=settings.composer_reasoning_effort,
            max_tokens=settings.composer_max_tokens,
        ),
        agents=agents,
        max_replans=settings.max_replans,
        skill_timeout_seconds=settings.skill_timeout_seconds,
        fallback_contact=settings.fallback_contact,
    )
    return shared.services(orchestrator)
