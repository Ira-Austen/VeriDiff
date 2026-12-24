"""Loopback vs controlled LAN HTTPS startup security validation (§7.1)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


class NetworkSecurityError(RuntimeError):
    """Raised when LAN or local bind settings violate §7.1 security boundary."""


@dataclass(frozen=True)
class NetworkSecurityConfig:
    mode: str = "local"  # "local" | "lan"
    host: str = "127.0.0.1"
    port: int = 8000
    tls_cert_path: str | None = None
    tls_key_path: str | None = None
    allow_insecure_lan_http: bool = False

    @property
    def insecure_lan_banner(self) -> bool:
        return self.mode == "lan" and self.allow_insecure_lan_http and not self.tls_cert_path


def validate_network_security(cfg: NetworkSecurityConfig) -> NetworkSecurityConfig:
    """Enforce §7.1: local binds strictly to loopback; LAN requires TLS unless explicit insecure override."""
    if cfg.mode == "local":
        if cfg.host not in ("127.0.0.1", "::1", "localhost"):
            raise NetworkSecurityError(
                f"Local mode must bind to loopback (127.0.0.1), refusing host={cfg.host!r}"
            )
        return cfg

    if cfg.mode != "lan":
        raise NetworkSecurityError(f"Unsupported server mode: {cfg.mode!r}")

    if cfg.tls_cert_path or cfg.tls_key_path:
        if not cfg.tls_cert_path or not cfg.tls_key_path:
            raise NetworkSecurityError("Both tls_cert_path and tls_key_path must be set for LAN HTTPS")
        cert_p = Path(cfg.tls_cert_path)
        key_p = Path(cfg.tls_key_path)
        if not cert_p.is_file() or not key_p.is_file():
            raise NetworkSecurityError("Configured LAN TLS certificate or key file does not exist")
        return cfg

    if not cfg.allow_insecure_lan_http:
        raise NetworkSecurityError(
            "LAN mode requires HTTPS certificate/key (run tools/gen_lan_cert.sh) "
            "or explicit --allow-insecure-lan-http override on an air-gapped controlled LAN (§7.1)."
        )
    return cfg
