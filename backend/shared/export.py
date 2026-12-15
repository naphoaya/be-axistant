"""Word (.docx) and Excel (.xlsx) files of an answer, for scheduled task results and chat answers.
PowerPoint (.pptx) files are in export_pptx.py, from the same blocks.

The files are written as Office Open XML with the standard library (zipfile), so no Office library is
needed on the server. The answer's Markdown is read into blocks: headings, paragraphs, bullet and numbered
lists, tables, quotes and code. [docN] citation marks become [N], numbered like the sources list.

Word: title, details (instruction, run time), the answer, then a sources table.
Excel: sheet "ผลลัพธ์" with the details and the answer text, one sheet per Markdown table (numbers as
numbers, header row frozen with a filter), and sheet "แหล่งอ้างอิง".

A report (ExportDocument.sections, such as every run of a scheduled task) puts the sections one after
another, each with its heading, answer and sources: in Word a sources table under each section, in Excel
the tables as "<short> ตาราง N" sheets and one sources sheet with a column for the section.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from xml.sax.saxutils import escape

FONT = "Tahoma"
HEAD_FILL = "1F4E78"
DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
INVALID_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
DOC_REF = re.compile(r"\[doc(\d+)\]")
THAI_MARKS = re.compile("[ัิ-ฺ็-๎]")  # vowels and tone marks above or below a letter
FILENAME_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


@dataclass
class ExportSection:
    """One part of a report, such as one run of a scheduled task. Its [docN] marks number its own citations."""

    heading: str
    answer: str
    details: list[tuple[str, str]] = field(default_factory=list)
    citations: list[dict] = field(default_factory=list)
    short: str = ""  # a few words for sheet names and the sources sheet, e.g. "รอบ 2"


@dataclass
class ExportDocument:
    title: str
    answer: str = ""
    details: list[tuple[str, str]] = field(default_factory=list)  # (label, value) shown above the answer
    citations: list[dict] = field(default_factory=list)
    author: str = "Metro Systems"
    created: datetime = field(default_factory=lambda: datetime.now(UTC))
    sections: list[ExportSection] = field(default_factory=list)  # a report; answer and citations are then unused
    section_label: str = "ส่วน"  # the sources sheet column of a report, and the start of a section's default short

    def parts(self) -> list[ExportSection]:
        """The sections of a report, or the one answer as a section without a heading."""
        return self.sections or [ExportSection("", self.answer, citations=self.citations)]

    def short(self, index: int) -> str:
        return self.parts()[index].short or f"{self.section_label} {index + 1}"


@dataclass
class ExportFile:
    name: str
    content_type: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)

    @property
    def chunks(self):
        return [self.data]

    inline = False


def safe_name(filename: str) -> str:
    return re.sub(r"\s+", " ", FILENAME_UNSAFE.sub(" ", filename)).strip()[:120] or "export"


# The last part of a chat fallback answer (uc01_chat/composer.py fallback_text): where to ask for more.
# It is for the chat, so a file made from the answer leaves it out.
FALLBACK_HINT = "ลองระบุรายละเอียดเพิ่ม"


def file_body(answer: str) -> str:
    """The answer the user asked to have as a file, without the chat hint a partial answer ends with."""
    cut = answer.rfind("\n\n" + FALLBACK_HINT)
    return answer[:cut].rstrip() if cut > 0 else answer


HEADING_LINE = re.compile(r"^ {0,3}#{1,6}\s+(.+?)(?:\s+#+)?\s*$")


def document_title(markdown: str) -> tuple[str, str]:
    """The title of an answer written as a file (its first line, when that is a Markdown heading) and the
    text after it. ("", markdown) when the answer does not start with a heading."""
    lines = markdown.split("\n")
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        match = HEADING_LINE.match(line)
        if not match:
            break
        title = " ".join(plain(re.sub(r"\[doc\d+\]", "", match.group(1))).split())
        if title:
            return title, "\n".join(lines[index + 1 :]).strip("\n")
        break
    return "", markdown


HEADING_MARK = re.compile(r"^( {0,3})(#{1,6})(?=\s)", re.MULTILINE)


def promote_headings(markdown: str) -> str:
    """Headings moved up so the highest is level 1, for the body of a file whose title was taken out."""
    levels = [len(m.group(2)) for m in HEADING_MARK.finditer(markdown)]
    shift = min(levels) - 1 if levels else 0
    if shift <= 0:
        return markdown
    return HEADING_MARK.sub(lambda m: m.group(1) + m.group(2)[shift:], markdown)


def build(document: ExportDocument, fmt: str, filename: str) -> ExportFile:
    filename = safe_name(filename)
    if fmt == "docx":
        return ExportFile(f"{filename}.docx", DOCX_TYPE, build_docx(document))
    if fmt == "xlsx":
        return ExportFile(f"{filename}.xlsx", XLSX_TYPE, build_xlsx(document))
    if fmt == "pptx":
        from backend.shared.export_pptx import PPTX_TYPE, build_pptx  # export_pptx builds on this module

        return ExportFile(f"{filename}.pptx", PPTX_TYPE, build_pptx(document))
    raise ValueError(f"Unknown export format {fmt!r}; use docx, xlsx or pptx")


# Markdown blocks

@dataclass
class Block:
    kind: str  # heading, paragraph, bullet, number, table, quote, code, rule
    text: str = ""
    level: int = 0
    list_id: int = 0  # numbered lists: a new id restarts at 1
    header: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    align: list[str] = field(default_factory=list)  # tables: "left", "center", "right" or "" per column


HEADING = re.compile(r"(#{1,6})\s+(.*?)\s*#*\s*$")
BULLET = re.compile(r"(\s*)[-*+•]\s+(.*)")
NUMBER = re.compile(r"(\s*)\d{1,3}[.)]\s+(.*)")
RULE = re.compile(r"\s*([-*_])(\s*\1){2,}\s*")
TABLE_SEPARATOR = re.compile(r"\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?\s*")


def clean(text: str) -> str:
    return INVALID_XML.sub("", text or "")


def split_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    cells = re.split(r"(?<!\\)\|", line)
    return [c.strip().replace("\\|", "|") for c in cells]


def column_align(separator: str) -> list[str]:
    """'|---|:---:|---:|' -> ['', 'center', 'right']."""
    out = []
    for cell in split_row(separator):
        cell = cell.strip()
        out.append("center" if cell.startswith(":") and cell.endswith(":") else "right" if cell.endswith(":") else "left" if cell.startswith(":") else "")
    return out


def parse_markdown(text: str) -> list[Block]:
    lines = clean(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[Block] = []
    paragraph: list[str] = []
    list_id = 0
    in_number_list = False
    i = 0

    def flush():
        if paragraph:
            blocks.append(Block("paragraph", " ".join(p.strip() for p in paragraph)))
            paragraph.clear()

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            flush()
            code = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            blocks.append(Block("code", "\n".join(code)))
            i += 1
            continue
        if stripped.startswith("|") and stripped.count("|") >= 2:
            flush()
            table = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                table.append(lines[i])
                i += 1
            rows = [split_row(t) for t in table if not TABLE_SEPARATOR.fullmatch(t)]
            header, body = rows[0], rows[1:]
            width = max(len(r) for r in rows)
            header += [""] * (width - len(header))
            separator = next((t for t in table if TABLE_SEPARATOR.fullmatch(t)), "")
            align = (column_align(separator) + [""] * width)[:width]
            blocks.append(Block("table", header=header, rows=[r + [""] * (width - len(r)) for r in body], align=align))
            in_number_list = False
            continue
        if not stripped:
            flush()
            i += 1
            continue
        if heading := HEADING.fullmatch(stripped):
            flush()
            blocks.append(Block("heading", heading.group(2), level=len(heading.group(1))))
            in_number_list = False
        elif RULE.fullmatch(line):
            flush()
            blocks.append(Block("rule"))
            in_number_list = False
        elif bullet := BULLET.fullmatch(line):
            flush()
            blocks.append(Block("bullet", bullet.group(2), level=min(len(bullet.group(1).expandtabs(4)) // 2, 2)))
        elif number := NUMBER.fullmatch(line):
            flush()
            level = min(len(number.group(1).expandtabs(4)) // 2, 2)
            if not in_number_list and level == 0:
                list_id += 1
            in_number_list = True
            blocks.append(Block("number", number.group(2), level=level, list_id=list_id))
        elif stripped.startswith(">"):
            flush()
            blocks.append(Block("quote", stripped.lstrip("> ").strip()))
        elif paragraph or not blocks or blocks[-1].kind not in ("bullet", "number") or not line.startswith(" "):
            paragraph.append(stripped)
            if blocks and blocks[-1].kind != "number":
                in_number_list = False
        else:  # an indented line under a list item continues it
            blocks[-1].text += " " + stripped
        i += 1
    flush()
    return blocks


INLINE = re.compile(
    r"\*\*(?P<b>.+?)\*\*|__(?P<b2>.+?)__|(?<![\w*])\*(?P<i>[^*\s](?:[^*]*[^*\s])?)\*(?!\w)"
    r"|`(?P<c>[^`]+)`|\[(?P<lt>[^\]]+)\]\((?P<lu>https?://[^)\s]+)\)"
)


def runs(text: str) -> list[tuple[str, bool, bool]]:
    """(text, bold, italic) pieces of one line of Markdown."""
    text = DOC_REF.sub(r"[\1]", text)
    pieces: list[tuple[str, bool, bool]] = []
    pos = 0
    for m in INLINE.finditer(text):
        if m.start() > pos:
            pieces.append((text[pos : m.start()], False, False))
        if m.group("b") or m.group("b2"):
            pieces.append((m.group("b") or m.group("b2"), True, False))
        elif m.group("i"):
            pieces.append((m.group("i"), False, True))
        elif m.group("c"):
            pieces.append((m.group("c"), False, False))
        else:
            pieces.append((f"{m.group('lt')} ({m.group('lu')})", False, False))
        pos = m.end()
    if pos < len(text):
        pieces.append((text[pos:], False, False))
    return [p for p in pieces if p[0]]


def plain(text: str) -> str:
    return "".join(p[0] for p in runs(text))


def citation_rows(citations: list[dict]) -> list[list[str]]:
    rows = []
    for n, c in enumerate(citations, 1):
        where = []
        if c.get("page"):
            where.append(f"หน้า {c['page']}")
        if c.get("sheet"):
            where.append(f"ชีต {c['sheet']}")
        if c.get("cell"):
            where.append(f"เซลล์ {c['cell']}")
        link = c.get("url") if str(c.get("url", "")).startswith("http") else ""
        rows.append([str(n), c.get("title") or c.get("filepath") or "", c.get("filepath") or "", ", ".join(where), link])
    return rows


def _core_xml(document: ExportDocument) -> str:
    stamp = document.created.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:dcmitype="http://purl.org/dc/dcmitype/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{escape(clean(document.title))}</dc:title>"
        f"<dc:creator>{escape(document.author)}</dc:creator>"
        f"<cp:lastModifiedBy>{escape(document.author)}</cp:lastModifiedBy>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{stamp}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{stamp}</dcterms:modified>'
        "</cp:coreProperties>"
    )


def _zip(parts: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for name, xml in parts.items():  # [Content_Types].xml first
            z.writestr(name, xml.encode("utf-8"))
    return buffer.getvalue()


# Word

W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'


def _w_run(text: str, bold: bool = False, italic: bool = False, color: str | None = None, mono: bool = False) -> str:
    props = ""
    if mono:
        props += '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/>'
    if bold:
        props += "<w:b/><w:bCs/>"
    if italic:
        props += "<w:i/><w:iCs/>"
    if color:
        props += f'<w:color w:val="{color}"/>'
    rpr = f"<w:rPr>{props}</w:rPr>" if props else ""
    out = []
    for n, part in enumerate(clean(text).split("\n")):
        if n:
            out.append(f"<w:r>{rpr}<w:br/></w:r>")
        out.append(f'<w:r>{rpr}<w:t xml:space="preserve">{escape(part.replace(chr(9), "    "))}</w:t></w:r>')
    return "".join(out)


def _w_par(content: str, style: str | None = None, extra: str = "") -> str:
    ppr = (f'<w:pStyle w:val="{style}"/>' if style else "") + extra
    return f"<w:p>{f'<w:pPr>{ppr}</w:pPr>' if ppr else ''}{content}</w:p>"


def _w_inline(text: str, color: str | None = None) -> str:
    return "".join(_w_run(t, b, i, color) for t, b, i in runs(text))


def is_number_cell(text: str) -> bool:
    """A table cell that holds a number or a percent, citation marks after it allowed."""
    base = split_refs(plain(text))[0].strip()
    return bool(base) and (bool(NUMBER_TEXT.fullmatch(base)) or bool(PERCENT_TEXT.fullmatch(base)))


def table_align(rows: list[list[str]], align: list[str], columns: int) -> list[str]:
    """Column alignment from the Markdown separator; a column with no mark is right-aligned when it holds only numbers."""
    out = []
    for c in range(columns):
        mark = align[c] if c < len(align) else ""
        values = [row[c] for row in rows if c < len(row) and plain(row[c]).strip()]
        out.append(mark or ("right" if values and all(is_number_cell(v) for v in values) else "left"))
    return out


PAGE_TWIPS = 9638  # A4 width less 2 cm margins, in twentieths of a point
CHAR_TWIPS = 110  # one character of 10 pt Tahoma, about
CELL_TWIPS = 260  # the left and right cell margins and a little room
WORD_CHARS = 12  # a column has room for words up to this long; longer words, URLs and Thai runs wrap


def table_widths(header: list[str], rows: list[list[str]], total: int = PAGE_TWIPS) -> list[int]:
    """Column widths that add up to the page width, so a column of numbers or short codes stays narrow.
    A table whose text fits on one line per cell gives each column what it needs, and the room left goes
    to the columns of text, by size; columns of numbers, or empty ones, keep what they need. A longer
    table gives each column room for its longest word, then shares the rest by how much more each needs.
    Thai vowel and tone marks take no width."""
    columns = len(header)
    want, least = [1.0] * columns, [1.0] * columns
    for r, row in enumerate([header, *rows]):
        scale = 1.1 if r == 0 else 1.0  # the header row is bold
        for c in range(columns):
            text = THAI_MARKS.sub("", plain(row[c] if c < len(row) else ""))
            longest = max(len(line) for line in text.split("\n"))
            word = min(max((len(w) for w in text.split()), default=0), WORD_CHARS)
            want[c] = max(want[c], longest * scale)
            least[c] = max(least[c], word * scale)
    want = [CELL_TWIPS + CHAR_TWIPS * w for w in want]
    least = [CELL_TWIPS + CHAR_TWIPS * w for w in least]
    if sum(least) >= total:  # very many columns
        widths = [w * total / sum(least) for w in least]
    elif sum(want) <= total:
        numbers = [all(is_number_cell(row[c]) for row in rows if c < len(row) and plain(row[c]).strip()) for c in range(columns)]
        grow = [0 if n else w for w, n in zip(want, numbers)]
        grow = grow if any(grow) else want  # only numbers: in proportion
        widths = [w + g * (total - sum(want)) / sum(grow) for w, g in zip(want, grow)]
    else:
        share = (total - sum(least)) / (sum(want) - sum(least))
        widths = [low + (w - low) * share for w, low in zip(want, least)]
    out = [int(w) for w in widths]
    out[out.index(max(out))] += total - sum(out)
    return out


def _w_table(header: list[str], rows: list[list[str]], align: list[str] | None = None) -> str:
    """A table with fixed column widths (table_widths), so Word keeps it inside the page and wraps long
    text in its cell. With automatic layout Word widens columns to fit long text and the table runs off
    the right edge of the page."""
    columns = len(header)
    widths = table_widths(header, rows)
    grid = "".join(f'<w:gridCol w:w="{w}"/>' for w in widths)
    jcs = table_align(rows, align or [], columns)

    def cell(text: str, width: int, head: bool, jc: str) -> str:
        shade = f'<w:shd w:val="clear" w:color="auto" w:fill="{HEAD_FILL}"/>' if head else ""
        body = "".join(_w_run(t, True, i, "FFFFFF") for t, _, i in runs(text)) if head else _w_inline(text)
        ppr = '<w:spacing w:after="0"/>' + (f'<w:jc w:val="{jc}"/>' if jc != "left" else "")
        return f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/>{shade}</w:tcPr>{_w_par(body, extra=ppr)}</w:tc>'

    out = [
        f'<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/><w:tblW w:w="{sum(widths)}" w:type="dxa"/>'
        '<w:tblLayout w:type="fixed"/></w:tblPr>',
        f"<w:tblGrid>{grid}</w:tblGrid>",
        '<w:tr><w:trPr><w:tblHeader/></w:trPr>' + "".join(cell(h, w, True, j) for h, w, j in zip(header, widths, jcs)) + "</w:tr>",
    ]
    for row in rows:
        out.append("<w:tr>" + "".join(cell(v, w, False, j) for v, w, j in zip(row, widths, jcs)) + "</w:tr>")
    out.append("</w:tbl>")
    return "".join(out) + _w_par("")


def build_docx(document: ExportDocument) -> bytes:
    body: list[str] = [_w_par(_w_run(document.title), "Title")]
    for label, value in document.details:
        body.append(_w_par(_w_run(f"{label}: ", True) + _w_run(value), "Details"))
    report = bool(document.sections)
    shift = 1 if report or document.details else 0  # answer headings go under "ผลลัพธ์" or the section heading
    num_ids: dict[tuple[int, int], int] = {}  # (section, list id) -> numId; numId 1 is the bullet list
    for index, part in enumerate(document.parts()):
        blocks = parse_markdown(part.answer)
        for list_id in sorted({b.list_id for b in blocks if b.kind == "number"}):
            num_ids[(index, list_id)] = len(num_ids) + 2
        if report:
            body.append(_w_par(_w_run(part.heading), "Heading1"))
            for label, value in part.details:
                body.append(_w_par(_w_run(f"{label}: ", True) + _w_run(value), "Details"))
        elif document.details:
            body.append(_w_par(_w_run("ผลลัพธ์"), "Heading1"))
        for b in blocks:
            if b.kind == "heading":
                body.append(_w_par(_w_inline(b.text), f"Heading{min(b.level + shift, 3)}"))
            elif b.kind == "paragraph":
                body.append(_w_par(_w_inline(b.text)))
            elif b.kind in ("bullet", "number"):
                num = 1 if b.kind == "bullet" else num_ids[(index, b.list_id)]
                body.append(_w_par(_w_inline(b.text), "ListParagraph", f'<w:numPr><w:ilvl w:val="{b.level}"/><w:numId w:val="{num}"/></w:numPr>'))
            elif b.kind == "quote":
                body.append(_w_par(_w_inline(b.text), "Quote"))
            elif b.kind == "code":
                body.append(_w_par(_w_run(b.text, mono=True), "Code"))
            elif b.kind == "rule":
                body.append(_w_par("", extra='<w:pBdr><w:bottom w:val="single" w:sz="4" w:space="1" w:color="BFBFBF"/></w:pBdr>'))
            elif b.kind == "table":
                body.append(_w_table(b.header, b.rows, b.align))
        if part.citations:
            body.append(_w_par(_w_run("แหล่งอ้างอิง"), "Heading2" if report else "Heading1"))
            body.append(_w_table(["ลำดับ", "เอกสาร", "ตำแหน่ง", "ลิงก์"], [[r[0], r[1], r[3], r[4]] for r in citation_rows(part.citations)], ["left"] * 4))
    section = (
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" w:header="709" w:footer="709" w:gutter="0"/></w:sectPr>'
    )
    xml = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<w:document {W_NS}><w:body>{"".join(body)}{section}</w:body></w:document>'

    nums = ['<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'] + [
        f'<w:num w:numId="{n}"><w:abstractNumId w:val="1"/><w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride></w:num>'
        for n in num_ids.values()
    ]
    return _zip(
        {
            "[Content_Types].xml": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="xml" ContentType="application/xml"/>'
                '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
                '<Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
                '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
                "</Types>"
            ),
            "_rels/.rels": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
                '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
                "</Relationships>"
            ),
            "word/_rels/document.xml.rels": (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>'
                "</Relationships>"
            ),
            "word/document.xml": xml,
            "word/styles.xml": DOCX_STYLES,
            "word/numbering.xml": DOCX_NUMBERING.replace("<!--nums-->", "".join(nums)),
            "docProps/core.xml": _core_xml(document),
        }
    )


def _w_style(style_id: str, name: str, ppr: str = "", rpr: str = "", kind: str = "paragraph") -> str:
    return (
        f'<w:style w:type="{kind}" w:styleId="{style_id}"><w:name w:val="{name}"/><w:basedOn w:val="Normal"/><w:qFormat/>'
        f"{f'<w:pPr>{ppr}</w:pPr>' if ppr else ''}{f'<w:rPr>{rpr}</w:rPr>' if rpr else ''}</w:style>"
    )


DOCX_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f'<w:styles {W_NS}>'
    "<w:docDefaults><w:rPrDefault><w:rPr>"
    f'<w:rFonts w:ascii="{FONT}" w:hAnsi="{FONT}" w:eastAsia="{FONT}" w:cs="{FONT}"/>'
    '<w:sz w:val="20"/><w:szCs w:val="20"/><w:lang w:val="en-US" w:bidi="th-TH"/>'
    "</w:rPr></w:rPrDefault>"
    '<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="288" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
    + _w_style("Title", "Title", '<w:spacing w:after="200"/>', '<w:b/><w:bCs/><w:sz w:val="32"/><w:szCs w:val="32"/>')
    + _w_style("Details", "Details", '<w:spacing w:after="60"/>', '<w:color w:val="404040"/>')
    + _w_style("Heading1", "heading 1", '<w:keepNext/><w:spacing w:before="240" w:after="120"/><w:outlineLvl w:val="0"/>', f'<w:b/><w:bCs/><w:color w:val="{HEAD_FILL}"/><w:sz w:val="28"/><w:szCs w:val="28"/>')
    + _w_style("Heading2", "heading 2", '<w:keepNext/><w:spacing w:before="200" w:after="100"/><w:outlineLvl w:val="1"/>', f'<w:b/><w:bCs/><w:color w:val="{HEAD_FILL}"/><w:sz w:val="24"/><w:szCs w:val="24"/>')
    + _w_style("Heading3", "heading 3", '<w:keepNext/><w:spacing w:before="160" w:after="80"/><w:outlineLvl w:val="2"/>', '<w:b/><w:bCs/><w:sz w:val="22"/><w:szCs w:val="22"/>')
    + _w_style("ListParagraph", "List Paragraph", '<w:spacing w:after="60"/><w:contextualSpacing/>')
    + _w_style("Quote", "Quote", '<w:pBdr><w:left w:val="single" w:sz="12" w:space="8" w:color="BFBFBF"/></w:pBdr><w:ind w:left="567"/>', '<w:color w:val="404040"/>')
    + _w_style("Code", "Code", '<w:shd w:val="clear" w:color="auto" w:fill="F2F2F2"/><w:spacing w:after="120" w:line="240" w:lineRule="auto"/>', '<w:sz w:val="18"/><w:szCs w:val="18"/>')
    + '<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:tblPr>'
    '<w:tblBorders><w:top w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/><w:left w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
    '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/><w:right w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
    '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/><w:insideV w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/></w:tblBorders>'
    '<w:tblCellMar><w:top w:w="40" w:type="dxa"/><w:left w:w="100" w:type="dxa"/><w:bottom w:w="40" w:type="dxa"/><w:right w:w="100" w:type="dxa"/></w:tblCellMar>'
    "</w:tblPr></w:style>"
    "</w:styles>"
)


def _w_levels(formats: list[tuple[str, str]]) -> str:
    return "".join(
        f'<w:lvl w:ilvl="{n}"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/><w:lvlText w:val="{text}"/><w:lvlJc w:val="left"/>'
        f'<w:pPr><w:ind w:left="{567 * (n + 1)}" w:hanging="283"/></w:pPr>'
        f'<w:rPr><w:rFonts w:ascii="{FONT}" w:hAnsi="{FONT}" w:cs="{FONT}"/></w:rPr></w:lvl>'
        for n, (fmt, text) in enumerate(formats)
    )


DOCX_NUMBERING = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    f"<w:numbering {W_NS}>"
    '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="hybridMultilevel"/>'
    + _w_levels([("bullet", "•"), ("bullet", "-"), ("bullet", "•")])
    + "</w:abstractNum>"
    '<w:abstractNum w:abstractNumId="1"><w:multiLevelType w:val="hybridMultilevel"/>'
    + _w_levels([("decimal", "%1."), ("lowerLetter", "%2."), ("lowerRoman", "%3.")])
    + "</w:abstractNum><!--nums--></w:numbering>"
)


# Excel

NUMBER_TEXT = re.compile(r"-?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?")
PERCENT_TEXT = re.compile(r"-?\d+(\.\d+)?%")
SHEET_UNSAFE = re.compile(r"[\[\]:*?/\\]")
# Cell styles (index into cellXfs of XLSX_STYLES)
S_TITLE, S_LABEL, S_TEXT, S_HEAD, S_CELL, S_INT, S_DEC, S_PCT, S_BOLD, S_GENERAL_NUM = 1, 2, 3, 4, 5, 6, 7, 8, 9, 10
S_DECIMALS = {1: 11, 2: S_DEC, 3: 12, 4: 13, 5: 14, 6: 15}  # a number keeps the decimal places it was written with
TRAILING_REFS = re.compile(r"(?:\s*\[\d+\])+\s*$")


def split_refs(text: str) -> tuple[str, list[str]]:
    """'8.0551 [1]' -> ('8.0551', ['[1]']): citation marks written after a value in a table cell."""
    match = TRAILING_REFS.search(text)
    if not match or not text[: match.start()].strip():
        return text, []
    return text[: match.start()].strip(), re.findall(r"\[\d+\]", match.group())


def _col(n: int) -> str:
    name = ""
    while n:
        n, r = divmod(n - 1, 26)
        name = chr(65 + r) + name
    return name


def _x_value(value: str, style: int) -> tuple[str, str, int]:
    """(type, xml value, style) for a table cell: plain numbers and percents become numbers."""
    text = clean(value).strip()
    if PERCENT_TEXT.fullmatch(text):
        return "n", repr(float(text[:-1]) / 100), S_PCT
    if NUMBER_TEXT.fullmatch(text):
        digits = text.lstrip("-").replace(",", "")
        if (len(digits.split(".")[0]) > 1 and digits.startswith("0")) or len(digits.replace(".", "")) > 15:
            return "s", text, style  # a code or an id, not a number
        number = text.replace(",", "")
        if "." in number:
            return "n", number, S_DECIMALS[min(len(number.split(".")[1]), 6)]
        return "n", number, S_INT if "," in text else S_GENERAL_NUM
    return "s", text, style


def _x_cell(ref: str, value: str, style: int, as_number: bool = False, bold: bool = False) -> str:
    kind, text, style = _x_value(value, style) if as_number else ("s", clean(value), style)
    style += BOLD if bold else 0
    if kind == "n":
        return f'<c r="{ref}" s="{style}"><v>{text}</v></c>'
    if not text:
        return f'<c r="{ref}" s="{style}"/>'
    return f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{escape(text[:32767])}</t></is></c>'


def _x_sheet(rows: list[list[tuple]], widths: list[float], freeze: bool = False, filter_ref: str | None = None) -> str:
    """rows of (value, style, as_number) or (value, style, as_number, bold) cells."""
    out = []
    for r, row in enumerate(rows, 1):
        cells = "".join(_x_cell(f"{_col(c)}{r}", *cell) for c, cell in enumerate(row, 1) if cell[0] or cell[1])
        out.append(f'<row r="{r}">{cells}</row>')
    view = (
        '<sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/></sheetView>'
        if freeze
        else '<sheetView workbookViewId="0"/>'
    )
    cols = "".join(f'<col min="{n}" max="{n}" width="{w:.1f}" customWidth="1"/>' for n, w in enumerate(widths, 1))
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>'  # without it Excel ignores fitToWidth below
        f'<sheetViews>{view}</sheetViews><sheetFormatPr defaultRowHeight="15"/>'
        f"<cols>{cols}</cols><sheetData>{''.join(out)}</sheetData>"
        + (f'<autoFilter ref="{filter_ref}"/>' if filter_ref else "")
        + '<pageMargins left="0.5" right="0.5" top="0.75" bottom="0.75" header="0.3" footer="0.3"/>'
        '<pageSetup paperSize="9" orientation="landscape" fitToWidth="1" fitToHeight="0"/>'
        "</worksheet>"
    )


def _width(values: list[str], least: float = 8, most: float = 60) -> float:
    longest = max((len(v) for v in values if v), default=0)
    return max(least, min(most, longest * 1.1 + 2))


def _sheet_name(name: str, taken: set[str]) -> str:
    base = SHEET_UNSAFE.sub(" ", name).strip("' ")[:31] or "Sheet"
    candidate, n = base, 2
    while candidate.lower() in taken:
        suffix = f" ({n})"
        candidate, n = base[: 31 - len(suffix)] + suffix, n + 1
    taken.add(candidate.lower())
    return candidate


def build_xlsx(document: ExportDocument) -> bytes:
    taken: set[str] = set()
    sheets: list[tuple[str, str, str | None]] = []  # (name, xml, autofilter range)
    report = bool(document.sections)
    parts = document.parts()
    parsed = [parse_markdown(part.answer) for part in parts]
    table_names: list[list[str]] = []
    for index, blocks in enumerate(parsed):
        prefix = f"{document.short(index)} " if report else ""
        count = sum(1 for b in blocks if b.kind == "table")
        table_names.append([_sheet_name(f"{prefix}ตาราง {n}", taken) for n in range(1, count + 1)])
    result_name = _sheet_name("ผลลัพธ์", taken)
    sources_name = _sheet_name("แหล่งอ้างอิง", taken) if any(part.citations for part in parts) else None

    rows: list[list[tuple[str, int, bool]]] = [[(clean(document.title), S_TITLE, False)], []]
    for label, value in document.details:
        rows.append([(label, S_LABEL, False), (value, S_TEXT, False)])
    if document.details:
        rows.append([])
    for index, (part, blocks, names) in enumerate(zip(parts, parsed, table_names)):
        if report:
            if index:
                rows.append([])
            rows.append([(document.short(index), S_LABEL, False), (part.heading, S_BOLD, False)])
            for label, value in part.details:
                rows.append([(label, S_LABEL, False), (value, S_TEXT, False)])
        table_no = 0
        numbers: dict[tuple[int, int], int] = {}
        for b in blocks:
            if b.kind == "table":
                value, style = f"ตารางอยู่ในชีต {names[table_no]}", S_BOLD
                table_no += 1
            elif b.kind == "heading":
                value, style = plain(b.text), S_BOLD
            elif b.kind == "bullet":
                value, style = "    " * b.level + "- " + plain(b.text), S_TEXT
            elif b.kind == "number":
                key = (b.list_id, b.level)
                numbers[key] = numbers.get(key, 0) + 1
                value, style = f"{'    ' * b.level}{numbers[key]}. {plain(b.text)}", S_TEXT
            elif b.kind in ("paragraph", "quote"):
                value, style = plain(b.text), S_TEXT
            elif b.kind == "code":
                value, style = b.text, S_TEXT
            else:
                continue
            first = not report and document.details and not any(r and r[0][0] == "ผลลัพธ์" for r in rows)
            label = "ผลลัพธ์" if first else ""
            rows.append([(label, S_LABEL if label else 0, False), (value, style, False)])
    sheets.append((result_name, _x_sheet(rows, [18, 110]), None))

    for index, (blocks, names) in enumerate(zip(parsed, table_names)):
        tables = [b for b in blocks if b.kind == "table"]
        for name, table in zip(names, tables):
            header = [plain(h) for h in table.header]
            body = [[plain(v) for v in row] for row in table.rows]
            # A row whose first cell is bold in the answer (a group or a total) stays bold
            bold_rows = [bool(re.fullmatch(r"\*\*.+\*\*", split_refs(DOC_REF.sub(r"[\1]", row[0].strip()))[0])) if row else False for row in table.rows]
            # A number followed by its citation marks ("8.0551 [1]") goes in as a number; the marks are
            # listed under the table, so the column can still be summed and the source is still shown.
            refs: list[str] = []
            for row in body:
                for c, value in enumerate(row):
                    base, marks = split_refs(value)
                    if marks and _x_value(base, S_CELL)[0] == "n":
                        row[c] = base
                        refs += [m for m in marks if m not in refs]
            data = [[(h, S_HEAD, False) for h in header]] + [[(v, S_CELL, True, bold) for v in row] for row, bold in zip(body, bold_rows)]
            widths = [_width([header[c], *(row[c] for row in body)]) for c in range(len(header))]
            if refs:
                where = f"ดูชีต {sources_name or 'แหล่งอ้างอิง'}" + (f" แถวของ{document.short(index)}" if report else "")
                data += [[], [(f"ตัวเลขในตารางนี้อ้างอิง {' '.join(refs)} {where}", 0, False)]]  # no wrap: runs across
            ref = f"A1:{_col(len(header))}{len(body) + 1}"
            sheets.append((name, _x_sheet(data, widths, freeze=True, filter_ref=ref), ref))

    if sources_name:
        header = ["ลำดับ", "เอกสาร", "ไฟล์", "ตำแหน่ง", "ลิงก์"]
        if report:
            header = [document.section_label, *header]
            body = [[document.short(i), *row] for i, part in enumerate(parts) for row in citation_rows(part.citations)]
            number_col = 1
        else:
            body = citation_rows(parts[0].citations)
            number_col = 0
        data = [[(h, S_HEAD, False) for h in header]] + [[(v, S_CELL, c == number_col) for c, v in enumerate(row)] for row in body]
        widths = [_width([header[c], *(row[c] for row in body)]) for c in range(len(header))]
        widths[number_col] = 8
        ref = f"A1:{_col(len(header))}{len(body) + 1}"
        sheets.append((sources_name, _x_sheet(data, widths, freeze=True, filter_ref=ref), ref))

    workbook_sheets = "".join(f'<sheet name="{escape(n, {chr(34): "&quot;"})}" sheetId="{i}" r:id="rId{i}"/>' for i, (n, _, _) in enumerate(sheets, 1))
    names = "".join(
        f'<definedName name="_xlnm._FilterDatabase" localSheetId="{i}" hidden="1">\'{escape(n.replace(chr(39), chr(39) * 2))}\'!{_absolute(ref)}</definedName>'
        for i, (n, _, ref) in enumerate(sheets)
        if ref
    )
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            + "".join(
                f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                for i in range(1, len(sheets) + 1)
            )
            + '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<bookViews><workbookView activeTab="0"/></bookViews><sheets>{workbook_sheets}</sheets>'
            + (f"<definedNames>{names}</definedNames>" if names else "")
            + "</workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(
                f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
                for i in range(1, len(sheets) + 1)
            )
            + f'<Relationship Id="rId{len(sheets) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>"
        ),
        "xl/styles.xml": XLSX_STYLES,
        "docProps/core.xml": _core_xml(document),
    }
    for i, (_, xml, _) in enumerate(sheets, 1):
        parts[f"xl/worksheets/sheet{i}.xml"] = xml
    return _zip(parts)


def _absolute(ref: str) -> str:
    return ":".join(re.sub(r"([A-Z]+)(\d+)", r"$\1$\2", part) for part in ref.split(":"))


XFS = [
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>',
    '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>',
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>',
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>',
    '<xf numFmtId="0" fontId="3" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>',
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>',
    '<xf numFmtId="3" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment vertical="top"/></xf>',
    '<xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment vertical="top"/></xf>',
    '<xf numFmtId="10" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment vertical="top"/></xf>',
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>',
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment vertical="top"/></xf>',
] + [
    f'<xf numFmtId="{n}" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment vertical="top"/></xf>'
    for n in (165, 166, 167, 168, 169)
]
BOLD = len(XFS)  # style + BOLD = the same style in bold

XLSX_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<numFmts count="6"><numFmt numFmtId="164" formatCode="#,##0.00"/><numFmt numFmtId="165" formatCode="#,##0.0"/>'
    '<numFmt numFmtId="166" formatCode="#,##0.000"/><numFmt numFmtId="167" formatCode="#,##0.0000"/>'
    '<numFmt numFmtId="168" formatCode="#,##0.00000"/><numFmt numFmtId="169" formatCode="#,##0.000000"/></numFmts>'
    '<fonts count="4">'
    f'<font><sz val="10"/><name val="{FONT}"/><family val="2"/></font>'
    f'<font><b/><sz val="10"/><name val="{FONT}"/><family val="2"/></font>'
    f'<font><b/><sz val="14"/><name val="{FONT}"/><family val="2"/></font>'
    f'<font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="{FONT}"/><family val="2"/></font>'
    "</fonts>"
    '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
    f'<fill><patternFill patternType="solid"><fgColor rgb="FF{HEAD_FILL}"/><bgColor indexed="64"/></patternFill></fill></fills>'
    '<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>'
    '<border><left style="thin"><color rgb="FFBFBFBF"/></left><right style="thin"><color rgb="FFBFBFBF"/></right>'
    '<top style="thin"><color rgb="FFBFBFBF"/></top><bottom style="thin"><color rgb="FFBFBFBF"/></bottom><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    f'<cellXfs count="{len(XFS) * 2}">'
    + "".join(XFS)
    + "".join(x.replace('fontId="0"', 'fontId="1" applyFont="1"', 1) for x in XFS)  # bold copies at +BOLD
    + "</cellXfs>"
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    "</styleSheet>"
)
