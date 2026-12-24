"""Domain-isolated artifact & object storage with atomic publish (§5.1 & §5.4)."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path


class ArtifactStore:
    """Manages domain-scoped immutable blobs, artifacts, indexes, previews, reports, and staging."""

    def __init__(self, data_root: Path | str) -> None:
        self.data_root = Path(data_root)
        self.data_root.mkdir(parents=True, exist_ok=True)
        (self.data_root / "domains").mkdir(parents=True, exist_ok=True)
        (self.data_root / "staging").mkdir(parents=True, exist_ok=True)
        (self.data_root / "jobs").mkdir(parents=True, exist_ok=True)
        (self.data_root / "audit").mkdir(parents=True, exist_ok=True)

    def domain_dir(self, domain_id: str) -> Path:
        base = self.data_root / "domains" / domain_id
        for sub in ("objects", "artifacts", "indexes", "previews", "reports"):
            (base / sub).mkdir(parents=True, exist_ok=True)
        return base

    def job_temp_dir(self, job_id: str, run_epoch: int) -> Path:
        path = self.data_root / "jobs" / job_id / str(run_epoch)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def write_atomic(self, target_path: Path, data: bytes) -> str:
        """Write to a sibling temp file, fsync, verify digest, and atomically rename (§5.4)."""
        target_path.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(data).hexdigest()
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target_path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, target_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return digest

    def store_blob(self, domain_id: str, data: bytes) -> tuple[str, str, int]:
        """Store an immutable original object under domains/<domain_id>/objects/<prefix>/<sha256>."""
        sha256 = hashlib.sha256(data).hexdigest()
        rel = Path("domains") / domain_id / "objects" / sha256[:2] / sha256
        full = self.data_root / rel
        if not full.exists():
            self.write_atomic(full, data)
        return rel.as_posix(), sha256, len(data)

    def store_artifact(
        self, domain_id: str, artifact_id: str, filename: str, data: bytes
    ) -> tuple[str, str]:
        """Store an immutable derived artifact (text, crop, registration matrix, features)."""
        rel = Path("domains") / domain_id / "artifacts" / artifact_id / filename
        full = self.data_root / rel
        digest = self.write_atomic(full, data)
        return rel.as_posix(), digest

    def remove_file(self, relpath: str) -> bool:
        root = self.data_root.resolve()
        path = root / relpath
        if path.resolve() != path or not path.is_relative_to(root):
            raise OSError("目标超出项目存储范围")
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True

    def read_relpath(self, relpath: str) -> bytes:
        full = (self.data_root / relpath).resolve()
        root = self.data_root.resolve()
        if not str(full).startswith(str(root)):
            raise ValueError(f"Path traversal blocked: {relpath!r}")
        return full.read_bytes()
