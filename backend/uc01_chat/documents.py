"""Plain text of PDF and Word (.docx) attachments, standard library only.

PDF: born-digital files (Word, LibreOffice and most report tools) are read through their objects
and object streams, Flate or ASCII85 streams, and fonts with a ToUnicode map (Thai included) or a
single-byte encoding. Headers and footers marked as artifacts (page numbers) are left out. A scanned
PDF holds pictures rather than text, so it has nothing to read; an encrypted PDF is refused.
Word: the paragraphs and tables of word/document.xml, in order.

The files come from outside, so every size is bounded (decompressed bytes, pages, nesting), XML
goes through defusedxml, and any problem surfaces as DocumentError with a message for the model.
"""

from __future__ import annotations

import base64
import io
import logging
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import ParseError, fromstring

logger = logging.getLogger(__name__)

PDF_TYPE = "application/pdf"
DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MAX_INFLATED = 40_000_000  # decompressed bytes per file: a small file can inflate to gigabytes
MAX_DOCX_XML = 20_000_000
MAX_PAGES = 300
MAX_DEPTH = 32  # nesting of PDF arrays and dictionaries, page trees, references
MAX_FORM_DEPTH = 3  # form XObjects drawn inside each other
TJ_SPACE = -250  # a TJ gap wider than a quarter em is a space between words


class DocumentError(ValueError):
    """The file cannot be read as text; the message is meant for the model."""


@dataclass
class Document:
    kind: str  # "PDF" or "Word"
    text: str
    pages: int = 0
    truncated: bool = False  # reading stopped at the limit; the rest of the file was not read
    page_texts: list[tuple[int, str]] = field(default_factory=list)  # PDF: (page number, text) of pages with text


def read_document(data: bytes, limit: int) -> Document:
    """Text of a PDF or .docx file, stopping once about `limit` characters are read."""
    try:
        if b"%PDF-" in data[:1024]:
            return _Pdf(data).read(limit)
        if data[:2] == b"PK":
            text, truncated = _docx_text(data, limit)
            return Document("Word", text, truncated=truncated)
    except DocumentError:
        raise
    except Exception as exc:  # malformed input must not break the tool call
        logger.warning("document parse failed: %s: %s", type(exc).__name__, exc)
        raise DocumentError("อ่านไฟล์นี้ไม่ได้ รูปแบบไฟล์ไม่สมบูรณ์") from exc
    raise DocumentError("ไฟล์นี้ไม่ใช่ PDF หรือ Word (.docx)")


# --- PDF objects ---------------------------------------------------------------------------------


class Name(str):
    """/Name"""


class Kw(str):
    """Keyword, operator or structure token (<< >> [ ])."""


@dataclass(frozen=True)
class Ref:
    num: int


@dataclass
class Stream:
    info: dict
    raw: bytes


_SEP = rb"\x00\t\n\x0c\r ()<>\[\]{}/%"
_TOKEN = re.compile(
    rb"[\x00\t\n\x0c\r ]+|%[^\r\n]*"  # whitespace and comments: skipped
    rb"|(<<|>>|\[|\]|\{|\})"  # 1 structure
    rb"|<([0-9A-Fa-f\x00\t\n\x0c\r ]*)>"  # 2 hex string
    rb"|/([^" + _SEP + rb"]*)"  # 3 name
    rb"|([+-]?(?:\d+\.?\d*|\.\d+))(?![^" + _SEP + rb"])"  # 4 number
    rb"|(\()"  # 5 literal string
    rb"|([^" + _SEP + rb"]+)"  # 6 keyword or operator
)
_PLAIN_STRING = re.compile(rb"([^()\\]*)\)")
_NAME_ESCAPE = re.compile(rb"#([0-9A-Fa-f]{2})")
_ESCAPES = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12, 40: 40, 41: 41, 92: 92}
_KEYWORDS = {"true": True, "false": False, "null": None}


class _Lexer:
    def __init__(self, data: bytes, pos: int = 0):
        self.data = data
        self.pos = pos

    def next(self) -> Any:
        """The next token, or None at the end of the data."""
        data = self.data
        while True:
            m = _TOKEN.match(data, self.pos)
            if m is None:
                if self.pos >= len(data):
                    return None
                self.pos += 1  # a stray byte such as an unmatched ")"
                continue
            self.pos = m.end()
            kind = m.lastindex
            if kind is None:
                continue
            text = m.group(kind)
            if kind == 1:
                return Kw(text.decode())
            if kind == 2:
                digits = re.sub(rb"[^0-9A-Fa-f]", b"", text)
                return bytes.fromhex((digits + b"0" * (len(digits) % 2)).decode())
            if kind == 3:
                return Name(_NAME_ESCAPE.sub(lambda e: bytes([int(e.group(1), 16)]), text).decode("latin-1"))
            if kind == 4:
                return float(text) if b"." in text else int(text)
            if kind == 5:
                return self._literal()
            return Kw(text.decode("latin-1"))

    def _literal(self) -> bytes:
        plain = _PLAIN_STRING.match(self.data, self.pos)
        if plain:
            self.pos = plain.end()
            return plain.group(1)
        data, i, depth, out = self.data, self.pos, 1, bytearray()
        n = len(data)
        while i < n:
            c = data[i]
            if c == 92:  # backslash
                i += 1
                if i >= n:
                    break
                c = data[i]
                if c in _ESCAPES:
                    out.append(_ESCAPES[c])
                    i += 1
                elif 48 <= c <= 55:  # octal \ddd
                    j = i
                    while j < n and j < i + 3 and 48 <= data[j] <= 55:
                        j += 1
                    out.append(int(data[i:j], 8) & 0xFF)
                    i = j
                elif c == 13:  # line continuation
                    i += 2 if data[i + 1 : i + 2] == b"\n" else 1
                elif c == 10:
                    i += 1
                else:
                    out.append(c)
                    i += 1
                continue
            if c == 40:
                depth += 1
            elif c == 41:
                depth -= 1
                if depth == 0:
                    i += 1
                    break
            out.append(c)
            i += 1
        self.pos = i
        return bytes(out)


def _parse(lex: _Lexer, depth: int = 0) -> Any:
    return _value(lex, lex.next(), depth)


def _value(lex: _Lexer, tok: Any, depth: int = 0) -> Any:
    if depth > MAX_DEPTH:
        raise DocumentError("โครงสร้างไฟล์ PDF ซ้อนกันลึกเกินไป")
    if isinstance(tok, Kw):
        if tok == "<<":
            result: dict[str, Any] = {}
            while True:
                key = lex.next()
                if key is None or key == ">>":
                    return result
                if isinstance(key, Name):
                    result[key] = _parse(lex, depth + 1)
        if tok == "[":
            items: list[Any] = []
            while True:
                item = lex.next()
                if item is None or item == "]":
                    return items
                items.append(_value(lex, item, depth + 1))
        return _KEYWORDS.get(tok, tok)
    if isinstance(tok, int) and not isinstance(tok, bool):
        save = lex.pos  # "12 0 R" is a reference
        gen = lex.next()
        if isinstance(gen, int) and lex.next() == "R":
            return Ref(tok)
        lex.pos = save
    return tok


_OBJ = re.compile(rb"(\d+)\s+(\d+)\s+obj\b")
_TRAILER = re.compile(rb"trailer\s*(?=<<)")
_INLINE_IMAGE_END = re.compile(rb"\sEI(?=[\x00\t\n\x0c\r ]|$)")


@dataclass
class _Font:
    width: int  # bytes per character code
    to_unicode: dict[int, str] = field(default_factory=dict)
    codec: str = "cp1252"  # single-byte codes without a ToUnicode entry

    def decode(self, raw: bytes) -> str:
        if self.width == 2:
            codes: Any = (raw[i] << 8 | raw[i + 1] for i in range(0, len(raw) - 1, 2))
        else:
            codes = raw
        mapping, chars = self.to_unicode, []
        for code in codes:
            text = mapping.get(code)
            if text is None:
                text = bytes([code]).decode(self.codec, errors="ignore") if self.width == 1 else ""
            chars.append(text)
        return "".join(chars)


class _Pdf:
    def __init__(self, data: bytes):
        self.data = data
        self.objects: dict[int, Any] = {}
        self.inflated = 0
        self.fonts: dict[Any, _Font] = {}
        self._scan()

    def _scan(self) -> None:
        data, pos = self.data, 0
        while m := _OBJ.search(data, pos):
            lex = _Lexer(data, m.end())
            value = _parse(lex)
            pos = lex.pos
            if isinstance(value, dict) and lex.next() == "stream":
                start = lex.pos + (2 if data[lex.pos : lex.pos + 2] == b"\r\n" else 1)
                length = value.get("Length")
                after = data[start + length : start + length + 32] if isinstance(length, int) else b""
                if after.lstrip().startswith(b"endstream"):
                    end = start + length
                else:
                    end = data.find(b"endstream", start)
                    end = len(data) if end < 0 else end
                value = Stream(value, data[start:end])
                pos = end
            self.objects[int(m.group(1))] = value  # a later update of an object replaces it
        for obj in list(self.objects.values()):
            if isinstance(obj, Stream) and obj.info.get("Type") == "ObjStm":
                self._unpack(obj)
        for info in self._trailers():
            if "Encrypt" in info:
                raise DocumentError("ไฟล์ PDF นี้เข้ารหัสไว้ อ่านข้อความไม่ได้")

    def _unpack(self, stream: Stream) -> None:
        content = self.decode(stream)
        count, first = stream.info.get("N"), stream.info.get("First")
        if not content or not isinstance(count, int) or not isinstance(first, int):
            return
        lex = _Lexer(content[:first])
        header = []
        while len(header) < 2 * count and (tok := lex.next()) is not None:
            header.append(tok)
        for num, offset in zip(header[0::2], header[1::2]):
            if isinstance(num, int) and isinstance(offset, int):
                self.objects.setdefault(num, _parse(_Lexer(content, first + offset)))

    def _trailers(self) -> list[dict]:
        streams = [obj for obj in self.objects.values() if isinstance(obj, Stream)]
        found = [s.info for s in streams if s.info.get("Type") == "XRef"]
        for m in _TRAILER.finditer(self.data):
            info = _parse(_Lexer(self.data, m.end()))
            if isinstance(info, dict):
                found.append(info)
        return found

    def resolve(self, value: Any) -> Any:
        for _ in range(MAX_DEPTH):
            if not isinstance(value, Ref):
                return value
            value = self.objects.get(value.num)
        return None

    def decode(self, stream: Any) -> bytes:
        stream = self.resolve(stream)
        if not isinstance(stream, Stream):
            return b""
        filters = self.resolve(stream.info.get("Filter"))
        filters = [] if filters is None else filters if isinstance(filters, list) else [filters]
        params = self.resolve(stream.info.get("DecodeParms"))
        data = stream.raw
        for i, name in enumerate(self.resolve(f) for f in filters):
            param = self.resolve(params[i] if isinstance(params, list) and i < len(params) else params)
            if name in ("FlateDecode", "Fl"):
                if isinstance(param, dict) and (param.get("Predictor") or 1) > 1:
                    return b""  # predictors are used by images and cross-reference streams, not by text
                data = self._inflate(data)
            elif name in ("ASCII85Decode", "A85"):
                body = re.sub(rb"\s", b"", data).split(b"~>")[0]
                try:
                    data = base64.a85decode(b"<~" + body.removeprefix(b"<~") + b"~>", adobe=True)
                except ValueError:
                    return b""
            elif name in ("ASCIIHexDecode", "AHx"):
                digits = re.sub(rb"[^0-9A-Fa-f]", b"", data.split(b">")[0])
                data = bytes.fromhex((digits + b"0" * (len(digits) % 2)).decode())
            else:
                return b""  # pictures (DCT, JBIG2, CCITT) and LZW hold no text this reader uses
        return data

    def _inflate(self, raw: bytes) -> bytes:
        room = MAX_INFLATED - self.inflated
        try:
            out = zlib.decompressobj().decompress(raw, room + 1)
        except zlib.error:
            return b""  # a broken stream: skip it, keep the rest of the file
        self.inflated += len(out)
        if self.inflated > MAX_INFLATED:
            raise DocumentError("ไฟล์ PDF นี้ใหญ่เกินกว่าจะอ่านได้")
        return out

    # --- pages and text ---

    def pages(self) -> list[tuple[dict, Any]]:
        root = next((self.resolve(t.get("Root")) for t in reversed(self._trailers()) if t.get("Root")), None)
        if not isinstance(root, dict):
            root = next((o for o in self.objects.values() if isinstance(o, dict) and o.get("Type") == "Catalog"), {})
        found: list[tuple[dict, Any]] = []
        seen: set[int] = set()

        def walk(node: Any, resources: Any, depth: int) -> None:
            node = self.resolve(node)
            if not isinstance(node, dict) or depth > MAX_DEPTH or id(node) in seen or len(found) >= MAX_PAGES:
                return
            seen.add(id(node))
            resources = node.get("Resources", resources)
            kids = self.resolve(node.get("Kids"))
            if isinstance(kids, list):
                for kid in kids:
                    walk(kid, resources, depth + 1)
            else:
                found.append((node, resources))

        walk(root.get("Pages"), None, 0)
        if not found:  # no usable page tree: take the page objects in file order
            found = [(o, o.get("Resources")) for _, o in sorted(self.objects.items())
                     if isinstance(o, dict) and o.get("Type") == "Page"][:MAX_PAGES]
        return found

    def read(self, limit: int) -> Document:
        pages = self.pages()
        texts, numbered, total, read = [], [], 0, 0
        for page, resources in pages:
            read += 1
            contents = self.resolve(page.get("Contents"))
            parts = contents if isinstance(contents, list) else [contents]
            text = _tidy(self._run(b"\n".join(self.decode(p) for p in parts), resources, 0))
            if text:
                texts.append(text)
                numbered.append((read, text))
                total += len(text)
            if total >= limit:
                break
        if not texts:
            raise DocumentError("ไฟล์ PDF นี้ไม่มีข้อความให้อ่าน อาจเป็นภาพสแกน")
        return Document("PDF", "\n\n".join(texts), len(pages), total > limit or read < len(pages), numbered)

    def font(self, ref: Any) -> _Font:
        key = ref.num if isinstance(ref, Ref) else id(ref)
        if key in self.fonts:
            return self.fonts[key]
        obj = self.resolve(ref)
        font = _Font(1)
        if isinstance(obj, dict):
            if obj.get("Subtype") == "Type0":
                font.width = 2
            to_unicode = self.resolve(obj.get("ToUnicode"))
            if isinstance(to_unicode, Stream):
                font.to_unicode, width = _cmap(self.decode(to_unicode))
                if font.width == 2 and width == 1:
                    font.width = 1
            encoding = self.resolve(obj.get("Encoding"))
            base = encoding.get("BaseEncoding") if isinstance(encoding, dict) else encoding
            font.codec = "mac_roman" if base == "MacRomanEncoding" else "cp1252"
            if font.width == 1 and isinstance(encoding, dict):
                _differences(self.resolve(encoding.get("Differences")), font.to_unicode)
        self.fonts[key] = font
        return font

    def _run(self, data: bytes, resources: Any, depth: int) -> str:
        resources = self.resolve(resources)
        resources = resources if isinstance(resources, dict) else {}
        fonts = self.resolve(resources.get("Font"))
        fonts = fonts if isinstance(fonts, dict) else {}
        xobjects = self.resolve(resources.get("XObject"))
        xobjects = xobjects if isinstance(xobjects, dict) else {}
        out: list[str] = []
        font = _Font(1)
        operands: list[Any] = []
        marked: list[bool] = []  # marked-content stack: True inside an artifact (page numbers, headers)
        line_y: float | None = None
        lex = _Lexer(data)

        def newline() -> None:
            if out and out[-1] != "\n":
                out.append("\n")

        def space() -> None:
            if out and out[-1] not in (" ", "\n"):
                out.append(" ")

        while (tok := lex.next()) is not None:
            if not isinstance(tok, Kw):
                operands.append(tok)
                continue
            if tok in ("[", "<<"):
                operands.append(_value(lex, tok))
                continue
            skip = any(marked)
            if tok in ("BMC", "BDC"):
                marked.append(bool(operands) and operands[0] == "Artifact")
            elif tok == "EMC":
                if marked:
                    marked.pop()
            elif tok == "Tf" and len(operands) >= 2:
                font = self.font(fonts.get(operands[-2]))
            elif tok == "Tm" and len(operands) >= 6 and isinstance(operands[-1], (int, float)):
                if line_y is not None and abs(operands[-1] - line_y) > 1:
                    newline()
                line_y = operands[-1]
            elif tok in ("Td", "TD") and len(operands) >= 2 and isinstance(operands[-1], (int, float)):
                if abs(operands[-1]) > 1:
                    newline()
                    line_y = None if line_y is None else line_y + operands[-1]
            elif tok == "T*":
                newline()
            elif tok in ("Tj", "'", '"') and not skip:
                if tok != "Tj":
                    newline()
                if operands and isinstance(operands[-1], bytes):
                    out.append(font.decode(operands[-1]))
            elif tok == "TJ" and not skip and operands and isinstance(operands[-1], list):
                for item in operands[-1]:
                    if isinstance(item, bytes):
                        out.append(font.decode(item))
                    elif isinstance(item, (int, float)) and item < TJ_SPACE:
                        space()
            elif tok == "Do" and operands and depth < MAX_FORM_DEPTH:
                form = self.resolve(xobjects.get(operands[-1]))
                if isinstance(form, Stream) and form.info.get("Subtype") == "Form":
                    newline()
                    out.append(self._run(self.decode(form), form.info.get("Resources") or resources, depth + 1))
                    newline()
            elif tok == "ID":  # inline image: skip its binary data
                end = _INLINE_IMAGE_END.search(data, lex.pos)
                lex.pos = end.end() if end else len(data)
            operands = []
        return "".join(out)


def _utf16(raw: bytes) -> str:
    if len(raw) == 1:  # some writers put one byte where UTF-16 is due
        return chr(raw[0])
    return raw.decode("utf-16-be", errors="ignore")


def _cmap(data: bytes) -> tuple[dict[int, str], int]:
    """ToUnicode map: character code -> text, and the code width in bytes (0 if not declared)."""
    mapping: dict[int, str] = {}
    width = 0
    operands: list[Any] = []
    lex = _Lexer(data)
    while (tok := lex.next()) is not None:
        if not isinstance(tok, Kw) or tok == "[":
            operands.append(_value(lex, tok))
            continue
        if tok == "endcodespacerange":
            width = max((len(o) for o in operands if isinstance(o, bytes)), default=0)
        elif tok == "endbfchar":
            for src, dst in zip(operands[0::2], operands[1::2]):
                if isinstance(src, bytes) and isinstance(dst, bytes):
                    mapping[int.from_bytes(src, "big")] = _utf16(dst)
        elif tok == "endbfrange":
            for lo, hi, dst in zip(operands[0::3], operands[1::3], operands[2::3]):
                if not isinstance(lo, bytes) or not isinstance(hi, bytes):
                    continue
                low, high = int.from_bytes(lo, "big"), int.from_bytes(hi, "big")
                if high < low or high - low > 0xFFFF:
                    continue
                if isinstance(dst, list):
                    for k, item in enumerate(dst[: high - low + 1]):
                        if isinstance(item, bytes):
                            mapping[low + k] = _utf16(item)
                elif isinstance(dst, bytes) and dst:
                    start, size = int.from_bytes(dst, "big"), len(dst)
                    for k in range(high - low + 1):
                        if start + k >= 1 << (8 * size):
                            break
                        mapping[low + k] = _utf16((start + k).to_bytes(size, "big"))
        operands = []
    return mapping, width


def _differences(differences: Any, mapping: dict[int, str]) -> None:
    """Glyph names of a simple font's /Differences that spell their character (uni0E01, space)."""
    if not isinstance(differences, list):
        return
    code = 0
    for item in differences:
        if isinstance(item, int):
            code = item
        elif isinstance(item, Name):
            if re.fullmatch(r"uni[0-9A-Fa-f]{4}", item):
                mapping.setdefault(code, chr(int(item[3:], 16)))
            elif item == "space":
                mapping.setdefault(code, " ")
            code += 1


# Thai fonts draw shifted tone marks and vowels from private-use code points; map them back
_THAI_PUA = str.maketrans({
    0xF700: "\u0e10", 0xF701: "\u0e34", 0xF702: "\u0e35", 0xF703: "\u0e36", 0xF704: "\u0e37",
    0xF705: "\u0e48", 0xF706: "\u0e49", 0xF707: "\u0e4a", 0xF708: "\u0e4b", 0xF709: "\u0e4c",
    0xF70A: "\u0e48", 0xF70B: "\u0e49", 0xF70C: "\u0e4a", 0xF70D: "\u0e4b", 0xF70E: "\u0e4c",
    0xF70F: "\u0e0d", 0xF710: "\u0e31", 0xF711: "\u0e4d", 0xF712: "\u0e47", 0xF713: "\u0e48",
    0xF714: "\u0e49", 0xF715: "\u0e4a", 0xF716: "\u0e4b", 0xF717: "\u0e4c", 0xF718: "\u0e38",
    0xF719: "\u0e39", 0xF71A: "\u0e3a",
})
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f\ufffd]")


def _tidy(text: str) -> str:
    text = _CONTROL.sub("", text.translate(_THAI_PUA))
    # Sara am is drawn as nikhahit + sara aa. Some fonts map that nikhahit to a space in ToUnicode
    # (Word with TH SarabunPSK); no Thai word starts with sara aa or a tone mark, so the space is it.
    text = re.sub("([ก-ฮ่-๋])[ ํ]([่-๋]?)า", "\\1\\2ำ", text)
    text = text.replace("ํา", "ำ")
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


# --- Word ----------------------------------------------------------------------------------------

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _paragraph(p: Any) -> str:
    parts = []
    for el in p.iter():
        if el.tag == f"{_W}t":
            parts.append(el.text or "")
        elif el.tag in (f"{_W}tab", f"{_W}noBreakHyphen"):
            parts.append(" " if el.tag == f"{_W}tab" else "-")
        elif el.tag in (f"{_W}br", f"{_W}cr"):
            parts.append("\n")
    return "\n".join(" ".join(line.split()) for line in "".join(parts).splitlines())


def _docx_text(data: bytes, limit: int) -> tuple[str, bool]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            with archive.open("word/document.xml") as member:
                xml = member.read(MAX_DOCX_XML + 1)  # read, not the declared size: a zip can lie
    except (zipfile.BadZipFile, KeyError) as exc:
        raise DocumentError("ไฟล์นี้ไม่ใช่ Word (.docx) อ่านไม่ได้") from exc
    if len(xml) > MAX_DOCX_XML:
        raise DocumentError("ไฟล์ Word นี้ใหญ่เกินกว่าจะอ่านได้")
    try:
        root = fromstring(xml)
    except (ParseError, DefusedXmlException) as exc:
        raise DocumentError("ไฟล์ Word นี้อ่านไม่ได้") from exc
    lines: list[str] = []
    total, truncated = 0, False

    def walk(element: Any) -> None:
        nonlocal total, truncated
        for child in element:
            if total >= limit:
                truncated = True
                return
            if child.tag == f"{_W}p":
                line = _paragraph(child)
            elif child.tag == f"{_W}tbl":
                rows = []
                for row in child.findall(f"{_W}tr"):
                    cells = [" ".join(t for t in map(_paragraph, cell.iter(f"{_W}p")) if t)
                             for cell in row.findall(f"{_W}tc")]
                    if any(cells):
                        rows.append(" | ".join(cells))
                line = "\n".join(rows)
            else:
                walk(child)  # content controls, custom XML and the body itself hold paragraphs too
                continue
            if line.strip():
                lines.append(line)
                total += len(line)

    walk(root)
    if not lines:
        raise DocumentError("ไฟล์ Word นี้ไม่มีข้อความ")
    return "\n".join(lines), truncated or total > limit
