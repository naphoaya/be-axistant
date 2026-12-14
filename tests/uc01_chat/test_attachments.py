"""Files attached to the chat: reading, choosing parts for a question, the API and the orchestrator."""

import io
import zipfile

import pytest
from werkzeug.datastructures import FileStorage

from backend.shared.models import ComposerOutput, OrchestratorResult, RoutePlan, SkillCall
from backend.uc01_chat import routes as uc01_routes
from backend.uc01_chat.attachments import AttachmentError, describe, read_file, select_parts
from backend.uc01_chat.router import AttachmentPlan
from tests.fakes import FakeLlm
from tests.shared.test_tasks import make_app
from tests.uc01_chat.test_documents import docx, p, pdf_with_pages
from tests.uc01_chat.test_orchestrator import StubSkill, build, doc

FONT = b"<< /F2 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >>"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def pdf(*pages: str) -> bytes:
    return pdf_with_pages([b"BT /F2 12 Tf 72 700 Td (%s) Tj ET" % t.encode() for t in pages], FONT)


def xlsx(rows_xml: str, hidden_sheet: bool = False, strings=("รายการ", "ค่า", "ค่าไฟ")) -> bytes:
    buffer = io.BytesIO()
    sheets = f'<sheet name="สรุป" sheetId="1" r:id="rId1"/>'
    if hidden_sheet:
        sheets += f'<sheet name="ซ่อน" sheetId="2" state="hidden" r:id="rId2"/>'
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", f'<workbook xmlns="{S}" xmlns:r="{R}"><sheets>{sheets}</sheets></workbook>')
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Target="/xl/worksheets/sheet2.xml"/>'
            "</Relationships>",
        )
        z.writestr("xl/sharedStrings.xml", f'<sst xmlns="{S}">' + "".join(f"<si><t>{s}</t></si>" for s in strings) + "</sst>")
        z.writestr(
            "xl/styles.xml",
            f'<styleSheet xmlns="{S}"><numFmts><numFmt numFmtId="164" formatCode="d/m/yyyy"/></numFmts>'
            '<cellXfs><xf numFmtId="0"/><xf numFmtId="164"/><xf numFmtId="4"/></cellXfs></styleSheet>',
        )
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{S}"><sheetData>{rows_xml}</sheetData></worksheet>')
        z.writestr("xl/worksheets/sheet2.xml", f'<worksheet xmlns="{S}"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>ลับ</t></is></c></row></sheetData></worksheet>')
    return buffer.getvalue()


SHEET = (
    '<row r="1"><c r="B1" t="s"><v>0</v></c><c r="C1" t="s"><v>1</v></c><c r="D1" t="inlineStr"><is><t>วันที่</t></is></c></row>'
    '<row r="2"><c r="B2" t="s"><v>2</v></c><c r="C2" s="2"><v>3.9800000000000004</v></c><c r="D2" s="1"><v>46005</v></c></row>'
    '<row r="3"><c r="B3" t="str"><f>A1</f><v>รวม|ทั้งหมด</v></c><c r="C3"><v>1250</v></c><c r="D3" t="b"><v>1</v></c></row>'
)


# Reading


def test_pdf_keeps_page_numbers_and_word_is_split_in_parts():
    read = read_file("รายงาน.pdf", pdf("first page", "", "third page"), 10_000)
    assert read.kind == "PDF" and read.pages == 3
    assert read.parts == [{"text": "first page", "page": 1}, {"text": "third page", "page": 3}]

    long_word = docx("".join(p(f"<w:t>paragraph {i} {'x' * 200}</w:t>") for i in range(40)))
    parts = read_file("memo.docx", long_word, 100_000).parts
    assert len(parts) > 2 and all(len(x["text"]) <= 3000 and "page" not in x for x in parts)
    assert parts[0]["text"].startswith("paragraph 0 ")


def test_excel_sheets_become_tables_with_dates_numbers_and_no_hidden_sheet():
    read = read_file("ค่าไฟ.xlsx", xlsx(SHEET, hidden_sheet=True), 10_000)
    assert read.kind == "Excel" and [x["sheet"] for x in read.parts] == ["สรุป"]
    assert read.parts[0]["text"] == (
        "| รายการ | ค่า | วันที่ |\n| --- | --- | --- |\n| ค่าไฟ | 3.98 | 2025-12-14 |\n| รวม\\|ทั้งหมด | 1250 | TRUE |"
    )
    assert describe({"name": "ค่าไฟ.xlsx", "kind": "Excel", "parts": read.parts}) == "ค่าไฟ.xlsx (Excel 1 ชีต)"


def test_long_sheets_repeat_the_header_in_every_part():
    rows = '<row r="1"><c r="A1" t="inlineStr"><is><t>เลขที่</t></is></c></row>' + "".join(
        f'<row r="{i}"><c r="A{i}"><v>{i * 1000003}</v></c></row>' for i in range(2, 600)
    )
    parts = read_file("big.xlsx", xlsx(rows), 100_000).parts
    assert len(parts) > 1 and all(x["text"].startswith("| เลขที่ |\n| --- |\n") for x in parts)


def test_csv_in_thai_windows_encoding_and_plain_text():
    data = "รายการ,ค่า\nค่าไฟ,3.98\n".encode("cp874")
    assert read_file("a.csv", data, 1000).parts == [{"text": "รายการ,ค่า\nค่าไฟ,3.98"}]
    assert read_file("note.md", "# หัวข้อ\nเนื้อหา".encode(), 1000).parts == [{"text": "# หัวข้อ\nเนื้อหา"}]


def test_a_file_longer_than_the_limit_keeps_the_start_and_says_so():
    read = read_file("long.txt", ("บรรทัด " * 50 + "\n").encode() * 200, 5000)
    assert read.truncated and read.chars <= 5000 and read.parts[0]["text"].startswith("บรรทัด")


@pytest.mark.parametrize(
    "name, data, status, text",
    [
        ("old.doc", b"\xd0\xcf\x11\xe0", 415, "รองรับเฉพาะไฟล์ PDF"),
        ("pic.png", b"\x89PNG", 415, "รองรับเฉพาะไฟล์ PDF"),
        ("empty.txt", b"", 400, "ว่างเปล่า"),
        ("scan.pdf", pdf_with_pages([b"q 100 0 0 100 0 0 cm Q"], FONT), 422, "ภาพสแกน"),
        ("fake.xlsx", b"not a zip", 422, "ไม่ใช่ Excel"),
    ],
)
def test_files_that_cannot_be_read_are_refused_with_a_message(name, data, status, text):
    with pytest.raises(AttachmentError) as error:
        read_file(name, data, 1000)
    assert error.value.status == status and text in str(error.value)


# Choosing parts


def stored(id_, name, texts, **extra):
    return {"id": id_, "name": name, "kind": "PDF", "pages": len(texts), "parts": [{"text": t, "page": i + 1} for i, t in enumerate(texts)], **extra}


def test_every_part_is_given_when_the_files_fit():
    files = [stored("ATT-1", "a.pdf", ["หน้าแรก", "หน้าสอง"]), stored("ATT-2", "b.pdf", ["อีกไฟล์"])]
    evidence, notes = select_parts(files, "สรุปไฟล์", 1000)
    assert [(e.id, e.title, e.page, e.source_type) for e in evidence] == [
        ("ATT-1#1", "a.pdf", "1", "attachment"),
        ("ATT-1#2", "a.pdf", "2", "attachment"),
        ("ATT-2#1", "b.pdf", "1", "attachment"),
    ]
    assert len(notes) == 1 and "a.pdf (PDF 2 หน้า), b.pdf (PDF 1 หน้า)" in notes[0]


def test_a_long_file_gives_its_first_page_and_the_pages_closest_to_the_question():
    pages = ["บทนำของรายงาน " * 20] + [f"เรื่องทั่วไปหน้า {i} " * 20 for i in range(2, 9)] + ["อัตราค่าไฟฟ้าผันแปร Ft งวดใหม่ " * 10]
    evidence, notes = select_parts([stored("ATT-1", "a.pdf", pages, truncated=True)], "ค่า Ft งวดใหม่เท่าไร", 700)
    assert [e.page for e in evidence] == ["1", "9"]
    assert "ส่วนที่ส่งมามีเฉพาะ หน้า 1, หน้า 9" in notes[1] and "เฉพาะช่วงต้นของไฟล์" in notes[2]


# API


async def upload(client, name, data):
    return await client.post("/attachments", files={"file": FileStorage(io.BytesIO(data), filename=name)})


class RecordingOrchestrator:
    def __init__(self):
        self.calls = []

    async def answer(self, question, history, user, attachments=None, attachment_notes=None):
        self.calls.append({"question": question, "attachments": attachments, "notes": attachment_notes})
        return OrchestratorResult(answer="ตอบจากไฟล์ [doc1]", intent="general")


@pytest.fixture
def attach_app(monkeypatch):
    orchestrator = RecordingOrchestrator()
    app, svc, container = make_app(orchestrator)
    return app, svc, container, orchestrator


async def test_upload_ask_and_follow_up_in_the_same_conversation(attach_app):
    app, svc, container, orchestrator = attach_app
    async with app.test_app():
        client = app.test_client()
        response = await upload(client, "C:\\เอกสาร\\รายงาน.pdf", pdf("Ft rate", "second"))
        assert response.status_code == 201
        file = await response.get_json()
        assert file["name"] == "รายงาน.pdf" and file["kind"] == "PDF" and file["pages"] == 2 and file["parts"] == 2
        assert file["description"] == "รายงาน.pdf (PDF 2 หน้า)" and file["conversation_id"] is None
        preview = await (await client.get(f"/attachments/{file['id']}")).get_json()
        assert preview["preview"] == "Ft rate\n\nsecond"

        # No text with the file asks for a summary, and the title names the file
        first = await (
            await client.post("/history/generate", json={"messages": [{"role": "user", "content": ""}], "attachments": [file["id"]]})
        ).get_json()
        cid = first["history_metadata"]["conversation_id"]
        assert first["history_metadata"]["title"] == "สรุปไฟล์ที่แนบ รายงาน.pdf"
        assert first["attachments"] == [{"id": file["id"], "name": "รายงาน.pdf", "kind": "PDF", "size": file["size"], "pages": 2}]
        call = orchestrator.calls[-1]
        assert call["question"] == "สรุปไฟล์ที่แนบ" and [e.id for e in call["attachments"]] == [f"{file['id']}#1", f"{file['id']}#2"]
        assert "รายงาน.pdf" in call["notes"][0]

        read = await (await client.post("/history/read", json={"conversation_id": cid})).get_json()
        assert read["messages"][0]["attachments"][0]["name"] == "รายงาน.pdf"
        assert "attachments" not in read["messages"][-1]
        assert (await (await client.get(f"/attachments/{file['id']}")).get_json())["conversation_id"] == cid

        # A later question in the conversation reads the file again, and a new file is added after it
        second_file = await (await upload(client, "ค่าไฟ.xlsx", xlsx(SHEET))).get_json()
        messages = [{"role": "user", "content": "สรุป"}, {"role": "assistant", "content": "ok"}, {"role": "user", "content": "เทียบกับไฟล์ Excel"}]
        await client.post("/history/generate", json={"messages": messages, "conversation_id": cid, "attachments": [second_file["id"]]})
        assert [e.extra["attachment_id"] for e in orchestrator.calls[-1]["attachments"]] == [file["id"], file["id"], second_file["id"]]
        await client.post("/history/generate", json={"messages": [*messages, {"role": "assistant", "content": "x"}, {"role": "user", "content": "แล้วหน้า 2"}], "conversation_id": cid})
        assert len(orchestrator.calls[-1]["attachments"]) == 3

        # Deleting the conversation deletes its files
        await client.delete("/history/delete", json={"conversation_id": cid})
        assert (await client.get(f"/attachments/{file['id']}")).status_code == 404
        assert not [d for d in container.items.values() if d["type"] == "attachment"]


async def test_ordinary_questions_still_call_the_orchestrator_without_attachments(attach_app):
    app, _, _, orchestrator = attach_app
    async with app.test_app():
        await app.test_client().post("/history/generate", json={"messages": [{"role": "user", "content": "ภาษีหัก ณ ที่จ่าย"}]})
        assert orchestrator.calls[-1]["attachments"] is None


async def test_conversation_without_history_reads_files_named_on_any_user_message(attach_app):
    app, _, _, orchestrator = attach_app
    async with app.test_app():
        client = app.test_client()
        a = await (await upload(client, "a.txt", "ไฟล์ A".encode())).get_json()
        b = await (await upload(client, "b.txt", "ไฟล์ B".encode())).get_json()
        messages = [
            {"role": "user", "content": "อ่านไฟล์", "attachments": [{"id": a["id"]}]},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "แล้วไฟล์นี้", "attachments": [b["id"]]},
        ]
        response = await client.post("/conversation", json={"messages": messages})
        assert response.status_code == 200
        assert [e.content for e in orchestrator.calls[-1]["attachments"]] == ["ไฟล์ B", "ไฟล์ A"]


async def test_upload_and_question_errors(attach_app):
    app, svc, container, _ = attach_app
    async with app.test_app():
        client = app.test_client()
        assert (await client.post("/attachments", files={})).status_code == 400
        refused = await upload(client, "a.doc", b"\xd0\xcf")
        assert refused.status_code == 415 and "รองรับเฉพาะ" in (await refused.get_json())["error"]
        svc.settings.attachment_max_bytes = 100_000
        too_big = await upload(client, "big.txt", b"x" * 100_001)
        assert too_big.status_code == 413 and (await too_big.get_json())["error"] == "ไฟล์ใหญ่เกิน 0.1 MB"

        missing = await client.post("/history/generate", json={"messages": [{"role": "user", "content": "q"}], "attachments": ["ATT-NONE"]})
        assert missing.status_code == 404 and (await missing.get_json())["error"] == "ไม่พบไฟล์แนบ ATT-NONE"
        ids = [(await (await upload(client, f"{i}.txt", b"x")).get_json())["id"] for i in range(6)]
        too_many = await client.post("/history/generate", json={"messages": [{"role": "user", "content": "q"}], "attachments": ids})
        assert too_many.status_code == 400 and "ไม่เกิน 5 ไฟล์" in (await too_many.get_json())["error"]
        assert not [d for d in container.items.values() if d["type"] == "conversation"]  # nothing saved

        deleted = await client.delete(f"/attachments/{ids[0]}")
        assert deleted.status_code == 200 and (await client.delete(f"/attachments/{ids[0]}")).status_code == 404


async def test_files_never_used_in_a_saved_chat_are_purged_on_the_next_upload(attach_app):
    app, svc, container, _ = attach_app
    async with app.test_app():
        client = app.test_client()
        old = await (await upload(client, "old.txt", b"old")).get_json()
        used = await (await upload(client, "used.txt", b"used")).get_json()
        await client.post("/history/generate", json={"messages": [{"role": "user", "content": "q"}], "attachments": [used["id"]]})
        for d in container.items.values():
            if d["type"] == "attachment":
                d["createdAt"] = "2026-01-01T00:00:00+00:00"
        await upload(client, "new.txt", b"new")
        names = sorted(d["name"] for d in container.items.values() if d["type"] == "attachment")
        assert names == ["new.txt", "used.txt"] and old["id"] not in str(container.items)


async def test_someone_elses_file_is_not_found(attach_app):
    app, svc, container, _ = attach_app
    async with app.test_app():
        client = app.test_client()
        file = await (await upload(client, "a.txt", b"secret")).get_json()
        for key, d in list(container.items.items()):
            if d["type"] == "attachment":
                container.items.pop(key)
                d["userId"] = "someone-else"
                container.items[("someone-else", d["id"])] = d
        assert (await client.get(f"/attachments/{file['id']}")).status_code == 404


@pytest.mark.parametrize("pk_path", ["/userId", "/conversation_id"])
async def test_attachments_work_with_either_partition_key(pk_path):
    orchestrator = RecordingOrchestrator()
    app, _, container = make_app(orchestrator, pk_path=pk_path)
    async with app.test_app():
        client = app.test_client()
        file = await (await upload(client, "a.txt", b"text")).get_json()
        first = await (await client.post("/history/generate", json={"messages": [{"role": "user", "content": "q"}], "attachments": [file["id"]]})).get_json()
        cid = first["history_metadata"]["conversation_id"]
        await client.post("/history/generate", json={"messages": [{"role": "user", "content": "q2"}], "conversation_id": cid})
        assert len(orchestrator.calls[-1]["attachments"]) == 1
        await client.delete("/history/delete", json={"conversation_id": cid})
        assert not [d for d in container.items.values() if d["type"] == "attachment"]


# Orchestrator


async def test_a_question_about_the_file_is_answered_from_it_without_skills(registry, user):
    llm = FakeLlm(
        {
            "AttachmentPlan": [AttachmentPlan(intent="out_of_scope")],
            "ComposerOutput": [ComposerOutput(answer="ไฟล์นี้สรุปค่า Ft [doc1]", sufficient=True)],
        }
    )
    skill = StubSkill()
    evidence, notes = select_parts([stored("ATT-1", "a.pdf", ["ค่า Ft 0.39 บาท"])], "สรุปไฟล์นี้", 1000)
    result = await build(registry, llm, {"knowledge": skill}).answer("สรุปไฟล์นี้", [], user, attachments=evidence, attachment_notes=notes)
    assert result.answer == "ไฟล์นี้สรุปค่า Ft [doc1]" and not result.fallback and skill.calls == []
    assert [(c.title, c.page, c.source_type) for c in result.citations] == [("a.pdf", "1", "attachment")]
    router_input = llm.calls[0][2][-1]["content"]
    assert "(ผู้ใช้แนบไฟล์: a.pdf)" in router_input
    composer_input = llm.calls[-1][2][-1]["content"]
    assert "[doc1] a.pdf" in composer_input and "ผู้ใช้แนบไฟล์ในบทสนทนานี้" in composer_input
    assert result.trace["attachments"] == 1


async def test_attachments_come_before_the_documents_a_skill_finds(registry, user):
    llm = FakeLlm(
        {
            "AttachmentPlan": [
                AttachmentPlan(intent="knowledge", skills=[SkillCall(skill_id="policy", query="ระเบียบ")])
            ],
            "ComposerOutput": [ComposerOutput(answer="ไฟล์ [doc1] ตรงกับระเบียบ [doc2]", sufficient=True)],
        }
    )
    evidence, notes = select_parts([stored("ATT-1", "a.pdf", ["ข้อความในไฟล์"])], "ตรงระเบียบไหม", 1000)
    result = await build(registry, llm, {"knowledge": StubSkill({"ระเบียบ": [doc("a")]})}).answer(
        "ตรงระเบียบไหม", [], user, attachments=evidence, attachment_notes=notes
    )
    assert [c.source_type for c in result.citations] == ["attachment", "document"]
    assert result.skills_used == ["policy"]
    assert "files_only" not in result.trace


async def test_the_router_may_answer_from_the_files_alone_without_searching(registry, user):
    llm = FakeLlm(
        {
            "AttachmentPlan": [
                AttachmentPlan(
                    intent="knowledge", files_only=True, skills=[SkillCall(skill_id="policy", query="ค่าไฟ")]
                )
            ],
            "ComposerOutput": [ComposerOutput(answer="ค่าไฟ 3.98 [doc1]", sufficient=True)],
        }
    )
    skill = StubSkill({"ค่าไฟ": [doc("a")]})
    evidence, notes = select_parts([stored("ATT-1", "ค่าไฟ.xlsx", ["ค่าไฟ 3.98"])], "ค่าไฟเท่าไร", 1000)
    result = await build(registry, llm, {"knowledge": skill}).answer(
        "ค่าไฟเท่าไร", [], user, attachments=evidence, attachment_notes=notes
    )
    assert skill.calls == [] and result.skills_used == [] and not result.fallback
    assert result.intent == "knowledge" and result.trace["files_only"] is True
    assert [c.source_type for c in result.citations] == ["attachment"]
    system, schema_model = llm.calls[0][1], llm.calls[0][3]
    assert schema_model == "AttachmentPlan" and "files_only = true เมื่อตอบได้จากไฟล์แนบอย่างเดียว" in system


async def test_when_the_files_are_not_enough_the_re_plan_still_searches(registry, user):
    llm = FakeLlm(
        {
            "AttachmentPlan": [
                AttachmentPlan(intent="knowledge", files_only=True),
                AttachmentPlan(intent="knowledge", skills=[SkillCall(skill_id="policy", query="ระเบียบค่าไฟ")]),
            ],
            "ComposerOutput": [
                ComposerOutput(answer="", sufficient=False, missing="ระเบียบค่าไฟ"),
                ComposerOutput(answer="ไฟล์ [doc1] ตรงกับระเบียบ [doc2]", sufficient=True),
            ],
        }
    )
    skill = StubSkill({"ระเบียบค่าไฟ": [doc("a")]})
    evidence, notes = select_parts([stored("ATT-1", "a.pdf", ["ค่าไฟ 3.98"])], "ตรงระเบียบไหม", 1000)
    result = await build(registry, llm, {"knowledge": skill}).answer(
        "ตรงระเบียบไหม", [], user, attachments=evidence, attachment_notes=notes
    )
    assert skill.calls and result.skills_used == ["policy"] and not result.fallback
    assert [c.source_type for c in result.citations] == ["attachment", "document"]
    assert [call[3] for call in llm.calls] == ["AttachmentPlan", "ComposerOutput", "AttachmentPlan", "ComposerOutput"]
