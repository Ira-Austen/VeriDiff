# VeriDiff 本地模型目录

本目录用于存放完全离线运行所需的本地模型权重（所有权重文件均已加入 `.gitignore`，不纳入版本库）。

## 目录结构

```text
models/
├── mineru/
│   ├── MinerU-4_models_onnx/          # 基础 ONNX 小模型（Flash / Basic 档位，约 700 MB）
│   ├── MinerU2.5-Pro-2605-1.2B-GGUF/  # 可选本地离线 VLM（Standard / Advanced 档位，约 1.18 GB）
│   └── MinerU-4_models_torch/         # 可选 PyTorch 小模型（CUDA / 国产 NPU 场景）
├── semantic/                          # 可选语义扩展模型
└── layout/                            # 可选版面扩展模型
```

## 快速准备或自定义路径

- **从 Release 离线包解压**：下载 Release 中的 `veridiff-models-basic-*.zip/.tar.gz`（及可选 `veridiff-models-vlm-*.zip/.tar.gz`）解压至本目录即可。
- **使用脚本在线下载（部署准备阶段）**：
  ```bash
  python -m tools.manage_models download --tier basic
  # 可选：补下载本地 VLM 解锁 standard / advanced 档位
  python -m tools.manage_models download --tier standard
  ```
- **自定义模型目录**：若将模型存放在其他磁盘或共享只读目录，可通过 `config/local.yaml` 的 `models.mineru_model_dir`、环境变量 `VERIDIFF_MINERU_MODEL_DIR`、启动参数 `--mineru-model-dir`，或在 Web 界面顶部「模型路径与硬件加速设置」中指定。
