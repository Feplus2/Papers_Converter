"""扫描已渲染论文。默认只报告，--strict 可用于自动化验收。"""
import argparse
import json
import re
from collections import Counter
from pathlib import Path

import yaml

from content_processor import _can_merge_tables, _clean_paragraph
from conversion_audit import AUDIT_FILE, digest
from qc_paper import _ANCHOR_RE, _MEDIA_RE, _detached_figures, _link_issues, _missing_images
from table_sources import check_table_math
import config

_NOISE = {"header", "footer", "page_number", "aside_text"}


def _table_groups(data: list) -> int:
    """源表格的逻辑组数（跨页续表算一组）：复用 converter 同款合并判据"""
    blocks = [b for b in data if b.get("type") not in _NOISE]
    tidx = [i for i, b in enumerate(blocks)
            if b.get("type") == "table" and (b.get("table_body") or "").strip()]

    def has_text_between(i1, i2):
        for b in blocks[i1 + 1:i2]:
            if b.get("type") in ("text", "list", "ref_text"):
                t = (b.get("text") or "").strip()
                if t and _clean_paragraph(t) is not None:
                    return True
        return False

    groups = 0
    prev = None
    for i in tidx:
        t1, t2 = (blocks[prev] if prev is not None else None), blocks[i]
        mergeable = (
            t1 is not None
            and t2.get("page_idx", 0) > t1.get("page_idx", 0)
            and not has_text_between(prev, i)
            and _can_merge_tables(t1, t2)
        )
        if not mergeable:
            groups += 1
        else:
            # 续表并入前一组；后续表与"合并后的表"继续比（列数以组首为准即可）
            continue
        prev = i
    return groups


def _check_references(paper: Path, body: str) -> list[str]:
    path = paper / "references.json"
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text("utf-8"))
        refs = payload["references"]
        if not isinstance(refs, list) or not all(isinstance(r, dict) for r in refs):
            raise ValueError("references 不是条目列表")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"references.json 无效: {exc}"]
    issues = []
    if payload.get("count") != len(refs):
        issues.append("references.json 的 count 与条目数不一致")
    anchors = set(_ANCHOR_RE.findall(body))
    missing = {f"ref-{r['n']}" for r in refs if r.get("n") is not None} - anchors
    if missing:
        issues.append(f"参考文献缺少正文锚点: {len(missing)} 条")
    numbers = Counter(r["n"] for r in refs if type(r.get("n")) is int and r["n"] > 0)
    repeated = sorted(n for n, count in numbers.items() if count > 1)
    if repeated:
        issues.append(f"参考文献编号重复（请核对附录）: {repeated[:12]}")
    if len(numbers) >= 5 and max(numbers) - min(numbers) <= len(numbers) + 50:
        gaps = [n for n in range(min(numbers), max(numbers)) if n not in numbers]
        if gaps:
            issues.append(f"参考文献编号中断: {gaps[:12]}")
    return issues


def _check_audit(paper: Path, review: list | None) -> list[str]:
    path = paper / AUDIT_FILE
    if not path.is_file():  # 兼容没有来源记录的旧产物
        return []
    try:
        data = json.loads(path.read_text("utf-8"))
        if data["version"] != 1 or not isinstance(data["review"], list):
            raise ValueError("不支持的记录格式")
        if data["markdown_sha256"] != digest(paper / "paper.md"):
            return ["来源记录与 paper.md 不一致"]
        source = data["source"]
        if source["format"] in ("pdf", "xml") and source.get("sha256"):
            path = paper / ("source." + source["format"])
            if not path.is_file() or source["sha256"] != digest(path):
                return [f"来源记录与 {path.name} 不一致"]
        if not all(isinstance(row, dict) and isinstance(row.get("code"), str) for row in data["review"]):
            raise ValueError("待核项缺少分类")
        if review is not None:
            review.extend(dict(row, paper=paper.name) for row in data["review"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return [f"{AUDIT_FILE} 无效: {exc}"]
    return []


def scan_paper(paper: Path, parsed: Path | None = None, *, review: list | None = None) -> list[str]:
    try:
        # read_text 会把 CRLF 自动转成 LF，检查原始字节才有意义。
        text = (paper / "paper.md").read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        return [f"paper.md 无法读取: {exc}"]
    issues = []
    if "\r" in text:
        issues.append("存在 CR 字符")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    match = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if not match:
        return issues + ["缺少 YAML frontmatter 或分隔符错误"]
    try:
        fm = yaml.safe_load(match[1])
        if not isinstance(fm, dict):
            raise ValueError("非键值映射")
    except (yaml.YAMLError, ValueError) as exc:
        return issues + [f"frontmatter 解析失败: {exc}"]
    body = text[match.end():]
    if not body.strip():
        issues.append("正文为空")
    for field in ("title", "abstract", "date", "container-title"):
        if not str(fm.get(field) or "").strip():
            issues.append(f"frontmatter {field} 为空")

    key = str(fm.get("zotero_key") or "")
    if parsed and key and key not in (".", "..") and Path(key).name == key:
        src = next((parsed / key).glob("*_content_list.json"), None)
        if src:
            try:
                expected = _table_groups(json.loads(src.read_text("utf-8")))
                tables = len(re.findall(r"<table\b", body, re.I))
                if tables < expected:
                    issues.append(f"表格缺失: 源 {expected} 组 产出 {tables}")
            except (OSError, AttributeError, TypeError, ValueError) as exc:
                issues.append(f"源表格无法核对: {exc}")

    issues += _missing_images(body, paper)
    issues += _link_issues(body)
    issues += _detached_figures(body)
    issues += check_table_math(body)
    issues += _check_references(paper, body)
    issues += _check_audit(paper, review)
    # 磁盘目录不会出现两个同名文件，应查两个图块是否引用了同一路径。
    names = [n.casefold() for n in _MEDIA_RE.findall(body) if not n.startswith("images/inline-")]
    for name, count in Counter(names).items():
        if count > 1:
            issues.append(f"多个图块共用同一文件: {name} ({count})")
    if (paper / "source.xml").is_file():
        # 出版社外链图在离线转换时可保留图注和目标锚点。Markdown 没有
        # 坏路径，但图版本身仍缺失，应与真实本地图一起接受核查。
        captions = re.findall(
            r'^<a id="fig-[\d.]+"></a>\s*(?:Fig(?:ure)?\.?|Scheme)\s*\d+', body, re.I | re.M)
        if captions:
            issues.append(f"XML 仅保留图注，缺少图版: {len(captions)} 处")
        if re.search(r"\[图: |\[公式 [^\]]*\]", body):
            issues.append("XML 图像或公式存在文本占位")
    # HTML 表格中的上下标是合法结构，转换为 Markdown 行内数学反而会显示源码。
    prose = re.sub(r"<table\b[^>]*>.*?</table>", "", body, flags=re.I | re.S)
    # 出版方给出的上标引文链接不可放入数学段。
    prose = re.sub(r"<(sup|sub)>[^<>]*\]\((?:#|https?://)[^<>]*</\1>", "", prose, flags=re.I)
    if re.search(r"<su[bp]>", prose, re.I):
        issues.append("残留 sup/sub 标签")
    if "$^{\\*}" in body:
        issues.append("非法脚注上标 $^{\\*}$")
    h1 = len(re.findall(r"^# ", body, re.M))
    if h1 == 0:
        issues.append("无 H1")
    elif h1 > 12:
        issues.append(f"H1 过多 ({h1})")
    return issues


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path, nargs="?", default=Path("output"))
    parser.add_argument("--strict", action="store_true", help="有提示或没有论文时返回非零退出码")
    parser.add_argument("--json", action="store_true", help="输出全部检查结果为 JSON")
    parser.add_argument("--review", action="store_true", help="同时列出来源记录中的待核项，不改变严格模式退出码")
    args = parser.parse_args(argv)
    out = args.output_dir
    if not out.is_dir():
        parser.error(f"找不到输出目录: {out}")
    parsed = config.PARSED_DIR if config.PARSED_DIR.is_dir() else None
    papers = [out] if (out / "paper.md").is_file() else sorted(
        p for p in out.iterdir() if p.name != "_staging" and (p / "paper.md").is_file())
    review = [] if args.review else None
    issues = [(paper.name, msg) for paper in papers for msg in scan_paper(paper, parsed, review=review)]
    if args.json:
        print(json.dumps({"papers": len(papers), "issues": issues,
                          **({"review": review} if review is not None else {}),
                          "parsed_dir_available": bool(parsed)}, ensure_ascii=False))
    else:
        if not parsed:
            print("提示: 未找到解析缓存，跳过表组对账（经 ZOTERO_PARSED_DIR 配置）")
        print(f"扫描 {len(papers)} 篇\n异常 {len(issues)} 条")
        for k, v in Counter(msg.split(":")[0] for _, msg in issues).most_common():
            print(f"  {k}: {v}")
        for name, msg in issues[:60]:
            print(f"    {name}: {msg}")
        if review is not None:
            print(f"另有待核记录 {len(review)} 条（不计作转换失败）")
            for code, count in Counter(row["code"] for row in review).most_common():
                print(f"  {code}: {count}")
    return int(args.strict and (not papers or bool(issues)))


if __name__ == "__main__":
    raise SystemExit(main())
