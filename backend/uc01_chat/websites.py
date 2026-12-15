"""External skill over a whitelist of websites.

The model gets one tool, fetch_page, that opens a page only when its host is in the whitelist
(every redirect is checked too). Each website carries the scope it belongs to, so a user sees only
the websites of their visible scopes, like documents in the index. No user identity, cookies or
internal data are sent: requests carry a generic User-Agent only.

Pages are read as the server sends them; nothing runs their JavaScript. A site whose news list is
loaded by JavaScript can still be read through its RSS or Atom feed: feed links on a page are listed
first, and a feed is turned into a list of dated headlines with their first lines and links.

A story kept in a PDF or Word (.docx) attachment is read as text too (documents.py). Pages often link
their files outside <a> (a pdf.js viewer in an iframe, a download button fed by script data), so
such files are found in the raw HTML and listed right after the feeds.

Some sites refuse requests from data-centre addresses (Cloudflare answers 403 to Azure while the same
page opens from an office network). The runner reports the hosts that refused, so the external skill
can read them through Foundry Web Search instead (web_search.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qs, unquote, urldefrag, urljoin, urlsplit

import httpx
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import ParseError, fromstring
from pydantic import BaseModel, field_validator
from semantic_kernel import Kernel
from semantic_kernel.agents import ChatCompletionAgent
from semantic_kernel.connectors.ai import FunctionChoiceBehavior
from semantic_kernel.functions import KernelArguments, kernel_function

from backend.shared.llm import SemanticKernelLlm, parse_model, schema_instruction
from backend.shared.mcp_runner import Finding, Findings
from backend.shared.models import UserContext
from backend.uc01_chat.documents import DOCX_TYPE, PDF_TYPE, DocumentError, read_document

logger = logging.getLogger(__name__)

ALL_SCOPES = "All"
MAX_REDIRECTS = 3
MAX_LINKS = 80
HTML_TYPES = {"text/html", "application/xhtml+xml"}
TEXT_TYPES = HTML_TYPES | {"text/plain"}
FEED_TYPES = {"application/rss+xml", "application/atom+xml", "application/rdf+xml", "application/xml", "text/xml"}
FEED_LINK_TYPES = {"application/rss+xml", "application/atom+xml"}
FEED_ROOTS = {"rss", "feed", "RDF"}  # RSS 2.0, Atom, RSS 1.0
FEED_PATH = re.compile(r"(^|/)(rss|feed|atom)(\.xml)?/?$|rss[^/]*\.xml$")
FEED_LABEL = "RSS"
MAX_FEED_ITEMS = 20
FEED_SUMMARY_CHARS = 160  # first lines of each story; the newest come first, so the page limit cuts the oldest
MAX_DESCRIPTION_CHARS = 1000
DOCUMENT_TYPES = {PDF_TYPE, DOCX_TYPE}
# Servers that send a file without naming its type: read it only when the URL names a PDF or .docx
DOWNLOAD_TYPES = {"application/octet-stream", "binary/octet-stream", "application/force-download",
                  "application/x-download", "application/download"}
DOCUMENT_PATH = re.compile(r"\.(pdf|docx)$", re.I)
EMBEDDED_FILE = re.compile(r"""(?:https?://|/)[^\s"'<>()\\?#&=]+\.(?:pdf|docx)(?![\w.])""", re.I)
# Answers that mean the site refuses or fails for our servers; 404 and the like mean a wrong URL instead
REFUSED_STATUS = {401, 403, 407, 429}
ATTACHMENT_LABEL = "ไฟล์แนบ"
MAX_ATTACHMENTS = 5
REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; AXISTANT/1.0)",
    "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,application/rss+xml;q=0.8,"
    "application/atom+xml;q=0.8,application/pdf;q=0.8,"
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document;q=0.8,application/xml;q=0.7,*/*;q=0.1",
    "Accept-Language": "th,en;q=0.8",
}

WEB_INSTRUCTIONS = """ค้นข้อมูลจากเว็บไซต์ภายนอกที่อนุญาตเท่านั้น ด้วย tool fetch_page
เว็บไซต์ที่อนุญาต:
{websites}

วิธีค้น: เปิดหน้ารายการข่าวเฉพาะเว็บไซต์ที่เกี่ยวข้องกับคำถาม เลือกลิงก์ข่าวที่ตรงคำถามแล้วเปิดอ่านตัวข่าว
เปิดหน้าได้รวม {max_fetches} ครั้งต่อคำถาม ให้เหลือไว้เปิดอ่านตัวข่าวอย่างน้อยครึ่งหนึ่ง
เรียก fetch_page หลายหน้าพร้อมกันในรอบเดียวได้ หน้าที่เปิดไม่ได้หรือไม่มีรายการข่าวไม่ต้องเปิดซ้ำ
ถ้าหน้ารายการไม่มีรายการข่าวแต่มีลิงก์ RSS ให้เปิด RSS ซึ่งมีวันที่ หัวข่าว และย่อหน้าแรกของข่าวล่าสุด
ถ้าเนื้อข่าวอยู่ในไฟล์แนบ PDF หรือ Word ให้เปิดลิงก์ไฟล์นั้นด้วย fetch_page ไฟล์ยาวจะได้เฉพาะช่วงต้น ไฟล์สแกนเป็นภาพอ่านไม่ได้
สรุปเฉพาะข้อเท็จจริงจากหน้าที่เปิดได้ ใส่ URL ของหน้านั้นใน source และวันที่ของข่าวใน date ถ้ามี
ห้ามเพิ่มข้อมูลจากความรู้ของตัวเอง ถ้าไม่พบข้อมูลที่ตรงคำถาม ให้ findings เป็นรายการว่าง
ห้ามใส่ข้อมูลภายในองค์กรหรือข้อมูลส่วนบุคคลลงใน URL"""


class BlockedUrl(ValueError):
    """The URL is not on a whitelisted website."""


class Website(BaseModel):
    url: str
    name: str = ""
    scope_code: str = ALL_SCOPES  # "All" = every user of the UC
    department: str = ""

    @field_validator("url")
    @classmethod
    def _clean_url(cls, value: str) -> str:
        value = re.sub(r"\s+", "", value)  # spreadsheets often carry stray spaces inside URLs
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"Not an http(s) URL: {value}")
        return value

    @property
    def host(self) -> str:
        return (urlsplit(self.url).hostname or "").lower()


def load_websites(path: str | Path) -> list[Website]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return [Website(**w) for w in data.get("websites", [])]


def websites_for(user: UserContext, websites: list[Website]) -> list[Website]:
    scopes = set(user.visible_scopes)
    return [w for w in websites if w.scope_code in (ALL_SCOPES, "") or w.scope_code in scopes]


def same_site(host: str, allowed: str) -> bool:
    return host == allowed or host == "www." + allowed or "www." + host == allowed


def check_url(url: str, websites: list[Website]) -> str:
    """The URL without its fragment, if it is on a whitelisted website; otherwise BlockedUrl."""
    url = urldefrag(url.strip())[0]
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        raise BlockedUrl(f"Only http(s) URLs can be opened: {url}")
    if parts.username or parts.password or parts.port not in (None, 80, 443):
        raise BlockedUrl(f"URL with credentials or a custom port is not allowed: {url}")
    if not any(same_site(host, w.host) for w in websites):
        raise BlockedUrl(f"{host} is not a whitelisted website")
    return url


class _PageParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "iframe"}
    BLOCK = {"p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article",
             "header", "footer", "nav", "table", "ul", "ol", "dd", "dt", "time"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.nav = 0  # menus: kept apart, used only when the page has little else
        self.in_title = False
        self.title: list[str] = []
        self.parts: list[tuple[str, bool]] = []  # (text, inside a menu)
        self.links: list[tuple[str, str, bool]] = []  # (href, text, inside a menu)
        self.feeds: list[tuple[str, str]] = []  # (href, title) of <link rel="alternate"> feeds
        self.meta: dict[str, str] = {}  # page summaries: description, og:description
        self.frames: list[str] = []  # files shown in the page: iframe, embed, object
        self._href: str | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            # Links opened by script (<span data-link="...rss.xml">): no text, so only feeds are kept
            if name in ("data-link", "data-href", "data-url") and value:
                self.links.append((value, "", self.nav > 0))
        if tag in ("iframe", "embed", "object"):
            a = {k: v or "" for k, v in attrs}
            src = a.get("src") or a.get("data", "")
            # pdf.js viewers name the file in ?file=
            self.frames.append(parse_qs(urlsplit(src).query).get("file", [src])[0])
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "nav":
            self.nav += 1
        elif tag == "title":
            self.in_title = True
        elif tag == "a":
            self._href, self._link_text = dict(attrs).get("href"), []
        elif tag == "link":
            a = {k: v or "" for k, v in attrs}
            if "alternate" in a.get("rel", "").lower().split() and a.get("type", "").lower() in FEED_LINK_TYPES:
                self.feeds.append((a.get("href", ""), " ".join(a.get("title", "").split())))
        elif tag == "meta":
            a = {k: v or "" for k, v in attrs}
            key = (a.get("property") or a.get("name") or "").lower()
            if key in ("description", "og:description") and a.get("content", "").strip():
                self.meta.setdefault(key, " ".join(a["content"].split()))
        if tag in self.BLOCK:
            self.parts.append(("\n", self.nav > 0))

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag == "nav" and self.nav:
            self.nav -= 1
        elif tag == "title":
            self.in_title = False
        elif tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._link_text).split()), self.nav > 0))
            self._href = None
        if tag in self.BLOCK:
            self.parts.append(("\n", self.nav > 0))

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)
        elif not self.skip:
            self.parts.append((data, self.nav > 0))
            if self._href is not None:
                self._link_text.append(data)


MIN_CONTENT_CHARS = 200  # below this, the menus are the content (some sites put everything in <nav>)
MIN_CONTENT_LINKS = 5


def extract_page(html: str, base_url: str, websites: list[Website]) -> dict[str, Any]:
    parser = _PageParser()
    parser.feed(html)
    parser.close()
    content = "".join(text for text, in_nav in parser.parts if not in_nav)
    if len(content.strip()) < MIN_CONTENT_CHARS:
        content = "".join(text for text, _ in parser.parts)
    lines = [" ".join(line.split()) for line in content.splitlines()]
    # A news story page may keep its body in a PDF or load it by script; its summary is still in <meta>
    description = (parser.meta.get("og:description") or parser.meta.get("description", ""))[:MAX_DESCRIPTION_CHARS]
    if description and description[:80] not in " ".join(content.split()):
        lines.insert(0, description)

    # Files the page shows or offers without an <a> link: pdf.js viewers, buttons fed by script data
    anchors = {urljoin(base_url, href) for href, _, _ in parser.links if href}
    found = [f for f in parser.frames if DOCUMENT_PATH.search(urlsplit(f).path)]
    found += [m.group(0) for m in EMBEDDED_FILE.finditer(html.replace("\\/", "/"))]
    attachments: list[str] = []
    for url in (urljoin(base_url, f) for f in found):
        if url in anchors or url in attachments or len(attachments) >= MAX_ATTACHMENTS:
            continue
        try:
            attachments.append(check_url(url, websites))
        except BlockedUrl:
            continue

    # A news list often links one story several times (category label, headline, "read more"); the
    # longest text names the link, so the model can tell the stories apart. Feed links come first, so
    # the cap on links never drops them: a list loaded by script is still readable through its feed.
    links, menu_links, feed_links, file_links, seen = [], [], [], [], {}
    entries = [(href, title, False, "feed") for href, title in parser.feeds]
    entries += [(href, "", False, "file") for href in attachments]
    entries += [(href, text, in_nav, "link") for href, text, in_nav in parser.links]
    for href, text, in_nav, kind in entries:
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        try:
            url = check_url(urljoin(base_url, href), websites)
        except BlockedUrl:
            continue
        path = urlsplit(url).path
        is_feed = kind == "feed" or bool(FEED_PATH.search(path.lower()))
        if is_feed and "comment" in url.lower():  # comment feeds (WordPress) carry no news
            continue
        if is_feed and not re.search(r"rss|feed|atom", text, re.I):
            text = f"{FEED_LABEL} {text}".strip()  # feed links are often bare icons
        file_type = DOCUMENT_PATH.search(path)
        if file_type:  # download icons and attachments have no text; "ดาวน์โหลด" does not say what it is
            text = text or _file_label(path)
            if file_type.group(1).upper() not in text.upper():
                text = f"{text} ({file_type.group(1).upper()})"
        if not text:
            continue
        if url in seen:
            if len(text[:150]) > len(seen[url]["text"]):
                seen[url]["text"] = text[:150]
            continue
        seen[url] = {"text": text[:150], "url": url}
        group = feed_links if is_feed else file_links if kind == "file" else menu_links if in_nav else links
        group.append(seen[url])
    if len(links) < MIN_CONTENT_LINKS:
        links += menu_links
    return {
        "title": " ".join("".join(parser.title).split()),
        "text": "\n".join(line for line in lines if line),
        "links": (feed_links + file_links + links)[:MAX_LINKS],
    }


def _file_label(path: str) -> str:
    name = unquote(path.rsplit("/", 1)[-1])
    return f"{ATTACHMENT_LABEL} {name.rsplit('.', 1)[-1].upper()}: {name}"


def _local(tag: Any) -> str:
    """Tag name without its XML namespace (comments and processing instructions have none)."""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _plain(value: str | None) -> str:
    """Feed text often carries escaped HTML: unescape it, drop the tags and collapse the spaces."""
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", unescape(value or ""))).split())


def _feed_date(value: str) -> str:
    value = value.strip()
    try:
        return parsedate_to_datetime(value).date().isoformat()  # RSS 2.0: Wed, 09 Dec 2026 13:52:34 +0700
    except (TypeError, ValueError, IndexError):
        pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()  # Atom, Dublin Core
    except ValueError:
        return value[:40]


def extract_feed(xml: bytes, base_url: str, websites: list[Website]) -> dict[str, Any] | None:
    """Dated headlines, first lines and links of an RSS or Atom feed; None if the XML is not a feed."""
    try:
        root = fromstring(xml)  # defusedxml: no entity expansion, no external entities
    except (ParseError, DefusedXmlException):
        return None
    if _local(root.tag) not in FEED_ROOTS:
        return None
    channel = next((e for e in root if _local(e.tag) == "channel"), root)
    title = next((_plain(e.text) for e in channel if _local(e.tag) == "title"), "")
    stories, links = [], []
    for item in [e for e in root.iter() if _local(e.tag) in ("item", "entry")][:MAX_FEED_ITEMS]:
        fields: dict[str, str] = {}
        for child in item:
            name = _local(child.tag)
            if name == "link" and not (child.text or "").strip():  # Atom: <link rel="alternate" href="..."/>
                value = child.get("href", "") if child.get("rel", "alternate") == "alternate" else ""
            else:
                value = child.text or ""
            if value.strip() and name not in fields:
                fields[name] = value
        headline = _plain(fields.get("title"))
        date = next((_feed_date(fields[k]) for k in ("pubDate", "published", "updated", "date") if k in fields), "")
        summary = _plain(next((fields[k] for k in ("description", "summary", "content", "encoded") if k in fields), ""))
        if len(summary) > FEED_SUMMARY_CHARS:
            summary = summary[:FEED_SUMMARY_CHARS].rstrip() + "..."
        stories.append("\n".join(part for part in (" | ".join(p for p in (date, headline) if p), summary) if part))
        if fields.get("link"):
            try:
                url = check_url(urljoin(base_url, fields["link"].strip()), websites)
            except BlockedUrl:
                continue
            links.append({"text": (headline or url)[:150], "url": url})
    return {"title": title, "text": "\n\n".join(story for story in stories if story), "links": links}


class PageFetcher:
    def __init__(self, timeout: float = 15.0, max_bytes: int = 3_000_000, max_chars: int = 6000,
                 max_document_bytes: int = 10_000_000, transport=None):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_chars = max_chars
        self.max_document_bytes = max_document_bytes  # PDF and Word files: a cut file cannot be parsed
        self.transport = transport  # tests pass httpx.MockTransport

    async def fetch(self, url: str, websites: list[Website]) -> dict[str, Any]:
        current = check_url(url, websites)
        async with httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=False, headers=REQUEST_HEADERS, transport=self.transport
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                async with client.stream("GET", current) as response:
                    if response.is_redirect:
                        current = check_url(urljoin(current, response.headers.get("location", "")), websites)
                        continue
                    if response.status_code >= 400:
                        return {"url": current, "error": f"HTTP {response.status_code}", "status": response.status_code}
                    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    is_document = content_type in DOCUMENT_TYPES or (
                        content_type in DOWNLOAD_TYPES and bool(DOCUMENT_PATH.search(urlsplit(current).path))
                    )
                    if not is_document and content_type not in TEXT_TYPES | FEED_TYPES:
                        return {"url": current, "error": f"เนื้อหาประเภท {content_type or 'ไม่ทราบ'} ยังเปิดอ่านไม่ได้"}
                    limit = self.max_document_bytes if is_document else self.max_bytes
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > limit:
                            break
                    if is_document and len(body) > limit:
                        return {"url": current, "error": f"ไฟล์ใหญ่เกิน {limit // 1_000_000} MB อ่านไม่ได้"}
                    raw = bytes(body[:limit])
                    text = "" if is_document else raw.decode(response.charset_encoding or "utf-8", errors="replace")
                if is_document:
                    page = await self._read_document(raw, current)
                elif content_type in HTML_TYPES:
                    page = extract_page(text, current, websites)
                elif content_type in FEED_TYPES:
                    page = extract_feed(raw, current, websites)  # the XML declares its own encoding
                    if page is None:
                        return {"url": current, "error": "ไฟล์ XML นี้ไม่ใช่ RSS หรือ Atom"}
                else:
                    page = {"title": "", "text": text, "links": []}
                if "text" in page:
                    page["text"] = page["text"][: self.max_chars]
                return {"url": current, **page}
        return {"url": current, "error": "Too many redirects"}

    async def _read_document(self, raw: bytes, url: str) -> dict[str, Any]:
        try:
            doc = await asyncio.to_thread(read_document, raw, self.max_chars)  # parsing is CPU work
        except DocumentError as exc:
            return {"error": str(exc)}
        name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        pages = f" {doc.pages} หน้า" if doc.pages else ""
        page: dict[str, Any] = {"title": f"{name} ({doc.kind}{pages})", "text": doc.text, "links": []}
        if doc.truncated or len(doc.text) > self.max_chars:
            page["note"] = f"ไฟล์ยาว ส่งมาเฉพาะ {self.max_chars} ตัวอักษรแรก"
        return page


class WebsiteTools:
    """Semantic Kernel plugin given to the model; the whitelist is fixed per request."""

    def __init__(self, fetcher: PageFetcher, websites: list[Website], max_fetches: int):
        self.fetcher = fetcher
        self.websites = websites
        self.max_fetches = max_fetches
        self.fetched: list[str] = []
        self.refused: set[str] = set()  # hosts that refused our requests or could not be reached

    @kernel_function(
        name="fetch_page",
        description="เปิดหน้าเว็บ RSS หรือไฟล์ PDF และ Word (.docx) จากเว็บไซต์ที่อนุญาต "
        "คืนชื่อหน้า ข้อความ และลิงก์ภายในเว็บไซต์เดียวกัน",
    )
    async def fetch_page(self, url: Annotated[str, "URL เต็มของหน้าที่จะเปิด"]) -> str:
        if len(self.fetched) >= self.max_fetches:
            return json.dumps({"error": "เปิดหน้าเว็บครบจำนวนที่อนุญาตแล้ว ให้สรุปจากข้อมูลที่มี"}, ensure_ascii=False)
        self.fetched.append(url)
        try:
            result = await self.fetcher.fetch(url, self.websites)
        except BlockedUrl as exc:
            result = {"url": url, "error": str(exc)}
        except httpx.HTTPError as exc:
            result = {"url": url, "error": f"เปิดหน้าไม่ได้ ({type(exc).__name__})", "status": 0}
        status = result.get("status")
        if status is not None and (status in REFUSED_STATUS or status == 0 or status >= 500):
            self.refused.add((urlsplit(result["url"]).hostname or "").lower())
        logger.info("external fetch %s -> %s", url, "error" if "error" in result else "ok")
        return json.dumps(result, ensure_ascii=False)


def web_instructions(websites: list[Website], max_fetches: int) -> str:
    listing = "\n".join(f"- {w.name or w.host}: {w.url}" for w in websites)
    return WEB_INSTRUCTIONS.format(websites=listing, max_fetches=max_fetches)


@dataclass
class WebRun:
    findings: list[Finding]
    refused: set[str] = field(default_factory=set)  # hosts that refused (HTTP 401/403/407/429/5xx, no connection)


class WebsiteAgentRunner:
    def __init__(self, llm: SemanticKernelLlm, fetcher: PageFetcher, max_fetches: int = 8):
        self.llm = llm
        self.fetcher = fetcher
        self.max_fetches = max_fetches

    async def run(self, websites: list[Website], task: str) -> WebRun:
        if not websites:
            return WebRun([])
        kernel = Kernel()
        service = self.llm.settings.tool_service
        kernel.add_service(self.llm.chat_service(service))
        tools = WebsiteTools(self.fetcher, websites, self.max_fetches)
        kernel.add_plugin(tools, plugin_name="web")
        settings = self.llm.execution_settings(service, tools=True)
        settings.function_choice_behavior = FunctionChoiceBehavior.Auto(
            filters={"included_functions": ["web-fetch_page"]},
            maximum_auto_invoke_attempts=self.max_fetches + 1,
        )
        agent = ChatCompletionAgent(
            kernel=kernel,
            name="web_agent",
            instructions=f"{web_instructions(websites, self.max_fetches)}\n\n{schema_instruction(Findings)}",
            arguments=KernelArguments(settings=settings),
        )
        response = await agent.get_response(messages=task)
        return WebRun(parse_model(str(response.message.content), Findings).findings, tools.refused)
