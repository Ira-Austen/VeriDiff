# VeriDiff M0 本地可行性验证报告

**日期**：2026-12-19 | **对应设计文档**：`docs/pdf_similarity_design_doc_v1.7.md`（§9.1 M0 放行条件）

## 1. M0 交付清单与验收状态

| M0 交付项 | 落盘位置 | 状态 |
| --- | --- | --- |
| 工程目录脚手架与 Python 3.11 + `uv.lock` 锁文件 | `pyproject.toml`, `uv.lock`, `.python-version`, `.gitattributes`, `start.sh` | 已完成 |
| 权威 SQLite WAL 建表迁移（单一事实来源） | `backend/storage/migrations/0001_init.sql` | 已冻结并通过迁移/回读测试 |
| SQLite 版本硬校验、单写器与分级持久化 | `backend/storage/db.py`, `backend/storage/writer.py`, `backend/storage/artifacts.py` | 已通过测试（SQLite `3.53.1`） |
| 权威 OpenAPI 3.1 接口契约（单一事实来源） | `contracts/openapi.yaml` | 已冻结并通过 `openapi-spec-validator` 校验 |
| 声明式 YAML 五类预设与严格校验器 | `profiles/*.yaml`, `backend/core/profiles.py`, `config/local.yaml` | 已通过测试（拒收重复键/未知键/可执行标签/模式冲突） |
| PDF 齐次坐标链、UTF-16 映射、纯电子快路径与转曲保护 | `backend/pipeline/geometry.py`, `backend/pipeline/coverage.py`, `backend/adapters/pdf_adapter.py` | 已通过 A02/A03/§9.2 反例测试 |
| 离线 RapidOCR 包装与精确输入缓存键 | `backend/pipeline/ocr_worker.py` | 已通过精确复用与跨域隔离测试 |
| PDQ 256 位 + Dihedral 8 方向召回 + DCT64 备用 | `backend/pipeline/visual.py` | 已通过 90°/180°/270°/镜像召回测试 |
| DOCX OOXML 双视图（`original`/`accepted` + 合段 + 表行修订） | `backend/adapters/docx_adapter.py` | 已通过 §9.2 反例与合段/表行测试 |
| 固定合成反例集与自动化测试套件 | `tests/fixtures/synthetic_samples.py`, `tests/test_m0_*.py` | **14 / 14 全部通过** |

## 2. 开发机实测环境与核心依赖快照

- **操作系统与 CPU**：Windows 11 x86_64 (`AMD64 Family 25 Model 33 Stepping 2`, Ryzen 5000 系列)
- **运行时**：CPython `3.11.15`（`uv` 锁定），内置 `sqlite3.sqlite_version = 3.53.1`（满足 §5.4 `>= 3.51.3` WAL-reset 修复基线）
- **核心离线依赖**：
  - `fastapi==0.168.3`, `uvicorn==0.58.0`, `pydantic==2.14.4`, `pyyaml==6.0.5`
  - `pypdfium2==5.15.2`, `python-docx==1.2.0`, `lxml==6.2.1`, `pillow==13.0.0`, `numpy==2.4.6`
  - `rapidocr==3.10.1`, `onnxruntime==1.32.0`, `opencv-python-headless==5.1.0.95`
- **本地离线模型文件核验**（零外联加载）：
  - `PP-OCRv6_det_small.onnx`：`9,929,594` 字节
  - `PP-OCRv6_rec_small.onnx`：`21,234,383` 字节
  - `ch_ppocr_mobile_v2.0_cls_mobile.onnx`：`585,532` 字节

## 3. 合成反例实测结果（§9.2 / A02 / A03）

| 反例 / 测试场景 | 实测观测结果 | 结论 |
| --- | --- | --- |
| 合同扫描页 `120,000.00` 改 `130,000.00`（`1754×1240`） | 仅 **161 像素**变化，PDQ 汉明距离为 **0**；精确 `input_digest` 缓存正确未命中并分别识别出 `120,000.00` 与 `130,000.00` | 通过（印证绝不可凭 PDQ 复用 OCR） |
| 合同扫描页 `180,000.00` + `28日` + `可以` + 勾选框 | 1,224 像素变化，PDQ 汉明距离为 **2**；独立 OCR 正确检出 `180,000.00` 与 `28` | 通过 |
| 混合 PDF（>120 字母数字原生字符完全一致 + 嵌图金额不同） | 命中 `HAS_RASTER_IMAGES(1)` 阻断快路径，裁图补 OCR 正确识别 `120,000.00` 与 `130,000.00` 且多边形回映至展示平面 | 通过 |
| 矢量文字转曲 PDF（0 文本对象、0 光栅图、高密度 Bezier 路径） | 命中 `DENSE_VECTOR_TEXT_SUSPECTED(1)` 阻断快路径并登记 `dense_vector_text` 必检补识别区 | 通过 |
| 旋转 90°/180°/270° 与镜像扫描页 | 单向 PDQ 距离 **128**（漏检）；8 方向 Dihedral 距离 **0**（准确召回） | 通过 |
| DOCX 插入/删除修订 + 删除段落标记合段 + 表格行增删 | 常规 `paragraph.text` 误读为“应付金额为元。”；双视图还原 `original`=“应付金额为120000元。”（5 段）、`accepted`=“应付金额为180000元。”（合段后 4 段） | 通过 |
| 仿射坐标链与生僻字 UTF-16 映射（含 `U+20000 𠀀`） | 往返误差 `< 1e-6 px`；UTF-16 偏移与 JS 切片精确一致 | 通过 |

## 4. `fast_similarity` vs `strict_audit` 初步耗时基准（中位数，5 轮预热 1 轮）

测试脚本：`tools/m0_benchmark.py`（单进程、ONNX Runtime CPU `intra_op=1, inter_op=1`、`use_cls=False`，输入为 `1754×1240` 合成 19 行合同页，不含 PDF 解码、并发、写库与导出）。

| 项目 | 档位 / 配置 | 检测张量 H×W | 中位数耗时 | 备注 |
| --- | --- | --- | --- | --- |
| 整页 OCR | `fast_similarity` (`max 736`) | `736 × 512` | **1,419.00 ms** | 21 行，金额 `120,000.00` 检出 |
| 整页 OCR | `strict_audit` (`max 960`) | `960 × 672` | **1,621.86 ms** | 21 行，金额 `120,000.00` 检出 |
| PDF 纯电子快路径检查 | 对象普查 + 原生文本抽取 | — | **3.05 ms** | 零渲染零 OCR，相对整页 OCR 提速 ~465× |
| PDF 矢量转曲检查 | 对象普查 + 路径聚类 | — | **1.98 ms** | 自动识别高密度非表格路径并转补识别 |
| PDQ 256 位单向指纹 | `numpy_pdq`（纯 NumPy） | 64×64 | **170.14 ms** | M1 可改用 `cv2.boxFilter` 或原生 C++ 将单页降至 ~5 ms 级 |
| PDQ Dihedral 8 方向查重 | `numpy_pdq` | 64×64 × 8 | **170.89 ms** | 8 方向额外开销仅 **0.75 ms** |
| DOCX 双视图解析 | OOXML 修订+合段+表行 | — | **8.49 ms** | — |

## 5. ARM64 / 后续阶段待解问题记录（§7.3, §7.5, §9.1）

1. **Linux ARM64 `pdqhash 0.2.10` 无预编译 wheel**：当前已在 `backend/pipeline/visual.py` 内实现可移植对称 Jarosz 256-bit PDQ + Dihedral 8 方向算法（`numpy_pdq`）及独立 `dct64_v1` 备用路径，确保 Windows 与 Linux aarch64 无构建依赖即可运行；M1 阶段需优化其图像盒滤性能（如借助 `cv2.boxFilter`）并在 M3 CI 中评估 `manylinux_2_28_aarch64` 下构建原生 `pdqhash` wheel 与同图位一致性比对。
2. **RapidOCR 3.10.1 内置 MNN 适配层不透传精度/线程参数**：已核实 `rapidocr/config.yaml` 中 `EngineConfig.mnn: {}` 为空；将在 M2b 按 §4.3 自建 `backend/pipeline/mnn_runner.py` 封装 `MNN.Interpreter` 与 `ScheduleConfig`。
3. **`fast_similarity` 3,000 页吞吐优化方向**：按 `PP-OCRv6 Small` 单线程 `1,419 ms/页` 测算，纯扫描 3,000 页要逼近 §4.1 理想目标，后续 M1/M4 需结合 Pass 2 跨页按宽分桶微批、多进程池、纯电子快路径及 `PP-OCRv6 Tiny` 精度/耗时校准后按真机实测定线。
4. **FastAPI TestClient 提示**：`starlette` 提示新版建议评估 `httpx2` 或保持测试夹具兼容，不影响服务运行时。
