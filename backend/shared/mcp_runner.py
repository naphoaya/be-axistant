"""Runs a Semantic Kernel ChatCompletionAgent over a whitelist of MCP tools.

Used by the external skill (kind=external servers) and by analytical_qa when
ANALYTICAL_BACKEND=mcp (kind=internal servers). A server's tools are exposed only
when they are listed in allowed_tools; an empty list exposes nothing.
"""

from __future__ import annotations

import logging
from contextlib import AsyncExitStack

from pydantic import BaseModel, Field
from semantic_kernel import Kernel
from semantic_kernel.agents import ChatCompletionAgent
from semantic_kernel.connectors.ai import FunctionChoiceBehavior
from semantic_kernel.connectors.mcp import MCPStreamableHttpPlugin
from semantic_kernel.functions import KernelArguments

from backend.shared.settings import McpServerConfig
from backend.shared.llm import SemanticKernelLlm, parse_model, schema_instruction
from backend.shared.models import UserContext

logger = logging.getLogger(__name__)


class Finding(BaseModel):
    title: str = ""
    content: str = Field(description="Facts found by the tools, with numbers and dates as returned")
    source: str = Field(default="", description="URL, table, document or tool that returned the facts")
    date: str = ""


class Findings(BaseModel):
    findings: list[Finding] = Field(default_factory=list)


def allowed_function_names(servers: list[McpServerConfig]) -> list[str]:
    return [f"{s.name}-{tool}" for s in servers for tool in s.allowed_tools]


class McpAgentRunner:
    def __init__(self, llm: SemanticKernelLlm, credential):
        self.llm = llm
        self.credential = credential

    async def _headers(self, server: McpServerConfig, user: UserContext) -> dict[str, str]:
        headers = dict(server.headers)
        if server.token_scope:
            token = await self.credential.get_token(server.token_scope)
            headers["Authorization"] = f"Bearer {token.token}"
        if server.kind == "internal":
            # Internal tools enforce data access with the user's identity; never sent to external servers.
            headers["X-User-Id"] = user.user_id
            headers["X-User-Department"] = user.department or ""
            headers["X-User-Scopes"] = ",".join(user.visible_scopes)
        return headers

    async def run(
        self, servers: list[McpServerConfig], instructions: str, task: str, user: UserContext
    ) -> list[Finding]:
        servers = [s for s in servers if s.allowed_tools]
        if not servers:
            return []
        async with AsyncExitStack() as stack:
            kernel = Kernel()
            service = self.llm.settings.tool_service
            kernel.add_service(self.llm.chat_service(service))
            for server in servers:
                plugin = MCPStreamableHttpPlugin(
                    name=server.name,
                    url=server.url,
                    description=server.description or None,
                    headers=await self._headers(server, user),
                    load_prompts=False,
                    timeout=server.timeout_seconds,
                )
                await stack.enter_async_context(plugin)
                kernel.add_plugin(plugin)

            settings = self.llm.execution_settings(service, tools=True)
            settings.function_choice_behavior = FunctionChoiceBehavior.Auto(
                filters={"included_functions": allowed_function_names(servers)}
            )
            agent = ChatCompletionAgent(
                kernel=kernel,
                name="tool_agent",
                instructions=f"{instructions}\n\n{schema_instruction(Findings)}",
                arguments=KernelArguments(settings=settings),
            )
            response = await agent.get_response(messages=task)
            return parse_model(str(response.message.content), Findings).findings
