# VeriDiff — 高性能完全离线多格式文档相似度分析与差异比对系统

单机 B/S 文档核查系统，采用 SQLite WAL 单写。当前进入 **M2c 本地 MinerU 解析迁移**。详见[设计文档 v1.8](docs/pdf_similarity_design_doc_v1.7.md) 和[脱敏验证记录](docs/mineru_validation_20261221.md)。M3 双架构打包和 M4 真机验收尚未完成。

## 核心能力

- **输入格式**：PDF（MinerU 统一版面/文字/OCR/续接 + PDFium 独立可见性与签章隐藏副本）、DOCX（OOXML 原稿/接受后双视图 + 合段 + 表格行修订）、XLSX（公式与缓存值双通道，缺失缓存标 `UNKNOWN`）、PPTX（文本/表格/备注/隐藏页/图表缺口）、OFD（MinerU/DocVortex 原生解析 + GB/T 33190 容器缺字/签章/图片审计）、JPG/PNG/WebP/多页 TIFF、TXT/MD/CSV。
- **五种比对模式**：`all_to_all`（多对多查同 + 共享异常群体）、`one_to_many`（一对多查同）、`pair_diff`（跨格式找异 + 独立页眉页脚通道 + 跨页缝合 + 移动与块内修改）、`folder_pair_diff`（目录配对确认 + `GET R/summary` 未配对汇总）、`corpus_search`（隔离历史库版本检索 + 撤销即断访问）。
- **离线推理与视觉**：统一由本地 MinerU（+ DocVortex）负责 PDF、图片与 OFD 的版面、文字、OCR、阅读顺序、表头检测和续接关系；PDFium 提供独立可见性审计、签章隐藏副本与原页渲染。旧 RapidOCR、MNN 封装、PDF 纯电子快路径及启发式页眉缝合已移除。视觉比对支持 PDQ 256 位、Dihedral 8 方向与 DCT64。
- **五类离线导出**：懒加载自包含 HTML（数据与 DOM 分离，零外部资源）、归档 Word 证据报告（`docx`）、受限 Word 修订稿写回（`redline_docx`，内置双视图回读自检）、脱敏 JSON、防公式注入 CSV。
- **权限与安全**：项目/历史库授权域隔离、成员即时撤销、分片幂等上传、`Idempotency-Key` 冲突防护、`If-Match` 并发审阅锁、四类回执安全清理、离线纯 IP SAN 自签证书脚本 `tools/gen_lan_cert.sh`。

## 本地开发与验证

```bash
# 同步 Python 3.11 锁定环境
uv sync --frozen --extra dev --python 3.11

# 构建本地服务和离线烟雾测试所需的前端
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend run build

# 运行全量静态检查与测试
uv run --no-sync ruff check backend tests tools ci
uv run --no-sync pytest -v tests/

# 运行离线烟雾测试与 M0 耗时基准
uv run --no-sync python -m ci.offline_smoke
uv run --no-sync python -m tools.m0_benchmark

# 启动本机离线服务（默认仅监听 127.0.0.1:8000）
uv run --no-sync veridiff
```

在 Linux 离线包根目录运行 `./start.sh --config ./config/local.yaml` 可指定服务配置。当前运行包的 `--device cpu` 和 `--device auto` 均使用 CPU。

首次启动会自动应用数据库迁移。历史结果如果缺少单元与提取记录的绑定，预览和叠图接口会返回 `UNIT_NOT_FROZEN`。需要查看这些页面时，请按原配置重新核查。视觉找异对同尺寸原图执行零容差逐像素比较；两侧尺寸不一致或存在轻微扫描偏移/缩放时，自动执行纯 NumPy/Pillow 仿射配准（4×4 分块 FFT + 稳健加权最小二乘），未重叠区域以琥珀色显式警示，配准未通过安全门控时降级为 `VISUAL_ALIGNMENT_UNCERTAIN` 供人工复核。

## M2c 本地 MinerU 解析引擎

PDF、图片与 OFD 启用正文、关键字段或独立页眉页脚通道时，默认统一使用本地 MinerU（+ DocVortex）解析。快速查同使用 Flash，严格查同及找异使用 Basic，OFD 使用 DocVortex 原生解析（Flash 档位）。纯视觉任务不调用解析模型。

要复现真实标书找异的检查范围，请同时选中**正文原文、关键字段、独立页眉页脚、视觉与版面**。默认未勾选独立页眉页脚。页码单独保存，纯页码变化只在视觉核查中体现。结果概览展示实际引擎、档位、覆盖和待核原因。进入双栏审阅后，可以分别切换跨页证据的 A 侧和 B 侧原页。

选择“关键字段”后，能逐格回读的表格会显示原页行列。高亮框标示原页表格区域。扫描表格只有 OCR 文字时保留空格、换行和待核提示，不推算行列。结果概览按文件、通道和原因归组，连续待核页合并显示。同一页可能有多个待核原因，覆盖统计只扣一次。

对于 MinerU/DocVortex 已确认续接的表格，直接消费 DocVortex 原生表头检测结果（含单行与多行复合表头），整表网格核对失败时仍保留各页能独立核实的行列。逐格对账通过的重复表头续表发布正文格整表行列并参与跨分页与增删行对齐，续页重复表头保留原文和原页行列，整组仍保留 `MINERU_TABLE_GRID_REVIEW` 复核提示。旧任务需重新核查才能使用新定位。

人民币金额会保留原文并按元核对。`12万元` 改成 `15万元` 会报告金额变化，改成 `120,000元` 会标为格式变化。中文大写金额会核对到角、分。单独写在表头或其他格里的“万元”不会被当成零元，也不会自动套用到相邻数字。旧结果需重新核查才能应用新规则。

**核对待核页**　在“结果概览与矩阵”中点击某组的“查看原页”，左侧显示原页，右侧显示 MinerU 提取文字。翻页和下拉选择只遍历该组涉及的页码。签名字段、图章、表单、链接和其他批注按原因分别标框，取消“标出本组位置”即可查看未叠框的原图。旧结果可能没有定位框，重新核查后才会生成。

**核对盖章处的正文**　新建 MinerU 任务时，程序自动在临时 PDF 副本中隐藏图章批注和明确声明的签名字段，原件和视觉比对保留签章。待核页预览与双栏卷帘审阅器均支持按侧切换“原图”、“识别底图”与“隐藏全部批注”，核对章下金额、日期等内容；同时支持叠加 MinerU 独立印章框并折叠展开章内文字。“隐藏全部批注”也可能隐藏表单填写内容，只改变预览，不会重新识别。

扫描件、图片及类型不明的批注保留原有颜色和画面。MinerU 单独标出的印章文字可在预览中展开，不参与正文比对和关键字段提取。印章框与正文框相交时会提示复核。模型可能漏检或把章内文字混入正文，完全遮住的字无法从扫描图中恢复。旧结果沿用原有文字，需重新核查才能使用新规则。

**筛查重复批注**　默认显示全部待核页。签名字段、图章和其他批注有重复布局时，可用“按位置选看”先找少见位置。核对遮挡内容时建议用“按画面选看”，只有全部批注框位置相同，且显示和隐藏批注时框内像素分别相同，才合用一个代表页。点击“同位置”或“框内画面相同”可展开原页。“返回选看”回到代表页列表，“全部”恢复按页码浏览。选看保留单独页，不会自动通过任何页面。历史结果没有分组信息时仍可逐页查看。

批注提示中的画面变化指 PDFium 在 150 DPI 下开关整页批注后的像素差异，不能据此判断某个印章是否真实或签名是否有效。链接边框无法确认、位置缺失或对照失败时仍需复核。请在原文件中核实签章和交互表单。

找异时，同一张表在两个版本的分页位置可以不同。两侧网格一致、首行或首列行名能唯一对应时，正文和关键字段按整表行列核对，左右预览分别打开变化所在的原页。仅改分页不会产生这两个通道的内容差异。启用视觉通道后仍会报告页面布局变化。遇到同名同结构的多张表、无法核实的网格变化或续接不明时，保留原页片段供复核。

表格同时增删行和调整分页时，表头在两侧都唯一、无合并格、行名不重复且共同项目顺序一致，程序会尝试逐行核对。行名取首列，首列全为纯数字序号时取第二列。至少有两个共同项目，且相邻共同项目之间只有一侧增删时才采用这一路径。新增和删除行单独列出，共同项目按各自原格核对金额，不将相似名称直接当成移动。日期、金额等关键数值不作为行名。重复表头、改名与增删无法区分、行名调序或网格待核时保留原页片段。旧任务需重新核查。

默认配置已统一使用 `ocr.engine: mineru`。用 `GET /api/v1/capabilities` 检查 `mineru.available`。环境缺件时需要解析的任务返回 422 和 `MINERU_UNAVAILABLE`。解析失败会显式报错，不隐式回退。表格文字进入正文，独立的跨页单元格比对通道尚未开放。

### 自定义模型路径与多硬件加速

VeriDiff 直接复用 MinerU 4.4.6 原生硬件检测、集显实测校准与多后端路由（零重复造轮子），同时保持严格离线：

- **自定义模型路径**：可通过 `config/local.yaml` 的 `models.mineru_model_dir` / `models.root_dir`、环境变量 `VERIDIFF_MINERU_MODEL_DIR` / `VERIDIFF_MODELS_ROOT`、启动参数 `./start.sh --mineru-model-dir <目录>`，或在 Web 界面顶部点击「MinerU 就绪」打开**模型路径与硬件加速设置**弹窗配置并热生效。路径既支持指向父目录，也支持直接指向 `MinerU-4_models_onnx` 或 `MinerU-4_models_torch` 子目录；运行状态与校准缓存目录 `mineru_home_dir` 与模型目录分离，支持只读挂载的共享模型盘。
- **硬件自适应优化**：
  - **纯 CPU**：将 `intra_op_threads` / `inter_op_threads`（`0` 为按有效核数自适应）透传至 ONNX Runtime，并通过常驻可回收解析子进程消除多文档重复冷启动开销。
  - **CPU + 集显（Windows DirectML / Linux WebGPU）**：`device.mode: auto` 下由 MinerU 自动完成 6 样本一致性与加速比（≤0.8×）实测校准并持久化结论，不达标自动回退 CPU。
  - **独立显卡（DirectML / WebGPU / PyTorch CUDA / MPS / NPU / XPU 等）**：ONNX 路线下 ≥6 GB 独显自动免校准启用 DirectML / WebGPU；若独立环境安装了 PyTorch 加速器及 `MinerU-4_models_torch` 权重，设 `small_backend: auto` 或 `torch` 即可启用原生加速器。

### 独立环境准备与模型管理（支持一键脚本与自定义目录）

默认模型目录位于项目根目录的 `models/mineru/`（与 `runtime/` 解耦，便于独立升级或跨盘复用），支持通过统一脚本 `tools/manage_models.py` 管理环境、下载模型与导出离线包：

```powershell
# 1. 一键准备独立运行时（auto 在 Windows x64 默认安装 DirectML 加速，Linux x86_64 安装 WebGPU，可指定 cpu/directml/webgpu/torch）
uv run --no-sync python -m tools.manage_models setup-env --profile auto

# 2. 下载并校验基础模型（Flash / Basic 档位），默认写入 ./models/mineru（可用 --model-dir 自定义路径）
uv run --no-sync python -m tools.manage_models download --tier basic --source auto

# 3. 可选：增量补下载本地离线 VLM（约 1.18 GB），解锁 Standard / Advanced 档位
uv run --no-sync python -m tools.manage_models download --tier standard --source auto

# 4. 查看当前模型路径、就绪档位与本机硬件探测结果
uv run --no-sync python -m tools.manage_models status

# 5. 导出纯净离线模型包（自动过滤 .cache，附 .sha256，供无网生产机解压即用）
uv run --no-sync python -m tools.manage_models export-bundle --bundle all --format both --output-dir dist/models
```

### GitHub Releases 自动构建与解压即用

- 推送版本标签（例如 `git tag v0.1.0 && git push origin v0.1.0`）或在 Actions 手动触发 [.github/workflows/release.yml](.github/workflows/release.yml) 会自动完成：
  - **独立长期模型 Release**（按 `mineru_manifest.json` 自动派生标签，如 `models-mineru-4.4.6`）：仅在首次或升级 MinerU 版本时下载并打包 `basic` + `vlm` 通用模型包，后续发版**秒级跳过模型下载**直接复用；
  - **三端便携程序包**（内置便携 Python + `runtime/mineru-env` + 预构建前端 + `start.bat`/`start.sh`）：`windows-x64`、`linux-x86_64`、`linux-aarch64`；
  - **三端解压断网复测**：Windows 解压实测 + Linux x86_64/ARM64 在 `debian:10-slim --network none` 下自动拉取 `basic` 模型包跑通 `ci.offline_smoke --mineru`，随后发布程序 Release 与 `SHA256SUMS.txt`。
- 终端用户下载程序包与模型包解压至同一目录（或任意自定义模型目录），Windows 双击 `start.bat`、Linux 运行 `./start.sh --local` 即可离线使用；后续小版本升级只需替换程序包，复用原有 `models/` 与 `data/` 目录。

### 校验与复测

运行时由适配器配置本地模型路径并关闭遥测。主环境按 [MinerU 清单](backend/pipeline/mineru_manifest.json) 校验依赖版本、模型文件和字典。模型、缓存与样本均不进入版本库。启动前可在项目根目录执行以下命令。

```powershell
uv run --no-sync --frozen python -c "from backend.adapters.mineru_adapter import verify_runtime; print(verify_runtime())"
uv run --no-sync --frozen pytest -p no:cacheprovider --basetemp="runtime/pytest-$(Get-Date -Format yyyyMMddHHmmssfff)" tests/test_mineru.py
# 只复测签章分离。已配置本地 MinerU 时用两档读取无原生文字层、金额被图章遮住的合成 PDF
uv run --no-sync --frozen --offline pytest -p no:cacheprovider --basetemp="runtime/pytest-$(Get-Date -Format yyyyMMddHHmmssfff)" tests/test_mineru.py -k "ocr_copy or ocr_view or seal_text or under_stamp"
# 复测续表分页、重复表头和原页定位。已配置本地 MinerU 时也会生成合成报价表并通过 API 调用 Basic
uv run --no-sync --frozen --offline pytest -p no:cacheprovider --basetemp="runtime/pytest-$(Get-Date -Format yyyyMMddHHmmssfff)" tests/test_mineru.py -k "repaginated or local_table_grid or repeated_table_header or table_review_preserves"
# 仅在需要验证本地 VLM 高档位（standard / advanced）真实可用性时显式开启（日常回归默认跳过以节省耗时）
$env:VERIDIFF_TEST_VLM = "1"; uv run --no-sync --frozen --offline pytest -p no:cacheprovider tests/test_mineru.py -k "test_local_mineru_vlm_tiers_availability"
uv run --no-sync --frozen python -m ci.offline_smoke --mineru

# 仅在本地拥有对应的 10 份标书时运行。默认抽查更正版各 12 页，--full 检查这两份的全部 192 页，--cross-medium 检查 S07(89页电子版) vs S08(90页盖章扫描版)
uv run --no-sync --frozen python -m tests.verify_mineru_bids "本地样本目录" --full
uv run --no-sync --frozen python -m tests.verify_mineru_bids "本地样本目录" --cross-medium

# 10 份标书双档全量对照，按文件和档位续跑。须在部署准备时缓存临时采样依赖
uv run --no-sync --frozen --offline --with "psutil==7.2.2" python -m tests.benchmark_mineru_bids "本地样本目录"

# 以下只读命令要求原基准带 --keep-records。对照旧版可见性规则时使用这一条
uv run --no-sync --frozen --offline python -m tests.benchmark_mineru_bids "本地样本目录" --compare-visibility

# 仅修改字段提取规则后，复用同一批区块对照字段数，并重新校验原文、页码和位置
uv run --no-sync --frozen --offline python -m tests.benchmark_mineru_bids "本地样本目录" --compare-fields

# 检查规则和统计项一致时，可严格复验全部逐页统计
uv run --no-sync --frozen --offline python -m tests.benchmark_mineru_bids "本地样本目录" --recheck
```

全量基准按[样本顺序和页数](docs/mineru_validation_20261221.md)核验输入。结果保存在 `runtime/mineru-benchmark/<解析脚本摘要前16位>/`。默认只保存统计、校验信息和匿名编号。需要在受控本机核对原始区块时可加 `--keep-records`，生成的 `*.records.json` 含原文，应与原标书同等保护。请串行运行模型测试与性能基准。

三种只读命令都校验样本、解析环境、原始区块摘要和页序，保留历史计时和检查点。

- `--recheck` 要求复算统计完全一致。旧版基准缺少批注明细也会触发报错。
- `--compare-visibility` 允许 PDF 可见性原因和批注统计变化，列出通过状态改变的页码，其余逐页统计和字段检查必须一致。
- `--compare-fields` 要求检查清单中除字段提取和基准脚本外的代码摘要相同。只允许字段分类计数、有原页行列和整表行列的字段数变化。字段原文回读失败、缺少区域框或逐页统计变化均会报错。相同计数不能证明字段值相同。

直接运行全量基准会重新测量并更新不匹配的检查点。签章分离改变了模型输入、跨页边界和正文统计，须先用新版运行基准，旧版检查点仅供历史对照。

主项目的 `uv sync` 不安装可选环境。开发机已完成 10 份标书的双档全量推理与只读复验，详见[实测结果与待核原因](docs/mineru_validation_20261221.md)。切换默认引擎前仍需核实待核证据并完成系统级断网验收。旧路径保留至打包和目标机验收完成。

## 局域网纯 IP 离线证书生成

```bash
./tools/gen_lan_cert.sh 192.168.10.25 ./config/certs
```

## 双架构 CI 与断网复测

推送至公开 GitHub 仓库后，`.github/workflows/ci.yml` 自动执行：
1. `gitleaks` 防泄密与私密文件门禁；
2. `ubuntu-24.04` (x86_64) 与 `ubuntu-24.04-arm` (aarch64) 原生双架构回归；
3. 主分支分作业构建离线包并在 `debian:10-slim`（`glibc 2.28`）下以 `--network none` 断网复测。
