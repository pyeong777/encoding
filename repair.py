"""Embedded TrueType evidence, installed reference faces, and atomic publication."""

import os
import re
import tempfile
import unicodedata
from collections import defaultdict
from io import BytesIO
from pathlib import Path

import pikepdf as pdf
from fontTools.ttLib import TTCollection, TTFont


def font_key(name):
    name = re.sub(r"^[A-Z]{6}\+", "", str(name).lstrip("/"))
    return "".join(c for c in name.casefold() if c.isalnum())


def face_names(face):
    table = face["name"]
    return {font_key(name) for i in (1, 4, 6, 16) if (name := table.getDebugName(i))}


def windows_font_paths(names):
    if os.name != "nt":
        return []
    import winreg

    roots = [
        (winreg.HKEY_LOCAL_MACHINE, Path(os.environ["WINDIR"]) / "Fonts"),
        (
            winreg.HKEY_CURRENT_USER,
            Path(os.environ["LOCALAPPDATA"]) / "Microsoft/Windows/Fonts",
        ),
    ]
    paths = []
    for hive, folder in roots:
        try:
            key = winreg.OpenKey(
                hive, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
            )
        except FileNotFoundError:
            continue
        with key:
            for i in range(winreg.QueryInfoKey(key)[1]):
                label, value, _ = winreg.EnumValue(key, i)
                if isinstance(value, str) and any(n in font_key(label) for n in names):
                    paths.append(folder / value)
    return paths


def unicode_by_gid(face):
    result = defaultdict(set)
    for table in face["cmap"].tables if "cmap" in face else ():
        if table.isUnicode():
            for cp, glyph in table.cmap.items():
                if 0 <= cp <= 0x10FFFF and unicodedata.category(chr(cp)) not in {
                    "Cs",
                    "Cc",
                    "Co",
                    "Cn",
                }:
                    result[face.getGlyphID(glyph)].add(chr(cp))
    return result


def geometry(face, gid):
    name = face.getGlyphName(gid)
    glyf = face["glyf"]
    points, ends, flags = glyf[name].getCoordinates(glyf)
    # Coordinates, contour boundaries, on/off-curve bits, and horizontal metrics.
    return tuple(points), tuple(ends), tuple(f & 1 for f in flags), face["hmtx"][name]


class FontEvidence:
    def __init__(self, descendant, extra_file, stack):
        self.face = stack.enter_context(
            TTFont(BytesIO(descendant.FontDescriptor.FontFile2.read_bytes()))
        )
        self.embedded = unicode_by_gid(self.face)
        self.gids = None
        gidmap = descendant.get("/CIDToGIDMap", pdf.Name.Identity)
        if isinstance(gidmap, pdf.Stream):
            self.gids = gidmap.read_bytes()
        elif gidmap != pdf.Name.Identity:
            raise ValueError("지원하지 않는 CIDToGIDMap")
        self.references = []
        self.extra_file = extra_file
        self.stack = stack
        self.loaded = False
        self.memo = {}

    def load_references(self):
        self.loaded = True
        names = face_names(self.face)
        paths = ([self.extra_file] if self.extra_file else []) + windows_font_paths(
            names
        )
        for path in dict.fromkeys(paths):
            if not path.is_file():
                continue
            if path.suffix.lower() in {".ttc", ".otc"}:
                faces = self.stack.enter_context(TTCollection(path, lazy=True)).fonts
            elif path.suffix.lower() in {".ttf", ".otf"}:
                faces = [self.stack.enter_context(TTFont(path, lazy=True))]
            else:
                continue
            for face in faces:
                if (
                    "glyf" in face
                    and names & face_names(face)
                    and face["head"].unitsPerEm == self.face["head"].unitsPerEm
                ):
                    self.references.append((face, unicode_by_gid(face)))

    def resolve(self, cid):
        if cid in self.memo:
            return self.memo[cid]
        gid = cid
        if self.gids is not None:
            entry = self.gids[2 * cid : 2 * cid + 2]
            gid = int.from_bytes(entry, "big") if len(entry) == 2 else 0
        result = self.resolve_gid(gid)
        self.memo[cid] = result
        return result

    def resolve_gid(self, gid):
        if gid == 0 or gid >= len(self.face.getGlyphOrder()):
            return None
        chars = self.embedded.get(gid, set())
        if chars:
            return (next(iter(chars)), "내장 cmap") if len(chars) == 1 else None
        if "glyf" not in self.face:
            return None
        if not self.loaded:
            self.load_references()
        shape = geometry(self.face, gid)
        candidates = set()
        for face, mapping in self.references:
            if gid in mapping and shape == geometry(face, gid):
                candidates.update(mapping[gid])
        if len(candidates) != 1:
            return None
        char = candidates.pop()
        if not shape[0] and not char.isspace():
            return None
        return char, "윤곽 대조" if shape[0] else "공백 폭 대조"


def save_new(path, data):
    """Publish the complete copy without overwriting a file already at the destination."""
    with tempfile.NamedTemporaryFile(
        dir=path.parent, suffix=".tmp", delete=False
    ) as tmp:
        stage = Path(tmp.name)
    try:
        stage.write_bytes(data)
        if os.name == "nt":
            os.rename(stage, path)
        else:
            os.link(stage, path)
    finally:
        stage.unlink(missing_ok=True)
