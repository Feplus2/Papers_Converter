"""转换器自己的溯源清单。正文仍可单独阅读，逐项疑点不触发重新提交 OCR。"""
import hashlib
import json
import math
from pathlib import Path

AUDIT_FILE = "conversion-audit.json"
CACHE_FILE = "parse-source.json"
SPACES = {"mineru": "normalized-1000", "paddleocr": "pixels-144dpi"}


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def write_cache_origin(folder, pdf, content_list, engine, model, ocr):
    """只记选中的解析结果与源文件的配对，不保存路径、凭据或完整请求参数。"""
    origin = {"version": 1, "pdf_sha256": digest(pdf), "content_sha256": digest(content_list),
              "engine": engine, "model": model, "ocr_requested": bool(ocr),
              "coordinates": SPACES.get(engine)}
    (folder / CACHE_FILE).write_text(json.dumps(origin, ensure_ascii=False), "utf-8")


def new_audit(source, content_list, space, *, inferred=False):
    origin = {"format": source.suffix.lower()[1:] if source else "cache",
              "sha256": digest(source) if source and source.is_file() else None,
              "content_sha256": digest(content_list), "coordinates": SPACES.get(space),
              "coordinate_source": ("inferred" if inferred else "supplied") if space in SPACES else None}
    cached = content_list.parent / CACHE_FILE
    if origin["format"] == "xml":
        # XML 临时产物含配图解析路径；同一份 source.xml 打包重转时路径可以改变。
        origin.pop("content_sha256")
    if source and origin["format"] == "pdf" and cached.is_file():
        info = json.loads(cached.read_text("utf-8"))
        if (not isinstance(info, dict) or info.get("version") != 1
                or info.get("pdf_sha256") != origin["sha256"]
                or info.get("content_sha256") != origin["content_sha256"]):
            raise ValueError("解析缓存与原 PDF 或内容摘要不一致，请重新解析，避免混用两份论文")
        space = info.get("engine")
        origin.update(coordinates=SPACES.get(space), coordinate_source="cache",
                      engine=space, model=info.get("model"), ocr_requested=info.get("ocr_requested"))
    return {"version": 1, "source": origin, "tables": [], "links": {}, "changes": [], "review": []}, space


def region(i, item):
    """所有页码 1 基，源块序号 0 基。未提供的坐标不猜。"""
    page = item.get("page_idx")
    part = {"block": i, "page": page + 1 if type(page) is int and page >= 0 else None}
    box = item.get("bbox")
    if (isinstance(box, (list, tuple)) and len(box) == 4
            and all(type(x) in (float, int) and math.isfinite(x) for x in box)
            and box[0] < box[2] and box[1] < box[3]):
        part["bbox"] = list(box)
    return part


def tag_sources(items):
    # 引擎输出不可变。尤其要在去页眉、切图或丢弃空文本之前标记原始序号。
    return [dict(b, _source_parts=[region(i, b)], _table_cue=False) for i, b in enumerate(items)]


def record(audit, code, *, changed=False, **details):
    if audit is not None:
        audit["changes" if changed else "review"].append({"code": code, **details})


def save_audit(draft, blocks, audit):
    """保留定位信息而非重复存储全文。序号指最终 IR，不能当作阅读器的批注索引。"""
    audit["markdown_sha256"] = digest(draft)
    audit["paragraphs"] = [
        {"index": i, "parts": b.source_parts,
         "sha256": hashlib.sha256(b.content.replace("\n", " ").strip().encode()).hexdigest()}
        for i, b in enumerate(blocks) if b.kind == "paragraph"]
    paras = audit["paragraphs"]
    joins = [part for para in paras for part in para["parts"] if part.get("joined")]
    audit.setdefault("reading_order", {}).update(
        paragraphs=len(paras), traced=sum(bool(p["parts"]) for p in paras),
        joins=len(joins), across_media=sum(bool(p["intervening_media"]) for p in joins))
    draft.with_name(AUDIT_FILE).write_text(
        json.dumps(audit, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n",
        encoding="utf-8", newline="\n")
