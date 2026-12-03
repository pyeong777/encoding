"""Synthetic regressions independent of any document title, page number, or installed face."""

import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import pikepdf as pdf
import pypdfium2 as pdfium
from automatic import auto_repair, repair_file
from charmap import build, read_sections
from diagnose import analyze, corrected
from visual_text import Transcript, manual_lines


def simple(doc, differences, values, spans):
    return doc.make_indirect(
        pdf.Dictionary(
            Type=pdf.Name.Font,
            Subtype=pdf.Name.Type1,
            BaseFont=pdf.Name.Helvetica,
            Encoding=pdf.Dictionary(
                BaseEncoding=pdf.Name.WinAnsiEncoding,
                Differences=pdf.Array(differences),
            ),
            ToUnicode=doc.make_stream(build(spans, values)),
        )
    )


def output(doc):
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def text(data):
    with pdfium.PdfDocument(data) as doc:
        return doc[0].get_textpage().get_text_bounded()


class Recovery(unittest.TestCase):
    def test_nested_form_and_non_sample_overflow_boundary(self):
        with pdf.new() as doc:
            page = doc.add_blank_page()
            outer = simple(
                doc, [65, pdf.Name("/A")], {b"A": b"\0A"}, [(b"\0", b"\xff")]
            )
            inner = simple(
                doc,
                [128, pdf.Name("/B")],
                {b"\x80\0": b"\0B"},
                [(b"\0", b"\x7f"), (b"\x80\0", b"\xff\xff")],
            )
            form = doc.make_stream(b"BT /X 20 Tf 30 50 Td <80> Tj ET")
            form.Type = pdf.Name.XObject
            form.Subtype = pdf.Name.Form
            form.BBox = pdf.Array([0, 0, 500, 500])
            form.Resources = pdf.Dictionary(Font=pdf.Dictionary(X=inner))
            page.obj.Resources = pdf.Dictionary(
                Font=pdf.Dictionary(X=outer), XObject=pdf.Dictionary(Y=form)
            )
            page.obj.Contents = doc.make_stream(b"BT /X 20 Tf 30 80 Td (A) Tj ET /Y Do")
            data = output(doc)
        report = analyze(data)
        self.assertEqual(sum(len(f.changes) for f in report.fonts.values()), 1)
        fixed = corrected(data, report)
        with pdf.open(BytesIO(fixed)) as doc:
            font = doc.pages[0].Resources.XObject.Y.Resources.Font.X
            self.assertEqual(read_sections(font.ToUnicode)[1][b"\x80"], b"\0B")
            self.assertEqual(
                read_sections(doc.pages[0].Resources.Font.X.ToUnicode)[1],
                {b"A": b"\0A"},
            )
        self.assertFalse(analyze(fixed).edited)

    def test_incorrect_mapping_is_resolved_without_review(self):
        with pdf.new() as doc:
            page = doc.add_blank_page()
            font = simple(
                doc,
                [65, pdf.Name("/A")],
                {b"A": b"\0X", b"B": b"\0B"},
                [(b"\0", b"\xff")],
            )
            page.obj.Resources = pdf.Dictionary(Font=pdf.Dictionary(F=font))
            page.obj.Contents = doc.make_stream(b"BT /F 24 Tf 30 50 Td (AB) Tj ET")
            data = output(doc)
        report = analyze(data)
        plan = next(iter(report.fonts.values()))
        self.assertEqual(plan.items[b"A"].suggestion, "A")
        self.assertFalse(report.edited)
        fixed, summary = auto_repair(data)
        self.assertIn("AB", text(fixed))
        self.assertIn("1회 수정", summary)
        with TemporaryDirectory() as folder:
            source = Path(folder) / "한글.pdf"
            source.write_bytes(data)
            first, _ = repair_file(source)
            second, _ = repair_file(source)
            self.assertEqual(first.name, "한글_수정.pdf")
            self.assertEqual(second.name, "한글_수정_2.pdf")
            self.assertEqual(source.read_bytes(), data)
            self.assertIn("AB", text(first.read_bytes()))

    def test_named_korean_cmap_and_cid_collection(self):
        from pdfminer.cmapdb import CMapDB

        enc = CMapDB.get_cmap("KSCms-UHC-H")
        code = "한".encode("cp949")
        cid = list(enc.decode(code))[0]
        with pdf.new() as doc:
            page = doc.add_blank_page()
            descendant = doc.make_indirect(
                pdf.Dictionary(
                    Type=pdf.Name.Font,
                    Subtype=pdf.Name("/CIDFontType0"),
                    BaseFont=pdf.Name("/Example"),
                    CIDSystemInfo=pdf.Dictionary(
                        Registry="Adobe", Ordering="Korea1", Supplement=2
                    ),
                )
            )
            font = doc.make_indirect(
                pdf.Dictionary(
                    Type=pdf.Name.Font,
                    Subtype=pdf.Name.Type0,
                    Encoding=pdf.Name("/KSCms-UHC-H"),
                    BaseFont=pdf.Name("/Example"),
                    DescendantFonts=pdf.Array([descendant]),
                )
            )
            page.obj.Resources = pdf.Dictionary(Font=pdf.Dictionary(F=font))
            page.obj.Contents = doc.make_stream(
                b"BT /F 24 Tf <" + code.hex().encode() + b"> Tj ET"
            )
            data = output(doc)
        plan = next(iter(analyze(data).fonts.values()))
        self.assertEqual(plan.cidmap[code], cid)
        self.assertEqual(plan.changes[code], "한")

    def test_scan_adds_positioned_unicode_without_replacing_original_paint(self):
        with pdf.new() as doc:
            page = doc.add_blank_page(page_size=(100, 100))
            page.obj.Contents = doc.make_stream(b"0 0 1 rg 2 3 10 12 re f")
            data = output(doc)
        report = analyze(data)
        self.assertEqual(report.scan_pages, {1})
        page = Transcript(b"", (100, 100), (100, 0, 0, 100, 0, 0), [], "")
        page.lines = manual_lines(page, "한글 ABC")
        report.transcripts[1] = page
        fixed = corrected(data, report)
        self.assertIn("한글 ABC", text(fixed))
        with pdfium.PdfDocument(data) as before, pdfium.PdfDocument(fixed) as after:
            self.assertEqual(
                before[0].render().to_pil().tobytes(),
                after[0].render().to_pil().tobytes(),
            )


if __name__ == "__main__":
    unittest.main()
