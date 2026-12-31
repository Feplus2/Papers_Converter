"""JATS / Elsevier 文内关系。先记录源 ID，等实际输出目标到齐后再生成链接。"""
from collections import Counter, defaultdict
from dataclasses import dataclass
from html import escape
import re
from urllib.parse import quote, urlsplit

INTERNAL = {"xref", "cross-ref", "cross-refs"}
EXTERNAL = {"ext-link", "inter-ref", "uri"}
KINDS = {"bibr": "ref", "fig": "fig", "scheme": "fig", "table": "tab",
         "disp-formula": "eq", "formula": "eq", "sec": "sec", "app": "sec",
         "fn": "fn", "table-fn": "fn"}
# U+FFFF 在 XML 1.0 输入中非法。只在内存中表示尚未解析的引用，不落盘。
_TOKEN = re.compile(r"\uffff(\d+)\uffff")
_NUM = re.compile(r"[\[(]?(\d{1,5})[\]).]?")
_SERIES = re.compile(r"[\d\[\]()\s.,;–—\-，、]+")
_XML_ID = "{http://www.w3.org/XML/1998/namespace}id"


def source_id(el):
    return (el.get("id") or el.get(_XML_ID) or "").strip()


def _text(el):
    return " ".join("".join(el.itertext()).split())


def _ids(el):
    return (el.get("rid") or el.get("refid") or el.get("refids") or "").strip().split()


def _href(href):
    if re.search(r"[\x00-\x20\\<>\"\x60]", href):
        return None
    try:
        url = urlsplit(href)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
            return None
        _ = url.port
    except ValueError:
        return None
    return quote(href, safe=":/?&=#%+,-._~;!@")


def _markdown(text):
    return re.sub(r"([\\\[\]])", r"\\\1", text).replace("<", "&lt;").replace(">", "&gt;")


@dataclass
class Target:
    element: object
    block: dict
    kind: str
    number: str | None
    anchor: str = ""


class Relations:
    def __init__(self, root):
        self.counts = Counter(source_id(el) for el in root.iter() if source_id(el))
        self.reference_lists = sum(el.tag in ("ref-list", "bibliography") for el in root.iter())
        self.targets = []
        self.by_id = {}
        self.by_label = defaultdict(list)
        self.pending = []
        self.review = []
        self.kept = []
        self.stats = Counter()

    def defer(self, el, href=""):
        self.pending.append((el, href))
        return f"\uffff{len(self.pending)-1}\uffff"

    def register(self, el, block, kind, number=None):
        if kind != "ref":
            label = el.find("label")
            raw = _text(label) if label is not None else ""
            match = re.fullmatch(r"(?:Fig(?:ure)?\.?|Scheme|Table|Eq\.?)?\s*\(?(\d+(?:\.\d+)*)[.)]?",
                                 raw, re.I)
            number = match[1] if match else None
        self.targets.append(Target(el, block, kind, str(number) if number is not None else None))

    def references(self, bindings, blocks):
        # 有的出版档完全没有 label，以一组能独立互证的数字 xref 判断是否采用列表序号。
        # 作者年、重号或顺序冲突不伪造卡片编号。原始标签与内部跳转 ID 独立。
        observed = defaultdict(set)
        known = {source_id(el) for el, _ in bindings}
        mixed = False
        for el, _ in self.pending:
            ids = _ids(el)
            match = _NUM.fullmatch(_text(el))
            if not known.intersection(ids):
                continue
            if match and len(ids) == 1 and el.get("ref-type") in (None, "bibr"):
                observed[ids[0]].add(int(match[1]))
            else:
                mixed = True
        order = [(i, observed[source_id(el)]) for i, (el, _) in enumerate(bindings, 1)
                 if source_id(el) in observed]
        ordinal = (not mixed and self.reference_lists == 1 and len(order) >= 2
                   and all(nums == {i} for i, nums in order)
                   and all(el.find("label") is None and self.counts[source_id(el)] == 1
                           for el, _ in bindings))
        if ordinal:
            self.stats["ordinal_groups"] += 1
        numbers = Counter(item["n"] for _, item in bindings if item["n"] is not None)
        for i, (el, item) in enumerate(bindings, 1):
            number = item["n"]
            if ordinal:
                item["n"] = number = i
                item["raw"] = f'[{i}] {item["raw"]}'
            elif number is not None and numbers[number] != 1:
                self.review.append(dict(code="xml.duplicate_number", number=number, source_id=source_id(el)))
                item["n"] = None
            block = {"type": "ref_text", "text": item["raw"], "page_idx": 0}
            blocks.append(block)
            self.register(el, block, "ref", number)

    def _prepare(self):
        for target in self.targets:
            if target.number is not None:
                self.by_label[target.kind, target.number].append(target)
        index = Counter()
        for target in self.targets:
            kind, number = target.kind, target.number
            index[kind] += 1
            sid = source_id(target.element)
            if sid and self.counts[sid] == 1:
                self.by_id[sid] = target
            if kind in ("fig", "tab", "ref", "eq") and number and len(self.by_label[kind, number]) == 1:
                target.anchor = f"{kind}-{number}"
            else:
                target.anchor = f"{kind}-xml-{index[kind]}"
            if kind in ("ref", "tab", "fig"):
                target.block["xml_anchor"] = target.anchor

    def _find(self, sid, kind):
        if self.counts[sid] > 1:
            return None, "duplicate_id"
        target = self.by_id.get(sid)
        if target:
            if kind and kind != target.kind:
                return None, "wrong_type"
            return target, ""
        # 兼容只有 Figure 1 标签、没有 id 的旧图。严格同型同号且目标唯一，单列推断。
        m = re.fullmatch(r"(fig|tab)(?:ure|le)?(\d+)", sid, re.I)
        if m and kind == m[1].lower() and not self.counts[sid]:
            options = self.by_label[kind, m[2]]
            if len(options) == 1 and not source_id(options[0].element):
                return options[0], "label"
        return None, "missing_target"

    def _resolve(self, el, href, html):
        shown = _text(el)
        ids = _ids(el)
        rt = el.get("ref-type")
        kind = KINDS.get(rt)
        plain = escape if html else _markdown

        def reject(reason):
            self.review.append(dict(code="xml." + reason, ids=ids, type=rt, text=shown[:120]))
            if kind == "ref" and re.fullmatch(r"\d+[\d,;\s–—-]*", shown):
                return f"[{shown}]"
            return plain(shown)

        def link(text, destination):
            if html:
                return f'<a href="{escape(destination, quote=True)}">{escape(text)}</a>'
            return f"[{_markdown(text)}]({destination})"

        if el.tag in EXTERNAL:
            dest = _href(href or shown)
            if not dest:
                return reject("invalid_external")
            self.stats["external"] += 1
            return link(shown or href, dest)
        if not ids or not shown:
            return reject("missing_id" if not ids else "missing_text")
        if rt and not kind:
            return reject("unsupported_type")
        if any(_ids(c) and _ids(c) != ids for c in el.iter() if c.tag in INTERNAL):
            return reject("nested_conflict")
        targets = []
        for sid in ids:
            target, reason = self._find(sid, kind)
            if not target:
                return reject(reason)
            kind = target.kind
            targets.append((sid, target, reason or "id"))
        if len(set(ids)) != len(ids):
            return reject("ambiguous_group")

        def internal(idx, text):
            sid, target, via = targets[idx]
            target.block["xml_anchor"] = target.anchor
            self.kept.append({"id": sid, "target": target.anchor, "via": via,
                              "location": "table" if html else "text"})
            self.stats[kind] += 1
            return link(text, "#" + target.anchor)

        if kind == "ref" and _SERIES.fullmatch(shown):
            marks = list(re.finditer(r"\d+", shown))
            if len(marks) != len(targets):
                return reject("ambiguous_group")
            if (len(targets) == 1 and targets[0][1].number is None
                    and targets[0][1].element.find("label") is None):
                # 唯一、明示的 ID 仍可跳转。没有足够证据时不为整表制造编号。
                return internal(0, shown)
            if any(target.number != str(int(m[0])) for (_, target, _), m in zip(targets, marks)):
                return reject("label_conflict")
            pieces, start = [], 0
            for i, m in enumerate(marks):
                pieces.extend((plain(shown[start:m.start()]), internal(i, m[0])))
                start = m.end()
            return "".join(pieces) + plain(shown[start:])
        if len(targets) != 1:
            return reject("ambiguous_group")
        target = targets[0][1]
        if kind in ("fig", "tab", "eq", "sec", "fn") and target.number:
            nums = re.findall(r"\d+(?:\.\d+)*", shown)
            if nums and set(nums) != {target.number}:
                return reject("label_conflict")
        if kind == "ref" and re.fullmatch(r"\[?\d+[a-z]\]?", shown, re.I):
            return reject("label_conflict")
        return internal(0, shown)

    def finish(self, blocks):
        self._prepare()
        def render(s, html):
            return _TOKEN.sub(lambda m: self._resolve(*self.pending[int(m[1])], html), s)
        for block in blocks:
            for field in ("text", "table_body", "table_caption", "image_caption"):
                if field not in block:
                    continue
                value = block[field]
                block[field] = ([render(t, False) for t in value] if isinstance(value, list)
                                else render(value, field == "table_body"))
        return {"source": "xml", "stats": dict(self.stats), "bindings": self.kept, "review": self.review}
