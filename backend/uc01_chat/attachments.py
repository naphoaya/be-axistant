"""Files the user attaches to a chat question (POST /attachments).

Only the text of a file is kept, in Cosmos DB with the chat history (type "attachment"); the file itself is
not stored. The text is split into parts: a PDF page, an Excel sheet (or a slice of its rows, each with
the header row), or about PART_CHARS characters of Word, CSV and plain text. When the conversation is
answered, the parts become evidence of source type "attachment", so the answer cites them like any
other source ([docN], with the page or sheet).

A file is read with the standard library and defusedxml only: PDF and Word through documents.py,
Excel (.xlsx, .xlsm) from its sheet XML with the cached values of formulas. Scanned PDFs, pictures,
old .doc and .xls files are refused with a message for the user.
"""

from __future__ import annotations

import io
import posixpath
import re
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import ParseError, fromstring

from backend.shared.models import Evidence
from backend.uc01_chat.documents import DocumentError, read_document

PART_CHARS = 3000  # characters of one part of Word, CSV or text; a PDF page longer than this is split too
MAX_INFLATED = 40_000_000  # decompressed bytes of an Excel file
MAX_SHEET_XML = 20_000_000
MAX_COLUMNS = 60
KINDS = {".pdf": "PDF", ".docx": "Word", ".xlsx": "Excel", ".xlsm": "Excel", ".csv": "CSV", ".txt": "ข้อความ", ".md": "ข้อความ"}
UNSUPPORTED = "รองรับเฉพาะไฟล์ PDF, Word (.docx), Excel (.xlsx), CSV และไฟล์ข้อความ (.txt, .md)"
DEFAULT_QUESTION = "สรุปไฟล์ที่แนบ"

_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_P = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_CELL_REF = re.compile(r"([A-Z]+)")
_DATE_FORMAT_IDS = set(range(14, 23)) | {45, 46, 47}


class AttachmentError(ValueError):
    """The file cannot be used; the message is shown to the user."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


@dataclass
class ReadFile:
    kind: str
    parts: list[dict] = field(default_factory=list)  # {"text", "page"?, "sheet"?}
    pages: int = 0
    truncated: bool = False

    @property
    def chars(self) -> int:
        return sum(len(p["text"]) for p in self.parts)


def clean_name(name: str) -> str:
    """The file name without a path, as the browser sent it."""
    base = re.split(r"[\\/]", name or "")[-1].strip()
    return base[:200] or "ไฟล์แนบ"


def read_file(name: str, data: bytes, max_chars: int) -> ReadFile:
    kind = KINDS.get(posixpath.splitext(name.lower())[1])
    if not kind:
        raise AttachmentError(UNSUPPORTED, 415)
    if not data:
        raise AttachmentError("ไฟล์นี้ว่างเปล่า", 400)
    if kind in ("PDF", "Word"):
        try:
            document = read_document(data, max_chars)
        except DocumentError as exc:
            raise AttachmentError(str(exc)) from exc
        if document.page_texts:
            parts = [{"text": t, "page": n} for n, page in document.page_texts for t in split_text(page)]
        else:
            parts = [{"text": t} for t in split_text(document.text)]
        result = ReadFile(document.kind, parts, document.pages, document.truncated)
    elif kind == "Excel":
        result = read_xlsx(data, max_chars)
    else:
        text = decode(data)
        lines = text.splitlines()
        parts = split_rows(lines[0], lines[1:]) if kind == "CSV" and len(lines) > 1 else split_text(text)
        result = ReadFile(kind, [{"text": t} for t in parts])
    if not result.parts:
        raise AttachmentError("ไม่พบข้อความในไฟล์นี้")
    return cap(result, max_chars)


def cap(result: ReadFile, max_chars: int) -> ReadFile:
    kept, total = [], 0
    for part in result.parts:
        if total + len(part["text"]) > max_chars:
            result.truncated = True
            break
        kept.append(part)
        total += len(part["text"])
    result.parts = kept or [{**result.parts[0], "text": result.parts[0]["text"][:max_chars]}]
    return result


def decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp874", errors="replace")  # Thai Windows files saved as ANSI


def split_text(text: str, size: int = PART_CHARS) -> list[str]:
    """Pieces of about `size` characters, cut at paragraph or line ends where possible."""
    text = text.strip()
    if len(text) <= size:
        return [text] if text else []
    pieces, current = [], ""
    for line in text.split("\n"):
        while len(line) > size:  # one very long line
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:size])
            line = line[size:]
        if current and len(current) + 1 + len(line) > size:
            pieces.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current.strip():
        pieces.append(current)
    return [p.strip() for p in pieces if p.strip()]


def split_rows(header: str, rows: list[str], size: int = PART_CHARS) -> list[str]:
    """Rows in pieces of about `size` characters, each starting with the header row(s)."""
    pieces, current = [], []
    length = len(header)
    for row in rows:
        if current and length + len(row) + 1 > size:
            pieces.append("\n".join([header, *current]))
            current, length = [], len(header)
        current.append(row)
        length += len(row) + 1
    if current:
        pieces.append("\n".join([header, *current]))
    return pieces


# --- Excel -----------------------------------------------------------------------------------------


def read_xlsx(data: bytes, max_chars: int) -> ReadFile:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise AttachmentError("ไฟล์นี้ไม่ใช่ Excel (.xlsx) อ่านไม่ได้") from exc
    budget = [MAX_INFLATED]

    def xml(name: str, required: bool = True, limit: int = MAX_SHEET_XML) -> Any:
        try:
            with archive.open(name) as member:
                raw = member.read(min(limit, budget[0]) + 1)  # read, not the declared size: a zip can lie
        except KeyError:
            if required:
                raise AttachmentError("ไฟล์ Excel นี้ไม่สมบูรณ์ อ่านไม่ได้") from None
            return None
        if len(raw) > min(limit, budget[0]):
            raise AttachmentError("ไฟล์ Excel นี้ใหญ่เกินกว่าจะอ่านได้")
        budget[0] -= len(raw)
        try:
            return fromstring(raw)
        except (ParseError, DefusedXmlException) as exc:
            raise AttachmentError("ไฟล์ Excel นี้อ่านไม่ได้") from exc

    workbook = xml("xl/workbook.xml")
    rels = xml("xl/_rels/workbook.xml.rels")
    targets = {r.get("Id"): r.get("Target", "") for r in rels.iter(f"{_P}Relationship")}
    strings = shared_strings(xml("xl/sharedStrings.xml", required=False))
    dates = date_styles(xml("xl/styles.xml", required=False))
    props = workbook.find(f"{_S}workbookPr")
    epoch = date(1904, 1, 1) if props is not None and props.get("date1904") in ("1", "true") else date(1899, 12, 30)

    parts: list[dict] = []
    total, truncated, sheets = 0, False, 0
    for sheet in workbook.iter(f"{_S}sheet"):
        if sheet.get("state") in ("hidden", "veryHidden"):
            continue
        target = targets.get(sheet.get(f"{_R}id"), "")
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
        root = xml(path, required=False)
        if root is None:
            continue
        sheets += 1
        rows = sheet_rows(root, strings, dates, epoch)
        if not rows:
            continue
        name = sheet.get("name") or f"Sheet{sheets}"
        width = max(len(r) for r in rows)
        table = [markdown_row(r + [""] * (width - len(r))) for r in rows]
        header = table[0] + "\n" + markdown_row(["---"] * width)
        for text in split_rows(header, table[1:] or [markdown_row([""] * width)]):
            if total + len(text) > max_chars:
                truncated = True
                break
            parts.append({"text": text, "sheet": name})
            total += len(text)
        if truncated:
            break
    if not parts:
        raise AttachmentError("ไม่พบข้อมูลในไฟล์ Excel นี้")
    return ReadFile("Excel", parts, truncated=truncated)


def shared_strings(root: Any) -> list[str]:
    if root is None:
        return []
    out = []
    for si in root.iter(f"{_S}si"):  # direct text or rich-text runs; phonetic hints (rPh) are left out
        texts = [t.text or "" for t in si.findall(f"{_S}t")]
        texts += [t.text or "" for r in si.findall(f"{_S}r") for t in r.findall(f"{_S}t")]
        out.append("".join(texts))
    return out


def date_styles(root: Any) -> set[int]:
    """Indexes of the cell styles whose number format shows a date."""
    if root is None:
        return set()
    custom = set()
    formats = root.find(f"{_S}numFmts")
    for fmt in formats.findall(f"{_S}numFmt") if formats is not None else []:
        code = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", fmt.get("formatCode", "")).lower()
        if re.search(r"[dy]", code):
            custom.add(int(fmt.get("numFmtId", "0")))
    xfs = root.find(f"{_S}cellXfs")
    styles = xfs.findall(f"{_S}xf") if xfs is not None else []
    return {i for i, xf in enumerate(styles) if int(xf.get("numFmtId", "0")) in _DATE_FORMAT_IDS | custom}


def column_index(ref: str) -> int:
    match = _CELL_REF.match(ref or "")
    if not match:
        return -1
    n = 0
    for ch in match.group(1):
        n = n * 26 + ord(ch) - 64
    return n - 1


def number_text(raw: str) -> str:
    try:
        value = float(raw)
    except ValueError:
        return raw
    return str(int(value)) if value.is_integer() and abs(value) < 1e15 else format(value, ".12g")


def cell_text(cell: Any, strings: list[str], dates: set[int], epoch: date) -> str:
    kind = cell.get("t")
    v = cell.find(f"{_S}v")
    raw = v.text if v is not None and v.text is not None else ""
    if kind == "s":
        try:
            return strings[int(raw)]
        except (ValueError, IndexError):
            return ""
    if kind == "inlineStr":
        return "".join(t.text or "" for t in cell.iter(f"{_S}t"))
    if kind == "b":
        return "TRUE" if raw == "1" else "FALSE" if raw else ""
    if kind in ("str", "e"):
        return raw
    if raw and int(cell.get("s", "0") or 0) in dates:
        try:
            return (epoch + timedelta(days=float(raw))).isoformat()
        except (ValueError, OverflowError):
            return raw
    return number_text(raw) if raw else ""


def sheet_rows(root: Any, strings: list[str], dates: set[int], epoch: date) -> list[list[str]]:
    rows = []
    for row in root.iter(f"{_S}row"):
        values: dict[int, str] = {}
        for i, cell in enumerate(row.findall(f"{_S}c")):
            col = column_index(cell.get("r", ""))
            col = i if col < 0 else col
            if col >= MAX_COLUMNS:
                continue
            text = cell_text(cell, strings, dates, epoch).strip()
            if text:
                values[col] = text
        if values:
            rows.append([values.get(c, "") for c in range(max(values) + 1)])
    if not rows:
        return []
    first = min(min((c for c, v in enumerate(r) if v), default=0) for r in rows)  # drop empty leading columns
    return [r[first:] for r in rows]


def markdown_row(cells: list[str]) -> str:
    return "| " + " | ".join(c.replace("|", "\\|").replace("\n", " ") for c in cells) + " |"


# --- stored attachments and the evidence of a question ----------------------------------------------


def new_attachment(user_id: str, name: str, content_type: str, size: int, read: ReadFile) -> dict:
    return {
        "id": "ATT-" + uuid.uuid4().hex[:12].upper(),
        "userId": user_id,
        "name": name,
        "content_type": content_type or "",
        "kind": read.kind,
        "size": size,
        "pages": read.pages,
        "chars": read.chars,
        "truncated": read.truncated,
        "parts": read.parts,
    }


def describe(attachment: dict) -> str:
    """For example "รายงาน.pdf (PDF 12 หน้า)"."""
    detail = attachment.get("kind", "")
    if attachment.get("pages"):
        detail += f" {attachment['pages']} หน้า"
    sheets = list(dict.fromkeys(p["sheet"] for p in attachment.get("parts", []) if p.get("sheet")))
    if sheets:
        detail += f" {len(sheets)} ชีต"
    return f"{attachment.get('name', '')} ({detail.strip()})" if detail else attachment.get("name", "")


def summary(attachment: dict) -> dict:
    """What a chat message keeps about its files."""
    return {k: attachment.get(k) for k in ("id", "name", "kind", "size", "pages")}


def attachment_view(attachment: dict, preview: bool = False) -> dict:
    view = {
        **summary(attachment),
        "content_type": attachment.get("content_type", ""),
        "chars": attachment.get("chars", 0),
        "parts": len(attachment.get("parts", [])),
        "sheets": list(dict.fromkeys(p["sheet"] for p in attachment.get("parts", []) if p.get("sheet"))),
        "truncated": bool(attachment.get("truncated")),
        "description": describe(attachment),
        "conversation_id": attachment.get("chat_conversation_id"),
        "createdAt": attachment.get("createdAt"),
    }
    if preview:
        view["preview"] = "\n\n".join(p["text"] for p in attachment.get("parts", [])[:2])[:1500]
    return view


def grams(text: str) -> set[str]:
    """Character trigrams: Thai has no spaces between words, so words cannot be split reliably."""
    flat = re.sub(r"\s+", " ", text.lower())
    return {flat[i : i + 3] for i in range(max(len(flat) - 2, 0))}


def part_label(part: dict, index: int) -> str:
    if part.get("page"):
        return f"หน้า {part['page']}"
    if part.get("sheet"):
        return f"ชีต {part['sheet']}"
    return f"ส่วนที่ {index + 1}"


def select_parts(attachments: list[dict], question: str, budget: int) -> tuple[list[Evidence], list[str]]:
    """Evidence for a question: every part when the files fit in `budget` characters, otherwise the first
    part of each file and then the parts sharing the most trigrams with the question, in file order.
    Also returns notes that tell the answer model which files it has and what was left out."""
    entries = [(a, i, p) for a in attachments for i, p in enumerate(a.get("parts", []))]
    chosen: set[tuple[str, int]] = set()
    if sum(len(p["text"]) for _, _, p in entries) <= budget:
        chosen = {(a["id"], i) for a, i, _ in entries}
    else:
        wanted = grams(question)
        ranked = sorted(entries, key=lambda e: (e[1] != 0, -len(wanted & grams(e[2]["text"])), e[1]))
        used = 0
        for a, i, p in ranked:
            if used + len(p["text"]) > budget:
                continue
            chosen.add((a["id"], i))
            used += len(p["text"])
    evidence = [
        Evidence(
            id=f"{a['id']}#{i + 1}",
            skill_id="attachment",
            source_type="attachment",
            title=a.get("name", ""),
            content=p["text"],
            page=str(p["page"]) if p.get("page") else None,
            sheet=p.get("sheet"),
            extra={"attachment_id": a["id"]},
        )
        for a, i, p in entries
        if (a["id"], i) in chosen
    ]
    names = ", ".join(describe(a) for a in attachments)
    notes = [
        f"ผู้ใช้แนบไฟล์ในบทสนทนานี้: {names} หลักฐานจากไฟล์แนบมีชื่อไฟล์เป็นหัวข้อ "
        "ถ้าคำถามถามถึงไฟล์ที่แนบ เอกสารนี้ หรือไฟล์นี้ ให้ตอบจากไฟล์แนบเป็นหลักและอ้างอิงด้วยเลข [docN] ของไฟล์แนบ"
    ]
    for a in attachments:
        parts = a.get("parts", [])
        sent = [part_label(p, i) for i, p in enumerate(parts) if (a["id"], i) in chosen]
        if len(sent) < len(parts):
            notes.append(f"ไฟล์แนบ {a.get('name')} ยาวเกินกว่าจะส่งทั้งหมด ส่วนที่ส่งมามีเฉพาะ {', '.join(dict.fromkeys(sent)) or 'ไม่มี'}")
        if a.get("truncated"):
            notes.append(f"ไฟล์แนบ {a.get('name')} ยาวเกินที่ระบบเก็บได้ ระบบอ่านไว้เฉพาะช่วงต้นของไฟล์")
    return evidence, notes
