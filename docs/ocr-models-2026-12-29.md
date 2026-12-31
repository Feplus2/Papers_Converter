# 论文 OCR 接口与模型 ID 复核

> 下文记录 12 月 29 日实测前的配置。当天后续的 170 页次 OCR 对照建议新导入优先试用 `PaddleOCR-VL-1.8`，MinerU 标准接口当次未通过鉴权。SageRead 0.5.2 候选版中，选择百度会显式传入 1.8。参见[转换与阅读回归](reader-integration.md)。

2026-12-29 · 适用于 Papers_Converter 和本机 SageRead 论文导入。依据为厂商公开资料、本机源代码、五份可执行文件中的默认常量、HTTP 发送前的请求截获。未查询个人账户，未向厂商提交论文，未测线上效果、配额或费用。

**建议维持 SageRead 首选 MinerU 云端 `vlm`。下一次投入有限的云端额度时，优先对照百度 `PaddleOCR-VL-1.8` 和当前的 `PaddleOCR-VL-1.6`。** 先确定哪一版减少了读者翻回 PDF 核对数字、图表和段落的次数，再考虑换默认值。已入库且有批注的论文留在原处。

## 本机实际会发什么

| 入口 | 发往解析服务的模型字段 | 结论 |
|---|---|---|
| SageRead 论文默认 `mineru` | MinerU `model_version="vlm"`，`files[0].is_ocr=true`，启用公式和表格 | 本机请求没有传 `2.5` 或 `4`，当前公开接口仍推荐这个别名 |
| 旧设置 `mineru-pipeline` | `model_version="pipeline"`，`is_ocr=false` | 桌面桥仍兼容。它与默认路线的 OCR 开关也有差异 |
| 独立 CLI 默认、SageRead 选百度且无其他覆盖 | AI Studio 异步任务 `model="PaddleOCR-VL-1.6"` | 是明确的旧模型 ID，接口也接受 1.8。项目配置维持 1.6 |
| CLI 显式指定 `--provider paddleocr --model PaddleOCR-VL-1.8` | `model="PaddleOCR-VL-1.8"`，方向分类、文档展平、图表识别三个选项均关 | 已核对 multipart 请求、模拟轮询、模拟 JSONL 解析和产物记录。真实服务返回仍需抽样 |
| CLI 选用 `glm` | 智谱 `model="glm-ocr"` | 现有适配器固定使用此值，其他 `--model` 参数不会切换模型。SageRead 不作为可选项，自动兜底也不选它 |

**三个容易混淆的地方**

1. SageRead 的 `converter-store.ts` 默认选 MinerU。`packages/app/src-tauri/src/core/paper_converter.rs` 的普通 MinerU 分支传 `--provider mineru`，不传 `--model`。选百度时这个桥接层连 `--provider` 也省略，依赖 sidecar 默认值。进程环境或可执行文件旁的 `.env` 可能改变结果，特别是 `OCR_PROVIDER`。显式指定两项参数适合做对照。本次没有改用户设置、移动端分支或生产 sidecar。
2. 独立转换器从命令行、进程环境、`.env`、内置默认值依次取值。开发环境、`dist`、两个 SageRead 工程的随附程序、12 月 28 日和本次候选程序中的默认值一致。这里只核实本机代码与构建目录，未检查实际安装路径、账户选择或用户最近一次云端请求。新生成的 `parse-source.json` 和 `conversion-audit.json` 记录本次实际采用的引擎与请求模型。历史缓存缺失的信息不能据此追认。
3. `--no-llm` 关闭辅助模型，PDF 仍可能上传。`--offline` 才禁止联网，无法用它测试新云模型。单篇 `--headless` 的质量检查可能重试或换引擎，默认引擎和交付稿来源应分开看。即使不用 `--headless`，极端重复也可能触发退化保护。

## MinerU 的四个版本号

| 层次 | 查到的事实 | 对项目的含义 |
|---|---|---|
| 开源程序 | 核对时 GitHub 最新稳定发布为 [4.5.6](https://github.com/opendatalab/MinerU/releases/tag/mineru-4.5.6-released)，发布于 12 月 26 日。[4.0 迁移说明](https://github.com/opendatalab/MinerU/blob/master/docs/zh/reference/migration_4.md) 改用 Flash、Basic、Standard、Advanced 四档，后两档仍使用 VLM | 版本更新会影响输出结构和坐标。4.5.6 的 Middle JSON 2.1 区分图文整体框和主体框。本项目当前消费云端 Content List，不应直接套用本地部署的字段迁移 |
| 自部署 HTTP | [4.1 迁移说明](https://github.com/opendatalab/MinerU/blob/master/docs/zh/reference/migration_4_1.md) 调整了自部署任务协议，采用 V1 Tasks | 如果未来自部署，需要新的任务和结果适配。它无法替代现有云端调用中的单个参数 |
| 公有云 API | 本项目经 `/api/v4/file-urls/batch` 上传，`/api/v4/extract-results/batch/{batch_id}` 取结果。[标准版](https://mineru.net/doc/docs/)和[专业版](https://mineru.net/doc/docs/index_pro/)均列出 PDF 用 `vlm` 或 `pipeline`，`MinerU-HTML` 用于 HTML。标准版开头推荐 `vlm`，部分参数表默认值与说明不一致 | 明确传 `vlm`。URL 的 `v4` 表示接口协议。没有证据可以把它或 `vlm` 等同于某套权重，也没有依据改传 `4`、`4.5.6` 或 `advanced`。官方标准文档提及每日 2,000 页最高优先级，用完降低优先级，不能按固定免费上限宣传 |
| 客户端 | [mineru-open-sdk](https://pypi.org/project/mineru-open-sdk/) 核对到 0.2.5，项目依赖与本机安装一致。[适配器](../stage1_mineru.py) 调用 `client.extract` | 更新 SDK 和更换云端识别模型是两个独立操作。未发现本项目锁定旧版 2.5 权重的参数，也未找到服务端承诺 `vlm` 一定映射到当前最新权重的说明 |

## 百度和智谱

[AI Studio 异步任务文档](https://ai.baidu.com/ai-doc/AISTUDIO/fml7mozw5) 列出了 `PaddleOCR-VL-1.8`、`1.6`、`1.5`、不带小版本的 `PaddleOCR-VL` 及 `PP-StructureV3/V4`。代码使用 `paddleocr.aistudio-app.com/api/v2/ocr/jobs`。其他百度产品的[原地升级通知](https://ai.baidu.com/ai-doc/OCR/zk3h7xw5e)不能证明这个任务接口会把显式指定的 1.6 换成 1.8。也没有假定无版本 ID 总指向最新版本。

百度的[1.8 发布说明](https://ai.baidu.com/support/news?action=detail&id=3293)介绍了新版 PP-DocLayoutV4、四点框、几何矫正和阅读顺序改进。这使它适合试双栏、表格和公式密集的论文。项目的[百度适配器](../stage1_paddleocr.py)按 `prunedResult.parsing_res_list` 取块，依靠四个数的 `block_bbox` 匹配 `markdown.images` 的图片键。[图组重裁](../figure_merger.py)沿用历史实测的 2 px/pt。线上 1.8 实际返回的矩形、图片键、页序与像素尺度需要核查。模型支持多边形不等于该接口已改变默认返回形状。

[智谱官方指南](https://docs.bigmodel.cn/cn/guide/models/vlm/glm-ocr)仍列出 `/api/paas/v4/layout_parsing` 与 `glm-ocr`。旧项目说明中的“下线”指本项目停止推荐、移出常用流程。没有据此推断厂商停服，也没有拿真实账号试可用性。此次统一了[模型请求标识](../ocr_provider.py)和缓存记录，避免把被适配器忽略的覆盖值写入来源。

## 成本最低的后续对照

- 先选允许上传的公开页，覆盖双栏、跨页表格、图组密集、上下标公式四类。建议每类两份连续双页，共 16 页。先跑一份图表混合的两页烟测，确认内容块和图像都能落盘再继续。1.6 与 1.8 各一轮共 32 页，若再加同日 MinerU 基线则共 48 页。数字只算首轮输入，不含重试和替代引擎。
- 各组用相同 PDF 字节、不同输出目录，显式传 provider 与 model。隔离其他引擎凭据，禁用辅助模型。记录首次返回、最终来源、时间、计费页数、重试数和最终完成状态。不要把不同厂商兜底得到的交付稿算作被测引擎的结果。保留原始响应摘要与归一后的块列表，按页对照。
- 先看漏图、漏行、数值单位、跨栏乱序、公式上下标和图表裁切。逐项对照原 PDF，再评估每篇需要多少人工修订、是否破坏原始链接和阅读批注。有关键漏项先保留当前默认。小样本有净收益才扩展到未参与调参的新论文，避免批量重转旧书库。
- [五项离线请求测试](../test_ocr_contract.py)可以随时在仓库根目录复跑。使用合成单页 PDF、临时文件和假凭据，在 HTTP 传输边界截获请求，验证模型字段、文件上传、模拟结果和缓存来源。它能验证本机请求构造，不能证明厂商的在线模型版本、正确率或费用。

```powershell
.\.venv\Scripts\python.exe -m unittest -v test_ocr_contract
```
