"""scripts/qa_eval/qa_docs.py: matching the documents of the Q&A workbook to files in the system."""

import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "scripts" / "qa_eval"
spec = importlib.util.spec_from_file_location("qa_docs", HERE / "qa_docs.py")
qa_docs = importlib.util.module_from_spec(spec)
sys.modules["qa_docs"] = qa_docs
spec.loader.exec_module(qa_docs)

SCOPE = "UC-01-6"
INDEX = {
    "บผญ/UC01/UC01-6/input/department-kb/FD บผญ..pdf": ["UC-01-6"],
    "บญญ/UC01/UC01-1/input/department-kb/Slide KM นิยายทรัพย์สิน.pdf": ["UC-01-1"],
    "บญญ/UC01/UC01-1/input/department-kb/Slide KM นิยายทรัพย์สิน - Copy.pdf": ["UC-01-1"],
    "บรญ/UC01/UC01-2/Input/department-kb/TFRS16.pdf": ["UC-01-2"],
    "บรญ/UC01/UC01-2/Input/department-kb/TFRS16 wrap-up.pdf": ["UC-01-2"],
    "บรญ/UC01/UC01-1/Input/department-kb/Slide KM ASSET& LAMS.odp.pdf": ["UC-01-1"],
    "บบญ/UC01/UC01-22/Input/common-kb/202610.xlsx": ["UC-01-22"],
    "บบญ/UC01/UC01-8/input/department-kb/วิเคราะห์ FX ซื้อก๊าซ Actual_Apr26_120526.xlsx": ["UC-01-8"],
}
SOURCE = [
    "บผญ/UC01/UC01-6/input/department-kb/FD บผญ..pdf",
    "บรญ/UC01/UC01-1/Input/department-kb/Slide KM ASSET& LAMS.odp",
    "บรญ/UC01/UC01-4/ข้อมูล Tax advisory/ข้อปฏิบัติทางภาษี ภาระภาษีส่งคนไป conference.pdf",
]
WEBSITES = [{"url": "https://www.thaigov.go.th/news", "scope_code": "All"},
            {"url": "https://www.eppo.go.th", "scope_code": "UC-01-6"}]


@pytest.fixture
def catalog():
    return qa_docs.Catalog(INDEX, SOURCE)


def question(**fields):
    return {"sheet": "S", "row": 4, "scope": SCOPE, "doc": "", "link": "", "source": "", "links": [], **fields}


def key(sheet, row):
    return f"{sheet}|{row}"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("FD บผญ..pdf", "fdบผญ"),
        ("FD บผญ.", "fdบผญ"),
        ("Slide KM นิยายทรัพย์สิน - Copy.pdf", "slidekmนิยายทรัพย์สิน"),
        ("Slide KM ASSET& LAMS.odp.pdf", "slidekmassetlams"),
        ("Slide KM แนวทาง - OneDrive", "slidekmแนวทาง"),
        ("TFRS16 wrap-up", "tfrs16wrapup"),
    ],
)
def test_norm_drops_case_spaces_punctuation_extensions_and_copy(text, expected):
    assert qa_docs.norm(text) == expected


def test_reference_items_split_numbered_names_urls_and_links():
    q = question(
        doc="1. มาตรฐานการบัญชี TFRS 16\n2. slide KM นิยามสัญญาเช่าตาม TFRS16\n\nhttps://www.thaigov.go.th/th/news/1",
        link="FD บผญ.",
        links=["../../:b:/p/650125/IQCsyT1?e=D3d726", "../shared?id=/personal/a/บรญ/UC01-2/TFRS16/TFRS16 wrap-up.pdf&x=1"],
        source="External (MCP): https://acpro-std.tfac.or.th/standard/123",
    )
    items = qa_docs.reference_items(q)
    assert [(i["kind"], i["text"]) for i in items] == [
        ("file", "มาตรฐานการบัญชี TFRS 16"),
        ("file", "slide KM นิยามสัญญาเช่าตาม TFRS16"),
        ("file", "FD บผญ."),
        ("file", "TFRS16 wrap-up.pdf"),  # the file name of a OneDrive link; the sharing link names no file
        ("website", "https://www.thaigov.go.th/th/news/1"),
        ("website", "https://acpro-std.tfac.or.th/standard/123"),
    ]
    assert items[3]["sharepoint_path"] == "/personal/a/บรญ/UC01-2/TFRS16/TFRS16 wrap-up.pdf"


def test_reference_items_keep_a_sharing_link_only_when_no_name_is_given():
    url = "https://pttplc-my.sharepoint.com/:b:/p/650125/IQDPEcbub?e=6fu0Zv"
    items = qa_docs.reference_items(question(doc=url, links=["../../../:b:/p/650125/IQDPEcbub?e=6fu0Zv"]))
    assert [i["kind"] for i in items] == ["sharepoint"]  # written in full and as a relative link: one link


def test_reference_items_of_a_folder_link_and_of_no_document():
    folder = "../_layouts/15/onedrive.aspx?id=/personal/a/บบญ/UC01/UC01-8&viewid=1"
    assert qa_docs.reference_items(question(links=[folder])) == []
    items = qa_docs.reference_items(question(doc="ไม่มี เพราะเข้าใจว่า AI จะจำข้อมูลเก่ามาตอบได้"))
    assert [i["kind"] for i in items] == ["none"]


@pytest.mark.parametrize(
    "text, how, paths",
    [
        ("FD บผญ. (คำบรรยายหน้าที่งาน ฝ่ายบริหารสัญญาและแผนงานบัญชี)", "name", ["บผญ/UC01/UC01-6/input/department-kb/FD บผญ..pdf"]),
        ("slide KM นิยามทรัพย์สิน", "similar", [  # a typo in the file name; the copy is listed too
            "บญญ/UC01/UC01-1/input/department-kb/Slide KM นิยายทรัพย์สิน.pdf",
            "บญญ/UC01/UC01-1/input/department-kb/Slide KM นิยายทรัพย์สิน - Copy.pdf",
        ]),
        ("มาตรฐานการบัญชี TFRS 16 ปีล่าสุด", "standard", ["บรญ/UC01/UC01-2/Input/department-kb/TFRS16.pdf"]),
        ("ไฟล์วิเคราะห์ FX ซื้อก๊าซ Actual_Apr26_120526", "similar",
         ["บบญ/UC01/UC01-8/input/department-kb/วิเคราะห์ FX ซื้อก๊าซ Actual_Apr26_120526.xlsx"]),
        ("NGV Sales report ", "alias", ["บบญ/UC01/UC01-22/Input/common-kb/202610.xlsx"]),
        ("Slide KM ASSET& LAMS", "name", ["บรญ/UC01/UC01-1/Input/department-kb/Slide KM ASSET& LAMS.odp"]),
        ("มาตรฐานการบัญชี TAS 16", None, []),
        ("FD บรญ.", None, []),  # one letter apart from FD บผญ. in a short name is another document
    ],
)
def test_find_matches_names_as_written_in_the_workbook(catalog, text, how, paths):
    aliases = [{"name": "NGV Sales report", "files": ["202610.xlsx"]}]
    files, found_how = catalog.find(text, aliases)
    assert (found_how, sorted(f["path"] for f in files)) == (how, sorted(paths))


def test_an_office_file_is_found_with_the_pdf_the_index_holds(catalog):
    [entry] = catalog.find("Slide KM ASSET& LAMS")[0]
    assert entry["index_path"] == "บรญ/UC01/UC01-1/Input/department-kb/Slide KM ASSET& LAMS.odp.pdf"
    assert entry["in_source"] and entry["scopes"] == ["UC-01-1"]


def test_check_question_reports_where_each_document_is(catalog):
    q = question(
        scope="UC-01-1",
        doc="1. มาตรฐานการบัญชี TFRS 16\n2. slide KM นิยามทรัพย์สิน\n3. ข้อปฏิบัติทางภาษี ภาระภาษีส่งคนไป conference\n4. TAS 38",
        source="https://www.eppo.go.th/a https://www.thaigov.go.th/b",
    )
    answer = {"citations": [{"filepath": "บญญ/UC01/UC01-1/input/department-kb/Slide KM นิยายทรัพย์สิน.pdf"}]}
    result = qa_docs.check_question(q, answer, catalog, WEBSITES, [])
    assert [(i["text"], i["status"], i.get("cited")) for i in result["items"]] == [
        ("มาตรฐานการบัญชี TFRS 16", "other_scope", False),
        ("slide KM นิยามทรัพย์สิน", "in_scope", True),
        ("ข้อปฏิบัติทางภาษี ภาระภาษีส่งคนไป conference", "not_indexed", False),
        ("TAS 38", "not_found", False),
        ("https://www.eppo.go.th/a", "website_blocked", None),  # whitelisted for UC-01-6 only
        ("https://www.thaigov.go.th/b", "website_allowed", None),
    ]
    assert result["code"] == "partly_found"
    assert result["cited_files"] == ["บญญ/UC01/UC01-1/input/department-kb/Slide KM นิยายทรัพย์สิน.pdf"]


@pytest.mark.parametrize(
    "doc, cited, code",
    [
        ("FD บผญ.", ["บผญ/UC01/UC01-6/input/department-kb/FD บผญ..pdf"], "found_cited"),
        ("FD บผญ.", [], "found_not_cited"),
        ("TFRS16 wrap-up", [], "other_scope"),
        ("ข้อปฏิบัติทางภาษี ภาระภาษีส่งคนไป conference", [], "not_indexed"),
        ("Tax advisory PYYYYxxxxx", [], "not_found"),
        ("https://www.thansettakij.com/economy/1", [], "website_blocked"),
        ("https://pttplc-my.sharepoint.com/:b:/p/1/abc", [], "sharepoint"),
        ("", [], "none"),
    ],
)
def test_question_summary(catalog, doc, cited, code):
    answer = {"answer": "คำตอบ", "citations": [{"filepath": p} for p in cited]}
    assert qa_docs.check_question(question(doc=doc), answer, catalog, WEBSITES, [])["code"] == code


def test_a_question_not_asked_yet_says_only_that_the_file_is_there(catalog):
    result = qa_docs.check_question(question(doc="FD บผญ."), None, catalog, WEBSITES, [])
    assert (result["code"], result["items"][0]["asked"]) == ("found", False)


def test_the_same_file_named_twice_is_one_document(catalog):
    q = question(doc="FD บผญ. (คำบรรยายหน้าที่งาน ฝ่ายบริหารสัญญาและแผนงานบัญชี)", link="FD บผญ.")
    items = qa_docs.check_question(q, {}, catalog, [], [])["items"]
    assert [i["text"] for i in items] == ["FD บผญ. (คำบรรยายหน้าที่งาน ฝ่ายบริหารสัญญาและแผนงานบัญชี)"]


def test_a_name_that_finds_nothing_takes_the_files_a_passed_answer_cited(catalog):
    slide = "บรญ/UC01/UC01-1/Input/department-kb/Slide KM ASSET& LAMS.odp.pdf"
    passed = question(row=4, scope="UC-01-1", doc="Slide KM แนวทางในการตีความธุรกรรม")
    failed = question(row=5, scope="UC-01-1", doc="Slide KM แนวทางในการตีความธุรกรรม")
    other = question(row=6, scope="UC-01-1", doc="Slide KM แนวทางในการตีความธุรกรรม")
    answers = {"S|4": {"answer": "a", "citations": [{"filepath": slide}]}, "S|5": {"answer": "ไม่พบ", "citations": []}}
    grades = {"S|4": {"verdict": "Passed", "source": "match"}, "S|5": {"verdict": "Not Pass", "source": "none"},
              "S|6": {"verdict": "Passed", "source": "partial"}}
    results = qa_docs.check_all([passed, failed, other], answers, grades, catalog, [], [], key)
    for k in ("S|4", "S|5", "S|6"):
        [item] = results[k]["items"]
        assert (item["status"], item["how"], [f["index_path"] for f in item["files"]]) == ("in_scope", "cited", [slide])
    assert results["S|4"]["code"] == "found_cited"
    assert results["S|5"]["code"] == "found_not_cited"


def test_item_lines_name_the_status_and_the_path(catalog):
    q = question(doc="slide KM นิยามทรัพย์สิน", scope="UC-01-1")
    item = qa_docs.check_question(q, {"answer": "a"}, catalog, [], [])["items"][0]
    assert qa_docs.item_lines(item).splitlines() == [
        "slide KM นิยามทรัพย์สิน",
        "อยู่ใน index ของ scope นี้, AI ไม่ได้อ้างอิง (จับคู่จากชื่อใกล้เคียง)",
        "บญญ/UC01/UC01-1/input/department-kb/Slide KM นิยายทรัพย์สิน - Copy.pdf [UC-01-1]",
        "บญญ/UC01/UC01-1/input/department-kb/Slide KM นิยายทรัพย์สิน.pdf [UC-01-1]",
    ]
