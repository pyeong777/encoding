"""Local OCR and user-confirmed, positioned text for pages without usable mappings."""

import json
import subprocess
import tempfile
import zlib
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import pikepdf as pdf
import pypdfium2 as pdfium
from charmap import build
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen


@dataclass
class Transcript:
    picture: bytes
    size: tuple
    matrix: tuple
    lines: list
    language: str


def recognize(data, number):
    with pdfium.PdfDocument(data) as original:
        page = original[number - 1]
        scale = min(3, 2400 / max(page.get_size()))
        bitmap = page.render(scale=scale, draw_annots=False)
        image = bitmap.to_pil().convert("RGB")
        w, h = image.size
        transform = bitmap.get_posconv(page)
        left, bottom = transform.to_page(0, h)
        right = transform.to_page(w, h)
        top = transform.to_page(0, 0)
        matrix = (
            right[0] - left,
            right[1] - bottom,
            top[0] - left,
            top[1] - bottom,
            left,
            bottom,
        )
        buf = BytesIO()
        image.save(buf, format="PNG")
    result = Transcript(buf.getvalue(), (w, h), matrix, [], "")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "page.png"
            path.write_bytes(result.picture)
            command = [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(Path(__file__).with_name("windows_ocr.ps1")),
                str(path),
            ]
            out = subprocess.run(
                command,
                capture_output=True,
                timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=True,
            )
            payload = json.loads(out.stdout.decode("utf-8-sig"))
            result.lines = payload["lines"]
            result.language = payload["language"]
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        result.language = f"OCR 사용 불가 · 직접 입력 가능 ({type(exc).__name__})"
    return result


def manual_lines(transcript, text):
    lines = text.splitlines()
    if not any(s.strip() for s in lines):
        raise ValueError("저장할 텍스트를 입력하세요.")
    if transcript.lines:
        if len(lines) != len(transcript.lines):
            raise ValueError(
                "OCR 영역과 위치를 맞추려면 기존 줄 수를 유지하세요. 필요 없는 줄은 비워 두세요."
            )
        return [dict(row, text=line) for row, line in zip(transcript.lines, lines)]
    w, h = transcript.size
    return [
        dict(
            text=s,
            box=(
                0.04 * w,
                (0.05 + 0.9 * i / len(lines)) * h,
                0.96 * w,
                (0.05 + 0.9 * (i + 1) / len(lines)) * h,
            ),
        )
        for i, s in enumerate(lines)
    ]


def invisible_font(doc, symbols):
    # One hidden glyph suffices. The CMap carries the full Unicode value, including non-BMP.
    fb = FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder([".notdef", "mark"])
    fb.setupCharacterMap({32: "mark"})
    pen = TTGlyphPen(None)
    empty = pen.glyph()
    pen.moveTo((0, 0))
    pen.lineTo((10, 0))
    pen.lineTo((10, 10))
    pen.closePath()
    fb.setupGlyf({".notdef": empty, "mark": pen.glyph()})
    fb.setupHorizontalMetrics({name: (1000, 0) for name in [".notdef", "mark"]})
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    fb.setupNameTable(
        {"familyName": "Transcript", "styleName": "Regular", "psName": "Transcript"}
    )
    fb.setupOS2()
    fb.setupPost()
    buf = BytesIO()
    fb.save(buf)
    name = pdf.Name("/Transcript")
    desc = doc.make_indirect(
        pdf.Dictionary(
            Type=pdf.Name.FontDescriptor,
            FontName=name,
            Flags=4,
            Ascent=800,
            Descent=-200,
            ItalicAngle=0,
            CapHeight=800,
            StemV=80,
            FontBBox=pdf.Array([0, -200, 1000, 800]),
            FontFile2=doc.make_stream(buf.getvalue()),
        )
    )
    info = pdf.Dictionary(Registry="Adobe", Ordering="Identity", Supplement=0)
    cid = doc.make_indirect(
        pdf.Dictionary(
            Type=pdf.Name.Font,
            Subtype=pdf.Name("/CIDFontType2"),
            BaseFont=name,
            CIDSystemInfo=info,
            DW=1000,
            FontDescriptor=desc,
            CIDToGIDMap=doc.make_stream(b"\0\0" + b"\0\1" * len(symbols)),
        )
    )
    mapping = {v: k.encode("utf-16-be") for k, v in symbols.items()}
    return doc.make_indirect(
        pdf.Dictionary(
            Type=pdf.Name.Font,
            Subtype=pdf.Name.Type0,
            Encoding=pdf.Name("/Identity-H"),
            BaseFont=name,
            DescendantFonts=pdf.Array([cid]),
            ToUnicode=doc.make_stream(build([(b"\0\0", b"\xff\xff")], mapping)),
        )
    )


def numbers(values):
    return " ".join(f"{v:.8f}" for v in values)


def write_transcripts(doc, report):
    from PIL import Image

    chars = sorted(
        {
            c
            for t in report.transcripts.values()
            for line in t.lines
            for c in line["text"]
        }
    )
    if len(chars) > 65534:
        raise ValueError("OCR 사본의 서로 다른 글자 수가 65,534개를 초과합니다.")
    symbols = {c: i.to_bytes(2) for i, c in enumerate(chars, 1)}
    font = invisible_font(doc, symbols)
    if report.tagged and any(n not in report.scan_pages for n in report.transcripts):
        # The UI explicitly requests a new untagged reading copy for this operation.
        # A raster replacement cannot preserve the original marked-content associations.
        for key in ("/StructTreeRoot", "/MarkInfo"):
            if key in doc.Root:
                del doc.Root[key]
        for obj in doc.objects:
            if isinstance(obj, (pdf.Dictionary, pdf.Stream)):
                for key in ("/StructParents", "/StructParent"):
                    if key in obj:
                        del obj[key]
    for n, t in report.transcripts.items():
        page = doc.pages[n - 1]
        a, b, c, d, e, f = t.matrix
        w, h = t.size
        commands = []
        if n not in report.scan_pages:
            image = Image.open(BytesIO(t.picture)).convert("RGB")
            raster = doc.make_stream(
                zlib.compress(image.tobytes()), Filter=pdf.Name.FlateDecode
            )
            raster.Type = pdf.Name.XObject
            raster.Subtype = pdf.Name.Image
            raster.Width = w
            raster.Height = h
            raster.ColorSpace = pdf.Name.DeviceRGB
            raster.BitsPerComponent = 8
            page.obj.Resources = pdf.Dictionary(XObject=pdf.Dictionary(Im=raster))
            commands.append(f"q {numbers(t.matrix)} cm /Im Do Q")
        resources = pdf.Dictionary(page.resources)
        fonts = pdf.Dictionary(resources.get("/Font", pdf.Dictionary()))
        alias = "/OCRText"
        while alias in fonts:
            alias += "X"
        fonts[alias] = font
        resources.Font = fonts
        page.obj.Resources = resources
        commands += ["q BT", f"{alias} 1 Tf 3 Tr"]
        for row in t.lines:
            text = row["text"]
            if not text:
                continue
            x, y, r, s = row["box"]
            width, height = (r - x) / (w * len(text)), (s - y) / h
            px, py = x / w, 1 - (s - 0.18 * (s - y)) / h
            matrix = (
                width * a,
                width * b,
                height * c,
                height * d,
                e + a * px + c * py,
                f + b * px + d * py,
            )
            codes = b"".join(symbols[ch] for ch in text).hex()
            commands.append(f"{numbers(matrix)} Tm <{codes}> Tj")
        commands.append("ET Q")
        overlay = doc.make_stream("\n".join(commands).encode())
        if n in report.scan_pages:
            page.contents_add(doc.make_stream(b"q\n"), prepend=True)
            page.contents_add(doc.make_stream(b"\nQ\n"))
            page.contents_add(overlay)
        else:
            page.obj.Contents = overlay
