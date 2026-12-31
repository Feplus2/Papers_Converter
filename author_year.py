"""无编号文献的原生跳转。书签名只用于合并同一引用拆开的矩形，绝不用作条目序号。"""
import hashlib
import re
from collections import Counter, defaultdict

from link_extractor import _Link, _MATH_SPAN_RE, _PROTECTED_LINK, _entry_key, _skeletonize
from reference_parser import author_year_start

_BOOKMARK = re.compile(r"(?:B\d+|cite\.BR\d+)")
_YEAR = re.compile(r"\b(?:19|20)\d\d[a-z]?\b")
_JOIN = re.compile(r"[\s,]{0,6}")


def _groups(failed, pages):
    """同一目标的作者、et al. 和年份可以跨行，但不能跨过正文或分号。"""
    group = []
    for link, category in sorted(failed, key=lambda v: (v[0].page, v[0].c0)):
        if not _BOOKMARK.fullmatch(link.dest_name or "") or link.uri or link.cluster >= 0:
            continue
        if group:
            prev = group[-1][0]
            if (link.page != prev.page or link.dest_name != prev.dest_name
                    or (link.dest_page, link.dest_x, link.dest_y) != (prev.dest_page, prev.dest_x, prev.dest_y)
                    or link.c0 < prev.c1 or not _JOIN.fullmatch(pages[link.page].raw[prev.c1:link.c0])):
                yield group
                group = []
        group.append((link, category))
    if group:
        yield group


def _destination(link, page, starts):
    if not page:
        return None
    # 缩进的首行印刷位置和实际文字必须一致，重复开头或目标纵坐标落在另一条时不选。
    matches = []
    for start, end, rect in page.lines:
        if abs(rect.y0-link.dest_y) <= 7 and abs(rect.x0-link.dest_x) <= 32:
            key = _entry_key(page.skel[start:end+120])[:28]
            matches.extend(starts.get((link.dest_page, key), ()))
    return matches[0] if len(matches) == 1 else None


def _matches_label(label, name, year, authors):
    """只收首姓、首姓 et al.、或可由作者栏核对的双姓加年份。"""
    if _YEAR.findall(label) != [year]:
        return False
    names = label[:label.index(year)].rstrip(" ,")
    if _entry_key(names) in (name, name+"etal"):
        return True
    pair = re.split(r"\s+(?:and|&)\s+", names)
    if len(pair) != 2 or _entry_key(pair[0]) != name:
        return False
    return bool(re.search(r"(?:^|\s)" + re.escape(pair[1]) + r",\s*[A-Z]\.", authors, re.I))


def _locate(link, aligner, blocks, injections):
    hits = []
    for i in aligner.by_page.get(link.page, ()):
        b = blocks[i]
        if b.kind != "paragraph" or _skeletonize(link.text)[0] not in aligner.text_map(i)[0]:
            continue
        bm = aligner.block_map(i)
        coords = aligner.map_span(bm, link) if bm else None
        if not coords:
            continue
        lo, hi = coords
        if (_skeletonize(b.content[lo:hi])[0] != _skeletonize(link.text)[0]
                or any(lo < m.end() and m.start() < hi for pattern in (_MATH_SPAN_RE, _PROTECTED_LINK)
                       for m in pattern.finditer(b.content))
                or any(lo < inj[1] and inj[0] < hi for inj in injections.get(i, ()))):
            continue
        hits.append((i, lo, hi))
    return hits[0] if len(hits) == 1 else None


def bind_author_year(failed, pages, blocks, aligner, injections, result):
    starts, repeats = defaultdict(list), Counter()
    for i, b in enumerate(blocks):
        if b.kind != "reference" or b.src_page is None:
            continue
        m = author_year_start(b.content)
        if not m:
            continue
        name, year = _entry_key(m[1]), m[2]
        key = _entry_key(b.content)[:28]
        if len(key) == 28 and len(name) >= 2:
            starts[b.src_page, key].append((i, name, year, m[0]))
            repeats[name, year] += 1
    if not starts:
        return
    verified, checks = [], Counter()
    for group in _groups(failed, pages):
        first, last = group[0][0], group[-1][0]
        text = pages[first.page].raw[first.c0:last.c1]
        if len(text) > 85 or not _YEAR.search(text) or re.search(r"[<>$\[\]]", text):
            continue
        checks["groups"] += 1
        target = _destination(first, pages[first.dest_page], starts)
        if not target:
            checks["unconfirmed_target"] += 1
            continue
        dest, name, year, authors = target
        if repeats[name, year] > 1 or not _matches_label(text, name, year, authors):
            checks["ambiguous_label"] += 1
            continue
        source = _locate(_Link(first.page, first.c0, last.c1, text), aligner, blocks, injections)
        if not source:
            checks["unconfirmed_source"] += 1
            continue
        i, lo, hi = source
        # 避免 ref-N。阅读器用数字打开条目卡片，而此处只有原生跳转证据。
        # 段落重排或插图分块变化不能导致同一文献的目标 ID 指到别的条目。
        aid = "bib-pdf-" + hashlib.sha256(blocks[dest].content.encode("utf-8")).hexdigest()[:20]
        blocks[dest].bibliography_anchor = aid
        injections.setdefault(i, []).append([lo, hi, "#"+aid, "bib", -1, None])
        for _, category in group:
            result.stats[category][1] -= 1
        result.dropped -= len(group)
        result.injected += 1
        result.stats.setdefault("bib", [0, 0])[0] += 1
        checks["rectangles"] += len(group)
        verified.append(dict(ir=i, page=first.page+1, offset=lo, raw_offset=first.c0,
                             source=blocks[i].content[lo:hi], name=first.dest_name,
                             destination=first.dest_page+1, target=aid, rectangles=len(group),
                             xy=[round(first.dest_x, 2), round(first.dest_y, 2)]))
    result.verification.update(author_year=verified, author_year_stats=dict(checks))
