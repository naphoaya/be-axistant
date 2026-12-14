"""scripts/qa_eval/qa_eval.py: the parts that do not call Azure."""

import importlib.util
from pathlib import Path

import openpyxl
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "qa_eval" / "qa_eval.py"
spec = importlib.util.spec_from_file_location("qa_eval", SCRIPT)
qa_eval = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qa_eval)


@pytest.mark.parametrize(
    "sheet, expected",
    [
        ("MVP UC01-4 บผญ.", ("บผญ", "UC-01-4")),
        ("MVP UC01-1 ทส.บญญ.", ("บญญ", "UC-01-1")),
        ("MVP UC01-22 ชก.บบญ.", ("บบญ", "UC-01-22")),
        ("UC01-17 ชม.ชก.บบญ.", ("บบญ", "UC-01-17")),
        ("UC-02-3 บรญ", ("บรญ", "UC-02-3")),
    ],
)
def test_sheet_scope_reads_department_and_scope_from_the_sheet_name(sheet, expected):
    assert qa_eval.sheet_scope(sheet) == expected


def test_sheet_scope_uses_the_config_for_names_it_cannot_read():
    overrides = {"MVP Tax": {"department": "บผญ", "scope": "UC-01-4"}}
    assert qa_eval.sheet_scope("MVP Tax", overrides) == ("บผญ", "UC-01-4")
    with pytest.raises(ValueError):
        qa_eval.sheet_scope("MVP Tax")


def make_workbook(path):
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    header = ["NO", "Requirement ID", "หัวข้อ", "คำถาม", "คำตอบ", "ชื่อเอกสาร", "Page", "Link เอกสาร",
              "Data Source\n(Internal / External)", "แหล่งข้อมูล / MCP Citation", "รอบ", "AI Answer", "AI Citation",
              "Picture", "User Remark 1"]
    sheet = workbook.create_sheet("MVP UC01-6 บผญ.")
    sheet.append(["User Section (ผชญ.)"])
    sheet.append(header)
    sheet.append([1, "Example", "ตัวอย่าง", "ซื้อ Microwave", "Expense"])
    sheet.append([1, "UC01-6 บผญ", "GBS", "พนักงาน BPS มีกี่คน\xa0", "107 คน", "รายชื่อพนักงาน.xlsx", "Sheet สรุป",
                  "รายชื่อพนักงาน.xlsx"])
    sheet["H4"].hyperlink = "../../shared?id=/personal/a/Documents/%E0%B8%9A%E0%B8%9C%E0%B8%8D/list.xlsx&parent=x"
    sheet.append([2, "UC01-6 บผญ", "GBS", "\xa0", "ไม่มีคำถาม"])
    sheet.append([3, None, "GBS", "แล้วฝ่าย บรญ. ล่ะ", "71 คน", None, None, None, None, None, None, None, None, None,
                  "ใช้ข้อมูลล่าสุด"])
    other = workbook.create_sheet("UC01-8 ชก.บบญ.")
    other.append(["User Section"])
    other.append(header)
    other.append([1, None, "FX", "ราคาแหล่ง West", "ลดลง 7%"])
    workbook.save(path)


def test_read_questions_skips_examples_empty_questions_and_other_sheets(tmp_path):
    path = tmp_path / "qa.xlsx"
    make_workbook(path)
    questions = qa_eval.read_questions(path, "MVP")
    assert [(q["row"], q["question"]) for q in questions] == [(4, "พนักงาน BPS มีกี่คน"), (6, "แล้วฝ่าย บรญ. ล่ะ")]
    first, second = questions
    assert (first["department"], first["scope"], first["doc"], first["page"]) == (
        "บผญ", "UC-01-6", "รายชื่อพนักงาน.xlsx", "Sheet สรุป"
    )
    assert first["link"] == "รายชื่อพนักงาน.xlsx"
    assert first["links"] == ["../../shared?id=/personal/a/Documents/บผญ/list.xlsx&parent=x"]  # decoded
    assert second["remark"] == "ใช้ข้อมูลล่าสุด"
    assert second["links"] == []


def test_select_takes_sheets_rows_and_verdicts():
    questions = [{"sheet": s, "row": r} for s in ("MVP UC01-1 บรญ.", "MVP UC01-2 บรญ.") for r in (4, 5)]
    grades = {"MVP UC01-1 บรญ.|4": {"verdict": "Passed", "source": "match"}, "MVP UC01-2 บรญ.|5": {"verdict": "Not Pass"}}
    keys = lambda qs: [f"{q['sheet']}|{q['row']}" for q in qs]  # noqa: E731
    assert keys(qa_eval.select(questions, ["UC01-2"])) == ["MVP UC01-2 บรญ.|4", "MVP UC01-2 บรญ.|5"]
    assert keys(qa_eval.select(questions, ["MVP UC01-1 บรญ.|5", "MVP UC01-2 บรญ."], None)) == [
        "MVP UC01-1 บรญ.|5", "MVP UC01-2 บรญ.|4", "MVP UC01-2 บรญ.|5"
    ]
    assert keys(qa_eval.select(questions, None, ["Partial", "Not Pass"], grades)) == ["MVP UC01-2 บรญ.|5"]


@pytest.mark.parametrize("name", ["", "..", "a/b", "a\\b", "x:y", " lead", "trail.", "a" * 81])
def test_run_dir_rejects_names_that_leave_the_results_folder(tmp_path, name):
    with pytest.raises(ValueError):
        qa_eval.run_dir(tmp_path, name)


def test_run_dir_accepts_thai_names_with_spaces(tmp_path):
    assert qa_eval.run_dir(tmp_path, "2026-12-07 รอบแรก") == tmp_path / "2026-12-07 รอบแรก"


def test_chains_ask_a_follow_up_after_its_question_in_one_conversation():
    questions = [{"sheet": "S", "row": r} for r in (4, 5, 6, 7)]
    follow_ups = [{"sheet": "S", "row": 6, "after_row": 5}, {"sheet": "S", "row": 7, "after_row": 6}]
    assert qa_eval.chains(questions, follow_ups) == [["S|4"], ["S|5", "S|6", "S|7"]]


def test_a_follow_up_whose_question_is_not_asked_starts_its_own_conversation():
    questions = [{"sheet": "S", "row": 6}]
    assert qa_eval.chains(questions, [{"sheet": "S", "row": 6, "after_row": 5}]) == [["S|6"]]


@pytest.mark.parametrize(
    "grade, expected",
    [
        ({"verdict": "Passed", "source": "match"}, ("Passed", "", "")),
        ({"verdict": "Passed", "source": "partial"}, ("Passed", "", "")),
        ({"verdict": "Passed", "source": "n/a"}, ("Passed", "", "")),
        ({"verdict": "Passed", "source": "mismatch", "issue_category": ""}, ("Partial", "source", "Wrong Source")),
        ({"verdict": "Passed", "source": "none"}, ("Partial", "source", "Wrong Source")),
        ({"verdict": "Partial", "source": "match", "issue_category": "Incomplete Answer"},
         ("Partial", "answer", "Incomplete Answer")),
        ({"verdict": "Partial", "source": "mismatch", "issue_category": "Incomplete Answer"},
         ("Not Pass", "", "Incomplete Answer")),
        ({"verdict": "Partial", "source": "none"}, ("Not Pass", "", "Wrong Source")),
        ({"verdict": "Not Pass", "source": "match", "issue_category": "Wrong Answer"}, ("Partial", "answer", "Wrong Answer")),
        ({"verdict": "Not Pass", "source": "n/a", "issue_category": "Wrong Answer"}, ("Partial", "answer", "Wrong Answer")),
        ({"verdict": "Not Pass", "source": "mismatch", "issue_category": "Wrong Answer"}, ("Not Pass", "", "Wrong Answer")),
        ({"verdict": "Not Pass", "source": "none"}, ("Not Pass", "", "Wrong Source")),
        ({"verdict": "Need Discussion", "source": "match"}, ("Need Discussion", "", "")),
        ({}, (None, "", "")),
    ],
)
def test_final_grade_needs_the_answer_and_the_citation_for_passed(grade, expected):
    f = qa_eval.final_grade(grade)
    assert (f["verdict"], f["partial_kind"], f["issue"]) == expected


def test_select_uses_the_final_verdict():
    questions = [{"sheet": "MVP UC01-1 บรญ.", "row": r} for r in (4, 5)]
    grades = {"MVP UC01-1 บรญ.|4": {"verdict": "Passed", "source": "mismatch"},
              "MVP UC01-1 บรญ.|5": {"verdict": "Passed", "source": "match"}}
    assert [q["row"] for q in qa_eval.select(questions, None, ["Partial"], grades)] == [4]


def test_document_name_adds_the_files_a_document_is_stored_as():
    aliases = [{"name": "NGV Sales report", "files": ["202512.xlsx", "202610.xlsx"]}]
    assert qa_eval.document_name("NGV Sales report", aliases) == (
        "NGV Sales report (stored in the system as 202512.xlsx, 202610.xlsx)"
    )
    assert qa_eval.document_name("FD บผญ.", aliases) == "FD บผญ."


def test_citation_text_names_the_page_sheet_or_url():
    assert qa_eval.citation_text({"title": "FD บผญ.", "filepath": "a/FD บผญ..pdf", "page": "4"}) == "FD บผญ. (page 4)"
    assert (
        qa_eval.citation_text({"title": "202610", "filepath": "a/202610.xlsx", "sheet": "สรุป", "cell": "A1:C9"})
        == "202610 (sheet สรุป A1:C9)"
    )
    assert qa_eval.citation_text({"title": "Slide KM", "filepath": "a/Slide KM.odp.pdf", "page": "5"}) == "Slide KM (page 5)"
    # a table answer is titled by its query, so the grader also needs the file
    assert (
        qa_eval.citation_text({"title": "นับพนักงาน BPS", "filepath": "บผญ/UC01/UC01-6/Input/common-kb/202609.xlsx"})
        == "นับพนักงาน BPS (file 202609.xlsx)"
    )
    assert qa_eval.citation_text({"title": "ข่าว", "url": "https://www.eppo.go.th/x"}) == "ข่าว https://www.eppo.go.th/x"


def test_valid_grade_accepts_only_the_template_values():
    good = {"verdict": "Partial", "source": "match", "issue_category": "Incomplete Answer", "reason": "ขาด"}
    assert qa_eval.valid_grade(good)
    assert qa_eval.valid_grade({**good, "verdict": "Passed", "issue_category": ""})
    assert not qa_eval.valid_grade({**good, "verdict": "Pass"})
    assert not qa_eval.valid_grade({**good, "issue_category": "Typo"})
