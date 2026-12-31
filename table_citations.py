"""只在原页和 HTML 能对上、带明确文献表头的末列写入原生链接。"""
import re
from collections import Counter, defaultdict

_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.I | re.S)
_CELL = re.compile(r"<t[dh]\b([^>]*)>(.*?)</t[dh]>", re.I | re.S)
_HEADER = re.compile(r"ref(?:erence)?s?\.?(?:\s*No\.)?", re.I)
_ANNOTATED_HEADER = re.compile(r"References?\s+and\s+Contents?", re.I)
_YEAR_CITATION = re.compile(r"(?<!\d)(?:18|19|20)\d{2}\s+\[(\d{1,4})\](?=\s*[.;,]|\s*$)")
_VALUES = re.compile(r"(?:\d{1,4}|(?:\[\s*\d{1,4}(?:\s*[,;–—-]\s*\d{1,4})*\s*\]\s*;?\s*)+)")


def _span(attrs, name):
    m = re.search(rf"""\b{name}\s*=\s*['"]?(\d{{1,3}})(?!\d)""", attrs, re.I)
    if not m:
        return 0 if name in attrs.lower() else 1
    return int(m[1])


def _column(html, *, annotated=False):
    """按真实 rowspan、colspan 定位。只改纯文本数字，不横跨标签或公式。"""
    if len(re.findall(r"<table\b", html, re.I)) != 1:
        return []
    busy, cells, width = {}, [], None
    for row, match in enumerate(_ROW.finditer(html), 1):
        pos = 0
        last = None
        for cell in _CELL.finditer(match[1]):
            while busy.get(pos, 0) >= row:
                pos += 1
            span, height = (_span(cell[1], key) for key in ("colspan", "rowspan"))
            if not span or not height or pos+span > 256:
                return []
            for k in range(pos, pos+span):
                if busy.get(k, 0) >= row:
                    return []
                busy[k] = row+height-1
            pos += span
            last = (cell, span)
        if not last:
            continue
        cell, span = last
        raw = cell[2].strip()
        header = _ANNOTATED_HEADER if annotated else _HEADER
        if row <= 2 and span == 1 and header.fullmatch(raw):
            width = pos
        if not width or span != 1 or pos != width:
            continue
        if annotated:
            if "<" in raw or ">" in raw:
                return []
            for m in _YEAR_CITATION.finditer(cell[2]):
                if cell[2][:m.start()].count("$") % 2:
                    return []
                offset = match.start(1) + cell.start(2) + m.start(1)
                cells.append((row, width, offset, m[1]))
            continue
        if not _VALUES.fullmatch(raw):
            continue
        for m in re.finditer(r"\d+", cell[2]):
            offset = match.start(1) + cell.start(2) + m.start()
            cells.append((row, width, offset, m[0]))
    return cells


def _annotated_refs(body, entries):
    """说明列中仅认年份后的 [N]。整组矩形正反两次匹配须落在同一组单元格。"""
    cells = _column(body, annotated=True)
    if not cells or len({item[-1]["number"] for item in entries}) < 3:
        return []
    ordered = sorted(entries, key=lambda t: (t[2], t[1]))
    if any(b[2]-a[2] < 2 for a, b in zip(ordered, ordered[1:])):
        return []  # 同一物理行有多个链接且顺序不明

    def match(probes, sequence):
        return [next((c for c in sequence if c[-1] == str(t[-1]["number"])), None) for t in probes]

    left = match(ordered, iter(cells))
    right = match(reversed(ordered), reversed(cells))
    if None in left or left != right[::-1]:
        return []
    return [(j, y, x, *cell, hit) for (j, x, y, _, hit), cell in zip(ordered, left)]


def _locate(hit, parts):
    import fitz

    point = fitz.Point(*hit["point"])
    matches = [(i, j, p) for i, j, p in parts if point in fitz.Rect(p["body"])]
    if len(matches) != 1:
        return None
    i, j, part = matches[0]
    matrix = fitz.Matrix(1, 1).prerotate(part["rotation"])
    r = fitz.Rect(part["body"]) * matrix
    x, y = point * matrix
    if x < r.x0 + .70 * r.width:
        return None
    return i, j, x, y, part


def bind_table_citations(tables, sources, result):
    """唯一单元格、唯一原页矩形且至少三个不同编号顺序吻合。其余不推断。"""
    by_page, groups = defaultdict(list), defaultdict(list)
    for i, parts in enumerate(sources):
        for j, part in enumerate(parts):
            if part["mode"] == "crop":
                by_page[part["page"]].append((i, j, part))
    for hit in result.table_probes:
        loc = _locate(hit, by_page[hit["page"]])
        if loc:
            i, j, x, y, part = loc
            groups[i].append((j, x, y, part, hit))
    kept = []
    for i, entries in groups.items():
        table = tables[i]
        cells = _column(table.content)
        counts = Counter(c[-1] for c in cells)
        physical = Counter(str(r[-1]["number"]) for r in entries)
        unique = {value: (row, col, offset) for row, col, offset, value in cells
                  if counts[value] == physical[value] == 1}
        candidates = []
        if not cells and len(sources[i]) == 1 and not sources[i][0]["rotation"]:
            candidates = _annotated_refs(table.content, entries)
        for j, x, y, part, hit in entries:
            value = str(hit["number"])
            if value not in unique:
                continue
            row, col, offset = unique[value]
            if "rows" in part and not part["rows"][0] <= row <= part["rows"][1]:
                continue
            candidates.append((j, y, x, row, col, offset, value, hit))
        candidates.sort(key=lambda v: v[:3])
        if len(candidates) < 3:
            continue
        # 同一格多个数字可分行，不因同一行内纵坐标的小数误差交换相邻行。
        if any(a[3] > b[3] for a, b in zip(candidates, candidates[1:])):
            continue
        for j, y, x, row, col, offset, value, hit in sorted(candidates, key=lambda c: -c[5]):
            link = f'<a href="#ref-{value}">{value}</a>'
            table.content = table.content[:offset] + link + table.content[offset+len(value):]
            data = dict(hit, table=i+1, row=row, column=col)
            category = data.pop("category")
            kept.append(data)
            result.anchors.add("ref-" + value)
            result.stats[category][1] -= 1
            result.stats.setdefault("ref", [0, 0])[0] += 1
            result.dropped -= 1
            result.injected += 1
    result.verification["table_recovered"] = kept
    result.verification["stats"]["source_unconfirmed"] -= len(kept)
