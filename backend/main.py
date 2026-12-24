"""VeriDiff FastAPI service entry point with startup SQLite/offline validation and v1 router (§2.1, §5.4, §7.3)."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

import yaml
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from backend import __version__
from backend.api.routes import create_v1_router
from backend.core.runner import JobRunner
from backend.core.runtime_settings import (
    RuntimeSettingsStore,
    extract_env_overrides,
    extract_yaml_overrides,
)
from backend.core.security import NetworkSecurityConfig, validate_network_security
from backend.storage.artifacts import ArtifactStore
from backend.storage.db import DatabaseManager, assert_safe_sqlite_version
from backend.storage.writer import SingleWriter

FRONTEND_DIR = Path(__file__).resolve().parents[1] / "frontend"
FRONTEND_DIST_DIR = FRONTEND_DIR / "dist"
FRONTEND_DIST_INDEX = FRONTEND_DIST_DIR / "index.html"
FRONTEND_FALLBACK_INDEX = FRONTEND_DIR / "index.html"


def create_app(
    *,
    data_dir: Path | str = "./data",
    docs_enabled: bool = False,
    network_config: NetworkSecurityConfig | None = None,
    sqlite_busy_timeout_ms: int = 5000,
    runtime_settings: RuntimeSettingsStore | None = None,
) -> FastAPI:
    """Create offline FastAPI app backed by SQLite WAL single-writer and local assets (§7.3)."""
    assert_safe_sqlite_version()
    net_cfg = validate_network_security(network_config or NetworkSecurityConfig())
    data_root = Path(data_dir)
    settings_store = runtime_settings or RuntimeSettingsStore(
        env_overrides=extract_env_overrides(),
        persistence_path=data_root / "runtime_settings.json",
    )
    db = DatabaseManager(data_root / "app.db", busy_timeout_ms=sqlite_busy_timeout_ms)
    db.apply_migrations()
    store = ArtifactStore(data_root)
    writer = SingleWriter(db)
    runner = JobRunner(db, store, writer, settings_store=settings_store)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runner.start()
        try:
            yield
        finally:
            runner.stop()

    app = FastAPI(
        lifespan=lifespan,
        title="VeriDiff Offline Document Analysis API",
        version=__version__,
        docs_url="/docs" if docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    app.state.db = db
    app.state.store = store
    app.state.writer = writer
    app.state.runner = runner
    app.state.network_config = net_cfg
    app.state.runtime_settings = settings_store

    app.include_router(
        create_v1_router(
            db,
            store,
            writer,
            runner,
            insecure_lan_http=net_cfg.insecure_lan_banner,
            network_mode=net_cfg.mode,
        )
    )

    assets_dir = FRONTEND_DIST_DIR / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend-assets")

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def serve_frontend() -> HTMLResponse:
        if FRONTEND_DIST_INDEX.is_file():
            return HTMLResponse(FRONTEND_DIST_INDEX.read_text(encoding="utf-8"))
        if FRONTEND_FALLBACK_INDEX.is_file():
            return HTMLResponse(FRONTEND_FALLBACK_INDEX.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>VeriDiff Offline Service Running</h1>")

    return app


def cli() -> None:
    import uvicorn

    sqlite_ver = assert_safe_sqlite_version()
    path = os.getenv("VERIDIFF_CONFIG")
    config = (yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}) if path else {}
    if not isinstance(config, dict):
        raise TypeError("服务配置必须是 YAML 映射")
    server = dict(config.get("server", {}))
    storage = config.get("storage", {})
    yaml_overrides = extract_yaml_overrides(config)
    env_overrides = extract_env_overrides()
    if os.getenv("VERIDIFF_MODE"):
        server["mode"] = os.environ["VERIDIFF_MODE"]
    if os.getenv("VERIDIFF_ALLOW_INSECURE_LAN_HTTP") == "1":
        server["allow_insecure_lan_http"] = True
    docs_enabled = server.pop("docs_enabled", False)
    net = validate_network_security(NetworkSecurityConfig(**server))
    if not 1 <= net.port <= 65535:
        raise ValueError("监听端口必须在 1 至 65535 范围内")
    data_dir = storage.get("data_dir", "./data")
    settings_store = RuntimeSettingsStore(
        config_overrides=yaml_overrides,
        env_overrides=env_overrides,
        persistence_path=Path(data_dir) / "runtime_settings.json",
    )
    active = settings_store.current()
    intra, inter = active.resolved_threads()
    app = create_app(
        data_dir=data_dir,
        docs_enabled=docs_enabled,
        network_config=net,
        sqlite_busy_timeout_ms=int(storage.get("sqlite_busy_timeout_ms", 5000)),
        runtime_settings=settings_store,
    )
    print(
        f"VeriDiff v{__version__} (SQLite {sqlite_ver}, {net.mode} {net.host}:{net.port}, "
        f"device={active.device_mode}, backend={active.small_backend}, threads={intra}/{inter})"
    )
    uvicorn.run(app, host=net.host, port=net.port, ssl_certfile=net.tls_cert_path, ssl_keyfile=net.tls_key_path)


if __name__ == "__main__":
    cli()
