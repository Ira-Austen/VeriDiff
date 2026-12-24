"""Folder pair diff pairing proposals, advanced filter rules, move/rename detection, sync manifests & persistence (§1.3, §6.1, A09)."""

from __future__ import annotations

import csv
import difflib
import fnmatch
import io
import json
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from backend.report.exporters import sanitize_csv_cell
from backend.storage.db import DatabaseManager, utc_now_iso
from backend.storage.writer import SingleWriter, new_id

_REASON_LABELS: dict[str, str] = {
    "UNIQUE_EXACT_NORMALIZED_PATH": "路径精确匹配",
    "UNIQUE_CASE_INSENSITIVE_PATH": "忽略大小写路径匹配",
    "UNIQUE_EXACT_CONTENT_MOVE": "跨目录原样移动（SHA-256 一致）",
    "CASE_FOLDED_OR_DUPLICATE_PATH_COLLISION": "路径大小写或重名冲突",
    "EXTENSION_CHANGED_SAME_STEM": "同目录扩展名变更",
    "SAME_BASENAME_DIFFERENT_SUBDIR": "跨子目录同名移动候选",
    "IDENTICAL_CONTENT_SHA256": "跨路径同内容移动/改名候选",
    "SIMILAR_FILENAME_RENAME": "高相似文件名改名候选",
}


@dataclass(frozen=True)
class FolderCompareRules:
    """Declarative Beyond-Compare-grade folder comparison & filter rules.

    Default values preserve 100% strict §1.3 & A09 behavior:
    - No files excluded unless explicitly configured.
    - Only unique exact paths auto-confirm; moves/renames/case collisions stay PENDING_CONFIRMATION.
    """

    include_globs: tuple[str, ...] = ()
    exclude_globs: tuple[str, ...] = ()
    include_extensions: tuple[str, ...] = ()
    exclude_extensions: tuple[str, ...] = ()
    min_bytes: int | None = None
    max_bytes: int | None = None
    ignore_hidden_files: bool = False
    case_insensitive_paths: bool = False
    detect_cross_dir_moves: bool = True
    detect_similar_renames: bool = True
    rename_similarity_threshold: float = 0.72
    auto_confirm_exact_moves: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "include_globs": list(self.include_globs),
            "exclude_globs": list(self.exclude_globs),
            "include_extensions": list(self.include_extensions),
            "exclude_extensions": list(self.exclude_extensions),
            "min_bytes": self.min_bytes,
            "max_bytes": self.max_bytes,
            "ignore_hidden_files": self.ignore_hidden_files,
            "case_insensitive_paths": self.case_insensitive_paths,
            "detect_cross_dir_moves": self.detect_cross_dir_moves,
            "detect_similar_renames": self.detect_similar_renames,
            "rename_similarity_threshold": self.rename_similarity_threshold,
            "auto_confirm_exact_moves": self.auto_confirm_exact_moves,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> FolderCompareRules:
        if not raw:
            return cls()

        def _norm_list(val: Any, *, lower: bool = False, strip_dot: bool = False) -> tuple[str, ...]:
            if not val:
                return ()
            items = val.split(",") if isinstance(val, str) else list(val)
            out: list[str] = []
            for item in items:
                s = str(item).strip()
                if strip_dot:
                    s = s.lstrip(".")
                if lower:
                    s = s.lower()
                if s:
                    out.append(s)
            return tuple(out)

        thresh = float(raw.get("rename_similarity_threshold", 0.72))
        thresh = max(0.35, min(0.99, thresh))
        return cls(
            include_globs=_norm_list(raw.get("include_globs")),
            exclude_globs=_norm_list(raw.get("exclude_globs")),
            include_extensions=_norm_list(raw.get("include_extensions"), lower=True, strip_dot=True),
            exclude_extensions=_norm_list(raw.get("exclude_extensions"), lower=True, strip_dot=True),
            min_bytes=int(raw["min_bytes"]) if raw.get("min_bytes") is not None else None,
            max_bytes=int(raw["max_bytes"]) if raw.get("max_bytes") is not None else None,
            ignore_hidden_files=bool(raw.get("ignore_hidden_files", False)),
            case_insensitive_paths=bool(raw.get("case_insensitive_paths", False)),
            detect_cross_dir_moves=bool(raw.get("detect_cross_dir_moves", True)),
            detect_similar_renames=bool(raw.get("detect_similar_renames", True)),
            rename_similarity_threshold=thresh,
            auto_confirm_exact_moves=bool(raw.get("auto_confirm_exact_moves", False)),
        )


def _strip_folder_prefix(relpath: str, folder_group: str | None) -> str:
    cleaned = relpath.replace("\\", "/").strip("/")
    parts = cleaned.split("/")
    if len(parts) > 1 and folder_group and parts[0].lower() == folder_group.lower():
        return "/".join(parts[1:])
    return cleaned


def _stem_relpath(relpath: str) -> str:
    p = PurePosixPath(relpath)
    parent = "" if str(p.parent) == "." else f"{p.parent.as_posix()}/"
    return f"{parent}{p.stem}".lower()


def _parent_dir(relpath: str) -> str:
    p = PurePosixPath(relpath)
    return "" if str(p.parent) == "." else p.parent.as_posix()


def _matches_glob(relpath: str, pattern: str) -> bool:
    """Match a POSIX relative path or its basename against a wildcard pattern (supports `**/`)."""
    pat = pattern.replace("\\", "/").strip()
    if not pat:
        return False
    low_rel = relpath.lower()
    low_pat = pat.lower()
    basename = PurePosixPath(low_rel).name
    if fnmatch.fnmatchcase(low_rel, low_pat):
        return True
    if "/" not in low_pat and fnmatch.fnmatchcase(basename, low_pat):
        return True
    if "**/" in low_pat:
        # Handle `**/foo` matching root-level `foo` as well as nested `a/b/foo`
        trimmed = low_pat.replace("**/", "")
        if fnmatch.fnmatchcase(low_rel, trimmed):
            return True
    if low_pat.endswith("/**"):
        prefix = low_pat[:-3].rstrip("/")
        if low_rel == prefix or low_rel.startswith(prefix + "/"):
            return True
    return False


def _is_hidden_or_lock_path(relpath: str) -> bool:
    parts = [seg for seg in relpath.replace("\\", "/").split("/") if seg]
    for seg in parts:
        low = seg.lower()
        if seg.startswith((".", "~$")) or low in ("thumbs.db", "desktop.ini"):
            return True
    return False


def _evaluate_file_exclusion(file_row: dict[str, Any], relpath: str, rules: FolderCompareRules) -> str | None:
    """Return exclusion reason code if the file is filtered out by rules, else None."""
    if rules.ignore_hidden_files and _is_hidden_or_lock_path(relpath):
        return "HIDDEN_OR_TEMP_FILE"

    ext = PurePosixPath(relpath).suffix.lower().lstrip(".")
    if not ext and file_row.get("detected_format"):
        ext = str(file_row["detected_format"]).lower()

    if rules.exclude_extensions and ext in rules.exclude_extensions:
        return f"EXCLUDE_EXT:.{ext}"

    for pat in rules.exclude_globs:
        if _matches_glob(relpath, pat):
            return f"EXCLUDE_GLOB:{pat}"

    if rules.include_extensions and ext not in rules.include_extensions:
        return f"NOT_IN_INCLUDE_EXT:.{ext or 'none'}"

    if rules.include_globs and not any(_matches_glob(relpath, pat) for pat in rules.include_globs):
        return "NOT_IN_INCLUDE_GLOB"

    byte_len = file_row.get("byte_length")
    if byte_len is not None:
        size = int(byte_len)
        if rules.min_bytes is not None and size < rules.min_bytes:
            return f"BELOW_MIN_BYTES:{size}<{rules.min_bytes}"
        if rules.max_bytes is not None and size > rules.max_bytes:
            return f"ABOVE_MAX_BYTES:{size}>{rules.max_bytes}"

    return None


def _classify_pair_metadata(
    of: dict[str, Any],
    nf: dict[str, Any],
    o_rel: str,
    n_rel: str,
    reason: str,
    similarity: float | None = None,
) -> dict[str, Any]:
    same_content = bool(of.get("sha256") and of.get("sha256") == nf.get("sha256"))
    same_dir = _parent_dir(o_rel).lower() == _parent_dir(n_rel).lower()
    same_name = PurePosixPath(o_rel).name.lower() == PurePosixPath(n_rel).name.lower()

    if same_dir and same_name:
        move_kind = "NONE"
        content_status = "IDENTICAL" if same_content else "MODIFIED"
    elif not same_dir and same_name:
        move_kind = "MOVED"
        content_status = "MOVED_IDENTICAL" if same_content else "MOVED_MODIFIED"
    elif same_dir and not same_name:
        move_kind = "RENAMED"
        content_status = "RENAMED_IDENTICAL" if same_content else "RENAMED_MODIFIED"
    else:
        move_kind = "MOVED_AND_RENAMED"
        content_status = "MOVED_IDENTICAL" if same_content else "MOVED_MODIFIED"

    return {
        "old_bytes": int(of["byte_length"]) if of.get("byte_length") is not None else None,
        "new_bytes": int(nf["byte_length"]) if nf.get("byte_length") is not None else None,
        "old_sha256": of.get("sha256"),
        "new_sha256": nf.get("sha256"),
        "same_content": same_content,
        "move_kind": move_kind,
        "content_status": content_status,
        "similarity": round(similarity, 3) if similarity is not None else (1.0 if same_content else None),
        "reason_label": _REASON_LABELS.get(reason, reason),
    }


def _name_similarity(a_name: str, b_name: str) -> float:
    sa = PurePosixPath(a_name).stem.lower()
    sb = PurePosixPath(b_name).stem.lower()
    if not sa or not sb:
        return 0.0
    if sa == sb:
        return 1.0
    return difflib.SequenceMatcher(None, sa, sb).ratio()


def compute_pairing_proposal(
    old_files: list[dict[str, Any]],
    new_files: list[dict[str, Any]],
    *,
    rules: FolderCompareRules | None = None,
) -> dict[str, Any]:
    """Propose deterministic folder pairings with optional filter rules & cross-dir move/rename detection (§1.3 & A09).

    Default rules preserve strict §1.3 invariants:
    1. Unique exact normalized relative path (with no case-folded ambiguity) -> CONFIRMED (EXACT_PATH).
    2. Case-folded path match, extension-changed stem match, cross-subdir basename match, identical SHA-256,
       or high-similarity filename rename -> PENDING_CONFIRMATION (unless rule explicitly allows auto-confirm).
    3. Remaining unmatched active files -> UNPAIRED_OLD / UNPAIRED_NEW.
    4. Filtered files -> EXCLUDED_OLD / EXCLUDED_NEW (explicitly accounted, never silently dropped).
    """
    active_rules = rules or FolderCompareRules()

    excluded_old: list[dict[str, Any]] = []
    excluded_new: list[dict[str, Any]] = []
    kept_old: list[dict[str, Any]] = []
    kept_new: list[dict[str, Any]] = []

    for f in old_files:
        rel = _strip_folder_prefix(f["normalized_relpath"], "old")
        ex_reason = _evaluate_file_exclusion(f, rel, active_rules)
        if ex_reason is not None:
            excluded_old.append(
                {
                    "project_file_id": f["project_file_id"],
                    "original_relpath": f["original_relpath"],
                    "display_name": f["display_name"],
                    "byte_length": f.get("byte_length"),
                    "exclude_reason": ex_reason,
                }
            )
        else:
            kept_old.append(f)

    for f in new_files:
        rel = _strip_folder_prefix(f["normalized_relpath"], "new")
        ex_reason = _evaluate_file_exclusion(f, rel, active_rules)
        if ex_reason is not None:
            excluded_new.append(
                {
                    "project_file_id": f["project_file_id"],
                    "original_relpath": f["original_relpath"],
                    "display_name": f["display_name"],
                    "byte_length": f.get("byte_length"),
                    "exclude_reason": ex_reason,
                }
            )
        else:
            kept_new.append(f)

    old_by_id = {f["project_file_id"]: f for f in kept_old}
    new_by_id = {f["project_file_id"]: f for f in kept_new}

    old_rel = {f["project_file_id"]: _strip_folder_prefix(f["normalized_relpath"], "old") for f in kept_old}
    new_rel = {f["project_file_id"]: _strip_folder_prefix(f["normalized_relpath"], "new") for f in kept_new}

    old_exact_map: dict[str, list[str]] = {}
    new_exact_map: dict[str, list[str]] = {}
    old_lower_map: dict[str, list[str]] = {}
    new_lower_map: dict[str, list[str]] = {}

    for fid, rel in old_rel.items():
        old_exact_map.setdefault(rel, []).append(fid)
        old_lower_map.setdefault(rel.lower(), []).append(fid)
    for fid, rel in new_rel.items():
        new_exact_map.setdefault(rel, []).append(fid)
        new_lower_map.setdefault(rel.lower(), []).append(fid)

    confirmed: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    matched_old: set[str] = set()
    matched_new: set[str] = set()

    # Pass 1A: Strict unique exact path (and no case-folding collision on either side)
    for rel, o_ids in sorted(old_exact_map.items()):
        n_ids = new_exact_map.get(rel, [])
        if (
            len(o_ids) == 1
            and len(n_ids) == 1
            and len(old_lower_map[rel.lower()]) == 1
            and len(new_lower_map[rel.lower()]) == 1
        ):
            oid, nid = o_ids[0], n_ids[0]
            meta = _classify_pair_metadata(
                old_by_id[oid], new_by_id[nid], old_rel[oid], new_rel[nid], "UNIQUE_EXACT_NORMALIZED_PATH", 1.0
            )
            confirmed.append(
                {
                    "old_file_id": oid,
                    "new_file_id": nid,
                    "old_relpath": old_by_id[oid]["original_relpath"],
                    "new_relpath": new_by_id[nid]["original_relpath"],
                    "match_kind": "EXACT_PATH",
                    "status": "CONFIRMED",
                    "reason": "UNIQUE_EXACT_NORMALIZED_PATH",
                    **meta,
                }
            )
            matched_old.add(oid)
            matched_new.add(nid)

    # Pass 1B (Optional rule): Unique case-insensitive path auto-confirm
    if active_rules.case_insensitive_paths:
        for low_rel, o_ids in sorted(old_lower_map.items()):
            n_ids = new_lower_map.get(low_rel, [])
            if len(o_ids) == 1 and len(n_ids) == 1:
                oid, nid = o_ids[0], n_ids[0]
                if oid in matched_old or nid in matched_new:
                    continue
                meta = _classify_pair_metadata(
                    old_by_id[oid],
                    new_by_id[nid],
                    old_rel[oid],
                    new_rel[nid],
                    "UNIQUE_CASE_INSENSITIVE_PATH",
                    1.0,
                )
                confirmed.append(
                    {
                        "old_file_id": oid,
                        "new_file_id": nid,
                        "old_relpath": old_by_id[oid]["original_relpath"],
                        "new_relpath": new_by_id[nid]["original_relpath"],
                        "match_kind": "EXACT_PATH_ICASE",
                        "status": "CONFIRMED",
                        "reason": "UNIQUE_CASE_INSENSITIVE_PATH",
                        **meta,
                    }
                )
                matched_old.add(oid)
                matched_new.add(nid)

    rem_old = [f for f in kept_old if f["project_file_id"] not in matched_old]
    rem_new = [f for f in kept_new if f["project_file_id"] not in matched_new]

    # Pass 1C (Optional rule): Unique 1-to-1 SHA-256 exact content move auto-confirm
    if active_rules.detect_cross_dir_moves and active_rules.auto_confirm_exact_moves:
        old_sha_map: dict[str, list[str]] = {}
        new_sha_map: dict[str, list[str]] = {}
        for of in rem_old:
            if of.get("sha256"):
                old_sha_map.setdefault(str(of["sha256"]), []).append(of["project_file_id"])
        for nf in rem_new:
            if nf.get("sha256"):
                new_sha_map.setdefault(str(nf["sha256"]), []).append(nf["project_file_id"])

        for sha, o_ids in sorted(old_sha_map.items()):
            n_ids = new_sha_map.get(sha, [])
            if len(o_ids) == 1 and len(n_ids) == 1:
                oid, nid = o_ids[0], n_ids[0]
                meta = _classify_pair_metadata(
                    old_by_id[oid],
                    new_by_id[nid],
                    old_rel[oid],
                    new_rel[nid],
                    "UNIQUE_EXACT_CONTENT_MOVE",
                    1.0,
                )
                confirmed.append(
                    {
                        "old_file_id": oid,
                        "new_file_id": nid,
                        "old_relpath": old_by_id[oid]["original_relpath"],
                        "new_relpath": new_by_id[nid]["original_relpath"],
                        "match_kind": "MOVED_EXACT_CONTENT",
                        "status": "CONFIRMED",
                        "reason": "UNIQUE_EXACT_CONTENT_MOVE",
                        **meta,
                    }
                )
                matched_old.add(oid)
                matched_new.add(nid)

        rem_old = [f for f in rem_old if f["project_file_id"] not in matched_old]
        rem_new = [f for f in rem_new if f["project_file_id"] not in matched_new]

    # Pass 2: Proposed candidates (case-folded path, extension change, cross-dir move, identical SHA-256, similar rename)
    proposed_pairs_seen: set[tuple[str, str]] = set()
    involved_old: set[str] = set()
    involved_new: set[str] = set()

    def _add_pending(
        oid: str, nid: str, kind: str, reason: str, sim: float | None = None
    ) -> None:
        if (oid, nid) in proposed_pairs_seen:
            return
        proposed_pairs_seen.add((oid, nid))
        involved_old.add(oid)
        involved_new.add(nid)
        meta = _classify_pair_metadata(
            old_by_id[oid], new_by_id[nid], old_rel[oid], new_rel[nid], reason, sim
        )
        pending.append(
            {
                "old_file_id": oid,
                "new_file_id": nid,
                "old_relpath": old_by_id[oid]["original_relpath"],
                "new_relpath": new_by_id[nid]["original_relpath"],
                "match_kind": kind,
                "status": "PENDING_CONFIRMATION",
                "reason": reason,
                **meta,
            }
        )

    for of in rem_old:
        oid = of["project_file_id"]
        o_low = old_rel[oid].lower()
        o_stem = _stem_relpath(old_rel[oid])
        o_base = PurePosixPath(old_rel[oid]).stem.lower()
        for nf in rem_new:
            nid = nf["project_file_id"]
            n_low = new_rel[nid].lower()
            n_stem = _stem_relpath(new_rel[nid])
            n_base = PurePosixPath(new_rel[nid]).stem.lower()
            if o_low == n_low:
                _add_pending(oid, nid, "PROPOSED_NAME", "CASE_FOLDED_OR_DUPLICATE_PATH_COLLISION", 1.0)
            elif o_stem == n_stem:
                _add_pending(oid, nid, "PROPOSED_NAME", "EXTENSION_CHANGED_SAME_STEM", 0.95)
            elif active_rules.detect_cross_dir_moves and of.get("sha256") and of.get("sha256") == nf.get("sha256"):
                _add_pending(oid, nid, "PROPOSED_CONTENT", "IDENTICAL_CONTENT_SHA256", 1.0)
            elif active_rules.detect_cross_dir_moves and o_base == n_base:
                _add_pending(oid, nid, "PROPOSED_NAME", "SAME_BASENAME_DIFFERENT_SUBDIR", 0.9)

    # Pass 2B: Similar-filename rename candidates among still-uninvolved files (same dir preferred, same ext)
    if active_rules.detect_similar_renames:
        cand_old = [f for f in rem_old if f["project_file_id"] not in involved_old]
        cand_new = [f for f in rem_new if f["project_file_id"] not in involved_new]
        scored_renames: list[tuple[float, str, str]] = []
        for of in cand_old:
            oid = of["project_file_id"]
            o_ext = PurePosixPath(old_rel[oid]).suffix.lower()
            o_dir = _parent_dir(old_rel[oid]).lower()
            for nf in cand_new:
                nid = nf["project_file_id"]
                n_ext = PurePosixPath(new_rel[nid]).suffix.lower()
                if o_ext and n_ext and o_ext != n_ext:
                    continue
                n_dir = _parent_dir(new_rel[nid]).lower()
                if not active_rules.detect_cross_dir_moves and o_dir != n_dir:
                    continue
                sim = _name_similarity(old_rel[oid], new_rel[nid])
                if sim >= active_rules.rename_similarity_threshold:
                    # Slight tie-break boost for same-directory renames
                    score = sim + (0.02 if o_dir == n_dir else 0.0)
                    scored_renames.append((score, oid, nid))
        scored_renames.sort(key=lambda t: t[0], reverse=True)
        for score, oid, nid in scored_renames:
            if oid in involved_old or nid in involved_new:
                continue
            _add_pending(oid, nid, "PROPOSED_RENAME", "SIMILAR_FILENAME_RENAME", min(0.99, score))

    unpaired_old = [
        {
            "project_file_id": f["project_file_id"],
            "original_relpath": f["original_relpath"],
            "display_name": f["display_name"],
            "byte_length": f.get("byte_length"),
            "sha256": f.get("sha256"),
        }
        for f in rem_old
        if f["project_file_id"] not in involved_old
    ]
    unpaired_new = [
        {
            "project_file_id": f["project_file_id"],
            "original_relpath": f["original_relpath"],
            "display_name": f["display_name"],
            "byte_length": f.get("byte_length"),
            "sha256": f.get("sha256"),
        }
        for f in rem_new
        if f["project_file_id"] not in involved_new
    ]

    identical_pairs = sum(1 for c in confirmed if c.get("same_content"))
    modified_pairs = len(confirmed) - identical_pairs
    moved_or_renamed_confirmed = sum(1 for c in confirmed if c.get("move_kind") != "NONE")
    moved_or_renamed_pending = sum(1 for p in pending if p.get("move_kind") != "NONE")

    rule_stats = {
        "total_old": len(old_files),
        "total_new": len(new_files),
        "active_old": len(kept_old),
        "active_new": len(kept_new),
        "excluded_old": len(excluded_old),
        "excluded_new": len(excluded_new),
        "excluded_total": len(excluded_old) + len(excluded_new),
        "confirmed_count": len(confirmed),
        "identical_pairs": identical_pairs,
        "modified_pairs": modified_pairs,
        "pending_count": len(pending),
        "moved_or_renamed_count": moved_or_renamed_confirmed + moved_or_renamed_pending,
        "unpaired_old_count": len(unpaired_old),
        "unpaired_new_count": len(unpaired_new),
    }

    return {
        "confirmed": confirmed,
        "pending_pairings": pending,
        "unpaired_old": unpaired_old,
        "unpaired_new": unpaired_new,
        "excluded_old": excluded_old,
        "excluded_new": excluded_new,
        "rule_stats": rule_stats,
        "applied_rules": active_rules.to_dict(),
    }


@dataclass(frozen=True)
class SyncActionItem:
    action: str
    status: str
    old_relpath: str | None
    new_relpath: str | None
    old_bytes: int | None
    new_bytes: int | None
    reason: str
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "status": self.status,
            "old_relpath": self.old_relpath,
            "new_relpath": self.new_relpath,
            "old_bytes": self.old_bytes,
            "new_bytes": self.new_bytes,
            "reason": self.reason,
            "detail": self.detail,
        }


def build_folder_sync_manifest(
    proposal: dict[str, Any],
    *,
    direction: str = "mirror_old_to_new",
    project_id: str = "",
) -> dict[str, Any]:
    """Generate a deterministic, audit-ready folder synchronization action manifest (never mutates user disk).

    Supported directions:
    - `mirror_old_to_new`: Make new match old (update modified, copy old-only to new, mark new-only for removal).
    - `mirror_new_to_old`: Make old match new (update modified, copy new-only to old, mark old-only for removal).
    - `audit_diff_only`: Non-destructive change audit listing differences, moves, and unpaired files.
    """
    if direction not in ("mirror_old_to_new", "mirror_new_to_old", "audit_diff_only"):
        raise ValueError(f"Unsupported sync direction: {direction!r}")

    actions: list[SyncActionItem] = []

    for c in proposal.get("confirmed") or []:
        same = bool(c.get("same_content"))
        move_kind = str(c.get("move_kind") or "NONE")
        old_p = c.get("old_relpath")
        new_p = c.get("new_relpath")
        if same and move_kind == "NONE":
            actions.append(
                SyncActionItem(
                    action="SKIP_IDENTICAL",
                    status="IDENTICAL",
                    old_relpath=old_p,
                    new_relpath=new_p,
                    old_bytes=c.get("old_bytes"),
                    new_bytes=c.get("new_bytes"),
                    reason="SHA-256 字节完全一致",
                    detail="无需同步",
                )
            )
        elif move_kind != "NONE":
            act = (
                "AUDIT_MOVE"
                if direction == "audit_diff_only"
                else ("MOVE_NEW_TO_OLD_PATH" if direction == "mirror_old_to_new" else "MOVE_OLD_TO_NEW_PATH")
            )
            actions.append(
                SyncActionItem(
                    action=act,
                    status=str(c.get("content_status") or "MOVED"),
                    old_relpath=old_p,
                    new_relpath=new_p,
                    old_bytes=c.get("old_bytes"),
                    new_bytes=c.get("new_bytes"),
                    reason=str(c.get("reason_label") or c.get("reason") or "路径变更"),
                    detail="内容一致仅路径变化" if same else "路径移动且内容已更新",
                )
            )
        else:
            act = (
                "AUDIT_MODIFIED"
                if direction == "audit_diff_only"
                else ("UPDATE_NEW_FROM_OLD" if direction == "mirror_old_to_new" else "UPDATE_OLD_FROM_NEW")
            )
            actions.append(
                SyncActionItem(
                    action=act,
                    status="MODIFIED",
                    old_relpath=old_p,
                    new_relpath=new_p,
                    old_bytes=c.get("old_bytes"),
                    new_bytes=c.get("new_bytes"),
                    reason="两侧内容存在差异",
                    detail=f"{c.get('old_bytes') or 0} B ↔ {c.get('new_bytes') or 0} B",
                )
            )

    for p in proposal.get("pending_pairings") or []:
        actions.append(
            SyncActionItem(
                action="REVIEW_PENDING",
                status="PENDING",
                old_relpath=p.get("old_relpath"),
                new_relpath=p.get("new_relpath"),
                old_bytes=p.get("old_bytes"),
                new_bytes=p.get("new_bytes"),
                reason=str(p.get("reason_label") or p.get("reason") or "待确认配对"),
                detail="需人工确认映射关系后再执行同步",
            )
        )

    for u in proposal.get("unpaired_old") or []:
        if direction == "mirror_old_to_new":
            act, detail = "COPY_OLD_TO_NEW", "将旧目录独有文件同步复制到新目录"
        elif direction == "mirror_new_to_old":
            act, detail = "DELETE_OLD_EXTRA", "新目录已删除该文件，建议从旧目录移除"
        else:
            act, detail = "AUDIT_OLD_ONLY", "仅旧目录存在（疑似删除）"
        actions.append(
            SyncActionItem(
                action=act,
                status="OLD_ONLY",
                old_relpath=u.get("original_relpath"),
                new_relpath=None,
                old_bytes=u.get("byte_length"),
                new_bytes=None,
                reason="仅旧目录存在",
                detail=detail,
            )
        )

    for u in proposal.get("unpaired_new") or []:
        if direction == "mirror_old_to_new":
            act, detail = "DELETE_NEW_EXTRA", "旧目录无此文件，镜像同步时建议移除"
        elif direction == "mirror_new_to_old":
            act, detail = "COPY_NEW_TO_OLD", "将新目录新增文件同步复制到旧目录"
        else:
            act, detail = "AUDIT_NEW_ONLY", "仅新目录存在（新增文件）"
        actions.append(
            SyncActionItem(
                action=act,
                status="NEW_ONLY",
                old_relpath=None,
                new_relpath=u.get("original_relpath"),
                old_bytes=None,
                new_bytes=u.get("byte_length"),
                reason="仅新目录存在",
                detail=detail,
            )
        )

    for ex in proposal.get("excluded_old") or []:
        actions.append(
            SyncActionItem(
                action="SKIP_EXCLUDED",
                status="EXCLUDED_OLD",
                old_relpath=ex.get("original_relpath"),
                new_relpath=None,
                old_bytes=ex.get("byte_length"),
                new_bytes=None,
                reason=str(ex.get("exclude_reason") or "RULE_EXCLUDED"),
                detail="已被对比规则过滤跳过",
            )
        )
    for ex in proposal.get("excluded_new") or []:
        actions.append(
            SyncActionItem(
                action="SKIP_EXCLUDED",
                status="EXCLUDED_NEW",
                old_relpath=None,
                new_relpath=ex.get("original_relpath"),
                old_bytes=None,
                new_bytes=ex.get("byte_length"),
                reason=str(ex.get("exclude_reason") or "RULE_EXCLUDED"),
                detail="已被对比规则过滤跳过",
            )
        )

    by_action: dict[str, int] = {}
    for a in actions:
        by_action[a.action] = by_action.get(a.action, 0) + 1

    return {
        "schema_version": 1,
        "generated_at": utc_now_iso(),
        "project_id": project_id,
        "direction": direction,
        "applied_rules": proposal.get("applied_rules") or FolderCompareRules().to_dict(),
        "rule_stats": proposal.get("rule_stats") or {},
        "action_counts": by_action,
        "total_items": len(actions),
        "actions": [a.to_dict() for a in actions],
    }


def render_sync_manifest_csv(manifest: dict[str, Any]) -> bytes:
    """Render formula-safe UTF-8-SIG CSV folder sync checklist."""
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    w.writerow(
        ["action", "status", "old_relpath", "new_relpath", "old_bytes", "new_bytes", "reason", "detail"]
    )
    for item in manifest.get("actions") or []:
        w.writerow(
            [
                sanitize_csv_cell(item.get("action")),
                sanitize_csv_cell(item.get("status")),
                sanitize_csv_cell(item.get("old_relpath")),
                sanitize_csv_cell(item.get("new_relpath")),
                sanitize_csv_cell(item.get("old_bytes")),
                sanitize_csv_cell(item.get("new_bytes")),
                sanitize_csv_cell(item.get("reason")),
                sanitize_csv_cell(item.get("detail")),
            ]
        )
    return buf.getvalue().encode("utf-8-sig")


def render_sync_manifest_markdown(manifest: dict[str, Any]) -> bytes:
    """Render human-readable Markdown folder diff & sync action report."""
    dir_labels = {
        "mirror_old_to_new": "以旧目录为准镜像同步至新目录",
        "mirror_new_to_old": "以新目录为准镜像同步至旧目录",
        "audit_diff_only": "仅导出差异审计清单（非破坏性）",
    }
    stats = manifest.get("rule_stats") or {}
    lines = [
        "# VeriDiff 文件夹对比与同步行动清单",
        "",
        f"- **生成时间 (UTC)**: {manifest.get('generated_at', '')}",
        f"- **同步策略**: {dir_labels.get(str(manifest.get('direction')), manifest.get('direction'))}",
        f"- **文件概览**: 旧目录 {stats.get('total_old', 0)} 个 / 新目录 {stats.get('total_new', 0)} 个 · 规则排除 {stats.get('excluded_total', 0)} 个",
        f"- **配对汇总**: 已配对 {stats.get('confirmed_count', 0)}（字节一致 {stats.get('identical_pairs', 0)}，内容变动 {stats.get('modified_pairs', 0)}）· 待确认 {stats.get('pending_count', 0)} · 仅旧 {stats.get('unpaired_old_count', 0)} · 仅新 {stats.get('unpaired_new_count', 0)}",
        "",
        "## 行动明细",
        "",
        "| 建议动作 | 状态 | 旧目录路径 | 新目录路径 | 原因 | 说明 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in manifest.get("actions") or []:
        old_p = str(item.get("old_relpath") or "—").replace("|", "\\|")
        new_p = str(item.get("new_relpath") or "—").replace("|", "\\|")
        reason = str(item.get("reason") or "").replace("|", "\\|")
        detail = str(item.get("detail") or "").replace("|", "\\|")
        lines.append(
            f"| `{item.get('action')}` | {item.get('status')} | `{old_p}` | `{new_p}` | {reason} | {detail} |"
        )
    lines.append("")
    lines.append("## 应用的对比规则")
    lines.append("```json")
    lines.append(json.dumps(manifest.get("applied_rules") or {}, ensure_ascii=False, indent=2))
    lines.append("```")
    return "\n".join(lines).encode("utf-8")


def load_folder_files(db: DatabaseManager, project_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    with db.read_connection() as conn:
        rows = conn.execute(
            """
            SELECT pf.*, b.sha256, b.detected_format, b.byte_length
            FROM project_files pf
            JOIN blobs b ON pf.blob_id = b.blob_id
            WHERE pf.project_id = ? AND pf.status = 'ACTIVE' AND pf.folder_group IN ('old', 'new')
            ORDER BY pf.normalized_relpath, pf.project_file_id;
            """,
            (project_id,),
        ).fetchall()
    old_f = [dict(r) for r in rows if r["folder_group"] == "old"]
    new_f = [dict(r) for r in rows if r["folder_group"] == "new"]
    return old_f, new_f


def persist_pairings(
    db: DatabaseManager,
    writer: SingleWriter,
    *,
    project_id: str,
    confirmed_pairs: list[dict[str, Any]],
    pending_pairings: list[dict[str, Any]],
    unpaired_old: list[dict[str, Any]],
    unpaired_new: list[dict[str, Any]],
    operator_id: str,
) -> int:
    """Persist a new immutable pairing_version snapshot in file_pairings (§1.3 & §6.1)."""
    now = utc_now_iso()
    with writer._lock, db.writer_transaction(critical=True) as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(pairing_version), 0) AS mv FROM file_pairings WHERE project_id = ?;",
            (project_id,),
        ).fetchone()
        next_ver = int(row["mv"]) + 1

        for item in confirmed_pairs:
            conn.execute(
                """
                INSERT INTO file_pairings (
                    pairing_id, project_id, pairing_version, old_file_id, new_file_id,
                    match_kind, status, confirmed_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'CONFIRMED', ?, ?);
                """,
                (
                    new_id("prg"),
                    project_id,
                    next_ver,
                    item["old_file_id"],
                    item["new_file_id"],
                    item.get("match_kind", "MANUAL"),
                    operator_id,
                    now,
                ),
            )
        for item in pending_pairings:
            conn.execute(
                """
                INSERT INTO file_pairings (
                    pairing_id, project_id, pairing_version, old_file_id, new_file_id,
                    match_kind, status, confirmed_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING_CONFIRMATION', NULL, ?);
                """,
                (
                    new_id("prg"),
                    project_id,
                    next_ver,
                    item["old_file_id"],
                    item["new_file_id"],
                    item.get("match_kind", "PROPOSED_NAME"),
                    now,
                ),
            )
        for item in unpaired_old:
            conn.execute(
                """
                INSERT INTO file_pairings (
                    pairing_id, project_id, pairing_version, old_file_id, new_file_id,
                    match_kind, status, confirmed_by, created_at
                ) VALUES (?, ?, ?, ?, NULL, 'UNPAIRED_OLD', 'UNPAIRED', NULL, ?);
                """,
                (new_id("prg"), project_id, next_ver, item["project_file_id"], now),
            )
        for item in unpaired_new:
            conn.execute(
                """
                INSERT INTO file_pairings (
                    pairing_id, project_id, pairing_version, old_file_id, new_file_id,
                    match_kind, status, confirmed_by, created_at
                ) VALUES (?, ?, ?, NULL, ?, 'UNPAIRED_NEW', 'UNPAIRED', NULL, ?);
                """,
                (new_id("prg"), project_id, next_ver, item["project_file_id"], now),
            )
        return next_ver


def load_pairing_snapshot(
    db: DatabaseManager, project_id: str, pairing_version: int
) -> dict[str, Any]:
    with db.read_connection() as conn:
        rows = conn.execute(
            """
            SELECT fp.*,
                   pf_old.original_relpath AS old_relpath, pf_old.display_name AS old_name,
                   pf_new.original_relpath AS new_relpath, pf_new.display_name AS new_name
            FROM file_pairings fp
            LEFT JOIN project_files pf_old ON fp.old_file_id = pf_old.project_file_id
            LEFT JOIN project_files pf_new ON fp.new_file_id = pf_new.project_file_id
            WHERE fp.project_id = ? AND fp.pairing_version = ?
            ORDER BY fp.pairing_id;
            """,
            (project_id, pairing_version),
        ).fetchall()

    confirmed: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    unpaired_old: list[dict[str, Any]] = []
    unpaired_new: list[dict[str, Any]] = []

    for r in rows:
        st = r["status"]
        mk = r["match_kind"]
        if st == "CONFIRMED":
            confirmed.append(
                {
                    "old_file_id": r["old_file_id"],
                    "new_file_id": r["new_file_id"],
                    "old_relpath": r["old_relpath"],
                    "new_relpath": r["new_relpath"],
                    "match_kind": mk,
                }
            )
        elif st == "PENDING_CONFIRMATION":
            pending.append(
                {
                    "old_file_id": r["old_file_id"],
                    "new_file_id": r["new_file_id"],
                    "old_relpath": r["old_relpath"],
                    "new_relpath": r["new_relpath"],
                    "match_kind": mk,
                }
            )
        elif mk == "UNPAIRED_OLD":
            unpaired_old.append(
                {
                    "project_file_id": r["old_file_id"],
                    "original_relpath": r["old_relpath"],
                    "display_name": r["old_name"],
                }
            )
        elif mk == "UNPAIRED_NEW":
            unpaired_new.append(
                {
                    "project_file_id": r["new_file_id"],
                    "original_relpath": r["new_relpath"],
                    "display_name": r["new_name"],
                }
            )

    return {
        "pairing_version": pairing_version,
        "confirmed": confirmed,
        "pending_pairings": pending,
        "unpaired_old": unpaired_old,
        "unpaired_new": unpaired_new,
    }
