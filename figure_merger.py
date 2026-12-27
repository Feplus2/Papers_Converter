"""同图碎块并集重裁（figure_merger）

背景：MinerU 布局检测把一张 Figure 拆成多个块（子图 a/b/c 各一块），合并阈值
硬编码、官方无开关（MinerU issues #4335/#4008 等）。

归组规则（2026-08-13 改为**就近成组**，用户拍板）：
同页连续图片块，中间只夹小文字块（≤20 字符的面板字母/碎片，如 "A"、"(a)"）
即归为一组；大文字块（图注/正文段落）隔开才断开。不再依赖图编号词干——
编号本身可能错（zhao2020 实证：游离 "Fig. 1." 图注未绑回，两个 Figure 1
面板被吞进 Figure 2 组）。

组内取 bbox 并集 → 从源 PDF 整幅光栅化重裁。重裁 = 把并集区域内的原始内容
（位图+矢量+文字）重新光栅化，无损无接缝，不是把已裁碎的小图拼接。
合并失败一律保持原产物，不阻断管线。
"""

import logging
import re
import unicodedata
from pathlib import Path

logger = logging.getLogger(__name__)

# fig3.jpg / fig3a.jpg / fig12-4b.png 同词干归组（章节式编号已转连字符）
_FIG_STEM_RE = re.compile(r"^(fig\d[\d-]*?)([a-z])?\.(?:jpe?g|png)$", re.I)

_RENDER_DPI = 200
_PADDING_PT = 5.0
# 版式守卫：并集纵向跨度超过页高 75% 大概率是把上下两张独立图误并，放弃合并
_MAX_Y_SPAN_RATIO = 0.75
# 并集面积超过页面 90% 同理
_MAX_AREA_RATIO = 0.90
# 小文字块豁免阈值：面板字母/碎片（"A"、"(a)"、"A C B C"）不打断图组
_MAX_INTERRUPT_CHARS = 20
# 真图注标记（组内存活块优先选带真图注的；编号后必须跟 . 或 : 才算——
# 面板标签 'Figure 2 (a)' 是 _assign_figure_numbers 生成的占位，误当图注
# 会让每个带标块各自成组、永远合并不了）
_REAL_CAPTION_RE = re.compile(
    r"^\s*(?:(?:Figure|Fig\.?)\s*\d+(?:\.\d+)*\s*[.:]|(?:Scheme|Chart)\s+\d+"
    r"|(?:Extended Data|Supplementary)\s+Fig|Fig(?:ure|\.)?\s+S\d+)", re.I)


def _to_fitz_rect(bbox, page_rect, coord_space, padding=_PADDING_PT):
    """bbox → 页面 pt 矩形。坐标空间：
    - "mineru"：0-1000 归一化
    - "paddleocr"：API 页渲染像素，实测 2 px/pt（144 DPI；block_bbox/2 即 pt）
    其他空间未核实，由调用方拦截。"""
    import fitz  # 延迟导入：纯后处理路径才需要

    x0, y0, x1, y1 = bbox
    if coord_space == "mineru":
        sx = page_rect.width / 1000.0
        sy = page_rect.height / 1000.0
    elif coord_space == "paddleocr":
        sx = sy = 0.5
    else:
        raise ValueError(f"未支持的坐标空间: {coord_space}")
    rect = fitz.Rect(x0 * sx - padding, y0 * sy - padding, x1 * sx + padding, y1 * sy + padding)
    return rect & page_rect  # 交集防越界


_SUPPORTED_SPACES = ("mineru", "paddleocr")

_FIG_LABEL = re.compile(r"^\s*Fig(?:ure)?\.?\s*(\d{1,4})[.:|]?\s+(.+)$", re.I | re.S)


def _caption_key(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


class _PageCaptions:
    """在 PDF 页坐标中比对文字层与 OCR。只在几何位置和文本证据均充分时修复。"""

    def __init__(self, page, coord_space):
        import fitz

        self.page = page
        self.space = coord_space
        self.labels = []
        for x0, y0, x1, y1, text, *_ in page.get_text("blocks"):
            m = _FIG_LABEL.match(text)
            if m:
                self.labels.append((m[1], m[2].strip(), fitz.Rect(x0, y0, x1, y1)))

    def rect(self, row):
        return _to_fitz_rect(row["bbox"], self.page.rect, self.space, padding=0)

    def navigation_icons(self, rows, indices):
        """首页按钮不应占用 Figure 编号。须命中导航链接或与成对的操作文字同排。"""
        p = self.page.number
        if p not in (0, 1):
            return set()
        width, height = self.page.rect.width, self.page.rect.height
        actions = [(self.rect(r), (r.get("text") or "").strip().lower()) for r in rows
                   if r.get("page_idx", 0) == p and r.get("type") == "text" and r.get("bbox")
                   and re.match(r"^(?:cite this\s*:|read online\b)", r.get("text") or "", re.I)]
        links = [link["from"] for link in self.page.get_links() if link.get("from")
                 and re.search(r"^https?://crossmark\.crossref\.org/|[?&]type=check_update(?:&|$)"
                               r"|^https?://[^/]+/toc/", link.get("uri") or "", re.I)]
        icons = set()
        for i in indices:
            row = rows[i]
            kind = row["type"]
            if row.get(kind + "_caption") or row.get(kind + "_footnote"):
                continue
            box = self.rect(row)
            if box.is_empty or box.width > width * .2 or box.height > height * .1:
                continue
            # 不能凭尺寸过滤：电镜拼图、标尺、图例和图形摘要也有这么小的块。
            if any((box & rect).get_area() >= .5 * box.get_area() for rect in links):
                icons.add(i)
                continue
            same_row = [(r, text) for r, text in actions if box.y0 <= (r.y0+r.y1)/2 <= box.y1]
            if (any(t.startswith("cite this") for _, t in same_row)
                    and any(t.startswith("read online") for _, t in same_row)
                    and any(box.x0 <= r.x0 <= box.x1 + width * .02 for r, _ in same_row)):
                icons.add(i)
        return icons

    def below(self, row, caption):
        """只认紧靠图下、文字起首一致且唯一的图号。"""
        box = self.rect(row)
        key = _caption_key(caption)
        hits = [n for n, text, r in self.labels
                if len(key) >= 18 and key[:18] == _caption_key(text)[:18]
                and -2 <= r.y0 - box.y1 <= self.page.rect.height * 0.05
                and max(r.x0, box.x0) < min(r.x1, box.x1)]
        return hits[0] if len(hits) == 1 else None

    def crop(self, rect, caption):
        """重裁图直接交给渲染器，避免原始缓存内留下临时文件。"""
        png = self.page.get_pixmap(clip=rect, dpi=_RENDER_DPI).tobytes("png")
        return dict(type="image", page_idx=self.page.number, img_path="native.png",
                    image_caption=[caption], _pdf_png=png)

    def inside(self, row, missing):
        """图注被裁进大图。侧边注只还原文字，只有上下两条图注均明确才拆图。"""
        import fitz

        box = self.rect(row)
        if box.width < self.page.rect.width * 0.55 or box.height < self.page.rect.height * 0.15:
            return None
        hits = [(n, text, rect) for n, text, rect in self.labels if n in missing and rect in box]
        if len(hits) != 1:
            return None
        n, text, rect = hits[0]
        if not text.endswith((".", "。")) or len(text) < 18 or re.search(r"[\x00-\x08\x0b-\x1f]", text):
            return None
        label = f"Figure {n}: " + " ".join(text.lstrip("| ").split())
        captions = row.get("image_caption") or []
        if not captions:
            # 右栏内嵌图注：有明确竖线分隔符且不与单独的 OCR 图注重复。
            if (text.startswith("|") and rect.x0 > box.x0 + box.width / 2
                    and rect.y0 < box.y0 + box.height / 4):
                return [{**row, "image_caption": [label]}]
            return None
        other = _FIG_LABEL.match(captions[0])
        if (not other or int(other[1]) != int(n) + 1 or self.below(row, other[2]) != other[1]
                or abs(rect.x0 - box.x0) > 0.05 * box.width or rect.height > 0.12 * box.height
                or min(rect.y0 - box.y0, box.y1 - rect.y1) < 0.18 * box.height):
            return None
        upper = fitz.Rect(box.x0, box.y0, box.x1, rect.y0 - 1)
        lower = fitz.Rect(box.x0, rect.y1, box.x1, box.y1)
        return [self.crop(upper, label), self.crop(lower, captions[0])]

    def reaction_diagram(self, formula, marker, caption):
        """反应示意图被当成公式。要求原页紧接编号图注，且两条反应的编号均有佐证。"""
        if (formula.get("type") != "equation" or marker.get("type") != "text"
                or not formula.get("bbox") or not marker.get("bbox")
                or r"\xrightarrow" not in formula.get("text", "")
                or self.below(formula, caption[2]) != caption[1]):
            return None
        tag = re.search(r"\\tag\{(\d+)\}", formula["text"])
        num = (marker.get("text") or "").strip()
        if (not tag or not re.fullmatch(r"\(\d+\)", num)
                or num not in caption[2] or f"({tag[1]})" not in caption[2]):
            return None
        box, mark = self.rect(formula), self.rect(marker)
        if not (box.y0 <= mark.y0 < mark.y1 <= box.y1 and abs(mark.x0 - box.x1) < 15):
            return None
        return self.crop((box | mark) + (-3, -3, 3, 3), caption[0])


def align_captions(rows: list, pdf_path, coord_space: str) -> list:
    """修复图号脱落、图注错挂和多图误裁。未命中时原样保留，不写回原缓存。"""
    if coord_space not in _SUPPORTED_SPACES:
        return rows
    cited, known = set(), set()
    for row in rows:
        if row.get("type") == "text":
            text = row.get("text") or ""
            cited.update(re.findall(r"\bFig(?:ure)?\.?\s*(\d{1,4})\b", text, re.I))
            if m := _FIG_LABEL.match(text):
                known.add(m[1])
        for field in ("image_caption", "chart_caption"):
            lines = row.get(field) or []
            for line in ([lines] if isinstance(lines, str) else lines):
                if m := _FIG_LABEL.match(line):
                    known.add(m[1])
    missing = cited - known
    by_page = {}
    for i, row in enumerate(rows):
        if row.get("type") not in ("image", "chart") or not row.get("bbox"):
            continue
        lines = row.get(row["type"] + "_caption") or []
        if not isinstance(lines, list):
            continue
        if ((not lines and row.get("page_idx", 0) in (0, 1))
                or (len(lines) == 1 and len(lines[0]) >= 30 and not _FIG_LABEL.match(lines[0]))
                or (len(lines) == 2 and all(_FIG_LABEL.match(s) for s in lines))
                or (missing and row["type"] == "image" and len(lines) <= 1
                    and not row.get("image_footnote"))):
            by_page.setdefault(row.get("page_idx", 0), []).append(i)
    if not by_page:
        return rows

    import fitz
    replacements = {}
    with fitz.open(pdf_path) as doc:
        for p, indices in by_page.items():
            if not 0 <= p < len(doc) or doc[p].rotation:
                continue
            page = _PageCaptions(doc[p], coord_space)
            icons = page.navigation_icons(rows, indices)
            if icons:
                logger.info(f"  跳过出版导航图标（第 {p+1} 页，{len(icons)} 个）")
                for i in icons:
                    replacements[i] = []
            if not page.labels:
                continue

            for i in indices:
                row = rows[i]
                field = row["type"] + "_caption"
                lines = row.get(field) or []
                if len(lines) <= 1:
                    if lines and not _FIG_LABEL.match(lines[0]):
                        if number := page.below(row, lines[0]):
                            replacements[i] = [{**row, field: [f"Figure {number}: {lines[0]}"]}]
                            logger.info(f"  PDF 文字层恢复图号: Figure {number}（第 {p+1} 页）")
                    elif missing and row["type"] == "image" and not row.get("image_footnote"):
                        if recovered := page.inside(row, missing):
                            replacements[i] = recovered
                            logger.info(f"  恢复裁入图片的图注（第 {p+1} 页）")
                    continue

                # 连续两张图的图注都挂在后一张。只有两条都能独立对齐才拆分。
                a, b = (_FIG_LABEL.match(s) for s in lines)
                if not i or int(b[1]) != int(a[1]) + 1 or page.below(row, b[2]) != b[1]:
                    continue
                prev = rows[i-1]
                if prev.get("page_idx", 0) != p or i-1 in replacements:
                    continue
                if prev.get("type") in ("image", "chart") and prev.get("bbox"):
                    prev_field = prev["type"] + "_caption"
                    panels = prev.get(prev_field) or []
                    if (not isinstance(panels, list) or any(len(s) > 8 for s in panels)
                            or page.below(prev, a[2]) != a[1]):
                        continue
                    replacements[i-1] = [{**prev, prev_field: [lines[0], *panels]}]
                elif i >= 2 and rows[i-2].get("page_idx", 0) == p:
                    diagram = page.reaction_diagram(rows[i-2], prev, a)
                    if not diagram:
                        continue
                    replacements[i-2], replacements[i-1] = [diagram], []
                else:
                    continue
                replacements[i] = [{**row, field: [lines[1]]}]
                logger.info(f"  PDF 文字层拆分图注: Figure {a[1]}、{b[1]}（第 {p+1} 页）")
    return [item for i, row in enumerate(rows) for item in replacements.get(i, [row])]


def recover_chart_legends(blocks, pdf_path, coord_space):
    r"""图上方的彩色图例被 OCR 识别成非法数组时，保留原页的符号和线型。

    限无编号、带点标记且单元格内误用 \hline 的数组，还须有同页紧邻图像的
    几何证据。图片存内存并仅写入最终输出，不污染原始缓存。
    """
    if coord_space not in _SUPPORTED_SPACES:
        return
    for eq, chart in zip(blocks, blocks[1:]):
        if (eq.kind != "equation" or chart.kind != "image" or not eq.bbox or not chart.bbox
                or eq.src_page is None or eq.src_page != chart.src_page):
            continue
        if (r"\begin{array}" not in eq.content or r"\tag" in eq.content
                or not re.search(r"&\s*\\hline\b", eq.content)
                or not re.search(r"\\(?:bullet|blacktriangle\w*)\b", eq.content)):
            continue
        x0, y0, x1, y1 = eq.bbox
        a, top, b, _ = chart.bbox
        if not (0 < y1 - y0 < (x1 - x0) / 3 and abs(top - y1) < (y1 - y0) / 2
                and max(x0, a) < min(x1, b)):
            continue
        import fitz
        with fitz.open(pdf_path) as doc:
            page = doc[eq.src_page]
            clip = _to_fitz_rect(eq.bbox, page.rect, coord_space, padding=1.5)
            if not clip.is_empty and clip.height < page.rect.height * 0.2:
                eq.legend_png = page.get_pixmap(clip=clip, dpi=_RENDER_DPI).tobytes("png")
                logger.info(f"  原页图例恢复: 第 {eq.src_page + 1} 页")


def _proximity_runs(blocks) -> list[list]:
    """就近成组：同页连续图片块为一组；中间只夹小文字块（≤20 字符的面板
    字母/碎片）不打断；大文字块（图注/正文段落）隔开则断开。"""
    runs: list[list] = []
    cur: list = []
    cur_page = None
    for b in blocks:
        if b.kind == "image" and getattr(b, "bbox", None):
            if cur and b.page_idx != cur_page:
                if len(cur) >= 2:
                    runs.append(cur)
                cur = []
            # 真图注块是组界：当前组若已有真图注成员，说明它是**新图**的主块
            # ——先收尾（不含它）再开新组（madler2001 实证：Fig.7/Fig.8 两图
            # 同页相邻都被扫进一组，Figure 8 整图丢失）
            is_cap = bool(_REAL_CAPTION_RE.match((b.caption or b.content or "").strip()))
            has_cap = any(_REAL_CAPTION_RE.match((m.caption or m.content or "").strip())
                          for m in cur)
            if is_cap and has_cap:
                if len(cur) >= 2:
                    runs.append(cur)
                cur = []
            cur.append(b)
            cur_page = b.page_idx
            if is_cap and not has_cap and len(cur) >= 2:
                # caption-last：真图注块收尾当前组
                runs.append(cur)
                cur = []
                cur_page = None
            continue
        if b.kind == "page_anchor":
            continue  # 页锚透明（页变化会在下一个 image 块触发断组）
        text_len = len((getattr(b, "content", "") or "").strip())
        if text_len <= _MAX_INTERRUPT_CHARS:
            continue  # 小文字块豁免（面板字母/碎片）
        if len(cur) >= 2:
            runs.append(cur)
        cur = []
        cur_page = None
    if len(cur) >= 2:
        runs.append(cur)
    return runs


def merge_split_figures(blocks, pdf_path, images_dir, dpi=_RENDER_DPI, coord_space="mineru") -> int:
    """原地修改 blocks：可合并组的存活块换整幅重裁、其余块移除。返回合并组数。

    blocks: process_content 输出（已 _assign_figure_numbers，块带 bbox/img_new_name）
    pdf_path: 源 PDF（重裁的画布）
    images_dir: 独立调用时的图片输出目录。None 时把重裁图直接交给渲染器，不写缓存。
    coord_space: bbox 坐标空间（"mineru" 0-1000 归一化 / "paddleocr" 144DPI 像素；
        其他 provider 未核实，整体跳过合并）
    """
    import fitz

    if coord_space not in _SUPPORTED_SPACES:
        logger.info(f"  坐标空间 {coord_space} 未支持，图组并集重裁跳过")
        return 0

    # 就近成组（不依赖图编号——编号可能错，位置不会）
    runs = _proximity_runs(blocks)
    # 同图碎片的跨 run 归并：同页同图编号的多个 run 是同一 Figure 被文字块
    # 打断的碎片（wang2024 实测：fig33 被拆成两个 run，归并后只剩半张 fig33e；
    # fig40a 碎图泄漏）。不同编号永不归并（blanco/madler 的相邻独立图防线不动）
    if len(runs) > 1:
        by_stem: dict[tuple, list] = {}
        for run in runs:
            pages = {b.page_idx for b in run}
            stems = set()
            for b in run:
                sm = _FIG_STEM_RE.match(b.img_new_name or "")
                if sm:
                    stems.add(sm.group(1))
            if len(pages) == 1 and len(stems) == 1:
                by_stem.setdefault((next(iter(pages)), next(iter(stems))), []).append(run)
        merged_runs = []
        used = set()
        for run in runs:
            pages = {b.page_idx for b in run}
            stems = {_FIG_STEM_RE.match(b.img_new_name or "").group(1)
                     for b in run if _FIG_STEM_RE.match(b.img_new_name or "")}
            key = (next(iter(pages)), next(iter(stems))) if len(pages) == 1 and len(stems) == 1 else None
            if key and len(by_stem.get(key, [])) > 1:
                if key in used:
                    continue  # 已归并进前一同 stem run
                combined = [b for r in by_stem[key] for b in r]
                used.add(key)
                merged_runs.append(combined)
                logger.info(f"  同图碎片归并: {key[1]}（{len(by_stem[key])} 段，共 {len(combined)} 块）")
            else:
                merged_runs.append(run)
        runs = merged_runs
    if not runs:
        return 0

    doc = fitz.open(str(pdf_path))
    merged = 0
    drop_ids = set()
    used_names: set[str] = set()
    try:
        for members in runs:
            pages = {b.page_idx for b in members}
            if len(pages) != 1:
                logger.info(f"  图组跨页 {sorted(pages)}，保持原样")
                continue
            # 编号守卫：成员带 ≥2 个不同真实图编号（Figure 5/Figure 6）说明是
            # 同页相邻的独立图而非一图碎片，任何坐标空间下都不得并
            # （blanco 实测：坐标空间错配时纵向跨度守卫失效，此守卫兜底）
            nums = set()
            for b in members:
                m = re.match(r"^\s*Figure\s+(\d+(?:\.\d+)*)",
                             (b.content or "").strip())
                if m:
                    nums.add(m.group(1))
            if len(nums) > 1:
                logger.info(f"  图组含多个图编号 {sorted(nums)}，独立图不并，保持原样")
                continue
            page = doc[members[0].page_idx]

            union = None
            for b in members:
                r = _to_fitz_rect(b.bbox, page.rect, coord_space)
                union = r if union is None else (union | r)
            if union is None or union.is_empty:
                continue
            # 版式守卫：纵向跨度/面积异常→疑似误并两张独立图，保持原样
            if union.height > page.rect.height * _MAX_Y_SPAN_RATIO:
                logger.info(f"  图组并集纵向跨页 {union.height / page.rect.height:.0%}，疑似误并，保持原样")
                continue
            if union.get_area() > page.rect.get_area() * _MAX_AREA_RATIO:
                logger.info(f"  图组并集面积占页 {union.get_area() / page.rect.get_area():.0%}，疑似误并，保持原样")
                continue

            # 存活块：优先带真图注的成员（图注随图走），否则首块
            survivor = next(
                (b for b in members
                 if _REAL_CAPTION_RE.match((b.caption or b.content or "").strip())),
                members[0])
            stem_m = _FIG_STEM_RE.match(survivor.img_new_name or "")
            stem = stem_m.group(1) if stem_m else "fig"
            out_name = f"{stem}_merged.jpg"
            n = 1
            while out_name in used_names:
                n += 1
                out_name = f"{stem}_merged{n}.jpg"
            used_names.add(out_name)
            pix = page.get_pixmap(clip=union, dpi=dpi)
            if images_dir is None:
                # 不能把 JPEG 数据写进 .png。保留 Markdown 原本引用的文件名。
                if Path(survivor.img_new_name).suffix.lower() == ".png":
                    survivor.merged_image = pix.tobytes("png")
                else:
                    survivor.merged_image = pix.tobytes("jpeg", jpg_quality=90)
            else:
                pix.save(str(Path(images_dir) / out_name), output="jpeg", jpg_quality=90)
                survivor.img_src = out_name
            for sb in members:
                if sb is not survivor:
                    # 小图块可能单独携带说明、数据来源或授权文字。像素合成后
                    # 仅移除碎图，保留独立信息，避免正文检索和翻译时静默丢失。
                    detail = sb.panel_detail
                    if detail and detail not in survivor.content:
                        separator = ": " if re.fullmatch(
                            r"Figure [\d.X]+(?: \(\w+\))?", survivor.content) else " "
                        survivor.content += separator + detail
                    drop_ids.add(id(sb))
            merged += 1
            logger.info(f"  图组 {stem}: {len(members)} 块 → 整幅重裁 {out_name}")
    finally:
        doc.close()

    if drop_ids:
        blocks[:] = [b for b in blocks if id(b) not in drop_ids]
    return merged
