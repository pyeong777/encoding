"""Inspect codes actually shown by page and Form text operators, keyed by PDF font object."""

import re
import unicodedata
from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field
from io import BytesIO

import pikepdf as pdf
from charmap import build, read_sections
from fontTools import agl
from fontTools.cffLib import CFFFontSet
from fontTools.pens.recordingPen import RecordingPen
from pdfminer.cmapdb import CMapDB
from pdfminer.encodingdb import EncodingDB
from repair import FontEvidence


def valid(text):
    return bool(text) and all(
        c != "\ufffd" and unicodedata.category(c) not in {"Cc", "Cs", "Co", "Cn"}
        for c in text
    )


def decode(raw):
    try:
        return raw.decode("utf-16-be") if raw is not None else None
    except UnicodeDecodeError:
        return None


@dataclass
class Item:
    text: str | None
    suggestion: str | None
    reason: str
    automatic: bool = False


@dataclass
class Plan:
    objgen: tuple
    name: str
    spans: list
    original: dict
    simple: bool
    identity: bool
    has_map: bool
    use: dict = field(default_factory=lambda: defaultdict(Counter))
    items: dict = field(default_factory=dict)
    changes: dict = field(default_factory=dict)
    blocked: str = ""
    widths: list = field(default_factory=list)
    trie: dict | None = None
    cidmap: dict = field(default_factory=dict)
    fallback: dict = field(default_factory=dict)

    def overflow_keys(self):
        if not self.simple or len(self.spans) != 2:
            return {}
        (a, b), (c, d) = sorted(self.spans, key=lambda s: len(s[0]))
        if a != b"\0" or len(b) != 1 or len(c) != 2 or len(d) != 2:
            return {}
        first = b[0] + 1
        if first >= 256 or c != bytes([first, 0]):
            return {}
        start = int.from_bytes(c)
        wide = {
            k: int.from_bytes(k) - start + first for k in self.original if len(k) != 1
        }
        if not all(
            len(k) == 2 and first <= v <= 255 and bytes([v]) not in self.original
            for k, v in wide.items()
        ):
            return {}
        return {bytes([v]): self.original[k] for k, v in wide.items()}

    def split(self, raw):
        if self.simple:
            return [bytes([x]) for x in raw]
        if self.identity:
            if len(raw) % 2:
                raise ValueError("Identity 코드 길이가 홀수")
            return [raw[i : i + 2] for i in range(0, len(raw), 2)]
        codes, pos = [], 0
        while pos < len(raw):
            if self.trie is not None:
                node = self.trie
                end = pos
                while isinstance(node, dict) and end < len(raw):
                    node = node.get(raw[end])
                    end += 1
                if not isinstance(node, int):
                    raise ValueError("지정 CMap에 없는 코드")
                code = raw[pos:end]
                self.cidmap[code] = node
            else:
                code = next(
                    (
                        raw[pos : pos + len(a)]
                        for a, b in self.widths
                        if len(raw) - pos >= len(a)
                        and a <= raw[pos : pos + len(a)] <= b
                    ),
                    None,
                )
                if not code:
                    raise ValueError("문자 코드 경계를 확정할 수 없음")
            codes.append(code)
            pos += len(code)
        return codes


@dataclass
class Report:
    pages: int
    fonts: dict = field(default_factory=dict)
    notes: dict = field(default_factory=lambda: defaultdict(set))
    scan_pages: set = field(default_factory=set)
    tagged: bool = False
    transcripts: dict = field(default_factory=dict)

    @property
    def edited(self):
        return bool(self.transcripts) or any(f.changes for f in self.fonts.values())

    def affected(self):
        return sorted(
            {
                n
                for f in self.fonts.values()
                for n, used in f.use.items()
                if (f.items.keys() | f.changes.keys()) & used.keys()
            }
        )


def make_plan(f):
    simple = f.get("/Subtype") != pdf.Name.Type0
    enc = f.get("/Encoding")
    identity = not simple and str(enc) in ("/Identity-H", "/Identity-V")
    plan = Plan(
        f.objgen,
        str(f.get("/BaseFont", f.get("/Name", "?"))).lstrip("/"),
        [],
        {},
        simple,
        identity,
        "/ToUnicode" in f,
    )
    if plan.has_map:
        try:
            plan.spans, plan.original, _ = read_sections(f.ToUnicode)
        except Exception as exc:
            plan.blocked = str(exc)
    if not simple and not identity:
        if isinstance(enc, pdf.Stream):
            plan.widths, _, plan.cidmap = read_sections(enc)
        else:
            name = str(enc).lstrip("/")
            if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                raise ValueError("표준 CMap 이름을 확인할 수 없음")
            plan.trie = CMapDB.get_cmap(name).code2cid
    return plan


def collect(stream, resources, n, report, active=None, ancestry=()):
    fonts = resources.get("/Font", {})
    stack = []
    image_seen = False
    hidden = False
    text_seen = False
    for args, operator in pdf.parse_content_stream(stream):
        op = str(operator)
        if op == "q":
            stack.append((active, hidden))
        elif op == "Q":
            active, hidden = stack.pop() if stack else (None, False)
        elif op == "Tf":
            active = fonts.get(str(args[0]))
        elif op == "Tr":
            hidden = int(args[0]) == 3
        elif op == "BDC" and len(args) == 2:
            props = args[1]
            if isinstance(props, pdf.Name):
                props = resources.get("/Properties", {}).get(str(props))
            if isinstance(props, pdf.Dictionary) and "/ActualText" in props:
                report.notes[n].add(
                    "ActualText 대체 텍스트가 글꼴 매핑보다 우선할 수 있음"
                )
        elif op == "gs":
            gs = resources.get("/ExtGState", {}).get(str(args[0]), {})
            if "/Font" in gs:
                active = gs.Font[0]
        elif op == "Do":
            x = resources.get("/XObject", {}).get(str(args[0]))
            if x is not None and x.get("/Subtype") == pdf.Name.Form:
                if x.objgen in ancestry or len(ancestry) >= 40:
                    report.notes[n].add("순환 또는 깊은 Form 참조")
                else:
                    sub_text, sub_image = collect(
                        x,
                        x.get("/Resources", resources),
                        n,
                        report,
                        active,
                        ancestry + (x.objgen,),
                    )
                    image_seen |= sub_image
                    text_seen |= sub_text
            elif x is not None and x.get("/Subtype") == pdf.Name.Image:
                image_seen = True
        elif op == "INLINE IMAGE":
            image_seen = True
        elif op in ("Tj", "TJ", "'", '"'):
            chunks = args[0] if op == "TJ" else [args[-1]]
            for s in chunks:
                if not isinstance(s, pdf.String) or not bytes(s):
                    continue
                text_seen = True
                if hidden:
                    report.notes[n].add(
                        "보이지 않는 텍스트(Tr=3)가 있어 읽기 순서와 중복 여부 확인"
                    )
                if active is None or not active.is_indirect:
                    report.notes[n].add("문자열의 간접 글꼴 객체를 식별할 수 없음")
                    continue
                try:
                    k = active.objgen
                    if k not in report.fonts:
                        report.fonts[k] = make_plan(active)
                    plan = report.fonts[k]
                    codes = plan.split(bytes(s))
                    plan.use[n].update(codes)
                    if plan.blocked:
                        report.notes[n].add(plan.name + " · " + plan.blocked)
                except Exception as exc:
                    report.notes[n].add(
                        f"코드 판독 제외 · {active.get('/BaseFont', '?')} · {exc}"
                    )
    return text_seen, image_seen


def corner_bracket(charstring):
    """Only suggest hollow double corner punctuation; user verifies the displayed glyph."""
    pen = RecordingPen()
    charstring.draw(pen)
    rings, points = [], []
    for op, args in pen.value:
        if op in ("moveTo", "lineTo"):
            points.append(args[0])
        elif op == "closePath":
            if points and points[0] == points[-1]:
                points.pop()
            if len(points) != 6:
                return None
            if any(
                a[0] != b[0] and a[1] != b[1]
                for a, b in zip(points, points[1:] + points[:1])
            ):
                return None
            rings.append(points)
            points = []
        else:
            return None
    if len(rings) != 2:
        return None
    corners = []
    for ring in rings:
        xs, ys = zip(*ring)
        rect = [
            (min(xs), max(ys)),
            (max(xs), max(ys)),
            (max(xs), min(ys)),
            (min(xs), min(ys)),
        ]
        corners.append([i for i, p in enumerate(rect) if p not in ring])
    if corners == [[2], [2]]:
        return "『"
    if corners == [[0], [0]]:
        return "』"
    return None


def simple_evidence(f):
    enc = f.get("/Encoding")
    names = {}
    if isinstance(enc, pdf.Dictionary):
        index = 0
        for entry in enc.get("/Differences", []):
            if isinstance(entry, int):
                index = entry
            else:
                names[index] = str(entry).lstrip("/")
                index += 1
        enc = enc.get("/BaseEncoding")
    base = str(enc).lstrip("/")
    default = EncodingDB.get_encoding(base) if base in EncodingDB.encodings else {}
    return names, default


def inspect_font(plan, f, extra, stack):
    if plan.blocked:
        return
    names, base = simple_evidence(f) if plan.simple else ({}, {})
    desc = None if plan.simple else f.DescendantFonts[0]
    face = None
    if desc is not None and "/FontFile2" in desc.get("/FontDescriptor", {}):
        face = FontEvidence(desc, extra, stack)
    unicode_map = None
    if desc is not None:
        info = desc.get("/CIDSystemInfo", {})
        try:
            collection = f"{info.get('/Registry')}-{info.get('/Ordering')}"
            if re.fullmatch(r"[A-Za-z0-9_-]+", collection):
                unicode_map = CMapDB.get_unicode_map(
                    collection, str(f.get("/Encoding")).endswith("-V")
                )
        except CMapDB.CMapNotFound:
            pass
    compact = None
    embedding = f.get("/FontDescriptor", {}).get("/FontFile3")
    if (
        plan.simple
        and embedding is not None
        and embedding.get("/Subtype") == pdf.Name("/Type1C")
    ):
        compact = CFFFontSet()
        compact.decompile(BytesIO(embedding.read_bytes()), None)
        compact = compact[compact.fontNames[0]].CharStrings
    # Some producers serialize the tail of a single-byte font as two-byte CMap keys.
    overflow = plan.overflow_keys()
    keys = {k for used in plan.use.values() for k in used}
    for k in keys:
        code = int.from_bytes(k)
        text = decode(plan.original.get(k))
        item = None
        gid = code if plan.identity else plan.cidmap.get(k)
        if k in overflow:
            recovered = decode(overflow[k])
            if valid(recovered):
                item = Item(
                    None, recovered, "1바이트 본문과 2바이트 문자표의 길이 불일치", True
                )
        name = names.get(code)
        hint = agl.toUnicode(name) if name else base.get(code)
        if not hint and unicode_map is not None and gid is not None:
            hint = unicode_map.cid2unichr.get(gid)
        basis = "글리프 이름 또는 표준 인코딩"
        if face is not None and gid is not None:
            # Existing mappings can be checked against an internal cmap without consulting system fonts.
            if not valid(text) or face.embedded:
                match = face.resolve(gid)
                if match:
                    hint, basis = match
        if item is None and valid(hint):
            if not valid(text):
                plan.fallback[k] = hint
                # A standard encoding already supplies the correct text in a simple font.
                if plan.has_map or name or not plan.simple:
                    item = Item(text, hint, basis, True)
            elif text != hint:
                item = Item(text, hint, basis + "와 기존 대응 불일치")
        if item is None and not valid(text) and not valid(hint):
            guess, reason = None, "문자표 누락 또는 유효하지 않은 값"
            if compact is not None and name and name in compact:
                guess = corner_bracket(compact[name])
                if guess:
                    reason = "이중 꺾쇠 윤곽 · 원본 모양 확인"
            if face is not None and gid is not None and ("glyf" in face.face):
                glyph_id = (
                    gid
                    if face.gids is None
                    else int.from_bytes(face.gids[2 * gid : 2 * gid + 2])
                )
                if 0 < glyph_id < len(face.face.getGlyphOrder()):
                    g = face.face.getGlyphName(glyph_id)
                    if (
                        face.face["glyf"][g].numberOfContours == 0
                        and face.face["hmtx"][g][0] > 0
                    ):
                        guess, reason = (
                            " ",
                            "윤곽이 없고 폭이 있는 글자 · 공백 여부 확인",
                        )
            item = Item(text, guess, reason)
        if item:
            plan.items[k] = item
            if item.automatic:
                plan.changes[k] = item.suggestion


def crosscheck_outlines(report, doc):
    """An anonymous glyph number is evidence only together with its actual outline."""
    from collections import defaultdict
    from hashlib import sha256

    trusted = defaultdict(set)
    seen = []
    programs = {}
    shapes = {}
    for plan in report.fonts.values():
        if not plan.simple or plan.blocked:
            continue
        font = doc.get_object(plan.objgen)
        stream = font.get("/FontDescriptor", {}).get("/FontFile3")
        if stream is None or stream.get("/Subtype") != pdf.Name("/Type1C"):
            continue
        try:
            if stream.objgen not in programs:
                cff = CFFFontSet()
                cff.decompile(BytesIO(stream.read_bytes()), None)
                programs[stream.objgen] = cff[cff.fontNames[0]].CharStrings
            charstrings = programs[stream.objgen]
            names, _ = simple_evidence(font)
            for code in {k for uses in plan.use.values() for k in uses}:
                name = names.get(int.from_bytes(code))
                if not name or name not in charstrings:
                    continue
                cachekey = (stream.objgen, name)
                if cachekey not in shapes:
                    pen = RecordingPen()
                    charstrings[name].draw(pen)
                    shapes[cachekey] = (
                        sha256(repr(pen.value).encode()).digest() if pen.value else None
                    )
                digest = shapes[cachekey]
                if digest is None:
                    continue
                key = (name, digest)
                text = decode(plan.original.get(code))
                if valid(text) and not text.isspace():
                    trusted[key].add(text)
                seen.append((key, plan, code, text))
        except Exception as exc:
            for n in plan.use:
                report.notes[n].add(f"{plan.name} · 윤곽 교차 대조 제외 · {exc}")
    for key, plan, code, text in seen:
        values = trusted[key]
        if code in plan.changes:
            continue
        if text and text.isspace():
            hint = next(iter(values)) if len(values) == 1 else None
            plan.items[code] = Item(
                text, hint, "문자표는 공백이지만 실제 글리프에 윤곽이 있음"
            )
        elif not valid(text) and len(values) == 1:
            plan.items[code] = Item(
                text, next(iter(values)), "같은 PDF의 동일한 글리프 이름·윤곽 대조"
            )
        elif valid(text) and len(values) > 1:
            plan.items[code] = Item(
                text, None, "동일한 글리프 이름·윤곽에 서로 다른 문자값이 있어 검토"
            )


def analyze(data, extra_file=None):
    with pdf.open(BytesIO(data)) as doc, ExitStack() as stack:
        if doc.is_encrypted:
            raise ValueError("암호를 해제한 PDF 사본을 열어 주세요.")
        report = Report(len(doc.pages), tagged="/StructTreeRoot" in doc.Root)
        for n, page in enumerate(doc.pages, 1):
            try:
                text, image = collect(page, page.resources, n, report)
                if not text:
                    report.scan_pages.add(n)
                    report.notes[n].add(
                        "이미지 또는 윤곽 페이지 · 문자 코드 없음 · 지면 OCR 사용 가능"
                    )
                if "/Pattern" in page.resources:
                    report.notes[n].add("패턴 스트림 내부의 문자는 개별 검사 범위 밖")
            except Exception as exc:
                report.notes[n].add(f"본문 일부 해석 실패 · {exc}")
        for plan in report.fonts.values():
            try:
                inspect_font(plan, doc.get_object(plan.objgen), extra_file, stack)
            except Exception as exc:
                for n in plan.use:
                    report.notes[n].add(f"{plan.name} · 자동 대조 불가 · {exc}")
        crosscheck_outlines(report, doc)
        return report


def corrected(data, report):
    with pdf.open(BytesIO(data)) as doc:
        for plan in report.fonts.values():
            if not plan.changes:
                continue
            if plan.blocked:
                raise ValueError(plan.blocked)
            font = doc.get_object(plan.objgen)
            values = dict(plan.original)
            if plan.simple:
                # A simple font consumes exactly one byte. Preserve the entire known spillover table.
                if any(len(k) > 1 for k in values):
                    spill = plan.overflow_keys()
                    if not spill:
                        raise ValueError(
                            f"{plan.name} · 비표준 다중 바이트 문자표를 안전하게 변환할 수 없습니다."
                        )
                    values = {k: v for k, v in values.items() if len(k) == 1}
                    used = {k for counts in plan.use.values() for k in counts}
                    values.update(
                        {
                            k: v
                            for k, v in spill.items()
                            if k not in used or k in plan.changes
                        }
                    )
                for k, v in plan.fallback.items():
                    values.setdefault(k, v.encode("utf-16-be"))
                spans = [(b"\0", b"\xff")]
            elif plan.identity:
                spans = [(b"\0\0", b"\xff\xff")]
            else:
                spans = list(plan.widths or plan.spans)
                for key in plan.changes:
                    if not any(len(a) == len(key) and a <= key <= b for a, b in spans):
                        spans.append((key, key))
            values.update({k: v.encode("utf-16-be") for k, v in plan.changes.items()})
            font.ToUnicode = doc.make_stream(build(spans, values))
        if report.transcripts:
            from visual_text import write_transcripts

            write_transcripts(doc, report)
        buf = BytesIO()
        doc.save(buf)
        return buf.getvalue()


def sample_glyph(data, key, raw):
    """Return a one-glyph PDF using the actual font, independent of the text interpretation."""
    with pdf.open(BytesIO(data)) as source, pdf.new() as doc:
        font = doc.copy_foreign(source.get_object(key))
        pg = doc.add_blank_page(page_size=(150, 110))
        pg.Resources = pdf.Dictionary(Font=pdf.Dictionary(G=font))
        pg.Contents = doc.make_stream(
            f"BT /G 64 Tf 30 30 Td <{raw.hex()}> Tj ET".encode()
        )
        buf = BytesIO()
        doc.save(buf)
        return buf.getvalue()
