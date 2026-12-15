import asyncio
import json
import sys
from types import SimpleNamespace
from pathlib import Path

import httpx
import pytest

from backend.uc01_chat.external import ExternalSkill
from backend.shared.mcp_runner import Finding
from backend.shared.models import SkillCall, SkillDefinition, UserContext
from backend.uc01_chat.web_search import WebSearchRunner, plain_text
from backend.uc01_chat.websites import (
    BlockedUrl,
    PageFetcher,
    WebRun,
    Website,
    WebsiteTools,
    check_url,
    extract_page,
    load_websites,
    web_instructions,
    websites_for,
)
from backend.shared.settings import Settings
from backend.uc01_chat.documents import DOCX_TYPE
from tests.uc01_chat.test_documents import docx, p, pdf_with_pages

ROOT = Path(__file__).resolve().parents[2]
SITES = [
    Website(url="https://www.erc.or.th/th/news-release/", name="กกพ.", scope_code="UC-01-6"),
    Website(url="https://www.eppo.go.th/information-services /advertise/ข่าว-สนพ/", name="สนพ.", scope_code="UC-01-22"),
    Website(url="https://example.org/", name="ทุก scope"),
]


def user(*scopes):
    return UserContext(user_id="u1", email="", display_name="", uc_code="UC-01", visible_scopes=list(scopes))


def test_stray_spaces_in_urls_are_removed():
    assert SITES[1].url == "https://www.eppo.go.th/information-services/advertise/ข่าว-สนพ/"
    with pytest.raises(ValueError):
        Website(url="ftp://example.org/")


def test_users_see_websites_of_their_scopes_only():
    assert [w.name for w in websites_for(user("UC-01-6"), SITES)] == ["กกพ.", "ทุก scope"]
    assert [w.name for w in websites_for(user("UC-01-22", "UC-01-6"), SITES)] == ["กกพ.", "สนพ.", "ทุก scope"]
    assert [w.name for w in websites_for(user(), SITES)] == ["ทุก scope"]


@pytest.mark.parametrize(
    "url",
    [
        "https://www.erc.or.th/th/news-release/1234#top",
        "http://erc.or.th/anything",  # www and bare host are the same site
        "https://www.erc.or.th:443/x",
    ],
)
def test_whitelisted_urls(url):
    assert check_url(url, SITES).startswith(("https://www.erc.or.th", "http://erc.or.th"))
    assert "#" not in check_url(url, SITES)


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.com/",
        "https://www.erc.or.th.evil.com/",
        "https://sub.example.org/",  # sub-domains are not included
        "https://user:pw@www.erc.or.th/",
        "https://www.erc.or.th:8443/",
        "file:///etc/passwd",
        "javascript:alert(1)",
    ],
)
def test_other_urls_are_blocked(url):
    with pytest.raises(BlockedUrl):
        check_url(url, SITES)


def test_page_text_and_links():
    html = """<html><head><title> ข่าว  กกพ. </title><style>.x{}</style></head><body>
    <nav><a href="/th/">หน้าแรก</a></nav><script>var s = "hidden";</script>
    <h1>ข่าวประชาสัมพันธ์</h1><p>กกพ. เคาะค่าไฟ&nbsp;งวด ก.ย.</p>
    <a href="/th/news-release/99"> มติ กกพ. <b>ครั้งที่ 31</b></a>
    <a href="https://evil.example.com/x">ลิงก์นอก</a><a href="mailto:a@b.c">อีเมล</a><a href="/th/">ซ้ำ</a>
    </body></html>"""
    page = extract_page(html, "https://www.erc.or.th/th/news-release/", SITES)
    assert page["title"] == "ข่าว กกพ."
    assert "hidden" not in page["text"] and ".x{}" not in page["text"]
    assert "กกพ. เคาะค่าไฟ งวด ก.ย." in page["text"]
    assert page["links"] == [  # few content links: the menu links follow them
        {"text": "มติ กกพ. ครั้งที่ 31", "url": "https://www.erc.or.th/th/news-release/99"},
        {"text": "หน้าแรก", "url": "https://www.erc.or.th/th/"},
    ]


def test_menus_are_left_out_when_the_page_has_content():
    news = "".join(f'<li><a href="/th/news-release/{i}">ข่าวประชาสัมพันธ์ฉบับที่ {i} เรื่องค่าไฟฟ้า</a></li>' for i in range(8))
    html = f"<nav><a href='/th/about'>เกี่ยวกับองค์กร</a> เมนูหลัก</nav><main><ul>{news}</ul></main>"
    page = extract_page(html, "https://www.erc.or.th/th/news-release/", SITES)
    assert "เมนูหลัก" not in page["text"] and "ฉบับที่ 7" in page["text"]
    assert len(page["links"]) == 8 and all("/news-release/" in link["url"] for link in page["links"])


def test_a_story_linked_several_times_is_named_by_its_headline():
    # The layout of the EPPO news list: category label, headline and excerpt all link to the story
    stories = "".join(
        f'<div><a href="/news-eppo/{i}/">ข่าว สนพ.</a><h4><a href="/news-eppo/{i}/">{title}</a></h4>'
        f'<p>{title} [...]</p><a href="/news-eppo/{i}/">อ่านต่อ</a></div>'
        for i, title in enumerate(["กพช. เห็นชอบ 3 มาตรการบริหารต้นทุนพลังงาน", "ปฐมนิเทศข้าราชการใหม่ สนพ."])
    )
    sites = [Website(url="https://www.eppo.go.th/", name="สนพ.")]
    page = extract_page(f"<main>{stories}</main>", "https://www.eppo.go.th/news/", sites)
    assert page["links"] == [
        {"text": "กพช. เห็นชอบ 3 มาตรการบริหารต้นทุนพลังงาน", "url": "https://www.eppo.go.th/news-eppo/0/"},
        {"text": "ปฐมนิเทศข้าราชการใหม่ สนพ.", "url": "https://www.eppo.go.th/news-eppo/1/"},
    ]


def test_feed_links_come_first_and_bare_icons_are_named():
    # The ERC news list: stories are loaded by script, the RSS link is an icon opened by script at the
    # end of a long page
    many = "".join(f'<a href="/th/page/{i}">หน้าที่ {i}</a>' for i in range(100))
    html = (
        '<head><link rel="alternate" type="application/rss+xml" href="https://evil.example.com/rss" title="x">'
        '<link rel="alternate" type="application/rss+xml" href="/comments/feed/" title="ฟีดความเห็น">'
        '<link rel="alternate" type="application/atom+xml" href="/th/atom.xml" title="ข่าว กกพ."></head>'
        f'<main>{many}<span class="span-link" data-link="/th/page/x">ไม่ใช่ feed</span>'
        '<span class="span-link" data-link="https://www.erc.or.th/th/news-release/rss.xml"><em class="fas fa-rss"></em></span>'
        '<a href="/th/feed/"><i class="fas fa-rss"></i></a></main>'
    )
    page = extract_page(html, "https://www.erc.or.th/th/news-release/", SITES)
    assert page["links"][:4] == [
        {"text": "RSS ข่าว กกพ.", "url": "https://www.erc.or.th/th/atom.xml"},
        {"text": "RSS", "url": "https://www.erc.or.th/th/news-release/rss.xml"},
        {"text": "RSS", "url": "https://www.erc.or.th/th/feed/"},
        {"text": "หน้าที่ 0", "url": "https://www.erc.or.th/th/page/0"},
    ]
    urls = [link["url"] for link in page["links"]]
    assert len(urls) == 80 and not any("evil" in u or "comments" in u or u.endswith("/x") for u in urls)


def test_page_summary_comes_from_meta_when_the_body_lacks_it():
    summary = "กกพ. เห็นชอบค่าเอฟทีงวดมกราคมถึงเมษายน 2570 ตามข้อเสนอของ กฟผ."
    head = f'<head><meta name="description" content="เว็บไซต์ กกพ."><meta property="og:description" content="{summary}"></head>'
    page = extract_page(f"{head}<main><h1>ข่าวประชาสัมพันธ์</h1></main>", "https://www.erc.or.th/th/news-release/3532", SITES)
    assert page["text"].splitlines()[0] == summary
    page = extract_page(f"{head}<main><p>{summary}</p></main>", "https://www.erc.or.th/th/news-release/3532", SITES)
    assert page["text"] == summary


RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>ข่าวประชาสัมพันธ์ กกพ.</title><description>ช่อง</description>
<item><title>กกพ. เคาะค่าไฟงวด ม.ค. - เม.ย. 70</title><link>https://www.erc.or.th/th/news-release/3532</link>
<description>&lt;p&gt;ตรึงค่าไฟรายย่อย&amp;nbsp;3.86 บาท/หน่วย&lt;/p&gt;</description>
<pubDate>Mon, 30 Nov 2026 09:38:09 +0700</pubDate></item>
<item><title>ข่าวที่ลิงก์ออกนอกเว็บ</title><link>https://evil.example.com/a</link><description>""" + "ก" * 300 + """</description></item>
</channel></rss>"""

ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>สนพ.</title>
<entry><title>กพช. เห็นชอบ 3 มาตรการ</title><link rel="self" href="https://www.eppo.go.th/self"/>
<link href="https://www.eppo.go.th/news-eppo/1/"/><updated>2026-11-19T10:00:00Z</updated><summary>สรุปข่าว</summary></entry>
</feed>"""

BOMB = """<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;">]>
<rss><channel><item><title>&b;</title></item></channel></rss>"""


async def test_feeds_are_read_as_dated_stories():
    xml = {"content-type": "application/xml; charset=UTF-8"}
    routes = {
        "https://www.erc.or.th/rss.xml": (200, xml, RSS),
        "https://www.eppo.go.th/atom": (200, {"content-type": "application/atom+xml"}, ATOM),
        "https://www.erc.or.th/sitemap.xml": (200, xml, '<urlset><url><loc>https://www.erc.or.th/</loc></url></urlset>'),
        "https://www.erc.or.th/bomb.xml": (200, xml, BOMB),
    }
    fetcher = PageFetcher(transport=transport(routes))
    sites = SITES + [Website(url="https://www.eppo.go.th/", name="สนพ.")]
    rss = await fetcher.fetch("https://www.erc.or.th/rss.xml", sites)
    assert rss["title"] == "ข่าวประชาสัมพันธ์ กกพ."
    first, second = rss["text"].split("\n\n")
    assert first == "2026-11-30 | กกพ. เคาะค่าไฟงวด ม.ค. - เม.ย. 70\nตรึงค่าไฟรายย่อย 3.86 บาท/หน่วย"
    assert second.startswith("ข่าวที่ลิงก์ออกนอกเว็บ\n") and second.endswith("...") and len(second) < 200
    assert rss["links"] == [{"text": "กกพ. เคาะค่าไฟงวด ม.ค. - เม.ย. 70", "url": "https://www.erc.or.th/th/news-release/3532"}]
    atom = await fetcher.fetch("https://www.eppo.go.th/atom", sites)
    assert atom["text"] == "2026-11-19 | กพช. เห็นชอบ 3 มาตรการ\nสรุปข่าว"
    assert atom["links"] == [{"text": "กพช. เห็นชอบ 3 มาตรการ", "url": "https://www.eppo.go.th/news-eppo/1/"}]
    for url in ("https://www.erc.or.th/sitemap.xml", "https://www.erc.or.th/bomb.xml"):
        assert "ไม่ใช่ RSS" in (await fetcher.fetch(url, sites))["error"]


def test_instructions_leave_page_opens_for_the_news_itself():
    text = web_instructions(SITES[:1], 8)
    assert "รวม 8 ครั้ง" in text and "https://www.erc.or.th/th/news-release/" in text
    assert Settings(_env_file=None).external_max_fetches == 8


def transport(routes):
    def handler(request: httpx.Request):
        assert "cookie" not in request.headers and "authorization" not in request.headers
        status, headers, body = routes[str(request.url)]
        return httpx.Response(status, headers=headers, content=body if isinstance(body, bytes) else body.encode("utf-8"))

    return httpx.MockTransport(handler)


HTML = {"content-type": "text/html; charset=utf-8"}


async def test_fetch_follows_whitelisted_redirects_only():
    routes = {
        "https://www.erc.or.th/a": (302, {"location": "/b"}, ""),
        "https://www.erc.or.th/b": (200, HTML, "<title>B</title><p>" + "ก" * 50 + "</p>"),
        "https://www.erc.or.th/out": (301, {"location": "https://evil.example.com/"}, ""),
        "https://www.erc.or.th/photo.png": (200, {"content-type": "image/png"}, "\x89PNG"),
        "https://www.erc.or.th/missing": (404, HTML, "not found"),
    }
    fetcher = PageFetcher(max_chars=20, transport=transport(routes))
    page = await fetcher.fetch("https://www.erc.or.th/a", SITES)
    assert page["url"] == "https://www.erc.or.th/b" and page["title"] == "B" and len(page["text"]) == 20
    with pytest.raises(BlockedUrl):
        await fetcher.fetch("https://www.erc.or.th/out", SITES)
    assert "image/png" in (await fetcher.fetch("https://www.erc.or.th/photo.png", SITES))["error"]
    assert (await fetcher.fetch("https://www.erc.or.th/missing", SITES))["error"] == "HTTP 404"


def pdf_file(lines: list[bytes]) -> bytes:
    font = b"<< /F2 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >>"
    pages = [b"BT /F2 12 Tf 72 700 Td (" + line + b") Tj ET" for line in lines]
    return pdf_with_pages(pages, font)


async def test_pdf_and_word_attachments_are_read_as_text():
    word = docx(p("<w:t>กกพ. ตรึงค่าไฟ</w:t>") + p("<w:t>3.86 บาท/หน่วย</w:t>"))
    routes = {
        "https://www.erc.or.th/files/ft.pdf": (200, {"content-type": "application/pdf"}, pdf_file([b"Ft 16.23", b"3.86"])),
        "https://www.erc.or.th/download?id=7": (200, {"content-type": "application/pdf"}, pdf_file([b"x" * 40] * 3)),
        "https://www.erc.or.th/files/%E0%B8%82%E0%B9%88%E0%B8%B2%E0%B8%A7.docx": (200, {"content-type": DOCX_TYPE}, word),
        "https://www.erc.or.th/files/raw.pdf": (200, {"content-type": "application/octet-stream"}, pdf_file([b"raw"])),
        "https://www.erc.or.th/files/raw.bin": (200, {"content-type": "application/octet-stream"}, pdf_file([b"raw"])),
        "https://www.erc.or.th/files/scan.pdf": (200, {"content-type": "application/pdf"}, pdf_with_pages([b"q Q"], b"<< >>")),
        "https://www.erc.or.th/files/big.pdf": (200, {"content-type": "application/pdf"}, b"%PDF-" + b"0" * 5000),
    }
    fetcher = PageFetcher(max_chars=60, max_document_bytes=3000, transport=transport(routes))
    pdf = await fetcher.fetch("https://www.erc.or.th/files/ft.pdf", SITES)
    assert pdf == {"url": "https://www.erc.or.th/files/ft.pdf", "title": "ft.pdf (PDF 2 หน้า)", "text": "Ft 16.23\n\n3.86", "links": []}
    long = await fetcher.fetch("https://www.erc.or.th/download?id=7", SITES)
    assert len(long["text"]) == 60 and "60 ตัวอักษรแรก" in long["note"] and long["title"] == "download (PDF 3 หน้า)"
    doc = await fetcher.fetch("https://www.erc.or.th/files/%E0%B8%82%E0%B9%88%E0%B8%B2%E0%B8%A7.docx", SITES)
    assert doc["title"] == "ข่าว.docx (Word)" and doc["text"] == "กกพ. ตรึงค่าไฟ\n3.86 บาท/หน่วย"
    assert (await fetcher.fetch("https://www.erc.or.th/files/raw.pdf", SITES))["text"] == "raw"
    assert "octet-stream" in (await fetcher.fetch("https://www.erc.or.th/files/raw.bin", SITES))["error"]
    assert "ภาพสแกน" in (await fetcher.fetch("https://www.erc.or.th/files/scan.pdf", SITES))["error"]
    assert "ใหญ่เกิน" in (await fetcher.fetch("https://www.erc.or.th/files/big.pdf", SITES))["error"]


def test_files_offered_outside_links_are_listed_after_feeds():
    html = """<html><head><link rel="alternate" type="application/rss+xml" href="/rss.xml"></head><body>
    <p>สรุปข่าวการประชุม</p>
    <button aria-label="Download File สรุปข่าว.pdf"></button>
    <iframe src="/pdfjs/web/viewer.html?file=%2Fweb-upload%2F3532%2Ffile.pdf"></iframe>
    <a href="/files/icon.docx"><i class="fa fa-download"></i></a>
    <a href="/files/notice.pdf">ประกาศ กกพ.</a>
    <script>self.__next_f.push([1,"{\\"file\\":\\"https:\\/\\/www.erc.or.th\\/uploads\\/2026\\/news.pdf\\",
    \\"other\\":\\"https:\\/\\/evil.example.com\\/x.pdf\\",\\"again\\":\\"\\/files\\/notice.pdf\\"}"])</script>
    </body></html>"""
    page = extract_page(html, "https://www.erc.or.th/th/news-release/3532", SITES)
    assert page["links"] == [
        {"text": "RSS", "url": "https://www.erc.or.th/rss.xml"},
        {"text": "ไฟล์แนบ PDF: file.pdf", "url": "https://www.erc.or.th/web-upload/3532/file.pdf"},
        {"text": "ไฟล์แนบ PDF: news.pdf", "url": "https://www.erc.or.th/uploads/2026/news.pdf"},
        {"text": "ไฟล์แนบ DOCX: icon.docx", "url": "https://www.erc.or.th/files/icon.docx"},
        {"text": "ประกาศ กกพ. (PDF)", "url": "https://www.erc.or.th/files/notice.pdf"},
    ]


async def test_tool_reports_blocked_urls_and_stops_after_the_limit():
    routes = {"https://www.erc.or.th/": (200, HTML, "<p>ok</p>")}
    tools = WebsiteTools(PageFetcher(transport=transport(routes)), SITES, max_fetches=2)
    blocked = json.loads(await tools.fetch_page("https://evil.example.com/"))
    assert "not a whitelisted website" in blocked["error"]
    assert json.loads(await tools.fetch_page("https://www.erc.or.th/"))["text"] == "ok"
    assert "ครบจำนวน" in json.loads(await tools.fetch_page("https://www.erc.or.th/"))["error"]


async def test_tool_records_hosts_that_refuse_our_requests():
    def handler(request: httpx.Request):
        if request.url.host == "example.org":
            raise httpx.ConnectError("no route")
        return httpx.Response(403 if request.url.path == "/news" else 404, headers=HTML, content=b"x")

    tools = WebsiteTools(PageFetcher(transport=httpx.MockTransport(handler)), SITES, max_fetches=5)
    assert json.loads(await tools.fetch_page("https://www.erc.or.th/missing"))["error"] == "HTTP 404"
    assert tools.refused == set()  # a wrong URL is not a refusal
    assert json.loads(await tools.fetch_page("https://www.erc.or.th/news"))["error"] == "HTTP 403"
    assert "ConnectError" in json.loads(await tools.fetch_page("https://example.org/"))["error"]
    assert tools.refused == {"www.erc.or.th", "example.org"}


class FakeWebRunner:
    def __init__(self, refused=()):
        self.websites = None
        self.refused = set(refused)

    async def run(self, websites, task):
        self.websites = websites
        finding = Finding(title="มติ กกพ.", content="ตรึงค่าไฟ", source="https://www.erc.or.th/th/news-release/99", date="5 ส.ค. 2569")
        return WebRun([finding], self.refused)


class FakeWebSearch:
    def __init__(self, error=None, delay=0.0):
        self.websites = None
        self.error = error
        self.delay = delay

    async def run(self, websites, task):
        self.websites = websites
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return [Finding(title="ข่าว ครม.", content="เห็นชอบ", source="https://www.erc.or.th/th/news/172140")]


SKILL = SkillDefinition(id="market_news", agent="external", name="ข่าว", description="ข่าว")


async def test_external_skill_uses_the_websites_of_the_user():
    web = FakeWebRunner()
    skill = ExternalSkill(Settings(_env_file=None), runner=None, web_runner=web, websites=SITES)
    result = await skill.run(SkillCall(skill_id="market_news", query="มติ กกพ. ล่าสุด"), SKILL, user("UC-01-6"))
    assert [w.name for w in web.websites] == ["กกพ.", "ทุก scope"]
    (evidence,) = result.evidence
    assert evidence.source_type == "external" and evidence.url.startswith("https://www.erc.or.th/")
    assert evidence.content.endswith("(วันที่ข้อมูล: 5 ส.ค. 2569)")


async def test_external_skill_without_sources_for_the_user():
    only_scoped = [SITES[0]]
    skill = ExternalSkill(Settings(_env_file=None), runner=None, web_runner=FakeWebRunner(), websites=only_scoped)
    result = await skill.run(SkillCall(skill_id="market_news", query="x"), SKILL, user("UC-01-22"))
    assert result.error and not result.evidence


async def test_refused_sites_are_searched_with_web_search():
    search = FakeWebSearch()
    skill = ExternalSkill(Settings(_env_file=None), None, FakeWebRunner(refused={"erc.or.th"}), SITES, search)
    result = await skill.run(SkillCall(skill_id="market_news", query="มติ ครม."), SKILL, user("UC-01-6"))
    assert [w.name for w in search.websites] == ["กกพ."]  # only the site that refused, www or not
    assert [e.url for e in result.evidence] == [
        "https://www.erc.or.th/th/news-release/99",
        "https://www.erc.or.th/th/news/172140",
    ]


async def test_web_search_only_when_a_site_refused():
    search = FakeWebSearch()
    skill = ExternalSkill(Settings(_env_file=None), None, FakeWebRunner(), SITES, search)
    result = await skill.run(SkillCall(skill_id="market_news", query="x"), SKILL, user("UC-01-6"))
    assert search.websites is None and len(result.evidence) == 1


async def run_refused(search, timeout=60.0):
    settings = Settings(_env_file=None, skill_timeout_seconds=timeout)
    skill = ExternalSkill(settings, None, FakeWebRunner(refused={"www.erc.or.th"}), SITES, search)
    result = await skill.run(SkillCall(skill_id="market_news", query="x"), SKILL, user("UC-01-6"))
    return [e.url for e in result.evidence]


async def test_failed_web_search_keeps_the_site_findings():
    assert await run_refused(FakeWebSearch(error=RuntimeError("tool is blocked"))) == ["https://www.erc.or.th/th/news-release/99"]


async def test_web_search_ends_before_the_skill_timeout(monkeypatch):
    monkeypatch.setattr("backend.uc01_chat.external.WEB_SEARCH_MIN_SECONDS", 0.1)
    monkeypatch.setattr("backend.uc01_chat.external.SKILL_RESERVE_SECONDS", 0.8)
    assert await run_refused(FakeWebSearch(delay=5.0), timeout=1.0) == ["https://www.erc.or.th/th/news-release/99"]


async def test_no_web_search_without_time_for_it():
    search = FakeWebSearch()
    assert await run_refused(search, timeout=10.0) == ["https://www.erc.or.th/th/news-release/99"]
    assert search.websites is None  # 10 s - 3 s reserve is under WEB_SEARCH_MIN_SECONDS


class FakeResponses:
    def __init__(self, response):
        self.response = response
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        return self.response


def search_response(findings, opened=(), cited=()):
    return SimpleNamespace(
        output_text=json.dumps({"findings": findings}, ensure_ascii=False),
        output=[
            *(SimpleNamespace(type="web_search_call", action=SimpleNamespace(type="open_page", url=u)) for u in opened),
            SimpleNamespace(
                type="message",
                content=[SimpleNamespace(annotations=[{"type": "url_citation", "url": u} for u in cited])],
            ),
        ],
    )


async def test_web_search_keeps_pages_of_the_refused_sites_only():
    findings = [
        {"title": "ครม.", "content": "เห็นชอบ 27 เรื่อง ([erc.or.th](https://www.erc.or.th/th/news/1))", "source": "https://www.erc.or.th/th/news/1"},
        {"title": "ไฟล์", "content": "ดาต้าเซ็นเตอร์ [สรุป](https://www.erc.or.th/doc.pdf)", "source": "https://www.erc.or.th/doc.pdf#page=2"},
        {"title": "นอก whitelist", "content": "x", "source": "https://news.example.net/1"},
        {"title": "ไม่ได้เปิด", "content": "แต่งขึ้น", "source": "https://www.erc.or.th/th/news/999"},
    ]
    responses = FakeResponses(search_response(
        findings, opened=["https://www.erc.or.th/th/news/1/"], cited=["https://www.erc.or.th/doc.pdf", "https://news.example.net/1"]
    ))
    kept = await WebSearchRunner(responses, "gpt-test").run([SITES[0]], "มติ ครม.")
    assert [(f.title, f.content) for f in kept] == [("ครม.", "เห็นชอบ 27 เรื่อง"), ("ไฟล์", "ดาต้าเซ็นเตอร์ สรุป")]
    (tool,) = responses.kwargs["tools"]
    assert tool["type"] == "web_search" and tool["filters"] == {"allowed_domains": ["erc.or.th"]}
    assert responses.kwargs["model"] == "gpt-test" and responses.kwargs["text"]["format"]["type"] == "json_schema"
    assert "- erc.or.th" in responses.kwargs["instructions"]


def test_plain_text_drops_markdown_links():
    assert plain_text("ก ([a.go.th](https://a.go.th/x)) และ [ข](https://a.go.th/y)") == "ก และ ข"


def test_shipped_whitelist_loads():
    websites = load_websites(ROOT / "backend" / "uc01_chat" / "config" / "external_websites.json")
    assert websites and all(" " not in w.url for w in websites)


def test_whitelist_spreadsheet_conversion(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    sys.path.insert(0, str(ROOT / "scripts"))
    from websites_from_xlsx import parse_scopes, read_sheet

    assert parse_scopes("บญญ UC01-6, บบญ UC-01-22") == [("บญญ", "UC-01-6"), ("บบญ", "UC-01-22")]
    wb = openpyxl.Workbook()
    wb.active.append(["LINK", "DETAIL", "UC"])
    wb.active.append(["https://www.erc.or.th/th/news-release/ ", "กกพ.", "บญญ UC01-6"])
    wb.active.append(["https://example.org/a b", "ทุกคน", None])
    path = tmp_path / "w.xlsx"
    wb.save(path)
    assert read_sheet(path) == [
        {"url": "https://www.erc.or.th/th/news-release/", "name": "กกพ.", "scope_code": "UC-01-6", "department": "บญญ"},
        {"url": "https://example.org/ab", "name": "ทุกคน", "scope_code": "All", "department": ""},
    ]


def test_fallback_skill_searches_every_knowledge_group():
    from backend.uc01_chat.knowledge import KnowledgeSkill

    knowledge = KnowledgeSkill(Settings(_env_file=None), search_client=None, llm=None)
    topic = SkillDefinition(id="policy", agent="knowledge", name="p", description="p", knowledge_groups=["policy"])
    fallback = SkillDefinition(
        id="general", agent="knowledge", name="g", description="g", knowledge_groups=["general"], is_fallback=True
    )
    assert "knowledge_group/any" in knowledge.build_filter(user("UC-01-6"), topic)
    general_filter = knowledge.build_filter(user("UC-01-6"), fallback)
    assert "knowledge_group" not in general_filter and "share_with/any" in general_filter
