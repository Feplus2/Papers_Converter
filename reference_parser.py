"""P2.1 参考文献条目结构化（转换期）——产出 references.json。

施工依据：SageRead 仓库 docs/paper-link-rebuild-plan.md 的 P2.1 与关键澄清。
参考文献区的结构锚定在 content_processor 已完成（reference 块），本模块：

1. 规则预切分：reference 块 → 条目列表。行首编号与相邻编号互证，容忍缺号和
   双栏错序；块内的点号/裸编号须连号，防页码、卷号被误当新条目。
   编号解析复用 link_extractor._REF_NUM_RE——references.json 的 n 与
   paper.md 的 #ref-N 锚点同源，阅读器据此把卡片对上条目。
2. 辅助模型批量提取字段（禁思考，JSON 数组）：{n, raw, title, authors[],
   year, venue, doi?}；条目数与规则切分差 >20% 或任何失败 → 整段降级为
   规则切分（title 留空，year 用正则尽力而为），不阻塞转换。
3. DOI 确定性正则层（10\\.\\d{4,9}/\\S+ 从 raw 提取）与 LLM 结果互校，
   冲突以正则为准；LLM 给出的 doi 也要过同一正则形态校验（防幻觉）。
4. references.json 与 paper.md 共用切分结果和编号。无参考文献区时不产文件。
"""

import json
import logging
import re
import tempfile
import unicodedata
from collections import Counter
from copy import copy
from pathlib import Path

import config
import llm_thinking
from conversion_audit import record
from link_extractor import _REF_NUM_RE

logger = logging.getLogger(__name__)

# 块内候选比块首更保守：点号/裸编号只接受句末或换行后的连续编号。
_INLINE_MARK_RE = re.compile(
    r"\[(\d{1,4})\]\.?\s*|(?:(?<=\.\s)|(?<=\n))"
    r"(?:\((\d{1,4})\)|(\d{1,4})[.)]|(\d{1,4}))\s+")
_AUTHOR_PREFIX_RE = re.compile(
    r"""(?:["'“‘]|\((?!\d)|[a-z][.)]|(?:de|da|du|del|van|von|der|dos|di|le|la)\s|https?://)""")
# DOI 确定性正则层（字符集明确，零幻觉）；尾部标点不在 DOI 内
_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"'<>\[\]]+")
_DOI_FULL_RE = re.compile(r"^10\.\d{4,9}/\S+$")
_DOI_TAIL = ".,;:"
# arXiv 编号确定性正则层（新式 2011.12414 / 旧式 hep-th/0204074，
# 可带子类 astro-ph.CO；版本号 vN 不收——canonical 匹配用裸号）
_ARXIV_NEW_RE = re.compile(r"arXiv:\s*(\d{4}\.\d{4,5})(?:v\d+)?", re.I)
_ARXIV_OLD_RE = re.compile(r"arXiv:\s*([a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?", re.I)
# 规则降级模式的年份提取（1990-2099 的独立四位数）
_YEAR_RE = re.compile(r"(?<![\d./])((?:19|20)\d{2})(?!\d)")

_LLM_CHUNK = 30        # 每次调用的条目数
_LLM_RAW_TRUNC = 600   # 送 LLM 的单条 raw 截断（超长条目罕见）


def extract_doi(raw: str) -> str | None:
    """从条目原文确定性提取 DOI（尾部标点剥离；右括号按配对深度剥离，
    保留 DOI 自带的平衡括号如 10.1016/0550-3213(85)90022-7）。"""
    m = _DOI_RE.search(raw or "")
    if not m:
        return None
    doi = m.group(0).rstrip(_DOI_TAIL)
    while doi.endswith(")") and doi.count(")") > doi.count("("):
        doi = doi[:-1]
    return doi or None


def extract_arxiv(raw: str) -> str | None:
    """从条目原文确定性提取 arXiv 编号（新式 2011.12414 优先，
    旧式 hep-th/0204074 兜底；版本号 vN 不收）。"""
    m = _ARXIV_NEW_RE.search(raw or "")
    if m:
        return m.group(1)
    m = _ARXIV_OLD_RE.search(raw or "")
    return m.group(1) if m else None


def _clean_title(title, raw: str) -> str | None:
    """title 卫生：剥 [N]/N. 枚举前缀；arXiv 括号段及其后一切截掉（标识符
    不是标题的一部分）；剥完为空、或与 raw 复读一致 → None（宁缺毋滥，
    绝不把整条 raw 塞进 title）。"""
    t = re.sub(r"\s+", " ", str(title or "")).strip()
    if not t:
        return None
    t = re.sub(r"^\s*(?:\[\d{1,4}\]\.?|\(\d{1,4}\)|\d{1,4}[.)])\s+", "", t)
    t = re.split(r"\[\s*arXiv\s*:", t, flags=re.I)[0]         # [arXiv:...] 截断
    t = t.strip().strip('"').strip()
    t = t.rstrip(".,;:[]() \t\"'")
    if len(t) < 4:
        return None
    # raw 复读判定：raw 过同款前缀/尾部清洗后仍一致 → 不是真标题
    r = re.sub(r"\s+", " ", raw).strip()
    r = re.sub(r"^\s*(?:\[\d{1,4}\]\.?|\(\d{1,4}\)|\d{1,4}[.)])\s+", "", r)
    r = re.split(r"\[\s*arXiv\s*:", r, flags=re.I)[0].strip().rstrip(".,;:[]() \t\"'")
    if t == r:
        return None
    return t


def _looks_like_author(text: str) -> bool:
    """兼容带重音的首字母、中文姓名、姓氏前缀、子条目 a) 及 URL。"""
    text = text.lstrip()
    return bool(text) and (text[0].isupper() or "\u3400" <= text[0] <= "\u9fff"
                           or _AUTHOR_PREFIX_RE.match(text) is not None)


def author_year_start(text):
    """首姓、名字缩写和年份同时存在。长作者表的年份常在第 100 个字符之后。"""
    return re.match(r"^([^\W\d_][^\d,;()\n]{0,55}),\s*[A-Z]\..{0,280}?\(((?:19|20)\d\d[a-z]?)\)", text)


def _comparison_key(text: str) -> str:
    """仅供原文比对，写回仍用 PDF 字符。"""
    return "".join(c for c in unicodedata.normalize("NFKD", text).casefold() if c.isalnum())


def _native_gap(text, left, right, lo, hi, style, *, inspect_damage=False):
    """要求同页、同款、唯一、顺序连续，左侧整条和右侧作者前缀都能和 OCR 对上。"""
    marks = [m for m in re.finditer(_REF_NUM_RE.pattern, text, re.M)
             if m.lastindex == style]
    selected = [m for m in marks if lo <= int(m[style]) <= hi]
    if [int(m[style]) for m in selected] != list(range(lo, hi + 1)):
        return []
    if marks.index(selected[-1]) - marks.index(selected[0]) != hi - lo:
        return []
    start, second, end = selected[0], selected[1], selected[-1]
    left_key = _comparison_key(left)
    if len(left_key) < 16 or _comparison_key(text[start.start():second.start()]) != left_key:
        return []
    prefix = _comparison_key(_REF_NUM_RE.sub("", right))[:16]
    if len(prefix) != 16 or not _comparison_key(text[end.end():]).startswith(prefix):
        return []
    raw = []
    for m, nxt in zip(selected[1:], selected[2:]):
        entry = " ".join(text[m.start():nxt.start()].split())
        if not (30 <= len(entry) <= 1800 and _looks_like_author(text[m.end():nxt.start()])
                and re.search(r"\b(?:1[5-9]|20)\d{2}\b", entry)
                and not re.search(r"[<>]", entry)
                and (inspect_damage or not re.search(r"[\x00-\x1f\ufffd]", entry))):
            return []
        raw.append(entry)
    return raw


def _reunite_formula(raw, left, eq, right):
    """文献标题内的化学式被独立识别。只接受原条目中唯一、含小数点与运算符的完整匹配。"""
    boxes = [b.source_parts[0].get("bbox") if getattr(b, "source_parts", None) else None
             for b in (left, eq, right)]
    if not all(boxes):
        return None
    before, box, after = boxes
    if not (before[3] <= box[1] < box[3] <= after[1]
            and max(before[0], after[0]) <= box[0] < box[2] <= min(before[2], after[2])):
        return None
    tex = eq.content.strip()
    if not (tex.startswith("$$") and tex.endswith("$$")):
        return None
    tex = tex[2:-2].strip()
    if tex.count(r"\mathrm") < 2 or not re.search(r"_\s*\{", tex):
        return None
    simple = re.sub(r"\\(?:mathrm|left|right)\b", "", tex)
    simple = re.sub(r"[\s_{}]", "", simple)
    if len(simple) < 10 or not re.fullmatch(r"[A-Za-z0-9.\[\]()+-]+", simple):
        return None
    native = raw.translate(str.maketrans("–−", "--"))
    if native.count(simple) != 1:
        return None
    pos = native.index(simple)
    if (pos == 0 or (native[pos-1].isalnum() or native[pos+len(simple):pos+len(simple)+1].isalnum())
            or tex.count("{") != tex.count("}")):
        return None
    # 写回原式，公式内容与符号不重排，只将行间分隔变为行内分隔。
    return raw[:pos] + "$" + tex + "$" + raw[pos+len(simple):]


def _restore_gaps(blocks: list, source_pdf: Path, audit=None) -> list:
    """只补同页漏掉的一两条。保护脚注、异页及无法逐字核对的残段。"""
    numbered = [(i, int(m[m.lastindex]), m.lastindex) for i, b in enumerate(blocks)
                if b.kind == "reference" and (m := _REF_NUM_RE.match(b.content or ""))]
    counts = Counter(n for _, n, _ in numbered)
    gaps = [(i, j, lo, hi, style) for (i, lo, style), (j, hi, other)
            in zip(numbered, numbered[1:])
            if style == other and hi - lo in (2, 3) and counts[lo] == counts[hi] == 1
            and not any(counts[n] for n in range(lo + 1, hi))
            and blocks[i].src_page is not None and blocks[i].src_page == blocks[j].src_page
            and (all(b.kind == "reference" and b.src_page == blocks[i].src_page
                     for b in blocks[i+1:j])
                 or (hi == lo+2 and j == i+2 and blocks[i+1].kind == "equation"
                     and blocks[i+1].src_page == blocks[i].src_page))]
    if not gaps:
        return blocks
    import fitz

    result = list(blocks)
    pages = {}
    with fitz.open(source_pdf) as doc:
        # 倒序替换，后面的插入不影响前面的位置。
        for i, j, lo, hi, style in reversed(gaps):
            page = blocks[i].src_page
            if not 0 <= page < len(doc):
                continue
            if page not in pages:
                pages[page] = doc[page].get_text()
            raw = _native_gap(pages[page], blocks[i].content, blocks[j].content, lo, hi, style)
            equation = j == i+2 and blocks[i+1].kind == "equation"
            tail = _comparison_key(" ".join(b.content for b in blocks[i+1:j]))
            if not raw:
                # 原页有损坏字形时，不能把已证实属于缺号的残尾黏进上一条。
                if not equation and j == i+2 and hi == lo+2 and len(tail) >= 20:
                    suspect = _native_gap(pages[page], blocks[i].content, blocks[j].content, lo, hi,
                                          style, inspect_damage=True)
                    if suspect and _comparison_key(suspect[0]).endswith(tail):
                        fragment = copy(blocks[i+1])
                        fragment.unconfirmed_tail = True
                        result[i+1] = fragment
                        record(audit, "reference.damaged_text", page=page+1, number=lo+1)
                continue
            if equation:
                value = _reunite_formula(raw[0], blocks[i], blocks[i+1], blocks[j])
                if not value:
                    continue
                raw = [value]
            elif j > i + 1 and (len(tail) < 20 or not _comparison_key(raw[-1]).endswith(tail)):
                continue
            # PDF 的脚注、段落可能就是 OCR 错分的同一条，不能再插一份。
            if any(b.src_page == page and b.kind != "reference"
                   and (m := _REF_NUM_RE.match(b.content or "")) and lo < int(m[m.lastindex]) < hi
                   for b in blocks):
                continue
            additions = []
            for text in raw:
                part = copy(blocks[i])
                part.content = text
                part.bbox = None
                part.source_parts = [{"page": page + 1, "role": "native_reference"}]
                if equation:
                    part.source_parts.extend(blocks[i+1].source_parts)
                additions.append(part)
            result[i+1:j] = additions
            record(audit, "reference.formula" if equation else "reference.gap", changed=True,
                   page=page+1, numbers=list(range(lo+1, hi)))
            logger.info("  PDF 第 %d 页文字层补齐参考文献 %s", page+1, list(range(lo+1, hi)))
    return result


def structure_references(blocks: list, source_pdf: Path | None = None, *, audit=None) -> tuple[list, list[dict]]:
    """同时生成可逐条挂锚的块序列和条目列表。仅拆粘连条目，保留源页和原文顺序。"""
    refs = [(b, b.content.strip()) for b in blocks if b.kind == "reference" and b.content]
    starts = [_REF_NUM_RE.match(t) for _, t in refs]
    # 点号/裸编号缺一条不能让余下数百条失联。同款编号在其他块首有相邻号
    # 才允许重新接上；孤立的页码、年份等仍并入上一条。
    seen_starts = {(m.lastindex, int(m[m.lastindex])) for m in starts if m}
    entries: list[dict] = []
    replacements = {}
    last, last_style = 0, None
    for (block, text), start in zip(refs, starts):
        marks = []
        if start:
            style = start.lastindex
            n = int(start[style])
            adjacent = (style, n-1) in seen_starts or (style, n+1) in seen_starts
            isolated_gap = (style, n-2) in seen_starts and (style, n+2) in seen_starts
            author = _looks_like_author(text[start.end():])
            # (2020) 是 APA 年份的常见形态。双侧连号时容忍 OCR 把姓氏首字母写成小写。
            surrounded = (style, n-1) in seen_starts and (style, n+1) in seen_starts
            if (author and (style == 1 or n == last + 1 or
                            (n < 1900 and (style == 2 or adjacent or isolated_gap)))
                    or (n < 1900 and surrounded and text[start.end():].strip())):
                marks.append((0, n))
                last, last_style = n, style
        for m in _INLINE_MARK_RE.finditer(text):
            if m.start() == 0 or not _looks_like_author(text[m.end():]):
                continue
            n = int(m[m.lastindex])
            # 不能把期刊卷号当条目，如 "[8] ... J. Chem. 9 (2018) 676–682."
            if (m[1] or (n == last + 1 and last_style == m.lastindex)) and (
                    m.lastindex, n) not in seen_starts:
                marks.append((m.start(), n))
                last, last_style = n, m.lastindex
        # 一块以续行开头、块内又有新条目时，前缀也必须保留。
        prefix = text[:marks[0][0]].strip() if marks else text
        if prefix:
            if entries and not getattr(block, "unconfirmed_tail", False):
                entries[-1]["raw"] += " " + prefix
            else:
                entries.append({"n": None, "raw": prefix})
        pieces = [prefix] if prefix else []
        for k, (pos, n) in enumerate(marks):
            end = marks[k+1][0] if k+1 < len(marks) else len(text)
            raw = text[pos:end].strip()
            pieces.append(raw)
            entries.append({"n": n, "raw": raw})
        if len(pieces) > 1:
            replacements[id(block)] = []
            for piece in pieces:
                part = copy(block)
                part.content = piece
                replacements[id(block)].append(part)
    # 精确去重（末页重复文献列表等版面伪影：同 n 同文只留第一份）
    seen = set()
    deduped = []
    for e in entries:
        key = (e["n"], e["raw"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(e)
    # 作者-年份制（APA 等）整条目无编号：一个编号起点都没找到时，
    # 每个 reference 块即一条（madler2001 实测），n=None 由阅读器按位置对齐。
    # 续行判定：没有年份的短残段（如 "Wiley."）并入上一条。长作者表另核姓和缩写。
    if deduped and not any(e["n"] is not None for e in deduped):
        deduped = []
        for b in blocks:
            if b.kind != "reference":
                continue
            text = (b.content or "").strip()
            if len(text) < 6:
                continue
            if deduped and not (re.search(r"^.{0,100}\((?:19|20)\d{2}[a-z]?\)", text)
                                or author_year_start(text)):
                deduped[-1]["raw"] += " " + text
            else:
                deduped.append({"n": None, "raw": text})
    if replacements:
        blocks = [part for b in blocks for part in replacements.get(id(b), [b])]
    if source_pdf:
        try:
            restored = _restore_gaps(blocks, source_pdf, audit)
            if restored != blocks:
                return structure_references(restored, audit=audit)
        except Exception as exc:
            logger.warning("  原文核对失败，保留 OCR 参考文献: %s", exc)
    if audit is not None:
        nums = [e["n"] for e in deduped if e["n"] is not None]
        unique = Counter(nums)
        audit["references"] = {"entries": len(deduped), "numbered": len(nums), "unique": len(unique)}
        repeated = sorted(n for n, count in unique.items() if count > 1)
        if repeated:
            record(audit, "reference.repeated", numbers=repeated)
        if len(unique) >= 5 and max(unique)-min(unique) <= len(unique)+50:
            gaps = [n for n in range(min(unique), max(unique)) if n not in unique]
            if gaps:
                record(audit, "reference.missing", numbers=gaps)
        for a, b in zip(nums, nums[1:]):
            if a > b and not any(v["code"] == "reference.inversion" and v["numbers"] == [a, b]
                                 for v in audit["review"]):
                record(audit, "reference.restart" if b == 1 else "reference.inversion", numbers=[a, b])
    return blocks, deduped


def split_reference_entries(blocks: list) -> list[dict]:
    """只取条目列表，调用者原有的块不变。"""
    return structure_references(blocks)[1]


# ============================================================
# LLM 批量字段提取（禁思考；任何失败 → None，调用方整段降级）
# ============================================================

_PROMPT = """你是文献条目解析器。把下列论文参考文献条目逐条解析，返回严格 JSON 数组
（不要 markdown 代码块、不要解释），每条：
{"n": 条目编号(整数,照抄输入), "title": "文献标题", "authors": ["作者1", "作者2"],
"year": 发表年份(整数), "venue": "期刊/会议名", "doi": "10.xxxx/... 或 null"}
规则：title/authors/year/venue 从条目原文提取，不确定给 null/空数组，禁止编造；
authors 保留原文缩写形态即可；doi 只给条目里明确出现的。

条目：
%s"""


def _llm_extract(entries: list[dict], use_llm: bool) -> list[dict] | None:
    """辅助模型批量提取字段。失败/异常/非 JSON → None（整段降级规则切分）。"""
    if not use_llm or not config.DEEPSEEK_API_KEY:
        return None
    try:
        from openai import OpenAI
    except ImportError:
        return None
    client = OpenAI(api_key=config.DEEPSEEK_API_KEY,
                    base_url=config.DEEPSEEK_BASE_URL)
    items: list[dict] = []
    try:
        for i in range(0, len(entries), _LLM_CHUNK):
            chunk = entries[i:i + _LLM_CHUNK]
            listing = json.dumps(
                [{"n": e["n"], "raw": e["raw"][:_LLM_RAW_TRUNC]} for e in chunk],
                ensure_ascii=False)
            # 空响应/非 JSON 响应重试一次（martins2000 实测 LLM 偶发空回
            # "Expecting value: line 1 column 1"），再失败才干净降级
            data = None
            for attempt in range(2):
                resp = llm_thinking.chat_create(
                    client,
                    model=config.DEEPSEEK_MODEL,
                    messages=[
                        {"role": "system",
                         "content": "你是文献条目解析器。只返回 JSON 数组。"},
                        {"role": "user", "content": _PROMPT % listing},
                    ],
                    temperature=0.0,
                    max_tokens=4096,
                )
                content = (resp.choices[0].message.content or "").strip()
                content = re.sub(r"^```(?:json)?\s*", "", content)
                content = re.sub(r"\s*```$", "", content)
                try:
                    data = json.loads(content)
                except json.JSONDecodeError:
                    try:
                        data = json.loads(
                            re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", content))
                    except json.JSONDecodeError:
                        data = None
                if isinstance(data, list):
                    break
                if attempt == 0:
                    logger.warning("  参考文献 LLM 返回空/非 JSON，重试一次")
            if not isinstance(data, list):
                return None
            items.extend(x for x in data if isinstance(x, dict))
    except Exception as e:
        logger.warning(f"  参考文献 LLM 提取失败（降级规则切分）: {e}")
        return None
    return items


def _san_year(v) -> int | None:
    try:
        y = int(str(v).strip())
        return y if 1900 <= y <= 2099 else None
    except (TypeError, ValueError):
        return None


def _san_authors(v) -> list:
    if not isinstance(v, list):
        return []
    return [str(a).strip() for a in v if str(a).strip()][:30]


def build_references(entries: list[dict], use_llm: bool = True) -> tuple[list[dict], str]:
    """规则切分 + LLM 字段 + DOI 正则互校。返回 (条目列表, source)。

    source: "llm"（LLM 提取成功）/ "rule"（降级：title 留空，其余尽力而为）。
    """
    items = _llm_extract(entries, use_llm=True) if use_llm else None
    source = "llm"
    if not items or abs(len(items) - len(entries)) > max(2, 0.2 * len(entries)):
        if items is not None:
            logger.warning(
                f"  参考文献 LLM 有效条目数 {len(items)} 与规则切分 {len(entries)} 不匹配"
                "（整段降级规则切分）")
        items = None
        source = "rule"
    by_n: dict[int, dict] = {}
    unnum_items: list[dict] = []  # n 不可解析的 LLM 条目（与无编号规则条目按序配对）
    if items:
        for it in items:
            try:
                n = int(str(it.get("n")).strip())
            except (TypeError, ValueError):
                unnum_items.append(it)
                continue
            by_n.setdefault(n, it)
    # 全无编号列表（APA 作者-年份制）：LLM 常自作主张补 1..k 编号而非照抄 null，
    # 此时按位置配对（madler2001 实测）
    all_unnum = bool(entries) and all(e["n"] is None for e in entries)

    out = []
    unnum_pos = 0
    for i, e in enumerate(entries):
        raw = e["raw"]
        it = None
        if items:
            if all_unnum:
                it = items[i] if i < len(items) else None
            elif e["n"] is not None:
                it = by_n.get(e["n"])
            elif unnum_pos < len(unnum_items):
                it = unnum_items[unnum_pos]
                unnum_pos += 1
        if it is not None:
            # title 卫生：剥枚举前缀、截 arXiv 括号段、禁 raw 复读（抽不出 → None）
            title = _clean_title(it.get("title"), raw)
            authors = _san_authors(it.get("authors"))
            year = _san_year(it.get("year"))
            venue = str(it.get("venue") or "").strip() or None
            doi = it.get("doi")
            doi = str(doi).strip() if doi else None
            # LLM 的 doi 也要过正则形态校验（防幻觉），不过形态即弃
            if doi and not _DOI_FULL_RE.match(doi):
                doi = None
        else:
            # 降级规则切分：title 抽不出就置 None，绝不把整条 raw 塞进去
            title, authors, venue, doi = None, [], None, None
            m = _YEAR_RE.search(raw)
            year = int(m.group(1)) if m else None
        # DOI 确定性正则层：与 LLM 互校，冲突以正则为准（含 LLM 缺失时补齐）
        doi_re = extract_doi(raw)
        if doi_re:
            doi = doi_re
        # arXiv 编号确定性正则层（LLM 不参与此字段，正则零幻觉直取）
        arxiv_id = extract_arxiv(raw)
        out.append({"n": e["n"], "raw": raw, "title": title, "authors": authors,
                    "year": year, "venue": venue, "doi": doi,
                    "arxiv_id": arxiv_id})
    return out, source


def prepare_references(blocks: list, use_llm: bool = True) -> dict | None:
    """切分+提取参考文献条目，返回 references.json 的 payload；无文献区 → None。

    须在链接注入之前调用（raw 取未注入链接语法的净文本）。
    """
    return references_payload(split_reference_entries(blocks), use_llm)


def references_payload(entries: list[dict], use_llm: bool = True) -> dict | None:
    """复用锚点阶段的切分结果，避免两次切分。"""
    if not entries:
        return None
    refs, source = build_references(entries, use_llm=use_llm)
    return {"version": 1, "source": source, "count": len(refs),
            "references": refs}


def dump_references(payload: dict, paper_dir: Path) -> Path:
    """references.json 落盘（与 paper.md 同级，纯增量产物）。"""
    path = Path(paper_dir) / "references.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8", newline="\n")
    return path


def enrich_selected_references(paper_dir: Path) -> None:
    """仅补全 PDF 最终稿。失败时原规则文件仍可读，不能让字段提取改动条目身份。"""
    path = paper_dir / "references.json"
    try:
        payload = json.loads(path.read_text("utf-8"))
        rows = payload["references"]
        if payload.get("source") != "rule" or not rows or len(rows) != payload.get("count"):
            return
        entries = [{"n": row["n"], "raw": row["raw"]} for row in rows]
        enriched, source = build_references(entries, use_llm=True)
        if source != "llm":
            return
        if [{"n": r["n"], "raw": r["raw"]} for r in enriched] != entries:
            logger.warning("  参考文献补全结果与原条目不一致，保留规则字段")
            return
        updated = []
        for original, item in zip(rows, enriched):
            fields = {k: item[k] for k in ("title", "authors", "year", "venue", "doi")
                      if item.get(k)}
            updated.append({**original, **fields})
        with tempfile.TemporaryDirectory(dir=paper_dir, prefix=".refs-") as tmp:
            draft = dump_references({**payload, "source": source, "references": updated}, Path(tmp))
            draft.replace(path)
        logger.info(f"  最终稿参考文献字段已补全: {len(updated)} 条")
    except Exception as exc:
        logger.warning(f"  最终稿参考文献补全失败，保留规则文件: {exc}")
