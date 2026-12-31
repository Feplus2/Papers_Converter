"""Verify a missing numeric right edge against a single, unrotated digital PDF table."""
from bisect import bisect_right
from collections import Counter, defaultdict
from html import unescape
import re
import unicodedata

_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.I | re.S)
_CELL = re.compile(r"<(t[dh])\b([^>]*)>([^<>]*)</\1>", re.I | re.S)
_NUMBER = re.compile(r"[-+]?\d+(?:\.\d+)?")
_GREEK = re.compile(r"[Α-ΡΣ-Ωα-ω]")


def symbol_conflicts(body, words):
    """Flag one Greek letter printed as an ASCII character in a long token.

    Compare only simple single-token cells with a unique source and a unique
    destination. Leave both conflicting strings untouched, even on a match.
    """
    def plain(s):
        return unicodedata.normalize("NFKC", s).replace("−", "-")

    native = Counter(plain(word[4]) for word in words)
    candidates = defaultdict(list)
    for s, count in native.items():
        if not (8 <= len(s) <= 96 and count == 1 and len(re.findall(r"\d", s)) >= 2):
            continue
        for m in _GREEK.finditer(s):
            i = m.start()
            candidates[s[:i], s[i+1:]].append(m[0])
    if not candidates:
        return []
    seen = Counter()
    hits = []
    for row, r in enumerate(_ROW.finditer(body),1):
        for cell in _CELL.finditer(r[1]):
            value = plain(unescape(cell[3]))
            if len(value)>220 or not re.fullmatch(r"[A-Za-z0-9$._{}()+\-]+",value):
                continue
            token = re.sub(r"[$_{}]", "", value)
            if token in native or not 8 <= len(token) <= 96:
                continue
            for i,c in enumerate(token):
                glyphs = candidates.get((token[:i],token[i+1:]))
                if glyphs and c.isalnum():
                    seen[token] += len(glyphs)
                    hits.append((token,dict(row=row, pdf=glyphs[0], ocr=c)))
    return [item for key,item in hits if seen[key] == 1]


def _literal(text):
    return re.sub(r"\s+", "", unescape(text)).strip("$")


def _lines(words):
    groups = []
    for word in sorted(words, key=lambda x: x[1]):
        if not groups or word[1] - groups[-1][0][1] > 1:
            groups.append([])
        groups[-1].append(word)
    return [sorted(g, key=lambda x: x[0]) for g in groups]


def check_right_edge(body, page, rect):
    """Return None or (verified HTML or None, evidence).

    Never infer a numeric value. Accept only a complete grid of literal one-word
    values with identical x positions across rows, one empty printed heading,
    and a provable missing *last* number in every OCR row. A conflicting OCR
    value keeps the original HTML and raises a review flag. No nested markup,
    multi-page tables, multi-row headers or rotated tables.
    """
    rows = list(_ROW.finditer(body))
    if len(rows) < 4 or re.search(r"<(?:a|img|sup|sub)\b|\bcolspan\s*=", body, re.I):
        return
    cells = [list(_CELL.finditer(row[1])) for row in rows]
    if any(not t or _CELL.sub("", r[1]).strip() for r,t in zip(rows,cells)):
        return
    width = len(cells[0]) + 1
    if width < 6 or len(cells[1]) != width-1 or any(c[2].strip() for c in cells[0]):
        return
    if not all(_NUMBER.fullmatch(_literal(c[3])) for c in cells[1][-3:]):
        return
    lines = _lines(page.get_text("words", clip=rect))
    if len(lines) < len(rows):
        return
    data = lines[-len(rows)+1:]
    if len(data[0]) != width:
        return
    xs = [w[0] for w in data[0]]
    if any(b-a < 5 for a,b in zip(xs, xs[1:])):
        return
    # A heading must begin at the same x as the column it describes. Other words stay in that column.
    headings = [""] * width
    for line in lines[:-len(data)]:
        for x, _, end, _, text, *_ in line:
            j = bisect_right(xs, x+1.25)-1
            if (j < 0 or (not headings[j] and abs(x-xs[j])>1.25)
                    or (j+1<width and end > xs[j+1]+0.5)):
                return
            headings[j] += text
    if headings.count("") != 1:
        return
    gap = headings.index("")
    if not 0 < gap < width-3 or [_literal(h[3]) for h in cells[0]] != [h for h in headings if h]:
        return
    # First-column groups can use a real rowspan; no invented labels for blank cells.
    remaining = 0
    conflicts = []
    edge = []
    for i,(line,row) in enumerate(zip(data,cells[1:]),1):
        start = width-len(line)
        if start not in (0,1) or any(abs(w[0]-x)>1.25 for w,x in zip(line,xs[start:])):
            return
        if any(not _NUMBER.fullmatch(w[4]) for w in line[gap+1-start:]):
            return
        if not re.search(r"[a-zA-Z]", line[gap-start][4]):
            return
        if any(c[2].strip() for c in row[1:]):
            return
        attrs = row[0][2].strip()
        span = re.fullmatch(r"""rowspan\s*=\s*["']?([1-9]\d{0,2})["']?""", attrs, re.I)
        if attrs and not span:
            return
        if (bool(start) != bool(remaining) or (span and remaining)
                or [_literal(c[3]) for c in row] != [w[4] for w in line[:-1]]):
            conflicts.append(i)
        remaining = int(span[1])-1 if span else max(0, remaining-1)
        edge.append(line[-1][4])
    evidence = {"column":width, "header_gap":gap+1, "values":edge, "conflicting_rows":conflicts}
    if conflicts or remaining:
        return None, evidence
    # Insert at original offsets from right to left, preserving every existing cell verbatim.
    tag = cells[0][gap][1]
    additions = [(rows[0].start(1)+cells[0][gap].start(), f"<{tag}></{tag}>")]
    additions.extend((r.end(1), "<td>"+v+"</td>") for r,v in zip(rows[1:], edge))
    for pos, s in reversed(additions):
        body = body[:pos] + s + body[pos:]
    return body, evidence
