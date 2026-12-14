"""External skill: news and market data from whitelisted websites and whitelisted external MCP servers.
No user identity or internal data is sent to these sources."""

from __future__ import annotations

from backend.shared.settings import Settings
from backend.shared.mcp_runner import Finding, McpAgentRunner
from backend.shared.models import Evidence, SkillCall, SkillDefinition, SkillResult, UserContext
from backend.uc01_chat.websites import Website, WebsiteAgentRunner, websites_for

EXTERNAL_INSTRUCTIONS = """ค้นข้อมูลจากแหล่งภายนอกด้วย tool ที่มีให้เท่านั้น
สรุปข้อเท็จจริงที่ tool คืนมา พร้อมแหล่งที่มาและวันที่ของข้อมูล ห้ามเพิ่มข้อมูลจากความรู้ของตัวเอง
ห้ามส่งข้อมูลภายในองค์กรหรือข้อมูลส่วนบุคคลไปกับคำค้น"""


class ExternalSkill:
    def __init__(
        self,
        settings: Settings,
        runner: McpAgentRunner,
        web_runner: WebsiteAgentRunner | None = None,
        websites: list[Website] | None = None,
    ):
        self.settings = settings
        self.runner = runner
        self.web_runner = web_runner
        self.websites = websites or []

    @property
    def servers(self):
        return [s for s in self.settings.mcp_servers if s.kind == "external" and s.allowed_tools]

    async def run(self, call: SkillCall, skill: SkillDefinition, user: UserContext) -> SkillResult:
        sites = websites_for(user, self.websites) if self.web_runner else []
        if not sites and not self.servers:
            return SkillResult(skill_id=skill.id, error="No external website or MCP server is whitelisted for this user")
        findings: list[Finding] = []
        if sites:
            findings += await self.web_runner.run(sites, call.query)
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
