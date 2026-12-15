"""External skill: news and market data from whitelisted websites and whitelisted external MCP servers.
No user identity or internal data is sent to these sources.

Whitelisted sites that refuse our requests (see websites.py) are searched again with Foundry Web Search
(web_search.py), in the time the skill has left."""

from __future__ import annotations

import asyncio
import logging
import time

from backend.shared.settings import Settings
from backend.shared.mcp_runner import Finding, McpAgentRunner
from backend.shared.models import Evidence, SkillCall, SkillDefinition, SkillResult, UserContext
from backend.uc01_chat.web_search import WebSearchRunner
from backend.uc01_chat.websites import Website, WebsiteAgentRunner, same_site, websites_for

logger = logging.getLogger(__name__)

EXTERNAL_INSTRUCTIONS = """ค้นข้อมูลจากแหล่งภายนอกด้วย tool ที่มีให้เท่านั้น
สรุปข้อเท็จจริงที่ tool คืนมา พร้อมแหล่งที่มาและวันที่ของข้อมูล ห้ามเพิ่มข้อมูลจากความรู้ของตัวเอง
ห้ามส่งข้อมูลภายในองค์กรหรือข้อมูลส่วนบุคคลไปกับคำค้น"""
WEB_SEARCH_MIN_SECONDS = 15.0  # a search takes 10 to 30 s; with less time left it would only be cut off
SKILL_RESERVE_SECONDS = 3.0  # ends before the orchestrator's SKILL_TIMEOUT_SECONDS, so the site findings survive


class ExternalSkill:
    def __init__(
        self,
        settings: Settings,
        runner: McpAgentRunner,
        web_runner: WebsiteAgentRunner | None = None,
        websites: list[Website] | None = None,
        web_search: WebSearchRunner | None = None,
    ):
        self.settings = settings
        self.runner = runner
        self.web_runner = web_runner
        self.websites = websites or []
        self.web_search = web_search

    @property
    def servers(self):
        return [s for s in self.settings.mcp_servers if s.kind == "external" and s.allowed_tools]

    async def run(self, call: SkillCall, skill: SkillDefinition, user: UserContext) -> SkillResult:
        started = time.monotonic()
        sites = websites_for(user, self.websites) if self.web_runner else []
        if not sites and not self.servers:
            return SkillResult(skill_id=skill.id, error="No external website or MCP server is whitelisted for this user")
        findings: list[Finding] = []
        if sites:
            web = await self.web_runner.run(sites, call.query)
            findings += web.findings
            refused = [w for w in sites if any(same_site(host, w.host) for host in web.refused)]
            if refused and self.web_search:
                findings += await self._search(refused, call.query, started)
        if self.servers:
            findings += await self.runner.run(self.servers, EXTERNAL_INSTRUCTIONS, call.query, user)
        evidence = [
            Evidence(
                id=f"ext-{i}",
                skill_id=skill.id,
                source_type="external",
                title=f.title or f.source,
                content=f"{f.content}\n(วันที่ข้อมูล: {f.date})" if f.date else f.content,
                url=f.source if f.source.startswith("http") else "",
                filepath="" if f.source.startswith("http") else f.source,
            )
            for i, f in enumerate(findings, 1)
        ]
        return SkillResult(skill_id=skill.id, evidence=evidence)

    async def _search(self, sites: list[Website], query: str, started: float) -> list[Finding]:
        """Web Search over the sites that refused our requests; a failure keeps the other findings."""
        hosts = ", ".join(sorted({w.host for w in sites}))
        left = self.settings.skill_timeout_seconds - (time.monotonic() - started) - SKILL_RESERVE_SECONDS
        if left < WEB_SEARCH_MIN_SECONDS:
            logger.info("No time left to web search %s (%.0f s)", hosts, left)
            return []
        try:
            return await asyncio.wait_for(self.web_search.run(sites, query), timeout=left)
        except TimeoutError:
            logger.warning("Web search of %s took over %.0f s", hosts, left)
        except Exception:
            logger.warning("Web search of %s failed", hosts, exc_info=True)
        return []
