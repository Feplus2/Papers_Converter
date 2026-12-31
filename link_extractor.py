"""P1：保留 PDF 原生链接（link annotations）——提取、目标映射与注入。

施工依据：SageRead 仓库 docs/paper-link-rebuild-plan.md 的 P1 部分。
OCR 引擎（MinerU/PaddleOCR）只产文本流，PDF 的 link annotations 全部丢失；
本模块用 PyMuPDF 把它们捡回来注入 paper.md 的块内容（ProcessedBlock.content）。

三层结构：
1. 提取：page.get_links() 拿 LINK_GOTO / LINK_NAMED / LINK_URI；
   源区域文字用 rawdict 字符 bbox 精确截取（字符中心点落入链接矩形），
   禁止用块文本模糊匹配当链接源文字；LINK_NAMED 优先用链接自带 page/to，
   否则经 doc.resolve_names() 解析，解析失败即放弃该条（不猜）。
2. 目标映射：(page, y) → 该页覆盖目标行的最终块：
   图/表块 → #fig-N / #tab-N（N 取图注/表注编号）；参考文献条目 → #ref-N
   （N 从条目首部 [N]/N. 解析）；其余 → 最近 heading 的 #sec-*。
   每条链接都做编号一致性校验（源文字编号 == 目标块编号），位置映射失配时
   回退到"同号唯一块"（named dest 的名字本身即目标声明，非编造）；
   编号对不上且无唯一同号块 → 放弃该链接保留纯文本（宁缺毋滥）。
3. 注入：rawdict 字符区间经 NFKC/小写/空白折叠骨架上的 difflib 对齐，
   映射为块文本的字符级偏移（同一块多个 [12] 各自对准各自的链接注释）；
   区间守卫：块内子串骨架须与链接源文字一致；数学段（$...$/$$...$$）内不注入。

输出契约（与 SageRead 阅读器侧对接，一字不可改）：
  锚点：参考文献条目首 <a id="ref-N"></a>；图/表块 <a id="fig-N"></a> /
  <a id="tab-N"></a>；节目标 <a id="sec-..."></a>（heading 文本 slug 化）；
  链接：[[12]](#ref-12)、[Fig. 3](#fig-3)、[text](https://...)。
锚点 id 由 block_anchor_id() 统一计算，renderer 与注入器共用，保证一致。
"""

import difflib
import logging
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import lru_cache

logger = logging.getLogger(__name__)

# URI 链接白名单：可见文字本身是 URL/DOI/邮箱（页眉页脚杂链不注入）；
# 兜底：落在参考文献条目块内的 URI 链接（期刊名/卷期页样式的 DOI 超链）直接放行
_URI_TEXT_RE = re.compile(
    r"(?:https?://|www\.|doi\.org/|10\.\d{4,9}/\S|arxiv:"
    r"|[\w-]+(?:\.[\w-]+)+/\S{3,})", re.I)  # 无 scheme 的 domain/path 形式
# 引文源文字：[12] / [12,13] / [12-14]；裸数字仅在 named dest 声明 cite.* 时可信
_CITE_TEXT_RE = re.compile(r"^\[?\s*(\d{1,4})\s*(?:[,\u2013\u2014;-]\s*\d{1,4}\s*)*\]?$")
_NUM_TEXT_RE = re.compile(r"(\d+(?:\.\d+)*)")
_FIG_TEXT_RE = re.compile(r"^(?:Figs?\.?|Figures?)\s*(\d+(?:\.\d+)*)[a-z]?\s*[.,\)]?$", re.I)
_TAB_TEXT_RE = re.compile(r"^Tables?\s*(\d+(?:\.\d+)*)\s*[.,\)]?$", re.I)
_SEC_TEXT_RE = re.compile(
    r"^(?:(?:Sections?|Sec\.?|§)\s*)?([IVXLC]+|\d+(?:\.\d+)*)\s*[.,\)]?$", re.I)

# 块内容里的编号解析（锚点 id 用）
_REF_NUM_RE = re.compile(
    r"^\s*(?:\[(\d{1,4})\]\.?|\((\d{1,4})\)(?=\s)|"
    r"(\d{1,4})[.)](?=\s)|(\d{1,4})(?=\s+[^\W\d_]))")


def ref_entry_num(content: str) -> str | None:
    """条目首部编号（[N] / [N]. / (N) / N. / N) / 裸 N）与 references.json 同源。"""
    m = _REF_NUM_RE.match(content or "")
    if not m:
        return None
    return str(int(m[m.lastindex]))
_FIG_NUM_RE = re.compile(r"^\s*Figure\s+(\d+(?:\.\d+)*)", re.I)
_TAB_NUM_RE = re.compile(r"^\s*Table\s+(\d+(?:\.\d+)*)", re.I)
_HEAD_NUM_RE = re.compile(r"^\s*([IVXLC]+|\d+(?:\.\d+)*)[.\):]?\s")
# 公式 \tag 编号（与 content_processor._EQUATION_TAG_RE 同形态，捕获编号内容）
_EQ_TAG_RE = re.compile(r"\\tag\*?\s*\{([^{}]*)\}")
# 公式引用源文字：(5) / (A2) / Eq. (5) / Eqs. (12)——hyperref 的 equation.N
# dest 名是内部计数器而非印刷编号（实测 equation.4 的可见文字是 (5)），
# 编号必须取自源文字，dest 名只用来定性类型
_EQ_NUM_TEXT_RE = re.compile(
    r"^(?:(?:Eqs?\.?|Equations?)\s*)?\(\s*([A-Za-z]?\d[\w]*)\s*\)$", re.I)
_EQ_NUM_BARE_RE = re.compile(r"^\(\s*([A-Za-z]?\d[\w]*)\s*\)$")
# named equation.* 的源文字放宽到裸数字（hyperref 链接矩形只覆盖 "(5)" 里的数字，
# 括号在矩形外）；dest 已声明类型，语义充分
_EQ_NUM_DEST_RE = re.compile(r"^\(?\s*([A-Za-z]?\d[\w]*)\s*\)?$")

# 数学段（行内 $...$ 与展示 $$...$$）：内部一律不注入
_MATH_SPAN_RE = re.compile(r"\$\$.+?\$\$|\$[^$\n]+?\$", re.S)

# 链接源文字长度上限（跨行 URL 也不过几十字符；超长多为脏矩形，放弃）
_MAX_LINK_TEXT = 100

# URI 链接的显示文字裁掉首尾括号类字符（链接矩形常把包围 URL 的括号一并覆盖）。
# 注意不裁方括号："[astro-ph.CO]" 这类分类标记的括号是正文一部分，
# 裁掉会破坏相邻区间合并后的括号平衡
_URI_TRIM_HEAD = "({<'\"\u2018\u201c"
_URI_TRIM_TAIL = ")}.,;:'\">\u2019\u201d"

# 骨架化的显式字符折叠（NFKC 不覆盖的弯引号/连接号）
_CHAR_FOLD = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-", "\u2212": "-",
})


def _slug(text: str) -> str:
    """heading 文本 slug 化（sec-* 锚点用）：NFKC + 小写，非字母数字折叠为 -"""
    t = unicodedata.normalize("NFKC", text).casefold()
    t = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "-", t).strip("-")
    return t[:80].strip("-")


def block_anchor_id(block) -> str | None:
    """计算块对应的锚点 id（renderer 发射与注入器目标映射共用，保证一字不差）。

    heading → sec-<slug>；reference → ref-N（首部 [N]/N. 解析；解析不到 → None，
    作者年份制另以核实过的 bib-pdf-* 锚点定位，不冒充带号卡片）；
    image/table_image/table → fig-N / tab-N（N 取图注/表注编号，无编号 → None）。
    """
    aid = getattr(block, "xml_anchor", None)
    if aid and re.fullmatch(r"(?:fig|tab|ref|sec|eq|fn)-(?:xml-)?\d+(?:\.\d+)*", aid):
        return aid
    if block.kind == "heading":
        s = _slug(block.content or "")
        return f"sec-{s}" if s else None
    if block.kind == "reference":
        aid = getattr(block, "bibliography_anchor", None)
        if aid and re.fullmatch(r"bib-pdf-[0-9a-f]{20}", aid):
            return aid
        n = ref_entry_num(block.content or "")
        return f"ref-{n}" if n else None
    if block.kind in ("image", "table_image"):
        m = _FIG_NUM_RE.match((block.content or "").strip())
        if m:
            return f"fig-{m.group(1)}"
        m = _TAB_NUM_RE.match(((block.content or "") + " " + (block.caption or "")).strip())
        if m:
            return f"tab-{m.group(1)}"
        return None
    if block.kind == "table":
        m = _TAB_NUM_RE.match((block.caption or "").strip())
        if m:
            return f"tab-{m.group(1)}"
    if block.kind == "equation":
        # 公式编号从内容 \tag{N} 解析（N 可为 50 或 A2 附录形态）；同块多 \tag
        # 按 _dedup_equation_tags 既有规则取准（内容最长者，并列取最末）；
        # 无 \tag 的公式不生成锚点
        tags = _EQ_TAG_RE.findall(block.content or "")
        if tags:
            keep = max(range(len(tags)), key=lambda i: (len(tags[i]), i))
            return f"eq-{tags[keep]}"
        return None
    return None


# ============================================================
# 骨架化：NFKC + casefold + 空白折叠，保留 骨架下标 ↔ 原文下标 双向映射。
# 大小写/合字/弯引号差异被抹平，使引擎文本与 PDF rawdict 字符流可对齐。
# ============================================================

@lru_cache(maxsize=4096)
def _fold_char(ch: str) -> str:
    return unicodedata.normalize("NFKC", ch.translate(_CHAR_FOLD)).casefold()


def _skeletonize(text: str) -> tuple[str, list[int]]:
    """返回 (骨架串, 骨架下标→原文下标 映射)。"""
    sk: list[str] = []
    s2o: list[int] = []
    prev_ws = True  # 前导空白直接丢弃；词间空白折叠为单个空格
    pending = False
    pend_from = 0  # 待补空格的原文下标（空白字符自身，非其后首个非空白字符——
    # 误记为后者会让 r2s 把该字符映射到空格拉槽，区间起点偏一，cosmic 实测）
    for i, ch in enumerate(text):
        # NFKC 不抹平弯引号/连接号，显式归一（引擎与 PDF 字符流常因此错位）
        for c in _fold_char(ch):
            if c.isspace():
                if not pending:
                    pend_from = i
                pending = True
                continue
            if pending and not prev_ws:
                sk.append(" ")
                s2o.append(pend_from)
            sk.append(c)
            s2o.append(i)
            prev_ws = False
            pending = False
    return "".join(sk), s2o


class _Page:
    """单页 rawdict 字符流：raw 原文、字符 bbox、骨架、双向映射、行区间。"""

    __slots__ = ("raw", "char_rects", "centers", "skel", "s2r", "r2s", "lines")

    def __init__(self, fitz_page):
        import fitz

        raw_parts: list[str] = []
        self.char_rects: list = []  # 按 raw 下标取 bbox；插入的换行占一个 None
        self.centers: list[tuple[float, float, int]] = []
        raw_lines: list[tuple[int, int, object]] = []  # raw 下标区间 + 行矩形
        pos = 0
        flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES
        for b in fitz_page.get_text("rawdict", flags=flags)["blocks"]:
            for ln in b.get("lines", []):
                chars = [c for s in ln["spans"] for c in s["chars"]]
                if not chars:
                    continue
                line_start = pos
                for c in chars:
                    raw_parts.append(c["c"])
                    x0, y0, x1, y1 = c["bbox"]
                    self.char_rects.append(c["bbox"])
                    self.centers.append(((y0 + y1) / 2, (x0 + x1) / 2, pos))
                    pos += 1
                raw_lines.append((line_start, pos, fitz.Rect(ln["bbox"])))
                raw_parts.append("\n")
                self.char_rects.append(None)
                pos += 1
            raw_parts.append("\n")
            self.char_rects.append(None)
            pos += 1
        self.raw = "".join(raw_parts)
        self.centers.sort()
        self.skel, self.s2r = _skeletonize(self.raw)
        # raw 下标 → 骨架下标（被骨架化折叠/丢弃的字符 → None）
        self.r2s: list[int | None] = [None] * len(self.raw)
        for si, ri in enumerate(self.s2r):
            if self.r2s[ri] is None:
                self.r2s[ri] = si
        # 行区间换算到骨架坐标（目标定位用）
        self.lines: list[tuple[int, int, object]] = []
        for r0, r1, rect in raw_lines:
            s0 = _raw_to_skel(self, r0, forward=True)
            s1 = _raw_to_skel(self, r1 - 1, forward=False)
            if s0 is None or s1 is None or s1 <= s0:
                continue
            self.lines.append((s0, s1 + 1, rect))

def _raw_to_skel(page: _Page, raw_idx: int, forward: bool) -> int | None:
    """raw 下标 → 骨架下标；被折叠字符就近取（forward=True 向后找）。"""
    n = len(page.raw)
    if forward:
        for i in range(raw_idx, n):
            if page.r2s[i] is not None:
                return page.r2s[i]
    else:
        for i in range(min(raw_idx, n - 1), -1, -1):
            if page.r2s[i] is not None:
                return page.r2s[i]
    return None


# 出版商书签式 named dest：尾部词干+编号（Elsevier bib0001/FIG23/TBL1/eqn0001、
# RSC bm_CR1/bm_Fig1/bm_Equ1 等；aff/fn/cor/MOESM 等非正文目标不匹配此式，仍放弃）
_PUB_DEST_RE = re.compile(
    r"(bib|bibr|refs?|fig|tbl|tab|eqn|equ?|cr)s?0*(\d+)$", re.I)
_PUB_DEST_CAT = {
    "bib": "ref", "bibr": "ref", "ref": "ref", "refs": "ref", "cr": "ref",
    "fig": "fig", "tbl": "tab", "tab": "tab",
    "eqn": "eq", "eq": "eq", "equ": "eq",
}


# 脚注类 named dest：hyperref footnote.N/Hfootnote.N、equation.N-footnote.M、
# frontmatter.N、出版社 fn1（Elsevier MAC…FN1 等）。aff/cor 机构/通讯作者
# 标记语义太宽（字母标记难以无歧义校验），不匹配此式、维持放弃
_FN_DEST_RE = re.compile(r"(?:h?footnote|frontmatter|fn)\.?\d+$", re.I)
# 符号脚注标记归一（∗/*/ast、dagger 等各写归一到单字符键）
_FN_SYM_MAP = {
    "*": "*", "∗": "*", "†": "†", "‡": "‡", "§": "§", "¶": "¶",
}


def _footnote_symbol_of(block) -> str | None:
    """footnote 块内容的首标记符号（归一键）；无符号标记 → None。"""
    t = (block.content or "").lstrip()
    m = re.match(r"^(?:\\?([\*†‡§¶])|\$\^\{?\\?(?:dagger|ddagger|ast|star)\b)",
                 t)
    if not m:
        return None
    if m.group(1):
        return _FN_SYM_MAP.get(m.group(1))
    tok = m.group(0)
    if "dagger" in tok:
        return "‡" if "ddagger" in tok else "†"
    return "*"  # ast/star


def _brackets_balanced(text: str) -> bool:
    """方括号是否平衡（Markdown 链接显示文字的要求；深度不为负且归零）。"""
    depth = 0
    for ch in text:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


# 完整引文簇形态：[2, 3] / [4–8] / [15, 19–22]（分隔符逗号/连字符/短横线）
_CLUSTER_FULL_RE = re.compile(
    r"^\[\d+(?:\s*[,\u2013\u2014-]\s*\d+)*\]$")
# 簇部分矩形的源文字形态：数字 + 至多一个括号/逗号/短横线前后缀（"[2," / "3]" /
# "[4–" / "–8]" / "19–"），纯数字（上标引文伪影）也可作候选——拼接校验会拦住
_CLUSTER_PART_RE = re.compile(
    r"^[\[\],\u2013\u2014-]?\s*\d{1,4}\s*[\[\],\u2013\u2014-]?$")
# 簇合并的 x 向间隙上限（实测 hyperref 拆分间隙 3–7pt；下限允许约一字符宽
# 的矩形重叠——"[4–"+"–8]" 的短横线字符常被相邻两矩形共享）与行心 y 差上限
_CLUSTER_X_GAP_PT = 10.0
_CLUSTER_X_OVERLAP_PT = 6.0
_CLUSTER_Y_TOL_PT = 2.5


# span_for_rect：链接矩形 → raw 字符区间 [c0, c1)（字符中心点落入矩形）
def _span_for_rect(page: _Page, rect) -> tuple[int, int] | None:
    # 按中心点 y 二分，再检查 x，四边均闭。返回原文序而非坐标序（双栏/跨行）。
    lo = bisect_left(page.centers, (rect.y0,))
    hi = bisect_right(page.centers, (rect.y1, float("inf")))
    hit = [pos for _, x, pos in page.centers[lo:hi] if rect.x0 <= x <= rect.x1]
    return (min(hit), max(hit) + 1) if hit else None


@dataclass
class _Link:
    page: int               # 源页（0 基）
    c0: int                 # 源矩形覆盖的 raw 字符区间 [c0, c1)
    c1: int
    text: str               # rawdict 字符级源文字
    uri: str = ""
    dest_page: int = -1     # 内部目标页（GOTO/NAMED 解析后）
    dest_x: float = 0.0
    dest_y: float = 0.0
    dest_name: str = ""     # nameddest（cite.* / figure.N / section* / ...）
    cluster: int = -1       # 引文簇组号（≥0 时为簇部分矩形，须整组同块注入）
    fn_target: int = -1     # 脚注链接的目标 footnote 块下标（label 延迟落块用）
    printed_number: str = ""  # 出版商书签按 5 递增时，经同组及实际目标页验证的印刷号


@dataclass
class LinkResult:
    anchors: set = field(default_factory=set)  # 被链接指向的锚点 id（renderer 据此发射）
    injected: int = 0
    dropped: int = 0
    stats: dict = field(default_factory=dict)  # 类别 -> [注入数, 放弃数]
    verification: dict = field(default_factory=dict)
    table_probes: list = field(default_factory=list)


def _link_rect(page: _Page, lk: _Link):
    """链接源区间的字符 bbox 并集（x0, y0, x1, y1；仅用于簇邻近判定）。"""
    rects = [r for r in page.char_rects[lk.c0:lk.c1] if r is not None]
    if not rects:
        return None
    return (min(r[0] for r in rects), min(r[1] for r in rects),
            max(r[2] for r in rects), max(r[3] for r in rects))


def _merge_citation_clusters(links: list, pages: list) -> list:
    """引文簇/区间部分矩形合并（hyperref 把 [2, 3] 拆成 "[2,"→ref2 + "3]"→ref3、
    [4–8] 拆成 "[4–"→ref4 + "–8]"→ref8；部分 token 过不了单条源文字校验）。

    判定（保守，任一步不符维持原样）：同页、行心 y 差 ≤2.5pt、x 间隙 ≤10pt 的
    cite.* 部分矩形连成 run（≥2 条），run 覆盖的完整原文恰构成合法引文形态
    [\\d+(,\\s*\\d+)*] 或 [\\d+–\\d+]（含混合 [15, 19–22]），且每个部分恰好
    含一段数字。通过则把各部分的字符区间收缩到其数字段并打簇组号；
    注入时要求整组解析成功且落同一块，否则整组放弃。
    """
    by_page: dict[int, list[_Link]] = {}
    for lk in links:
        if not lk.dest_name.startswith("cite."):
            continue
        if _CLUSTER_FULL_RE.match(lk.text.strip()):
            continue  # 完整引文本就可注入，不是部分矩形
        if not _CLUSTER_PART_RE.match(lk.text.strip()):
            continue
        by_page.setdefault(lk.page, []).append(lk)

    gid = 0
    for pno, cands in by_page.items():
        page = pages[pno]
        if page is None:
            continue
        geo = []
        for lk in cands:
            r = _link_rect(page, lk)
            if r is not None:
                geo.append((r, lk))
        # 按行心 y、x0 排序后连成 run：y 差超阈值或 x 间隙超限即断开
        geo.sort(key=lambda t: ((t[0][1] + t[0][3]) / 2, t[0][0]))
        runs: list[list[tuple]] = []
        for r, lk in geo:
            if runs:
                pr, _pl = runs[-1][-1]
                y_gap = abs((r[1] + r[3]) / 2 - (pr[1] + pr[3]) / 2)
                x_gap = r[0] - pr[2]
                if y_gap <= _CLUSTER_Y_TOL_PT and \
                        -_CLUSTER_X_OVERLAP_PT <= x_gap <= _CLUSTER_X_GAP_PT:
                    runs[-1].append((r, lk))
                    continue
            runs.append([(r, lk)])
        for run in runs:
            if len(run) < 2:
                continue
            parts = [lk for _r, lk in run]
            full = page.raw[parts[0].c0:parts[-1].c1].strip()
            if not _CLUSTER_FULL_RE.match(full):
                continue
            # 每个部分恰含一段数字；收缩区间到数字段
            shrunk = []
            for lk in parts:
                digits = [i for i in range(lk.c0, lk.c1)
                          if i < len(page.raw) and page.raw[i].isdigit()]
                if not digits:
                    shrunk = None
                    break
                d0, d1 = digits[0], digits[-1] + 1
                seg = page.raw[d0:d1]
                if not seg.isdigit():
                    shrunk = None  # 数字被逗号/横线断开 → 一个部分含两段数字，放弃
                    break
                shrunk.append((lk, d0, d1, seg))
            if shrunk is None:
                continue
            for lk, d0, d1, seg in shrunk:
                lk.c0, lk.c1 = d0, d1
                lk.text = seg
                lk.cluster = gid
            gid += 1
    return links


def _parse_dest_string(dest: str, page_height: float) -> tuple[float, float] | None:
    """解析 named dest 的目标串（'/FitR 0 446 596 437'、'/XYZ 32 748 0' 等），
    返回 fitz 坐标系（左上原点）下的目标点；不支持的形式 → None。

    PDF dest 串是左下原点用户空间坐标，y 需按页高翻转。
    """
    try:
        parts = dest.split()
        kind = parts[0]
        vals = [float(v) for v in parts[1:] if re.match(r"^-?[\d.]+$", v)]
        if kind == "/XYZ" and len(vals) >= 2:
            return vals[0], page_height - vals[1]
        if kind == "/FitH" and vals:
            return 0.0, page_height - vals[0]
        if kind == "/FitR" and len(vals) >= 4:
            return (vals[0] + vals[2]) / 2, page_height - (vals[1] + vals[3]) / 2
    except (ValueError, IndexError):
        pass
    return None  # /Fit /FitB /FitBH 等无确定目标点，交由同号唯一兜底


def _split_math_core(core: str, label: str) -> str | None:
    """证据驱动剥离的核心判定：数学段芯 core 以"编号 + 尾部闭括号/空白"收尾时
    拆出编号，返回剥离后的段芯；否则 None。

    判定（全满足才拆，绝不凭猜）：段芯去掉尾部 }/空白后以 label 数字收尾；
    剥离后余部非空、以数字或 } 结尾、花括号仍平衡（如 'f^{-4/32}' →
    'f^{-4/3}'；'$x^2$' 的芯 'x^2' 剥掉 2 余 'x^' 以 ^ 结尾 → 不拆）。
    """
    m = re.search(r"[\}\s]*$", core)
    body, tail = core[:m.start()], core[m.start():]
    if not body.endswith(label):
        return None
    rest_body = body[:-len(label)]
    if not rest_body or rest_body[-1] not in "0123456789}":
        return None
    rest = rest_body + tail
    bare = rest.replace("\\{", "").replace("\\}", "")
    if bare.count("{") != bare.count("}"):
        return None
    return rest


def _find_swallowed_marker(lk: "_Link", label: str, blocks: list,
                           aligner: "_Aligner"):
    """证据驱动剥离的落点找回（forecast eq12：上标脚注标记被引擎吞进数学段
    尾部，f^{-4/3}² → 块内 $f^{-4/32}$，标记在等值段外无法对齐）。

    双证据：①块的对齐文本（等值段）终点紧邻链接标记（页骨架坐标差 ≤3）；
    ②该终点落在某数学段内，且段芯以编号 label 收尾、剥掉后余部非空、
    以数字或 } 结尾、花括号仍平衡。返回 (块下标, 段起, 段止, 剥离后余部)，
    任一条件不满足 → None（绝不凭猜拆数学）。
    """
    page = aligner.pages[lk.page]
    if page is None:
        return None
    s0 = _raw_to_skel(page, lk.c0, forward=True)
    if s0 is None:
        return None
    for idx in aligner.by_page.get(lk.page, ()):
        b = blocks[idx]
        if b.kind not in _INJECTABLE_KINDS:
            continue
        bm = aligner.block_map(idx)
        if bm is None or lk.page not in bm.offsets:
            continue
        f0 = bm.offsets[lk.page] + s0
        for a, b_, sz in bm.segs:
            end_f = a + sz          # 等值段页侧终点（不含）
            if not (0 <= f0 - end_f <= 3):
                continue
            end_b = b_ + sz - 1     # 等值段块侧末字符
            if not (0 <= end_b < len(bm.b2o)):
                continue
            bo = bm.b2o[end_b]
            for m in _MATH_SPAN_RE.finditer(b.content or ""):
                if not (m.start() <= bo < m.end()):
                    continue
                rest = _split_math_core(m.group(0)[1:-1], label)
                if rest is not None:
                    return idx, m.start(), m.end(), rest
    return None


def _find_standalone_sup_marker(lk: "_Link", label: str, blocks: list,
                                math_spans: dict):
    """跨边界锚点找回（friction 篇实测）：PDF 链接矩形覆盖的上标脚注标记被引擎
    归一进数学段，锚区间在等值段内不可映射（严格/宽松两档与 math_hit 均落空）。
    覆盖两种形态：
      A. 独立上标段 $^{2}$（前缀/后缀证据：锚点文字的字母前缀须逐字贴在段前，
         句读后缀须逐字贴在段后——防误认作者单位上标）；
      B. 指数尾吞 $\\beta^{7}$（段芯以 ^{label} 收尾；剥掉后余部非空且括号平衡，
         replacement 为 "$余部$[^N]$"——真指数不带脚注链接注释，dest 已验证即铁证）。
    两形态合并计数，页内唯一才采纳；零命中/多义 → None（维持放弃，不凭猜拆数学）。
    返回 (块下标, 段起, 段止, 替换文本)。
    """
    am = re.match(r"^([^\d]*?)(\d+)([^\d]*?)$", lk.text.strip())
    if am is None or am.group(2) != label:
        return None
    pre_sk = _skeletonize(am.group(1))[0]
    suf_sk = _skeletonize(am.group(3))[0]
    standalone = re.compile(r"\$\^\{?" + re.escape(label) + r"\}?\$")
    tail = re.compile(r"^(.+?)\^\{" + re.escape(label) + r"\}(\s*)$")
    hits = []
    for idx, b in enumerate(blocks):
        if b.kind not in _INJECTABLE_KINDS:
            continue
        if lk.page not in _source_pages(b):
            continue
        content = b.content or ""
        spans = math_spans.get(idx)
        if spans is None:
            spans = [(m.start(), m.end()) for m in _MATH_SPAN_RE.finditer(content)]
            math_spans[idx] = spans
        for s, e in spans:
            seg = content[s:e]
            if standalone.fullmatch(seg) is not None:
                # 形态 A：独立上标段，锚点前/后缀证据必须逐字贴合
                if pre_sk and not _skeletonize(content[:s])[0].endswith(pre_sk):
                    continue
                if suf_sk and not _skeletonize(content[e:])[0].startswith(suf_sk):
                    continue
                hits.append((idx, s, e, f"[^{label}]"))
                continue
            # 形态 B：指数尾吞（段芯以 ^{label} 收尾，花括号必须有——$x^2$ 无括号
            # 形态与真指数不可区分，沿用旧保守约定绝不拆；$x^{2}$ 带括号 + fn 类
            # dest 链接铁证（真指数不带脚注链接注释）+ 页内唯一 → 拆）
            tm = tail.match(seg[1:-1])
            if tm is None:
                continue
            rest = tm.group(1)
            if not rest or rest[-1] not in "}" + "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ":
                continue
            bare = rest.replace("\\{", "").replace("\\}", "")
            if bare.count("{") != bare.count("}"):
                continue
            hits.append((idx, s, e, f"${rest}$[^{label}]"))
    return hits[0] if len(hits) == 1 else None


# 上标引文被引擎吞进数学段的两种形态（RSC 裸上标数字引文，guo2017 实测）：
# 整段形态 "$^{19, 20}$" / "$^{3-10}$"（花括号可选、兼容收尾空格），
# 尾吞形态 "$SIBs^{19, 20}$" / "$MgO^{34}$"（引文簇作为 ^{...} 尾巴接在
# 被一并数学化的词后）。数字簇字符集：数字 + 逗号/分号/连字符/短横线/空白。
# 无 ^ 包裹的裸数字附录形态（"$f^{-4/3}2$"）不在此列——沿用脚注版
# _split_math_core 逐号剥离判据
_CIT_SUP_WHOLE_RE = re.compile(r"^\^\{?(\d[\d,;\s–—-]*?)\}?\s*$")
_CIT_SUP_PAIRED_RE = re.compile(r"_\{(\d+(?:\.\d+)?)\}\^\{(\d{1,4})\}")
_CIT_SUP_TAIL_RE = re.compile(r"^(.*?)\^\{?(\d[\d,;\s–—-]*?)\}?\s*$", re.S)


def _cit_sup_replacement(span: str, pend: list) -> str | None:
    """上标引文数学段的整段替换文本（证据驱动、全有或全无）。

    pend: 落入该段且已解析出目标的引文链接 [(编号, 目标)]（目标由 PDF 原生
    dest 确定，非编造）。段芯须为整段或尾吞形态；簇的数字令牌与 pend 编号
    须一一对应（簇里缺一个号的链接就整段放弃，绝不拆一半）。返回
    "<sup>[19](#ref-19), [20](#ref-20)</sup>"（整段）或 "$SIBs$<sup>…</sup>"
    （尾吞，余部保持数学段原样）；任一条件不满足 → None（维持原数学段）。
    """
    core = span[1:-1]
    rest = None
    m = _CIT_SUP_WHOLE_RE.match(core)
    if m is not None:
        cluster = m.group(1)
    else:
        m = _CIT_SUP_TAIL_RE.match(core)
        if m is None:
            return None
        rest, cluster = m.group(1), m.group(2)
        # 余部形态合法才拆：非空、以字母或 )/]/} 收尾（防把 x2^3 的 3 当引文、
        # 防余部残破算符），花括号仍平衡
        if not rest or not (rest[-1].isalpha() or rest[-1] in "})]"):
            return None
        bare = rest.replace("\\{", "").replace("\\}", "")
        if bare.count("{") != bare.count("}"):
            return None
    tokens = re.findall(r"\d+", cluster)
    targets = {num: t for num, t in pend}
    if not tokens or len(tokens) != len(pend) or len(set(tokens)) != len(tokens):
        return None
    if any(tok not in targets for tok in tokens):
        return None
    linked = re.sub(r"\d+",
                    lambda mm: f"[{mm.group(0)}]({targets[mm.group(0)]})",
                    cluster)
    # 这里原文明确标了上标。只把有证据的引文移出数学区，保留分隔符和上标位置。
    out = f"<sup>{linked}</sup>"
    return f"${rest}$" + out if rest is not None else out


def _place_unique_citation(lk: _Link, num: str, blocks: list,
                           math_spans: dict):
    """上标引文兜底落位：源页候选块内 "[num]" 恰好唯一出现 → (块下标, o0, o1)；
    零次/多次/命中数学段 → None（维持放弃）。"""
    needle = f"[{num}]"
    hits = []
    for idx, b in enumerate(blocks):
        if b.kind not in _INJECTABLE_KINDS:
            continue
        if lk.page not in _source_pages(b):
            continue
        start = 0
        while True:
            j = (b.content or "").find(needle, start)
            if j < 0:
                break
            hits.append((idx, j, j + len(needle)))
            start = j + 1
    if len(hits) != 1:
        return None
    idx, o0, o1 = hits[0]
    spans = math_spans.get(idx)
    if spans is None:
        spans = [(m.start(), m.end())
                 for m in _MATH_SPAN_RE.finditer(blocks[idx].content)]
        math_spans[idx] = spans
    if any(o0 < e and o1 > s for s, e in spans):
        return None
    return idx, o0, o1


def extract_pdf_links(pdf_path) -> tuple[list, list] | None:
    """提取 PDF 链接注释。返回 (pages, links)；无链接注释/打开失败 → None。

    pages: list[_Page | None]（只为有链接源/目标的页建字符流）；
    links: list[_Link]（源矩形 raw 字符区间 + 目标）。
    """
    import fitz

    try:
        doc = fitz.open(str(pdf_path))
    except Exception as e:
        logger.warning(f"  链接提取：PDF 打开失败（{e}）")
        return None
    try:
        names = None
        pages: list[_Page | None] = [None] * doc.page_count
        links: list[_Link] = []
        seen = set()
        total_ann = 0
        for pno in range(doc.page_count):
            fitz_page = doc[pno]
            annotations = fitz_page.get_links()
            total_ann += len(annotations)
            if not annotations:
                continue
            page = _Page(fitz_page)
            pages[pno] = page
            for lk in annotations:
                kind = lk.get("kind")
                uri = dest_name = ""
                dest_page, dest_x, dest_y = -1, 0.0, 0.0
                if kind == fitz.LINK_URI:
                    uri = (lk.get("uri") or "").strip()
                    if not uri:
                        continue
                elif kind in (fitz.LINK_GOTO, fitz.LINK_NAMED):
                    dest_name = lk.get("nameddest", "") or ""
                    # MuPDF 的 LINK_NAMED page 字段可能是字符串（martins2000
                    # 实测 '10'，直接比较即 TypeError 全灭）——先归一成 int
                    try:
                        dest_page = int(lk.get("page", -1))
                    except (TypeError, ValueError):
                        dest_page = -1
                    to = lk.get("to")
                    if to is not None:
                        dest_x, dest_y = to.x, to.y
                        if kind == fitz.LINK_NAMED \
                                and 0 <= dest_page < doc.page_count:
                            # named dest 的 to 是 PDF 用户空间（左下原点）y 坐标
                            # （MuPDF 不做翻转——cosmic A4 与 forecast Letter 实测；
                            # LINK_GOTO 的 to 已是 fitz 顶左坐标，不在此列）
                            dest_y = doc[dest_page].rect.height - dest_y
                    if kind == fitz.LINK_NAMED and dest_name \
                            and (dest_page < 0 or to is None):
                        if names is None:
                            try:
                                names = doc.resolve_names() or {}
                            except Exception:
                                names = {}
                        # 页码或坐标缺失 → resolve_names() 补（书签式 dest 的
                        # '/FitR x0 y0 x1 y1' 串也解析出目标点）；页码仍缺则放弃
                        nm = names.get(dest_name)
                        if nm:
                            if dest_page < 0:
                                try:
                                    dest_page = int(nm.get("page", -1))
                                except (TypeError, ValueError):
                                    dest_page = -1
                            if to is None:
                                to2 = nm.get("to")
                                if to2 is not None and 0 <= dest_page < doc.page_count:
                                    # resolve_names 的 to 同样是左下原点 y
                                    dest_x = to2[0] if not hasattr(to2, "x") else to2.x
                                    raw_y = to2[1] if not hasattr(to2, "y") else to2.y
                                    dest_y = doc[dest_page].rect.height - raw_y
                                elif 0 <= dest_page < doc.page_count:
                                    pt = _parse_dest_string(
                                        nm.get("dest") or "",
                                        doc[dest_page].rect.height)
                                    if pt is not None:
                                        dest_x, dest_y = pt
                        if dest_page < 0:
                            continue  # 页码解析失败，放弃该条（保纯文本）
                    if not (0 <= dest_page < doc.page_count):
                        continue
                else:
                    continue  # LINK_LAUNCH 等类型不支持

                rect = lk.get("from")
                if rect is None or rect.is_empty:
                    continue
                span = _span_for_rect(page, rect)
                if span is None:
                    continue
                c0, c1 = span
                text = page.raw[c0:c1].strip()
                if not text or len(text) > _MAX_LINK_TEXT:
                    continue
                key = (pno, c0, c1, uri or dest_name or (dest_page, round(dest_y, 1)))
                if key in seen:
                    continue  # 同一矩形叠了多个相同注释（出版商冗余）
                seen.add(key)
                links.append(_Link(pno, c0, c1, text, uri,
                                   dest_page, dest_x, dest_y, dest_name))
        if not links:
            # 可分辨的零产出原因：页面无任何链接注释 vs 有注释但全部不可用
            if total_ann:
                logger.info(f"  链接提取: PDF 共 {total_ann} 条链接注释，"
                            "无可用条目（全为不支持类型/解析失败）")
            else:
                logger.info("  链接提取: PDF 无链接注释（扫描版/无注解），跳过")
            return None
        # 同 URI 且区间相邻（仅隔空白/换行）的链接矩形合并——跨行拆链
        # （LaTeX hyperref 常把一个 URL 拆成多个注释），合并后白名单校验
        # 与括号平衡检查才能看到完整显示文字
        merged: list[_Link] = []
        for lk in sorted(links, key=lambda l: (l.page, l.c0, l.c1)):
            if (lk.uri and merged and merged[-1].uri == lk.uri
                    and merged[-1].page == lk.page
                    and not pages[lk.page].raw[merged[-1].c1:lk.c0].strip()):
                prev = merged[-1]
                prev.c1 = lk.c1
                prev.text = pages[lk.page].raw[prev.c0:prev.c1].strip()
            else:
                merged.append(lk)
        links = merged
        # 目标页可能没有链接源（如参考文献页），按需补建字符流
        for pno in {lk.dest_page for lk in links if lk.dest_page >= 0}:
            if pages[pno] is None:
                pages[pno] = _Page(doc[pno])
        return pages, links
    finally:
        doc.close()


# ============================================================
# 对齐：最终块文本 ↔ 页骨架（difflib 等值段给出字符级映射）
# ============================================================

# 可注入链接的块类型（heading 不注入——标题内链接会破坏 TOC/slug 稳定性；
# equation 整个跳过；table 的 HTML 表体不注入；footnote 可注入 URI 邮箱等）
_INJECTABLE_KINDS = {"paragraph", "reference", "image", "table_image", "footnote"}
# 参与目标覆盖的块类型（image/table 用图注/表注文本对齐；equation 的 LaTeX
# 内容与 PDF 原文差异大，位置覆盖常落空，靠同号唯一 \tag 兜底）
_TARGETABLE_KINDS = _INJECTABLE_KINDS | {"heading", "table", "equation"}


def _source_pages(block):
    """有跨页证据时跳过夹在段落中间的整页图表。单框 OCR 仍须兼顾下一页。"""
    first = getattr(block, "src_page", None)
    if first is None:
        return ()
    if block.kind == "paragraph":
        pages = {p["page"]-1 for p in getattr(block, "source_parts", ()) if p.get("page")}
        if first in pages and len(pages) > 1:
            return tuple(sorted(pages))
    return first, first + 1


class _BlockMap:
    """一个最终块与其源页骨架的对齐结果。"""

    __slots__ = ("idx", "offsets", "segs", "bskel", "b2o")

    def __init__(self, idx, offsets, segs, bskel, b2o):
        self.idx = idx
        self.offsets = offsets            # 各源页在坐标系中的起始下标
        self.segs = segs                  # [(frame_start, block_skel_start, size)] 等值段
        self.bskel = bskel
        self.b2o = b2o                    # 块骨架下标 → 块原文下标


class _TextMatcher(difflib.SequenceMatcher):
    """字符串专用等值段搜索，保持 SequenceMatcher 无 junk 时的切分和并列次序。

    一两页原文与一个短块对齐，逐字符枚举全页同字位置代价极大。按块起点 j
    枚举，用 str.find 在原文区间搜索至少与当前最佳等长的前缀。若首个命中
    只能匹配 k 个字符，更晚的命中只有达到 k+1 才可能胜出。
    """

    def __init__(self, frame: str, block: str):
        super().__init__(None, frame, block, autojunk=False)

    def find_longest_match(self, alo=0, ahi=None, blo=0, bhi=None):
        a, b = self.a, self.b
        if ahi is None:
            ahi = len(a)
        if bhi is None:
            bhi = len(b)
        best_i, best_j, size = alo, blo, 0
        for j in range(blo, bhi):
            k = max(size, 1)
            if j + k > bhi:
                break
            i = a.find(b[j:j+k], alo, ahi)
            while i >= 0:
                while i+k < ahi and j+k < bhi and a[i+k] == b[j+k]:
                    k += 1
                # 并列先取原文最小 i，再取块内最小 j（按 j 升序遍历）。
                if k > size or i < best_i:
                    best_i, best_j, size = i, j, k
                k += 1
                if j+k > bhi or i+k > ahi:
                    break
                i = a.find(b[j:j+k], i+1, ahi)
        return difflib.Match(best_i, best_j, size)


class _Aligner:
    """页骨架与最终块的对齐器（按需构建，块级缓存）。"""

    def __init__(self, pages: list, blocks: list):
        self.pages = pages
        self.blocks = blocks
        self._frames: dict[tuple, tuple[str, dict]] = {}
        self._maps: dict[int, _BlockMap | None] = {}
        self._texts: dict[int, tuple[str, list[int]]] = {}
        # 按实际来源页建索引，保持论文原有块序。
        self.by_page: dict[int, list[int]] = {}
        for idx, block in enumerate(blocks):
            if block.kind in _TARGETABLE_KINDS:
                for page in _source_pages(block):
                    self.by_page.setdefault(page, []).append(idx)

    def text_map(self, idx: int) -> tuple[str, list[int]]:
        if idx not in self._texts:
            b = self.blocks[idx]
            text = b.caption if b.kind == "table" else b.content
            self._texts[idx] = _skeletonize(text or "")
        return self._texts[idx]

    def _frame(self, pages: tuple) -> tuple[str, dict]:
        if pages not in self._frames:
            texts, offsets, size = [], {}, 0
            for p in pages:
                if 0 <= p < len(self.pages) and self.pages[p] and self.pages[p].skel:
                    offsets[p] = size
                    texts.append(self.pages[p].skel)
                    size += len(texts[-1]) + 1
            self._frames[pages] = (" ".join(texts), offsets)
        return self._frames[pages]

    def block_map(self, idx: int) -> _BlockMap | None:
        """块 ↔ 页面对齐（difflib 等值段）。无源页信息/完全对不上 → None。"""
        if idx in self._maps:
            return self._maps[idx]
        bm = self._build(idx)
        self._maps[idx] = bm
        return bm

    def _build(self, idx: int) -> _BlockMap | None:
        b = self.blocks[idx]
        p0 = getattr(b, "src_page", None)
        if p0 is None or not (0 <= p0 < len(self.pages)) or self.pages[p0] is None:
            return None
        bskel, b2o = self.text_map(idx)
        if not bskel:
            return None
        frame, offsets = self._frame(_source_pages(b))
        if not frame:
            return None
        sm = _TextMatcher(frame, bskel)
        segs = [(i, j, n) for i, j, n in sm.get_matching_blocks() if n]
        if not segs:
            return None
        return _BlockMap(idx, offsets, segs, bskel, b2o)

    def map_span(self, bm: _BlockMap, link: "_Link",
                 strict: bool = True) -> tuple[int, int] | None:
        """链接源字符区间 → 块原文偏移 [o0, o1)。不在同一等值段内 → None。

        strict 置信度：等值段须比区间长出上下文（≥4 字符），或触及块首/尾
        （孤立的 3 字符巧合匹配不足为凭）。strict=False 仅供脚注上标标记的
        $^{N}$ 归一形态特判（后续还有段内文字逐字校验兜底）。
        """
        page = self.pages[link.page]
        s0 = _raw_to_skel(page, link.c0, forward=True)
        s1 = _raw_to_skel(page, link.c1 - 1, forward=False)
        if s0 is None or s1 is None or s1 < s0:
            return None
        s1 += 1
        if link.page not in bm.offsets:
            return None
        off = bm.offsets[link.page]
        f0, f1 = off + s0, off + s1
        for a, b_, sz in bm.segs:
            if a <= f0 and f1 <= a + sz:
                o0 = bm.b2o[b_ + (f0 - a)]
                o1 = bm.b2o[b_ + (f1 - 1 - a)] + 1
                context = sz - (f1 - f0)
                touches_edge = (b_ == 0) or (b_ + sz == len(bm.bskel))
                if strict and context < 4 and not touches_edge:
                    return None  # 孤立巧合匹配，置信度不足
                return o0, o1
        return None

    def covering_block(self, page_no: int, y: float, x: float) -> int | None:
        """目标点 (page, x, y) → 覆盖该行的块下标（最近 3 行内找覆盖者）。"""
        page = self.pages[page_no]
        if page is None:
            return None
        ranked = sorted(
            page.lines,
            key=lambda ln: (0.0 if ln[2].y0 <= y <= ln[2].y1
                            else min(abs(y - ln[2].y0), abs(y - ln[2].y1)),
                            0.0 if ln[2].x0 <= x <= ln[2].x1
                            else min(abs(x - ln[2].x0), abs(x - ln[2].x1))))
        for s0, s1, _rect in ranked[:3]:
            best_idx, best_ov = None, 0
            for idx in self.by_page.get(page_no, ()):
                bm = self.block_map(idx)
                if bm is None or page_no not in bm.offsets:
                    continue
                off = bm.offsets[page_no]
                f0, f1 = off + s0, off + s1
                ov = max(0, sum(min(f1, a + sz) - max(f0, a)
                                for a, _b, sz in bm.segs
                                if min(f1, a + sz) > max(f0, a)))
                if ov > best_ov:
                    best_idx, best_ov = idx, ov
            if best_idx is not None and best_ov >= 3:
                return best_idx
        return None


# ============================================================
# 注入主流程
# ============================================================

def _verify_publisher_series(links, pages, blocks, ref_index, fig_index):
    """部分 Elsevier PDF 的 BIB0005、BIB0010 指向第 1、2 条文献，图号也可能如此。

    同一文档、同一词干的所有可辨编号需符合该规则，至少四个不同印刷号有
    唯一且同目标页的块。只采纳逐条核对成功者，不外推未见的链接或编号。
    """
    groups = {}
    for link in links:
        match = _PUB_DEST_RE.search(link.dest_name or "")
        if not match or link.uri:
            continue
        cat = _PUB_DEST_CAT[match[1].lower()]
        if cat == "ref":
            visible = re.match(r"^[\s\[(,;–—-]*(\d{1,4})(?!\d|\.\d)", link.text)
        elif cat == "fig":
            visible = re.match(r"^Fig(?:s|ure|ures)?\.?\s*(\d{1,4})(?!\d|\.\d)", link.text, re.I)
        else:
            continue
        if visible:
            prefix = link.dest_name[:match.end(1)]
            groups.setdefault((cat, prefix), []).append((link, visible[1], match[2]))
    for (cat, _), group in groups.items():
        if len(group) < 4 or any(int(dest) != 5 * int(num) for _, num, dest in group):
            continue
        index = ref_index if cat == "ref" else fig_index
        verified = [(link, num) for link, num, _ in group
                    if link.dest_page >= 0 and len(index.get(num, ())) == 1
                    and blocks[index[num][0]].src_page == link.dest_page]
        if len({num for _, num in verified}) < 4:
            continue
        for link, num in verified:
            if cat == "ref":
                # 矩形常带右括号和标点，甚至覆盖下一编号首位。只链接可见数字。
                raw = pages[link.page].raw[link.c0:link.c1]
                number = _NUM_TEXT_RE.search(raw)
                if not number or number[1] != num:
                    continue
                link.c0 += number.start()
                link.c1 = link.c0 + len(num)
                link.text = num
            link.printed_number = num


def _inside_citation(text: str, start: int, end: int, number: str) -> bool:
    """收缩过的书签源矩形只剩数字。它必须是完整方括号引文中的独立编号。"""
    if (text[start:end] != number or text[max(0, start-1):start].isdigit()
            or text[end:end+1].isdigit()):
        return False
    left = text.rfind("[", max(0, start - _MAX_LINK_TEXT), start)
    right = text.find("]", end, end + _MAX_LINK_TEXT)
    return left >= 0 and right >= end and bool(_CLUSTER_FULL_RE.fullmatch(text[left:right+1]))


_RECT_NUMBER = re.compile(
    r"[\s\[,;\-–—]*(\d{1,4})(?:\s*[,;–—-]\s*\d{1,4})*\s*[\],.;:–—\-)]*\s*")
_PRINTED_LABEL = re.compile(r"^\s*(?:\[(\d+)\]|\((\d+)\)|(\d+)[.)])(?!\d)")
_PROTECTED_LINK = re.compile(
    r"<a\b[^>]*>.*?</a>|</?[a-z][\w:-]*(?:\s+[^<>]*)?/?>|!?\[[^\[\]\n]*\]\([^\n)]*\)", re.I | re.S)
_NOT_REFERENCE = re.compile(
    r"(?:^|[:._/-])(?:fig(?:ure)?|tab(?:le)?|tbl|sec(?:tion)?|equ?(?:ation)?|fn|footnote|"
    r"aff|app(?:endix)?|moesm|supp(?:lement(?:ary)?)?)(?![a-z])", re.I)
_COLUMNLESS_BIB = re.compile(r"-bib-0*(\d{1,4})$", re.I)


def _entry_key(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s).casefold() if c.isalnum())


def _target_lines(page):
    """印刷编号行及后续一小段文字。此处只建原页索引，不解码出版商书签。"""
    lines = defaultdict(list)
    for start, end, rect in page.lines:
        m = _PRINTED_LABEL.match(page.skel[start:end])
        if m:
            prefix = _entry_key(page.skel[start + m.end():end + 100])[:22]
            lines[m[m.lastindex]].append((rect, prefix))
    return lines


def _entry_at_point(page, link, number, content):
    """目标可落在条目末行。逐行核实完整条目，定位点必须落在该条目的某一行。"""
    wanted = _entry_key(content)
    if not page or len(wanted) < 28:
        return False
    starts = [i for i, (s, e, _) in enumerate(page.lines)
              if (m := _PRINTED_LABEL.match(page.skel[s:e])) and m[m.lastindex] == number]
    if len(starts) != 1:
        return False
    matches, actual = False, ""
    for start, end, box in page.lines[starts[0]:starts[0]+12]:
        actual += _entry_key(page.skel[start:end])
        if not wanted.startswith(actual):
            return False
        matches |= box.x0-2 <= link.dest_x <= box.x1+2 and box.y0-2 <= link.dest_y <= box.y1+2
        if actual == wanted:
            return matches
    return False


def _raised_cluster(page, page_idx, start):
    """用印刷字框找完整上标。相邻正文必须明显更大、基线更低，普通小数不能命中。"""
    raw, rects = page.raw, page.char_rects
    box = rects[start]
    if not box:
        return None
    h = box[3] - box[1]
    if h <= 0:
        return None

    def same(i):
        r = rects[i]
        return (r and raw[i] in "0123456789,;–—-" and abs(r[3]-box[3]) < h*.15
                and abs((r[3]-r[1])-h) < h*.15)

    a, z = start, start+1
    while a > 0 and same(a-1):
        a -= 1
    while z < len(raw) and same(z):
        z += 1
    if not a or not re.fullmatch(r"\d{1,4}(?:[,;–—-]\d{1,4})*", raw[a:z]):
        return None
    prev = rects[a-1]
    if (not prev or raw[a-1].isspace() or prev[3]-prev[1] < h*1.2
            or not h*.25 < prev[3]-box[3] < h*1.25
            or abs(rects[a][0]-prev[2]) > h):
        return None
    return _Link(page_idx, a, z, raw[a:z])


def _paired_citation(core, offset, num, page, start):
    """仅识别 Unicode 上下标合并成的一对数字。上标必须恰好命中原链接，
    下标须与 PDF 紧邻原字一致，且实测两组字框在同一处明显错开。"""
    m = _CIT_SUP_PAIRED_RE.fullmatch(core)
    if not m or m[2] != num or m.start(2) != offset:
        return False
    if start < len(m[1]) or page.raw[start-len(m[1]):start] != m[1]:
        return False
    prev, cur = page.char_rects[start-1], page.char_rects[start]
    if not prev or not cur:
        return False
    h = cur[3] - cur[1]
    return (h > 0 and abs(cur[0]-prev[2]) < h and h*.25 < prev[3]-cur[3] < h*1.25)


def _verified_superscripts(failed, pages, blocks, aligner, refs, injections, guard, result):
    """仅接受原生 R 编号、印刷条目和独立上标簇全部互证的情形。"""
    proposals = defaultdict(list)
    for lk, category in failed:
        tag = re.fullmatch(r"R(\d{1,4})", lk.dest_name or "")
        if not tag or lk.cluster >= 0 or not lk.dest_x or not guard(tag[1]):
            continue
        num = tag[1]
        m = re.fullmatch(r"[,;–—-]?(\d+)[,;–—-]?", pages[lk.page].raw[lk.c0:lk.c1])
        ref = blocks[refs[num][0]]
        if (not m or m[1] != num or ref.src_page != lk.dest_page
                or not _entry_at_point(pages[lk.dest_page], lk, num, ref.content)):
            continue
        start = lk.c0 + m.start(1)
        probe = _Link(lk.page, start, start+len(num), num)
        raised = _raised_cluster(pages[lk.page], lk.page, start)
        choices = []
        for i in aligner.by_page.get(lk.page, ()):
            b = blocks[i]
            if b.kind != "paragraph" or num not in b.content:
                continue
            bm = aligner.block_map(i)
            pos = aligner.map_span(bm, probe, strict=False) if bm else None
            if not pos or b.content[pos[0]:pos[1]] != num:
                continue
            # Paddle 可能将 "1980." 后的上标 7 压平成 "1980.7"。必须同时核实整簇的
            # 字形、上下文、全部原生链接和逐条目标；链接原有文字，不补印刷范围内的中间号。
            hit = aligner.map_span(bm, raised) if raised else None
            if hit and hit[0] <= pos[0] < pos[1] <= hit[1]:
                a, z = hit
                if (b.content[a:z].translate(_CHAR_FOLD) == raised.text.translate(_CHAR_FOLD)
                        and not b.content[max(0,a-1):a].isdigit() and not b.content[z:z+1].isdigit()
                        and not any(v[0] < z and v[1] > a for v in injections.get(i, ()))
                        and not any(v.start() < z and v.end() > a for pattern in (_PROTECTED_LINK, _MATH_SPAN_RE)
                                    for v in pattern.finditer(b.content))):
                    choices.append((i, a, z))
            for span in _MATH_SPAN_RE.finditer(b.content):
                a, z = span.span()
                core = span[0][1:-1]
                if (a < pos[0] < pos[1] < z
                        and (_CIT_SUP_WHOLE_RE.fullmatch(core)
                             or _paired_citation(core, pos[0]-a-1, num, pages[lk.page], start))
                        and not any(v[0] < z and v[1] > a for v in injections.get(i, ()))
                        and not any(v.start() < z and v.end() > a for v in _PROTECTED_LINK.finditer(b.content))):
                    choices.append((i, a, z))
        if len(choices) == 1:
            proposals[choices[0]].append((lk, category, num, start))
    kept = []
    for (i, a, z), records in proposals.items():
        pend = [(n, "#ref-"+n) for _, _, n, _ in records]
        source = blocks[i].content[a:z]
        flat = not source.startswith("$")
        value = _cit_sup_replacement("$^{" + source + "}$" if flat else source, pend)
        if not value:
            continue
        injections.setdefault(i, []).append([a, z, pend[0][1], "ref", -1, value])
        for lk, category, num, start in records:
            result.anchors.add("ref-"+num)
            result.stats[category][1] -= 1
            result.stats.setdefault("ref", [0, 0])[0] += 1
            result.dropped -= 1
            result.injected += 1
            kept.append(dict(page=lk.page+1, ir=i, offset=a, raw_offset=start, number=int(num),
                             name=lk.dest_name, source=lk.text, destination=lk.dest_page+1,
                             xy=[lk.dest_x, lk.dest_y], **({"raised_in_pdf": True} if flat else {})))
    if kept:
        result.verification["superscripts"] = kept


def _verified_citations(failed, pages, blocks, aligner, refs, injections, guard, result):
    """原链的保守补救。目标坐标、印刷号、作者等条目开头和源端唯一括号位置必须同时成立。"""
    stats = Counter()
    targets, proposals, protected = {}, defaultdict(list), {}
    has_tables = any(b.kind == "table" for b in blocks)
    recovered = []
    for lk, old_cat in failed:
        if (lk.uri or not 0 <= lk.dest_page < len(pages) or not lk.dest_y
                or not pages[lk.dest_page] or lk.printed_number or lk.cluster >= 0
                or _NOT_REFERENCE.search(lk.dest_name or "") or _FN_DEST_RE.search(lk.dest_name or "")):
            continue
        raw = pages[lk.page].raw[lk.c0:lk.c1]
        m = _RECT_NUMBER.fullmatch(raw)
        if not m:
            continue
        num = m[1]
        if (short := re.fullmatch(r"R(\d+)", lk.dest_name or "")) and short[1] != num:
            continue
        # 有些出版方把视图横坐标固定为左页边。只有书签也明示同一编号时
        # 才允许按纵坐标、印刷号、同页唯一条目和作者前缀判定，不按书签推算。
        vertical = not lk.dest_x
        if vertical:
            tag = _COLUMNLESS_BIB.search(lk.dest_name or "")
            if not tag or tag[1] != num:
                continue
        # 书签明确属于图表、公式或脚注时不得改判为文献。
        named = _PUB_DEST_RE.search(lk.dest_name or "")
        if named and (_PUB_DEST_CAT[named[1].lower()] != "ref" or named[2] != num):
            continue
        stats["numeric_rectangles"] += 1
        if len(refs.get(num, ())) != 1 or not guard(num):
            stats["not_unique"] += 1
            continue
        ref = blocks[refs[num][0]]
        if getattr(ref, "src_page", None) != lk.dest_page:
            stats["different_page"] += 1
            continue
        if lk.dest_page not in targets:
            targets[lk.dest_page] = _target_lines(pages[lk.dest_page])
        lines = targets[lk.dest_page].get(num, ())
        hits = [(r, prefix) for r, prefix in lines
                if (len(lines) == 1 and abs(r.y0-lk.dest_y) <= 12 if vertical else
                    abs(r.y0-lk.dest_y) <= 6 and r.x0 - 50 <= lk.dest_x <= r.x0 + 200)]
        if len(hits) != 1:
            stats["destination_unconfirmed"] += 1
            continue
        r, prefix = hits[0]
        text = _entry_key(_REF_NUM_RE.sub("", ref.content))[:22]
        if len(text) < (22 if vertical else 12) or not prefix.startswith(text):
            stats["prefix_mismatch"] += 1
            continue
        stats["verified_target"] += 1
        # 范围只能使用矩形实际指向的第一个可见编号，绝不推演中间号。
        start = lk.c0 + m.start(1)
        probe = _Link(lk.page, start, start+len(num), num)
        choices = []
        for i in aligner.by_page.get(lk.page, ()):
            b = blocks[i]
            if b.kind != "paragraph" or num not in b.content:
                continue
            bm = aligner.block_map(i)
            pos = aligner.map_span(bm, probe) if bm else None
            if not pos or not _inside_citation(b.content, *pos, num):
                continue
            a, z = pos
            if i not in protected:
                protected[i] = [(t.start(), t.end()) for rx in (_MATH_SPAN_RE, _PROTECTED_LINK)
                                for t in rx.finditer(b.content)]
            if (any(start_ < z and end_ > a for start_, end_ in protected[i])
                    or b.content[b.content.find("]", z)+1:].startswith(("(", "]"))
                    or any(inj[0] < z and inj[1] > a for inj in injections.get(i, ()))):
                continue
            choices.append((i, a, z))
        first = pages[lk.page].char_rects[start]
        last = pages[lk.page].char_rects[start+len(num)-1]
        point = [round((first[k]+last[k+2])/2, 2) for k in (0, 1)] if first and last else None
        if len(choices) != 1:
            stats["source_unconfirmed"] += 1
            if not choices and has_tables and point:
                result.table_probes.append({
                    "page": lk.page+1, "number": int(num), "destination": lk.dest_page+1,
                    "xy": [round(lk.dest_x, 2), round(lk.dest_y, 2)], "name": lk.dest_name,
                    "source": lk.text, "raw_offset": start, "category": old_cat, "point": point})
            continue
        proposals[choices[0]].append((lk, old_cat, num, start, r, point))
    for (i, a, z), choices in proposals.items():
        if len(choices) != 1:
            stats["overlap"] += len(choices)
            continue
        lk, cat, num, start, rect, point = choices[0]
        injections.setdefault(i, []).append([a, z, "#ref-" + num, "ref", -1, None])
        result.stats[cat][1] -= 1
        result.dropped -= 1
        result.stats.setdefault("ref", [0, 0])[0] += 1
        result.injected += 1
        recovered.append({"number": int(num), "page": lk.page+1, "ir": i, "offset": a,
                          "raw_offset": start, "destination": lk.dest_page+1,
                          "xy": [round(lk.dest_x, 2), round(lk.dest_y, 2)],
                          "printed_xy": [round(rect.x0, 2), round(rect.y0, 2)],
                          "name": lk.dest_name, "source": lk.text, "point": point})
    result.verification.update(stats=dict(stats), recovered=recovered)


def collect_paper_links(blocks: list, source_pdf, *, ref_numbers=None) -> LinkResult | None:
    """提取 source_pdf 的原生链接并注入 blocks（就地修改 content）。

    返回 LinkResult（anchors 为 renderer 需发射的锚点 id 集合）；
    PDF 无链接注释/不可读 → None（调用方保持零副作用输出）。
    不确定的链接一律放弃保留纯文本，禁止编造目标。
    """
    extracted = extract_pdf_links(source_pdf)
    if extracted is None:
        return None
    pages, links = extracted
    # 引文簇/区间部分矩形合并（[2, 3] → "[2,"+"3]" 等）：通过校验的部分
    # 收缩到数字段并打簇组号，主循环结束后整组同块判定提交
    links = _merge_citation_clusters(links, pages)
    aligner = _Aligner(pages, blocks)

    # 目标映射用的索引：编号 → 块下标（同号多块 → 歧义，回退不可用）
    ref_index: dict[str, list[int]] = {}
    fig_index: dict[str, list[int]] = {}
    tab_index: dict[str, list[int]] = {}
    eq_index: dict[str, list[int]] = {}
    head_index: dict[str, list[int]] = {}
    for idx, b in enumerate(blocks):
        aid = block_anchor_id(b)
        if not aid:
            continue
        kind, _, num = aid.partition("-")
        idx_map = {"ref": ref_index, "fig": fig_index, "tab": tab_index,
                   "eq": eq_index, "sec": head_index}.get(kind)
        if idx_map is None:
            continue
        if kind == "sec":
            m = _HEAD_NUM_RE.match(b.content or "")
            if m:
                head_index.setdefault(m.group(1).upper(), []).append(idx)
        else:
            idx_map.setdefault(num, []).append(idx)

    _verify_publisher_series(links, pages, blocks, ref_index, fig_index)

    # 每个块待注入区间（块下标 → [(o0, o1, target, cat)]）
    injections: dict[int, list[tuple[int, int, str, str]]] = {}
    math_spans: dict[int, list[tuple[int, int]]] = {}
    cluster_pending: dict[int, list[tuple[tuple | None, str | None, str]]] = {}
    ref_math_pending: dict[tuple, list] = {}  # (块下标, 段起, 段止) -> [(编号, 目标)]
    result = LinkResult()
    result.verification = {"internal_rectangles": sum(l.dest_page >= 0 for l in links)}
    failed = []
    counts = Counter(str(n) for n in ref_numbers) if ref_numbers is not None else None

    def allowed(num):
        return len(ref_index.get(num, ())) == 1 and (counts is None or counts[num] == 1)

    def _stat(cat: str, ok: bool):
        slot = result.stats.setdefault(cat, [0, 0])
        slot[0 if ok else 1] += 1
        if ok:
            result.injected += 1
        else:
            result.dropped += 1

    def _target_block(lk: _Link) -> int | None:
        if lk.dest_page < 0 or pages[lk.dest_page] is None:
            return None
        return aligner.covering_block(lk.dest_page, lk.dest_y, lk.dest_x)

    def _resolve(lk: _Link, placed_kind: str | None) -> tuple[str | None, str]:
        """目标映射 + 编号一致性校验。返回 (锚点/URI 或 None, 类别)。"""
        text = lk.text.strip()
        if lk.uri:
            # URI：白名单收可见文字本身是 URL/DOI/邮箱的；
            # 落在参考文献条目内的期刊/DOI 超链（可见文字是刊名卷期页）也收
            t = text.strip(_URI_TRIM_HEAD + _URI_TRIM_TAIL)
            if _URI_TEXT_RE.search(t) or (lk.uri.startswith("mailto:") and "@" in t):
                return lk.uri, "uri"
            if placed_kind == "reference":
                return lk.uri, "uri"
            return None, "uri"

        dest = lk.dest_name
        m_cite = _CITE_TEXT_RE.match(text)
        if dest.startswith("cite."):
            # 引文链接：编号取自源文字；位置映射与编号必须一致，
            # 失配时回退"同号唯一条目"（cite 目标块本就按编号锚定）
            if not m_cite:
                return None, "ref"
            num = m_cite.group(1)
            idx = _target_block(lk)
            if idx is not None and blocks[idx].kind == "reference" \
                    and block_anchor_id(blocks[idx]) == f"ref-{num}":
                return f"#ref-{num}", "ref"
            cands = ref_index.get(num, [])
            if len(cands) == 1:
                return f"#ref-{num}", "ref"
            return None, "ref"
        if _FN_DEST_RE.search(dest):
            # 脚注链接：目标映射须落 footnote 块。编号脚注：编号取自目标块
            # 解析出的 note_num（Hfootnote.N 等 dest 是内部计数器，与印刷
            # 编号可能错一——forecast 实测 Hfootnote.2 的可见标记是 '1'），
            # 源标记数字与 note_num 必须一致。符号脚注（∗/† 作者邮箱类）：
            # 源符号与脚注块首标记同符才链（label 用源可见字符）。
            idx = _target_block(lk)
            if idx is not None and blocks[idx].kind != "footnote":
                idx = None
            dm = re.search(r"\d+", text)
            # covering_block 落空/落错找回（friction 篇实测：多脚注同页 y 邻近
            # 错配到兄弟脚注块 fn2→fn1，或跨界落到正文段落 fn4/fn6）——fn 类
            # dest 已证明这是脚注链接、锚点数字即印刷编号，目标页同号
            # footnote 块唯一则采纳（同页多脚注由编号区分，天然互斥）
            if idx is not None and dm is not None:
                n0 = getattr(blocks[idx], "note_num", None)
                if n0 is not None and int(dm.group(0)) != n0:
                    idx = None
            if idx is None and dm is not None:
                want = int(dm.group(0))
                cands = [i for i, b in enumerate(blocks)
                         if b.kind == "footnote"
                         and getattr(b, "src_page", None) == lk.dest_page
                         and getattr(b, "note_num", None) == want]
                if len(cands) == 1:
                    idx = cands[0]
            if idx is None:
                return None, "fn"
            fb = blocks[idx]
            n = getattr(fb, "note_num", None)
            if n is not None:
                if dm is None or int(dm.group(0)) != n:
                    return None, "fn"
                return f"fn:{n}", "fn"
            sym = text.strip(".,;:· ")
            if n is None and len(sym) == 1 and sym in _FN_SYM_MAP \
                    and _footnote_symbol_of(fb) == _FN_SYM_MAP[sym]:
                lk.fn_target = idx  # label 延迟到注入真正写入时落块（防孤儿）
                return f"fn:{sym}", "fn"
            return None, "fn"
        if dest.startswith("equation"):
            # equation.N 的 N 是 hyperref 内部计数器而非印刷 \tag 编号
            # （实测 equation.4 的可见文字是 (5)），编号取自源文字，
            # 位置映射与编号必须一致，失配回退"同号唯一 \tag 块"
            em = _EQ_NUM_DEST_RE.match(text)
            if not em:
                return None, "eq"
            num = em.group(1)
            idx = _target_block(lk)
            if idx is not None and blocks[idx].kind == "equation" \
                    and block_anchor_id(blocks[idx]) == f"eq-{num}":
                return f"#eq-{num}", "eq"
            cands = eq_index.get(num, [])
            if len(cands) == 1:
                return f"#eq-{num}", "eq"
            return None, "eq"
        if dest.startswith("figure."):
            num = dest.split(".", 1)[1]
            tm = _NUM_TEXT_RE.search(text)
            if tm and tm.group(1) != num:
                return None, "fig"  # 源文字编号与 dest 声明矛盾，放弃
            idx = _target_block(lk)
            if idx is not None and block_anchor_id(blocks[idx]) == f"fig-{num}":
                return f"#fig-{num}", "fig"
            cands = fig_index.get(num, [])
            if len(cands) == 1:
                return f"#fig-{num}", "fig"
            return None, "fig"
        if dest.startswith("table."):
            num = dest.split(".", 1)[1]
            tm = _NUM_TEXT_RE.search(text)
            if tm and tm.group(1) != num:
                return None, "tab"
            idx = _target_block(lk)
            if idx is not None and block_anchor_id(blocks[idx]) == f"tab-{num}":
                return f"#tab-{num}", "tab"
            cands = tab_index.get(num, [])
            if len(cands) == 1:
                return f"#tab-{num}", "tab"
            return None, "tab"
        if dest.startswith("section"):
            sm_ = _SEC_TEXT_RE.match(text)
            if not sm_:
                return None, "sec"
            num = sm_.group(1).upper()
            idx = _target_block(lk)
            if idx is not None and blocks[idx].kind == "heading":
                hm = _HEAD_NUM_RE.match(blocks[idx].content or "")
                if hm and hm.group(1).upper() == num:
                    return "#" + block_anchor_id(blocks[idx]), "sec"
            cands = head_index.get(num, [])
            if len(cands) == 1:
                return "#" + block_anchor_id(blocks[cands[0]]), "sec"
            return None, "sec"
        if dest:
            # 出版商书签一般直接使用印刷编号。例外仅采用已经过同组核对的编号。
            m = _PUB_DEST_RE.search(dest)
            if not m:
                return None, "other"  # 未识别的 named dest 类型，不猜
            cat = _PUB_DEST_CAT[m.group(1).lower()]
            num = lk.printed_number or m.group(2)
            tm = _NUM_TEXT_RE.search(text)
            if tm is None or tm.group(1) != num:
                return None, cat  # 源文字编号与 dest 编号对不上 → 放弃
            idx = _target_block(lk)
            if idx is not None and block_anchor_id(blocks[idx]) == f"{cat}-{num}":
                return f"#{cat}-{num}", cat
            cands = {"ref": ref_index, "fig": fig_index,
                     "tab": tab_index, "eq": eq_index}[cat].get(num, [])
            if len(cands) == 1:
                return f"#{cat}-{num}", cat
            return None, cat

        # LINK_GOTO（无 nameddest）：只能靠源文字形态分类 + 位置映射校验
        if m_cite and text.startswith("["):
            num = m_cite.group(1)
            idx = _target_block(lk)
            if idx is not None and blocks[idx].kind == "reference" \
                    and block_anchor_id(blocks[idx]) == f"ref-{num}":
                return f"#ref-{num}", "ref"
            return None, "ref"
        # 无名 named dest 的裸数字引文（arXiv 老 PDF，martins2000 实测：kind=NAMED
        # 但 nameddest 为空、只有目标页没有坐标）：编号 + 目标页即条目页双校验。
        # 锚点页与条目页允许 ±1 偏差（该文 dest 页比条目实际页多 1——hyperref
        # 把文献锚打在条目流的次页起首，实测）
        if m_cite:
            num = m_cite.group(1)
            cands = ref_index.get(num, [])
            if len(cands) == 1 and lk.dest_page >= 0:
                sp = getattr(blocks[cands[0]], "src_page", None)
                if sp is not None and abs(sp - lk.dest_page) <= 1:
                    return f"#ref-{num}", "ref"
            return None, "ref"
        fm = _FIG_TEXT_RE.match(text)
        if fm:
            num = fm.group(1)
            idx = _target_block(lk)
            if idx is not None and block_anchor_id(blocks[idx]) == f"fig-{num}":
                return f"#fig-{num}", "fig"
            cands = fig_index.get(num, [])
            if len(cands) == 1:
                return f"#fig-{num}", "fig"
            return None, "fig"
        tm = _TAB_TEXT_RE.match(text)
        if tm:
            num = tm.group(1)
            idx = _target_block(lk)
            if idx is not None and block_anchor_id(blocks[idx]) == f"tab-{num}":
                return f"#tab-{num}", "tab"
            cands = tab_index.get(num, [])
            if len(cands) == 1:
                return f"#tab-{num}", "tab"
            return None, "tab"
        # 公式引用："Eq. (5)" 文字自带语义，允许同号唯一兜底；
        # 裸 "(5)" 只信位置映射（与裸 "[12]" 同规）
        em = _EQ_NUM_TEXT_RE.match(text)
        if em:
            num = em.group(1)
            idx = _target_block(lk)
            if idx is not None and blocks[idx].kind == "equation" \
                    and block_anchor_id(blocks[idx]) == f"eq-{num}":
                return f"#eq-{num}", "eq"
            if not _EQ_NUM_BARE_RE.match(text):  # "Eq. (5)" 形态
                cands = eq_index.get(num, [])
                if len(cands) == 1:
                    return f"#eq-{num}", "eq"
            return None, "eq"
        sm_ = _SEC_TEXT_RE.match(text)
        if sm_ and re.match(r"^(?:Section|Sec|§)", text, re.I):
            num = sm_.group(1).upper()
            idx = _target_block(lk)
            if idx is not None and blocks[idx].kind == "heading":
                hm = _HEAD_NUM_RE.match(blocks[idx].content or "")
                if hm and hm.group(1).upper() == num:
                    return "#" + block_anchor_id(blocks[idx]), "sec"
            cands = head_index.get(num, [])
            if len(cands) == 1:
                return "#" + block_anchor_id(blocks[cands[0]]), "sec"
        return None, "other"

    for lk in links:
        # URI 链接先裁掉源区间首尾的括号字符（显示文字更干净，括号留在链接外）
        if lk.uri:
            while lk.c0 < lk.c1 and pages[lk.page].raw[lk.c0] in _URI_TRIM_HEAD:
                lk.c0 += 1
            while lk.c1 > lk.c0 and pages[lk.page].raw[lk.c1 - 1] in _URI_TRIM_TAIL:
                lk.c1 -= 1
            if lk.c1 - lk.c0 < 4:
                _stat("uri", False)
                continue
        # 源区间 → 所属块 + 块内偏移（字符级对齐 + 区间守卫 + 数学段跳过）
        placed: tuple[int, int, int] | None = None
        math_hit: tuple[int, int, int] | None = None  # 位置已明但落在数学段内
        want_sk = _skeletonize(pages[lk.page].raw[lk.c0:lk.c1])[0]
        for idx in aligner.by_page.get(lk.page, ()):
            b = blocks[idx]
            if b.kind not in _INJECTABLE_KINDS:
                continue
            # 文字相等是下方严格和宽松匹配的共同必要条件。先用字符串
            # 搜索淘汰不含该文字的块，避免为整页无关段落做字符对齐。
            if want_sk not in aligner.text_map(idx)[0]:
                continue
            bm = aligner.block_map(idx)
            if bm is None:
                continue
            offsets = aligner.map_span(bm, lk)
            if offsets is None:
                # 严格对齐失败：宽松档仅供脚注上标标记（$^{N}$ 数学段归一
                # 形态）特判——区间守卫照过，且必须落在数学段内
                loose = aligner.map_span(bm, lk, strict=False)
                if loose is not None:
                    o0, o1 = loose
                    if _skeletonize(b.content[o0:o1])[0] == want_sk:
                        spans = math_spans.get(idx)
                        if spans is None:
                            spans = [(m.start(), m.end())
                                     for m in _MATH_SPAN_RE.finditer(b.content)]
                            math_spans[idx] = spans
                        if any(o0 >= s and o1 <= e for s, e in spans):
                            math_hit = (idx, o0, o1)
                            break
                continue
            o0, o1 = offsets
            # 区间守卫：块内子串骨架须与链接源文字一致（防错位注入）
            sub_sk = _skeletonize(b.content[o0:o1])[0]
            if sub_sk != want_sk:
                continue
            # 数学段内不注入（脚注标记的 $^{N}$ 归一形态在解析后特判）
            spans = math_spans.get(idx)
            if spans is None:
                spans = [(m.start(), m.end())
                         for m in _MATH_SPAN_RE.finditer(b.content)]
                math_spans[idx] = spans
            if any(o0 < e and o1 > s for s, e in spans):
                math_hit = (idx, o0, o1)
                break
            placed = (idx, o0, o1)
            break
        # 目标映射 + 校验（URI 白名单兜底要看落在哪种块里）
        target, cat = _resolve(lk, blocks[placed[0]].kind if placed else None)
        if cat == "ref" and target and not allowed(target.removeprefix("#ref-")):
            target = None
        fn_whole_math = False
        fn_replacement = None
        ref_replacement = None      # 引文数学段追回的自定义替换文本
        ref_math_deferred = False   # 引文落入数学段，已挂段级待决
        if placed is None and math_hit is not None and target is not None \
                and target.startswith("fn:"):
            # 脚注标记被引擎归一为 $^{N}$ 数学段：整段替换为 [^N]
            # （上标渲染形态等价；段内文字与 label 逐字一致才动，零丢失）
            label = target[3:]
            bidx, o0, o1 = math_hit
            content = blocks[bidx].content
            for m in _MATH_SPAN_RE.finditer(content):
                if m.start() <= o0 and o1 <= m.end():
                    inner = re.fullmatch(r"\$\^\{?([^\s{}$]+)\}?\$", m.group(0))
                    if inner and inner.group(1) == label:
                        placed = (bidx, m.start(), m.end())
                        fn_whole_math = True
                    elif label.isdigit():
                        # 证据驱动剥离（forecast eq12 实测）：脚注链接注释精确
                        # 覆盖的上标数字被引擎吞进数学段尾部（f^{-4/3}² →
                        # f^{-4/32}$）。仅当：fn 目标已验证 + 落点在数学段内 +
                        # 段芯以编号+闭括号收尾 + 剥离后形态合法——才拆出
                        rest = _split_math_core(m.group(0)[1:-1], label)
                        if rest is not None:
                            placed = (bidx, m.start(), m.end())
                            fn_whole_math = True
                            fn_replacement = f"${rest}$[^{label}]"
                    break
        if target is not None and placed is not None and target.startswith("fn:") \
                and not fn_whole_math:
            # 脚注引用点：标记字符移入 label（替换式注入）。区间收缩到数字段
            # （编号脚注，矩形常把句读一并覆盖）或要求恰为符号字符；
            # 收缩后块内子串 == label，剥除 label 即还原（零丢失）
            bidx, o0, o1 = placed
            sub = blocks[bidx].content[o0:o1]
            label = target[3:]
            if label.isdigit():
                dm = re.search(r"\d+", sub)
                if dm is None or dm.group(0) != label:
                    target = None
                else:
                    o0 += dm.start()
                    o1 = o0 + len(dm.group(0))
                    placed = (bidx, o0, o1)
            elif sub != label:
                target = None  # 符号标记无法字符级对齐 → 放弃（定义保持原样）
        if placed is None and target is not None and target.startswith("fn:") \
                and target[3:].isdigit():
            # 证据驱动剥离的落点找回：标记被吞进数学尾部时它在块内对不齐
            # （等值段外），改用"对齐文本终点紧邻标记 + 数学段芯以编号收尾"
            # 双证据定位（forecast eq12 f^{-4/32} 实测形态）
            label = target[3:]
            hit = _find_swallowed_marker(lk, label, blocks, aligner)
            if hit is not None:
                bidx, m_start, m_end, rest = hit
                placed = (bidx, m_start, m_end)
                fn_whole_math = True
                fn_replacement = f"${rest}$[^{label}]"
        if placed is None and target is not None \
                and target.startswith("fn:") and target[3:].isdigit():
            # 跨边界/尾吞锚点找回（friction 篇实测：上标脚注标记被引擎归一进
            # 数学段，严格/宽松对齐落空；或 math_hit 命中但整段替换与
            # 证据驱动剥离都拆不动的形态如 $\beta^{7}$）：
            # 独立上标段 $^{N}$ / 指数尾吞两形态，页内唯一才动
            label = target[3:]
            hit = _find_standalone_sup_marker(lk, label, blocks, math_spans)
            if hit is not None:
                bidx, m_start, m_end, replacement = hit
                placed = (bidx, m_start, m_end)
                fn_whole_math = True
                fn_replacement = replacement
        if placed is None and target is not None and cat == "ref" \
                and (lk.dest_name.startswith("cite.")
                     or bool(_PUB_DEST_RE.search(lk.dest_name or ""))):
            # 上标引文兜底落位：RSC 式上标数字引文，PDF 是裸数字上标而块内
            # "[N]" 的括号是引擎归一产物，字符级对齐必然失败。此时目标已由
            # 原生 dest 确定（非编造），只需在源页候选块里找 "[N]" 的
            # 唯一出现位置落位；多义（同页多处 [N]）维持放弃
            num = target.split("-", 1)[1]
            placed = _place_unique_citation(lk, num, blocks, math_spans)
            if placed is None and lk.cluster < 0 and not lk.printed_number:
                if math_hit is not None:
                    # 上标引文被吞进数学段（guo2017 实测：$^{19, 20}$ 整段、
                    # $SIBs^{19, 20}$ 尾吞形态）。挂入段级待决，主循环后同段
                    # 链接整组判定（与簇同哲学：全有或全无，缺一维持原数学段）
                    bidx, o0, o1 = math_hit
                    spans = math_spans.get(bidx)
                    if spans is None:
                        spans = [(m.start(), m.end())
                                 for m in _MATH_SPAN_RE.finditer(
                                     blocks[bidx].content or "")]
                        math_spans[bidx] = spans
                    for s, e in spans:
                        if not (s <= o0 and o1 <= e):
                            continue
                        core = blocks[bidx].content[s:e][1:-1]
                        if _CIT_SUP_WHOLE_RE.match(core) is not None \
                                or _CIT_SUP_TAIL_RE.match(core) is not None:
                            ref_math_pending.setdefault((bidx, s, e), []).append(
                                (num, target))
                            ref_math_deferred = True
                        else:
                            # 裸数字附录形态（$f^{-4/3}2$）：脚注版同款判据剥离
                            rest = _split_math_core(core, num)
                            if rest is not None:
                                placed = (bidx, s, e)
                                ref_replacement = f"${rest}$[[{num}]]({target})"
                        break
                else:
                    # 对齐完全失败的引文版落点找回（同 _find_swallowed_marker
                    # 双证据：对齐文本终点紧邻标记 + 段芯以编号收尾）
                    hit = _find_swallowed_marker(lk, num, blocks, aligner)
                    if hit is not None:
                        bidx, m_start, m_end, rest = hit
                        placed = (bidx, m_start, m_end)
                        ref_replacement = f"${rest}$[[{num}]]({target})"
        if ref_math_deferred:
            # 引文落入数学段待决：计数随主循环后的段级整组提交判定
            continue
        if placed is not None and cat == "ref" and lk.printed_number:
            # 仅有对齐的裸数字仍可能错误命中图像占位符 Figure X1 或其他数字。
            bidx, start, end = placed
            if not _inside_citation(blocks[bidx].content, start, end, lk.printed_number):
                placed = None
        if placed is not None and cat in ("fig", "tab"):
            # 部分 PDF 的图号本身也链接回该图。给图号套上 Markdown 后，
            # renderer 无法再从图注首部识别编号，所有正文回链都会失去目标。
            bidx, start, _ = placed
            block = blocks[bidx]
            if block.kind in ("image", "table_image"):
                label = (_FIG_NUM_RE if cat == "fig" else _TAB_NUM_RE).match(block.content or "")
                if label and start < label.end() and target == f"#{cat}-{label[1]}":
                    placed = None
        if lk.cluster >= 0:
            # 簇部分矩形：暂缓提交，主循环后整组判定（全解析成功且落同一块）
            cluster_pending.setdefault(lk.cluster, []).append((placed, target, cat))
            continue
        if target is not None and placed is not None:
            # 元组定长 6 元：[o0, o1, target, cat, fn_target, replacement]
            # （编号脚注不走符号 label 落块；replacement 仅证据驱动剥离用）
            inj = [placed[1], placed[2], target, cat,
                   lk.fn_target if target.startswith("fn:") else -1,
                   fn_replacement if fn_replacement is not None else ref_replacement]
            injections.setdefault(placed[0], []).append(inj)
            _stat(cat, True)
        else:
            if lk.dest_page >= 0 and cat in ("ref", "other"):
                failed.append((lk, cat))
            _stat(cat, False)

    # 数学段内吞引文的段级整组提交：落入同一段的引文链接与簇数字令牌
    # 一一对应才整段替换为带链接的上标（全有或全无；
    # 缺号/形态非法维持原数学段，不损失信息）
    for (bidx, ms, me), pend in ref_math_pending.items():
        rep = _cit_sup_replacement(blocks[bidx].content[ms:me], pend)
        ok = rep is not None
        if ok:
            injections.setdefault(bidx, []).append(
                [ms, me, pend[0][1], "ref", -1, rep])
            for _n, t in pend:
                if t.startswith("#"):
                    result.anchors.add(t[1:])
        for _n, _t in pend:
            _stat("ref", ok)

    # 簇整组提交：任一成员未解析/未落块、或成员散落不同块 → 整组放弃
    # （部分矩形本就过不了单条校验，放弃即维持原纯文本，不损失信息）
    for _gid, items in cluster_pending.items():
        idxs = {p[0] for p, t, _c in items if p is not None and t is not None}
        ok = (len(idxs) == 1
              and all(p is not None and t is not None for p, t, _c in items))
        for p, t, cat in items:
            if ok:
                injections.setdefault(p[0], []).append([p[1], p[2], t, cat])
            _stat(cat, ok)

    _verified_citations(failed, pages, blocks, aligner, ref_index, injections, allowed, result)
    _verified_superscripts(failed, pages, blocks, aligner, ref_index, injections, allowed, result)
    if failed and not ref_index:
        from author_year import bind_author_year
        bind_author_year(failed, pages, blocks, aligner, injections, result)

    # 应用注入：同块多区间按偏移倒序逐个拼接，互不干扰。
    # 先就地合并同目标的相邻区间（跨行链接常被拆成多个矩形，如
    # "arXiv:xxx [astro-" + "ph.CO]"，合并后显示文字方括号恢复平衡）；
    # 合并后仍不平衡的放弃（不平衡括号会破坏 Markdown 链接语法与 A/B 剥离）。
    # fn: 目标是脚注引用点——标记字符替换为 [^label]（不包链接语法）
    for idx, spans in injections.items():
        b = blocks[idx]
        merged: list[list] = []
        for inj in sorted(spans, key=lambda x: (x[0], x[1], x[2])):
            o0, o1, target = inj[0], inj[1], inj[2]
            if merged and merged[-1][2] == target and merged[-1][1] == o0 \
                    and not target.startswith("fn:") \
                    and (len(inj) < 6 or inj[5] is None) \
                    and (len(merged[-1]) < 6 or merged[-1][5] is None):
                merged[-1][1] = o1  # 紧邻同目标：延伸前一区间
            else:
                merged.append(inj)
        content = b.content
        last_start = len(content) + 1
        for inj in reversed(merged):
            o0, o1, target, cat = inj[0], inj[1], inj[2], inj[3]
            if o1 > last_start or not _brackets_balanced(content[o0:o1]):
                # 区间重叠（异常矩形）或括号不平衡：保守放弃，修正统计
                result.injected -= 1
                result.dropped += 1
                slot = result.stats.get(cat)
                if slot:
                    slot[0] -= 1
                    slot[1] += 1
                continue
            if len(inj) > 5 and inj[5] is not None:
                # 证据驱动替换（脚注剥离 / 数学段内吞引文追回）：自定义替换文本
                # （如 "$f^{-4/3}$[^2]" / "$SIBs$<sup>[19](#ref-19), [20](#ref-20)</sup>"）
                content = content[:o0] + inj[5] + content[o1:]
            elif target.startswith("fn:"):
                content = content[:o0] + "[^" + target[3:] + "]" + content[o1:]
            else:
                content = content[:o0] + "[" + content[o0:o1] + "](" + target + ")" + content[o1:]
            if target.startswith("fn:") and len(inj) > 4 and not target[3:].isdigit():
                # 符号脚注：引用点真正写入才把定义段标成同号 label（防孤儿）
                blocks[inj[4]].note_label = target[3:]
            last_start = o0
            if target.startswith("#"):
                result.anchors.add(target[1:])
        b.content = content
    return result
