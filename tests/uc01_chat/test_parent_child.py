"""Parent-child retrieval of the knowledge skill (index layout of the axistant_ingest pipeline)."""

import json
from pathlib import Path

from backend.uc01_chat.composer import evidence_block
from backend.uc01_chat.knowledge import KnowledgeSkill
from backend.shared.models import Evidence, SkillCall
from backend.shared.settings import Settings

from tests.fakes import FakeLlm

ROOT = Path(__file__).resolve().parents[2]


class Results:
    def __init__(self, docs):
        self.docs = docs

    def __aiter__(self):
        async def gen():
            for d in self.docs:
                yield d

        return gen()


class ScriptedSearch:
    """Answers each search call with the next list of documents and records the arguments."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    async def search(self, **kwargs):
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return Results(response)


def settings(**overrides) -> Settings:
    return Settings(_env_file=None, uc_code="UC-02", **overrides)


def child(doc_id, parent_id, page, page_end, score, document_id="fa", **extra):
    return {
        "id": doc_id, "parent_id": parent_id, "document_id": document_id, "chunk_type": "child",
        "page": page, "page_end": page_end, "content": f"ข้อความย่อย {doc_id}", "title": "คู่มือ",
        "filepath": "UC-02/a.pdf", "@search.reranker_score": score, **extra,
    }


def parent(doc_id, page, page_end=None, kind="parent", document_id="fa", header=""):
    return {
        "id": doc_id, "parent_id": None, "document_id": document_id, "chunk_type": kind, "page": page,
        "page_end": page_end or page, "content": f"เนื้อหาเต็ม {doc_id}", "title": "คู่มือ",
        "filepath": "UC-02/a.pdf", "context_header": header,
    }


BLOCK = {
    "id": "fb-b0001", "parent_id": None, "document_id": "fb", "chunk_type": "block", "content": "ตาราง",
    "title": "NGV", "filepath": "UC-02/ngv.xlsx", "sheet": "Daughter", "cell": "A1:P11",
    "@search.reranker_score": 1.0,
}


async def run(search, registry, user, **overrides):
    skill = KnowledgeSkill(settings(**overrides), search, FakeLlm())
    return await skill.run(SkillCall(skill_id="policy", query="ขั้นตอนคำนวณ"), registry.get("policy"), user)


async def test_hits_are_answered_with_their_pages_and_topic_groups(registry, user):
    hits = [
        child("fa-p0003-c001", "fa-p0003", 3, 3, 3.1),
        BLOCK,
        child("fa-p0003-c000", "fa-p0003", 3, 3, 2.0),
        child("fa-g0005-0007-c002", "fa-g0005-0007", 5, 7, 1.5),
    ]
    parents = [
        parent("fa-p0003", 3, header="ค่า Ft > หลักเกณฑ์"),
        parent("fa-p0004", 4),
        parent("fa-p0005", 5),  # inside the topic group: left out
        parent("fa-g0005-0007", 5, 7, kind="topic_group"),
    ]
    search = ScriptedSearch(hits, parents)
    result = await run(search, registry, user)

    children_call, parents_call = search.calls
    assert children_call["filter"].endswith("and is_parent ne true") and "UC-02-9" in children_call["filter"]
    assert "parent_id" in children_call["select"] and "page_end" in children_call["select"]
    assert "UC-02-9" in parents_call["filter"] and parents_call["search_text"] == "*"
    assert "search.in(id, 'fa-p0003,fa-g0005-0007', ',')" in parents_call["filter"]
    assert "(document_id eq 'fa' and chunk_type eq 'parent' and page ge 4 and page le 5)" in parents_call["filter"]

    assert [(e.id, e.page, e.score) for e in result.evidence] == [
        ("fa-p0003", "3", 3.1),
        ("fa-p0004", "4", None),
        ("fa-g0005-0007", "5-7", 1.5),
        ("fb-b0001", None, 1.0),
    ]
    assert result.evidence[0].content == "[ค่า Ft > หลักเกณฑ์]\nเนื้อหาเต็ม fa-p0003"
    assert result.evidence[3].sheet == "Daughter" and result.evidence[3].content == "ตาราง"


async def test_missing_parents_and_failed_lookups_fall_back_to_the_children(registry, user):
    hits = [child("fa-p0009-c000", "fa-p0009", 9, 9, 2.0)]
    result = await run(ScriptedSearch(hits, []), registry, user)
    assert [(e.id, e.content) for e in result.evidence] == [("fa-p0009-c000", "ข้อความย่อย fa-p0009-c000")]
    result = await run(ScriptedSearch(hits, RuntimeError("search down")), registry, user)
    assert [e.id for e in result.evidence] == ["fa-p0009-c000"]


async def test_limits_and_switches(registry, user):
    hits = [child(f"f{n}-p0001-c000", f"f{n}-p0001", 1, 1, 5.0 - n, document_id=f"f{n}") for n in range(4)]
    parents = [parent(f"f{n}-p0001", 1, document_id=f"f{n}") for n in range(4)]
    search = ScriptedSearch(hits, parents)
    result = await run(search, registry, user, search_max_parents=2, search_expand_pages=0)
    assert [e.id for e in result.evidence] == ["f0-p0001", "f1-p0001"]
    assert "page ge" not in search.calls[1]["filter"]

    flat = ScriptedSearch([{"id": "old-1", "content": "x", "title": "t", "filepath": "p", "page": 2}])
    result = await run(flat, registry, user, search_parent_child=False)
    assert "is_parent" not in flat.calls[0]["filter"] and len(flat.calls) == 1
    assert [(e.id, e.page) for e in result.evidence] == [("old-1", "2")]


async def test_documents_without_parent_fields_are_used_as_they_are(registry, user):
    """Documents indexed before the parent-child layout have no is_parent: `ne true` still finds them."""
    legacy = {"id": "abc-0", "parent_id": "abc", "content": "ข้อความเดิม", "title": "t", "filepath": "p", "page": 1}
    search = ScriptedSearch([legacy], [])  # the old parent_id is the file id, no document has it as id
    result = await run(search, registry, user)
    assert [e.id for e in result.evidence] == ["abc-0"]


def test_index_has_the_parent_child_fields():
    index = json.loads((ROOT / "infra/search/idx-uc01.json").read_text(encoding="utf-8"))
    fields = {f["name"]: f for f in index["fields"]}
    s = settings()
    for name in (s.search_field_is_parent, s.search_field_parent_id, s.search_field_document_id, s.search_field_chunk_type,
                 s.search_field_page_end, s.search_field_context_header, s.search_field_chunk_no):
        assert name in fields
    for name in (s.search_field_is_parent, s.search_field_parent_id, s.search_field_document_id,
                 s.search_field_chunk_type, s.search_field_page):
        assert fields[name]["filterable"]


def test_long_evidence_is_cut_at_the_setting():
    ev = Evidence(id="1", skill_id="policy", source_type="document", title="t", content="ก" * 20000)
    assert evidence_block([ev], 12000).count("ก") == 12000
    assert settings().answer_evidence_max_chars == 12000
