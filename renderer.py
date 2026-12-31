"""Stage 3: Pandoc Markdown 渲染。

将处理后的 IR 渲染为符合 paper-format-contract.md 的 Pandoc Markdown，
并管理图片复制和输出目录结构。
"""

import logging
import os
import re
import shutil
import stat
from pathlib import Path

import yaml

from content_processor import ProcessedBlock
from link_extractor import block_anchor_id
from paper_output import HTML_IMAGE_RE
from table_sources import proof_html, write_table_sources

logger = logging.getLogger(__name__)


class _FoldedScalar(str):
    """标记为折叠块标量（>-）的字符串，避免 PyYAML 按宽度硬换行。"""
    pass


def _folded_representer(dumper, data):
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=">")


yaml.add_representer(_FoldedScalar, _folded_representer)


def render_paper(
    blocks: list[ProcessedBlock],
    metadata: dict,
    output_dir: Path,
    slug: str,
    source_pdf: Path | None = None,
    source_xml: Path | None = None,
    images_source_dir: Path | None = None,
    link_anchors: set | None = None,
    coord_space: str | None = None,
    audit: dict | None = None,
    native_links=None,
) -> Path:
    """
    渲染论文为 Pandoc Markdown 并输出到目录。

    Args:
        blocks: 处理后的 ProcessedBlock 列表
        metadata: frontmatter 元数据 dict
        output_dir: 输出根目录
        slug: 论文 slug
        source_pdf: 可选的源 PDF 路径
        images_source_dir: 原始图片目录
        link_anchors: 可选，需发射的锚点 id 集合（P1 原生链接保留，
            见 link_extractor；None/空集 → 不发射任何锚点，输出与旧版一致）

    Returns:
        paper.md 的完整路径
    """
    # 创建输出目录
    paper_dir = output_dir / slug
    paper_dir.mkdir(parents=True, exist_ok=True)
    images_out_dir = paper_dir / "images"
    # 清空旧图片，避免多次运行后残留
    if images_out_dir.exists():
        for f in images_out_dir.iterdir():
            if f.is_file():
                f.unlink()
    images_out_dir.mkdir(exist_ok=True)

    # 渲染 frontmatter
    frontmatter_str = _render_frontmatter(metadata)

    # 渲染正文
    write_table_sources(blocks, source_pdf, images_out_dir, coord_space, audit,
                        xml_images=images_source_dir if source_xml else None, native_links=native_links)
    body_str = _render_body(blocks, images_source_dir, images_out_dir,
                            link_anchors=link_anchors)
    if images_source_dir and "<img" in body_str.lower():
        media = {}
        generated = {p["image"] for b in blocks for p in getattr(b, "proof", [])}

        def copy_cell_image(m):
            if m[2] in generated:
                return m[0]
            src = m[2][len("images/"):]
            ext = Path(src).suffix.lower()
            if ext not in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff", ".bmp"):
                return m[0]
            if src not in media:
                name = f"table-cell-{len(media) + 1}{ext}"
                _copy_image(images_source_dir, src, images_out_dir, name)
                media[src] = name
            return f"{m[1]}images/{media[src]}{m[3]}"

        body_str = HTML_IMAGE_RE.sub(copy_cell_image, body_str)
    if source_xml and images_source_dir:
        # 行内图随段落输出，不会进入下面的 image 块复制分支。
        for name in set(re.findall(r"!\[inline\]\(images/(inline-\d+\.[A-Za-z0-9]+)\)", body_str)):
            _copy_image(images_source_dir, name, images_out_dir, name)

    # 组合最终文档
    doc = re.sub(r"\r\n?", "\n", frontmatter_str + "\n" + body_str)

    # 写入文件（UTF-8 + LF）
    paper_md_path = paper_dir / "paper.md"
    paper_md_path.write_text(doc, encoding="utf-8", newline="\n")

    # 复制 source.xml（XML 管线源文件，可选）：重解析据此重走 XML 管线
    #（exe 按扩展名分派），重新处理正文并重试远端图下载
    if source_xml and source_xml.exists():
        shutil.copyfile(source_xml, paper_dir / "source.xml")

    # 复制 source.pdf（可选）
    if source_pdf and source_pdf.exists():
        dst = paper_dir / "source.pdf"
        if dst.exists():
            # Windows：旧产物可能带只读属性（Zotero/同步来的 PDF 常只读，copy2 还会把只读位带进
            # staging），只读文件既不能覆盖也不能删除——先清只读位
            try:
                os.chmod(dst, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass
        # copyfile 只拷数据不带模式位，避免把源文件的只读属性传进产物
        shutil.copyfile(source_pdf, dst)

    logger.debug(f"  输出: {paper_md_path}")
    return paper_md_path


def _render_frontmatter(metadata: dict) -> str:
    """渲染 YAML frontmatter"""
    # 构建有序的 frontmatter 字段
    fm = {}

    # 必填字段
    fm["title"] = metadata.get("title", "Untitled")

    # author: 结构化作者列表
    authors = metadata.get("author", [])
    if authors:
        fm["author"] = authors
    else:
        fm["author"] = [{"name": "Unknown"}]

    fm["date"] = str(metadata.get("date", ""))

    # abstract 用折叠块标量（>-），避免 PyYAML 按宽度硬换行
    abstract = metadata.get("abstract", "")
    fm["abstract"] = _FoldedScalar(abstract) if abstract else ""

    # 可选字段
    if metadata.get("doi"):
        fm["doi"] = metadata["doi"]
    if metadata.get("container-title"):
        fm["container-title"] = metadata["container-title"]
    if metadata.get("keywords"):
        fm["keywords"] = metadata["keywords"]
    if metadata.get("volume"):
        fm["volume"] = str(metadata["volume"])
    if metadata.get("issue"):
        fm["issue"] = str(metadata["issue"])
    if metadata.get("page"):
        fm["page"] = str(metadata["page"])
    # 额外 CSL 变量原样直传（契约 §三：渲染器忽略未知字段，pandoc --citeproc 可消费）
    for csl_key in ("type", "URL", "ISSN", "publisher"):
        if metadata.get(csl_key):
            fm[csl_key] = str(metadata[csl_key])
    if metadata.get("arxiv"):
        fm["arxiv"] = metadata["arxiv"]
    if metadata.get("zotero_key"):
        fm["zotero_key"] = metadata["zotero_key"]

    fm["lang"] = metadata.get("lang", "en")

    # 使用自定义 Dumper：abstract 走折叠块标量，宽度放大防止硬换行
    yaml_str = yaml.dump(
        fm,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
        width=4096,
    )

    return f"---\n{yaml_str}---\n"


def _copy_image(images_source_dir: Path, src: str, images_out_dir: Path, name: str):
    """只在解析产物 images 目录内找图，兼容历史纯文件名和子目录两种路径。"""
    root = images_source_dir.resolve()
    relative = Path(src.replace("\\", "/"))
    if (not relative.anchor and ".." not in relative.parts and ":" not in src
            and name and Path(name).name == name and name not in (".", "..")):
        for candidate in (root / relative.name, root / relative):
            path = candidate.resolve()
            if path.is_relative_to(root) and path.is_file():
                shutil.copyfile(path, images_out_dir / name)
                return
    logger.warning(f"  图片未找到或路径无效: {src}")


_TABLE_HREF = re.compile(r'<a href="#((?:ref|fn|fig|tab|eq|sec)-[\w.-]+)">')


def _render_body(
    blocks: list[ProcessedBlock],
    images_source_dir: Path | None,
    images_out_dir: Path,
    link_anchors: set | None = None,
) -> str:
    """渲染正文 Markdown"""
    lines = []
    prev_kind = None
    emitted_anchors: set = set()  # 锚点去重：同 id 只发射第一次（重复标题/重号图）
    legend_count = 0
    # 译文模式整段替换，HTML 表格却原样保留。给表内目标在段落外另留一个
    # 不占分块的定位点。原段内的 ref-N 仍由原文和双语视图用于文献卡片。
    table_targets = {aid for block in blocks if block.kind == "table"
                     for aid in _TABLE_HREF.findall(block.content) if link_anchors and aid in link_anchors}

    def _anchor_line(block) -> str | None:
        """P1 锚点：块在链接目标集合内且未发射过 → 行内 HTML 锚点标记"""
        if not link_anchors:
            return None
        aid = block_anchor_id(block)
        if aid and aid in link_anchors and aid not in emitted_anchors:
            emitted_anchors.add(aid)
            if aid in table_targets:
                lines.extend([f'<div><a id="table-{aid}"></a></div>', ""])
            return f'<a id="{aid}"></a>'
        return None

    for block in blocks:
        # 段落间距控制
        if block.kind in ("heading", "page_anchor") and prev_kind and prev_kind != "page_anchor":
            lines.append("")
        elif block.kind in ("paragraph", "media_note") and prev_kind in (
                "paragraph", "media_note", "reference", "table", "image", "table_image", "footnote"):
            lines.append("")
        elif block.kind == "reference" and prev_kind:
            # 每条引用各自成段（连续裸行会被 CommonMark 软换行合并成一个巨型段落）
            lines.append("")
        elif block.kind == "footnote" and prev_kind:
            # 页脚注独立成段（与普通段落同形态，避免与正文软换行粘连）
            lines.append("")
        elif block.kind in ("image", "equation", "table", "table_image") and prev_kind:
            lines.append("")

        if block.kind == "page_anchor":
            lines.append(f"<!-- page: {block.content} -->")

        elif block.kind == "heading":
            anchor = _anchor_line(block)
            if anchor:
                lines.append(anchor)
            prefix = "#" * min(block.level, 6)
            lines.append(f"{prefix} {block.content}")

        elif block.kind in ("paragraph", "media_note"):
            anchor = _anchor_line(block)
            if anchor:
                lines.append(anchor)
            # 单行书写
            text = block.content.replace("\n", " ").strip()
            lines.append(text)

        elif block.kind == "footnote":
            # 页脚注：编号脚注以 Pandoc 脚注定义形态输出（[^N]: 内容；
            # 编号在 label 里，内容文本一字不动）。正文引用点因引擎把上标
            # 标记归一/丢弃而无法字符级定位，按契约保守处理——只产定义段，
            # 不编造引用点。符号脚注（作者邮箱等）保持原样段落；若链接注入
            # 阶段为它成功定标了引用点（note_label），定义段带同号 label
            text = block.content.replace("\n", " ").strip()
            n = getattr(block, "note_num", None)
            label = getattr(block, "note_label", None)
            if label:
                lines.append(f"[^{label}]: {text}")
            elif n is not None:
                lines.append(f"[^{n}]: {text}")
            else:
                lines.append(text)

        elif block.kind == "image" or block.kind == "table_image":
            anchor = _anchor_line(block)
            if anchor:
                lines.append(anchor)
            # 复制图片
            if getattr(block, "merged_image", None):
                (images_out_dir / block.img_new_name).write_bytes(block.merged_image)
            elif images_source_dir and block.img_src:
                _copy_image(images_source_dir, block.img_src, images_out_dir,
                            block.img_new_name)

            # Markdown 图片语法：alt 只留短标签（如 "Figure 2"），完整图注
            # 作为同段落内的正文文本行（软换行分隔，与 MinerU 产物格式对齐），
            # 保证 SageRead 切块/RAG/翻译与读者均可见（alt 文本对其不可见）。
            # image 的 content 已由 _assign_figure_numbers 格式化为
            # "Figure N: caption"；table_image 保留原表注。
            caption = (block.content or block.caption or "").replace("\n", " ").strip()
            m = re.match(
                r"^((?:Figure|Table|Scheme|Chart)\s+[\w.\-]+(?:\s*\([a-zA-Z0-9]+\))?)\s*:(.*)$",
                caption, re.S)
            if m:
                alt = m.group(1)
            elif block.kind == "table_image" and (label := re.match(r"Table\s+\d+(?:\.\d+)*\b", caption, re.I)):
                alt = label[0]
            elif caption and len(caption) <= 30:
                # 无 "标签: 正文" 结构的短标签（如子图 "Figure 4 (a)"）
                alt = caption
            else:
                alt = "Figure"
            # alt 内不允许出现方括号
            alt = alt.replace("[", "(").replace("]", ")")
            lines.append(f"![{alt}](images/{block.img_new_name})")
            if caption:
                # 图注文本行与图片行之间不留空行 → 同段落软换行
                lines.append(caption)

        elif block.kind == "equation":
            if getattr(block, "legend_png", None):
                legend_count += 1
                name = f"legend-{legend_count}.png"
                (images_out_dir / name).write_bytes(block.legend_png)
                lines.append(f"![Figure legend](images/{name})")
                prev_kind = block.kind
                continue
            anchor = _anchor_line(block)
            if anchor:
                lines.append(anchor)
            lines.append(block.content)

        elif block.kind == "reference":
            anchor = _anchor_line(block)
            # 锚点标记置于条目首（行内 HTML，与条目同段）
            lines.append(anchor + block.content if anchor else block.content)

        elif block.kind == "table":
            # HTML 表体原样输出（契约 §四：复杂表格用 HTML <table>）；
            # caption 作独立段落置于表前，表前后留空行避免被 CommonMark
            # HTML 块吞掉后续正文
            # 不插在题注和表体之间，不用 Markdown 图片，避免改变阅读器的块及图表目录。
            proof = proof_html(getattr(block, "proof", []), getattr(block, "numeric_review", 0))
            if proof:
                lines.extend([proof, ""])
            anchor = _anchor_line(block)
            if anchor:
                lines.append(anchor)
            if block.caption:
                lines.append(block.caption)
                lines.append("")
            lines.append(_TABLE_HREF.sub(
                lambda m: f'<a href="#table-{m[1]}">' if m[1] in table_targets else m[0], block.content))

        prev_kind = block.kind

    # 确保文件以换行结尾
    text = "\n".join(lines)
    if not text.endswith("\n"):
        text += "\n"

    return text
