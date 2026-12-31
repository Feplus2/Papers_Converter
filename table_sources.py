"""PDF 原表核对图和表内公式检查。原表只作为证据，不能替代可检索的 HTML 表体。"""
import logging
import math
import re
import shutil
import unicodedata
from collections import Counter
from html import unescape
from pathlib import Path
from typing import NamedTuple

import config
from conversion_audit import record
from figure_merger import _to_fitz_rect
from native_columns import check_right_edge, symbol_conflicts

logger = logging.getLogger(__name__)
_TABLE = re.compile(r"<table\b[^>]*>.*?</table>", re.S | re.I)
_CELL = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.S | re.I)
_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S | re.I)
_MATH = re.compile(r"\$\$([\s\S]+?)\$\$|\$([^$\n]+?)\$")
_SCRIPT = r"(?:\{[^{}]+\}|\\[a-zA-Z]+|[a-zA-Z0-9])"
_DOUBLE = re.compile(r"(?<!\\)([_^])\s*" + _SCRIPT + r"(?:\s*[_^]\s*" + _SCRIPT + r")?\s*\1")
_LABEL = re.compile(r"^\s*(?:Table|Tab\.?|表)\s*[:.]?\s*([a-z]?\d{1,5}(?:\.\d+)*|[IVXLCDM]{1,9})(?!\w)", re.I)
_CONT = re.compile(r"\b(?:continued|cont['’]?d|cont)\b|续表|接上表|续上表", re.I)


def safe_math(html: str) -> str:
    """只修特定的非法排版，拒绝对其余双上下标或数值猜测。"""
    def fix(m):
        if m[1] is not None:
            return m[0]
        tex = m[2]
        # 阅读器在 HTML 解码前先排表内公式。只转换比较符，不能整体解码 HTML。
        tex = re.sub(r"&(lt|gt);\s*", lambda op: "\\" + op[1] + " ", tex)
        # 材料名开头的 & 是字面字符。不能替换矩阵的分隔符。
        if re.match(r"^&[A-Z][a-z]?(?:[_0-9@]|[A-Z])", tex) and tex.count("&") == 1:
            tex = "\\" + tex
        # Ni_{0.23}^{\square}_{0.08}Mn 的方框是带自己占位率的空位，不属于 Ni 的上标。
        tex = re.sub(r"([A-Z][a-z]?_\{0\.\d+\})\^\{\\square\}(_\{0\.\d+\})(?=[A-Z])",
                     r"\1\\square\2", tex)
        return "$" + tex + "$"
    return _MATH.sub(fix, html)


def check_table_math(markdown: str) -> list[str]:
    """快速告警。真实 KaTeX 渲染另做回归，异常不应触发整篇重复付费解析。"""
    errors = []
    for num, table in enumerate(_TABLE.finditer(markdown), 1):
        for i, cell in enumerate(_CELL.finditer(table[0]), 1):
            for m in _MATH.finditer(cell[1]):
                tex = m[1] or m[2] or ""
                simple = re.sub(r"\\[{}]", "", tex)
                reason = None
                if simple.count("{") != simple.count("}"):
                    reason = "花括号不平衡"
                elif _DOUBLE.search(tex):
                    reason = "重复上下标"
                elif (r"\begin{" not in tex and re.search(r"(?<!\\)&(?![#\w]+;)", tex)):
                    reason = "未转义的 &"
                if reason:
                    errors.append(f"表内公式异常: 第 {num} 张表第 {i} 个单元格，{reason}")
                    break
    return errors


def _key(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _digits(s):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s)).translate(
        str.maketrans("−–—", "---"))


class _Line(NamedTuple):
    x: float
    y: float
    h: float
    text: str
    key: str


def _numeric_lines(lines, rect):
    found = []
    for r, text in lines:
        if r.height <= 0 or (rect & r).get_area() < .85 * r.get_area():
            continue
        key = _digits(text)
        if key and (key[0].isdigit() or key == "-"):
            found.append(_Line(r.x0, r.y0, r.height, text, key))
    return sorted(found, key=lambda line: (line.y, line.x))


def _partitions(target, lines):
    """只认同列、相邻、完整物理行。有多解时连候选也不给。"""
    def branch(s, i, depth):
        a = lines[i]
        if not s.startswith(a.key):
            return
        if s == a.key:
            yield [a]
            return
        if depth >= 6:
            return
        for j in range(i + 1, len(lines)):
            b = lines[j]
            if b.y - a.y > a.h * 1.90:
                break
            if (b.y - a.y < a.h * .70 or abs(b.x - a.x) > 1.12 * max(a.h, b.h)
                    or not .75 <= b.h / a.h <= 1.35):
                continue
            for tail in branch(s[len(a.key):], j, depth + 1):
                yield [a, *tail]
    for i in range(len(lines)):
        yield from branch(target, i, 1)


def _numeric_review(body, pages, num, audit):
    """提示缺分隔符的数字串。只记录原页行，禁止据此直接切分数据。"""
    count = 0
    for rn, row in enumerate(_ROW.finditer(body), 1):
        found = []
        for col, cell in enumerate(_CELL.finditer(row[1]), 1):
            s = re.sub(r"^\s*\$[^$]*\$\s*", "", unescape(cell[1])).strip()
            if not s or not s[0].isdigit() or len(s) > 120 or "." not in s or re.search(r"[<>$]", s):
                continue
            target = _digits(s)
            if len(target) < 6:
                continue
            solutions = ((p, sol) for p, lines in pages for sol in _partitions(target, lines))
            hit = next(solutions, None)
            if not hit or next(solutions, None) is not None:
                continue
            p, sol = hit
            if len(sol) < 2:
                continue
            # 已有空白、逗号、范围短横线等正常分隔时不报疑点。
            original = unicodedata.normalize("NFKC", s)
            offsets = [i for i, char in enumerate(original) if not char.isspace()]
            boundary = 0
            for a, b in zip(sol, sol[1:]):
                boundary += len(a.key)
                if (offsets[boundary] == offsets[boundary - 1] + 1 and b.key[0].isdigit()
                        and re.search(r"[\w)%]", a.key[-1]) and not a.key.endswith("or")):
                    found.append((p, col, sol))
                    break
        for p, col, sol in found:
            peers = [c for q, c, lines in found if q == p and c != col and len(lines) == len(sol)
                     and abs(sol[0].x - lines[0].x) > 10
                     and all(abs(a.y - b.y) <= 1.2 for a, b in zip(sol, lines))]
            record(audit, "table.numeric_lines", table=num, page=p, row=rn, column=col,
                   lines=[l.text for l in sol], aligned_columns=peers)
            count += 1
    return count


def _heading(lines, box):
    """沿表内文字的方向合并同一行，兼容 'Table' / '1' / '(continued)' 分在三个 span。"""
    nearby = sorted(((r, text) for r, text in lines
                     if box.y0 - 105 <= r.y0 <= box.y0 + 12
                     and box.x0 - min(70, .3*box.width) <= r.x0 < box.x1
                     and r.x1 > box.x0 - 5),
                    key=lambda t: (t[0].y0, t[0].x0))
    groups = []
    for r, text in nearby:
        if not groups or r.y0 - groups[-1][0].y0 > 2.4:
            groups.append((r, []))
        groups[-1][1].append((r.x0, text))
    last = box.y0
    found, label, cont = None, None, False
    for rect, items in reversed(groups):
        if last - rect.y1 > 17:
            break
        text = " ".join(t for _, t in sorted(items))
        m = _LABEL.match(text)
        if m:
            if label and label != m[1].upper():
                break
            # 连续的中英双语同号表题都保留。
            found, label, cont = rect.y0, m[1].upper(), cont or bool(_CONT.search(text))
        elif found is not None:
            break
        elif re.fullmatch(r"(?:acronyms|abbreviations|nomenclature)", text.strip(), re.I):
            return rect.y0, None, False
        last = min(last, rect.y0)
    return found, label, cont


def _expand(rect, lines, heading):
    """用同栏物理行保护长题注和紧随表格的脚注。不跨大空隙或下一个表题。"""
    import fitz

    clip = fitz.Rect(rect)
    clip.y0 = min(rect.y0, heading) - 3 if heading is not None else rect.y0 - 4
    clip.x0 -= 5
    clip.x1 += 5
    # 居中的小表常有更宽的题注。仅在已定位的表题高度内取并集。
    if heading is not None:
        margin = min(70, rect.width*.3)
        for r, _ in lines:
            if (heading-2 <= r.y0 <= rect.y0 and r.x0 >= rect.x0-margin
                    and r.x1 <= rect.x1+margin and r.x1 > rect.x0-5 and r.x0 < rect.x1):
                clip.x0 = min(clip.x0, r.x0-3)
                clip.x1 = max(clip.x1, r.x1+3)
    else:
        for r, _ in lines:
            if r.x0 < rect.x0-12 or r.x1 > rect.x1+14:
                continue
            if r.y0 < clip.y0 < r.y1 and r.height < 16:
                if r.y1 <= rect.y0+2:
                    clip.y0 = max(clip.y0, r.y1+.3)
                else:
                    clip.y0 = min(clip.y0, r.y0-2)
    bottom = rect.y1
    for r, text in sorted(lines, key=lambda t: t[0].y0):
        if r.x0 < rect.x0 - 12 or r.x0 > rect.x1 or r.y1 < rect.y0:
            continue
        if r.y0 > bottom + 8 or r.y0 > rect.y1 + 90:
            break
        if r.y0 >= rect.y1 - 1 and _LABEL.match(text):
            break
        if r.y0 >= rect.y1 and (r.height > 14 or re.search(r"©|https?://|Downloaded on", text)):
            break
        if r.y0 <= bottom + 8 and r.x1 <= rect.x1 + 14:
            bottom = max(bottom, r.y1)
            clip.x0 = min(clip.x0, r.x0 - 2)
            clip.x1 = max(clip.x1, r.x1 + 2)
    clip.y1 = bottom + 4
    return clip


def _layout(page, box, space, table_key):
    """返回 PDF 点坐标下的裁框、转正角度和局部证据。无法信任坐标时退回原页。"""
    import fitz

    if not box or page.rotation or space not in ("mineru", "paddleocr"):
        return None
    if min(box) < 0 or (space == "mineru" and max(box) > 1000):
        return None
    if space == "paddleocr" and (box[2] > page.rect.width * 2 + 2 or box[3] > page.rect.height * 2 + 2):
        return None
    rect = _to_fitz_rect(box, page.rect, space, padding=0)
    if min(rect.width, rect.height) < 8:
        return None
    raw = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)
    lines, counts = [], Counter()
    for block in raw["blocks"]:
        for line in block.get("lines", []):
            r = fitz.Rect(line["bbox"])
            text = "".join(s["text"] for s in line["spans"]).strip()
            if not text:
                continue
            x, y = line["dir"]
            angle = round(-math.degrees(math.atan2(y, x)) / 90) * 90
            lines.append((r, text, angle))
            if (r & rect).get_area() > 0.55 * r.get_area():
                counts[angle] += len(text)
    if not counts:
        return None
    rotation, number = counts.most_common(1)[0]
    if number < sum(counts.values()) * .82:
        return None
    matrix = fitz.Matrix(1, 1).prerotate(rotation)
    upright = rect * matrix
    aligned = [(r * matrix, t) for r, t, d in lines if d == rotation]
    heading, label, cont = _heading(aligned, upright)
    probes = {_key(t) for r, t in aligned if (r & upright).get_area() > .5 * r.get_area()}
    probes = {t for t in probes if len(t) >= 4 or (t.isdigit() and len(t) >= 3)}
    matches = sum(t in table_key for t in probes)
    clip = (_expand(upright, aligned, heading) * ~matrix) & page.rect
    # 横版表靠近竖版页眉时，只有找到页码和横表实际边线才收回多余的页边。
    if abs(rotation) == 90 and clip.y0 < 35 and any(
            d == 0 and r.y1 < 40 and re.fullmatch(r"\d+\s+of\s+\d+", t, re.I)
            for r, t, d in lines):
        edges = [v["rect"].y0 for v in page.get_drawings()
                 if v["rect"].height > clip.height*.45 and v["rect"].y0 < 72]
        if edges and min(edges) > 45:
            top = min(edges)-5
            if (not any(r.y0 < top and r.x1 > clip.x0 and r.x0 < clip.x1 and d == rotation
                        for r, _, d in lines)
                    and not any(im["bbox"][1] < top < im["bbox"][3] for im in page.get_image_info())):
                clip.y0 = top
    return clip, rotation, label, cont, matches, len(probes), _numeric_lines(aligned, upright), rect


def _paint(page, rect, angle, dpi):
    import fitz

    # 控制异常大纸张的内存。直接从 PDF 渲染，保留文字、矢量线和原嵌图。
    scale = min(dpi / 72, math.sqrt(12_000_000 / max(1, rect.get_area())),
                6000 / max(1, rect.width, rect.height))
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale).prerotate(angle),
                          clip=rect, alpha=False, annots=False)
    pix.set_dpi(max(1, round(scale * 72)), max(1, round(scale * 72)))
    return pix


def _panel_context(page, block, part, previous, clip):
    """同一印刷表的两块 HTML 保持独立，只共用整表图。不能按表格相邻关系推断表号。"""
    if (not previous or len(block.table_parts) != 1 or part.get("label")
            or len(previous[1]) != 1 or not part.get("block")):
        return None
    import fitz
    upper, (first,) = previous
    if (first.get("mode") != "crop" or first["rotation"] or not first.get("label")
            or first["page"] != part["page"] or first.get("block") != part["block"]-1
            or first.get("context_tables")):
        return None
    a, b = fitz.Rect(first["body"]), fitz.Rect(part["body"])
    if (not -4 <= b.y0 - a.y1 <= 8 or abs(a.x0-b.x0) > 4 or abs(a.x1-b.x1) > 4):
        return None

    def headings(html):
        return {(i, j, key) for i, row in enumerate(_ROW.findall(html)[:2])
                for j, cell in enumerate(_CELL.findall(row))
                if len(key := _key(unescape(re.sub(r"<[^>]*>", "", cell)))) >= 4
                and key.isalpha()}

    if len(headings(upper.content) & headings(block.content)) < 3:
        return None
    joint = fitz.Rect(first["clip"]) | clip
    # 下半表的“题注”有时实际是表下注。核对完整原文和位置，防止吞入独立题注。
    note = (block.caption or "").strip()
    if note:
        if not re.match(r"^\$\^\{?[a-z]\}?\$", note) or len(_key(note)) < 15:
            return None
        found = [fitz.Rect(*r[:4]) for r in page.get_text("blocks")
                 if b.y1-1 <= r[1] <= b.y1+16 and b.x0-5 <= r[0] and r[2] <= b.x1+5
                 and _key(r[4]) == _key(note)]
        if len(found) != 1:
            return None
        joint |= found[0] + (-2, -2, 2, 3)
    return first, joint & page.rect


def _render_table(doc, block, num, space, images, audit, pages, reserved, previous=None):
    parts = []
    numeric = []
    key = _key(unescape(re.sub(r"<[^>]*>", "", block.content)))
    caption = _LABEL.match(block.caption or "")
    real_label = caption[1].upper() if caption else None
    current = None
    for origin in block.table_parts:
        part = dict(origin)
        p = part.get("page")
        candidate = part["relation"] == "candidate"
        if not p or not 1 <= p <= len(doc):
            record(audit, "table.invalid_page", table=num, **part)
            continue
        page = doc[p - 1]
        try:
            layout = _layout(page, part.get("bbox"), space, key)
        except (ValueError, RuntimeError, OverflowError, TypeError) as exc:
            logger.warning("第 %d 页表格边界核对失败: %s", p, exc)
            layout = None
        if layout:
            clip, turn, label, cont, matches, probes, lines, rect = layout
            if label:
                part["label"] = label
            part.update(matches=matches, probes=probes)
        else:
            label, cont, matches, probes = None, False, 0, 0
        if candidate:
            # 没有表体的框也可能属于下一张表。页序、同号续表和内容缺一不可。
            if not (parts and p == parts[-1]["page"] + 1 and real_label
                    and label == real_label and cont and matches >= 2 and matches >= .45 * probes):
                record(audit, "table.unconfirmed_continuation", table=num, **part)
                continue
            part["relation"] = "premerged"
            if current:
                current.pop("rows", None)
        else:
            current = part
            if not real_label:
                real_label = label
        if not layout or (not candidate and (matches < 2 or matches < .25 * probes
                                              or (real_label and label and real_label != label))):
            record(audit, "table.page_fallback", table=num, page=p, block=part.get("block"))
            clip, turn, mode = page.rect, 0, "page"
            if (config.TABLE_SOURCES and space == "paddleocr" and part.get("bbox")
                    and not page.get_text("words")):
                part["no_text_layer"] = True
                record(audit, "table.no_text_layer", table=num, page=p)
        else:
            mode = "crop"
            part["body"] = [round(x, 3) for x in rect]
            numeric.append((p, lines))
            if (not turn and not candidate and config.TABLE_SOURCES and len(block.table_parts) == 1
                    and matches >= 5 and matches >= .7 * probes):
                verified = check_right_edge(block.content, page, rect)
                if verified:
                    replacement, evidence = verified
                    part["right_edge"] = "verified" if replacement else "review"
                    record(audit, "table.right_edge_restored" if replacement else "table.column_alignment",
                           changed=bool(replacement), page=p, table=num, **evidence)
                    if replacement:
                        block.content = replacement
                conflicts = symbol_conflicts(block.content, page.get_text("words", clip=rect))
                if conflicts:
                    part["symbol_review"] = conflicts
                    record(audit, "table.symbol_review", table=num, page=p, conflicts=conflicts)
        if not config.TABLE_SOURCES:
            part.update(mode=mode, rotation=turn)
        elif mode == "page" and p in pages:
            part.update(pages[p])
        else:
            try:
                pair = (_panel_context(page, block, part, previous, clip)
                        if mode == "crop" and not turn else None)
                if pair:
                    clip = pair[1]
                pix = _paint(page, clip, turn, 210 if mode == "crop" else 144)
            except (ValueError, RuntimeError, OverflowError) as exc:
                logger.warning("第 %d 页表格预览不可用: %s", p, exc)
                record(audit, "table.render_failed", table=num, page=p, block=part.get("block"))
                continue
            if pair:
                name = Path(pair[0]["image"]).name
            else:
                name = f"table-source-{num:02d}-p{p:03d}-{len(parts)+1:02d}.png"
                while ("images/" + name).casefold() in reserved:
                    name = "pdf-" + name
            (images / name).write_bytes(pix.tobytes("png"))
            frame = dict(mode=mode, rotation=turn, clip=[round(x, 3) for x in clip],
                         width=pix.width, height=pix.height, dpi=pix.xres, image="images/" + name)
            if pair:
                frame["context_tables"] = [num-1, num]
                pair[0].update(frame)
                record(audit, "table.shared_preview", changed=True, page=p, tables=[num-1, num],
                       blocks=[pair[0]["block"], part["block"]])
            part.update(frame)
            if mode == "page":
                pages[p] = frame
        parts.append(part)
    if numeric:
        block.numeric_review = _numeric_review(block.content, numeric, num, audit)
    return parts


def write_table_sources(blocks, source_pdf: Path | None, images: Path, space, audit, *,
                        xml_images=None, native_links=None):
    """原页预览独立降级，不更改表体、题注、原图路径或 PDF 缓存。"""
    tables = [b for b in blocks if b.kind == "table"]
    if not tables:
        return
    for num, block in enumerate(tables, 1):
        block.proof = []
        block.numeric_review = 0
        clean = safe_math(block.content)
        if clean != block.content:
            block.content = clean
            record(audit, "table.math_syntax", changed=True, table=num)
    if not config.TABLE_SOURCES and not (native_links and native_links.table_probes):
        return
    if xml_images is not None:
        for num, block in enumerate(tables, 1):
            name = getattr(block, "xml_table_image", None)
            if (name and re.fullmatch(r"inline-\d+(?:_\d+)?\.(?:png|jpe?g|gif|webp)", name, re.I)
                    and (xml_images / name).is_file()):
                shutil.copyfile(xml_images / name, images / name)
                block.proof = [{"mode": "xml", "image": "images/" + name}]
            if audit is not None:
                audit["tables"].append({"table": num, "parts": block.proof})
        return
    if not source_pdf or not source_pdf.is_file():
        if audit is not None and audit["source"]["format"] != "xml":
            record(audit, "table.no_source", count=len(tables))
            audit["tables"].extend({"table": num, "parts": [], "origins": b.table_parts}
                                   for num, b in enumerate(tables, 1))
        return
    import fitz

    try:
        doc = fitz.open(source_pdf)
    except Exception as exc:
        logger.warning("无法打开表格原页，保留表体: %s", exc)
        record(audit, "table.unreadable_source", count=len(tables))
        return
    with doc:
        from paper_output import HTML_IMAGE_RE
        reserved = {m[2].casefold() for b in blocks for m in HTML_IMAGE_RE.finditer(b.content or "")}
        pages = {}
        sources = []
        for num, block in enumerate(tables, 1):
            parts = []
            try:
                previous = (tables[num-2], sources[-1]) if sources else None
                parts = _render_table(doc, block, num, space, images, audit, pages, reserved, previous)
            except (ValueError, RuntimeError, OverflowError, TypeError) as exc:
                logger.warning("第 %d 张表未完成原页预览: %s", num, exc)
                record(audit, "table.render_failed", table=num)
            if config.TABLE_SOURCES:
                block.proof = parts
            sources.append(parts)
            if audit is not None:
                audit["tables"].append({"table": num, "parts": parts})
        if native_links and native_links.table_probes:
            from table_citations import bind_table_citations
            bind_table_citations(tables, sources, native_links)


def proof_html(parts, review=0) -> str:
    if not parts:
        return ""
    if parts[0]["mode"] == "xml":
        return ('<details><summary>核对原表 · 出版方配图</summary>'
                f'<img src="{parts[0]["image"]}" alt="出版方原表"/></details>')
    pages = [p["page"] for p in parts]
    label = "原表" if all(p["mode"] == "crop" for p in parts) else "原页"
    if len(pages) > 1 and pages == list(range(pages[0], pages[-1]+1)):
        nums = f"{pages[0]}–{pages[-1]}"
    else:
        nums = "、".join(map(str, pages))
    imgs = "".join(f'<img src="{p["image"]}" alt="PDF 第 {p["page"]} 页{label}"/>' for p in parts)
    hint = " · 数值分行待核" if review else ""
    if parts[0].get("right_edge") == "verified":
        hint += " · 已按原表补齐末列"
    elif parts[0].get("right_edge") == "review":
        hint += " · 列可能错位，请核对原表"
    if any(p.get("no_text_layer") for p in parts):
        hint += " · 无文字层，请按原图核对数值和列名"
    if parts[0].get("symbol_review"):
        mark = parts[0]["symbol_review"][0]
        hint += f' · 含表头第 {mark["row"]} 行，PDF 文字层 {mark["pdf"]} 与识别结果 {mark["ocr"]} 不同，请核对'
    return f"<details><summary>核对{label} · PDF 第 {nums} 页{hint}</summary>{imgs}</details>"
