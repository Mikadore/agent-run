#!/usr/bin/env python3
"""Reproducible installer, upgrader, private backup, and rollback tool for agent-run.

Stdlib-only Python >= 3.11. Never modifies live config.toml, private PEM keys,
state.json, or token caches.
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MANIFEST_VERSION = 1
MANIFEST_FILENAME = "manifest.json"
LATEST_LINK = "latest"
SMOKE_TIMEOUT_SECONDS = 30
TEST_TIMEOUT_SECONDS = 120

STRIPPED_ENV_VARS = (
    "AGENT_RUN_SESSION",
    "AGENT_RUN_MODE",
    "AGENT_RUN_PROFILE",
    "AGENT_RUN_REVIEW_PROFILE",
    "AGENT_RUN_REVIEW_REPO",
    "AGENT_RUN_REVIEW_PR",
    "AGENT_RUN_HARNESS",
    "AGENT_RUN_MODEL",
    "AGENT_RUN_INVOKED_AS",
    "AGENT_RUN_REAL_GH",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GH_HOST",
    "GH_CONFIG_DIR",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_CONFIG_PARAMETERS",
)


@dataclass(frozen=True)
class ManagedFile:
    key: str
    repo_relpath: str
    target_kind: str  # "bin" or "data"
    target_relpath: str
    backup_relpath: str
    mode: int


MANAGED_FILES: tuple[ManagedFile, ...] = (
    ManagedFile(
        key="launcher",
        repo_relpath="bin/agent-run",
        target_kind="bin",
        target_relpath="agent-run",
        backup_relpath="bin/agent-run",
        mode=0o755,
    ),
    ManagedFile(
        key="implementation",
        repo_relpath="agent_run.py",
        target_kind="data",
        target_relpath="agent_run.py",
        backup_relpath="share/agent_run.py",
        mode=0o755,
    ),
    ManagedFile(
        key="readme",
        repo_relpath="README.md",
        target_kind="data",
        target_relpath="README.md",
        backup_relpath="share/README.md",
        mode=0o644,
    ),
    ManagedFile(
        key="tests",
        repo_relpath="tests/test_agent_run.py",
        target_kind="data",
        target_relpath="tests/test_agent_run.py",
        backup_relpath="share/tests/test_agent_run.py",
        mode=0o644,
    ),
)

MANAGED_BY_KEY: dict[str, ManagedFile] = {item.key: item for item in MANAGED_FILES}


class InstallError(Exception):
    """Runtime, verification, or rollback failure (exit 1)."""


class UsageError(Exception):
    """CLI invocation error (exit 2)."""


@dataclass(frozen=True)
class VerifiedBackupFile:
    key: str
    backup_file: Path
    target_path: Path
    sha256: str
    size: int
    mode: int


@dataclass(frozen=True)
class VerifiedBackup:
    backup_path: Path
    manifest: dict[str, Any]
    bin_dir: Path
    data_dir: Path
    files: tuple[VerifiedBackupFile, ...]
    absent_targets: tuple[Path, ...]


def home_dir() -> Path:
    raw = os.environ.get("HOME")
    return Path(raw).expanduser() if raw else Path.home()


def default_bin_dir() -> Path:
    return home_dir() / ".local" / "bin"


def default_data_dir() -> Path:
    raw = os.environ.get("XDG_DATA_HOME")
    base = Path(raw).expanduser() if raw else (home_dir() / ".local" / "share")
    return base / "agent-run"


def default_state_dir() -> Path:
    raw = os.environ.get("XDG_STATE_HOME")
    base = Path(raw).expanduser() if raw else (home_dir() / ".local" / "state")
    return base / "agent-run"


def default_backup_dir() -> Path:
    return default_state_dir() / "backups"


def default_config_path() -> Path:
    raw = os.environ.get("XDG_CONFIG_HOME")
    base = Path(raw).expanduser() if raw else (home_dir() / ".config")
    return base / "agent-run" / "config.toml"


def default_source_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def resolve_target_path(spec: ManagedFile, bin_dir: Path, data_dir: Path) -> Path:
    base = bin_dir if spec.target_kind == "bin" else data_dir
    return base / spec.target_relpath


def fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _normalize_dir_path(raw: Path, *, reject_symlink: bool = False, label: str = "directory") -> Path:
    expanded = raw.expanduser()
    if reject_symlink and expanded.is_symlink():
        raise InstallError(f"{label} must not be a symlink: {expanded}")
    cur = expanded
    while True:
        if cur.is_symlink() and not cur.exists():
            raise InstallError(f"{label} traverses a broken symlink: {cur}")
        if cur.parent == cur:
            break
        cur = cur.parent
    try:
        return expanded.resolve()
    except OSError as exc:
        raise InstallError(f"cannot resolve {label} {expanded}: {exc}") from exc


def ensure_private_dir(path: Path) -> None:
    """Create directory (and missing parents) and strictly enforce 0700 on target."""
    if path.is_symlink():
        raise InstallError(f"backup directory must not be a symlink: {path}")
    if not path.exists():
        # If the immediate parent is missing (e.g. $XDG_STATE_HOME/agent-run),
        # create it with 0700 as well without loosening any pre-existing directory.
        missing_parents: list[Path] = []
        cur = path
        while not cur.exists():
            if cur.is_symlink():
                raise InstallError(f"backup directory path traverses a broken symlink: {cur}")
            missing_parents.append(cur)
            if cur.parent == cur:
                break
            cur = cur.parent
        for idx, part in enumerate(reversed(missing_parents)):
            # Only force 0700 on the backup dir itself and its agent-run state parent;
            # higher generic parents like ~/.local or ~/.local/state get 0755.
            is_private = (idx >= len(missing_parents) - 2)
            try:
                part.mkdir(exist_ok=True, mode=0o700 if is_private else 0o755)
                if is_private:
                    part.chmod(0o700)
            except OSError as exc:
                raise InstallError(f"cannot create private backup directory {part}: {exc}") from exc
    if path.is_symlink() or not path.is_dir():
        raise InstallError(f"backup directory path is not a directory: {path}")
    try:
        path.chmod(0o700)
    except OSError as exc:
        raise InstallError(f"cannot set 0700 permissions on {path}: {exc}") from exc


def sha256_file(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    size = 0
    try:
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
                size += len(chunk)
    except OSError as exc:
        raise InstallError(f"cannot read {path}: {exc}") from exc
    return hasher.hexdigest(), size


def atomic_copy_file(src: Path, dst: Path, mode: int) -> tuple[str, int]:
    """Atomically copy src -> dst with exact permissions, returning (sha256, size)."""
    tmp_path: Path | None = None
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.tmp.", dir=str(dst.parent))
        tmp_path = Path(tmp_name)
        hasher = hashlib.sha256()
        size = 0
        with os.fdopen(fd, "wb") as out_f, src.open("rb") as in_f:
            while True:
                chunk = in_f.read(65536)
                if not chunk:
                    break
                out_f.write(chunk)
                hasher.update(chunk)
                size += len(chunk)
            out_f.flush()
            os.fsync(out_f.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dst)
        fsync_dir(dst.parent)
        return hasher.hexdigest(), size
    except OSError as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise InstallError(f"cannot write {dst}: {exc}") from exc
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def atomic_write_bytes(dst: Path, payload: bytes, mode: int) -> None:
    tmp_path: Path | None = None
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.tmp.", dir=str(dst.parent))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as out_f:
            out_f.write(payload)
            out_f.flush()
            os.fsync(out_f.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dst)
        fsync_dir(dst.parent)
    except OSError as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise InstallError(f"cannot write {dst}: {exc}") from exc
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def atomic_symlink(target_name: str, link_path: Path) -> None:
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}"
    try:
        link_path.parent.mkdir(parents=True, exist_ok=True)
        if tmp_link.exists() or tmp_link.is_symlink():
            tmp_link.unlink()
        os.symlink(target_name, tmp_link)
        os.replace(tmp_link, link_path)
        fsync_dir(link_path.parent)
    except OSError as exc:
        try:
            if tmp_link.exists() or tmp_link.is_symlink():
                tmp_link.unlink()
        except OSError:
            pass
        raise InstallError(f"cannot update symlink {link_path}: {exc}") from exc
    except BaseException:
        try:
            if tmp_link.exists() or tmp_link.is_symlink():
                tmp_link.unlink()
        except OSError:
            pass
        raise


def extract_version(agent_run_py: Path) -> str | None:
    """Extract VERSION constant from agent_run.py without executing it."""
    if not agent_run_py.is_file():
        return None
    try:
        source = agent_run_py.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        tree = ast.parse(source, filename=str(agent_run_py))
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "VERSION":
                        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                            return node.value.value
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.target.id == "VERSION":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        return node.value.value
    except SyntaxError:
        pass
    match = re.search(r'^VERSION\s*(?::[^=]+)?=\s*["\']([^"\']+)["\']', source, re.MULTILINE)
    return match.group(1) if match else None


def git_head_sha(source_dir: Path) -> str | None:
    if not (source_dir / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(source_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError:
        return None
    if result.returncode == 0:
        sha = result.stdout.strip()
        if re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            return sha
    return None


def find_pycache(data_dir: Path) -> list[Path]:
    """Find __pycache__ directories and stray .pyc/.pyo files under data_dir (skipping shim/)."""
    found: list[Path] = []
    if not data_dir.is_dir():
        return found
    for root, dirs, files in os.walk(data_dir, topdown=True, followlinks=False):
        root_path = Path(root)
        # Never enter runtime shim/ directory.
        dirs[:] = [d for d in dirs if d != "shim"]
        if "__pycache__" in dirs:
            found.append(root_path / "__pycache__")
            dirs.remove("__pycache__")
        for filename in files:
            if filename.endswith((".pyc", ".pyo")):
                found.append(root_path / filename)
    return sorted(found)


def clear_pycache(data_dir: Path) -> list[Path]:
    """Remove stale __pycache__ directories and stray bytecode under data_dir (never touching shim/)."""
    removed: list[Path] = []
    for item in find_pycache(data_dir):
        try:
            if item.is_symlink() or item.is_file():
                item.unlink()
                removed.append(item)
            elif item.is_dir():
                shutil.rmtree(item)
                removed.append(item)
        except OSError as exc:
            raise InstallError(f"failed to remove stale bytecode {item}: {exc}") from exc
    return removed


def format_mode(mode: int) -> str:
    return f"0{stat.S_IMODE(mode):03o}"


def parse_mode(value: Any) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"0?[0-7]{3,4}", value):
        raise InstallError(f"invalid file mode in manifest: {value!r}")
    mode = int(value, 8)
    if mode < 0 or mode > 0o7777:
        raise InstallError(f"out-of-range file mode in manifest: {value!r}")
    return stat.S_IMODE(mode)


def allocate_backup_dir(backup_dir: Path, now_utc: dt.datetime) -> tuple[Path, str]:
    ensure_private_dir(backup_dir)
    base_stamp = now_utc.strftime("%Y%m%dT%H%M%SZ")
    for suffix_idx in range(100):
        name = base_stamp if suffix_idx == 0 else f"{base_stamp}-{suffix_idx:02d}"
        candidate = backup_dir / name
        try:
            os.mkdir(candidate, 0o700)
            os.chmod(candidate, 0o700)
            return candidate, name
        except FileExistsError:
            continue
        except OSError as exc:
            raise InstallError(f"cannot create backup directory {candidate}: {exc}") from exc
    raise InstallError(f"could not allocate unique backup directory under {backup_dir}")


def create_backup(
    bin_dir: Path,
    data_dir: Path,
    backup_dir: Path,
    source_dir: Path,
) -> Path | None:
    """Snapshot existing managed installation files into a private 0700 backup dir.

    Returns the backup directory path, or None on a fresh install (zero prior files).
    Never reads or touches config.toml, PEM keys, state.json, caches, shim/, or __pycache__/.
    """
    existing: list[tuple[ManagedFile, Path]] = []
    absent: list[tuple[ManagedFile, Path]] = []
    for spec in MANAGED_FILES:
        target = resolve_target_path(spec, bin_dir, data_dir)
        if target.exists():
            if not target.is_file():
                raise InstallError(f"existing managed target is not a regular file: {target}")
            existing.append((spec, target))
        elif target.is_symlink():
            raise InstallError(f"existing managed target is a broken symlink: {target}")
        else:
            absent.append((spec, target))

    if not existing:
        return None

    now_utc = dt.datetime.now(dt.timezone.utc)
    backup_path, backup_id = allocate_backup_dir(backup_dir, now_utc)
    try:
        manifest_files: list[dict[str, Any]] = []
        for spec, target in existing:
            try:
                st = target.stat()
            except OSError as exc:
                raise InstallError(f"cannot stat existing target {target}: {exc}") from exc
            orig_mode = stat.S_IMODE(st.st_mode)
            backup_file = backup_path / spec.backup_relpath
            # Ensure private 0700 subdirs inside the backup snapshot.
            cur = backup_file.parent
            subdirs: list[Path] = []
            while cur != backup_path and cur.parent != cur:
                subdirs.append(cur)
                cur = cur.parent
            for sub in reversed(subdirs):
                try:
                    sub.mkdir(exist_ok=True, mode=0o700)
                    sub.chmod(0o700)
                except OSError as exc:
                    raise InstallError(f"cannot create private backup subdir {sub}: {exc}") from exc
            digest, size = atomic_copy_file(target, backup_file, 0o600)
            # Re-verify written backup file hash immediately.
            verify_digest, verify_size = sha256_file(backup_file)
            if verify_digest != digest or verify_size != size:
                raise InstallError(f"backup integrity check failed immediately for {backup_file}")
            manifest_files.append(
                {
                    "key": spec.key,
                    "backup_relpath": spec.backup_relpath,
                    "target_path": str(target),
                    "source_path": str(source_dir / spec.repo_relpath),
                    "sha256": digest,
                    "size": size,
                    "mode": format_mode(orig_mode),
                }
            )

        manifest_absent = [
            {
                "key": spec.key,
                "target_path": str(target),
            }
            for spec, target in absent
        ]

        manifest = {
            "manifest_version": MANIFEST_VERSION,
            "created_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "backup_id": backup_id,
            "repo_root": str(source_dir),
            "repo_head": git_head_sha(source_dir),
            "installed_version_before": extract_version(data_dir / "agent_run.py"),
            "installing_version": extract_version(source_dir / "agent_run.py"),
            "bin_dir": str(bin_dir),
            "data_dir": str(data_dir),
            "files": manifest_files,
            "absent_files": manifest_absent,
        }
        payload = (json.dumps(manifest, indent=2, sort_keys=False) + "\n").encode("utf-8")
        atomic_write_bytes(backup_path / MANIFEST_FILENAME, payload, 0o600)
        atomic_symlink(backup_id, backup_dir / LATEST_LINK)
        fsync_dir(backup_path)
        return backup_path
    except BaseException:
        shutil.rmtree(backup_path, ignore_errors=True)
        raise


def _safe_child_path(root: Path, relpath: str) -> Path:
    if not isinstance(relpath, str) or not relpath or relpath.startswith("/"):
        raise InstallError(f"unsafe backup relative path: {relpath!r}")
    rel = Path(relpath)
    if any(part in ("..", "") for part in rel.parts):
        raise InstallError(f"path traversal detected in manifest: {relpath!r}")
    root_resolved = root.resolve()
    candidate = root / rel
    # Walk components to reject any symlink inside the backup directory.
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise InstallError(f"symlink not allowed inside backup snapshot: {cur}")
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise InstallError(f"cannot resolve backup file {candidate}: {exc}") from exc
    if root_resolved != resolved and root_resolved not in resolved.parents:
        raise InstallError(f"backup file escapes backup directory: {relpath!r}")
    return candidate


def verify_backup(
    backup_path: Path,
    *,
    bin_dir_override: Path | None = None,
    data_dir_override: Path | None = None,
) -> VerifiedBackup:
    """Validate backup manifest schema and all SHA-256 checksums BEFORE modifying anything."""
    if not backup_path.exists() or not backup_path.is_dir():
        raise InstallError(f"backup directory does not exist: {backup_path}")
    manifest_path = backup_path / MANIFEST_FILENAME
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise InstallError(f"backup manifest is missing: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallError(f"cannot parse backup manifest {manifest_path}: {exc}") from exc

    if not isinstance(manifest, dict):
        raise InstallError(f"invalid backup manifest format in {manifest_path}")
    if manifest.get("manifest_version") != MANIFEST_VERSION:
        raise InstallError(
            f"unsupported manifest_version in {manifest_path}: {manifest.get('manifest_version')!r}"
        )

    raw_bin_dir = manifest.get("bin_dir")
    raw_data_dir = manifest.get("data_dir")
    if bin_dir_override is not None:
        target_bin_dir = bin_dir_override
    elif isinstance(raw_bin_dir, str) and raw_bin_dir:
        target_bin_dir = Path(raw_bin_dir)
    else:
        target_bin_dir = default_bin_dir()

    if data_dir_override is not None:
        target_data_dir = data_dir_override
    elif isinstance(raw_data_dir, str) and raw_data_dir:
        target_data_dir = Path(raw_data_dir)
    else:
        target_data_dir = default_data_dir()

    raw_files = manifest.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise InstallError(f"backup manifest has no files to restore: {manifest_path}")

    seen_keys: set[str] = set()
    verified_files: list[VerifiedBackupFile] = []
    for entry in raw_files:
        if not isinstance(entry, dict):
            raise InstallError(f"malformed file entry in {manifest_path}")
        key = entry.get("key")
        if not isinstance(key, str) or key not in MANAGED_BY_KEY:
            raise InstallError(f"unknown or missing managed file key in manifest: {key!r}")
        if key in seen_keys:
            raise InstallError(f"duplicate file key in manifest: {key!r}")
        seen_keys.add(key)

        spec = MANAGED_BY_KEY[key]
        backup_rel = entry.get("backup_relpath")
        backup_file = _safe_child_path(backup_path, backup_rel)
        if not backup_file.is_file():
            raise InstallError(f"backed-up file is missing: {backup_file}")

        expected_sha = entry.get("sha256")
        if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise InstallError(f"invalid sha256 in manifest for {key}: {expected_sha!r}")

        expected_size = entry.get("size")
        if expected_size is not None and (
            not isinstance(expected_size, int) or isinstance(expected_size, bool) or expected_size < 0
        ):
            raise InstallError(f"invalid file size in manifest for {key}: {expected_size!r}")

        mode = parse_mode(entry.get("mode"))
        actual_sha, actual_size = sha256_file(backup_file)
        if actual_sha != expected_sha:
            raise InstallError(
                f"checksum verification failed for {backup_file}: "
                f"expected {expected_sha}, got {actual_sha}"
            )
        if expected_size is not None and actual_size != expected_size:
            raise InstallError(
                f"size verification failed for {backup_file}: "
                f"expected {expected_size}, got {actual_size}"
            )

        target_path = resolve_target_path(spec, target_bin_dir, target_data_dir)
        # When no CLI override was given, verify recorded target_path matches expected managed path.
        if bin_dir_override is None and data_dir_override is None:
            recorded_target = entry.get("target_path")
            if isinstance(recorded_target, str) and recorded_target:
                if Path(recorded_target).resolve() != target_path.resolve():
                    raise InstallError(
                        f"manifest target_path mismatch for {key}: "
                        f"recorded {recorded_target}, expected {target_path}"
                    )

        verified_files.append(
            VerifiedBackupFile(
                key=key,
                backup_file=backup_file,
                target_path=target_path,
                sha256=expected_sha,
                size=actual_size,
                mode=mode,
            )
        )

    absent_targets: list[Path] = []
    raw_absent = manifest.get("absent_files", [])
    if not isinstance(raw_absent, list):
        raise InstallError(f"malformed absent_files field in {manifest_path}")
    for entry in raw_absent:
        if not isinstance(entry, dict):
            raise InstallError(f"malformed absent_files entry in {manifest_path}")
        key = entry.get("key")
        if not isinstance(key, str) or key not in MANAGED_BY_KEY:
            raise InstallError(f"unknown key in absent_files: {key!r}")
        if key in seen_keys:
            raise InstallError(f"file key {key!r} listed in both files and absent_files")
        spec = MANAGED_BY_KEY[key]
        absent_targets.append(resolve_target_path(spec, target_bin_dir, target_data_dir))

    return VerifiedBackup(
        backup_path=backup_path,
        manifest=manifest,
        bin_dir=target_bin_dir,
        data_dir=target_data_dir,
        files=tuple(verified_files),
        absent_targets=tuple(absent_targets),
    )


def list_backup_dirs(backup_dir: Path) -> list[Path]:
    if not backup_dir.is_dir():
        return []
    entries: list[Path] = []
    for child in backup_dir.iterdir():
        if child.name == LATEST_LINK or child.name.startswith("."):
            continue
        if child.is_dir() and not child.is_symlink():
            entries.append(child)
    return sorted(entries, key=lambda p: p.name, reverse=True)


def resolve_backup_path(backup_dir: Path, explicit_backup: str | None) -> Path:
    if explicit_backup:
        direct = Path(explicit_backup).expanduser()
        if direct.exists():
            return direct.resolve()
        if "/" not in explicit_backup and os.sep not in explicit_backup:
            under_dir = backup_dir / explicit_backup
            if under_dir.exists():
                return under_dir.resolve()
        raise InstallError(f"backup path not found: {explicit_backup}")

    if not backup_dir.is_dir():
        raise InstallError(f"no backups available (directory does not exist: {backup_dir})")

    backup_root_resolved = backup_dir.resolve()
    latest = backup_dir / LATEST_LINK
    if latest.is_symlink() or latest.exists():
        resolved = latest.resolve()
        if not resolved.is_dir():
            raise InstallError(f"latest backup link is broken: {latest} -> {resolved}")
        if backup_root_resolved not in resolved.parents:
            raise InstallError(f"latest backup link escapes backup directory: {latest} -> {resolved}")
        return resolved

    candidates = [d for d in list_backup_dirs(backup_dir) if (d / MANIFEST_FILENAME).is_file()]
    if not candidates:
        raise InstallError(f"no valid backups found in {backup_dir}")
    return candidates[0].resolve()


def restore_verified_backup(verified: VerifiedBackup) -> tuple[list[Path], list[Path]]:
    """Atomically restore all files from an already-verified backup and verify restored hashes."""
    try:
        if not verified.bin_dir.is_dir():
            verified.bin_dir.mkdir(parents=True, exist_ok=True)
        if not verified.data_dir.is_dir():
            verified.data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InstallError(f"cannot prepare restore directory: {exc}") from exc

    restored: list[Path] = []
    for item in verified.files:
        # Skip redundant rewrites if the target file is already bit-for-bit and mode-identical
        # (critical when rolling back after a partial mid-upgrade failure on an unwritable dir).
        already_exact = False
        if item.target_path.is_file() and not item.target_path.is_symlink():
            try:
                cur_sha, cur_size = sha256_file(item.target_path)
                cur_mode = stat.S_IMODE(item.target_path.stat().st_mode)
                already_exact = (
                    cur_sha == item.sha256 and cur_size == item.size and cur_mode == item.mode
                )
            except (InstallError, OSError):
                already_exact = False
        if not already_exact:
            atomic_copy_file(item.backup_file, item.target_path, item.mode)
        restored.append(item.target_path)

    removed_absent: list[Path] = []
    for target in verified.absent_targets:
        if target.exists() or target.is_symlink():
            try:
                target.unlink()
            except OSError as exc:
                raise InstallError(f"cannot remove post-upgrade file {target}: {exc}") from exc
            removed_absent.append(target)

    clear_pycache(verified.data_dir)

    # Verify every restored file's checksum and mode on disk.
    for item in verified.files:
        actual_sha, actual_size = sha256_file(item.target_path)
        try:
            actual_mode = stat.S_IMODE(item.target_path.stat().st_mode)
        except OSError as exc:
            raise InstallError(f"cannot stat restored file {item.target_path}: {exc}") from exc
        if actual_sha != item.sha256 or actual_size != item.size:
            raise InstallError(
                f"post-restore checksum mismatch for {item.target_path}: "
                f"expected {item.sha256}, got {actual_sha}"
            )
        if actual_mode != item.mode:
            raise InstallError(
                f"post-restore permission mismatch for {item.target_path}: "
                f"expected {format_mode(item.mode)}, got {format_mode(actual_mode)}"
            )

    return restored, removed_absent


def _build_smoke_env(
    tmp_root: Path,
    launcher: Path,
    data_dir: Path,
    *,
    xdg_data_override: Path | None = None,
    xdg_config_override: Path | None = None,
    home_override: Path | None = None,
) -> dict[str, str]:
    tmp_home = home_override if home_override is not None else (tmp_root / "home")
    tmp_cfg = xdg_config_override if xdg_config_override is not None else (tmp_root / "config")
    tmp_cache = tmp_root / "cache"
    tmp_state = tmp_root / "state"
    tmp_gh_cfg = tmp_root / "gh-config"
    for directory in (tmp_home, tmp_cfg, tmp_cache, tmp_state, tmp_gh_cfg):
        directory.mkdir(parents=True, exist_ok=True)

    if xdg_data_override is not None:
        xdg_data = xdg_data_override
    elif data_dir.name == "agent-run":
        xdg_data = data_dir.parent
    else:
        xdg_data = tmp_root / "xdg-data-link"
        xdg_data.mkdir(parents=True, exist_ok=True)
        link = xdg_data / "agent-run"
        if not link.exists() and not link.is_symlink():
            os.symlink(data_dir.resolve(), link)

    env = os.environ.copy()
    for var in STRIPPED_ENV_VARS:
        env.pop(var, None)
    env.update(
        {
            "HOME": str(tmp_home),
            "XDG_CONFIG_HOME": str(tmp_cfg),
            "XDG_CACHE_HOME": str(tmp_cache),
            "XDG_STATE_HOME": str(tmp_state),
            "XDG_DATA_HOME": str(xdg_data),
            "GH_CONFIG_DIR": str(tmp_gh_cfg),
            "GH_PROMPT_DISABLED": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "AGENT_RUN_LAUNCHER": str(launcher.resolve()),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return env


def _run_smoke_cmd(
    cmd: list[str],
    *,
    env: dict[str, str],
    timeout: int,
    label: str,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise InstallError(f"smoke check failed: {label} timed out after {timeout}s") from exc
    except OSError as exc:
        raise InstallError(f"smoke check failed: cannot execute {label}: {exc}") from exc


def run_smoke_checks(
    bin_dir: Path,
    data_dir: Path,
    *,
    expected_version: str | None = None,
    run_tests: bool = True,
    full: bool = True,
    check_live_config: bool = False,
) -> list[str]:
    """Run strictly non-destructive, offline smoke checks against installed files."""
    launcher = bin_dir / "agent-run"
    impl = data_dir / "agent_run.py"
    checks_passed: list[str] = []

    # 1. Presence & executable bit checks
    for label, path in (("launcher", launcher), ("implementation", impl)):
        if not path.is_file():
            raise InstallError(f"smoke check failed: missing {label} at {path}")
        if not (stat.S_IMODE(path.stat().st_mode) & 0o100):
            raise InstallError(f"smoke check failed: {label} is not executable: {path}")

    # 2. In-memory syntax compilation (writes zero .pyc files)
    for path in (launcher, impl):
        try:
            source = path.read_text(encoding="utf-8")
            compile(source, str(path), "exec")
        except (OSError, SyntaxError, ValueError) as exc:
            raise InstallError(f"smoke check failed: syntax error in {path}: {exc}") from exc
    checks_passed.append("syntax")

    with tempfile.TemporaryDirectory(prefix="agent-run-smoke-") as tmp_str:
        tmp_root = Path(tmp_str)
        env = _build_smoke_env(tmp_root, launcher, data_dir)

        # 3. Isolated import check (stdlib-only, no bytecode written)
        import_code = (
            "import importlib.util, sys; "
            "spec = importlib.util.spec_from_file_location('agent_run_smoke', sys.argv[1]); "
            "assert spec is not None and spec.loader is not None; "
            "mod = importlib.util.module_from_spec(spec); "
            "spec.loader.exec_module(mod); "
            "assert isinstance(getattr(mod, 'VERSION', None), str) and mod.VERSION"
        )
        imp_res = _run_smoke_cmd(
            [sys.executable, "-B", "-c", import_code, str(impl)],
            env=env,
            timeout=SMOKE_TIMEOUT_SECONDS,
            label=f"import check ({impl})",
        )
        if imp_res.returncode != 0:
            detail = (imp_res.stderr or imp_res.stdout).strip()
            raise InstallError(f"smoke check failed: import check failed for {impl}: {detail}")
        checks_passed.append("import")

        # 4. Launcher --version
        ver_res = _run_smoke_cmd(
            [str(launcher), "--version"],
            env=env,
            timeout=SMOKE_TIMEOUT_SECONDS,
            label=f"`{launcher} --version`",
        )
        if ver_res.returncode != 0:
            detail = (ver_res.stderr or ver_res.stdout).strip()
            raise InstallError(
                f"smoke check failed: `{launcher} --version` exited {ver_res.returncode}: {detail}"
            )
        ver_out = ver_res.stdout.strip()
        if not ver_out:
            raise InstallError(f"smoke check failed: `{launcher} --version` produced empty output")
        if expected_version and expected_version not in ver_out:
            raise InstallError(
                f"smoke check failed: expected version {expected_version!r} in `{ver_out}`"
            )
        checks_passed.append(f"version ({ver_out})")

        # 5. Launcher --help
        help_res = _run_smoke_cmd(
            [str(launcher), "--help"],
            env=env,
            timeout=SMOKE_TIMEOUT_SECONDS,
            label=f"`{launcher} --help`",
        )
        if help_res.returncode != 0 or not (help_res.stdout.strip() or help_res.stderr.strip()):
            detail = (help_res.stderr or help_res.stdout).strip()
            raise InstallError(
                f"smoke check failed: `{launcher} --help` exited {help_res.returncode}: {detail}"
            )
        help_out = help_res.stdout + "\n" + help_res.stderr
        checks_passed.append("help")

        if not full:
            return checks_passed

        # 6. Offline config parsing check with synthetic dummy legacy config (never live config)
        if re.search(r"\bprofiles\b", help_out):
            synth_root = tmp_root / "synth-profiles"
            synth_cfg_home = synth_root / "config"
            synth_cfg_dir = synth_cfg_home / "agent-run"
            synth_cfg_dir.mkdir(parents=True, mode=0o700)
            synth_cfg_dir.chmod(0o700)
            dummy_pem = synth_root / "dummy.pem"
            dummy_pem.write_text("dummy key fixture; never used for signing\n", encoding="utf-8")
            dummy_pem.chmod(0o600)
            dummy_cfg = synth_cfg_dir / "config.toml"
            dummy_cfg.write_text(
                f'github_app_id = 100001\n'
                f'app_slug = "smoke-agent"\n'
                f'installation_id = 200002\n'
                f'bot_user_id = 300003\n'
                f'private_key_path = {json.dumps(str(dummy_pem))}\n',
                encoding="utf-8",
            )
            dummy_cfg.chmod(0o600)
            synth_env = _build_smoke_env(
                synth_root,
                launcher,
                data_dir,
                xdg_config_override=synth_cfg_home,
            )
            prof_res = _run_smoke_cmd(
                [str(launcher), "profiles"],
                env=synth_env,
                timeout=SMOKE_TIMEOUT_SECONDS,
                label="offline `profiles` check",
            )
            if prof_res.returncode != 0 or "smoke-agent" not in prof_res.stdout:
                detail = (prof_res.stderr or prof_res.stdout).strip()
                raise InstallError(
                    f"smoke check failed: offline `profiles` check exited {prof_res.returncode}: {detail}"
                )
            checks_passed.append("offline-profiles")

            # Optional explicit read-only live config compatibility check
            if check_live_config:
                live_cfg = default_config_path()
                if live_cfg.is_file():
                    live_env = _build_smoke_env(
                        tmp_root / "live-cfg-check",
                        launcher,
                        data_dir,
                        xdg_config_override=live_cfg.parent.parent,
                        home_override=home_dir(),
                    )
                    live_res = _run_smoke_cmd(
                        [str(launcher), "profiles"],
                        env=live_env,
                        timeout=SMOKE_TIMEOUT_SECONDS,
                        label="live config `profiles` check",
                    )
                    if live_res.returncode != 0:
                        detail = (live_res.stderr or live_res.stdout).strip()
                        raise InstallError(
                            f"smoke check failed: live config `profiles` check exited "
                            f"{live_res.returncode}: {detail}"
                        )
                    checks_passed.append("live-config-profiles")

        # 7. Installed unit test suite inside isolated temp XDG dirs
        installed_tests = data_dir / "tests" / "test_agent_run.py"
        if run_tests and installed_tests.is_file():
            test_root = tmp_root / "unit-tests"
            test_xdg_data = test_root / "xdg-data"
            test_pkg_dir = test_xdg_data / "agent-run"
            test_pkg_dir.mkdir(parents=True, exist_ok=True)
            os.symlink(impl.resolve(), test_pkg_dir / "agent_run.py")
            test_env = _build_smoke_env(
                test_root,
                launcher,
                data_dir,
                xdg_data_override=test_xdg_data,
            )
            test_res = _run_smoke_cmd(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "unittest",
                    "discover",
                    "-s",
                    str(data_dir / "tests"),
                    "-p",
                    "test_agent_run.py",
                ],
                env=test_env,
                timeout=TEST_TIMEOUT_SECONDS,
                label="installed unit tests",
            )
            if test_res.returncode != 0:
                detail = (test_res.stderr or test_res.stdout).strip()
                # Keep tail of output readable if very long
                if len(detail) > 2000:
                    detail = "...\n" + detail[-2000:]
                raise InstallError(
                    f"smoke check failed: installed unit tests failed (exit {test_res.returncode}):\n{detail}"
                )
            checks_passed.append("installed-tests")

    return checks_passed


def format_rollback_command(
    backup_path: Path,
    bin_dir: Path,
    data_dir: Path,
    backup_dir: Path,
    *,
    custom_bin: bool,
    custom_data: bool,
    custom_backup: bool,
) -> str:
    script = Path(__file__).resolve()
    parts = [str(script), "rollback", "--backup", str(backup_path)]
    if custom_bin:
        parts.extend(["--bin-dir", str(bin_dir)])
    if custom_data:
        parts.extend(["--data-dir", str(data_dir)])
    if custom_backup:
        parts.extend(["--backup-dir", str(backup_dir)])
    return " ".join(shlex.quote(p) for p in parts)


def check_v2_config_rollback_warning(restored_version: str | None) -> str | None:
    """Read-only check: warn if rolling back to v0.1.x while config.toml uses v2 format."""
    if not restored_version or not restored_version.startswith("0.1."):
        return None
    cfg_path = default_config_path()
    if not cfg_path.is_file():
        return None
    try:
        with cfg_path.open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, ValueError):
        return None
    if data.get("version") == 2 or "profiles" in data:
        return (
            f"Warning: {cfg_path} uses v2 multi-profile format (`version = 2` / `[profiles]`), "
            f"but restored agent-run {restored_version} expects the legacy flat 5-key format. "
            f"{cfg_path} was NOT modified."
        )
    return None


def _handle_install_failure(
    *,
    phase_label: str,
    exc: Exception,
    backup_path: Path | None,
    bin_dir: Path,
    data_dir: Path,
    backup_dir: Path,
    custom_bin: bool,
    custom_data: bool,
    custom_backup: bool,
    no_auto_rollback: bool,
) -> int:
    print(f"ERROR: {exc}", file=sys.stderr)
    if backup_path is not None and not no_auto_rollback:
        print(
            f"{phase_label} on upgrade; automatically rolling back to {backup_path}...",
            file=sys.stderr,
        )
        try:
            verified = verify_backup(
                backup_path,
                bin_dir_override=bin_dir,
                data_dir_override=data_dir,
            )
            restore_verified_backup(verified)
            restored_keys = {item.key for item in verified.files}
            if {"launcher", "implementation"}.issubset(restored_keys):
                restored_ver = extract_version(data_dir / "agent_run.py")
                run_smoke_checks(
                    bin_dir,
                    data_dir,
                    expected_version=restored_ver,
                    run_tests=False,
                    full=False,
                )
        except (InstallError, OSError) as rb_exc:
            print(
                f"CRITICAL: automatic rollback from {backup_path} also failed: {rb_exc}",
                file=sys.stderr,
            )
            return 1
        print(
            f"Automatic rollback succeeded: restored prior installation from {backup_path}.",
            file=sys.stderr,
        )
        return 1
    if backup_path is not None:
        rb_cmd = format_rollback_command(
            backup_path,
            bin_dir,
            data_dir,
            backup_dir,
            custom_bin=custom_bin,
            custom_data=custom_data,
            custom_backup=custom_backup,
        )
        print(f"Rollback command:\n  {rb_cmd}", file=sys.stderr)
    else:
        print(
            f"{phase_label} on fresh install (no prior backup to roll back to).",
            file=sys.stderr,
        )
    return 1


def cmd_install(args: argparse.Namespace) -> int:
    source_dir = (
        _normalize_dir_path(Path(args.source_dir), label="source directory")
        if args.source_dir
        else default_source_dir()
    )
    custom_bin = args.bin_dir is not None
    custom_data = args.data_dir is not None
    custom_backup = args.backup_dir is not None
    bin_dir = _normalize_dir_path(
        Path(args.bin_dir) if custom_bin else default_bin_dir(),
        label="bin directory",
    )
    data_dir = _normalize_dir_path(
        Path(args.data_dir) if custom_data else default_data_dir(),
        label="data directory",
    )
    backup_dir = _normalize_dir_path(
        Path(args.backup_dir) if custom_backup else default_backup_dir(),
        reject_symlink=True,
        label="backup directory",
    )

    # Validate all source files exist before touching anything.
    missing_sources = [
        source_dir / spec.repo_relpath
        for spec in MANAGED_FILES
        if not (source_dir / spec.repo_relpath).is_file()
    ]
    if missing_sources:
        joined = ", ".join(str(p) for p in missing_sources)
        raise InstallError(f"missing required source file(s) in {source_dir}: {joined}")

    expected_version = extract_version(source_dir / "agent_run.py")

    # Take private 0700 backup if any managed files already exist.
    backup_path = create_backup(bin_dir, data_dir, backup_dir, source_dir)

    # Atomically install managed files with exact modes and clear stale bytecode.
    installed_records: list[tuple[Path, int, str]] = []
    removed_pycache: list[Path] = []
    try:
        if not bin_dir.is_dir():
            bin_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        if not data_dir.is_dir():
            data_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        if not (data_dir / "tests").is_dir():
            (data_dir / "tests").mkdir(parents=True, exist_ok=True, mode=0o755)

        for spec in MANAGED_FILES:
            src = source_dir / spec.repo_relpath
            dst = resolve_target_path(spec, bin_dir, data_dir)
            digest, _ = atomic_copy_file(src, dst, spec.mode)
            installed_records.append((dst, spec.mode, digest))

        removed_pycache = clear_pycache(data_dir)
    except (InstallError, OSError) as install_exc:
        return _handle_install_failure(
            phase_label="Installation failed",
            exc=install_exc,
            backup_path=backup_path,
            bin_dir=bin_dir,
            data_dir=data_dir,
            backup_dir=backup_dir,
            custom_bin=custom_bin,
            custom_data=custom_data,
            custom_backup=custom_backup,
            no_auto_rollback=args.no_auto_rollback,
        )

    # Run non-destructive smoke checks unless disabled.
    smoke_results: list[str] = []
    if not args.no_smoke_check:
        try:
            smoke_results = run_smoke_checks(
                bin_dir,
                data_dir,
                expected_version=expected_version,
                run_tests=not args.skip_tests,
                full=True,
                check_live_config=args.check_live_config,
            )
        except (InstallError, OSError) as smoke_exc:
            return _handle_install_failure(
                phase_label="Smoke check failed",
                exc=smoke_exc,
                backup_path=backup_path,
                bin_dir=bin_dir,
                data_dir=data_dir,
                backup_dir=backup_dir,
                custom_bin=custom_bin,
                custom_data=custom_data,
                custom_backup=custom_backup,
                no_auto_rollback=args.no_auto_rollback,
            )

    # Print clear summary.
    action = "Upgraded" if backup_path is not None else "Installed"
    ver_label = f" v{expected_version}" if expected_version else ""
    print(f"{action} agent-run{ver_label}:")
    for dst, mode, digest in installed_records:
        print(f"  {dst} ({format_mode(mode)}, sha256:{digest[:12]})")
    if removed_pycache:
        print(f"Cleared stale bytecode: {len(removed_pycache)} path(s)")
    if backup_path is None:
        print("Fresh install: no prior files to back up")
    else:
        print(f"Backup: {backup_path}")
        rb_cmd = format_rollback_command(
            backup_path,
            bin_dir,
            data_dir,
            backup_dir,
            custom_bin=custom_bin,
            custom_data=custom_data,
            custom_backup=custom_backup,
        )
        print(f"Rollback: {rb_cmd}")
    if args.no_smoke_check:
        print("Smoke checks: skipped (--no-smoke-check)")
    else:
        print(f"Smoke checks: PASS ({', '.join(smoke_results)})")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    if args.backup_pos and args.backup_opt and args.backup_pos != args.backup_opt:
        raise UsageError("conflicting backup paths provided via positional argument and --backup")
    explicit_backup = args.backup_opt or args.backup_pos

    bin_dir_override = (
        _normalize_dir_path(Path(args.bin_dir), label="bin directory") if args.bin_dir else None
    )
    data_dir_override = (
        _normalize_dir_path(Path(args.data_dir), label="data directory") if args.data_dir else None
    )
    backup_dir = _normalize_dir_path(
        Path(args.backup_dir) if args.backup_dir else default_backup_dir(),
        reject_symlink=True,
        label="backup directory",
    )

    backup_path = resolve_backup_path(backup_dir, explicit_backup)

    # Verify manifest and all SHA-256 checksums BEFORE modifying anything.
    verified = verify_backup(
        backup_path,
        bin_dir_override=bin_dir_override,
        data_dir_override=data_dir_override,
    )

    restored, removed_absent = restore_verified_backup(verified)
    restored_version = extract_version(verified.data_dir / "agent_run.py")
    restored_keys = {item.key for item in verified.files}

    smoke_results: list[str] = []
    if not args.no_smoke_check and {"launcher", "implementation"}.issubset(restored_keys):
        smoke_results = run_smoke_checks(
            verified.bin_dir,
            verified.data_dir,
            expected_version=restored_version,
            run_tests=False,
            full=False,
        )

    ver_label = f" v{restored_version}" if restored_version else ""
    print(f"Rolled back agent-run{ver_label} from {verified.backup_path}:")
    for item in verified.files:
        print(f"  restored {item.target_path} ({format_mode(item.mode)}, sha256:{item.sha256[:12]})")
    for path in removed_absent:
        print(f"  removed  {path} (absent prior to upgrade)")
    if args.no_smoke_check:
        print("Post-rollback checks: skipped (--no-smoke-check)")
    elif not {"launcher", "implementation"}.issubset(restored_keys):
        print("Post-rollback checks: skipped (partial backup without launcher/implementation)")
    else:
        print(f"Post-rollback checks: PASS ({', '.join(smoke_results)})")

    if bin_dir_override is None and data_dir_override is None:
        warning = check_v2_config_rollback_warning(restored_version)
        if warning:
            print(warning, file=sys.stderr)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    source_dir = (
        _normalize_dir_path(Path(args.source_dir), label="source directory")
        if args.source_dir
        else default_source_dir()
    )
    bin_dir = _normalize_dir_path(
        Path(args.bin_dir) if args.bin_dir else default_bin_dir(),
        label="bin directory",
    )
    data_dir = _normalize_dir_path(
        Path(args.data_dir) if args.data_dir else default_data_dir(),
        label="data directory",
    )
    backup_dir = _normalize_dir_path(
        Path(args.backup_dir) if args.backup_dir else default_backup_dir(),
        reject_symlink=True,
        label="backup directory",
    )

    repo_version = extract_version(source_dir / "agent_run.py")
    installed_version = extract_version(data_dir / "agent_run.py")
    repo_head = git_head_sha(source_dir)

    file_statuses: list[dict[str, Any]] = []
    for spec in MANAGED_FILES:
        src = source_dir / spec.repo_relpath
        dst = resolve_target_path(spec, bin_dir, data_dir)
        src_sha, src_size = sha256_file(src) if src.is_file() else (None, None)
        if dst.is_file():
            dst_sha, dst_size = sha256_file(dst)
            dst_mode = format_mode(dst.stat().st_mode)
            if src_sha is None:
                state = "installed (repo file missing)"
            elif dst_sha == src_sha and dst_mode == format_mode(spec.mode):
                state = "up-to-date"
            elif dst_sha == src_sha:
                state = f"mode-mismatch (expected {format_mode(spec.mode)}, got {dst_mode})"
            else:
                state = "outdated"
        else:
            dst_sha, dst_size, dst_mode = None, None, None
            state = "missing"
        file_statuses.append(
            {
                "key": spec.key,
                "repo_path": str(src),
                "repo_sha256": src_sha,
                "installed_path": str(dst),
                "installed_sha256": dst_sha,
                "installed_mode": dst_mode,
                "expected_mode": format_mode(spec.mode),
                "state": state,
            }
        )

    stale_pycache = [str(p) for p in find_pycache(data_dir)]

    latest_link = backup_dir / LATEST_LINK
    latest_target = str(latest_link.resolve()) if latest_link.exists() else None
    backups_info: list[dict[str, Any]] = []
    for bdir in list_backup_dirs(backup_dir):
        entry: dict[str, Any] = {
            "id": bdir.name,
            "path": str(bdir),
            "is_latest": latest_target == str(bdir.resolve()),
            "mode": format_mode(bdir.stat().st_mode),
        }
        try:
            verified = verify_backup(bdir)
            entry["valid"] = True
            entry["created_at"] = verified.manifest.get("created_at")
            entry["version_before"] = verified.manifest.get("installed_version_before")
            entry["file_count"] = len(verified.files)
        except InstallError as exc:
            entry["valid"] = False
            entry["error"] = str(exc)
        backups_info.append(entry)

    report = {
        "source_dir": str(source_dir),
        "repo_head": repo_head,
        "repo_version": repo_version,
        "bin_dir": str(bin_dir),
        "data_dir": str(data_dir),
        "backup_dir": str(backup_dir),
        "installed_version": installed_version,
        "files": file_statuses,
        "stale_pycache": stale_pycache,
        "backups": backups_info,
    }

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"Source repo:       {source_dir} (version={repo_version or 'unknown'}, head={repo_head[:12] if repo_head else 'none'})")
    print(f"Installed launcher:{' '}{bin_dir / 'agent-run'}")
    print(f"Installed data:    {data_dir} (version={installed_version or 'not installed'})")
    print(f"Backup directory:  {backup_dir}")
    print("Managed files:")
    for item in file_statuses:
        inst_hash = item["installed_sha256"][:12] if item["installed_sha256"] else "-"
        repo_hash = item["repo_sha256"][:12] if item["repo_sha256"] else "-"
        mode_str = item["installed_mode"] or "-"
        print(
            f"  {item['key']:15s} {item['state']:14s} "
            f"installed={inst_hash} ({mode_str}) repo={repo_hash}  {item['installed_path']}"
        )
    if stale_pycache:
        print(f"Stale bytecode:    {len(stale_pycache)} path(s)")
    if backups_info:
        print(f"Backups ({len(backups_info)}):")
        for b in backups_info:
            marker = " [latest]" if b["is_latest"] else ""
            if b["valid"]:
                print(
                    f"  {b['id']}{marker}: valid ({b['file_count']} files, "
                    f"prior={b.get('version_before') or 'unknown'}, mode={b['mode']})"
                )
            else:
                print(f"  {b['id']}{marker}: INVALID ({b['error']})")
    else:
        print("Backups:           none")
    return 0


def _add_path_args(parser: argparse.ArgumentParser, *, include_source: bool = True) -> None:
    parser.add_argument(
        "--bin-dir",
        default=None,
        help="Destination directory for the agent-run launcher (default: ~/.local/bin)",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Destination runtime directory (default: $XDG_DATA_HOME/agent-run)",
    )
    parser.add_argument(
        "--backup-dir",
        default=None,
        help="Private backup root directory (default: $XDG_STATE_HOME/agent-run/backups)",
    )
    if include_source:
        parser.add_argument(
            "--source-dir",
            default=None,
            help="Repository source directory (default: parent of scripts/)",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install.py",
        description="Reproducible installer, upgrader, private backup, and rollback tool for agent-run.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_install = sub.add_parser(
        "install",
        help="Install or upgrade agent-run with private backup, atomic replace, and smoke checks.",
    )
    _add_path_args(p_install, include_source=True)
    p_install.add_argument(
        "--no-smoke-check",
        action="store_true",
        help="Skip post-install smoke checks.",
    )
    p_install.add_argument(
        "--skip-tests",
        action="store_true",
        help="Skip running the installed unit test suite during smoke checks.",
    )
    p_install.add_argument(
        "--auto-rollback",
        action="store_true",
        help="Automatically roll back if upgrade smoke checks fail (enabled by default).",
    )
    p_install.add_argument(
        "--no-auto-rollback",
        action="store_true",
        help="Do not automatically roll back on smoke-check failure; print the rollback command instead.",
    )
    p_install.add_argument(
        "--check-live-config",
        action="store_true",
        help="Also run read-only `agent-run profiles` against existing live config.toml.",
    )
    p_install.set_defaults(func=cmd_install)

    p_rollback = sub.add_parser(
        "rollback",
        help="Verify checksums and restore a previous private backup.",
    )
    p_rollback.add_argument(
        "backup_pos",
        nargs="?",
        default=None,
        metavar="BACKUP_PATH",
        help="Backup directory or snapshot name (defaults to latest backup).",
    )
    p_rollback.add_argument(
        "--backup",
        dest="backup_opt",
        default=None,
        metavar="PATH",
        help="Backup directory or snapshot name (defaults to latest backup).",
    )
    _add_path_args(p_rollback, include_source=False)
    p_rollback.add_argument(
        "--no-smoke-check",
        action="store_true",
        help="Skip post-rollback verification checks.",
    )
    p_rollback.set_defaults(func=cmd_rollback)

    p_status = sub.add_parser(
        "status",
        help="Read-only inspection of installed files, versions/hashes vs repo, and backups.",
    )
    _add_path_args(p_status, include_source=True)
    p_status.add_argument(
        "--json",
        action="store_true",
        help="Output status report as JSON.",
    )
    p_status.set_defaults(func=cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if getattr(args, "auto_rollback", False) and getattr(args, "no_auto_rollback", False):
            raise UsageError("cannot combine --auto-rollback and --no-auto-rollback")
        return args.func(args)
    except UsageError as exc:
        print(f"usage error: {exc}", file=sys.stderr)
        return 2
    except InstallError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
