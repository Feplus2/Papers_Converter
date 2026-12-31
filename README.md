# Papers_Converter

论文 PDF / XML → Pandoc Markdown 转换管线（SageRead 论文模块的上游 sidecar，与 books_converter 同级）。

输入：PDF（独立 CLI 默认 `PaddleOCR-VL-1.6`，SageRead 桌面默认选择 MinerU
云端 `vlm` 并请求 OCR）、出版社全文 XML（JATS / Elsevier 变体，
本地确定性解析，见"XML 管线"节）或已解析产物（`content_list.json`）。
输出：`{slug}/paper.md + images/ + source.pdf`（XML 输入时拷为 `source.xml`；
有参考文献区时附增量产物 `references.json`），格式契约见 SageRead `docs/paper-format-contract.md`。
[OCR 接口与实际模型 ID](docs/ocr-models-2026-12-29.md) 核对了 MinerU 云端与开源版本的区别、PaddleOCR-VL 1.8 对照方式和 GLM-OCR 的使用范围。
[转换与阅读回归](docs/reader-integration.md)说明了原表、引文、读序和桌面导入的测试范围与限制。上一阶段的[桌面实读与基线](docs/review-2026-12.md)另有记录。

## 快速开始

需要 **Python ≥ 3.10**（代码使用 `str | None` 联合类型语法）。

```bash
# 环境（必须用 .venv：全局 Python 缺 pypinyin，中文 slug 会退化成哈希）
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt          # Windows
# .venv/bin/pip install -r requirements.txt            # Linux/macOS

# 不需要令牌即可试跑的仓库样例
.venv/Scripts/python pipeline.py data/xml_fixtures/jats_mathml_sample.xml --offline -o output_trial
.venv/Scripts/python qc_scan.py output_trial --strict

# 单篇 PDF（会使用配置的云端解析引擎）
.venv/Scripts/python pipeline.py D:\papers\some.pdf

# 本地批量（Zotero 解析缓存目录，由 ZOTERO_PARSED_DIR 配置）
.venv/Scripts/python pipeline.py --all --offline -o output_trial

# 单篇（Zotero key 或已解析目录）
.venv/Scripts/python pipeline.py 26NNZJHX
.venv/Scripts/python pipeline.py F:\path\to\parsed\KEY

# 常用开关
#   --offline       只读本地来源，禁用云解析、LLM、Crossref 和 XML 远程配图
#   --no-llm        关闭 LLM，仍可提交 OCR、查询 Crossref 和下载 XML 配图
#   --no-ocr        提交 PDF 时不强制文字识别，仍会调用解析引擎
#   --skip-mineru   直接传 PDF 时只复用 _staging，缺缓存报错，适用于所有引擎
#   --provider X    指定 Stage 1 解析引擎（mineru / paddleocr，glm 仅手动指定）
#   --model X       显式选择云端模型（如 MinerU 的 vlm / pipeline，或 PaddleOCR-VL-1.8）
#   --no-links      仅关闭 PDF 原生链接，不关闭 XML 关系解析、原表或文献切分
#   --headless      单篇 PDF 或 XML 输出 JSON 行进度，普通日志写入 stderr
#   --limit N       批量模式只检查按目录名排序的前 N 个目录
#   -o DIR          输出目录（默认 ./output）
```

直接传 PDF 且启用 `--offline` 时，需要同一个输出根目录下已有匹配的 `_staging` 缓存。已有 `*_content_list.json` 的用户可直接传缓存目录或 Zotero key。`--all` 默认读取缓存，缺缓存或超出页数上限的目录单列为跳过。批次内有失败或没有一篇成功时返回非零退出码。`--all --reparse` 会重新提交 PDF，不能与 `--offline`、`--skip-mineru` 同用。

同名目录通过 Zotero key 或无 key 时的源文件内容辨别归属。重转同一篇时，`paper.md`、`references.json`、`conversion-audit.json`、`source.pdf` / `source.xml` 和整个 `images/` 都由转换器管理。请把手工笔记和自备图片放在这些路径之外。读序调整和文献重新切分可能改变阅读器的分块索引，重转有批注或译文的论文时请用独立的 `-o` 目录。

## 原表、文献与来源记录

- 有对应 PDF 时，表题前提供“核对原表”折叠区，跨页表按页保留图片。局部范围不可靠时显示“核对原页”。HTML 表格仍可检索和复制。“数值分行待核”提示有单元格可能合并了多行，请对照原图读取数值、单位和脚注。没有原件或出版方原表配图时不生成模拟原表。
- PDF 模式继续使用原有识别结果。转换器独立读取原 PDF 的文字、坐标和跳转。先核对参考文献，再给证据充分的正文、表内引文、上标和作者年份引用加链接。无原生内部跳转时不按数字猜链接。无编号文献用独立的 `bib-pdf-*` 锚点，保留印刷标签。
- 原页能验证的错序在清洗前局部纠正。`conversion-audit.json` 记录源文件和成品摘要、正文段落来源、表图、链接、改动 `changes` 与待核项 `review`。页码从 1 起，源块序号从 0 起。段落序号指转换器内部数据。头部 `source.coordinates` 描述来源框的单位，原表 `clip` 和 `body` 用 PDF 点。此文件供本地复核，阅读正文无需读取。
- 新生成的 PDF 解析缓存携带 `parse-source.json`，用于核对原件和内容摘要，记录引擎、模型、OCR 请求和坐标来源。缓存摘要不匹配时停止复用。旧缓存不回填未知参数，几何检查受坐标来源和可用文字层限制。手动指定 `--provider` 前请确认缓存的实际坐标单位。

## 配置（.env）

| 键 | 用途 |
|---|---|
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | LLM：补 abstract、标题结构分类、结构判定仲裁（可选） |
| `OCR_PROVIDER`(paddleocr) | Stage 1 解析引擎选择（契约见 `ocr_provider.py`；早期三方调研见 `docs/ocr-providers.md`） |
| `MINERU_TOKEN` / `MINERU_MODEL`(vlm) / `MINERU_TIMEOUT` / `MINERU_CHUNK_SIZE`(200) | MinerU 云解析（`MINERU_MODEL=pipeline` 换确定性 pipeline 后端——退化失控/内容缺失时的兜底角色，一般由管线自动切换，无需手动指定） |
| `GLM_OCR_API_KEY` / `GLM_OCR_BASE_URL` / `GLM_OCR_TIMEOUT` / `GLM_OCR_CHUNK_SIZE`(100) | GLM-OCR 仅供 CLI 显式调用。请求固定使用 `glm-ocr`，不参与自动兜底 |
| `PADDLEOCR_TOKEN` / `PADDLEOCR_API_URL` / `PADDLEOCR_MODEL`(PaddleOCR-VL-1.6) / `PADDLEOCR_TIMEOUT` | PaddleOCR-VL 解析（百度 AI Studio 异步 job API，有每日页数配额） |
| `FIGURE_MERGE`(on) | 图组并集重裁开关（见"图组并集重裁"节） |
| `TABLE_SOURCES`(on) | 随文导出原表图片和折叠入口。设为 `false` 可关闭，表格文字和 PDF 链接开关独立 |
| `PDF_LINKS`(on) | 解析 PDF 原生链接，`--no-links` 可对单次运行关闭 |
| `REFS_JSON`(on) | 输出参考文献侧文件，关闭后仍保留正文条目及锚点 |
| `ARTICLE_BOUNDARY`(on) | 脏 PDF 文章边界切分（见"结构判定"节） |
| `STRUCTURE_LLM`(off) | 结构判定 LLM 仲裁通道，复用 DEEPSEEK 配置（见"结构判定"节） |
| `MAX_PAPER_PAGES`(200) | 整书守卫：超页数拒收并提示走图书馆导入 |
| `ZOTERO_PARSED_DIR`（旧键 `PARSED_DIR` 兼容） | 已解析产物目录（Zotero 解析缓存，批量 `--all` 的数据源；请指向自己的缓存目录） |
| `ZOTERO_API_KEY` / `ZOTERO_USER_ID` / `ZOTERO_LIBRARY_TYPE` | 仅导出 CSL 时用 |
| `ZOTERO_CSL_JSON` | CSL-JSON 权威元数据缓存（默认 `data/zotero_csl.json`） |

## 元数据优先级（重要设计）

1. **Zotero/CSL-JSON 权威**：`author` / `container-title` / `date` / `citekey` / `title` 及 CSL 变量以它为准（`zotero_meta.py` 读 `data/zotero_csl.json`）。
2. 规则提取填缺口；`container-title` 仍缺且有 DOI 时走 CrossRef 兜底。
3. **LLM 只补 abstract**（Zotero 无摘要时）；无 Zotero 来源（PDF 拖入）时 LLM 才做全量提取。
4. slug：citekey 优先，否则 `姓氏+年份+标题首词`；碰撞加 zotero_key/哈希后缀。

刷新 CSL 缓存（库有变动时）：

```bash
.venv/Scripts/python export_zotero_csl.py      # 默认读项目 .env；可用 --env-file 指定其他 env 文件
```

## 管线结构

```
ocr_provider.py      Stage 1 引擎抽象：产物契约 + 注册表（早期多引擎调研见 docs/ocr-providers.md）
stage1_layout.py     layout 系引擎共享转换：标签映射、图注挂回图片块、公式伪影规范化
stage1_mineru.py     MinerU Provider：云解析（分片/重试）→ content_list + images
stage1_paddleocr.py  PaddleOCR-VL Provider：百度 AI Studio 异步 job API（≤1000 页/任务）
stage1_glm.py        GLM-OCR Provider：CLI 保留手动入口，不在自动兜底链中
stage1_xml.py        Stage 1 XML 适配器：JATS/Elsevier XML → content_list + images
                     + xml_meta + xml_references（本地确定性，无 OCR/VLM；见"XML 管线"节）
metadata.py          元数据（规则/LLM/CrossRef；Zotero 优先经 zotero_meta.py）
cover_detect.py      封面页判定统一实现（content_processor / metadata 共用）
article_boundary.py  脏 PDF 文章边界切分（默认开，见"结构判定"节）
structure_llm.py     结构判定 LLM 仲裁通道（默认关，见"结构判定"节）
content_processor.py 正文 IR：噪声清除、封面页检测、表格处理、标题层级重建、
                     图组编号、段落合并、跨页续表合并、游离图注绑回（含幻影
                     图注识别）、公式 \tag 伪影去重
figure_merger.py     图组并集重裁：碎图块 bbox 并集 → 源 PDF 整幅光栅化重裁（见专节）
conversion_audit.py  解析缓存校验、来源和局部修改记录
pdf_order.py         读序校验、图内文字与正文分离、文献的位置核对
table_sources.py     原表图、续页核对、表内公式与数值分行检查
table_citations.py   带原生跳转证据的表内文献链接
author_year.py       作者年份引文与无编号条目对齐
xml_links.py         出版社 XML 目标登记与前向引用解析
link_extractor.py    PDF 原生链接、页内文字定位与锚点
reference_parser.py  条目切分、同页文字层核对、DOI 与可选 LLM 字段提取
renderer.py          Pandoc MD 渲染（frontmatter/正文/图片复制，UTF-8+LF）
paper_output.py      目录归属校验、分阶段写入、失败回滚
slug.py              slug 生成（拉丁/拼音转写、citekey 优先）
quality_guard.py     解析退化检测（签名周期法，见下节）+ stage1 打回重解析
qc_paper.py          单篇产物 QC：WARN 级检查 + 严重级判据（交付前完整性闸，见专节）
qc_scan.py           验收门禁（见下）
progress_headless.py 无界面进度报告器（SageRead sidecar 的 JSON 行协议）
```

## XML 管线（stage1_xml.py，JATS / Elsevier 全文）

PDF 之外的第二条输入路：出版社全文 XML → 与 PDF 路径同构的 paper.md。
解析是本地确定性的（XML 自带语义结构，无 OCR/VLM、无退化重试、无完整性闸）；
产物与 PDF 引擎 staging 完全同构，下游 `convert_single` 全复用（paper-format-contract
契约不变，阅读器/向量化/翻译不感知来源）。

```bash
.venv/Scripts/python pipeline.py D:\papers\some.xml   # 按扩展名 .xml 自动分派
```

- **方言覆盖**：JATS（PMC/eLife/Hindawi 等，front/article-meta + body/sec +
  back/ref-list）；Elsevier `ce:` 变体（ScienceDirect 全文：ce:sections/ce:formula/
  ce:figure/ce:table/ce:bib）。
- **权威元数据直通**：front matter（xml_meta.json）经 zotero_meta 同通道注入——
  author/date/container-title 以 XML 为准（同 PDF 路径的 Zotero 权威语义）。
- **结构化参考文献**：`<ref-list>` 直接提取为 xml_references.json（references.json
  同 schema、`source="xml"`，比 PDF 路径的正则+LLM 重建可靠），可选 LLM 补齐字段
  （XML 结构化字段优先，冲突不覆盖）。
- **原生关系**按 JATS `rid` 或 Elsevier `refid` 查找对应类型的唯一目标。支持前向引用、可逐个配对的引用组、图表、章节、公式和脚注。标签与目标冲突、目标不存在或重复时保留可见原文并记录原因。`--no-links` 只控制 PDF。HTML 表格内跳转可使用 `table-*` 别名定位正文目标。
- **公式**：tex-math 优先，`mml:math` 走 mathml_tex 转换；graphic 形态公式降级占位。
- **图片**：本地 href 同目录/子目录拷入；Springer Nature 远端图（MediaObjects/ 相对名）
  按 DOI 规则构造 media.springernature.com URL 下载全图，失败走既定降级（图注文本保底）。
- 源 XML 拷为 `source.xml`。已解析的本地图随 `images/` 保存，`images/xml-media.json` 用源文件摘要校验 href 和图片文件名的对应关系。仅保留输出目录也能离线重转。未取得的外链图会保留图注，可用 `qc_scan.py` 排查。

fixtures 测试（`test_stage1_xml.py`，fixtures 在 `data/xml_fixtures/`：真实 PMC 双样本 +
Elsevier/MathML 合成样本）：meta / 公式双通道 / 段内公式拆块 / 本地图拷贝 / 结构化
参考文献 / convert_xml 端到端，离线可跑。

## 退化检测与打回重解析（quality_guard.py）

Stage 1 的 VLM 引擎在长枚举内容上偶发"模式延续"失控（真实事故：波长列从真实
1700 nm 被编造递增到 15800 nm；单词 fire 重复数百次），失控在引擎原始产物即存在。
检测用签名周期法（SageRead 侧 `utils/degenerate.ts` 的 Python 移植，阈值经实测调定）：

- 按行扫描，行长 < 200 不查；文本映射为粗签名（Unicode 字母→`a`、数字→`0`、
  空白折叠）后找短周期（4..50）连续重复 ≥10 次且覆盖 ≥300 字符——数字递增
  （`0000 aa, ` 周期）与精确重复在签名层同构，都能抓住；宽表分隔行
  （`|---|---|`，跨度有限）与正常论文不误中。
- **Stage 1 产物落地即检**：命中则重跑解析，最多 2 次（VLM 失控是随机的，
  原样重跑常能自愈；provider 的 `parse` 若显式声明 `temperature`/`seed` 形参，
  重试会自动升温/换种子——当前内置三引擎均无此形参，原样重跑）。
  headless 模式每次重试发 progress 事件（stage 1，
  detail=`检测到异常重复内容，正在重试 OCR（第 k 次）`），percent 不前进。
- **渲染前终检**：重试耗尽仍命中时不阻断输出，done 事件加 `"degenerate": true`
  （无命中则不加该字段），SageRead 侧据以提示换引擎重新解析。
  非 headless 模式用 WARNING 日志提示。复用缓存和离线运行不提交重试。
- **退化自动降级（2026-08-11）**：重试耗尽仍命中时，不再接受产物硬扛——
  自动换 MinerU pipeline 后端兜底重解析（确定性检测识别流水线，无生成式
  循环幻觉；公式/表格由识别模型处理，图片由 figure_merger 保整）。mineru
  引擎直接切 `model=pipeline`；其他引擎在已配置 MinerU Token 时换 mineru
  provider，未配置则维持原接受+打标行为。降级后产物按 mineru 语义走下游。

## 交付前完整性闸（qc_paper.py）

退化检测抓"重复失控"，抓不到"内容丢失"（真实事故：重解析 5 页 Science 论文
丢了 Figure 2/3 与若干段落，页锚标记只剩 3/5）。渲染产物定案前经
`qc_severe_findings` 检查图表编号、缺失图片文件、页锚稀疏等问题。页锚数
≤ 实际页数 × 0.6 时，再核对原 PDF 的连续长表和末页出版声明。单篇 PDF
经 `--headless` 在线解析时，严重问题触发下列处理。

1. **同引擎重试**与退化检测共用 `MAX_STAGE1_RETRIES` 次重试额度。
2. **换引擎兜底链**（`_fallback_candidates`）：优先另一家 VLM
   （paddleocr ↔ MinerU-VLM），MinerU pipeline 后端殿后；只列有 Token
   可用的引擎（项目未将 GLM 纳入此链）。已经尝试过的兜底后端跳过。
3. **择优交付**按正文是否退化、严重问题数、图表数、页标记数依次比较。
   各次解析独立暂存，最终正文、解析缓存和 done 事件取自同一次尝试。
4. 链尽仍不完整时照常交付，done 事件打标 `"incomplete": true` 并附
   `"qc_warnings"`（与 `"degenerate": true` 同通道），SageRead 侧据以提示。

单篇 PDF 先为每个候选稿生成规则文献条目。选稿后，只有交付稿进入辅助模型的文献字段补全环节，长列表仍按批处理。补全失败或条目的编号、原文、顺序不一致时保留规则文件。`--offline`、`--no-llm`、关闭 `REFS_JSON` 或没有辅助模型密钥时跳过。候选稿仍可能调用元数据或结构辅助模型。

仅当媒体存在且首条图片附注中的图号足够明确，才会识别 `Fig. 2 |Outcomes …` 这类竖线后缺空格的图题。遇到冲突时不改动。更改记录保存在 `conversion-audit.json` 的 `figure.caption_from_note` 中。

WARN 级检查（`qc_paper_md`，只打日志不阻断）：References 出现在正文节之前、
References 区超长单段（软换行堆叠）等结构异常信号。

## 图组并集重裁（figure_merger.py）

MinerU 布局检测会把一张 Figure 拆成多个块（子图 a/b/c 各一块，合并阈值官方
硬编码无开关；PaddleOCR 也会把 panel 进一步拆成碎片）。本模块把**同页连续
图片块**就近归组（中间只夹 ≤20 字符的面板字母/碎片不打断，图注/正文段落等
大文字块才断开；带真图注的块是组界——2026-08-13 起不再依赖图编号词干，
编号本身可能错），组内 bbox 并集后从源 PDF 整幅光栅化重裁为一张（区域
光栅化≠拼接碎图，无损无接缝、矢量图天然覆盖）。版式守卫：跨页/纵向跨度
>75% 页高/面积>90% 页的组保守不动；合并失败一律保持原产物。
坐标空间（`convert_pdf` 按实际解析引擎传 `coord_space`）：

- **mineru**：content_list bbox 为 0-1000 归一化（退化降级后产物同此语义）
- **paddleocr**：block_bbox 为 API 页渲染像素，实测 2 px/pt（144 DPI，
  值/2 即 pt；经 stage1_layout 透传入 content_list）
- 其他 provider（含 GLM）：坐标单位未核实，整体跳过合并保持原产物

`FIGURE_MERGE` 默认开。直接传入解析目录、Zotero key 或 `--all` 复用缓存时，
默认保留碎图，确认缓存的坐标单位和引擎一致后可显式指定
`--provider mineru` 或 `--provider paddleocr` 启用重裁。混合来源的缓存请分开处理。
重裁需要原始 PDF，结果只写入输出目录。
前两页的小图只有在无图注和脚注，且能匹配出版导航链接或同排的引用与在线阅读按钮时，才会作为导航图标跳过。

## 结构判定：封面 / 文章边界 / LLM 仲裁

事故复盘与 spec 见 `docs/structure-detection.md`（2026-08-12 整页丢失事故：
旧封面判定把期刊页眉高频词凑对误判，正文第二页被整页静默切除——换任何
OCR 引擎都复现，根因在引擎产物之后的规则层）。现行三个模块层层收紧，
宁可漏切噪声也绝不误杀正文：

- **cover_detect.py**：封面判定根修——只判 page 0；仓库模板关键词命中 ≥3
  才考虑；正文信号（image/equation/table 块、长散文、section 编号标题）
  一票否决；权威标题/DOI 元数据锚定且标记偏弱时否决。
- **article_boundary.py**（`ARTICLE_BOUNDARY` 默认开）：脏 PDF（"杂志截页"
  类——标题前挂上一篇的结尾与参考文献，本文 References 后跟下一篇的开头）
  的文章边界切分。只吃锚点强信号：头切需权威标题锚点且锚点前有足量他文；
  尾切保护 References 后的固定段标题（Acknowledgments/Appendix 等仍是合法
  结构）。对末页共栏且阅读顺序交错的情况，要求目标标题、前后两份不同的页脚 DOI、
  左栏文献表、分离的坐标和右栏新标题及署名同时支持切分。每次切除输出 INFO 日志。
- **structure_llm.py**（`STRUCTURE_LLM` 默认关）：规则到达极限后的 LLM
  仲裁通道（复用 DEEPSEEK 配置，纯文本、低 max_tokens）。保守裁决——
  LLM 判"非封面"可撤销规则的封面判定，判"是封面"需规则同判或高置信才
  生效，失败或解析异常保留规则结果。默认关闭，可针对特定版式单独验证。

## 验收门禁

```bash
.venv/Scripts/python qc_scan.py [output_dir]
.venv/Scripts/python qc_scan.py output_trial --review --json --strict
```

机械检查：frontmatter 必填字段、表格组对账（跨页续表算一组，与 converter 同判据）、
图片缺失或重用、正文 `<sup>/<sub>` 残留、CR 字符、非法 `$^{\*}$`、H1 数量、
站内链接与锚点、文献编号、表内数学语法、已有来源记录的正文与原件摘要及 XML 图注占位。
可检查单篇或整批。默认只报告，`--strict` 在未找到论文或 `issues` 非空时退出码为 1。
`--review` 另列来源记录中的待核项，`--json` 输出完整清单。`review` 不改变退出码，同一根因可能出现在两份清单中。
注意表组对账的"源"是解析缓存目录（`ZOTERO_PARSED_DIR`，不存在时自动跳过
该项），跨引擎对比会虚增异常。

## 测试

```bash
.venv/Scripts/python -m unittest discover -v
```

- `test_quality_guard`：退化检测 + 完整性闸（真实事故样本/正常样本/合成样例
  + 桩 provider 全链路重试协议，离线可跑；真实样本经 `SAGEREAD_BOOKS_DIR`
  指定，未设置时自动 skip）
- `test_cover_detect`：封面判定回归（合成样例自包含，任何环境可跑；真实
  事故样本经 `ZOTERO_PARSED_DIR` 指定，未设置时自动 skip）
- `test_article_boundary`：脏 PDF 边界切分（stub IR 块，无外部依赖）
- `test_equation_tags`：公式 `\tag` 去重（含编号拆行伪影的真实事故形态）
- `test_stage1_xml`：XML 管线（fixtures 见"XML 管线"节，离线可跑）
- `test_pipeline`、`test_providers`、`test_qc_scan` 覆盖模拟引擎、命令行、缓存、落盘回滚与验收
- `test_links`、`test_reference_parser`、`test_content_fixes` 覆盖页面文字对齐、文献、图表和数学表达式
- `test_source_tables`、`test_native_citations`、`test_xml_relations`、`test_pdf_order` 覆盖续表、原链、冲突、读序和拒绝自动修复的反例

## 已知局限（诚实清单）

- **图片与图注**仍需抽查。跨页、面积过大、多个图号冲突的组会保留碎图。
  头像、末尾集中收录的图版、无文字层的扫描件仍可能错配。离线 XML 可能只有图注。
- **原表预览**会增加图片体积。原图可用于校对，机器表格的数值与行列对应关系仍须核实。长表显示、译文内链与旧批注的定位取决于阅读器版本。
- **文献编号**依赖版式和可核对的文字层。单双栏顺序错误、缺行、补充材料重新编号均需复核。
- **脚注**按 SageRead 支持的 Pandoc 定义保留。没有正文调用点的脚注在 Pandoc 单独导出时会警告并可能不显示。
- **MinerU 版面缺陷**：双栏页正文可能被并进表格 HTML（已按判据拆出，但保守判据不保证全覆盖）；
  公式里的 legacy TeX 命令（`\bf/\cal/\sf/\tt/\textcircled`）pandoc/KaTeX 有警告（待扫荡）。
- **Zotero 数据缺口**：个别条目缺 container-title/date/abstract（管线只能兜底到 CrossRef，
  补条目才有解）；整书条目（>200 页拒收；≤200 页的书章会收但元数据是书级）。

## 提交与维护约定

- 产物目录 `output/`、缓存 `data/`、`.venv/`、`.env` 均在 .gitignore，不入库。
- 批量重转一律用 `.venv/Scripts/python`（pypinyin 依赖）。
- 改动后跑 `qc_scan.py` + 抽查 2-3 篇通读（grep 扫不出的问题只有读能发现——五轮的教训）。

## 致谢

- [MinerU](https://github.com/opendatalab/MinerU)——上海人工智能实验室
  OpenDataLab 开源的文档解析工具，本项目的 OCR 解析基础（云 API 的
  vlm / pipeline 双后端）。
- [PaddleOCR-VL](https://github.com/PaddlePaddle/PaddleOCR)——百度开源的
  多模态文档解析模型（经百度 AI Studio 云 API 调用）。
- [PyMuPDF](https://github.com/pymupdf/PyMuPDF)——PDF 渲染与页面操作，
  图组并集重裁的光栅化基础。
- [pypinyin](https://github.com/mozillazg/python-pinyin)——中文标题 slug
  的拼音转写。
- [DeepSeek](https://www.deepseek.com/)——可选 LLM 后处理（补 abstract、
  结构判定仲裁）。

## 许可证

MIT，见 [LICENSE](LICENSE)。
