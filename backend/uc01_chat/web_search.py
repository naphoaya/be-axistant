"""Foundry Web Search for whitelisted websites that refuse requests from our servers.

Some sites (behind Cloudflare, for example) answer requests from Azure data-centre addresses with 403
while the same pages open from an office network. For those sites the external skill asks the
web_search tool of the Responses API instead: Microsoft (Bing) searches and opens the pages, so our
outbound address does not matter.

The search is limited to the refused sites (allowed_domains), and a finding is kept only when its
source is a page of those sites that the search opened or cited, so the whitelist still decides what
counts as evidence. A URL given alone cannot be opened this way: the tool searches, it does not browse.

The skill's query is sent to Bing, outside the Azure compliance boundary; the user's identity and
internal data are not. EXTERNAL_WEB_SEARCH=false turns this off.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urldefrag, urlsplit

from backend.shared.llm import parse_model
from backend.shared.mcp_runner import Finding, Findings
from backend.uc01_chat.websites import Website, same_site

logger = logging.getLogger(__name__)

MAX_OUTPUT_TOKENS = 8000  # reasoning tokens count too; the findings themselves need about 2000
CITATION_LINK = re.compile(r"\s*\(\[[^\]]*\]\([^)\s]*\)\)")  # ([thaigov.go.th](https://...)) after a sentence
MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\([^)\s]*\)")

WEB_SEARCH_INSTRUCTIONS = """ค้นข้อมูลด้วย web search จากเว็บไซต์เหล่านี้เท่านั้น:
{domains}

สรุปเฉพาะข้อเท็จจริงจากหน้าที่ค้นพบหรือเปิดอ่าน หนึ่ง finding ต่อหนึ่งเรื่อง
ใส่ URL ของหน้านั้นใน source และวันที่ของข่าวใน date ถ้ามี
ห้ามเพิ่มข้อมูลจากความรู้ของตัวเอง ถ้าไม่พบข้อมูลที่ตรงคำถาม ให้ findings เป็นรายการว่าง
ห้ามใส่ข้อมูลภายในองค์กรหรือข้อมูลส่วนบุคคลลงในคำค้น"""


def _get(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _page(url: str) -> str:
    return urldefrag(url.strip())[0].rstrip("/")


def _on_sites(url: str, websites: list[Website]) -> bool:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    return parts.scheme in ("http", "https") and any(same_site(host, w.host) for w in websites)


def seen_pages(response: Any) -> set[str]:
    """Pages the search opened or searched in, and the URLs the answer cited."""
    pages: set[str] = set()
    for item in _get(response, "output") or []:
        if _get(item, "type") == "web_search_call":
            action = _get(item, "action")
            if _get(action, "url"):
                pages.add(_page(_get(action, "url")))
            for source in _get(action, "sources") or []:
                if _get(source, "url"):
                    pages.add(_page(_get(source, "url")))
        elif _get(item, "type") == "message":
            for part in _get(item, "content") or []:
                for note in _get(part, "annotations") or []:
                    if _get(note, "url"):
                        pages.add(_page(_get(note, "url")))
    return pages


def plain_text(text: str) -> str:
    return MARKDOWN_LINK.sub(r"\1", CITATION_LINK.sub("", text)).strip()


class WebSearchRunner:
    def __init__(self, responses: Any, deployment: str, max_tokens: int = MAX_OUTPUT_TOKENS):
        self.responses = responses  # SemanticKernelLlm.responses(service)
        self.deployment = deployment
        self.max_tokens = max_tokens

    async def run(self, websites: list[Website], task: str) -> list[Finding]:
        domains = sorted({w.host.removeprefix("www.") for w in websites})
        if not domains:
            return []
        response = await self.responses.create(
            model=self.deployment,
            instructions=WEB_SEARCH_INSTRUCTIONS.format(domains="\n".join(f"- {d}" for d in domains)),
            input=task,
            tools=[
                {
                    "type": "web_search",
                    "user_location": {"type": "approximate", "country": "TH"},
                    "filters": {"allowed_domains": domains},
                }
            ],
            text={"format": {"type": "json_schema", "name": "findings", "schema": Findings.model_json_schema(), "strict": False}},
            max_output_tokens=self.max_tokens,
        )
        findings = parse_model(_get(response, "output_text") or "", Findings).findings
        seen = seen_pages(response)
        kept = [
            f.model_copy(update={"content": plain_text(f.content), "title": plain_text(f.title)})
            for f in findings
            if _on_sites(f.source, websites) and _page(f.source) in seen
        ]
        logger.info(
            "external web search %s -> %d findings, %d dropped", ",".join(domains), len(kept), len(findings) - len(kept)
        )
        return kept
