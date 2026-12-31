# 论文转换与桌面阅读回归

2026-12-31 · Windows x64 · 采用固定解析缓存和隔离输出目录。以下数字只描述本地回归集，原始论文、用户书库和服务凭据均不随仓库分发。

## 解析与导入

- 独立 CLI 默认使用 `PaddleOCR-VL-1.6`。指定 `--provider paddleocr --model PaddleOCR-VL-1.8` 可显式选择 1.8。SageRead 0.5.2 候选版保留桌面默认选项 MinerU VLM，用户选择百度时传入 1.8。这里说的是论文导入。
- 模型字段只说明请求内容。管线可能重试或切换引擎，核对单次结果时请查看 `parse-source.json` 和 `conversion-audit.json`。旧缓存缺失的信息无法倒推。
- 表格的原页裁图可用于核对单元格。正文链接会按目标校验，无法区分的引文保留文本。双栏、续表、公式和图注仍需对照原文。
- 对已标注的论文先保留原稿。重新解析会改变分块与文字，不能保证所有旧批注都能定位。

## 本轮核对

| 路径 | 结果 |
| --- | --- |
| 自动化测试 | 439 项中 438 项通过，1 项因缺少指定历史书稿跳过。 |
| Windows CLI 批量离线转换 | 125 篇的 2,594 个文件与冻结的候选基线相同。严格质检依然报出 19 项问题和 52 项待复核提示。 |
| 单篇导入协议 | 27 篇均产生一次完成事件，其中一篇保留了内容可能不完整的警告。 |
| XML | 6 份样例中 161 处跳转均有目标。 |
| PaddleOCR 本地回放 | 使用已记录的结果核对请求、图片下载和裁图。18 份样例的 146 个输出文件在 Python 和打包程序之间一致。 |
| SageRead 候选版 | 在 125 篇上核对原文、模拟译文、双语视图，每种视图均有 6,088 处引文链接。613 个旧定位中 612 个可确认，1 个缺少原文匹配，保留待核。 |

## 复核方法

在已安装依赖的仓库根目录可运行以下命令。批量测试需自行准备有权使用的缓存并设置 `ZOTERO_PARSED_DIR`，每次选用不同的输出目录。严格质检在发现问题时会返回非零退出码。

```sh
python -m unittest discover -p "test*.py"
python pipeline.py data/xml_fixtures/jats_mathml_sample.xml --offline -o output_xml
python pipeline.py --all --offline --provider mineru -o output_compare
python qc_scan.py output_compare --strict --review --json
```

本轮未向云端上传论文，未测服务可用性、实时费用和机器翻译质量。`--no-llm` 仍允许联网，纯离线复测使用 `--offline`。
