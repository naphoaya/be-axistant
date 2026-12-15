"""PowerPoint (.pptx) files of an answer, written as Office Open XML with the standard library like the
Word and Excel files in export.py.

Slides are 16:9 with text boxes and tables placed on a blank layout, so the file needs no template:
- a title slide with the title and details (instruction, run time)
- the answer's Markdown split into slides at its highest headings; text that does not fit goes on to a
  slide titled "(ต่อ)", and a long table is split over slides with its header repeated
- sources as a table at the end

A report (ExportDocument.sections) has a slide for each section's heading and details, then the
section's slides and its sources, as Word puts a sources table under each section.
"""

from __future__ import annotations

from xml.sax.saxutils import escape

from backend.shared.export import (
    FONT,
    HEAD_FILL,
    THAI_MARKS,
    Block,
    ExportDocument,
    _core_xml,
    _zip,
    citation_rows,
    clean,
    parse_markdown,
    plain,
    runs,
    table_align,
)

PPTX_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

EMU_INCH = 914400
EMU_PT = 12700
SLIDE_W, SLIDE_H = 12192000, 6858000  # 13.333 x 7.5 inches
MARGIN_X = int(0.6 * EMU_INCH)
CONTENT_W = SLIDE_W - 2 * MARGIN_X
TITLE_Y, TITLE_H = int(0.35 * EMU_INCH), int(0.95 * EMU_INCH)
RULE_Y = TITLE_Y + TITLE_H + int(0.05 * EMU_INCH)
BODY_Y = int(1.55 * EMU_INCH)
BODY_H = SLIDE_H - int(0.6 * EMU_INCH) - BODY_Y
GAP = int(0.15 * EMU_INCH)

TEXT = "262626"
MUTED = "595959"
LINE = "BFBFBF"
BAND = "EEF2F7"
NS = (
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
)


def _attr(value: str) -> str:
    return escape(clean(value), {'"': "&quot;"})


def lines_needed(text: str, width: int, size: float) -> int:
    """Lines a text needs in a box `width` EMU wide at `size` pt: Tahoma letters average about 0.55 em,
    and Thai marks above or below a letter take no width. Word wrapping wastes some of each line."""
    per_line = max(1, int(width / EMU_PT / (size * 0.55) * 0.9))
    return sum(max(1, -(-len(THAI_MARKS.sub("", part)) // per_line)) for part in text.split("\n"))


def text_height(lines: int, size: float, before: float = 0) -> int:
    return int((lines * size * 1.2 + before) * EMU_PT)


# Text


def _run(text: str, size: float, bold: bool = False, italic: bool = False, color: str = TEXT, font: str = FONT) -> str:
    flags = (' b="1"' if bold else "") + (' i="1"' if italic else "")
    return (
        f'<a:r><a:rPr lang="th-TH" sz="{int(size * 100)}"{flags} dirty="0">'
        f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill><a:latin typeface="{font}"/><a:cs typeface="{font}"/>'
        f"</a:rPr><a:t>{escape(clean(text))}</a:t></a:r>"
    )


def _inline(text: str, size: float, color: str = TEXT, bold: bool = False, italic: bool = False) -> str:
    return "".join(_run(t, size, bold or b, italic or i, color) for t, b, i in runs(text)) or _run("", size)


def _par(content: str, size: float, before: float = 0, align: str = "", indent: tuple[int, int] | None = None, bullet: bool = False) -> str:
    attrs = f' algn="{align}"' if align else ""
    if indent:
        attrs += f' marL="{indent[0]}" indent="{indent[1]}"'
    spacing = f'<a:spcBef><a:spcPts val="{int(before * 100)}"/></a:spcBef>' if before else ""
    mark = '<a:buFont typeface="Arial"/><a:buChar char="&#8226;"/>' if bullet else "<a:buNone/>"
    end = f'<a:endParaRPr lang="th-TH" sz="{int(size * 100)}" dirty="0"/>'
    return f"<a:p><a:pPr{attrs}>{spacing}{mark}</a:pPr>{content}{end}</a:p>"


def _textbox(shape_id: int, name: str, x: int, y: int, w: int, h: int, paragraphs: str, anchor: str = "t") -> str:
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{_attr(name)}"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
        f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/></p:spPr>'
        f'<p:txBody><a:bodyPr wrap="square" lIns="0" tIns="0" rIns="0" bIns="0" anchor="{anchor}"><a:normAutofit/></a:bodyPr>'
        f"<a:lstStyle/>{paragraphs}</p:txBody></p:sp>"
    )


def _bar(shape_id: int, x: int, y: int, w: int, h: int, color: str = HEAD_FILL) -> str:
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="Line {shape_id}"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
        f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>'
        f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:solidFill><a:srgbClr val="{color}"/></a:solidFill><a:ln><a:noFill/></a:ln></p:spPr>'
        "</p:sp>"
    )


def split_text(text: str, width: int, size: float, max_lines: int) -> list[str]:
    """A paragraph too long for one slide, cut at spaces (Thai separates phrases with spaces)."""
    if lines_needed(text, width, size) <= max_lines:
        return [text]
    pieces, current = [], ""
    for word in text.split(" "):
        trial = f"{current} {word}".strip()
        if current and lines_needed(trial, width, size) > max_lines:
            pieces.append(current)
            current = word
        else:
            current = trial
    if current:
        pieces.append(current)
    return pieces


class TextItems:
    """Markdown blocks other than tables as (paragraph xml, height) pairs, numbering lists as it goes."""

    def __init__(self):
        self.numbers: dict[tuple[int, int], int] = {}

    def items(self, block: Block) -> list[tuple[str, int]]:
        width = CONTENT_W
        if block.kind == "heading":  # a heading below the level that starts slides
            size, before = 20, 10
            return [(_par(_inline(block.text, size, HEAD_FILL, bold=True), size, before), text_height(lines_needed(plain(block.text), width, size), size, before))]
        if block.kind == "code":
            size = 14
            out = []
            for line in (block.text or " ").split("\n"):
                out.append((_par(_run(line or " ", size, color=MUTED, font="Consolas"), size), text_height(lines_needed(line, width, size), size)))
            return out
        if block.kind in ("bullet", "number"):
            size = 18 if block.level == 0 else 16
            left = int((0.3 + 0.35 * block.level) * EMU_INCH)
            if block.kind == "number":
                key = (block.list_id, block.level)
                if block.level == 0:
                    for k in [k for k in self.numbers if k[0] == block.list_id and k[1] > 0]:
                        del self.numbers[k]
                self.numbers[key] = self.numbers.get(key, 0) + 1
                content = _run(f"{self.numbers[key]}.\t", size) + _inline(block.text, size)
                left += int(0.1 * EMU_INCH)
                paragraph = _par(content, size, 6, indent=(left, -int(0.4 * EMU_INCH)))
            else:
                paragraph = _par(_inline(block.text, size), size, 6, indent=(left, -int(0.3 * EMU_INCH)), bullet=True)
            return [(paragraph, text_height(lines_needed(plain(block.text), width - left, size), size, 6))]
        size = 18
        italic = block.kind == "quote"
        indent = (int(0.3 * EMU_INCH), 0) if italic else None
        out = []
        for piece in split_text(block.text, width, size, int(BODY_H / EMU_PT / (size * 1.2)) - 1):
            content = _inline(piece, size, MUTED if italic else TEXT, italic=italic)
            out.append((_par(content, size, 8, indent=indent), text_height(lines_needed(plain(piece), width, size), size, 8)))
        return out


# Tables


def column_widths(header: list[str], rows: list[list[str]], total: int) -> list[int]:
    columns = len(header)
    weights = []
    for c in range(columns):
        longest = max([len(plain(header[c]))] + [len(plain(r[c])) for r in rows if c < len(r)])
        weights.append(min(max(longest, 4), 45) + 3)
    least = int(0.6 * EMU_INCH)
    widths = [max(least, int(total * w / sum(weights))) for w in weights]
    widths[-1] += total - sum(widths)  # the columns fill the content width exactly
    return widths


def row_height(cells: list[str], widths: list[int], size: float) -> int:
    pad = int(0.16 * EMU_INCH)
    lines = max(lines_needed(plain(cell), w - pad, size) for cell, w in zip(cells, widths))
    return text_height(lines, size) + int(0.12 * EMU_INCH)


def _cell(text: str, size: float, align: str, header: bool, fill: str | None) -> str:
    color = "FFFFFF" if header else TEXT
    algn = {"right": "r", "center": "ctr"}.get(align, "l")
    paragraph = _par(_inline(text, size, color, bold=header) if plain(text) else "", size, align=algn)
    border = "".join(f'<a:{side} w="6350"><a:solidFill><a:srgbClr val="{LINE}"/></a:solidFill></a:{side}>' for side in ("lnL", "lnR", "lnT", "lnB"))
    fill_xml = f'<a:solidFill><a:srgbClr val="{fill}"/></a:solidFill>' if fill else "<a:noFill/>"
    return (
        f"<a:tc><a:txBody><a:bodyPr/><a:lstStyle/>{paragraph}</a:txBody>"
        f'<a:tcPr marL="73152" marR="73152" marT="45720" marB="45720" anchor="ctr">{border}{fill_xml}</a:tcPr></a:tc>'
    )


def _table(shape_id: int, y: int, header: list[str], rows: list[list[str]], align: list[str], size: float, widths: list[int], heights: list[int]) -> str:
    grid = "".join(f'<a:gridCol w="{w}"/>' for w in widths)
    trs = [f'<a:tr h="{heights[0]}">' + "".join(_cell(h, size, align[c], True, HEAD_FILL) for c, h in enumerate(header)) + "</a:tr>"]
    for n, (row, height) in enumerate(zip(rows, heights[1:])):
        fill = BAND if n % 2 else None
        trs.append(f'<a:tr h="{height}">' + "".join(_cell(v, size, align[c], False, fill) for c, v in enumerate(row)) + "</a:tr>")
    return (
        f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{shape_id}" name="Table {shape_id}"/>'
        '<p:cNvGraphicFramePr><a:graphicFrameLocks noGrp="1"/></p:cNvGraphicFramePr><p:nvPr/></p:nvGraphicFramePr>'
        f'<p:xfrm><a:off x="{MARGIN_X}" y="{y}"/><a:ext cx="{sum(widths)}" cy="{sum(heights)}"/></p:xfrm>'
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
        f'<a:tbl><a:tblPr firstRow="1" bandRow="1"/><a:tblGrid>{grid}</a:tblGrid>{"".join(trs)}</a:tbl>'
        "</a:graphicData></a:graphic></p:graphicFrame>"
    )


# Slides


class Deck:
    def __init__(self):
        self.slides: list[str] = []  # spTree content of each slide

    def add(self, shapes: list[str]) -> None:
        self.slides.append("".join(shapes))

    def title_slide(self, title: str, details: list[tuple[str, str]], size: float = 36) -> None:
        title = plain(title) or "ผลลัพธ์"
        size = size if len(title) <= 50 else size - 4 if len(title) <= 90 else size - 8
        shapes = [
            _textbox(2, "Title", MARGIN_X, int(1.4 * EMU_INCH), CONTENT_W, int(2.4 * EMU_INCH), _par(_run(title, size, True, color=HEAD_FILL), size), "b"),
            _bar(3, MARGIN_X, int(3.95 * EMU_INCH), int(1.6 * EMU_INCH), int(0.06 * EMU_INCH)),
        ]
        if details:
            lines = []
            for label, value in details:
                value = " ".join(clean(value).split())
                value = value if len(value) <= 220 else value[:217].rstrip() + "..."
                lines.append(_par(_run(f"{label}: ", 16, True, color=MUTED) + _run(value, 16, color=MUTED), 16, 6))
            shapes.append(_textbox(4, "Details", MARGIN_X, int(4.2 * EMU_INCH), CONTENT_W, int(2.6 * EMU_INCH), "".join(lines)))
        self.add(shapes)

    def content(self, title: str, blocks: list[Block]) -> None:
        """The blocks of one slide title, on as many slides as they need."""
        pages: list[list] = []  # [title, elements, used height]; an element is ["text", [xml], h] or ["table", ...]

        def new_page(first: bool = False):
            pages.append([title if first else f"{title} (ต่อ)", [], 0])

        new_page(True)
        texts = TextItems()
        for block in blocks:
            if block.kind == "rule":
                continue
            if block.kind == "table":
                self._table_pages(pages, new_page, block.header, block.rows, block.align)
                continue
            for xml, height in texts.items(block):
                page = pages[-1]
                joins = bool(page[1]) and page[1][-1][0] == "text"
                gap = 0 if joins or not page[1] else GAP
                if page[1] and page[2] + gap + height > BODY_H:
                    new_page()
                    page, joins, gap = pages[-1], False, 0
                if joins:
                    page[1][-1][1].append(xml)
                    page[1][-1][2] += height
                else:
                    page[1].append(["text", [xml], height])
                page[2] += gap + height
        for page_title, elements, _ in pages:
            if elements:
                self._render(page_title, elements)

    def table(self, title: str, header: list[str], rows: list[list[str]], widths: list[int] | None = None) -> None:
        pages: list[list] = []

        def new_page(first: bool = False):
            pages.append([title if first else f"{title} (ต่อ)", [], 0])

        new_page(True)
        self._table_pages(pages, new_page, header, rows, [""] * len(header), widths)
        for page_title, elements, _ in pages:
            self._render(page_title, elements)

    @staticmethod
    def _table_pages(
        pages: list[list], new_page, header: list[str], rows: list[list[str]], align: list[str], widths: list[int] | None = None
    ) -> None:
        columns = len(header)
        size = 12 if columns <= 5 else 11 if columns <= 7 else 10
        widths = widths or column_widths(header, rows, CONTENT_W)
        aligned = table_align(rows, align, columns)
        head = row_height(header, widths, size)
        heights = [row_height(r, widths, size) for r in rows]
        i = 0
        while True:
            page = pages[-1]
            gap = GAP if page[1] else 0
            room = BODY_H - page[2] - gap
            if page[1] and room < head + (heights[i] if i < len(rows) else 0):
                new_page()
                continue
            take, used = [], head
            while i < len(rows) and (used + heights[i] <= room or not take):
                take.append(i)
                used += heights[i]
                i += 1
            page[1].append(["table", header, [rows[j] for j in take], aligned, size, widths, [head] + [heights[j] for j in take]])
            page[2] += gap + used
            if i >= len(rows):
                return
            new_page()

    def _render(self, title: str, elements: list[list]) -> None:
        size = 28 if lines_needed(title, CONTENT_W, 28) <= 2 else 22
        shapes = [
            _textbox(2, "Title", MARGIN_X, TITLE_Y, CONTENT_W, TITLE_H, _par(_run(title, size, True, color=HEAD_FILL), size), "b"),
            _bar(3, MARGIN_X, RULE_Y, CONTENT_W, int(0.03 * EMU_INCH)),
        ]
        y, shape_id = BODY_Y, 4
        for n, element in enumerate(elements):
            if n:
                y += GAP
            if element[0] == "text":
                height = element[2]
                shapes.append(_textbox(shape_id, f"Text {shape_id}", MARGIN_X, y, CONTENT_W, height + int(0.05 * EMU_INCH), "".join(element[1])))
            else:
                _, header, rows, aligned, size_t, widths, heights = element
                height = sum(heights)
                shapes.append(_table(shape_id, y, header, rows, aligned, size_t, widths, heights))
            y += height
            shape_id += 1
        self.add(shapes)

    def sources(self, citations: list[dict], title: str = "แหล่งอ้างอิง") -> None:
        if not citations:
            return
        rows = citation_rows(citations)  # number, title, filepath, place, link
        links = any(r[4] for r in rows)
        header = ["ลำดับ", "เอกสาร", "ตำแหน่ง"] + (["ลิงก์"] if links else [])
        body = [[r[0], r[1] or r[2], r[3]] + ([r[4]] if links else []) for r in rows]
        number = int(0.9 * EMU_INCH)  # a narrow number column, the rest shared by the text columns
        rest = column_widths(header[1:], [r[1:] for r in body], CONTENT_W - number)
        self.table(title, header, body, [number] + rest)


MISSING = "ข้อมูลที่ยังไม่พบ"  # the line a partial answer ends with: "ข้อมูลที่ยังไม่พบ: ..."


def answer_slides(deck: Deck, answer: str, default_title: str) -> None:
    """The answer split at its highest headings: each starts a slide titled by it. The line a partial
    answer ends with ("ข้อมูลที่ยังไม่พบ: ...") gets a slide of its own after the topics, or is left out
    when the answer already has a section with that title."""
    blocks = parse_markdown(answer)
    levels = [b.level for b in blocks if b.kind == "heading"]
    top = min(levels) if levels else 0
    slides: list[tuple[str, list[Block]]] = []
    title, current = default_title, []
    for block in blocks:
        if block.kind == "heading" and block.level == top:
            if current:
                slides.append((title, current))
            title, current = plain(block.text) or default_title, []
        else:
            current.append(block)
    if current:
        slides.append((title, current))
    last = slides[-1][1] if slides else []
    if levels and len(last) > 1 and last[-1].kind == "paragraph" and plain(last[-1].text).startswith(MISSING + ":"):
        note = last.pop()
        if not any(name.startswith(MISSING) for name, _ in slides):
            slides.append((MISSING, [Block("paragraph", note.text.split(":", 1)[1].strip())]))
    for name, content in slides:
        deck.content(name, content)


def build_pptx(document: ExportDocument) -> bytes:
    deck = Deck()
    deck.title_slide(document.title, document.details)
    if document.sections:
        for index, part in enumerate(document.parts()):
            deck.title_slide(part.heading, part.details, size=32)
            answer_slides(deck, part.answer, part.heading)
            deck.sources(part.citations, f"แหล่งอ้างอิง {document.short(index)}")
    else:
        answer_slides(deck, document.answer, plain(document.title) or "ผลลัพธ์")
        deck.sources(document.citations)
    return _package(deck, document)


def _number(shape_id: int, n: int) -> str:
    x = SLIDE_W - MARGIN_X - EMU_INCH
    y = SLIDE_H - int(0.45 * EMU_INCH)
    return _textbox(shape_id, "Slide Number", x, y, EMU_INCH, int(0.3 * EMU_INCH), _par(_run(str(n), 10, color=MUTED), 10, align="r"), "b")


EMPTY_TREE = (
    '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
    '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
)
XML_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _rels(items: list[tuple[str, str, str]]) -> str:
    rels = "".join(f'<Relationship Id="{rid}" Type="{kind}" Target="{target}"/>' for rid, kind, target in items)
    return f'{XML_HEAD}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{rels}</Relationships>'


def _package(deck: Deck, document: ExportDocument) -> bytes:
    count = len(deck.slides)
    parts = {
        "[Content_Types].xml": (
            f'{XML_HEAD}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
            '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>'
            '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>'
            '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
            '<Override PartName="/ppt/presProps.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presProps+xml"/>'
            '<Override PartName="/ppt/viewProps.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.viewProps+xml"/>'
            '<Override PartName="/ppt/tableStyles.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.tableStyles+xml"/>'
            + "".join(
                f'<Override PartName="/ppt/slides/slide{n}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
                for n in range(1, count + 1)
            )
            + '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": _rels(
            [
                ("rId1", f"{REL_NS}/officeDocument", "ppt/presentation.xml"),
                ("rId2", "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties", "docProps/core.xml"),
            ]
        ),
        "ppt/presentation.xml": (
            f'{XML_HEAD}<p:presentation {NS} saveSubsetFonts="1">'
            '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
            "<p:sldIdLst>" + "".join(f'<p:sldId id="{255 + n}" r:id="rId{9 + n}"/>' for n in range(1, count + 1)) + "</p:sldIdLst>"
            f'<p:sldSz cx="{SLIDE_W}" cy="{SLIDE_H}"/><p:notesSz cx="6858000" cy="9144000"/>'
            "</p:presentation>"
        ),
        "ppt/_rels/presentation.xml.rels": _rels(
            [
                ("rId1", f"{REL_NS}/slideMaster", "slideMasters/slideMaster1.xml"),
                ("rId2", f"{REL_NS}/theme", "theme/theme1.xml"),
                ("rId3", f"{REL_NS}/presProps", "presProps.xml"),
                ("rId4", f"{REL_NS}/viewProps", "viewProps.xml"),
                ("rId5", f"{REL_NS}/tableStyles", "tableStyles.xml"),
            ]
            + [(f"rId{9 + n}", f"{REL_NS}/slide", f"slides/slide{n}.xml") for n in range(1, count + 1)]
        ),
        "ppt/slideMasters/slideMaster1.xml": (
            f"{XML_HEAD}<p:sldMaster {NS}><p:cSld><p:spTree>{EMPTY_TREE}</p:spTree></p:cSld>"
            '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" '
            'accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
            '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'
            "<p:txStyles>"
            '<p:titleStyle><a:lvl1pPr><a:defRPr sz="2800"><a:latin typeface="+mj-lt"/><a:cs typeface="+mj-cs"/></a:defRPr></a:lvl1pPr></p:titleStyle>'
            '<p:bodyStyle><a:lvl1pPr><a:defRPr sz="1800"><a:latin typeface="+mn-lt"/><a:cs typeface="+mn-cs"/></a:defRPr></a:lvl1pPr></p:bodyStyle>'
            '<p:otherStyle><a:lvl1pPr><a:defRPr sz="1800"><a:latin typeface="+mn-lt"/><a:cs typeface="+mn-cs"/></a:defRPr></a:lvl1pPr></p:otherStyle>'
            "</p:txStyles></p:sldMaster>"
        ),
        "ppt/slideMasters/_rels/slideMaster1.xml.rels": _rels(
            [("rId1", f"{REL_NS}/slideLayout", "../slideLayouts/slideLayout1.xml"), ("rId2", f"{REL_NS}/theme", "../theme/theme1.xml")]
        ),
        "ppt/slideLayouts/slideLayout1.xml": (
            f'{XML_HEAD}<p:sldLayout {NS} type="blank" preserve="1"><p:cSld name="Blank"><p:spTree>{EMPTY_TREE}</p:spTree></p:cSld>'
            "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>"
        ),
        "ppt/slideLayouts/_rels/slideLayout1.xml.rels": _rels([("rId1", f"{REL_NS}/slideMaster", "../slideMasters/slideMaster1.xml")]),
        "ppt/theme/theme1.xml": THEME,
        "ppt/presProps.xml": f"{XML_HEAD}<p:presentationPr {NS}/>",
        "ppt/viewProps.xml": f'{XML_HEAD}<p:viewPr {NS}><p:gridSpacing cx="76200" cy="76200"/></p:viewPr>',
        "ppt/tableStyles.xml": f'{XML_HEAD}<a:tblStyleLst xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" def="{{5C22544A-7EE6-4342-B048-85BDC9FD1C3A}}"/>',
        "docProps/core.xml": _core_xml(document),
    }
    for n, tree in enumerate(deck.slides, 1):
        number = _number(99, n) if n > 1 else ""
        parts[f"ppt/slides/slide{n}.xml"] = (
            f"{XML_HEAD}<p:sld {NS}><p:cSld><p:spTree>{EMPTY_TREE}{tree}{number}</p:spTree></p:cSld>"
            "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>"
        )
        parts[f"ppt/slides/_rels/slide{n}.xml.rels"] = _rels([("rId1", f"{REL_NS}/slideLayout", "../slideLayouts/slideLayout1.xml")])
    return _zip(parts)


def _solid(n: int) -> str:
    return '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>' * n


THEME = (
    f'{XML_HEAD}<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="AXISTant">'
    '<a:themeElements><a:clrScheme name="AXISTant">'
    f'<a:dk1><a:srgbClr val="{TEXT}"/></a:dk1><a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>'
    f'<a:dk2><a:srgbClr val="{HEAD_FILL}"/></a:dk2><a:lt2><a:srgbClr val="{BAND}"/></a:lt2>'
    f'<a:accent1><a:srgbClr val="{HEAD_FILL}"/></a:accent1><a:accent2><a:srgbClr val="2E75B6"/></a:accent2>'
    '<a:accent3><a:srgbClr val="70AD47"/></a:accent3><a:accent4><a:srgbClr val="FFC000"/></a:accent4>'
    '<a:accent5><a:srgbClr val="5B9BD5"/></a:accent5><a:accent6><a:srgbClr val="A5A5A5"/></a:accent6>'
    '<a:hlink><a:srgbClr val="0563C1"/></a:hlink><a:folHlink><a:srgbClr val="954F72"/></a:folHlink></a:clrScheme>'
    f'<a:fontScheme name="AXISTant"><a:majorFont><a:latin typeface="{FONT}"/><a:ea typeface=""/><a:cs typeface="{FONT}"/></a:majorFont>'
    f'<a:minorFont><a:latin typeface="{FONT}"/><a:ea typeface=""/><a:cs typeface="{FONT}"/></a:minorFont></a:fontScheme>'
    f'<a:fmtScheme name="AXISTant"><a:fillStyleLst>{_solid(3)}</a:fillStyleLst><a:lnStyleLst>'
    + "".join(f'<a:ln w="{w}"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>' for w in (6350, 12700, 19050))
    + "</a:lnStyleLst><a:effectStyleLst>"
    + "<a:effectStyle><a:effectLst/></a:effectStyle>" * 3
    + f"</a:effectStyleLst><a:bgFillStyleLst>{_solid(3)}</a:bgFillStyleLst></a:fmtScheme></a:themeElements>"
    "<a:objectDefaults/><a:extraClrSchemeLst/></a:theme>"
)
