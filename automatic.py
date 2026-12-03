"""Choose repairs and publish a new file without interactive review."""

import unicodedata
from collections import defaultdict
from io import BytesIO
from itertools import count

import pikepdf as pdf
from pypdfium2 import PdfiumError
from diagnose import analyze, corrected, valid
from repair import save_new
from visual_text import recognize


def recognize_glyphs(source, entries):
    """Read a batch of unknown glyphs twice at different sizes without touching the source."""
    row_height = 84
    with pdf.new() as sheet:
        page = sheet.add_blank_page(page_size=(200, len(entries) * row_height))
        fonts = pdf.Dictionary()
        commands = []
        for i, (plan, code) in enumerate(entries):
            name = f"/F{plan.objgen[0]}_{plan.objgen[1]}"
            if name not in fonts:
                fonts[name] = sheet.copy_foreign(source.get_object(plan.objgen))
            top = (len(entries) - i) * row_height
            for size, baseline in ((22, top - 25), (32, top - 69)):
                for x in (22, 70, 118):
                    commands.append(
                        f"BT {name} {size} Tf {x} {baseline} Td <{code.hex()}> Tj ET"
                    )
        page.obj.Resources = pdf.Dictionary(Font=fonts)
        page.obj.Contents = sheet.make_stream("\n".join(commands).encode("ascii"))
        buf = BytesIO()
        sheet.save(buf)
    result = recognize(buf.getvalue(), 1)
    rows = defaultdict(str)
    for line in result.lines:
        _, top, _, bottom = line["box"]
        mid = (top + bottom) / 2 / result.size[1] * len(entries) * row_height
        rows[int(mid // row_height), int(mid % row_height >= 39)] += "".join(
            line["text"].split()
        )
    for i, (plan, code) in enumerate(entries):
        reading = rows[i, 0]
        if (
            len(reading) == 3
            and len(set(reading)) == 1
            and reading == rows[i, 1]
            and valid(reading[0])
        ):
            plan.changes[code] = reading[0]
    return bool(result.lines) or not result.language.startswith("OCR 사용 불가")


def auto_repair(data):
    report = analyze(data)
    uncertain = []
    for plan in report.fonts.values():
        unsupported = plan.blocked or (
            plan.simple
            and any(len(k) > 1 for k in plan.original)
            and not plan.overflow_keys()
        )
        if unsupported:
            plan.changes.clear()
            continue
        for code, item in plan.items.items():
            if code in plan.changes:
                continue
            if not item.suggestion:
                uncertain.append((plan, code))
                continue
            if valid(item.text) and (
                unicodedata.normalize("NFKC", item.text)
                == unicodedata.normalize("NFKC", item.suggestion)
                or (item.suggestion.isspace() and not item.text.isspace())
            ):
                # A font may intentionally draw several characters with one glyph (e.g. invisible OCR).
                continue
            plan.changes[code] = item.suggestion

    if uncertain:
        with pdf.open(BytesIO(data)) as source:
            for i in range(0, len(uncertain), 12):
                try:
                    if not recognize_glyphs(source, uncertain[i : i + 12]):
                        break
                except (pdf.PdfError, PdfiumError, ValueError, OSError):
                    continue

    unread_pages = set()
    for n in sorted(report.scan_pages):
        try:
            result = recognize(data, n)
        except (PdfiumError, ValueError, OSError):
            unread_pages.add(n)
            continue
        if any(row["text"].strip() for row in result.lines):
            # Image-only pages keep their original painting instructions.
            result.picture = b""
            report.transcripts[n] = result
        else:
            unread_pages.add(n)
    for n, notes in report.notes.items():
        if any(
            "Tr=3" not in note and "ActualText" not in note and "지면 OCR" not in note
            for note in notes
        ):
            unread_pages.add(n)
    changed = pending = 0
    for plan in report.fonts.values():
        for usage in plan.use.values():
            changed += sum(usage[k] for k in plan.changes)
            pending += sum(usage[k] for k in plan.items.keys() - plan.changes.keys())
    summary = [f"문자 {changed:,}회 수정"]
    if report.transcripts:
        summary.append(f"OCR {len(report.transcripts)}쪽")
    if pending:
        summary.append(f"미확정 {pending:,}회")
    if unread_pages:
        summary.append(f"판독 제한 {len(unread_pages)}쪽")
    return (corrected(data, report) if report.edited else data), " · ".join(summary)


def repair_file(path):
    fixed, details = auto_repair(path.read_bytes())
    for i in count(1):
        suffix = "_수정" if i == 1 else f"_수정_{i}"
        dest = path.with_name(path.stem + suffix + ".pdf")
        if dest.exists():
            continue
        try:
            save_new(dest, fixed)
        except FileExistsError:
            continue
        return dest, details
