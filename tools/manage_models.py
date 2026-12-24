"""VeriDiff 模型与独立运行时统一管理 CLI（复⽤ uv 与 mineru-kit，供本地与 CI 共用）。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

from backend.adapters import mineru_adapter as mineru
from backend.core.runtime_settings import RuntimeSettings

REPO_ROOT = Path(__file__).resolve().parents[1]
MINERU_VERSION = "4.4.6"
DOCVORTEX_VERSION = "0.8.13"
ONNXRUNTIME_CPU_VERSION = "1.32.0"

BUNDLE_REPOS: dict[str, tuple[str, str]] = {
    "basic": ("MinerU-4_models_onnx", f"veridiff-models-basic-mineru{MINERU_VERSION}"),
    "vlm": ("MinerU2.5-Pro-2605-1.2B-GGUF", "veridiff-models-vlm-mineru2.5"),
}
SKIP_DIR_NAMES = frozenset({".cache", ".locks", "__pycache__"})


def _resolve_profile(profile: str) -> str:
    if profile != "auto":
        return profile
    system = platform.system().lower()
    machine = platform.machine().lower()
    if system == "windows" and machine in {"amd64", "x86_64"}:
        return "directml"
    if system == "linux" and machine in {"x86_64", "amd64"}:
        return "webgpu"
    return "cpu"


def _run(cmd: list[str], *, env: dict[str, str] | None = None, input_text: str | None = None) -> None:
    print("[manage_models] $", " ".join(cmd), flush=True)
    subprocess.run(cmd, env=env, input=input_text, text=True if input_text is not None else None, check=True)


def _mineru_kit_cmd(env_dir: Path) -> list[str]:
    if os.name == "nt":
        exe = env_dir / "Scripts" / "mineru-kit.exe"
        if exe.is_file():
            return [str(exe)]
    else:
        exe = env_dir / "bin" / "mineru-kit"
        if exe.is_file():
            return [str(exe)]
    py = mineru._python(RuntimeSettings(mineru_env_dir=str(env_dir)))
    return [str(py), "-m", "mineru.kit.cli"]


def _install_packages_for_profile(profile: str) -> tuple[list[str], str | None]:
    base = [f"mineru=={MINERU_VERSION}", f"docvortex=={DOCVORTEX_VERSION}"]
    if profile == "cpu":
        return [*base, f"onnxruntime=={ONNXRUNTIME_CPU_VERSION}"], "onnxruntime-directml\n"
    if profile == "directml":
        return [*base, "onnxruntime-directml<2,>=1.24.4"], None
    if profile == "webgpu":
        return [*base, f"onnxruntime=={ONNXRUNTIME_CPU_VERSION}", "onnxruntime-ep-webgpu<1,>=0.4.0"], None
    if profile == "torch":
        return [f"mineru[torch]=={MINERU_VERSION}", f"docvortex=={DOCVORTEX_VERSION}"], None
    raise ValueError(f"不支持的硬件配置档: {profile!r}")


def cmd_setup_env(args: argparse.Namespace) -> int:
    profile = _resolve_profile(args.profile)
    env_dir = Path(args.env_dir).expanduser().resolve() if args.env_dir else (mineru.RUNTIME / "mineru-env")
    packages, excludes = _install_packages_for_profile(profile)
    print(f"[manage_models] profile={profile} portable={args.portable} target={env_dir}", flush=True)

    if args.portable:
        if env_dir.exists():
            shutil.rmtree(env_dir)
        _run(["uv", "python", "install", "3.11"])
        py_bin = subprocess.check_output(
            ["uv", "python", "find", "--managed-python", "--no-project", "3.11"],
            text=True,
        ).strip()
        py_root = Path(py_bin).resolve().parents[1 if os.name != "nt" else 0]
        if os.name == "nt" and py_root.name.lower() == "scripts":
            py_root = py_root.parent
        shutil.copytree(py_root, env_dir, symlinks=True)
        target_site = env_dir / ("Lib/site-packages" if os.name == "nt" else "lib/python3.11/site-packages")
        target_site.mkdir(parents=True, exist_ok=True)
        install_cmd = [
            "uv",
            "pip",
            "install",
            "--python",
            py_bin,
            "--target",
            str(target_site),
            *packages,
        ]
        if excludes:
            install_cmd = [*install_cmd[:3], "--excludes", "-", *install_cmd[3:]]
        _run(install_cmd, input_text=excludes)
    else:
        if args.recreate and env_dir.exists():
            shutil.rmtree(env_dir)
        if not env_dir.exists():
            _run(["uv", "venv", "--python", "3.11", str(env_dir)])
        py = mineru._python(RuntimeSettings(mineru_env_dir=str(env_dir)))
        install_cmd = ["uv", "pip", "install", "--python", str(py), *packages]
        if excludes:
            install_cmd = [*install_cmd[:3], "--excludes", "-", *install_cmd[3:]]
        _run(install_cmd, input_text=excludes)

    print(f"[manage_models] 环境准备完成: {env_dir}", flush=True)
    return 0


def _prune_download_caches(model_dir: Path) -> int:
    removed = 0
    for skip in SKIP_DIR_NAMES:
        for path in list(model_dir.rglob(skip)):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
    return removed


def cmd_download(args: argparse.Namespace) -> int:
    env_dir = Path(args.env_dir).expanduser().resolve() if args.env_dir else (mineru.RUNTIME / "mineru-env")
    home_dir = Path(args.home_dir).expanduser().resolve() if args.home_dir else (mineru.RUNTIME / "mineru-home")
    model_dir = (
        Path(args.model_dir).expanduser().resolve() if args.model_dir else (mineru.MODELS_DIR / "mineru")
    )
    model_dir.mkdir(parents=True, exist_ok=True)
    home_dir.mkdir(parents=True, exist_ok=True)

    env = {
        **os.environ,
        "MINERU_HOME": str(home_dir),
        "MINERU_MODEL_BASE_DIR": str(model_dir),
        "MINERU_TELEMETRY_DISABLED": "1",
        "MINERU_MODEL_SMALL_BACKEND": args.small_backend,
        "HF_HUB_DISABLE_TELEMETRY": "1",
    }
    kit = _mineru_kit_cmd(env_dir)
    _run(
        [
            *kit,
            "models",
            "download",
            "--tier",
            args.tier,
            "--small-backend",
            args.small_backend,
            "--source",
            args.source,
        ],
        env=env,
    )
    _run(
        [*kit, "models", "verify", "--tier", args.tier, "--small-backend", args.small_backend],
        env=env,
    )
    if not args.keep_cache:
        pruned = _prune_download_caches(model_dir)
        print(f"[manage_models] 已清理下载缓存目录: {pruned}", flush=True)

    settings = RuntimeSettings(
        mineru_env_dir=str(env_dir),
        mineru_home_dir=str(home_dir),
        mineru_model_dir=str(model_dir),
        small_backend=args.small_backend,
    )
    verified = mineru.verify_runtime(settings)
    print(json.dumps(verified, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    settings = RuntimeSettings(
        mineru_env_dir=args.env_dir,
        mineru_home_dir=args.home_dir,
        mineru_model_dir=args.model_dir,
        verify_manifest=not args.no_verify_manifest,
    )
    cap = mineru.capability(settings, include_hardware=not args.no_hardware)
    print(json.dumps(cap, ensure_ascii=False, indent=2))
    return 0 if cap["available"] else 1


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _iter_clean_files(repo_dir: Path) -> list[Path]:
    files: list[Path] = []
    for item in sorted(repo_dir.rglob("*")):
        if not item.is_file():
            continue
        rel_parts = item.relative_to(repo_dir).parts
        if any(part in SKIP_DIR_NAMES for part in rel_parts):
            continue
        files.append(item)
    return files


def export_model_bundle(
    *,
    bundle: str,
    model_dir: Path,
    output_dir: Path,
    archive_format: str = "zip",
) -> list[Path]:
    """将指定模型仓打包为可解压至项目根目录的离线包（保留 models/mineru/... 结构）。"""
    selected = list(BUNDLE_REPOS.keys()) if bundle == "all" else [bundle]
    output_dir.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []
    formats = ("zip", "tar.gz") if archive_format == "both" else (archive_format,)

    for key in selected:
        repo_name, prefix = BUNDLE_REPOS[key]
        repo_dir = model_dir / repo_name
        if not repo_dir.is_dir():
            raise FileNotFoundError(f"缺少模型目录: {repo_dir}")
        files = _iter_clean_files(repo_dir)
        if not files:
            raise ValueError(f"模型目录为空: {repo_dir}")

        for fmt in formats:
            out_path = output_dir / f"{prefix}.{fmt}"
            if fmt == "zip":
                with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_STORED) as zf:
                    for file_path in files:
                        arcname = f"models/mineru/{repo_name}/{file_path.relative_to(repo_dir).as_posix()}"
                        zf.write(file_path, arcname=arcname)
            elif fmt == "tar.gz":
                with tarfile.open(out_path, "w:gz") as tf:
                    for file_path in files:
                        arcname = f"models/mineru/{repo_name}/{file_path.relative_to(repo_dir).as_posix()}"
                        tf.add(file_path, arcname=arcname)
            else:
                raise ValueError(f"不支持的压缩格式: {fmt!r}")

            digest = _sha256_file(out_path)
            sha_path = out_path.with_name(out_path.name + ".sha256")
            sha_path.write_text(f"{digest}  {out_path.name}\n", encoding="utf-8")
            created.append(out_path)
    return created


def cmd_export_bundle(args: argparse.Namespace) -> int:
    model_dir = (
        Path(args.model_dir).expanduser().resolve() if args.model_dir else (mineru.MODELS_DIR / "mineru")
    )
    output_dir = Path(args.output_dir).expanduser().resolve()
    created = export_model_bundle(
        bundle=args.bundle,
        model_dir=model_dir,
        output_dir=output_dir,
        archive_format=args.format,
    )
    for path in created:
        size_mb = path.stat().st_size / (1024 * 1024)
        print(f"[manage_models] exported {path.name} ({size_mb:.1f} MiB)", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_env = sub.add_parser("setup-env", help="创建或切换独立 MinerU 运行时环境")
    p_env.add_argument("--profile", choices=("auto", "cpu", "directml", "webgpu", "torch"), default="auto")
    p_env.add_argument("--env-dir", default=None)
    p_env.add_argument("--portable", action="store_true", help="使用便携 Python 构建可重定位环境（供打包发布）")
    p_env.add_argument("--recreate", action="store_true", help="删除旧环境后重建")
    p_env.set_defaults(func=cmd_setup_env)

    p_dl = sub.add_parser("download", help="下载并校验离线模型至独立模型目录")
    p_dl.add_argument("--tier", choices=("basic", "standard"), default="basic")
    p_dl.add_argument("--small-backend", choices=("onnx", "torch"), default="onnx")
    p_dl.add_argument("--source", choices=("auto", "huggingface", "modelscope"), default="auto")
    p_dl.add_argument("--model-dir", default=None)
    p_dl.add_argument("--env-dir", default=None)
    p_dl.add_argument("--home-dir", default=None)
    p_dl.add_argument("--keep-cache", action="store_true", help="保留下载缓存目录 .cache")
    p_dl.set_defaults(func=cmd_download)

    p_st = sub.add_parser("status", help="查看当前模型校验与本机硬件探测状态")
    p_st.add_argument("--model-dir", default=None)
    p_st.add_argument("--env-dir", default=None)
    p_st.add_argument("--home-dir", default=None)
    p_st.add_argument("--no-hardware", action="store_true")
    p_st.add_argument("--no-verify-manifest", action="store_true")
    p_st.set_defaults(func=cmd_status)

    p_exp = sub.add_parser("export-bundle", help="导出无 .cache 冗余的离线模型压缩包及 SHA-256")
    p_exp.add_argument("--bundle", choices=("basic", "vlm", "all"), default="all")
    p_exp.add_argument("--model-dir", default=None)
    p_exp.add_argument("--output-dir", default="dist")
    p_exp.add_argument("--format", choices=("zip", "tar.gz", "both"), default="both")
    p_exp.set_defaults(func=cmd_export_bundle)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
