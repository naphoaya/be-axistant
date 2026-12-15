import asyncio
import copy
import io
import json
import re
import uuid
import zipfile
from datetime import UTC, date, datetime

import openpyxl
import pytest
from azure.cosmos import exceptions

from app import create_app
from backend.shared.acl import StaticAclConfigStore
from backend.shared.auth.pis import PisClient
from backend.shared.export import ExportDocument, ExportSection, build, parse_markdown
from backend.shared.history.cosmosdbservice import CosmosConversationClient
from backend.shared.models import Citation, OrchestratorResult
from backend.shared.services import Services
from backend.shared.settings import Settings
from backend.shared.tasks.runner import Scheduler, changed_since, compose_question
from backend.shared.tasks.schedule import Schedule, describe, thai_date
from backend.shared.tasks.store import TaskConflict
from tests.conftest import DEV_ACL_PATH

CONDITION = re.compile(r"c\.(\w+)\s*(=|<=|>=)\s*(@\w+|'[^']*'|true|false)")
DEFINED = re.compile(r"(NOT )?IS_DEFINED\(c\.(\w+)\)")
CONTAINS = re.compile(r"CONTAINS\(c\.(\w+), (@\w+), true\)")


class SqlContainer:
    """A Cosmos container fake that evaluates the simple queries of the history and task stores
    (AND of "c.field = value", "c.field <= value", "c.field >= value", [NOT] IS_DEFINED(c.field) or
    CONTAINS(c.field, @value, true), ORDER BY, OFFSET/LIMIT and SELECT VALUE COUNT(1))
    and checks ETags."""

    def __init__(self, pk_path: str = "/userId"):
        self.pk_field = pk_path.lstrip("/")
        self.pk_path = pk_path
        self.items: dict[tuple[str, str], dict] = {}

    async def read(self):
        return {"id": "conversations", "partitionKey": {"paths": [self.pk_path]}}

    def _store(self, doc):
        doc = copy.deepcopy(doc)
        doc["_etag"] = uuid.uuid4().hex
        self.items[(doc[self.pk_field], doc["id"])] = doc
        return copy.deepcopy(doc)

    async def create_item(self, body):
        if (body[self.pk_field], body["id"]) in self.items:
            raise exceptions.CosmosResourceExistsError(message="exists")
        return self._store(body)

    async def upsert_item(self, body):
        return self._store(body)

    async def replace_item(self, item, body, etag=None, match_condition=None):
        key = (body[self.pk_field], item)
        if key not in self.items:
            raise exceptions.CosmosResourceNotFoundError(message="not found")
        if etag is not None and self.items[key]["_etag"] != etag:
            raise exceptions.CosmosAccessConditionFailedError(message="etag")
        return self._store(body)

    async def read_item(self, item, partition_key):
        if (partition_key, item) not in self.items:
            raise exceptions.CosmosResourceNotFoundError(message="not found")
        return copy.deepcopy(self.items[(partition_key, item)])

    async def delete_item(self, item, partition_key):
        if self.items.pop((partition_key, item), None) is None:
            raise exceptions.CosmosResourceNotFoundError(message="not found")

    def query_items(self, query, parameters, partition_key=None):
        params = {p["name"]: p["value"] for p in parameters}
        where = query.split(" WHERE ", 1)[1].split(" ORDER BY ")[0].split(" OFFSET ")[0]
        docs = [copy.deepcopy(d) for (pk, _), d in self.items.items() if partition_key is None or pk == partition_key]
        for field, op, raw in CONDITION.findall(where):
            value = params[raw] if raw.startswith("@") else {"true": True, "false": False}.get(raw, raw.strip("'"))
            if op == "=":
                docs = [d for d in docs if d.get(field) == value]
            elif op == ">=":
                docs = [d for d in docs if d.get(field) is not None and d[field] >= value]
            else:
                docs = [d for d in docs if d.get(field) is not None and d[field] <= value]
        for negated, field in DEFINED.findall(where):
            docs = [d for d in docs if (field in d) != bool(negated)]
        for field, raw in CONTAINS.findall(where):
            docs = [d for d in docs if params[raw].casefold() in (d.get(field) or "").casefold()]
        if query.startswith("SELECT VALUE COUNT(1)"):
            docs = [len(docs)]
        order = re.search(r"ORDER BY c\.(\w+) (ASC|DESC)", query)
        if order:
            docs.sort(key=lambda d: d[order.group(1)], reverse=order.group(2) == "DESC")
        if "@offset" in params:
            docs = docs[params["@offset"] : params["@offset"] + params["@limit"]]

        async def gen():
            for d in docs:
                yield d

        return gen()


class StubOrchestrator:
    def __init__(self, answer=None, delay: float = 0):
        self.questions = []
        self.users = []
        self.file_formats = []
        self.delay = delay
        self.answer_text = answer or (
            "## สรุป\nค่าไฟงวดใหม่เฉลี่ย 3.98 บาทต่อหน่วย [doc1]\n\n"
            "| รายการ | ค่า |\n|---|---|\n| ค่าไฟเฉลี่ย | 3.98 |\n| ปริมาณ | 1,250 |\n"
        )

    async def answer(self, question, history, user, attachments=None, attachment_notes=None, file_format=None):
        self.questions.append(question)
        self.users.append(user)
        self.file_formats.append(file_format)
        if self.delay:
            await asyncio.sleep(self.delay)
        asked = {"เป็น Excel": "xlsx", "เป็น Word": "docx", "เป็น PowerPoint": "pptx", "ทำสไลด์": "pptx"}
        wanted = file_format or next((fmt for words, fmt in asked.items() if words in question), None)
        if wanted:  # the fake test server writes a small document when a file is asked for
            return OrchestratorResult(
                answer=f"# ร่างจากคำถาม {question[:40]}\n\n## สาระสำคัญ\n\n| รายการ | ค่า |\n|---|---|\n| ค่าไฟ | 3.98 |\n\nตามระเบียบ [doc1]",
                citations=[Citation(title="ระเบียบตัวอย่าง.pdf", content="ค่าไฟ 3.98", page="1", chunk_id="c1")],
                intent="knowledge",
                file=wanted,
            )
        if attachments:  # the fake test server answers from the first part of an attached file
            first = attachments[0]
            return OrchestratorResult(
                answer=f"สรุปจากไฟล์แนบ {first.title}: {first.content[:120]} [doc1]",
                citations=[
                    Citation(title=first.title, content=first.content, page=first.page, sheet=first.sheet,
                             chunk_id=first.id, source_type="attachment")
                ],
                intent="general",
            )
        return OrchestratorResult(
            answer=self.answer_text,
            citations=[Citation(title="มติ กกพ.", filepath="UC-02-9/มติ.pdf", page="3")],
            intent="knowledge",
        )


def make_app(orchestrator=None, pk_path="/userId", **overrides):
    values = dict(uc_code="UC-02", auth_mode="none", dev_department_code="20101234", scheduler_enabled=False)
    settings = Settings(_env_file=None, **{**values, **overrides})
    container = SqlContainer(pk_path)
    services = Services(
        settings=settings,
        orchestrator=orchestrator or StubOrchestrator(),
        acl_store=StaticAclConfigStore.from_file(DEV_ACL_PATH),
        pis=PisClient(settings),
        history=CosmosConversationClient(container),
    )
    return create_app(settings, prebuilt=services), services, container


NEW_TASK = {
    "name": "สรุปข่าวค่าไฟรายสัปดาห์",
    "instruction": "สรุปมติภาครัฐและข่าวที่เกี่ยวข้องกับค่าไฟฟ้าในช่วง 7 วันที่ผ่านมา",
    "schedule": {"frequency": "weekly", "weekdays": [0], "time": "08:00"},
}


# Schedule

def utc(*args):
    return datetime(*args, tzinfo=UTC)


def test_weekly_runs_on_monday_morning_thai_time():
    schedule = Schedule()  # D-05 default: every Monday 08:00
    sunday_noon = utc(2026, 12, 13, 5)
    assert schedule.next_run(sunday_noon) == utc(2026, 12, 14, 1)  # Monday 08:00 Asia/Bangkok
    assert schedule.next_runs(sunday_noon, 2) == [utc(2026, 12, 14, 1), utc(2026, 12, 21, 1)]
    assert describe(schedule) == "ทุกวันจันทร์ เวลา 08:00 น."


def test_monthly_last_day_and_short_months():
    after = utc(2027, 1, 31, 12)
    assert Schedule(frequency="monthly", day="last", time="09:00").next_run(after) == utc(2027, 2, 28, 2)
    assert Schedule(frequency="monthly", day="31", time="09:00").next_run(after) == utc(2027, 2, 28, 2)
    assert Schedule(frequency="monthly", day="1", time="00:30").next_run(utc(2026, 12, 31, 17, 0)) == utc(2026, 12, 31, 17, 30)


def test_quarterly_runs_in_the_month_after_each_quarter():
    runs = Schedule(frequency="quarterly", day="14", time="09:00").next_runs(utc(2026, 12, 13), 3)
    assert [r.date() for r in runs] == [date(2027, 1, 14), date(2027, 4, 14), date(2027, 7, 14)]


def test_holiday_skip_moves_to_the_next_working_day():
    schedule = Schedule(frequency="monthly", day="1", time="09:00", holiday="skip")
    # 1 May 2027 is a Saturday
    assert schedule.next_run(utc(2027, 4, 15)) == utc(2027, 5, 3, 2)
    assert schedule.next_run(utc(2027, 4, 15), frozenset({date(2027, 5, 3)})) == utc(2027, 5, 4, 2)
    assert Schedule(frequency="monthly", day="1", time="09:00").next_run(utc(2027, 4, 15)) == utc(2027, 5, 1, 2)


def test_every_n_days_counts_from_the_start_date():
    schedule = Schedule(frequency="every_n_days", interval_days=3, start_date=date(2026, 12, 10), time="07:00")
    assert [r.date() for r in schedule.next_runs(utc(2026, 12, 12, 23), 3)] == [date(2026, 12, 13), date(2026, 12, 16), date(2026, 12, 19)]


@pytest.mark.parametrize(
    "values", [{"time": "8:00"}, {"time": "24:00"}, {"weekdays": [7]}, {"day": "32"}, {"frequency": "weekly", "weekdays": []}]
)
def test_bad_schedules_are_refused(values):
    with pytest.raises(ValueError):
        Schedule(**values)


def test_question_carries_the_run_date_and_period():
    task = {"instruction": "สรุปข่าวค่าไฟ", "document_scope": "changed", "output": "excel"}
    question = compose_question(task, utc(2026, 12, 14, 1), utc(2026, 12, 7, 1))
    assert "14 ธันวาคม 2569" in question
    assert "ตั้งแต่ 7 ธันวาคม 2569 เวลา 08:00 น. ถึง 14 ธันวาคม 2569 เวลา 08:00 น." in question
    assert "ตาราง" in question
    assert thai_date(utc(2026, 12, 31, 17)) == "1 มกราคม 2570"
    slides = compose_question({**task, "output": "powerpoint"}, utc(2026, 12, 14, 1), None)
    assert "ทำเป็นสไลด์" in slides and "ตาราง" not in slides


def test_changed_period_is_at_least_one_schedule_period():
    task = {"schedule": Schedule().model_dump(mode="json"), "last_success_at": None}
    now = utc(2026, 12, 14, 1)
    assert changed_since(task, now) == utc(2026, 12, 7, 1)  # weekly: 7 days
    task["last_success_at"] = "2026-12-14T00:55:00+00:00"  # run by hand a few minutes earlier
    assert changed_since(task, now) == utc(2026, 12, 7, 1)
    task["last_success_at"] = "2026-11-30T01:00:00+00:00"  # missed runs while the app slept
    assert changed_since(task, now) == utc(2026, 11, 30, 1)
    daily = {"schedule": Schedule(frequency="daily").model_dump(mode="json")}
    assert changed_since(daily, now) == utc(2026, 12, 13, 1)


# Export

def test_markdown_blocks():
    blocks = parse_markdown("# หัวข้อ\nย่อหน้า\nต่อ\n\n- ก\n  - ข\n1. หนึ่ง\n2. สอง\n\n| a | b |\n|---|---|\n| 1 | 2 |")
    assert [b.kind for b in blocks] == ["heading", "paragraph", "bullet", "bullet", "number", "number", "table"]
    assert blocks[1].text == "ย่อหน้า ต่อ" and blocks[3].level == 1
    assert blocks[6].header == ["a", "b"] and blocks[6].rows == [["1", "2"]]


def test_docx_has_text_sources_and_metadata():
    document = ExportDocument(title="สรุปข่าว", answer="ค่าไฟ **3.98** บาท [doc1]", details=[("คำสั่งงาน", "สรุป")], citations=[{"title": "มติ", "page": "3"}])
    file = build(document, "docx", 'ผล/รอบ:1  งาน: ก')
    assert file.name == "ผล รอบ 1 งาน ก.docx" and file.content_type.endswith("wordprocessingml.document")
    with zipfile.ZipFile(io.BytesIO(file.data)) as z:
        xml = z.read("word/document.xml").decode()
        core = z.read("docProps/core.xml").decode()
    assert "3.98" in xml and "[1]" in xml and "[doc1]" not in xml and "แหล่งอ้างอิง" in xml and "หน้า 3" in xml
    assert "<dc:creator>Metro Systems</dc:creator>" in core and "<cp:lastModifiedBy>Metro Systems</cp:lastModifiedBy>" in core


def test_docx_report_has_a_heading_and_sources_per_section_and_restarts_numbering():
    sections = [
        ExportSection("รอบ 1: 7 ธันวาคม", "1. ก [doc1]\n2. ข", citations=[{"title": "เอกสารแรก"}], short="รอบ 1"),
        ExportSection("รอบ 2: 14 ธันวาคม", "## สรุป\n1. ค [doc1]", details=[("ช่วงข้อมูล", "7 ถึง 14")], citations=[{"title": "เอกสารที่สอง"}], short="รอบ 2"),
    ]
    file = build(ExportDocument(title="สรุปข่าว", details=[("คำสั่งงาน", "สรุป")], sections=sections), "docx", "รายงาน")
    with zipfile.ZipFile(io.BytesIO(file.data)) as z:
        xml = z.read("word/document.xml").decode()
        numbering = z.read("word/numbering.xml").decode()
    assert xml.index("รอบ 1: 7 ธันวาคม") < xml.index("เอกสารแรก") < xml.index("รอบ 2: 14 ธันวาคม") < xml.index("เอกสารที่สอง")
    assert xml.count(">แหล่งอ้างอิง<") == 2 and "ผลลัพธ์" not in xml and "ช่วงข้อมูล" in xml
    assert '<w:numId w:val="2"/>' in xml and '<w:numId w:val="3"/>' in xml  # each section's list starts at 1
    assert numbering.count("<w:startOverride") == 2


def test_xlsx_report_names_tables_by_section_and_lists_sources_with_the_section():
    table = "| รายการ | ค่า |\n|---|---|\n| ค่าไฟ | 3.98 [doc1] |"
    sections = [
        ExportSection("รอบ 1: 7 ธันวาคม", f"สรุป\n\n{table}", citations=[{"title": "มติ"}], short="รอบ 1"),
        ExportSection("รอบ 2: 14 ธันวาคม", f"สรุปใหม่\n\n{table}", citations=[{"title": "ข่าว"}, {"title": "มติ"}], short="รอบ 2"),
    ]
    file = build(ExportDocument(title="สรุปข่าว", sections=sections, section_label="รอบ"), "xlsx", "รายงาน")
    book = openpyxl.load_workbook(io.BytesIO(file.data))
    assert book.sheetnames == ["ผลลัพธ์", "รอบ 1 ตาราง 1", "รอบ 2 ตาราง 1", "แหล่งอ้างอิง"]
    result = [[c.value for c in row] for row in book["ผลลัพธ์"].iter_rows()]
    assert ["รอบ 1", "รอบ 1: 7 ธันวาคม"] in result and ["รอบ 2", "รอบ 2: 14 ธันวาคม"] in result
    assert [None, "ตารางอยู่ในชีต รอบ 2 ตาราง 1"] in result
    assert book["รอบ 2 ตาราง 1"]["B2"].value == 3.98 and "แถวของรอบ 2" in book["รอบ 2 ตาราง 1"]["A4"].value
    sources = [[c.value for c in row] for row in book["แหล่งอ้างอิง"].iter_rows()]
    assert [r[:3] for r in sources] == [["รอบ", "ลำดับ", "เอกสาร"], ["รอบ 1", 1, "มติ"], ["รอบ 2", 1, "ข่าว"], ["รอบ 2", 2, "มติ"]]


def test_xlsx_puts_tables_on_their_own_sheet_with_numbers():
    answer = "สรุป [doc1]\n\n| รายการ | ค่า | สัดส่วน | รหัส |\n|---|---|---|---|\n| ก | 1,250.50 | 12.5% | 0012 |\n| ข | 2569 | - | x [doc1] |"
    file = build(ExportDocument(title="ผล", answer=answer, citations=[{"title": "มติ", "url": "https://example.com/a"}]), "xlsx", "ผล")
    book = openpyxl.load_workbook(io.BytesIO(file.data))
    assert book.sheetnames == ["ผลลัพธ์", "ตาราง 1", "แหล่งอ้างอิง"]
    table = book["ตาราง 1"]
    assert [c.value for c in table[2]] == ["ก", 1250.5, 0.125, "0012"]
    assert [c.value for c in table[3]] == ["ข", 2569, "-", "x [1]"]
    assert table.freeze_panes == "A2" and table.auto_filter.ref == "A1:D3"
    assert book["แหล่งอ้างอิง"]["E2"].value == "https://example.com/a"
    assert book.properties.creator == "Metro Systems" and book.properties.lastModifiedBy == "Metro Systems"


def test_xlsx_numbers_keep_decimals_and_move_citation_marks_below_the_table():
    answer = "| แหล่ง | 4M/26 | 4M/25 |\n|---|---:|---:|\n| Arthit | 7.9590 | 8.0551 [doc1] |\n| LNG | 11.6255 [doc2] | 12.4 [doc1] |\n| อื่น | ไม่มีข้อมูล [doc1] | 0 |"
    file = build(ExportDocument(title="ราคา", answer=answer, citations=[{"title": "a"}, {"title": "b"}]), "xlsx", "ราคา")
    table = openpyxl.load_workbook(io.BytesIO(file.data))["ตาราง 1"]
    assert [c.value for c in table[2]] == ["Arthit", 7.959, 8.0551]
    assert table["B2"].number_format == "#,##0.0000" and table["C3"].number_format == "#,##0.0"
    assert [c.value for c in table[4]] == ["อื่น", "ไม่มีข้อมูล [1]", 0]
    assert table["A6"].value == "ตัวเลขในตารางนี้อ้างอิง [1] [2] ดูชีต แหล่งอ้างอิง"
    assert table.auto_filter.ref == "A1:C4"
    assert not table["A2"].font.b


def test_docx_table_columns_follow_markdown_alignment_and_numbers_go_right():
    from backend.shared.export import parse_markdown
    answer = "| แหล่ง | ราคา | หมายเหตุ | จำนวน |\n|---|---:|:---:|---|\n| **EAST** | **5.6589** [doc1] | ก | 1,200 |\n| LNG | ไม่มีข้อมูล | ข | 12.5% [doc2] |"
    assert parse_markdown(answer)[0].align == ["", "right", "center", ""]
    xml = zipfile.ZipFile(io.BytesIO(build(ExportDocument(title="t", answer=answer, citations=[{"title": "a"}]), "docx", "t").data)).read("word/document.xml").decode()
    table, sources = xml.split("<w:tbl>")[1], xml.split("<w:tbl>")[2]
    cells = re.findall(r"<w:tc>.*?</w:tc>", table)
    jc = [re.search(r'<w:jc w:val="(\w+)"/>', c).group(1) if "<w:jc" in c else "left" for c in cells]
    assert jc == ["left", "right", "center", "right"] * 3  # header row plus two rows
    assert "<w:jc" not in sources  # the sources table stays left-aligned


def test_docx_tables_keep_fixed_widths_that_fit_the_page():
    long = "ตรวจสอบรายการปรับปรุงและประมาณการเจ้าหนี้และค่าใช้จ่าย เช่น ค่าใช้จ่ายประมาณการ บัญชีจ่ายล่วงหน้า และการโอนบัญชี GR/IR"
    answer = f"| ตรวจ | รายการตรวจ | หน่วยงาน | แหล่งอ้างอิง |\n|---|---|---|---|\n| ☐ | {long} | ส่วนบัญชีเจ้าหนี้ ธุรกิจก๊าซธรรมชาติ และสำนักงานใหญ่ | [doc1] [doc2] |"
    citations = [{"title": "คู่มือปิดงวด", "page": "3"}, {"title": "a", "url": "https://example.com/" + "x" * 150}]
    xml = zipfile.ZipFile(io.BytesIO(build(ExportDocument(title="t", answer=answer, citations=citations), "docx", "t").data)).read("word/document.xml").decode()
    tables = xml.split("<w:tbl>")[1:]
    assert len(tables) == 2
    for table in tables:
        grid = [int(w) for w in re.findall(r'<w:gridCol w:w="(\d+)"/>', table)]
        assert sum(grid) == 9638 and '<w:tblW w:w="9638" w:type="dxa"/>' in table and '<w:tblLayout w:type="fixed"/>' in table
        first_row = re.search(r"<w:tr>.*?</w:tr>", table).group()
        assert [int(w) for w in re.findall(r'<w:tcW w:w="(\d+)"', first_row)] == grid
    check, item, unit, refs = [int(w) for w in re.findall(r'<w:gridCol w:w="(\d+)"/>', tables[0])]
    assert check < refs < unit < item  # the long text gets the room, the check box column stays narrow
    assert check >= 260 + 110 * 4  # still wide enough for the header "ตรวจ" on one line


def test_short_tables_fill_the_page_and_number_columns_stay_narrow():
    from backend.shared.export import table_widths
    number, title, where, link = table_widths(["ลำดับ", "เอกสาร", "ตำแหน่ง", "ลิงก์"], [["1", "FD บัญชี", "หน้า 12-14", ""], ["12", "มติ ครม.", "หน้า 3", ""]])
    assert number + title + where + link == 9638 and number < 1000 and link < 1000
    assert 3000 < title < where  # the two text columns share the room by size
    widths = table_widths(["ชื่อ", "ราคา"], [["ค่าไฟ", "3.98"], ["ค่าน้ำ", "1,250.50"]])
    assert sum(widths) == 9638 and widths[1] < 1500
    assert table_widths(["ปี", "ค่า"], [["2569", "3.98"]]) == [4819, 4819]  # only numbers: in proportion
    assert table_widths(["ก"], [["ข"]]) == [9638]


def test_xlsx_sheets_print_one_page_wide():
    answer = "สรุป [doc1]\n\n| รายการ | ค่า |\n|---|---|\n| ก | 1 |"
    book = openpyxl.load_workbook(io.BytesIO(build(ExportDocument(title="ผล", answer=answer, citations=[{"title": "มติ"}]), "xlsx", "ผล").data))
    for sheet in book.worksheets:
        assert sheet.sheet_properties.pageSetUpPr.fitToPage
        assert sheet.page_setup.fitToWidth == 1 and sheet.page_setup.fitToHeight == 0 and sheet.page_setup.orientation == "landscape"


def test_xlsx_keeps_bold_group_rows_bold():
    answer = "| กลุ่ม | ราคา |\n|---|---:|\n| **EAST** | **5.6589** [doc1] |\n| Arthit | 7.9590 |"
    table = openpyxl.load_workbook(io.BytesIO(build(ExportDocument(title="t", answer=answer), "xlsx", "t").data))["ตาราง 1"]
    assert [c.value for c in table[2]] == ["EAST", 5.6589] and table["A2"].font.b and table["B2"].font.b
    assert table["B2"].number_format == "#,##0.0000" and not table["A3"].font.b


# API

async def test_task_lifecycle_runs_posts_to_chat_and_exports():
    app, svc, _ = make_app()
    async with app.test_app():
        client = app.test_client()
        response = await client.post("/tasks", json=NEW_TASK)
        assert response.status_code == 201
        task = await response.get_json()
        assert task["id"].startswith("TSK-") and task["status"] == "active" and task["next_run_at"]
        assert task["schedule_text"] == "ทุกวันจันทร์ เวลา 08:00 น." and "owner" not in task

        listed = await (await client.get("/tasks")).get_json()
        assert [t["id"] for t in listed["tasks"]] == [task["id"]]

        response = await client.post(f"/tasks/{task['id']}/run")
        assert response.status_code == 202
        run = await response.get_json()
        await svc.tasks.wait()

        detail = await (await client.get(f"/tasks/{task['id']}")).get_json()
        assert detail["last_run"]["ok"] is True and detail["chat_conversation_id"]
        assert detail["runs"][0]["status"] == "succeeded" and "answer" not in detail["runs"][0]
        full = await (await client.get(f"/tasks/{task['id']}/runs/{run['id']}")).get_json()
        assert "3.98" in full["answer"] and full["citations"][0]["page"] == "3"
        assert "สรุปมติภาครัฐ" in full["question"] and full["period_start"]

        chat = await (await client.post("/history/read", json={"conversation_id": detail["chat_conversation_id"]})).get_json()
        assert [m["role"] for m in chat["messages"]] == ["user", "tool", "assistant"]
        conversations = await (await client.get("/history/list")).get_json()
        assert conversations[0]["title"].startswith("งานตั้งเวลา: ")

        for fmt, kind in (("docx", "wordprocessingml"), ("xlsx", "spreadsheetml"), ("pptx", "presentationml")):
            response = await client.get(full["downloads"][fmt])
            assert response.status_code == 200 and kind in response.headers["Content-Type"]
            assert f".{fmt}" in response.headers["Content-Disposition"]
            assert zipfile.is_zipfile(io.BytesIO(await response.get_data()))

        notes = await (await client.get("/tasks/notifications")).get_json()
        assert notes["unread"] == 1 and notes["notifications"][0]["message"].endswith("ทำงานสำเร็จ")
        assert (await (await client.post("/tasks/notifications/read", json={})).get_json())["marked"] == 1
        assert (await (await client.get("/tasks/notifications")).get_json())["unread"] == 0


async def test_task_conversations_are_listed_apart_from_chats():
    app, svc, _ = make_app()
    async with app.test_app():
        client = app.test_client()
        chat = await svc.history.create_conversation("dev-user", "ค่าไฟ")
        task = await (await client.post("/tasks", json=NEW_TASK)).get_json()
        await client.post(f"/tasks/{task['id']}/run")
        await svc.tasks.wait()
        conversation_id = (await (await client.get(f"/tasks/{task['id']}")).get_json())["chat_conversation_id"]

        everything = await (await client.get("/history/list")).get_json()
        assert {c["id"] for c in everything} == {chat["id"], conversation_id}
        chats = await (await client.get("/history/list?kind=chat")).get_json()
        assert [c["id"] for c in chats] == [chat["id"]]
        scheduled = await (await client.get("/history/list?kind=task")).get_json()
        assert [(c["id"], c["task_id"]) for c in scheduled] == [(conversation_id, task["id"])]
        assert (await client.get("/history/list?kind=other")).status_code == 400


async def test_a_task_conversation_made_before_task_id_gets_it_on_the_next_run():
    app, svc, _ = make_app()
    async with app.test_app():
        client = app.test_client()
        task = await (await client.post("/tasks", json=NEW_TASK)).get_json()
        old = await svc.history.create_conversation("dev-user", f"งานตั้งเวลา: {task['name']}")
        stored = await svc.tasks.store.get_task("dev-user", task["id"])
        stored["chat_conversation_id"] = old["id"]
        await svc.tasks.store.replace_task(stored)
        assert [c["id"] for c in await (await client.get("/history/list?kind=chat")).get_json()] == [old["id"]]

        await client.post(f"/tasks/{task['id']}/run")
        await svc.tasks.wait()
        scheduled = await (await client.get("/history/list?kind=task")).get_json()
        assert [(c["id"], c["task_id"]) for c in scheduled] == [(old["id"], task["id"])]
        assert await (await client.get("/history/list?kind=chat")).get_json() == []
        chat = await (await client.post("/history/read", json={"conversation_id": old["id"]})).get_json()
        assert [m["role"] for m in chat["messages"]] == ["user", "tool", "assistant"]


async def test_report_has_every_successful_run_oldest_first_in_the_chosen_format():
    orchestrator = StubOrchestrator()
    app, svc, _ = make_app(orchestrator)
    async with app.test_app():
        client = app.test_client()
        task = await (await client.post("/tasks", json=NEW_TASK)).get_json()
        assert task["output"] == "chat" and task["export"] == {"format": "docx", "url": f"/tasks/{task['id']}/export"}
        response = await client.get(task["export"]["url"])
        assert response.status_code == 409 and "ยังไม่มีรอบ" in (await response.get_json())["error"]
        for text in ("คำตอบรอบแรก", "คำตอบรอบที่สอง"):
            orchestrator.answer_text = f"{text} [doc1]\n\n| รายการ | ค่า |\n|---|---|\n| ค่าไฟ | 3.98 |"
            await client.post(f"/tasks/{task['id']}/run")
            await svc.tasks.wait()

        response = await client.get(task["export"]["url"])
        assert response.status_code == 200 and "wordprocessingml" in response.headers["Content-Type"]
        assert "%E0%B8%A3%E0%B8%B2%E0%B8%A2%E0%B8%87%E0%B8%B2%E0%B8%99" in response.headers["Content-Disposition"]  # รายงาน
        with zipfile.ZipFile(io.BytesIO(await response.get_data())) as z:
            xml = z.read("word/document.xml").decode()
        assert xml.index("รอบ 1: ") < xml.index("คำตอบรอบแรก") < xml.index("รอบ 2: ") < xml.index("คำตอบรอบที่สอง")
        assert "(สั่งรันเอง)" in xml and "2 รอบ (" in xml and "ช่วงข้อมูล" in xml

        updated = await (await client.put(f"/tasks/{task['id']}", json={"output": "excel"})).get_json()
        assert updated["export"]["format"] == "xlsx"
        response = await client.get(task["export"]["url"])
        assert "spreadsheetml" in response.headers["Content-Type"]
        book = openpyxl.load_workbook(io.BytesIO(await response.get_data()))
        assert book.sheetnames == ["ผลลัพธ์", "รอบ 1 ตาราง 1", "รอบ 2 ตาราง 1", "แหล่งอ้างอิง"]


async def test_output_has_four_choices_and_a_chat_task_reports_in_word():
    app, _, _ = make_app()
    async with app.test_app():
        client = app.test_client()
        for output, fmt in (("chat", "docx"), ("word", "docx"), ("excel", "xlsx"), ("powerpoint", "pptx")):
            task = await (await client.post("/tasks", json={**NEW_TASK, "output": output})).get_json()
            assert task["output"] == output and task["export"]["format"] == fmt
        response = await client.post("/tasks", json={**NEW_TASK, "output": "pdf"})
        assert response.status_code == 400
        assert (await response.get_json())["errors"][0]["message"] == "รูปแบบผลลัพธ์ต้องเป็นข้อความในแชต Word Excel หรือ PowerPoint"


async def test_form_errors_are_in_thai():
    app, _, _ = make_app()
    async with app.test_app():
        response = await app.test_client().post("/tasks", json={"name": " ", "instruction": "สั้น"})
        assert response.status_code == 400
        body = await response.get_json()
    assert {e["field"]: e["message"] for e in body["errors"]} == {
        "name": "กรุณาระบุชื่องาน (ไม่เกิน 100 ตัวอักษร)",
        "instruction": "กรอกคำสั่งงานอย่างน้อย 10 ตัวอักษร (ไม่เกิน 4,000 ตัวอักษร)",
    }


async def test_selected_documents_limit_the_search():
    orchestrator = StubOrchestrator()
    app, svc, _ = make_app(orchestrator)
    async with app.test_app():
        client = app.test_client()
        response = await client.post("/tasks", json={**NEW_TASK, "document_scope": "selected"})
        assert response.status_code == 400
        task = await (await client.post("/tasks", json={**NEW_TASK, "document_scope": "selected", "documents": ["UC-02-9/มติ.pdf"]})).get_json()
        await client.post(f"/tasks/{task['id']}/run")
        await svc.tasks.wait()
    assert orchestrator.users[0].document_paths == ["UC-02-9/มติ.pdf"]


async def test_pause_resume_skip_update_and_delete():
    app, _, _ = make_app()
    async with app.test_app():
        client = app.test_client()
        task = await (await client.post("/tasks", json=NEW_TASK)).get_json()
        tid = task["id"]
        paused = await (await client.post(f"/tasks/{tid}/pause")).get_json()
        assert paused["status"] == "paused" and paused["next_run_at"] is None
        assert (await client.post(f"/tasks/{tid}/skip")).status_code == 409
        resumed = await (await client.post(f"/tasks/{tid}/resume")).get_json()
        skipped = await (await client.post(f"/tasks/{tid}/skip")).get_json()
        assert (datetime.fromisoformat(skipped["next_run_at"]) - datetime.fromisoformat(resumed["next_run_at"])).days == 7
        updated = await (await client.put(f"/tasks/{tid}", json={"schedule": {"time": "09:30"}, "output": "excel"})).get_json()
        assert updated["schedule"]["time"] == "09:30" and updated["schedule"]["weekdays"] == [0] and updated["output"] == "excel"
        assert updated["name"] == NEW_TASK["name"] and [a["action"] for a in updated["audit"]][-1] == "แก้ไขการตั้งค่า"
        assert (await client.delete(f"/tasks/{tid}")).status_code == 200
        assert (await client.get(f"/tasks/{tid}")).status_code == 404
        assert (await (await client.get("/tasks")).get_json())["tasks"] == []


async def test_schedule_preview():
    app, _, _ = make_app()
    async with app.test_app():
        body = await (await app.test_client().post("/tasks/schedule-preview", json={"schedule": {"frequency": "daily", "time": "07:00"}, "count": 3})).get_json()
    assert body["schedule_text"] == "ทุกวัน เวลา 07:00 น." and len(body["next_runs"]) == 3
    assert all(r["text"].endswith("เวลา 07:00 น.") for r in body["next_runs"])


@pytest.mark.parametrize("pk_path", ["/userId", "/conversation_id"])
async def test_scheduler_starts_a_due_task_once(pk_path):
    app, svc, container = make_app(pk_path=pk_path)
    async with app.test_app():
        task = await (await app.test_client().post("/tasks", json=NEW_TASK)).get_json()
        store = svc.tasks.store
        stored = await store.get_task(task["userId"], task["id"])
        stored["next_run_at"] = "2026-01-05T01:00:00+00:00"  # missed for months while the app slept
        await store.replace_task(stored, check_etag=False)

        snapshot = await store.due_tasks(datetime.now(UTC).isoformat())
        first, second = Scheduler(svc.tasks), Scheduler(svc.tasks)
        second.store = type("Stale", (), {"due_tasks": staticmethod(lambda now: _async(copy.deepcopy(snapshot))), "replace_task": store.replace_task, "stale_runs": store.stale_runs, "deleted_tasks": store.deleted_tasks})()
        started = await first.tick()
        assert len(started) == 1 and started[0]["scheduled_for"] == "2026-01-05T01:00:00+00:00"
        assert await second.tick() == []  # the ETag claim failed for the second worker
        await svc.tasks.wait()
        after = await store.get_task(task["userId"], task["id"])
        assert datetime.fromisoformat(after["next_run_at"]) > datetime.now(UTC)
        assert len(await store.list_runs(task["userId"], task["id"])) == 1
        with pytest.raises(TaskConflict):
            await store.replace_task(snapshot[0])


async def _async(value):
    return value


async def test_run_fails_when_the_owner_lost_access():
    app, svc, _ = make_app(dev_ui_enabled=True)
    async with app.test_app():
        client = app.test_client()
        task = await (await client.post("/tasks", json=NEW_TASK)).get_json()
        stored = await svc.tasks.store.get_task(task["userId"], task["id"])
        stored["owner"]["dev_department_code"] = "99999999"  # a department with no scope in UC-02
        await svc.tasks.store.replace_task(stored, check_etag=False)
        run = await (await client.post(f"/tasks/{task['id']}/run")).get_json()
        await svc.tasks.wait()
        failed = await (await client.get(f"/tasks/{task['id']}/runs/{run['id']}")).get_json()
        assert failed["status"] == "failed" and failed["reason"] == "forbidden" and "downloads" not in failed
        assert (await client.get(f"/tasks/{task['id']}/runs/{run['id']}/export")).status_code == 409
        assert (await (await client.get(f"/tasks/{task['id']}")).get_json())["last_run"]["ok"] is False


async def test_run_now_refuses_while_a_run_is_going():
    app, svc, _ = make_app(StubOrchestrator(delay=0.2))
    async with app.test_app():
        client = app.test_client()
        task = await (await client.post("/tasks", json=NEW_TASK)).get_json()
        assert (await client.post(f"/tasks/{task['id']}/run")).status_code == 202
        assert (await client.post(f"/tasks/{task['id']}/run")).status_code == 409
        await svc.tasks.wait()


async def test_tick_endpoint_needs_the_key():
    app, _, _ = make_app()
    async with app.test_app():
        assert (await app.test_client().post("/tasks/tick")).status_code == 404
    app, _, _ = make_app(scheduler_tick_key="k" * 32)
    async with app.test_app():
        client = app.test_client()
        assert (await client.post("/tasks/tick", headers={"X-Scheduler-Key": "wrong"})).status_code == 401
        response = await client.post("/tasks/tick", headers={"X-Scheduler-Key": "k" * 32})
        assert response.status_code == 200 and (await response.get_json())["started"] == []


async def test_tasks_need_the_chat_history():
    settings = Settings(_env_file=None, uc_code="UC-02", auth_mode="none", dev_department_code="20101234", scheduler_enabled=False)
    services = Services(settings=settings, orchestrator=StubOrchestrator(), acl_store=StaticAclConfigStore.from_file(DEV_ACL_PATH), pis=PisClient(settings))
    app = create_app(settings, prebuilt=services)
    async with app.test_app():
        assert (await app.test_client().get("/tasks")).status_code == 404


async def test_history_export_of_one_answer():
    app, svc, _ = make_app()
    async with app.test_app():
        history = svc.history
        conversation = await history.create_conversation("dev-user", "ค่าไฟ")
        cid = conversation["id"]
        await history.create_message("m1", cid, "dev-user", {"role": "user", "content": "ค่าไฟเท่าไร"})
        await history.create_message("m2", cid, "dev-user", {"role": "tool", "content": json.dumps({"citations": [{"title": "มติ"}]})})
        await history.create_message("m3", cid, "dev-user", {"role": "assistant", "content": "3.98 บาท [doc1]"})
        client = app.test_client()
        response = await client.get(f"/history/export?conversation_id={cid}&message_id=m3&format=xlsx")
        assert response.status_code == 200
        book = openpyxl.load_workbook(io.BytesIO(await response.get_data()))
        assert book["ผลลัพธ์"]["B3"].value == "ค่าไฟเท่าไร" and book["แหล่งอ้างอิง"]["B2"].value == "มติ"
        assert (await client.get(f"/history/export?conversation_id={cid}&message_id=m1")).status_code == 404
        assert (await client.get(f"/history/export?conversation_id={cid}&message_id=m3&format=pdf")).status_code == 400


async def test_a_powerpoint_task_reports_as_slides_with_a_slide_for_each_run():
    app, svc, _ = make_app()
    async with app.test_app():
        client = app.test_client()
        task = await (await client.post("/tasks", json={**NEW_TASK, "output": "powerpoint"})).get_json()
        for _ in range(2):
            await client.post(f"/tasks/{task['id']}/run")
            await svc.tasks.wait()
        response = await client.get(task["export"]["url"])
        assert response.status_code == 200 and "presentationml" in response.headers["Content-Type"]
        assert ".pptx" in response.headers["Content-Disposition"]
        with zipfile.ZipFile(io.BytesIO(await response.get_data())) as deck:
            slides = sorted((n for n in deck.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=lambda n: int(re.sub(r"\D", "", n)))
            text = [" ".join(re.findall(r"<a:t>([^<]*)</a:t>", deck.read(n).decode())) for n in slides]
        assert task["name"] in text[0] and "คำสั่งงาน" in text[0]
        assert sum(t.startswith("รอบ ") for t in text) == 2  # a heading slide for each run
        assert sum("แหล่งอ้างอิง รอบ" in t for t in text) == 2
        run = (await (await client.get(f"/tasks/{task['id']}")).get_json())["runs"][0]
        bad = await client.get(f"/tasks/{task['id']}/runs/{run['id']}/export?format=pdf")
        assert bad.status_code == 400 and "pptx" in (await bad.get_json())["error"]
