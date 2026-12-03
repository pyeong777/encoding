"""Read explicit CMap sections without conflating codes of different byte lengths."""

import re


def read_sections(stream):
    source = stream.read_bytes()
    source = re.sub(rb"%[^\r\n]*", b"", source)
    if stream.get("/UseCMap") is not None or re.search(rb"\busecmap\b", source):
        raise ValueError("상속 CMap은 원래 매핑 보존을 위해 수동 검토")
    spans, chars, cids = [], {}, {}
    for section in re.finditer(
        rb"\b(begin(codespacerange|bfchar|bfrange|cidchar|cidrange))\b(.*?)\bend\2\b",
        source,
        re.S,
    ):
        kind = section[2]
        tokens = iter(re.findall(rb"<([\da-fA-F\s]+)>|(\[|\]|\d+)", section[3]))

        def token():
            h, t = next(tokens)
            return bytes.fromhex(h.decode()) if h else t.decode()

        while True:
            try:
                low = token()
            except StopIteration:
                break
            try:
                if kind == b"codespacerange":
                    spans.append((low, token()))
                    continue
                high = token() if kind.endswith(b"range") else low
                dest = token()
                start, end = int.from_bytes(low), int.from_bytes(high)
                if len(low) != len(high) or end < start or end - start > 150000:
                    raise ValueError("CMap 범위를 해석할 수 없음")
                for offset in range(end - start + 1):
                    code = (start + offset).to_bytes(len(low))
                    if kind.startswith(b"cid"):
                        cids[code] = int(dest) + offset
                    elif dest == "[":
                        chars[code] = token()
                    else:
                        chars[code] = (int.from_bytes(dest) + offset).to_bytes(
                            len(dest)
                        )
                if dest == "[" and token() != "]":
                    raise ValueError("CMap 배열 길이 오류")
                if len(chars) + len(cids) > 250000:
                    raise ValueError("CMap 분석 범위 초과")
            except (StopIteration, OverflowError, TypeError) as exc:
                raise ValueError("CMap 항목을 해석할 수 없음") from exc
    if not spans:
        raise ValueError("CMap 코드 범위가 비어 있음")
    return spans, chars, cids


def build(spans, values):
    def literal(raw):
        return "<" + raw.hex().upper() + ">"

    lines = [
        "/CIDInit /ProcSet findresource begin",
        "12 dict begin",
        "begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /Recovered-UCS def",
        "/CMapType 2 def",
    ]
    for i in range(0, len(spans), 100):
        block = spans[i : i + 100]
        lines.append(f"{len(block)} begincodespacerange")
        lines.extend(f"{literal(a)} {literal(b)}" for a, b in block)
        lines.append("endcodespacerange")
    pairs = sorted(values.items())
    for i in range(0, len(pairs), 100):
        block = pairs[i : i + 100]
        lines.append(f"{len(block)} beginbfchar")
        lines.extend(f"{literal(a)} {literal(b)}" for a, b in block)
        lines.append("endbfchar")
    return (
        "\n".join(
            lines
            + [
                "endcmap",
                "CMapName currentdict /CMap defineresource pop",
                "end",
                "end",
                "",
            ]
        )
    ).encode("ascii")
