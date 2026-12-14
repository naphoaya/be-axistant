import base64
import io
import zipfile
import zlib

import pytest

from backend.uc01_chat import documents
from backend.uc01_chat.documents import DocumentError, read_document

# --- small PDF builder: objects, an optional object stream, a classic xref table ---


def stream(data: bytes, extra: bytes = b"", compress: bool = True) -> bytes:
    if compress:
        data, extra = zlib.compress(data), extra + b" /Filter /FlateDecode"
    return b"<< /Length %d%s >>\nstream\n" % (len(data), extra) + data + b"\nendstream"


def build_pdf(objects: dict[int, bytes], root: int = 1, packed: tuple[int, ...] = (), trailer: bytes = b"") -> bytes:
    """objects numbered from 1; those in `packed` go into an object stream (as Word does)."""
    objects = dict(objects)
    if packed:
        header, body = [], b""
        for num in packed:
            header.append(b"%d %d" % (num, len(body)))
            body += objects.pop(num) + b"\n"
        head = b" ".join(header) + b"\n"
        objects[max(objects) + len(packed) + 1] = stream(head + body, b" /Type /ObjStm /N %d /First %d" % (len(packed), len(head)))
    out, offsets = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"), {}
    for num, body in sorted(objects.items()):
        offsets[num] = len(out)
        out += b"%d 0 obj\n" % num + body + b"\nendobj\n"
    size = max(objects) + 1
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    out += b"".join(b"%010d 00000 n \n" % offsets.get(i, 0) for i in range(1, size))
    out += b"trailer\n<< /Size %d /Root %d 0 R%s >>\nstartxref\n%d\n%%%%EOF\n" % (size, root, trailer, xref)
    return bytes(out)


def pdf_with_pages(contents: list[bytes], fonts: bytes, extra: dict[int, bytes] | None = None, **kw) -> bytes:
    """Catalog 1, pages 2, page objects from 10, content streams from 20."""
    kids = b" ".join(b"%d 0 R" % (10 + i) for i in range(len(contents)))
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [%s] /Count %d /Resources << /Font %s >> >>" % (kids, len(contents), fonts),
    }
    for i, content in enumerate(contents):
        objects[10 + i] = b"<< /Type /Page /Parent 2 0 R /Contents %d 0 R >>" % (20 + i)
        objects[20 + i] = stream(content)
    objects.update(extra or {})
    return build_pdf(objects, **kw)


def thai_font(text_map: dict[int, str], num: int = 30) -> dict[int, bytes]:
    """A Type0 Identity-H font with a ToUnicode map: bfchar entries and one bfrange."""
    chars = b"".join(b"<%04X> <%s>\n" % (code, text.encode("utf-16-be").hex().upper().encode()) for code, text in text_map.items())
    cmap = (b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
            b"1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
            b"%d beginbfchar\n%sendbfchar\n" % (len(text_map), chars)
            + b"2 beginbfrange\n<0100> <0102> <0041>\n<0110> <0111> [<0E01> <0E02>]\nendbfrange\n"
            b"endcmap CMapName currentdict /CMap defineresource pop end end")
    return {
        num: b"<< /Type /Font /Subtype /Type0 /BaseFont /ABCDEE+TH#20SarabunPSK /Encoding /Identity-H "
             b"/DescendantFonts [%d 0 R] /ToUnicode %d 0 R >>" % (num + 1, num + 2),
        num + 1: b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /ABCDEE+TH#20SarabunPSK >>",
        num + 2: stream(cmap),
    }


def codes(*values: int) -> bytes:
    return b"<" + b"".join(b"%04X" % v for v in values) + b">"


THAI = {1: "ร", 2: "า", 3: "ค", 4: "น", 5: "้", 6: "ํ", 7: "ม", 8: "ั", 9: " ", 10: "", 11: "ส"}


def test_thai_text_from_a_type0_font_in_an_object_stream():
    # ราคาน้ำมัน: the sara am is drawn as nikhahit + sara aa; the tone mark comes from a shifted glyph
    word = codes(1, 2, 3, 2, 4, 5, 6, 2, 7, 8, 4)
    shifted = codes(4, 10, 6, 2)  # น + private-use mai tho + nikhahit + aa
    space_am = codes(11, 9, 2)  # ส + space + aa: the nikhahit mapped to a space (Word, TH SarabunPSK)
    content = (b"BT /F1 16 Tf 1 0 0 1 72 700 Tm [" + word + b"] TJ ET\n"
               b"BT /F1 16 Tf 1 0 0 1 72 680 Tm [" + shifted + b" -400 <01000101> 120 <0102>] TJ ET\n"
               b"BT /F1 16 Tf 1 0 0 1 72 660 Tm " + space_am + b" Tj <0009> Tj <01100111> Tj ET")
    data = pdf_with_pages([content], b"<< /F1 30 0 R >>", thai_font(THAI), packed=(30, 31))  # streams stay outside
    doc = read_document(data, 6000)
    assert (doc.kind, doc.pages, doc.truncated) == ("PDF", 1, False)
    assert doc.text == "ราคาน้ำมัน\nน้ำ ABC\nสำ กข"


def test_simple_fonts_lines_words_and_artifacts():
    helvetica = b"<< /F2 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >> >>"
    content = (b"/Artifact <</Type /Pagination /Subtype /Header>> BDC BT /F2 9 Tf 1 0 0 1 300 800 Tm (12) Tj ET EMC\n"
               b"/P <</MCID 0>> BDC BT /F2 12 Tf 72 700 Td (Fuel price \\(Ft\\)) Tj 0 -14 Td [(3.) 20 (86)] TJ"
               b" T* (caf\\351) Tj ET EMC\n"
               b"BI /W 2 /H 2 /BPC 8 /CS /G ID \x00EI\xff\xfe EI Q\n"
               b"BT /F2 12 Tf 72 600 Td (end) ' ET")
    doc = read_document(pdf_with_pages([content], helvetica), 6000)
    assert doc.text == "Fuel price (Ft)\n3.86\ncafé\nend"


def test_reading_stops_near_the_limit_and_says_so():
    font = b"<< /F2 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >>"
    pages = [b"BT /F2 12 Tf 72 700 Td (page %d %s) Tj ET" % (i, b"x" * 50) for i in range(1, 6)]
    doc = read_document(pdf_with_pages(pages, font), 100)
    assert doc.pages == 5 and doc.truncated
    assert doc.text.startswith("page 1 ") and "page 2 " in doc.text and "page 3" not in doc.text


def test_forms_ascii85_and_pages_without_a_tree():
    font = b"<< /F2 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >>"
    form = stream(b"BT /F2 12 Tf 72 700 Td (inside a form) Tj ET",
                  b" /Type /XObject /Subtype /Form /Resources << /Font %s >>" % font)
    a85 = b"BT /F2 12 Tf 72 650 Td (ascii85) Tj ET"
    encoded = base64.a85encode(a85, adobe=True)[2:]  # PDF streams carry no leading <~
    data = build_pdf({
        1: b"<< /Type /Catalog >>",  # no /Pages: the page objects are found by type
        10: b"<< /Type /Page /Resources << /XObject << /X1 40 0 R >> >> /Contents [20 0 R 21 0 R] >>",
        20: stream(b"q /X1 Do Q"),
        21: b"<< /Length %d /Filter /ASCII85Decode >>\nstream\n" % len(encoded) + encoded + b"\nendstream",
        40: form,
    })
    # the ASCII85 part names /F2, which page 10 lacks: its bytes are read as a single-byte encoding
    assert read_document(data, 6000).text == "inside a form\nascii85"


def test_scanned_encrypted_and_broken_pdfs_are_refused():
    image_only = pdf_with_pages([b"q 595 0 0 842 0 0 cm /Im1 Do Q"], b"<< >>")
    with pytest.raises(DocumentError, match="ภาพสแกน"):
        read_document(image_only, 6000)
    encrypted = pdf_with_pages([b"BT (x) Tj ET"], b"<< >>", extra={50: b"<< /Filter /Standard /V 2 >>"},
                               trailer=b" /Encrypt 50 0 R")
    with pytest.raises(DocumentError, match="เข้ารหัส"):
        read_document(encrypted, 6000)
    with pytest.raises(DocumentError):
        read_document(b"%PDF-1.7\n1 0 obj << /Type /Catalog /Pages [[[[ >>", 6000)
    with pytest.raises(DocumentError, match="ไม่ใช่ PDF"):
        read_document(b"<html>not a file</html>", 6000)


def test_inflation_and_nesting_are_bounded(monkeypatch):
    font = b"<< /F2 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >>"
    big = pdf_with_pages([b"BT /F2 12 Tf (" + b"a" * 5000 + b") Tj ET"], font)
    monkeypatch.setattr(documents, "MAX_INFLATED", 1000)
    with pytest.raises(DocumentError, match="ใหญ่เกิน"):
        read_document(big, 6000)
    deep = b"%PDF-1.7\n1 0 obj " + b"[" * 100 + b"]" * 100 + b" endobj"
    with pytest.raises(DocumentError, match="ซ้อน"):
        read_document(deep, 6000)


# --- Word ---

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def docx(body: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{W}"><w:body>{body}<w:sectPr/></w:body></w:document>')
    return buffer.getvalue()


def p(*runs: str) -> str:
    return "<w:p>" + "".join(f"<w:r>{r}</w:r>" for r in runs) + "</w:p>"


def test_word_paragraphs_and_tables_in_order():
    body = (p("<w:t>สรุปข่าวการประชุม</w:t>", "<w:t xml:space='preserve'> ครม.</w:t>")
            + p("<w:t>ก่อน</w:t>", "<w:tab/>", "<w:t>หลัง</w:t>", "<w:br/>", "<w:t>บรรทัดใหม่</w:t>")
            + "<w:p><w:del><w:r><w:delText>ลบแล้ว</w:delText></w:r></w:del><w:r><w:t>คงอยู่</w:t></w:r></w:p>"
            + "<w:tbl><w:tr><w:tc>" + p("<w:t>ประเภท</w:t>") + "</w:tc><w:tc>" + p("<w:t>บาท/หน่วย</w:t>") + "</w:tc></w:tr>"
            + "<w:tr><w:tc>" + p("<w:t>บ้าน</w:t>") + "</w:tc><w:tc>" + p("<w:t>3.86</w:t>") + "</w:tc></w:tr></w:tbl>"
            + "<w:sdt><w:sdtContent>" + p("<w:t>ในกล่องข้อความ</w:t>") + "</w:sdtContent></w:sdt>")
    doc = read_document(docx(body), 6000)
    assert (doc.kind, doc.pages, doc.truncated) == ("Word", 0, False)
    assert doc.text == "สรุปข่าวการประชุม ครม.\nก่อน หลัง\nบรรทัดใหม่\nคงอยู่\nประเภท | บาท/หน่วย\nบ้าน | 3.86\nในกล่องข้อความ"
    long = read_document(docx(p("<w:t>" + "ก" * 80 + "</w:t>") * 5), 100)
    assert long.truncated and long.text.count("\n") == 1


def test_other_zip_files_and_hostile_xml_are_refused():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/workbook.xml", "<workbook/>")
    with pytest.raises(DocumentError, match="ไม่ใช่ Word"):
        read_document(buffer.getvalue(), 6000)
    bomb = '<!DOCTYPE d [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]><w:document xmlns:w="%s">&b;</w:document>' % W
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", bomb)
    with pytest.raises(DocumentError):
        read_document(buffer.getvalue(), 6000)
