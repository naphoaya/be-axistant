"""PowerPoint files of an answer (backend/shared/export_pptx.py): the package parts, how the answer is
split into slides, and long text and tables going on to "(ต่อ)" slides."""

import html
import io
import re
import zipfile
from xml.dom.minidom import parseString

from backend.shared.export import ExportDocument, ExportSection, build
from backend.shared.export_pptx import lines_needed

CITES = [
    {"title": "ระเบียบการเบิกจ่าย", "filepath": "บบญ/ระเบียบ.pdf", "page": "12"},
    {"title": "คู่มือปิดงวด", "filepath": "บบญ/คู่มือ.pdf", "page": "3-4", "url": "https://example.com/manual"},
]


def slides(data: bytes) -> list[str]:
    """The text of each slide, in order, after checking every part is well-formed XML."""
    with zipfile.ZipFile(io.BytesIO(data)) as deck:
        for name in deck.namelist():
            parseString(deck.read(name))
        names = sorted((n for n in deck.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=lambda n: int(re.sub(r"\D", "", n)))
        return [html.unescape(" ".join(re.findall(r"<a:t>([^<]*)</a:t>", deck.read(n).decode()))) for n in names]


def test_the_package_has_every_part_powerpoint_needs():
    file = build(ExportDocument(title="สรุปค่าไฟ", answer="ค่าไฟ 3.98 [doc1]", citations=CITES[:1]), "pptx", "สรุป/ค่าไฟ")
    assert file.name == "สรุป ค่าไฟ.pptx" and file.content_type.endswith("presentationml.presentation")
    with zipfile.ZipFile(io.BytesIO(file.data)) as deck:
        names = set(deck.namelist())
        types = deck.read("[Content_Types].xml").decode()
        presentation = deck.read("ppt/presentation.xml").decode()
        core = deck.read("docProps/core.xml").decode()
    for part in ("ppt/slideMasters/slideMaster1.xml", "ppt/slideLayouts/slideLayout1.xml", "ppt/theme/theme1.xml", "_rels/.rels"):
        assert part in names
    count = len([n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)])
    assert count == 3 and types.count("presentationml.slide+xml") == count and presentation.count("<p:sldId ") == count
    assert all(f"ppt/slides/_rels/slide{n}.xml.rels" in names for n in range(1, count + 1))
    assert "<dc:creator>Metro Systems</dc:creator>" in core and "<cp:lastModifiedBy>Metro Systems</cp:lastModifiedBy>" in core


def test_an_answer_is_split_at_its_headings_with_sources_last():
    answer = "## วัตถุประสงค์\nสรุปเกณฑ์ [doc1]\n\n## หลักเกณฑ์\n- รับรู้เมื่อได้รับบริการ [doc2]\n  - กรณีไม่มีสัญญา\n1. รวบรวม\n2. ตรวจสอบ"
    text = slides(build(ExportDocument(title="บันทึก & สรุป <ร่าง>", answer=answer, citations=CITES), "pptx", "x").data)
    assert text[0] == "บันทึก & สรุป <ร่าง>"  # escaped in the XML, read back as written
    assert text[1].startswith("วัตถุประสงค์") and "สรุปเกณฑ์ [1]" in text[1]
    assert text[2].startswith("หลักเกณฑ์") and "1.\t รวบรวม" in text[2] and "2.\t ตรวจสอบ" in text[2]
    assert text[3].startswith("แหล่งอ้างอิง") and "ระเบียบการเบิกจ่าย" in text[3] and "https://example.com/manual" in text[3]
    assert "[doc" not in " ".join(text)


def test_long_text_and_tables_go_on_to_continued_slides():
    rows = "\n".join(f"| หน่วยงาน {n} | {n * 1000:,} |" for n in range(1, 41))
    long_text = " ".join(["ข้อความยาวสำหรับทดสอบการแบ่งสไลด์เมื่อเนื้อหาเกินพื้นที่"] * 80)
    answer = f"## ยอดค้างจ่าย\n| หน่วยงาน | ยอด (บาท) |\n|---|---:|\n{rows}\n\n## หมายเหตุ\n{long_text}"
    text = slides(build(ExportDocument(title="รายงาน", answer=answer), "pptx", "x").data)
    tables = [t for t in text if t.startswith("ยอดค้างจ่าย")]
    assert len(tables) >= 2 and tables[1].startswith("ยอดค้างจ่าย (ต่อ)")
    assert all("หน่วยงาน ยอด (บาท)" in t for t in tables)  # the header is repeated on every slide
    assert all(f"หน่วยงาน {n} " in " ".join(tables) for n in range(1, 41))
    notes = [t for t in text if t.startswith("หมายเหตุ")]
    assert len(notes) >= 2 and notes[1].startswith("หมายเหตุ (ต่อ)")


def test_a_report_has_a_slide_for_each_section_and_its_sources():
    report = ExportDocument(
        title="สรุปข่าวค่าไฟ",
        details=[("คำสั่งงาน", "สรุปข่าว " * 100), ("รอบเวลา", "ทุกวันจันทร์")],
        sections=[ExportSection(f"รอบ {n}: {n} ธันวาคม 2569", "ค่าไฟ 3.98 [doc1]", [("ช่วงข้อมูล", "1 ถึง 7 ธ.ค.")], CITES[:1], f"รอบ {n}") for n in (1, 2)],
        section_label="รอบ",
    )
    text = slides(build(report, "pptx", "x").data)
    assert text[0].startswith("สรุปข่าวค่าไฟ") and "... รอบเวลา" in text[0]  # a long detail is cut on the title slide
    assert [t.split(" ช่วงข้อมูล")[0] for t in text if "ช่วงข้อมูล" in t] == ["รอบ 1: 1 ธันวาคม 2569", "รอบ 2: 2 ธันวาคม 2569"]
    assert [t.split(" ลำดับ")[0] for t in text if "ลำดับ" in t] == ["แหล่งอ้างอิง รอบ 1", "แหล่งอ้างอิง รอบ 2"]


def test_thai_marks_above_and_below_letters_take_no_width():
    assert lines_needed("ก" * 100, 914400 * 10, 18) == lines_needed("กิ่" * 100, 914400 * 10, 18)
    assert lines_needed("บรรทัดแรก\nบรรทัดสอง", 914400 * 10, 18) == 2


def test_the_missing_line_of_a_partial_answer_gets_its_own_slide_once():
    partial = "## ภาษี\n- ตรวจภาษีซื้อ [doc1]\n\nข้อมูลที่ยังไม่พบ: ผู้อนุมัติปิดงวด"
    text = slides(build(ExportDocument(title="สรุป", answer=partial), "pptx", "x").data)
    assert text[1] == "ภาษี ตรวจภาษีซื้อ [1] 2" and text[2] == "ข้อมูลที่ยังไม่พบ ผู้อนุมัติปิดงวด 3"  # ends with the slide number
    listed = partial.replace("\n\nข้อมูลที่ยังไม่พบ:", "\n\n## ข้อมูลที่ยังไม่พบ\n- ผู้อนุมัติปิดงวด\n\nข้อมูลที่ยังไม่พบ:")
    text = slides(build(ExportDocument(title="สรุป", answer=listed), "pptx", "x").data)
    assert text[-1] == "ข้อมูลที่ยังไม่พบ ผู้อนุมัติปิดงวด 3"  # the model's own section, without the repeated line
