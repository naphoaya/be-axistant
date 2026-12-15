"""Answers the user asks to have as a Word or Excel file: the router or the UI asks for it, the composer
writes the file's content, the response offers the download and GET /history/export makes the file."""

import io
import re
import zipfile

from backend.shared.export import document_title, file_body, promote_headings
from backend.shared.models import ComposerOutput, RoutePlan, SkillCall
from backend.uc01_chat.composer import FILE_RULES, composer_system
from backend.uc01_chat.router import Router
from tests.fakes import FakeLlm
from tests.shared.test_tasks import StubOrchestrator, make_app
from tests.uc01_chat.test_orchestrator import StubSkill, build, doc

ALL_AGENTS = {"knowledge", "analytical", "external"}
EXCEL_QUESTION = "ทำรายการตรวจก่อนปิดงวดเป็น Excel"


def document_xml(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read("word/document.xml").decode("utf-8")


def paragraph_style(xml: str, text: str) -> str | None:
    for paragraph in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
        if text in paragraph:
            style = re.search(r'<w:pStyle w:val="(\w+)"', paragraph)
            return style.group(1) if style else None
    return None


def workbook_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return "".join(archive.read(n).decode("utf-8") for n in archive.namelist() if n.startswith("xl/"))


# Router and composer


async def test_router_passes_on_the_file_asked_for_and_plans_content_for_it(registry):
    llm = FakeLlm(
        {
            "RoutePlan": [
                RoutePlan(intent="knowledge", skills=[SkillCall(skill_id="policy", query="ปิดงวด")], file="xlsx"),
                RoutePlan(intent="chitchat", file="docx"),  # "ขอเป็น Word" after an answer is not small talk
                RoutePlan(intent="out_of_scope", file="docx"),
                RoutePlan(intent="knowledge", skills=[SkillCall(skill_id="policy", query="ระเบียบ")]),
            ]
        }
    )
    router = Router(llm, registry, max_skills=2)
    ask = dict(uc_code="UC-02", available_agents=ALL_AGENTS)
    excel = await router.plan(EXCEL_QUESTION, [], **ask)
    assert excel.file == "xlsx" and [c.skill_id for c in excel.skills] == ["policy"]
    word = await router.plan("ขอเป็น Word", [], **ask)
    assert word.file == "docx" and word.intent == "general" and [c.skill_id for c in word.skills] == ["general"]
    refused = await router.plan("เขียนนิยายเป็น Word", [], **ask)
    assert refused.intent == "out_of_scope" and refused.skills == []
    assert (await router.plan("ระเบียบคืออะไร", [], **ask)).file == "none"
    system = llm.calls[0][1]
    assert "9. file:" in system and "ไฟล์ที่ผู้ใช้แนบมาไม่ใช่ไฟล์ที่ขอ" in system
    assert "ให้ใช้ pptx" in system and "สรุป Presentation ที่เสนอต่อที่ประชุม คือ none" in system


def test_the_composer_is_told_how_to_write_the_file_only_when_one_is_asked_for():
    assert FILE_RULES["docx"] in composer_system(file_format="docx")
    assert "แต่ละหัวข้อ ## จะเป็นหนึ่งสไลด์" in composer_system(file_format="pptx")
    assert "ตาราง Markdown อย่างน้อยหนึ่งตาราง" in composer_system(file_format="xlsx")
    plain = composer_system()
    assert all(rule not in plain for rule in FILE_RULES.values())
    # A checklist leaves its result column blank instead of drawing check boxes
    assert all("ห้ามใส่อีโมจิหรือสัญลักษณ์ตกแต่ง เช่น ☐" in rule and "เว้นเซลล์ว่าง" in rule for rule in FILE_RULES.values())


# Orchestrator


async def test_a_sufficient_answer_comes_back_as_the_file_the_router_saw_asked_for(registry, user):
    llm = FakeLlm(
        {
            "RoutePlan": [RoutePlan(intent="knowledge", skills=[SkillCall(skill_id="policy", query="ปิดงวด")], file="xlsx")],
            "ComposerOutput": [ComposerOutput(answer="# รายการตรวจ\n\n| รายการ | อ้างอิง |\n|---|---|\n| กระทบยอด | [doc1] |", sufficient=True)],
        }
    )
    result = await build(registry, llm, {"knowledge": StubSkill({"ปิดงวด": [doc("a")]})}).answer(EXCEL_QUESTION, [], user)
    assert result.file == "xlsx" and not result.fallback and result.trace["file"] == "xlsx"
    composer_system_prompt = llm.calls[-1][1]
    assert "ผู้ใช้ขอผลลัพธ์เป็นไฟล์ Excel" in composer_system_prompt
    assert llm.calls[-1][2][-1]["content"].endswith("บรรทัดแรกเป็น # ชื่อเรื่อง แล้วตามด้วยตาราง")


async def test_the_ui_choice_wins_and_an_answer_without_evidence_is_not_offered_as_a_file(registry, user):
    llm = FakeLlm(
        {
            "RoutePlan": [
                RoutePlan(intent="knowledge", skills=[SkillCall(skill_id="policy", query="ระเบียบ")]),
                RoutePlan(intent="knowledge", skills=[SkillCall(skill_id="policy", query="ไม่มี")], file="docx"),
                RoutePlan(intent="knowledge", skills=[SkillCall(skill_id="policy", query="ไม่มีเลย")]),
            ],
            "ComposerOutput": [ComposerOutput(answer="# บันทึก\n\nเนื้อหา [doc1]", sufficient=True)],
        }
    )
    orchestrator = build(registry, llm, {"knowledge": StubSkill({"ระเบียบ": [doc("a")]})})
    chosen = await orchestrator.answer("ร่างบันทึกเรื่องระเบียบ", [], user, file_format="docx")
    assert chosen.file == "docx" and "ผู้ใช้ขอผลลัพธ์เป็นไฟล์ Word" in llm.calls[1][1]
    missing = await orchestrator.answer("ร่างบันทึกเรื่องที่ไม่มีในคลังเป็น Word", [], user)
    assert missing.fallback and missing.file is None  # nothing found, so nothing to put in a file


async def test_a_partial_answer_that_cites_evidence_is_still_offered_as_a_file(registry, user):
    llm = FakeLlm(
        {
            "RoutePlan": [
                RoutePlan(intent="knowledge", skills=[SkillCall(skill_id="policy", query="ค้างจ่าย")], file="docx"),
                RoutePlan(intent="knowledge", skills=[SkillCall(skill_id="policy", query="ค้างจ่ายทั่วไป")], file="docx"),
            ],
            "ComposerOutput": [
                ComposerOutput(answer="# เกณฑ์ค้างจ่าย\n\nค่าเช่าค้างจ่าย [doc1]", sufficient=False, missing="เกณฑ์ทั่วไป"),
                ComposerOutput(answer="# เกณฑ์ค้างจ่าย\n\nค่าเช่าค้างจ่าย [doc1]", sufficient=False, missing="เกณฑ์ทั่วไป"),
            ],
        }
    )
    result = await build(registry, llm, {"knowledge": StubSkill({"ค้างจ่าย": [doc("a")]})}).answer(
        "ร่างบันทึกเกณฑ์ค่าใช้จ่ายค้างจ่ายเป็น Word", [], user
    )
    assert result.fallback and result.file == "docx"
    assert "ข้อมูลที่ยังไม่พบ: เกณฑ์ทั่วไป" in result.answer and "ลองระบุรายละเอียดเพิ่ม" in result.answer
    body = file_body(result.answer)  # the file keeps what is missing, not the chat hint
    assert body.endswith("ข้อมูลที่ยังไม่พบ: เกณฑ์ทั่วไป") and "ลองระบุ" not in body


# Titles and the API


def test_the_title_of_a_file_is_its_first_heading():
    assert document_title("\n# บันทึก **ค่าไฟ** [doc1]\n\n## ส่วนที่ 1\nเนื้อหา") == ("บันทึก ค่าไฟ", "\n## ส่วนที่ 1\nเนื้อหา".lstrip("\n"))
    assert document_title("ย่อหน้าแรก\n# หัวข้อ") == ("", "ย่อหน้าแรก\n# หัวข้อ")
    assert document_title("#ไม่ใช่หัวข้อ\nข้อความ") == ("", "#ไม่ใช่หัวข้อ\nข้อความ")
    assert document_title("## สรุป ##\nข้อความ") == ("สรุป", "ข้อความ")
    assert file_body("# ก\n\nเนื้อหา") == "# ก\n\nเนื้อหา"
    assert promote_headings("## ข้อมูล\nก\n### ย่อย\n| #a |") == "# ข้อมูล\nก\n## ย่อย\n| #a |"
    assert promote_headings("# หนึ่ง\n## สอง") == "# หนึ่ง\n## สอง"
    assert file_body("ลองระบุรายละเอียดเพิ่ม เช่น งวด") == "ลองระบุรายละเอียดเพิ่ม เช่น งวด"  # nothing would be left


async def test_the_file_of_a_partial_answer_leaves_out_the_chat_hint():
    app, svc, container = make_app(StubOrchestrator())
    async with app.test_app():
        client = app.test_client()
        conversation = await svc.history.create_conversation("dev-user", "ค้างจ่าย")
        cid = conversation["id"]
        await svc.history.create_message("q", cid, "dev-user", {"role": "user", "content": "ร่างบันทึกเป็น Word"})
        content = "# เกณฑ์ค้างจ่าย\n\nค่าเช่าค้างจ่าย\n\nข้อมูลที่ยังไม่พบ: เกณฑ์ทั่วไป\n\nลองระบุรายละเอียดเพิ่ม เช่น ชื่อเอกสาร"
        await svc.history.create_message(
            "a", cid, "dev-user", {"role": "assistant", "content": content, "file": {"format": "docx", "name": "เกณฑ์ค้างจ่าย.docx"}}
        )
        response = await client.get(f"/history/export?conversation_id={cid}&message_id=a")
        assert response.status_code == 200 and "wordprocessingml" in response.headers["Content-Type"]
        xml = document_xml(await response.get_data())
        assert "เกณฑ์ทั่วไป" in xml and "ลองระบุ" not in xml and xml.count("เกณฑ์ค้างจ่าย") == 1


async def test_ask_for_a_file_download_it_and_read_it_back_from_history():
    stub = StubOrchestrator()
    app, svc, container = make_app(stub)
    async with app.test_app():
        client = app.test_client()
        response = await client.post("/history/generate", json={"messages": [{"role": "user", "content": EXCEL_QUESTION}]})
        data = await response.get_json()
        cid = data["history_metadata"]["conversation_id"]
        file = data["file"]
        assert file["format"] == "xlsx" and file["name"] == f"ร่างจากคำถาม {EXCEL_QUESTION}.xlsx"
        assert file["url"] == f"/history/export?conversation_id={cid}&message_id={data['id']}"
        assert stub.file_formats[-1] is None  # the stub, like the router, saw the request in the question

        read = await (await client.post("/history/read", json={"conversation_id": cid})).get_json()
        answer = read["messages"][-1]
        assert answer["file"] == {"format": "xlsx", "name": file["name"]}
        assert "file" not in read["messages"][0]

        # The file is the document: titled by its heading, without the question and date of an answer export
        excel = await client.get(file["url"])
        assert excel.status_code == 200 and "spreadsheetml" in excel.headers["Content-Type"]
        assert "filename*=UTF-8''" in excel.headers["Content-Disposition"]
        text = workbook_text(await excel.get_data())
        assert "ร่างจากคำถาม" in text and "3.98" in text and "คำถาม<" not in text and "วันที่ตอบ" not in text
        word = await client.get(file["url"] + "&format=docx")
        xml = document_xml(await word.get_data())
        assert "ร่างจากคำถาม" in xml and "สาระสำคัญ" in xml and "วันที่ตอบ" not in xml
        assert xml.count("ร่างจากคำถาม") == 1  # the heading became the title, not a heading in the body
        assert paragraph_style(xml, "สาระสำคัญ") == "Heading1"  # "## สาระสำคัญ" moved up under the title


async def test_the_ui_can_ask_for_a_file_and_a_wrong_value_is_refused_before_anything_is_saved():
    stub = StubOrchestrator()
    app, svc, container = make_app(stub)
    async with app.test_app():
        client = app.test_client()
        data = await (
            await client.post("/history/generate", json={"messages": [{"role": "user", "content": "ร่างบันทึก"}], "file": "Word"})
        ).get_json()
        assert stub.file_formats[-1] == "docx" and data["file"]["format"] == "docx" and data["file"]["name"].endswith(".docx")
        slides = await (
            await client.post("/history/generate", json={"messages": [{"role": "user", "content": "สรุปขั้นตอน"}], "file": "PowerPoint"})
        ).get_json()
        assert stub.file_formats[-1] == "pptx" and slides["file"]["name"].endswith(".pptx")
        deck = await client.get(slides["file"]["url"])
        assert deck.status_code == 200 and "presentationml" in deck.headers["Content-Type"]
        assert ".pptx" in deck.headers["Content-Disposition"]

        before = len(container.items)
        bad = await client.post("/history/generate", json={"messages": [{"role": "user", "content": "ร่าง"}], "file": "pdf"})
        assert bad.status_code == 400 and "docx xlsx หรือ pptx" in (await bad.get_json())["error"]
        assert len(container.items) == before

        # Without history there is no saved answer to download, so the file has no link
        plain = await (
            await client.post("/conversation", json={"messages": [{"role": "user", "content": EXCEL_QUESTION}]})
        ).get_json()
        assert plain["file"]["format"] == "xlsx" and "url" not in plain["file"]
        ordinary = await (await client.post("/conversation", json={"messages": [{"role": "user", "content": "ค่าไฟเท่าไร"}]})).get_json()
        assert "file" not in ordinary
