#!/usr/bin/env python3
r"""
Papers_Converter — 论文 PDF / XML → Pandoc Markdown 转换管线（通用，不依赖 Zotero）

用法:
    python pipeline.py <paper.pdf>               # 完整管线：PDF→引擎解析→MD
    python pipeline.py <paper.pdf> --no-ocr      # 文字版 PDF（不强制 OCR）
    python pipeline.py <paper.pdf> --provider mineru --model pipeline  # MinerU 后端 A/B
    python pipeline.py <paper.xml>               # XML 管线（JATS/Elsevier 全文→MD）
    python pipeline.py <parsed_dir>              # 仅转换已解析产物目录
    python pipeline.py <parsed_key>              # 仅转换（Zotero key，示例数据源）
    python pipeline.py --all                     # 批量转换 parsed/ 下全部论文
    python pipeline.py --all --offline           # 本地批量，无远程请求

示例:
    python pipeline.py D:\papers\some_paper.pdf
    python pipeline.py 26NNZJHX
    python pipeline.py --all --output-dir F:\papers_md
"""

import argparse
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import config
import quality_guard
import figure_merger
from conversion_audit import CACHE_FILE, new_audit, save_audit, tag_sources, write_cache_origin
from metadata import extract_metadata
from content_processor import process_content, process_xml_content
from paper_output import dedup_slug as _dedup_slug, publish
from progress_headless import HeadlessProgress, emit_error
from qc_paper import qc_paper_md, qc_severe_findings
from renderer import render_paper
from slug import generate_slug
from zotero_meta import get_zotero_meta

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("pipeline")


class PaperPageLimitError(ValueError):
    """这份文档超过配置的论文页数上限，批量模式明确列为跳过。"""


def _check_page_limit(pages: int) -> None:
    if pages > config.MAX_PAPER_PAGES:
        raise PaperPageLimitError(
            f"文档共 {pages} 页，超过论文上限 {config.MAX_PAPER_PAGES} 页。"
            "整书请改用图书馆导入（books_converter）。")


def convert_single(
    parsed_dir: Path,
    output_dir: Path,
    use_llm: bool = True,
    source_pdf: Path | None = None,
    zotero_key: str | None = None,
    reporter: HeadlessProgress | None = None,
    coord_space: str | None = None,
    emit_finish: bool = True,
    extra_finish_fields: dict | None = None,
    keep_links: bool | None = None,
    meta_override: dict | None = None,
    refs_override: dict | None = None,
    source_xml: Path | None = None,
    offline: bool = False,
    coord_inferred: bool = False,
    defer_reference_fields: bool = False,
) -> Path | None:
    """
    转换单篇论文（从已解析产物目录）。

    Args:
        parsed_dir: 解析产物目录（含 *_content_list.json + images/）
        output_dir: 输出根目录
        use_llm: 是否使用 LLM 提取元数据
        source_pdf: 可选，原 PDF 路径（复制为 source.pdf；也是原生链接提取源）
        zotero_key: 可选，Zotero key（仅当来自 Zotero 时作为元数据写入）
        reporter: 可选，headless 进度报告器（stage 2/3/4 事件 + done 事件）
        coord_space: 图组并集重裁的坐标空间（随实际解析引擎）
        coord_inferred: 旧缓存按坐标范围推测时标记来源，优先采用校验过的缓存记录
        emit_finish: 是否在收尾时发 done 事件。完整性闸期间多次重跑只允许
            定案后发一次 done，中间重试传 False（字段暂存到
            reporter.pending_finish_fields，由 convert_pdf 统一发）
        extra_finish_fields: finish 时并入 done 事件的额外字段（如
            {"incomplete": True, "qc_warnings": [...]}）
        keep_links: 是否保留 PDF 原生链接（P1，见 link_extractor）；
            None 时取 config.PDF_LINKS。仅当 source_pdf 存在且有链接注释时生效
        meta_override: XML 管线专用——stage1_xml 提取的 front matter 权威元数据，
            走 zotero_meta 同通道覆盖（author/date/container-title 等以它为准）；
            None 时 PDF 路径行为不变
        refs_override: XML 管线专用——<ref-list> 结构化 references payload，
            代替文本切分+LLM 重建（PDF 路径 None 走原逻辑）
        defer_reference_fields: PDF 候选只生成规则条目，选稿后再调用模型补全字段

    Returns:
        paper.md 路径，失败返回 None
    """
    # 查找 content_list.json
    if offline:
        use_llm = False
    cl_files = sorted(parsed_dir.glob("*_content_list.json"))
    if not cl_files:
        logger.error(f"  未找到 content_list.json: {parsed_dir}")
        return None
    if len(cl_files) > 1:
        raise ValueError(f"目录中有多份解析结果，无法确定对应的论文: {parsed_dir}")

    with open(cl_files[0], "r", encoding="utf-8") as f:
        content_list = json.load(f)

    if not isinstance(content_list, list) or not content_list:
        logger.error(f"  content_list 为空: {parsed_dir}")
        return None

    # 整书守卫（已解析产物同样适用）：页数超上限判为书籍，拒收
    _check_page_limit(1 + max(b.get("page_idx", 0) for b in content_list))
    if source_pdf is None and source_xml is None:
        source_pdf = _source_for_cache(parsed_dir, cl_files[0])
        if source_pdf:
            # 缓存可能只解析了第一部分，不能仅凭最大 page_idx 放行一整本书。
            from ocr_provider import count_pages
            _check_page_limit(count_pages(str(source_pdf)))

    inferred = coord_space is None or coord_inferred
    audit, space = new_audit(
        source_xml or source_pdf, cl_files[0],
        None if source_xml else coord_space or _coord_space(content_list), inferred=inferred)
    if audit["source"]["coordinate_source"] == "cache":
        coord_space = space
    content_list = tag_sources(content_list)
    logger.info(f"  加载 {len(content_list)} 个内容块")

    # Stage 2: 元数据提取（Zotero/CSL-JSON 权威元数据优先，LLM 只补 abstract；
    # XML 管线的 front matter（meta_override）与其同通道——都是结构化权威源）
    t2 = time.time()
    if reporter:
        reporter.update_stage(2, "元数据提取", "提取论文元数据...")
    zotero_meta = get_zotero_meta(zotero_key) if zotero_key else None
    if meta_override:
        zotero_meta = {**(zotero_meta or {}), **{k: v for k, v in meta_override.items() if v}}
    if zotero_meta:
        logger.info("  命中结构化权威元数据（author/date/container-title/citekey 以它为准）")
    metadata = extract_metadata(content_list, use_llm=use_llm, zotero_meta=zotero_meta,
                                allow_crossref=not offline)
    if zotero_key:
        metadata["zotero_key"] = zotero_key
    if reporter:
        reporter.complete_stage(2, "元数据提取", time.time() - t2)

    # Stage 3: 内容处理（use_llm 辅助标题结构分类）
    t3 = time.time()
    if reporter:
        reporter.update_stage(3, "内容处理", "清洗与结构化正文块...")
    images_dir = parsed_dir / "images"
    if source_xml is not None:
        blocks = process_xml_content(content_list, (meta_override or {}).get("abstract", ""))
    else:
        if source_pdf:
            try:
                from pdf_order import restore_source_order
                content_list = restore_source_order(content_list, source_pdf, space, audit)
            except Exception as exc:
                audit["review"].append({"code": "page.order_unavailable"})
                logger.warning(f"  原页读序核对失败（沿用 OCR 顺序）: {exc}")
            try:
                content_list = figure_merger.align_captions(
                    content_list, source_pdf, coord_space or _coord_space(content_list))
            except Exception as exc:
                logger.warning(f"  原页图注对齐失败（沿用 OCR 文本）: {exc}")
        blocks = process_content(content_list, str(images_dir),
                                 use_llm=use_llm, title=metadata.get("title", ""),
                                 doi=(zotero_meta or {}).get("doi", ""), audit=audit)
    logger.info(f"  处理后 {len(blocks)} 个块")
    if not any(b.kind not in ("page_anchor", "heading") for b in blocks):
        logger.error(f"  清洗后无正文内容: {parsed_dir}")
        return None
    if reporter:
        reporter.complete_stage(3, "内容处理", time.time() - t3)

    # Stage 4: 渲染装订
    slug = _dedup_slug(generate_slug(metadata), metadata, output_dir, source_pdf or source_xml)
    logger.info(f"  标题: {metadata.get('title', '?')[:60]}")
    logger.info(f"  Slug: {slug}")

    if source_pdf and any(b.kind == "equation" and r"\hline" in b.content for b in blocks):
        try:
            figure_merger.recover_chart_legends(
                blocks, source_pdf, coord_space or _coord_space(content_list))
        except Exception as exc:
            logger.warning(f"  图例恢复失败（保留原公式）: {exc}")

    # 图组并集重裁：布局检测把一张 Figure 拆碎时，同词干同页块 bbox 并集整幅重裁
    # （区域光栅化，非拼接；失败保持原产物不阻断）
    if config.FIGURE_MERGE and source_pdf:
        try:
            # 只读解析缓存。重裁图直接交给渲染器，不覆盖原始图片或写回缓存目录。
            merged = figure_merger.merge_split_figures(
                blocks, Path(source_pdf), None, coord_space=coord_space)
            if merged:
                logger.info(f"  图组并集重裁: {merged} 组")
        except Exception as e:
            logger.warning(f"  图组并集重裁失败（保持原产物）: {e}")

    # 退化终检（渲染前对最终正文再查一次，兜住 stage1 重试后仍失控的情形）：
    # 不阻断输出，但命中时 done 事件加 "degenerate": true，
    # SageRead 侧据以提示用户换引擎重新解析
    final_finding = quality_guard.find_degenerate_loop(
        "\n".join(b.content for b in blocks if b.content))
    if final_finding:
        logger.warning(
            f"  最终正文退化检测命中（{quality_guard.describe(final_finding)}），"
            "不阻断输出，done 事件将打标 degenerate")

    # P2.1 参考文献条目结构化：在链接注入之前取净文本切分（raw 不含链接语法），
    # 渲染后落 references.json，正文锚点与条目使用相同的切分结果。
    # 条目编号同时用于"ref 锚点无条件发射"（任务：卡片点击代理需要每条目都有
    # 锚点，无链接 PDF/旧产物也覆盖；与链接驱动锚点在渲染器去重合并）。
    # XML 管线：refs_override（<ref-list> 结构化提取）直接采用，跳过文本切分
    refs_payload = None
    ref_entry_nums: list[int] = []
    try:
        if refs_override is not None:
            refs_payload = refs_override
            ref_entry_nums = [r["n"] for r in refs_override.get("references", [])
                              if r.get("n") is not None]
        else:
            from reference_parser import references_payload, structure_references
            blocks, entries = structure_references(blocks, source_pdf=source_pdf, audit=audit)
            ref_entry_nums = [e["n"] for e in entries if e["n"] is not None]
            if config.REFS_JSON:
                refs_payload = references_payload(entries, use_llm=use_llm and not defer_reference_fields)
    except Exception as e:
        audit["review"].append({"code": "reference.parse_failed"})
        logger.warning(f"  参考文献结构化失败（不影响转换）: {e}")

    # P1 原生链接保留：从源 PDF 提取 link annotations 注入块内容，
    # 收集被指向的锚点 id 交给渲染器发射（无链接注释 → None → 零副作用输出）
    if keep_links is None:
        keep_links = config.PDF_LINKS
    link_anchors = None
    link_res = None
    if not source_xml:
        audit["links"] = {"source": "pdf" if source_pdf else "none", "enabled": bool(keep_links)}
    if keep_links and source_pdf:
        try:
            from link_extractor import collect_paper_links
            link_res = collect_paper_links(blocks, Path(source_pdf), ref_numbers=ref_entry_nums)
            if link_res is not None:
                link_anchors = link_res.anchors
        except Exception as e:
            audit["review"].append({"code": "links.extraction_failed"})
            logger.warning(f"  原生链接提取失败（保持无链接输出）: {e}")

    t4 = time.time()
    if reporter:
        reporter.update_stage(4, "渲染装订", "渲染 Markdown、复制图片与 source.pdf...")
    # 参考文献锚点无条件发射（每条切分出的编号条目都有 <a id="ref-N">），
    # 与链接驱动锚点合并去重（renderer 内 emitted_anchors 去重）
    if ref_entry_nums:
        link_anchors = (link_anchors or set()) | {f"ref-{n}" for n in ref_entry_nums}
    if source_xml is not None:
        # XML 中 ID 是关系的来源。按实际进入 IR 的目标发射，不能再从显示数字猜目标。
        from link_extractor import block_anchor_id
        link_anchors = {aid for b in blocks if (aid := block_anchor_id(b))
                        and (getattr(b, "xml_anchor", None) or aid.startswith(("fig-", "tab-", "ref-")))}
        relations = parsed_dir / "xml_links.json"
        if relations.is_file():
            report = json.loads(relations.read_text("utf-8"))
            audit["review"].extend(report.pop("review"))
            audit["links"] = report
            for entry in report.get("bindings", []):
                if entry["location"] == "table" and entry["target"] in link_anchors:
                    entry["target"] = "table-" + entry["target"]
        # 无相应目标的 xref 保留显示文字，不发死链（含无 ref-list 的 XML）。
        def _known_target(m):
            return m[0] if m[2] in link_anchors else m[1]

        for b in blocks:
            if b.kind == "paragraph" and "](#" in b.content:
                b.content = re.sub(r"\[([^\[\]]*)\]\(#((?:fig|tab|ref)-[\d.]+)\)",
                                   _known_target, b.content)
    # 先在同卷临时目录完整写出。图片、源文件或 references.json 写失败时
    # 保留上一版，避免出现新 paper.md 配旧参考文献或半套图片。
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir, prefix=".pc-") as scratch:
        draft = render_paper(
            blocks=blocks, metadata=metadata, output_dir=Path(scratch), slug="paper",
            source_pdf=source_pdf, source_xml=source_xml, link_anchors=link_anchors,
            images_source_dir=images_dir if images_dir.exists() else None,
            coord_space=space, audit=audit, native_links=link_res,
        )
        if link_res is not None:
            # HTML 表格引文需要先取得已核对的原表区域，至此才有最终结果。
            audit["links"].update(link_res.verification, by_type=link_res.stats)
            internal = link_res.verification.get("internal_rectangles", 0)
            if internal and not link_res.anchors and not link_res.stats.get("fn", [0])[0]:
                audit["review"].append({"code": "links.no_internal_target", "rectangles": internal})
            logger.info(
                f"  原生链接: 注入 {link_res.injected} 条，放弃 {link_res.dropped} 条"
                f"（锚点 {len(link_res.anchors)} 个）明细 {link_res.stats}")
        if source_xml:
            from stage1_xml import save_media_index
            save_media_index(parsed_dir, draft.parent, blocks)
        if config.REFS_JSON and refs_payload is not None:
            from reference_parser import dump_references
            dump_references(refs_payload, draft.parent)
            logger.info(
                f"  references.json: {refs_payload['count']} 条"
                f"（source={refs_payload['source']}，"
                f"doi {sum(1 for r in refs_payload['references'] if r.get('doi'))} 条）")
        save_audit(draft, blocks, audit)
        publish(draft.parent, output_dir / slug)

    paper_md = output_dir / slug / "paper.md"
    if reporter:
        reporter.complete_stage(4, "渲染装订", time.time() - t4)

    # QC 自检（轻量机械检查，WARN 走 stderr，不阻断转换）
    try:
        qc_paper_md(paper_md)
    except Exception as e:
        logger.warning(f"  QC 自检异常（忽略，不影响产物）: {e}")

    if reporter:
        finish_fields = dict(
            slug=slug,
            paper_dir=str(paper_md.parent.resolve()),
            paper_md=str(paper_md.resolve()),
            title=metadata.get("title", ""),
        )
        if final_finding:
            finish_fields["degenerate"] = True
        if extra_finish_fields:
            finish_fields.update(extra_finish_fields)
        if emit_finish:
            reporter.finish(**finish_fields)
        else:
            # 完整性闸期间只暂存不发，定案后由 convert_pdf 统一 reporter.finish
            reporter.pending_finish_fields = finish_fields

    return paper_md


def _source_for_cache(parsed_dir: Path, content_list: Path | None = None) -> Path | None:
    """优先同名 PDF，不把目录里碰巧排在第一位的其他论文装订进去。"""
    files = sorted(parsed_dir.glob("*.pdf"))
    if len(files) <= 1:
        return files[0] if files else None
    stem = content_list.name.removesuffix("_content_list.json") if content_list else parsed_dir.name
    matching = [p for p in files if p.stem.casefold() == stem.casefold()]
    if len(matching) == 1:
        return matching[0]
    raise ValueError(f"目录中有多份 PDF，无法确定对应的论文: {parsed_dir}")


def _retry_opts(provider, provider_opts: dict | None, attempt: int) -> dict:
    """stage1 第 attempt 次解析（1 基）的引擎参数。

    重试时如 provider 的 parse 显式声明了 temperature/seed 形参则变化之
    （升温/换种子以打破 VLM 模式延续），不支持则原样重跑。
    当前内置的 mineru/glm/paddleocr 均无这两个形参 → 原样重跑。
    """
    opts = dict(provider_opts or {})
    if attempt <= 1:
        return opts
    try:
        params = inspect.signature(provider.parse).parameters
    except (TypeError, ValueError):
        return opts
    if "temperature" in params:
        opts["temperature"] = min(0.2 * (attempt - 1), 1.0)
    if "seed" in params:
        opts["seed"] = (attempt - 1) * 10007
    return opts


def _fallback_candidates(provider, provider_opts: dict | None) -> list[tuple[str, dict, str]]:
    """完整性闸的换引擎候选链（缺图/丢页场景）：优先另一家 VLM，MinerU pipeline 殿后。

    与退化失控场景（专要 pipeline 的确定性）是两条通道：
    内容缺失是引擎能力/状态问题，换一家故障模式不同的引擎才是正解；
    只列有 Token 可用的引擎（GLM 已下线不在链中）。
    返回 (引擎名, parse 附加参数, 展示名) 列表。
    """
    current_model = (provider_opts or {}).get("model") or config.MINERU_MODEL
    out: list[tuple[str, dict, str]] = []
    if provider.name == "paddleocr":
        if config.MINERU_TOKEN:
            out.append(("mineru", {"model": "vlm"}, "MinerU-VLM"))
            out.append(("mineru", {"model": "pipeline"}, "MinerU pipeline 后端"))
    elif provider.name == "mineru":
        if config.PADDLEOCR_TOKEN:
            out.append(("paddleocr", {}, "PaddleOCR-VL"))
        if current_model != "pipeline" and config.MINERU_TOKEN:
            out.append(("mineru", {"model": "pipeline"}, "MinerU pipeline 后端"))
    else:
        # 其他引擎（未来扩展）：MinerU 双后端兜底
        if config.MINERU_TOKEN:
            out.append(("mineru", {"model": "vlm"}, "MinerU-VLM"))
            out.append(("mineru", {"model": "pipeline"}, "MinerU pipeline 后端"))
    return out


@dataclass
class _Candidate:
    """同一次尝试的产物、缓存、质检与事件字段，必须一起保留或淘汰。"""
    md: Path
    raw: Path
    fields: dict
    warnings: list[str]

    def score(self) -> tuple:
        text = self.md.read_text(encoding="utf-8")
        images = len(re.findall(r"^!\[(?:Figure|Fig\.?)\s*\d+", text, re.M))
        tables = len(re.findall(r"^Table\s*\d+", text, re.M))
        pages = len(re.findall(r"<!--\s*page:\s*\d+\s*-->", text))
        return (bool(self.fields.get("degenerate")), len(self.warnings), -(images + tables), -pages)


def _save_cache(raw: Path, staging_dir: Path) -> None:
    """只替换所选引擎的缓存，保留原有长文件名别名和其他附加文件。"""
    if raw == staging_dir:
        return
    names = {"images", CACHE_FILE}
    for folder in (raw, staging_dir):
        for result in folder.glob("*_content_list.json"):
            names.add(result.name)
            names.add(result.name.removesuffix("_content_list.json") + ".md")
    publish(raw, staging_dir, sorted(names))


def _sniff_coord_space(staging_dir: Path) -> str | None:
    """从 staging content_list 的 bbox 数值范围嗅探坐标空间。

    MinerU 产物是 0-1000 归一化坐标；PaddleOCR 是 144DPI 像素（页宽上千）。
    无法判定时返回 None（调用方维持原值）。
    """
    cl_files = list(Path(staging_dir).glob("*_content_list.json"))
    if not cl_files:
        return None
    try:
        with open(cl_files[0], "r", encoding="utf-8") as f:
            content_list = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return _coord_space(content_list)


def _coord_space(content_list: list) -> str | None:
    max_v = 0.0
    for b in content_list:
        bb = b.get("bbox")
        if isinstance(bb, (list, tuple)) and len(bb) == 4 and all(type(v) in (int, float) for v in bb):
            max_v = max(max_v, *bb)
    if max_v > 1001:
        return "paddleocr"
    if max_v > 0:
        return "mineru"
    return None


def _staging_paths(pdf_path: Path, output_dir: Path) -> tuple[Path, Path]:
    """staging 目录与引擎入口路径（Windows MAX_PATH=260 防护）。

    用户实测（Zotero 批量导入，90+ 篇）：Zotero 按条目标题重命名的 PDF
    标题可超 120 字符；staging 目录与引擎内层产物名（{stem}_content_list.json、
    images/<64位哈希>.jpg）全部派生自 stem，双层叠加必超 260 → [Errno 2]。
    分界线精确落在 260 字符（≤84 字符标题全成功，112 字符全失败）。

    短 stem（≤40）沿用 {stem}-{md5前6} 原名（存量缓存目录不受命名变化影响）；
    超长时 staging 用 {stem[:24]}-{digest} 短名，并给引擎硬链接别名——
    引擎内层产物文件名随之全部短路径。source_pdf/元数据仍用原始路径
    （frontmatter 的 Zotero 回链不变）。
    """
    hasher = hashlib.md5()
    with pdf_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            hasher.update(chunk)
    digest = hasher.hexdigest()[:6]
    stem = pdf_path.stem
    if len(stem) <= 40:
        return output_dir / "_staging" / f"{stem}-{digest}", pdf_path
    stem_short = f"{stem[:24]}-{digest}"
    staging_dir = output_dir / "_staging" / stem_short
    staging_dir.mkdir(parents=True, exist_ok=True)
    alias = staging_dir / f"{stem_short}{pdf_path.suffix}"
    if not alias.exists():
        try:
            os.link(pdf_path, alias)  # 硬链接零拷贝（同卷）
        except OSError:
            shutil.copyfile(pdf_path, alias)
    return staging_dir, alias


def convert_pdf(
    pdf_path: Path,
    output_dir: Path,
    use_llm: bool = True,
    ocr: bool = True,
    skip_mineru: bool = False,
    provider_name: str | None = None,
    provider_opts: dict | None = None,
    zotero_key: str | None = None,
    headless: bool = False,
    keep_links: bool | None = None,
    offline: bool = False,
) -> Path | None:
    """完整管线：PDF → 解析引擎 → Pandoc Markdown。

    解析产物落在 output_dir/_staging/{stem}/，重跑时可 --skip-mineru 复用。
    provider_name 为空时用 config.OCR_PROVIDER；provider_opts 传给引擎
    （如 MinerU 的 {"model": "pipeline"} 做后端 A/B）。
    zotero_key：批量重解析时传入，元数据走 Zotero 权威并写入 frontmatter。
    headless：开启后进度以 JSON 行打印到 stdout（SageRead sidecar 协议，
    见 progress_headless.py），普通日志仍走 stderr。
    keep_links：是否保留 PDF 原生链接（P1）；None 取 config.PDF_LINKS。

    交付前完整性闸：渲染产物经 qc_severe_findings 检查，图/表断号或整页
    丢失则打回——同引擎重试（至多 MAX_STAGE1_RETRIES 次）→ 降级 MinerU
    pipeline → 仍不完整则交付但 done 事件打标 "incomplete": true 并附
    "qc_warnings"（与 "degenerate": true 同通道），done 全程只发一次。
    """
    from ocr_provider import count_pages, get_provider, request_model

    pdf_path = Path(pdf_path)
    if not pdf_path.is_file():
        logger.error(f"PDF 不存在: {pdf_path}")
        return None

    # 整书守卫：论文几乎不可能超过 200 页，超过即更像一本书，
    # 拒收并引导用户改走图书馆导入（books_converter 路径）
    total_pages = count_pages(str(pdf_path))
    _check_page_limit(total_pages)

    cache_only = skip_mineru or offline
    engine = provider_name or config.OCR_PROVIDER
    reporter = HeadlessProgress(pdf_path.stem, engine=engine) if headless else None
    if reporter:
        reporter.start()

    staging_dir, engine_path = _staging_paths(pdf_path, output_dir)
    if cache_only and not any(staging_dir.glob("*_content_list.json")):
        logger.error(f"  未找到解析缓存，已禁止重新提交 OCR: {staging_dir}")
        return None
    staging_dir.parent.mkdir(parents=True, exist_ok=True)

    def progress(name, detail, frac=None):
        logger.info(f"  {detail}")
        if reporter:
            reporter.update_stage(1, name, detail, frac)

    with tempfile.TemporaryDirectory(prefix="pc-", dir=staging_dir.parent) as work:
        # 退化检测与成品完整性检查共用一次重试预算，避免二次提交同一兜底后端。
        submitted = Counter()

        def model_key(name, opts):
            return name, request_model(name, (opts or {}).get("model"))

        def parse(provider, opts):
            # 隔离每次解析，换引擎失败、空响应都不应污染上一份缓存。
            raw = Path(tempfile.mkdtemp(prefix="r", dir=work))
            submitted[model_key(provider.name, opts)] += 1
            provider.parse(str(engine_path), str(raw), ocr=ocr,
                           progress=lambda detail, frac=None: progress(provider.name, detail, frac),
                           **opts)
            cl = next(raw.glob("*_content_list.json"), None)
            if cl is None or not json.loads(cl.read_text("utf-8")):
                raise ValueError(f"{provider.name} 未返回有效解析结果")
            model = model_key(provider.name, opts)[1]
            write_cache_origin(raw, pdf_path, cl, provider.name, model, ocr)
            return raw

        def render(raw: Path, coord_space: str) -> _Candidate | None:
            if reporter:
                reporter.pending_finish_fields = None
            md = convert_single(
                raw, Path(tempfile.mkdtemp(prefix="p", dir=work)),
                use_llm=use_llm, source_pdf=pdf_path, zotero_key=zotero_key,
                reporter=reporter, coord_space=coord_space, emit_finish=False,
                keep_links=keep_links, offline=offline, coord_inferred=cache_only,
                defer_reference_fields=True)
            if not md:
                return None
            fields = dict(reporter.pending_finish_fields or {}) if reporter else {}
            warnings = qc_severe_findings(md, total_pages)
            return _Candidate(md, raw, fields, warnings)

        t1 = time.time()
        if cache_only:
            progress(engine, "复用已有解析产物")
            raw = staging_dir
            coord_space = _sniff_coord_space(raw) or engine
        else:
            provider = get_provider(engine)
            progress(engine, f"{engine} 解析 {pdf_path.name}")
            raw, coord_space = _initial_ocr(provider, provider_opts, parse, progress)
        if reporter:
            reporter.complete_stage(1, coord_space, time.time() - t1)

        best = render(raw, coord_space)
        if not best:
            return None

        # 完整性重试只走 headless 的既有策略。离线和复用缓存均只报告问题。
        if best.warnings and reporter and not cache_only:
            def retries():
                used = submitted[model_key(provider.name, provider_opts)]
                for i in range(used, quality_guard.MAX_STAGE1_RETRIES + 1):
                    yield provider.name, _retry_opts(provider, provider_opts, i + 1), (
                        f"产物不完整，重新解析（第 {i} 次）")
                for name, opts, label in _fallback_candidates(provider, provider_opts):
                    if not submitted[model_key(name, opts)]:
                        yield name, opts, f"产物不完整，自动换 {label} 重解析"

            for name, opts, detail in retries():
                progress(name, detail)
                try:
                    other = name != provider.name
                    retry_raw = parse(get_provider(name) if other else provider, opts)
                    attempt = render(retry_raw, name)
                except Exception as e:
                    logger.warning(f"  {detail}失败，保留已有产物: {e}")
                    if name == provider.name or _quota_error(e):
                        break
                    continue
                if not attempt:
                    break
                if attempt.score() < best.score():
                    best = attempt
                if not best.warnings and not best.fields.get("degenerate"):
                    break

        # 缓存、产物、标题、slug、质检结果统一取自同一候选。临时路径不外泄。
        fields = best.fields
        meta = {"zotero_key": zotero_key, "title": fields.get("title", "")}
        if not reporter:
            # 非 headless 无待发事件，从产物的 frontmatter 取标题用于碰撞消歧。
            import yaml
            front = best.md.read_text("utf-8").split("\n---\n", 1)[0]
            meta["title"] = yaml.safe_load(front).get("title", "")
        slug = _dedup_slug(best.md.parent.name, meta, output_dir, pdf_path)
        # 字段不影响候选评分。仅对选中稿的净条目补全，始终在隔离草稿内完成。
        if (use_llm and not offline and config.REFS_JSON and config.DEEPSEEK_API_KEY
                and (best.md.parent / "references.json").is_file()):
            if reporter:
                reporter.update_stage(4, "渲染装订", "正在补全最终稿的参考文献字段...")
            from reference_parser import enrich_selected_references
            enrich_selected_references(best.md.parent)
        publish(best.md.parent, output_dir / slug)
        paper_md = output_dir / slug / "paper.md"
        try:
            _save_cache(best.raw, staging_dir)
        except (OSError, ValueError) as exc:
            logger.warning(f"  论文已完成，但未能更新解析缓存: {exc}")
        if best.warnings:
            logger.warning(f"  完整性检查仍有 {len(best.warnings)} 条提示: {best.warnings[0]}")
            fields.update(incomplete=True, qc_warnings=best.warnings)
        if reporter:
            fields.update(slug=slug, paper_dir=str(paper_md.parent.resolve()),
                          paper_md=str(paper_md.resolve()))
            reporter.finish(**fields)
        return paper_md


def _quota_error(exc: Exception) -> bool:
    return any(k in str(exc) for k in ("12001", "429", "配额"))


def _initial_ocr(provider, opts, parse, progress) -> tuple[Path, str]:
    """退化重试只更换原始产物，首次正常后再做元数据和正文处理。"""
    from ocr_provider import get_provider

    raw = parse(provider, _retry_opts(provider, opts, 1))
    for i in range(1, quality_guard.MAX_STAGE1_RETRIES + 2):
        finding = quality_guard.check_staging_dir(raw)
        if not finding:
            break
        logger.warning(f"  stage1 产物退化: {quality_guard.describe(finding)}")
        try:
            if i <= quality_guard.MAX_STAGE1_RETRIES:
                progress(provider.name, f"检测到异常重复内容，正在重试 OCR（第 {i} 次）")
                raw = parse(provider, _retry_opts(provider, opts, i + 1))
                continue
            model = (opts or {}).get("model") or config.MINERU_MODEL
            if provider.name == "mineru" and model == "pipeline":
                break
            if provider.name != "mineru" and not config.MINERU_TOKEN:
                break
            progress("mineru", "已达重试上限，自动降级 MinerU pipeline 后端重解析")
            mineru = provider if provider.name == "mineru" else get_provider("mineru")
            return parse(mineru, {"model": "pipeline"}), "mineru"
        except Exception as exc:
            logger.warning(f"  退化重试失败，保留上次解析结果: {exc}")
            break
    return raw, provider.name


def _enrich_xml_refs(refs_payload: dict) -> dict:
    """XML 参考文献 LLM 补齐：mixed-citation-only 存档（无 element-citation 结构）的
    条目缺 title/authors/doi 等字段时，走与 PDF 路径相同的 LLM 提取（质量下限
    不低于 PDF 路径，蓝本验收口径）；LLM 失败/条目数对不上保持 XML 原始 payload，
    XML 已有的结构化字段（element-citation 提取）永远优先。"""
    try:
        from reference_parser import build_references
        structured_keys = ("title", "authors", "year", "venue", "doi")
        entries_all_plain = all(
            not any(r.get(k) for k in structured_keys)
            for r in refs_payload["references"])
        if not entries_all_plain:
            return refs_payload
        entries = [{"n": r.get("n"), "raw": r.get("raw", "")}
                   for r in refs_payload["references"]]
        items, source = build_references(entries, use_llm=True)
        if source != "llm" or items is None or len(items) != len(entries):
            logger.info("  XML 参考文献 LLM 补齐未启用/未命中，保持 raw 条目")
            return refs_payload
        merged = []
        for xml_r, llm_r in zip(refs_payload["references"], items):
            merged.append({**llm_r, **{k: v for k, v in xml_r.items()
                                       if v is not None and v != ""}})
        logger.info(f"  XML 参考文献 LLM 补齐: {len(merged)} 条（XML 结构化字段优先）")
        return {**refs_payload, "source": "xml+llm", "references": merged}
    except Exception as e:
        logger.warning(f"  XML 参考文献 LLM 补齐失败（保持原始 payload）: {e}")
        return refs_payload


def convert_xml(
    xml_path: Path,
    output_dir: Path,
    use_llm: bool = True,
    zotero_key: str | None = None,
    headless: bool = False,
    offline: bool = False,
) -> Path | None:
    """XML 管线：JATS / Elsevier XML → content_list 适配 → 与 PDF 路径同构的 paper.md。

    与 convert_pdf 的差异：解析本地确定性（无 OCR/VLM/无退化重试/无完整性闸）；
    front matter 元数据（xml_meta.json）与 <ref-list> 结构化参考文献
    （xml_references.json）作为权威源直通下游（meta_override/refs_override）。
    keep_links 不适用（无源 PDF 链接注释；ref-N 锚点由结构化条目号发射）。
    """
    from stage1_xml import parse as parse_xml

    xml_path = Path(xml_path)
    if not xml_path.is_file():
        logger.error(f"XML 不存在: {xml_path}")
        return None

    reporter = HeadlessProgress(xml_path.stem, engine="xml") if headless else None
    if reporter:
        reporter.start()

    # staging 命名与引擎入口（MAX_PATH 防护见 _staging_paths 文档）
    staging_dir, engine_xml = _staging_paths(xml_path, output_dir)

    def _on_progress(detail: str, frac: float | None = None):
        logger.info(f"  {detail}")
        if reporter:
            reporter.update_stage(1, "XML 解析", detail, frac)

    logger.info(f"\n=== Stage 1: XML 解析 {xml_path.name} ===")
    if reporter:
        reporter.update_stage(1, "XML 解析", f"XML 解析 {xml_path.name}")
    t1 = time.time()
    parse_xml(engine_xml, staging_dir, progress=_on_progress, source_dir=xml_path.parent,
              allow_remote=not offline)
    if reporter:
        reporter.complete_stage(1, "XML 解析", time.time() - t1)

    meta_override = json.loads(
        (staging_dir / "xml_meta.json").read_text(encoding="utf-8"))
    refs_raw = (staging_dir / "xml_references.json").read_text(encoding="utf-8")
    refs_override = json.loads(refs_raw)
    if config.REFS_JSON and refs_override and use_llm and not offline:
        refs_override = _enrich_xml_refs(refs_override)

    return convert_single(
        staging_dir, output_dir, use_llm=use_llm,
        zotero_key=zotero_key, reporter=reporter,
        meta_override=meta_override, refs_override=refs_override,
        source_xml=xml_path, offline=offline,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Papers_Converter — 论文 PDF / XML → Pandoc Markdown（通用管线）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python pipeline.py D:\\papers\\some_paper.pdf    # 完整管线 PDF→引擎解析→MD
  python pipeline.py paper.pdf --no-ocr           # 文字版 PDF
  python pipeline.py 26NNZJHX                     # 单篇（Zotero key，示例源）
  python pipeline.py F:\\path\\to\\parsed\\KEY      # 单篇（已解析目录）
  python pipeline.py --all                        # 批量全部
  python pipeline.py --all --offline              # 批量，严格离线
  python pipeline.py paper.xml --offline          # XML 全文，不下载远程图
        """,
    )
    parser.add_argument(
        "target",
        nargs="?",
        help="PDF 文件 / XML 文件（JATS/Elsevier 全文，按扩展名分派）/ 已解析目录 / Zotero key",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="批量转换 parsed/ 下全部论文",
    )
    parser.add_argument(
        "-o", "--output-dir",
        default=None,
        help="输出目录 (默认: ./output)",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="不使用 LLM（仍可查 Crossref 或下载 XML 配图，完全离线请用 --offline）",
    )
    parser.add_argument(
        "--offline", action="store_true",
        help="仅使用本地文件，禁用 OCR 提交、LLM、Crossref 和 XML 远程配图。PDF 必须有缓存。",
    )
    parser.add_argument(
        "--no-ocr",
        action="store_true",
        help="文字版 PDF，不强制 OCR",
    )
    parser.add_argument(
        "--skip-mineru",
        action="store_true",
        help="PDF 模式下复用已有解析产物，不重新提交解析（任意 provider 均适用）",
    )
    parser.add_argument(
        "--provider",
        default=None,
        help="Stage 1 解析引擎，直接转换缓存目录时指定其坐标空间以启用图组重裁"
             "（默认取 .env 的 OCR_PROVIDER；内置 mineru / "
             "paddleocr，glm 仅保留命令行适配器，不在自动兜底链中）",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="云端请求标识，如 MinerU 的 vlm / pipeline 或 PaddleOCR-VL-1.8。"
             "GLM 固定使用 glm-ocr。复用缓存时不会切换模型。",
    )
    parser.add_argument(
        "--reparse",
        action="store_true",
        help="批量模式下不用缓存产物，用 --provider 指定的引擎重新解析每篇 PDF",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="批量模式下最多处理 N 篇（调试用）",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="无界面模式：进度以 JSON 行打印到 stdout（SageRead sidecar 协议），"
             "仅作用于单篇 PDF 或 XML 转换",
    )
    parser.add_argument(
        "--no-links",
        action="store_true",
        help="不保留 PDF 原生链接（默认取 PDF_LINKS 配置）",
    )

    args = parser.parse_args(argv)
    if bool(args.target) == args.all:
        parser.error("请指定单个输入，或单独使用 --all")
    if args.headless and args.all:
        parser.error("--headless 仅适用于单篇 PDF 或 XML")
    if args.reparse and (not args.all or args.offline or args.skip_mineru):
        parser.error("--reparse 需要 --all，不能与 --offline 或 --skip-mineru 同用")
    if args.limit is not None and (not args.all or args.limit <= 0):
        parser.error("--limit 需要 --all，且篇数必须为正数")

    output_dir = Path(args.output_dir) if args.output_dir else config.DEFAULT_OUTPUT_DIR
    options = dict(use_llm=not (args.no_llm or args.offline), offline=args.offline)
    link_opts = dict(keep_links=False if args.no_links else None)
    cache_opts = dict(**options, **link_opts, coord_space=args.provider)
    pdf_opts = dict(ocr=not args.no_ocr, skip_mineru=args.skip_mineru,
                    provider_name=args.provider,
                    provider_opts={"model": args.model} if args.model else None)

    logger.info(f"  输出目录: {output_dir}")
    logger.info(f"  LLM 元数据: {'启用' if options['use_llm'] else '禁用'}")
    if args.offline:
        logger.info("  离线模式：不提交 OCR，不请求远程服务")

    if args.all:
        if not config.PARSED_DIR.is_dir():
            logger.error(f"parsed 目录不存在: {config.PARSED_DIR}")
            return 1
        dirs = sorted(d for d in config.PARSED_DIR.iterdir() if d.is_dir())[:args.limit]
        logger.info(f"  待检查: {len(dirs)} 个目录")
        success = failed = skipped = 0
        total_start = time.monotonic()
        for i, d in enumerate(dirs, 1):
            logger.info(f"\n[{i}/{len(dirs)}] {d.name}")
            try:
                if args.reparse:
                    pdf = _source_for_cache(d)
                    if not pdf:
                        logger.warning("  未找到 PDF，跳过")
                        skipped += 1
                        continue
                    result = convert_pdf(pdf, output_dir, zotero_key=d.name,
                                         **options, **pdf_opts, **link_opts)
                else:
                    if not any(d.glob("*_content_list.json")):
                        logger.warning("  未找到解析缓存，跳过")
                        skipped += 1
                        continue
                    result = convert_single(d, output_dir, zotero_key=d.name, **cache_opts)
                if result:
                    success += 1
                else:
                    failed += 1
            except PaperPageLimitError as exc:
                logger.warning(f"  跳过: {exc}")
                skipped += 1
            except Exception as exc:
                logger.error(f"  转换失败: {exc}")
                failed += 1
                if _quota_error(exc):
                    logger.error("  检测到配额/限流错误，中止批量")
                    break
        elapsed = time.monotonic() - total_start
        remaining = len(dirs) - success - failed - skipped
        logger.info(f"  批量转换完成: 成功 {success}, 跳过 {skipped}, 失败 {failed}, "
                    f"未处理 {remaining}, 耗时 {elapsed:.1f}s")
        return int(bool(failed or not success))

    class _FirstErrorCapture(logging.Handler):
        first = ""

        def emit(self, record):
            if not self.first:
                self.first = record.getMessage()

    capture = _FirstErrorCapture(logging.ERROR)
    if args.headless:
        logging.getLogger().addHandler(capture)
    try:
        path = Path(args.target)
        if not path.is_dir() and path.suffix.lower() == ".xml":
            result = convert_xml(path, output_dir, headless=args.headless, **options)
        elif not path.is_dir() and path.suffix.lower() == ".pdf":
            result = convert_pdf(path, output_dir, headless=args.headless,
                                 **options, **pdf_opts, **link_opts)
        elif path.is_file():
            raise ValueError(f"不支持的文件类型: {path.suffix or '无扩展名'}，请输入 PDF 或 XML")
        elif args.headless:
            raise ValueError("--headless 需要单个 PDF 或 XML 文件")
        elif path.is_dir():
            result = convert_single(path, output_dir, **cache_opts)
        else:
            parsed = config.PARSED_DIR / args.target
            if path.name != args.target or not parsed.is_dir():
                raise FileNotFoundError(f"未找到 PDF、XML 或解析目录: {args.target}")
            result = convert_single(parsed, output_dir, zotero_key=args.target, **cache_opts)
        if not result:
            raise ValueError(capture.first or "转换失败")
        logger.info(f"  转换成功: {result}")
        return 0
    except Exception as exc:
        logger.error(f"  转换失败: {exc}", exc_info=not isinstance(exc, (ValueError, OSError)))
        if args.headless:
            emit_error(str(exc) or capture.first or "转换失败")
        return 1
    finally:
        if args.headless:
            logging.getLogger().removeHandler(capture)


if __name__ == "__main__":
    sys.exit(main())
