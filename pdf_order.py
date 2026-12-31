"""从原 PDF 回查 OCR 块的局部阅读顺序。所有编辑都只移动或切分输入字符。"""
import logging
import math
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

from content_processor import _FIG_CAP_START_RE
from conversion_audit import record
from link_extractor import _REF_NUM_RE
from reference_parser import _comparison_key, _INLINE_MARK_RE, _looks_like_author, _native_gap, author_year_start

logger = logging.getLogger(__name__)


def _key(s):
    return "".join(c for c in unicodedata.normalize("NFKC", s).casefold() if c.isalnum())


def _part(b):
    return (b.get("_source_parts") or [{}])[0]


def _text(b):
    return (b.get("text") or "").strip()


class _Page:
    """统一到左上原点的千分坐标，按单词中心落框。旋转或无单位时不做移动。"""
    def __init__(self, page, space):
        self.page = page
        self.space = space
        self.factors = (1, 1) if space == "mineru" else (500 / page.rect.width, 500 / page.rect.height)
        self.words = None

    def box(self, b):
        raw = _part(b).get("bbox")
        if raw and not self.page.rotation:
            r = [v * self.factors[i % 2] for i, v in enumerate(raw)]
            if min(r) >= 0 and max(r) <= 1001:
                return r
        return None

    def physical(self, b):
        box = self.box(b)
        if not box:
            return ""
        if self.words is None:
            self.words = [(500*(w[0]+w[2])/self.page.rect.width, 500*(w[1]+w[3])/self.page.rect.height, w[4])
                          for w in self.page.get_text("words")]
        x, y, z, q = box
        words = [w for w in self.words if x <= w[0] < z and y <= w[1] < q]
        return " ".join(w[2] for w in sorted(words, key=lambda w: (round(w[1] / 5), w[0])))

    def verified(self, rows):
        # 文献只按编号和物理位置移动。重音可能在 PDF 中是独立的字形，原 OCR 姓名不改。
        return all(len(_key(_text(b))) >= 15 and _comparison_key(_text(b)) == _comparison_key(self.physical(b))
                   for b in rows)

    def column(self, rows, *, max_gap=9):
        boxes = [self.box(b) for b in rows]
        if not all(boxes) or max(r[0] for r in boxes) - min(r[0] for r in boxes) > 28:
            return False
        return all(a[1] < b[1] and -5 <= b[1] - a[3] <= max_gap for a, b in zip(boxes, boxes[1:]))


def _marker(b):
    if b["type"] == "ref_text" and (m := _REF_NUM_RE.match(_text(b))):
        return m.lastindex, int(m[m.lastindex])
    return None


def _local_order(items, page, idx, style, lo, hi):
    """仅修同一栏内有前后编号佐证的短逆序。不得跨越未编号块。"""
    if hi - lo > 5 or lo < 2:
        return None
    seq = list(range(lo - 1, hi + 1))
    if any(n not in idx for n in seq):
        return None
    if hi + 1 in idx and page.column([items[idx[hi]], items[idx[hi+1]]]):
        seq.append(hi + 1)
    indices = [idx[n] for n in seq]
    first, last = min(indices), max(indices)
    if (indices[0] != first or last - first + 1 != len(indices)
            or any(_marker(items[j]) != (style, n) for j, n in zip(indices, seq))):
        return None
    rows = [items[j] for j in indices]
    if page.column(rows) and page.verified(rows):
        return dict(zip(range(first, last+1), ([b] for b in rows)))
    return None


def _early_reference(items, page, marks, idx, style, lo, hi):
    """一条起始行被提到页首。定位应在的连续邻域，单独验证续行与夹在其内的下一条。"""
    i = idx[hi]
    if (i != marks[0][0] or hi - lo < 3 or hi >= 1900 or hi+1 not in idx and hi+2 not in idx):
        return None
    prev = idx.get(hi-1, idx.get(hi-2))
    nxt = idx.get(hi+1, idx.get(hi+2))
    if not prev or not (i < prev < nxt <= prev + 2):
        return None
    between = [(s, n) for j, (s, n) in marks if i < j <= prev]
    if (len(between) < 2 or any(s != style or n >= hi for s, n in between)
            or any(b <= a for a, b in zip(between, between[1:]))):
        return None
    head, before, after = items[i], items[prev], items[nxt]
    row = [before, head, *items[prev+1:nxt+1]]
    if not page.verified(row):
        return None
    if hi-1 not in idx:
        # 一个原本缺失的条目，仅当 PDF 的同款完整行能验证时才允许移到它之后。
        # 实际补文本仍由 reference_parser._restore_gaps 完成。
        if (hi+1 not in idx or nxt != prev+1 or not page.column(row, max_gap=55)
                or not _native_gap(page.page.get_text(), _text(before), _text(head), hi-2, hi, style)):
            return None
    elif not page.column(row):
        # 只接受左右两栏均有连续相邻编号、首行高度相同的换栏处。
        if not (nxt == prev+1 and hi+1 in idx and lo in idx and hi-2 in idx
                and page.column([items[idx[hi-2]], before]) and page.column([head, after])):
            return None
        left, right = page.box(items[idx[lo]]), page.box(head)
        if not (left and abs(left[1]-right[1]) < 12 and left[2] < right[0]
                and page.box(before)[2] < right[0] and page.verified([items[idx[lo]], items[idx[hi-2]]])):
            return None
    if nxt == prev+1:
        if hi+1 not in idx:
            return None
        return {i: [], prev: [before, head]}

    tail = items[prev+1]
    if tail["type"] != "ref_text" or _marker(tail) or not _text(head).endswith((",", ";")):
        return None
    text = _text(tail)
    split = [m for m in _INLINE_MARK_RE.finditer(text)
             if m.lastindex == style and int(m[style]) == hi+1 and _looks_like_author(text[m.end():])]
    if len(split) != int(hi+1 not in idx):
        return None
    cut = split[0].start() if split else len(text)
    prefix = text[:cut].rstrip()
    if not re.search(r"\b(?:1[5-9]|20)\d{2}\b", prefix) or not prefix.endswith("."):
        return None
    joined = dict(head, text=_text(head) + " " + prefix,
                  _source_parts=[_part(head), dict(_part(tail), span=[0, len(prefix)])])
    remain = [dict(tail, text=text[cut:], _source_parts=[dict(_part(tail), span=[cut, len(text)])])] if split else []
    return {i: [], prev: [before, joined], prev+1: remain}


def _overlapping_prefix(items, page, i, j, style, n):
    """只合并同一原文的重复识别。两个输入块分别逐字支持完整原条目的前、后半。"""
    if (j != i+1 or i < 1 or j+1 >= len(items)
            or _marker(items[i-1]) != (style, n-1) or _marker(items[j+1]) != (style, n+1)
            or items[i-1]["page_idx"] != page.page.number or items[j+1]["page_idx"] != page.page.number):
        return None
    a, b = page.box(items[i]), page.box(items[j])
    if not a or not b or abs(a[0]-b[0]) > 9 or not a[1] <= b[1] < a[3] < b[3]:
        return None
    prefix, long = _text(items[i]), _text(items[j])
    if len(prefix) < 36 or len(long) < len(prefix)+20 or not prefix.endswith((",", ";")):
        return None
    raw = _native_gap(page.page.get_text(), _text(items[i-1]), _text(items[j+1]), n-1, n+1, style)
    if len(raw) != 1 or not raw[0].startswith(prefix + " ") or page.physical(items[i]) != prefix:
        return None
    tail = raw[0][len(prefix)+1:]
    if not long.endswith(tail) or len(tail) < 20:
        return None
    repeated = long[:-len(tail)].rstrip()
    if (len(repeated) != len(prefix) or re.findall(r"\d+", prefix) != re.findall(r"\d+", repeated)
            or sum(x != y for x, y in zip(repeated, prefix)) > 2):
        return None
    parts = [_part(items[i]), dict(_part(items[j]), span=[len(long)-len(tail), len(long)])]
    return dict(items[i], text=prefix + " " + tail, _source_parts=parts)


def _reorder_references(items, page, indices, counts, edits, audit):
    marks = [(i, marker) for i in indices if (marker := _marker(items[i]))]
    for (i, (style, hi)), (j, (other, lo)) in zip(marks, marks[1:]):
        if hi == lo and style == other and counts[hi] == 2 and not edits.keys() & {i, j}:
            joined = _overlapping_prefix(items, page, i, j, style, hi)
            if joined:
                edits[i], edits[j] = [joined], []
                record(audit, "reference.overlap", changed=True, number=hi, page=page.page.number+1,
                       blocks=[i, j], result=joined["_source_parts"])
        if hi <= lo or style != other:
            continue
        unique = {n: k for k, (s, n) in marks if style == s and counts[n] == 1}
        plan = None
        if hi in unique and lo in unique:
            plan = (_local_order(items, page, unique, style, lo, hi)
                    or _early_reference(items, page, marks, unique, style, lo, hi))
        info = dict(page=page.page.number+1, numbers=[hi, lo], blocks=[i, j])
        if not plan or edits.keys() & plan.keys():
            record(audit, "reference.inversion", **info)
            continue
        # 写回前再次核对完整字符，不允许相邻条目丢字或重复。
        before = Counter(word for k in plan for word in _text(items[k]).split())
        after = Counter(word for rows in plan.values() for row in rows for word in _text(row).split())
        if before != after:
            record(audit, "reference.inversion", **info)
            continue
        edits.update(plan)
        record(audit, "reference.order", changed=True, **info, positions=sorted(plan),
               result=[b["_source_parts"] for k in sorted(plan) for b in plan[k]])


def _cut(text, left, right):
    """按照归一化长度找到唯一的空白断点，原文和公式一字不动。"""
    if _key(text) != left + right:
        return None
    length = 0
    cuts = []
    for match in re.finditer(r"\S+\s+", text):
        length += len(_key(match[0]))
        if length == len(left):
            cuts.append((match.start() + len(match[0].rstrip()), match.end()))
        if length > len(left):
            break
    if len(cuts) == 1:
        a, b = cuts[0]
        if _key(text[:a]) == left and _key(text[b:]) == right:
            return a, b
    return None


def _move_between(items, page, u, j, i, suffix):
    """右上段提前到左栏标题之前，左栏却已经含右下续文。只插入一段，绝不补写。"""
    upper, lower, heading = items[u], items[j], items[u+1]
    if (i != j+1 or j-u not in (2, 3) or not heading.get("text_level")
            or any(b["type"] != "text" or b["page_idx"] != page.page.number for b in items[u:i+1])
            or upper.get("text_level") or any(b.get("text_level") for b in items[u+2:i+1])):
        return None, "intervening_blocks"
    right = page.box(items[i])
    left_side = [page.box(b) for b in items[u+1:i]]
    if (not all(left_side) or any(r[2] > right[0]+16 for r in left_side)
            or abs(left_side[0][1]-right[1]) > 22 or not page.column(items[u+2:i], max_gap=22)):
        return None, "columns"
    if u and items[u-1].get("page_idx") == page.page.number and (box := page.box(items[u-1])):
        if box[0] >= right[0] - 20 and abs(box[3]-page.box(upper)[1]) < 18:
            return None, "multiple_upper_blocks"
    text, middle = _text(lower), _text(upper)
    start, native, top = _key(page.physical(lower)), _key(page.physical(upper)), _key(middle)
    if (min(map(len, (start, suffix, top, native))) < 65 or native[:50] != top[:50]
            or native[-50:] != top[-50:] or abs(len(native)-len(top)) > .08*len(top)):
        return None, "physical_text"
    cut = _cut(text, start, suffix)
    if not cut:
        return None, "split_not_unique"
    a, b = cut
    left, tail = text[:a], text[b:]
    if (re.search(r"[-‐\u00ad]$", left) or re.search(r"[-‐\u00ad]$", middle)
            or any(s.count("$") % 2 or "$$" in s or re.search(r"<(?:img|table)\b|!\[", s, re.I)
                   for s in (left, middle, tail))):
        return None, "protected_span"
    moved = left + " " + middle + " " + tail
    if Counter(moved.split()) != Counter(text.split() + middle.split()):
        return None, "tokens"
    parts = [dict(_part(lower), span=[0, a]), _part(upper),
             dict(_part(items[i]), text_block=_part(lower)["block"], span=[b, len(text)])]
    return dict(lower, text=moved, _source_parts=parts), ""


def _trace_empty(items, page, i, edits, extra, audit, stats):
    blank = items[i]
    box = page.box(blank)
    if not box:
        return
    stats["empty_boxes"] += 1
    suffix = _key(page.physical(blank))
    if len(suffix) < 48:
        return
    near = [j for j in range(i-1, max(-1, i-32), -1) if items[j]["type"] == "text"
            and _text(items[j]) and _part(items[j]).get("bbox")
            and items[j]["page_idx"] <= page.page.number]
    matches = [j for j in near if _key(_text(items[j])).count(suffix) == 1]
    if len(matches) != 1:
        return
    j = matches[0]
    stats["located_boxes"] += 1
    text = _text(items[j])
    in_text = _key(text)
    if in_text.endswith(suffix):
        stats["suffixes"] += 1
    pos = in_text.index(suffix)
    extra[j].append(dict(_part(blank), text_block=j, normalized_span=[pos, pos+len(suffix)]))
    if j != near[0] or items[j]["page_idx"] != page.page.number:
        return
    left = page.box(items[j])
    if not left or left[2] > box[0]+16:
        return
    above = [k for k in near[1:] if items[k]["page_idx"] == page.page.number
             and (r := page.box(items[k])) and abs(r[2]-box[2]) < 35 and r[0] >= box[0]-20
             and abs(r[3]-box[1]) <= 16 and len(_text(items[k])) > 75]
    if not above:
        return
    info = dict(page=page.page.number+1, blocks=above + [j, i])
    if len(above) != 1 or edits.keys() & set(info["blocks"]) or len(extra[j]) > 1:
        record(audit, "paragraph.order", **info, reason="overlap")
        return
    u = above[0]
    result, reason = _move_between(items, page, u, j, i, suffix)
    if result:
        edits[u], edits[j] = [], [result]
        record(audit, "paragraph.order", changed=True, **info, result=result["_source_parts"])
    else:
        record(audit, "paragraph.order", **info, reason=reason,
               regions=[_part(items[k]) for k in info["blocks"]])


def _captions(item):
    lines = item.get(item["type"] + "_caption") or []
    return [lines] if isinstance(lines, str) else lines


def _print_blocks(page):
    """以印刷字号和物理文本块区分正文与图注。只用于定位，不能取代公式和原始字符。"""
    import fitz
    flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
    for block in page.get_text("dict", flags=flags)["blocks"]:
        spans = [s for line in block.get("lines", []) for s in line["spans"]]
        sizes = Counter()
        for s in spans:
            sizes[round(s["size"], 1)] += len(s["text"])
        if sizes:
            box = [round(x * 1000 / (page.rect.height if i % 2 else page.rect.width), 2)
                   for i, x in enumerate(block["bbox"])]
            yield box, sizes.most_common(1)[0][0], _key("".join(s["text"] for s in spans))


def _printed_region(rows, text, caption=False):
    """要求完整图注或一个唯一的正文区域。正文可以被排版系统分成两个相接的印刷块。"""
    key = _key(re.sub(r"\\(?:mathrm|mathsf|text|times|cdot)\b", "", text))
    if len(key) < (55 if caption else 180):
        return None
    hits = []
    for i, (rect, size, value) in enumerate(rows):
        a, b, c, d = rect
        if caption:
            if value == key:
                hits.append((rect, size))
            continue
        if not value.startswith(key[:42]):
            continue
        for j in (i, i+1):
            if j >= len(rows):
                break
            box, font, tail = rows[j]
            if j > i:
                if (font != size or abs(box[0]-a) > 12 or abs(box[2]-c) > 12
                        or not -6 <= box[1]-d <= 16):
                    break
                value += tail
            if (value.endswith(key[-42:]) and abs(len(value)-len(key)) <= .03 * len(key)
                    and sum(key[k:k+16] in value for k in range(0, len(key), 16))
                    >= .85 * math.ceil(len(key)/16)):
                hits.append(([a, b, c, box[3]], size))
    return hits[0] if len(hits) == 1 else None


def _separate_figure_body(items, page, i, edits, audit):
    """某个图块的两段长图注，一段为独立可验证的图注，另一段实际在未结束的正文栏。"""
    item = items[i]
    lines = _captions(item)
    if len(lines) != 2 or not page.box(item):
        return
    caps = [k for k, s in enumerate(lines) if _FIG_CAP_START_RE.match(s)]
    if len(caps) != 1:
        return
    c = caps[0]
    caption, body = lines[c], lines[1-c]
    if (len(body) < 260 or not re.match("[a-z]", body) or body.count("$") % 2
            or not re.search(r"[.?!]$", caption.strip()) or not re.search(r"\.\s+[A-Z]", body)):
        return
    prev = i-1
    while prev >= 0 and items[prev]["type"] in ("image", "chart", "footer", "header", "page_number"):
        prev -= 1
    if prev < 0 or prev in edits:
        return
    left = items[prev]
    before = _text(left)
    if (left["type"] != "text" or left.get("text_level") or not 90 <= len(before) < 3900
            or not re.search(r"[a-z]$", before) or before.count("$") % 2):
        return
    p = page.page.number
    if left.get("page_idx") not in (p, p-1) or not _part(left).get("bbox"):
        return
    rows = list(_print_blocks(page.page))
    a = _printed_region(rows, caption, caption=True)
    b = _printed_region(rows, body)
    if not a or not b or b[1] < 1.07 * a[1]:
        return
    cap, pos = a[0], b[0]
    if not 290 < pos[2]-pos[0] < 510:
        return
    same = left["page_idx"] == p
    # 同页左栏末尾接右栏，图注在两栏下。或上页右栏末尾接本页第一张图注下方的左栏。
    if same:
        prev_box = page.box(left)
        if (not prev_box or prev_box[2] > pos[0] or pos[0] < 490 or abs(prev_box[3]-pos[3]) > 10
                or cap[1] < pos[3]+28 or not c):
            return
    else:
        if (p < 1 or page.page.parent[p-1].rotation or pos[2] > 500 or c
                or abs(pos[0]-cap[0]) > 10 or not 10 <= pos[1]-cap[3] <= 48):
            return
        prev_page = page.page.parent[p-1]
        prev_box = _Page(prev_page, page.space).box(left)
        if not prev_box or prev_box[0] < 490 or prev_box[3] < 870:
            return
        rows = list(_print_blocks(prev_page))
    end = _key(re.sub(r"\\(?:mathrm|text)\b", "", before))[-35:]
    if len(end) < 30 or sum(size == b[1] and abs(box[3]-prev_box[3]) <= 10 and s.endswith(end)
                            for box, size, s in rows) != 1:
        return
    field = item["type"] + "_caption"
    box = [round(v/page.factors[k % 2], 2) for k, v in enumerate(pos)]
    part = dict(_part(item), bbox=box, role="caption_body", field=field, line=1-c)
    edits[i] = [dict(item, **{field: [caption]}),
                dict(type="text", text=body, page_idx=p, bbox=box, _source_parts=[part])]
    record(audit, "paragraph.caption_body", changed=True, page=p+1, blocks=[prev, i],
           caption_box=cap, body_box=pos, units="normalized-1000", line=1-c)


def _panel_labels(items, page, texts, images):
    """只隔离没有独立文字层、位置却在带图号的图版边缘或内部的识别标签。"""
    if not texts or not any(_FIG_CAP_START_RE.match(s) for i, _ in images for s in _captions(items[i])):
        return []
    # 整页拼图中，短轴标或图例也会打断前后页的一句话。每一小块都须落在图版
    # 内部，靠近面板，整组无独立文字层。保留它们，避免与下一段直接合成一句。
    frame = [fn(r[k] for _, r in images) for k, fn in enumerate((min, min, max, max))]
    plate = (len(images) >= 3 and frame[3] - frame[1] >= 520 and 1 <= len(texts) <= 8
             and all(not items[i].get("text_level") and len(_text(items[i])) <= 70
                     and not re.search(r"[.!?。！？]$", _text(items[i])) for i in texts))
    labels = []
    for i in texts:
        box = page.box(items[i])
        if not box or items[i].get("text_level"):
            continue
        inside = (plate and frame[0]-6 <= box[0] and frame[1]-6 <= box[1]
                  and box[2] <= frame[2]+6 and box[3] <= frame[3]+6)
        single = (re.fullmatch("[a-zA-Z]", _text(items[i]))
                  and box[2]-box[0] <= 34 and box[3]-box[1] <= 28)
        # 同一列上下两个面板之间的短轴标。不得仅凭括号内有单位就认作图中文字。
        axis = (len(_text(items[i])) <= 65 and re.fullmatch(r"[A-Z][A-Za-z ]+ \([^()]+\)", _text(items[i]))
                and any(l <= box[0] and r >= box[2] and 0 <= box[1]-b <= 16
                        for _, (l, t, r, b) in images)
                and any(l <= box[0] and r >= box[2] and -10 <= t-box[3] <= 16
                        for _, (l, t, r, b) in images))
        if not inside and not single and not axis:
            continue
        x, y = (box[2]+box[0])/2, (box[3]+box[1])/2
        if (any(l-24 <= x <= r+24 and t-24 <= y <= b+24 and r-l > 55 and b-t > 50
                for _, (l, t, r, b) in images)
                and not page.physical(items[i])):
            labels.append(i)
    return [] if plate and labels != texts else labels


def _printed_table_image(item, page, box):
    """只在图像上方紧邻相同的印刷表题时恢复表格，避免表图被并入前图。"""
    lines = _captions(item)
    if (not item.get("img_path") or len(lines) != 1 or item.get("table_body")
            or not re.match(r"^(?i:Table)\s+\d+\b[.:\s]+[A-Z]", lines[0])):
        return None
    key = _key(lines[0])
    if len(key) < 24:
        return None
    hits = [r for r, _, text in _print_blocks(page.page)
            if text == key and -2 <= box[1] - r[3] <= 14
            and abs(r[0] - box[0]) <= 12 and r[2] <= box[2] + 12]
    if len(hits) != 1:
        return None
    return dict(item, type="table", table_caption=lines,
                table_footnote=item.get(item["type"] + "_footnote") or [])


def _page_furniture(items, page, indices, edits, audit):
    """图内成组标签独立保留，续表页脚留在核对图中。二者都不能成为续句的一半。"""
    texts = [i for i in indices if items[i]["type"] == "text" and _text(items[i])]
    images = []
    for i in indices:
        if items[i]["type"] not in ("image", "chart") or not (r := page.box(items[i])):
            continue
        table = _printed_table_image(items[i], page, r)
        if table:
            edits[i] = [table]
            record(audit, "table.image_caption", changed=True, page=page.page.number+1,
                   block=i, bbox=_part(items[i])["bbox"])
        else:
            images.append((i, r))
    panels = [r for _, r in images]
    for i, _ in images:
        _separate_figure_body(items, page, i, edits, audit)
    labels = _panel_labels(items, page, texts, images)
    # 图中整段列表被识别为正文。只接受完全在图内且图后紧跟正式图注的情形。
    for i in texts:
        if (i in labels or not i or i+1 >= len(items) or items[i-1]["type"] != "image"
                or items[i-1].get("page_idx") != page.page.number
                or items[i+1].get("page_idx") != page.page.number
                or not _FIG_CAP_START_RE.match(_text(items[i+1]))
                or len(re.findall("[➢•▪]", _text(items[i]))) < 3):
            continue
        rect, inner = page.box(items[i-1]), page.box(items[i])
        if (rect and inner and rect[0] <= inner[0] and rect[1] <= inner[1] and rect[2] >= inner[2]
                and rect[3] >= inner[3] and not page.physical(items[i])
                and _key(page.physical(items[i+1])) == _key(_text(items[i+1]))):
            labels.append(i)
    series = [i for i in texts if re.fullmatch(r"[①-⑳]\s+[^。.!?]{1,60}", _text(items[i]))]
    if (len(panels) >= 3 and len(series) >= 3 and not set(series).intersection(labels)
            and all(ord(_text(items[i])[0]) == ord(_text(items[series[0]])[0])+k
                    for k, i in enumerate(series))):
        boxes = [page.box(items[i]) for i in series]
        # OCR 偶尔把图例最后一项误判为标题。逐行要求右侧确有图块，不能只看圈号。
        if (all(boxes) and max(b[0] for b in boxes) - min(b[0] for b in boxes) < 15
                and all(a[3] < b[1] for a, b in zip(boxes, boxes[1:]))
                and all(any(p[0] >= b[2]-8 and p[1] <= (b[1]+b[3])/2 <= p[3]
                            for p in panels) for b in boxes)
                and (series == texts or (
                    all(any(p[2] <= b[0]+8 and p[1] <= (b[1]+b[3])/2 <= p[3]
                            for p in panels) for b in boxes)
                    and any(_FIG_CAP_START_RE.match(s) for i, _ in images for s in _captions(items[i]))))
                and not any(page.physical(items[i]) for i in series)):
            labels.extend(series)
    if labels:
        for i in labels:
            edits[i] = [dict(items[i], text_level=None,
                             _source_parts=[dict(_part(items[i]), role="figure_label")])]
        record(audit, "paragraph.figure_labels", changed=True, page=page.page.number+1,
               blocks=sorted(labels))
    for i in texts:
        if (not i or items[i-1]["type"] != "table" or items[i-1]["page_idx"] != page.page.number
                or not re.fullmatch(r"\(Continues\)", _text(items[i]), re.I)):
            continue
        box, table = page.box(items[i]), page.box(items[i-1])
        doc, p = page.page.parent, page.page.number
        if (not box or not table or box[1] < 850 or not 0 <= box[1]-table[3] <= 22
                or p+1 >= len(doc) or page.physical(items[i]) != _text(items[i])):
            continue
        label = re.compile(r"\bTable\s+([a-z]?\d+)\s*\(Continued\)", re.I)
        current, nxt = (label.search(pg.get_text()[:240]) for pg in (page.page, doc[p+1]))
        if current and nxt and current[1] == nxt[1]:
            edits[i] = [dict(items[i], _table_cue=True)]
            record(audit, "paragraph.table_cue", changed=True, page=p+1, block=i, text=_text(items[i]))


def _bibliography_boundary(items, page, indices, edits, audit):
    """双栏正文同高度结束，下方两栏才是参考文献。只移动能对上原文的块。"""
    headings = [i for i in indices if items[i]["type"] == "text" and items[i].get("text_level")
                and _text(items[i]).lower() == "references"]
    if len(headings) != 1 or headings[0] <= indices[0]:
        return
    h = headings[0]
    label, left = page.box(items[h]), page.box(items[h-1])
    if (not label or not left or label[2] >= 490 or left[2] >= 510 or items[h-1]["type"] != "text"
            or not 0 < label[1] - left[3] <= 45 or abs(left[0]-label[0]) > 12):
        return
    tail = [i for i in indices if i > h and items[i]["type"] not in ("header", "footer", "page_number")]
    upper = [i for i in tail if items[i]["type"] == "text"]
    if (not upper or any(items[i]["type"] not in ("text", "ref_text") for i in tail)
            or upper != list(range(upper[0], upper[-1]+1))
            or not any(items[i].get("text_level") and _text(items[i]).lower()
                       in ("author contributions", "conflict of interest", "funding") for i in upper)):
        return
    boxes = [page.box(items[i]) for i in upper]
    if (not all(boxes) or any(b[0] < left[2] or b[3] >= label[1] for b in boxes)
            or not page.column([items[i] for i in upper], max_gap=45)
            or abs(boxes[-1][3] - left[3]) > 10 or boxes[0][1] > 150):
        return
    refs = [i for i in tail if items[i]["type"] == "ref_text"]
    footers = [i for i in indices if i > h and items[i]["type"] == "footer"
               and len(_text(items[i])) >= 75 and author_year_start(_text(items[i]))]
    if footers:
        # 仅有一对条目、被 OCR 当成页脚。还需下一页同风格文献佐证。
        following = items[indices[-1]+1:indices[-1]+6]
        if (refs or len(footers) != 2 or not all(page.box(items[i]) for i in footers)
                or sum(b["type"] == "ref_text" and b.get("page_idx") == page.page.number+1
                       and bool(author_year_start(_text(b))) for b in following) < 2):
            return
        refs = sorted(footers, key=lambda i: page.box(items[i])[0])
    if not refs or edits.keys() & set([h-1, h, *upper, *refs]):
        return
    second = next((i for i in refs if page.box(items[i]) and page.box(items[i])[0] >= 500), None)
    if second is None or not page.box(items[refs[0]]):
        return
    first = [refs[0], second]
    a, b = [page.box(items[i]) for i in first]
    # 右列首项可能与左列标题顶齐，也可能与标题下方的第一条顶齐。
    if (abs(a[0]-left[0]) > 15 or abs(b[0]-boxes[-1][0]) > 15
            or min(abs(a[1]-b[1]), abs(label[1]-b[1])) > 8
            or not 0 <= a[1]-label[3] <= 24 or a[2] > b[0]
            or any(not author_year_start(_text(items[i])) for i in first)):
        return
    if any(not _text(items[i]) or _key(_text(items[i])) != _key(page.physical(items[i]))
           for i in [h-1, h, *upper, *first]):
        return
    moved = [items[i] for i in upper]
    join = not moved[0].get("text_level")
    if join:
        prefix, extra = _text(items[h-1]), _text(moved[0])
        if not (re.search(r"[a-z]$", prefix) and re.match(r"[a-z]", extra)
                and not any(t.count("$") % 2 for t in (prefix, extra))):
            return
        parts = [_part(items[h-1]), dict(_part(moved[0]), joined=True, intervening_media=False)]
        edits[h-1] = [dict(items[h-1], text=prefix+" "+extra, _source_parts=parts)]
        moved = moved[1:]
    edits[h] = [*moved, items[h]]
    if footers:
        edits[h].extend(dict(items[i], type="ref_text") for i in refs)
    for i in upper + footers:
        edits[i] = []
    record(audit, "reference.boundary", changed=True, page=page.page.number+1, heading=h,
           moved=upper, joined=join, restored_footers=refs if footers else [])


def _plate_continuation(doc, left, right, middle):
    """确认印刷页上为右栏末尾、若干整页图版、左栏开头。正文出现于中间任意一页就放弃。"""
    first, last = left.get("page_idx"), right.get("page_idx")
    if not (type(first) is type(last) is int and 0 <= first < last < len(doc) and 2 <= last-first <= 3
            and 120 <= len(_text(left)) <= 6000 and len(_text(right)) >= 90
            and re.search(r"[a-z]$", _text(left)) and re.match(r"[a-z]{2}", _text(right))
            and not any(b.get("text_level") or _text(b).count("$") % 2 for b in (left, right))
            and any(_part(b).get("role") == "figure_label" for b in middle)):
        return False
    for b in middle:
        if b["type"] in ("image", "chart", "aside_text", "header", "footer", "page_number"):
            continue
        if b["type"] == "text" and (not _text(b) or _part(b).get("role") == "figure_label"):
            continue
        if b["type"] == "page_footnote" and _FIG_CAP_START_RE.match(_text(b)):
            continue
        return False
    if any(doc[p].rotation for p in range(first, last+1)):
        return False
    a, b = _key(_text(left))[-36:], _key(_text(right))[:36]
    if min(len(a), len(b)) != 36:
        return False
    end, start = list(_print_blocks(doc[first])), list(_print_blocks(doc[last]))
    lasts = [(box, size) for box, size, t in end if t.endswith(a)]
    firsts = [(box, size) for box, size, t in start if t.startswith(b)]
    if len(lasts) != 1 or len(firsts) != 1:
        return False
    (tail, size), (head, font) = lasts[0], firsts[0]
    if not (size == font and tail[0] >= 490 and tail[3] > 750 and head[2] <= 510
            and 300 <= tail[2]-tail[0] <= 500 and abs((head[2]-head[0])-(tail[2]-tail[0])) <= 15):
        return False
    headers = {t for r, s, t in end if r[3] < 95 and t.startswith("www")}

    def is_text(r, s, t):
        return s >= size and len(t) > 10 and not (r[3] < 95 and t in headers)

    if (any(r[1] >= tail[3]-3 and is_text(r, s, t) for r, s, t in end)
            or any(r[3] <= head[1]+3 and is_text(r, s, t) for r, s, t in start)):
        return False
    for p in range(first+1, last):
        rows = list(_print_blocks(doc[p]))
        if (not any(re.match(r"fig(?:ure)?\d+", t) and len(t) > 35 and s < size for r, s, t in rows)
                or any(is_text(*row) for row in rows)):
            return False
    return True


def _resume_across_plates(items, doc, audit):
    # 在图注被当作脚注、或前段超过通用长度限制时也可恢复。不要放宽一般拼接阈值。
    out = []
    prev = None
    for b in items:
        if b["type"] == "text" and _text(b) and _part(b).get("role") != "figure_label":
            if (prev is not None and len(out)-prev > 1
                    and _plate_continuation(doc, out[prev], b, out[prev+1:])):
                left = out[prev]
                parts = list(b["_source_parts"])
                parts[0] = dict(parts[0], joined=True, intervening_media=True)
                out[prev] = dict(left, text=_text(left) + " " + _text(b),
                                 _source_parts=left["_source_parts"] + parts)
                record(audit, "paragraph.plate", changed=True, page=b["page_idx"]+1,
                       pages=[left["page_idx"]+1, b["page_idx"]+1],
                       blocks=[_part(left)["block"], _part(b)["block"]])
                prev = None
                continue
            prev = len(out)
        out.append(b)
    return out


_WORD_END = re.compile(r"(?<![\w-])([a-z]{3,})[-‐\xad]$")
_WORD_START = re.compile(r"([a-z]{2,})\b")


def _line_ends(pg):
    """PDF 有些行按单词切成多个 span 或 line，同时检查完整印刷块的两端。"""
    import fitz
    flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
    for b in pg.get_text("dict", flags=flags)["blocks"]:
        lines = b.get("lines", [])
        for row in [*lines, b]:
            spans = row["spans"] if row is not b else [s for v in lines for s in v["spans"]]
            if not spans:
                continue
            key = "".join(s["text"] for s in spans).strip()
            box = tuple(round(v*1000 / (pg.rect.height if i%2 else pg.rect.width))
                        for i, v in enumerate(row["bbox"]))
            yield box, key, round(max(spans, key=lambda s: len(s["text"]))["size"], 1)


def _printed_break(doc, left, right, space, media):
    p, q = left["page_idx"], right["page_idx"]
    if not (0 <= p <= q < len(doc) and q-p <= 1):
        return False
    a, b = _Page(doc[p], space).box(left), _Page(doc[q], space).box(right)
    if not a or not b:
        return False
    x, y = _key(_text(left))[-15:], _key(_text(right))[:14]
    lasts = {(r[2:], s) for r, t, s in _line_ends(doc[p]) if t.endswith(("-", "‐", "\xad"))
             and _key(t).endswith(x) and abs(a[3]-r[3]) <= 12}
    firsts = {(r[:2], s) for r, t, s in _line_ends(doc[q]) if _key(t).startswith(y)
              and abs(b[1]-r[1]) <= 12 and abs(b[0]-r[0]) <= 20}
    if len(lasts) != 1 or len(firsts) != 1:
        return False
    ((end, bottom), size), ((start, top), font) = lasts.pop(), firsts.pop()
    if size != font:
        return False
    if p == q:
        same_column = abs(a[2]-b[2]) <= 28 and abs(a[2]-end) <= 25
        return same_column and (-6 <= top-bottom <= 12 or (
            media and top > bottom and abs(a[0]-b[0]) <= 15))
    return end >= 780 and start <= 210


def _restore_word_breaks(items, doc, space, audit):
    """同篇已有完整拼写、两端原页印刷位置相符且中间只有插图时，才消除排版断词。"""
    tokens = None
    edits = {}
    for i, left in enumerate(items):
        if (i in edits or left["type"] != "text" or left.get("text_level")
                or _part(left).get("role") or len(_text(left)) < 70
                or not (end := _WORD_END.search(_text(left)))):
            continue
        p = left.get("page_idx")
        if type(p) is not int or not 0 <= p < len(doc):
            continue
        for j in range(i+1, min(i+33, len(items))):
            right = items[j]
            q = right.get("page_idx")
            if type(q) is not int or q not in (p, p+1):
                break
            if right["type"] in ("header", "footer", "page_number", "aside_text", "chart", "image", "table"):
                continue
            if right["type"] == "page_footnote":
                record(audit, "paragraph.hyphen", page=p+1, reason="intervening_note",
                       blocks=[_part(left)["block"], _part(right)["block"]], prefix=end[1])
                break
            if right["type"] != "text" or right.get("text_level"):
                break
            s = _text(right)
            if not s or _part(right).get("role") == "figure_label" or _FIG_CAP_START_RE.match(s):
                continue
            head = _WORD_START.match(s)
            if not head:
                # 作者简介不能接在截断的单词中间。原段与肖像位置不动，交给复核。
                if (i+1 < j and items[j-1]["type"] == "image"
                        and re.match(r"[A-Z][a-z]+ [A-Z][a-z]+ (?:received|obtained|earned) ", s)):
                    parts = list(left["_source_parts"])
                    parts[-1] = dict(parts[-1], no_join_after=True)
                    edits[i] = [dict(left, _source_parts=parts)]
                    record(audit, "paragraph.hyphen", page=p+1, reason="biography",
                           blocks=[_part(left)["block"], _part(right)["block"]], prefix=end[1])
                break
            media = any(v["type"] in ("image", "chart", "table") for v in items[i+1:j])
            if (len(s) < 50 or any(t.count("$") % 2 for t in (s, _text(left)))
                    or not _printed_break(doc, left, right, space, media)):
                break
            if tokens is None:
                tokens = Counter(w.casefold() for row in items if row["type"] == "text"
                                 for w in re.findall(r"(?<![\w-])[A-Za-z]+(?:[-‐][A-Za-z]+)?(?![\w-])",
                                                     _text(row).replace("‐", "-")))
            joined, compound = end[1]+head[1], end[1]+"-"+head[1]
            info = dict(page=p+1, pages=[p+1, q+1], blocks=[_part(left)["block"], _part(right)["block"]],
                        prefix=end[1], suffix=head[1])
            if bool(tokens[joined]) == bool(tokens[compound]):
                record(audit, "paragraph.hyphen", reason="spelling_uncertain", **info)
                break
            word = joined if tokens[joined] else compound
            text = _text(left)[:-1] + ("" if word == joined else _text(left)[-1]) + s
            parts = list(right["_source_parts"])
            parts[0] = dict(parts[0], joined=True, intervening_media=media, word_break=word)
            edits[i] = [dict(left, text=text, _source_parts=left["_source_parts"]+parts)]
            edits[j] = []
            record(audit, "paragraph.hyphen", changed=True, word=word, occurrences=tokens[word], **info)
            break
    return [row for i, item in enumerate(items) for row in edits.get(i, [item])]


def restore_source_order(items, source_pdf: Path, space, audit):
    """只读原件，在去掉空框、页眉和标题之前检查。各页独立，失败时沿用原输入。"""
    if space not in ("mineru", "paddleocr"):
        return items
    import fitz

    by_page = defaultdict(list)
    for i, item in enumerate(items):
        if isinstance(item.get("page_idx"), int):
            by_page[item["page_idx"]].append(i)
    counts = Counter(m[1] for b in items if (m := _marker(b)))
    edits, extra, stats = {}, defaultdict(list), Counter()
    with fitz.open(source_pdf) as doc:
        for p, indices in by_page.items():
            if not 0 <= p < len(doc):
                continue
            empty = [i for i in indices if items[i]["type"] == "text" and not _text(items[i])]
            refs = [i for i in indices if items[i]["type"] == "ref_text"]
            page = _Page(doc[p], space)
            try:
                _page_furniture(items, page, indices, edits, audit)
                _bibliography_boundary(items, page, indices, edits, audit)
                _reorder_references(items, page, refs, counts, edits, audit)
                for i in empty:
                    _trace_empty(items, page, i, edits, extra, audit, stats)
            except (ValueError, RuntimeError, TypeError, IndexError) as exc:
                logger.warning("第 %d 页原页读序核对未完成: %s", p+1, exc)
                record(audit, "page.order_unavailable", page=p+1)
        for i, parts in extra.items():
            if i not in edits:
                edits[i] = [dict(items[i], _source_parts=[_part(items[i]), *parts])]
        ordered = [result for i, b in enumerate(items) for result in edits.get(i, [b])]
        if any(_part(b).get("role") == "figure_label" for b in ordered):
            ordered = _resume_across_plates(ordered, doc, audit)
        ordered = _restore_word_breaks(ordered, doc, space, audit)
    if audit is not None:
        audit["reading_order"] = dict(stats)
    return ordered
