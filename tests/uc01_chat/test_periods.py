"""Periods in file names: monthly copies of one report come in period order and show their period."""

import json

import pytest

from backend.shared.models import Evidence
from backend.uc01_chat.composer import evidence_block
from backend.uc01_chat.periods import by_period, file_period, latest_mentioned

from tests.fakes import FakeResponses, final, response
from tests.uc01_chat.test_knowledge_agent import CALL, QUERY, StubRetriever, make, outputs
from tests.uc01_chat.test_parent_child import ScriptedSearch, run

FOLDER = "บบญ/UC01/UC01-22/Input/common-kb"


@pytest.mark.parametrize(
    "name, key",
    [
        ("202610.xlsx", "2026-10"),
        ("NGV 2025-12.xlsx", "2025-12"),
        ("10 Fo Oct26_131126.xlsx", "2026-10"),
        ("วิเคราะห์ FX ซื้อก๊าซ Actual_Apr26_120526.xlsx", "2026-04"),
        ("report Sept 2026.pdf", "2026-09"),
        ("มติ ครม. วันที่ 28 เม.ย. 69 page 9 ข้อ 3.1.2.pdf", "2026-04"),
        ("แจ้งมติ กพช.174-ปตท วันที่ 28 พฤศจิกายน 2568.pdf", "2025-11"),
        ("ยอดขาย ต.ค.-69.xlsx", "2026-10"),
        ("ความรู้โครงสร้างราคาซื้อ-ขาย NG_2026.xlsx", None),
        ("FBI-AP-WF-01-02 Process PO Invoice and Debit Note_Wave2 16102017.pdf", None),
        ("Marketing 2024.pdf", None),
        ("Index GBS Department.xlsx", None),
        ("TFRS16.pdf", None),
    ],
)
def test_period_is_read_from_the_file_name(name, key):
    period = file_period(f"{FOLDER}/{name}")
    assert (period.key if period else None) == key


def test_only_the_file_name_counts_and_copies_of_one_report_share_a_series():
    assert file_period("2026-10/policy.pdf") is None
    apr = file_period("UC01-8/วิเคราะห์ FX ซื้อก๊าซ Actual_Apr26_120526.xlsx")
    may = file_period("UC01-8/วิเคราะห์ FX ซื้อก๊าซ Actual_May26_120626.xlsx")
    assert apr.series == may.series and apr.label == "เม.ย. 2569 (2026-04)"
    assert file_period("a/202610.xlsx").series != file_period("b/202610.xlsx").series
    assert file_period("a/202610.xlsx").series != file_period("a/NGV 202610.xlsx").series


def doc(name: str, chunk: int = 1, score: float | None = None) -> Evidence:
    return Evidence(
        id=f"{name}-{chunk}", skill_id="general", source_type="document", title=name.split(".")[0],
        content=f"ตาราง {name} {chunk}", filepath=f"{FOLDER}/{name}", sheet="ยอดขาย", score=score,
    )


EVIDENCE = [doc("202512.xlsx"), doc("202610.xlsx", 1), doc("policy.pdf"), doc("202605.xlsx"), doc("202610.xlsx", 2)]


def ids(evidence):
    return [e.id for e in evidence]


def test_without_a_period_in_the_query_the_newest_copy_comes_first():
    ordered = ids(by_period(EVIDENCE, "สถานี NGV ปัจจุบันมีกี่สถานี"))
    assert ordered == ["202610.xlsx-1", "202610.xlsx-2", "202605.xlsx-1", "202512.xlsx-1", "policy.pdf-1"]
    others = [doc("b.pdf"), doc("a.pdf"), doc("202610.xlsx")]
    assert ids(by_period(others)) == ["b.pdf-1", "a.pdf-1", "202610.xlsx-1"]


@pytest.mark.parametrize(
    "query, first",
    [
        ("สถานีที่เปิดอยู่ ต.ค. 69 เทียบ ธ.ค. 68", ["202610.xlsx-1", "202610.xlsx-2", "202605.xlsx-1", "202512.xlsx-1"]),
        ("ยอดขายสะสม 5M/26", ["202605.xlsx-1", "202512.xlsx-1", "202610.xlsx-1", "202610.xlsx-2"]),
        ("สถานีที่ปิดถาวร มีนาคม 2569", ["202512.xlsx-1", "202605.xlsx-1", "202610.xlsx-1", "202610.xlsx-2"]),
        ("stations in October 2025", ["202512.xlsx-1", "202605.xlsx-1", "202610.xlsx-1", "202610.xlsx-2"]),
    ],
)
def test_the_copy_of_the_period_asked_comes_first_then_older_then_later(query, first):
    assert ids(by_period(EVIDENCE, query)) == [*first, "policy.pdf-1"]


@pytest.mark.parametrize(
    "text, month",
    [
        ("ราคาแหล่ง West 4m/26 เทียบ 4M/25", (2026, 4)),
        ("ต.ค. 69 เทียบ ธ.ค. 68", (2026, 10)),
        ("October 26 และ 202512", (2026, 10)),
        ("สถานีปัจจุบัน เทียบสิ้นปีที่แล้ว", None),
        ("ข้อ 3.1.2 และ 1M แรก", None),
    ],
)
def test_latest_period_named_in_a_query(text, month):
    assert latest_mentioned(text) == (month[0] * 12 + month[1] if month else None)


def block(name: str, score: float) -> dict:
    return {
        "id": f"{name}-b1", "parent_id": None, "document_id": name, "chunk_type": "block", "content": "จำนวนสถานี",
        "title": name.split(".")[0], "filepath": f"{FOLDER}/{name}", "sheet": "ยอดขาย", "@search.reranker_score": score,
    }


async def test_retriever_answers_with_the_newest_report_first(registry, user):
    search = ScriptedSearch([block("202512.xlsx", 3.0), block("202605.xlsx", 2.0), block("202610.xlsx", 1.0)])
    result = await run(search, registry, user)
    assert [e.filepath.rsplit("/", 1)[1] for e in result.evidence] == ["202610.xlsx", "202605.xlsx", "202512.xlsx"]


async def test_agent_and_composer_see_the_period(registry, user):
    seed = [doc("202610.xlsx", score=1.0), doc("policy.pdf", score=0.5)]
    responses = FakeResponses(response(final(["@1"], notes="Active 243 สถานี ณ ต.ค. 69 [@1]")))
    result = await make(StubRetriever({QUERY: seed}), responses).run(CALL, registry.get("policy"), user)
    cards = json.loads(outputs(responses.calls[0])[0])["results"]
    assert cards[0]["period"] == "ต.ค. 2569 (2026-10)" and "period" not in cards[1]
    assert "งวดล่าสุด" in responses.calls[0]["instructions"]

    block_text = evidence_block(result.evidence)
    assert block_text.splitlines()[0].endswith("งวดตามชื่อไฟล์ ต.ค. 2569 (2026-10)")
    assert "งวดตามชื่อไฟล์" not in evidence_block([doc("policy.pdf")])
