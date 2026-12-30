#!/usr/bin/env python3
"""Provider-independent multi-identity GitHub App wrapper for local agent sessions."""

from __future__ import annotations

import dataclasses
import datetime as dt
import fcntl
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
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, TypeVar

VERSION = "0.2.0"
REFRESH_MARGIN = 300
GITHUB_API = "https://api.github.com"
REQUIRED_CONFIG = (
    "github_app_id",
    "app_slug",
    "installation_id",
    "bot_user_id",
    "private_key_path",
)
PROFILE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
APP_SLUG_RE = re.compile(r"^[a-zA-Z0-9-]+$")
DEFAULT_BRANCH_NAMES = frozenset({"main", "master"})
RESERVED_SUBCOMMANDS = frozenset(
    {
        "help",
        "setup",
        "doctor",
        "profiles",
        "list",
        "status",
        "assign",
        "reassign",
        "unassign",
        "cleanup",
        "prune",
        "review",
    }
)
FILTERED_GIT_KEYS = frozenset(
    {
        "user.name",
        "user.email",
        "user.signingkey",
        "author.name",
        "author.email",
        "committer.name",
        "committer.email",
        "commit.gpgsign",
        "tag.gpgsign",
        "gpg.format",
    }
)
GRAPHQL_REVIEW_MUTATIONS = ("addpullrequestreview", "submitpullrequestreview")
_UNSET: Any = object()
T = TypeVar("T")


class AgentRunError(Exception):
    exit_code: int = 1


class UsageError(AgentRunError):
    exit_code: int = 2


# ---------------------------------------------------------------------------
# XDG paths & atomic private file helpers
# ---------------------------------------------------------------------------


def home() -> Path:
    return Path(os.environ.get("HOME", str(Path.home()))).expanduser()


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", str(home() / ".config"))).expanduser() / "agent-run"


def config_path() -> Path:
    return config_dir() / "config.toml"


def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", str(home() / ".cache"))).expanduser() / "agent-run"


def token_cache_dir() -> Path:
    return cache_dir() / "tokens"


def gh_config_dir() -> Path:
    return cache_dir() / "gh-config"


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", str(home() / ".local" / "state"))).expanduser() / "agent-run"


def state_path() -> Path:
    return state_dir() / "state.json"


def state_lock_path() -> Path:
    return state_dir() / "state.lock"


def data_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME", str(home() / ".local" / "share"))).expanduser() / "agent-run"


def shim_dir() -> Path:
    return data_dir() / "shim"


def launcher_path() -> Path:
    override = os.environ.get("AGENT_RUN_LAUNCHER")
    if override:
        return Path(override).expanduser()
    return home() / ".local" / "bin" / "agent-run"


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except OSError as exc:
        raise AgentRunError(f"cannot set private permissions on {path}: {exc}") from exc


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    ensure_private_dir(path.parent)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        try:
            directory_fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except (AttributeError, OSError):
            pass
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def external_path(name: str, path_value: str | None = None) -> str | None:
    path_value = path_value if path_value is not None else os.environ.get("PATH", os.defpath)
    shim = str(shim_dir())
    clean = os.pathsep.join(
        part for part in path_value.split(os.pathsep) if os.path.realpath(part or ".") != os.path.realpath(shim)
    )
    return shutil.which(name, path=clean)


# ---------------------------------------------------------------------------
# Domain model: bot identities, profiles & attribution
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Profile:
    name: str
    github_app_id: int
    app_slug: str
    installation_id: int
    bot_user_id: int
    private_key_path: str

    @property
    def bot_login(self) -> str:
        return f"{self.app_slug}[bot]"

    @property
    def bot_email(self) -> str:
        return f"{self.bot_user_id}+{self.app_slug}[bot]@users.noreply.github.com"

    def to_dict(self) -> dict[str, Any]:
        return {
            "github_app_id": self.github_app_id,
            "app_slug": self.app_slug,
            "installation_id": self.installation_id,
            "bot_user_id": self.bot_user_id,
            "private_key_path": self.private_key_path,
        }


@dataclasses.dataclass(frozen=True)
class AppConfig:
    format_version: int
    profiles: dict[str, Profile]
    default_profile: str | None


@dataclasses.dataclass(frozen=True)
class GitContext:
    repo_common_dir: str
    git_dir: str
    worktree_path: str
    branch: str | None
    github_repo: str | None


def is_bot_login(login: str, user_type: str | None = None) -> bool:
    lowered = login.strip().lower()
    if (user_type or "").strip().lower() == "bot":
        return True
    return lowered.endswith("[bot]") or lowered.startswith("app/")


def normalize_bot_login(login: str) -> str:
    value = login.strip().lower()
    if value.startswith("app/"):
        value = value[4:]
    if value.endswith("[bot]"):
        value = value[:-5]
    return value


def profiles_same_bot(first: Profile, second: Profile) -> bool:
    if first.github_app_id == second.github_app_id:
        return True
    if first.bot_user_id == second.bot_user_id:
        return True
    return normalize_bot_login(first.bot_login) == normalize_bot_login(second.bot_login)


def profile_matches_github_user(
    profile: Profile,
    user_id: int,
    login: str,
    user_type: str | None = None,
) -> bool:
    if profile.bot_user_id == user_id:
        return True
    if is_bot_login(login, user_type) and normalize_bot_login(profile.bot_login) == normalize_bot_login(login):
        return True
    return False


def find_alias_groups(profiles: Mapping[str, Profile]) -> list[list[str]]:
    names = sorted(profiles)
    visited: set[str] = set()
    groups: list[list[str]] = []
    for name in names:
        if name in visited:
            continue
        group = [name]
        visited.add(name)
        for other in names:
            if other in visited:
                continue
            if profiles_same_bot(profiles[name], profiles[other]):
                group.append(other)
                visited.add(other)
        if len(group) > 1:
            groups.append(group)
    return groups


def validate_attribution_part(label: str, value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise UsageError(f"{label} must not be empty")
    if len(cleaned) > 128:
        raise UsageError(f"{label} must be 128 characters or fewer")
    for ch in cleaned:
        if ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "<>":
            raise UsageError(f"{label} contains forbidden character(s) for Git identity headers")
    return cleaned


def resolve_attribution(
    *,
    cli_harness: Any = _UNSET,
    cli_model: Any = _UNSET,
    source_env: Mapping[str, str] | None = None,
    review_mode: bool = False,
) -> tuple[str | None, str | None]:
    env = os.environ if source_env is None else source_env
    suppress_env = review_mode and env.get("AGENT_RUN_MODE") == "author"
    raw_env_harness = "" if suppress_env else env.get("AGENT_RUN_HARNESS", "")
    raw_env_model = "" if suppress_env else env.get("AGENT_RUN_MODEL", "")
    env_harness = raw_env_harness.strip() or None
    env_model = raw_env_model.strip() or None

    harness_changed = False
    if cli_harness is _UNSET:
        harness = validate_attribution_part("AGENT_RUN_HARNESS", env_harness) if env_harness else None
    else:
        if not isinstance(cli_harness, str):
            raise UsageError("--harness must be a string")
        stripped_h = cli_harness.strip()
        if not stripped_h:
            if cli_model is not _UNSET and isinstance(cli_model, str) and cli_model.strip():
                raise UsageError("--model cannot be used when --harness is cleared")
            return None, None
        harness = validate_attribution_part("--harness", stripped_h)
        harness_changed = env_harness is not None and harness != env_harness

    if cli_model is _UNSET:
        if harness_changed:
            model = None
        elif env_model:
            model = validate_attribution_part("AGENT_RUN_MODEL", env_model)
        else:
            model = None
    else:
        if not isinstance(cli_model, str):
            raise UsageError("--model must be a string")
        stripped_m = cli_model.strip()
        model = None if not stripped_m else validate_attribution_part("--model", stripped_m)

    if model is not None and harness is None:
        raise UsageError("--model requires --harness (or AGENT_RUN_HARNESS)")
    return harness, model


def format_author_name(profile: Profile, harness: str | None, model: str | None) -> str:
    if harness and model:
        return f"{harness} ({model})"
    if harness:
        return harness
    return profile.bot_login


# ---------------------------------------------------------------------------
# Configuration parsing, validation & serialization (v1 flat + v2 profiles)
# ---------------------------------------------------------------------------


def validate_profile_name(name: str) -> str:
    if not isinstance(name, str) or not PROFILE_NAME_RE.fullmatch(name):
        raise AgentRunError(
            f"invalid profile name {name!r}: must start with alphanumeric and contain only letters, digits, '.', '_', or '-' (max 64 chars)"
        )
    return name


def validate_profile_key(profile: Profile) -> None:
    key_path = Path(profile.private_key_path)
    if not key_path.is_file():
        raise AgentRunError(
            f"GitHub App private key for profile '{profile.name}' does not exist: {key_path}\n"
            "Check private_key_path or run `agent-run setup`."
        )
    if not os.access(key_path, os.R_OK):
        raise AgentRunError(f"GitHub App private key for profile '{profile.name}' is not readable: {key_path}")
    if stat.S_IMODE(key_path.stat().st_mode) & 0o077:
        raise AgentRunError(
            f"GitHub App private key permissions are too open for profile '{profile.name}': {key_path}\n"
            f"Run `chmod 600 {shlex.quote(str(key_path))}` or rerun `agent-run setup`."
        )


def _parse_profile_entry(
    name: str,
    data: Mapping[str, Any],
    base_dir: Path,
    *,
    check_key: bool,
) -> Profile:
    validate_profile_name(name)
    if not isinstance(data, Mapping):
        raise AgentRunError(f"profile '{name}' must be a TOML table")
    missing = [key for key in REQUIRED_CONFIG if key not in data]
    unknown = sorted(set(data) - set(REQUIRED_CONFIG))
    if missing:
        raise AgentRunError(
            f"configuration for profile '{name}' is missing: {', '.join(missing)}\n"
            "Run `agent-run setup` to complete it."
        )
    if unknown:
        raise AgentRunError(f"unknown configuration field(s) in profile '{name}': {', '.join(unknown)}")

    app_id = data["github_app_id"]
    installation_id = data["installation_id"]
    bot_id = data["bot_user_id"]
    if not isinstance(app_id, int) or isinstance(app_id, bool) or app_id <= 0:
        raise AgentRunError(f"github_app_id must be a positive integer (profile '{name}')")
    if not isinstance(installation_id, int) or isinstance(installation_id, bool) or installation_id <= 0:
        raise AgentRunError(f"installation_id must be a positive integer (profile '{name}')")
    if not isinstance(bot_id, int) or isinstance(bot_id, bool) or bot_id <= 0:
        raise AgentRunError(f"bot_user_id must be a positive integer (profile '{name}')")

    slug = data["app_slug"]
    if not isinstance(slug, str) or not APP_SLUG_RE.fullmatch(slug):
        raise AgentRunError(f"app_slug must contain only letters, digits, or hyphens (profile '{name}')")

    raw_key = data["private_key_path"]
    if not isinstance(raw_key, str) or not raw_key:
        raise AgentRunError(f"private_key_path must be a non-empty path string (profile '{name}')")
    key_path = Path(raw_key).expanduser()
    if not key_path.is_absolute():
        key_path = (base_dir / key_path).resolve()
    else:
        key_path = key_path.resolve()

    profile = Profile(
        name=name,
        github_app_id=app_id,
        app_slug=slug,
        installation_id=installation_id,
        bot_user_id=bot_id,
        private_key_path=str(key_path),
    )
    if check_key:
        validate_profile_key(profile)
    return profile


def load_config(
    path: Path | None = None,
    *,
    check_keys: bool = False,
    repair_permissions: bool = False,
) -> AppConfig:
    try:
        import tomllib
    except ImportError as exc:
        raise AgentRunError("Python 3.11 or newer is required (tomllib is unavailable)") from exc

    cfg_path = config_path() if path is None else path
    try:
        if repair_permissions:
            if cfg_path.exists() and stat.S_IMODE(cfg_path.stat().st_mode) & 0o077:
                cfg_path.chmod(0o600)
            if cfg_path.parent.exists() and stat.S_IMODE(cfg_path.parent.stat().st_mode) & 0o077:
                cfg_path.parent.chmod(0o700)
        with cfg_path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError as exc:
        raise AgentRunError(
            f"configuration not found: {cfg_path}\nRun `agent-run setup` to configure the GitHub App."
        ) from exc
    except (OSError, ValueError) as exc:
        raise AgentRunError(f"cannot read {cfg_path}: {exc}") from exc

    v2_keys = {"version", "default_profile", "profiles"}
    has_v1 = any(key in data for key in REQUIRED_CONFIG)
    has_v2 = any(key in data for key in v2_keys)

    if has_v1 and has_v2:
        raise AgentRunError(
            f"configuration {cfg_path} mixes legacy top-level fields with multi-profile fields (version/profiles/default_profile)"
        )

    if has_v2:
        unknown_top = sorted(set(data) - v2_keys)
        if unknown_top:
            raise AgentRunError(f"unknown top-level configuration field(s): {', '.join(unknown_top)}")
        version = data.get("version")
        if version != 2 or isinstance(version, bool):
            raise AgentRunError("multi-profile configuration requires `version = 2`")
        raw_profiles = data.get("profiles")
        if not isinstance(raw_profiles, dict) or not raw_profiles:
            raise AgentRunError("multi-profile configuration requires at least one [profiles.<name>] table")
        profiles: dict[str, Profile] = {}
        for pname, entry in raw_profiles.items():
            profiles[pname] = _parse_profile_entry(pname, entry, cfg_path.parent, check_key=check_keys)
        default_profile = data.get("default_profile")
        if default_profile is not None:
            if not isinstance(default_profile, str) or default_profile not in profiles:
                raise AgentRunError(
                    f"default_profile {default_profile!r} does not match any configured profile ({', '.join(sorted(profiles))})"
                )
        return AppConfig(format_version=2, profiles=profiles, default_profile=default_profile)

    # Legacy flat 5-key format (v0.1.0 zero-touch compatibility)
    missing = [key for key in REQUIRED_CONFIG if key not in data]
    unknown = sorted(set(data) - set(REQUIRED_CONFIG))
    if missing:
        raise AgentRunError(
            f"configuration is missing: {', '.join(missing)}\nRun `agent-run setup` to complete it."
        )
    if unknown:
        raise AgentRunError(f"unknown configuration field(s): {', '.join(unknown)}")
    slug = data["app_slug"]
    if not isinstance(slug, str) or not APP_SLUG_RE.fullmatch(slug):
        raise AgentRunError("app_slug must contain only letters, digits, or hyphens")
    profile = _parse_profile_entry(slug, data, cfg_path.parent, check_key=check_keys)
    return AppConfig(format_version=1, profiles={slug: profile}, default_profile=slug)


def parse_toml(path: Path) -> dict[str, Any]:
    """Backward-compatible single-profile parser returning a flat 5-key dict."""
    app_cfg = load_config(path, check_keys=False)
    if app_cfg.default_profile and app_cfg.default_profile in app_cfg.profiles:
        chosen = app_cfg.profiles[app_cfg.default_profile]
    elif len(app_cfg.profiles) == 1:
        chosen = next(iter(app_cfg.profiles.values()))
    else:
        raise UsageError(
            f"multiple profiles configured ({', '.join(sorted(app_cfg.profiles))}) with no default_profile"
        )
    validate_profile_key(chosen)
    return chosen.to_dict()


def toml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _format_profile_fields(data: Mapping[str, Any]) -> str:
    return (
        f"github_app_id = {int(data['github_app_id'])}\n"
        f"app_slug = {toml_quote(str(data['app_slug']))}\n"
        f"installation_id = {int(data['installation_id'])}\n"
        f"bot_user_id = {int(data['bot_user_id'])}\n"
        f"private_key_path = {toml_quote(str(Path(data['private_key_path']).resolve()))}\n"
    )


def write_app_config(cfg: AppConfig, path: Path | None = None) -> None:
    target = config_path() if path is None else path
    ensure_private_dir(target.parent)
    if cfg.format_version == 1 and len(cfg.profiles) == 1:
        sole = next(iter(cfg.profiles.values()))
        text = _format_profile_fields(sole.to_dict())
    else:
        lines = ["version = 2\n"]
        if cfg.default_profile is not None:
            lines.append(f"default_profile = {toml_quote(cfg.default_profile)}\n")
        for name in sorted(cfg.profiles):
            profile = cfg.profiles[name]
            table_key = name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else toml_quote(name)
            lines.append(f"\n[profiles.{table_key}]\n")
            lines.append(_format_profile_fields(profile.to_dict()))
        text = "".join(lines)
    atomic_write(target, text.encode(), 0o600)


def write_config(data: dict[str, Any] | AppConfig) -> None:
    if isinstance(data, AppConfig):
        write_app_config(data)
        return
    directory = config_dir()
    ensure_private_dir(directory)
    path = config_path()
    text = _format_profile_fields(data)
    atomic_write(path, text.encode(), 0o600)


# ---------------------------------------------------------------------------
# Token minting, isolated GH_CONFIG_DIR & per-(app_id, installation_id) cache
# ---------------------------------------------------------------------------


def ensure_isolated_gh_config() -> Path:
    ensure_private_dir(cache_dir())
    directory = gh_config_dir()
    ensure_private_dir(directory)
    hosts_file = directory / "hosts.yml"
    if hosts_file.exists() or hosts_file.is_symlink():
        try:
            hosts_file.unlink()
        except OSError as exc:
            raise AgentRunError(f"cannot remove unexpected hosts.yml in {directory}: {exc}") from exc
    cfg_file = directory / "config.yml"
    if not cfg_file.exists():
        atomic_write(cfg_file, b"git_protocol: https\nprompt: disabled\n", 0o600)
    elif stat.S_IMODE(cfg_file.stat().st_mode) & 0o077:
        cfg_file.chmod(0o600)
    return directory


def token_cli(real_gh: str, args: list[str], *, capture: bool = True) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_HOST"):
        env.pop(key, None)
    env["GH_CONFIG_DIR"] = str(ensure_isolated_gh_config())
    env["GH_PROMPT_DISABLED"] = "1"
    try:
        return subprocess.run(
            [real_gh, "token", *args],
            env=env,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        raise AgentRunError(f"cannot run GitHub CLI extension `gh token`: {exc}") from exc


def extension_version(real_gh: str) -> str:
    result = token_cli(real_gh, ["--version"])
    if result.returncode != 0:
        raise AgentRunError(
            "GitHub CLI extension `gh token` is unavailable; install it with `gh extension install Link-/gh-token`."
        )
    return (result.stdout or "").strip().splitlines()[0] if result.stdout else "unknown version"


def parse_expiry(value: str) -> float:
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except (ValueError, TypeError) as exc:
        raise AgentRunError("gh-token returned an invalid token expiration time") from exc


def _as_cfg_dict(cfg: Profile | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(cfg, Profile):
        return cfg.to_dict()
    return dict(cfg)


def generate_token(cfg: Profile | Mapping[str, Any], real_gh: str) -> dict[str, Any]:
    cfg_dict = _as_cfg_dict(cfg)
    result = token_cli(
        real_gh,
        [
            "generate",
            "--key",
            str(cfg_dict["private_key_path"]),
            "--app-id",
            str(cfg_dict["github_app_id"]),
            "--installation-id",
            str(cfg_dict["installation_id"]),
        ],
    )
    if result.returncode != 0:
        raise AgentRunError(
            "GitHub App token generation failed; check the App ID, installation ID, PEM key, and gh-token extension version."
        )
    try:
        value = json.loads(result.stdout or "")
        token = value["token"]
        expires = parse_expiry(value["expires_at"])
        permissions = value.get("permissions", {})
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise AgentRunError("gh-token returned an unexpected response; no credential was used") from exc
    if not isinstance(token, str) or not token or not isinstance(permissions, dict):
        raise AgentRunError("gh-token returned an invalid response; no credential was used")
    return {"token": token, "expires_at": expires, "permissions": permissions}


def read_cache(path: Path) -> dict[str, Any] | None:
    try:
        info = path.stat()
        if stat.S_IMODE(info.st_mode) & 0o077:
            path.chmod(0o600)
        data = json.loads(path.read_text())
        if isinstance(data, dict) and isinstance(data.get("token"), str) and isinstance(data.get("expires_at"), (int, float)):
            return data
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    return None


def token_cache_paths(cfg: Profile | Mapping[str, Any]) -> tuple[Path, Path]:
    cfg_dict = _as_cfg_dict(cfg)
    try:
        app_id = int(cfg_dict["github_app_id"])
        inst_id = int(cfg_dict["installation_id"])
        if app_id <= 0 or inst_id <= 0:
            raise ValueError()
    except (KeyError, TypeError, ValueError) as exc:
        raise AgentRunError("token cache requires positive integer github_app_id and installation_id") from exc
    directory = token_cache_dir()
    stem = f"app-{app_id}-inst-{inst_id}"
    return directory / f"{stem}.json", directory / f"{stem}.lock"


def get_token(
    cfg: Profile | Mapping[str, Any],
    *,
    force_refresh: bool = False,
    real_gh: str | None = None,
) -> dict[str, Any]:
    if isinstance(cfg, Profile):
        validate_profile_key(cfg)
    cfg_dict = _as_cfg_dict(cfg)
    real_gh = real_gh or external_path("gh")
    if not real_gh:
        raise AgentRunError("GitHub CLI (`gh`) is required")
    extension_version(real_gh)
    cache_path, lock_path = token_cache_paths(cfg_dict)
    ensure_private_dir(cache_dir())
    ensure_private_dir(cache_path.parent)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        cached = read_cache(cache_path)
        now = time.time()
        if not force_refresh and cached and float(cached["expires_at"]) > now + REFRESH_MARGIN:
            return cached
        fresh = generate_token(cfg_dict, real_gh)
        if fresh["expires_at"] <= now + 60:
            raise AgentRunError("gh-token returned a token that is already expired or too close to expiration")
        atomic_write(cache_path, json.dumps(fresh, separators=(",", ":")).encode(), 0o600)
        return fresh
    finally:
        os.close(fd)


def real_gh_api(
    real_gh: str,
    token: str,
    endpoint: str,
    *,
    extra_args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in ("GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_HOST"):
        env.pop(key, None)
    env["GH_TOKEN"] = token
    env["GH_CONFIG_DIR"] = str(ensure_isolated_gh_config())
    env["GH_PROMPT_DISABLED"] = "1"
    return subprocess.run(
        [real_gh, "api", endpoint, *(extra_args or [])],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


# ---------------------------------------------------------------------------
# Git context & persistent state store ($XDG_STATE_HOME/agent-run/state.json)
# ---------------------------------------------------------------------------


def parse_github_remote_url(raw: str) -> tuple[str, str] | None:
    if not raw:
        return None
    cleaned = re.sub(r"^[^/@:]+:[^@]+@", "", raw.strip())
    patterns = (
        r"^(?:https?|ssh)://(?:[^@/]+@)?github\.com/([^/]+)/([^/#?]+?)(?:\.git)?/?$",
        r"^git@github\.com:([^/]+)/([^/#?]+?)(?:\.git)?/?$",
    )
    for pattern in patterns:
        match = re.match(pattern, cleaned, re.IGNORECASE)
        if match:
            return match.group(1), match.group(2)
    return None


def current_repository(cwd: str | None = None) -> tuple[str, str] | None:
    try:
        raw = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=cwd,
            text=True,
            capture_output=True,
            check=False,
        ).stdout.strip()
    except OSError:
        return None
    return parse_github_remote_url(raw)


def _rebase_head_branch(git_dir_path: Path) -> str | None:
    for subdir in ("rebase-merge", "rebase-apply"):
        head_name = git_dir_path / subdir / "head-name"
        try:
            text = head_name.read_text().strip()
        except OSError:
            continue
        if text.startswith("refs/heads/"):
            return text[len("refs/heads/") :]
    return None


def detect_git_context(cwd: str | None = None) -> GitContext | None:
    git = external_path("git")
    if not git:
        return None
    try:
        rev = subprocess.run(
            [git, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel"],
            cwd=cwd,
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if rev.returncode != 0:
        return None
    lines = rev.stdout.splitlines()
    if len(lines) < 2:
        return None
    git_dir_real = os.path.realpath(lines[0])
    common_dir_real = os.path.realpath(lines[1])
    worktree_real = os.path.realpath(lines[2]) if len(lines) >= 3 and lines[2] else os.path.realpath(cwd or os.getcwd())

    branch_proc = subprocess.run(
        [git, "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )
    if branch_proc.returncode == 0 and branch_proc.stdout.strip():
        branch: str | None = branch_proc.stdout.strip()
    else:
        branch = _rebase_head_branch(Path(git_dir_real))

    repo = current_repository(cwd=cwd)
    github_repo = f"{repo[0]}/{repo[1]}".lower() if repo else None
    return GitContext(
        repo_common_dir=common_dir_real,
        git_dir=git_dir_real,
        worktree_path=worktree_real,
        branch=branch,
        github_repo=github_repo,
    )


def empty_state() -> dict[str, Any]:
    return {"version": 1, "worktrees": {}, "branches": {}, "pull_requests": {}}


def _validate_state_payload(payload: Any, path: Path) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise AgentRunError(
            f"corrupt state file {path}: expected JSON object with version=1. Fix or remove it before continuing."
        )
    for section in ("worktrees", "branches", "pull_requests"):
        if not isinstance(payload.get(section), dict):
            raise AgentRunError(
                f"corrupt state file {path}: section '{section}' must be an object. Fix or remove it before continuing."
            )
    return payload


def load_state_readonly() -> dict[str, Any]:
    path = state_path()
    if not path.exists():
        return empty_state()
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise AgentRunError(f"corrupt state file {path}: {exc}. Fix or remove it before continuing.") from exc
    return _validate_state_payload(payload, path)


def update_state(mutator: Callable[[dict[str, Any]], T]) -> T:
    directory = state_dir()
    ensure_private_dir(directory)
    lock_file = state_lock_path()
    path = state_path()
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        if path.exists():
            try:
                state = _validate_state_payload(json.loads(path.read_text()), path)
            except (OSError, json.JSONDecodeError) as exc:
                raise AgentRunError(f"corrupt state file {path}: {exc}. Fix or remove it before continuing.") from exc
        else:
            state = empty_state()
        result = mutator(state)
        atomic_write(path, (json.dumps(state, indent=2, sort_keys=True) + "\n").encode(), 0o600)
        return result
    finally:
        os.close(fd)


def branch_state_key(repo_common_dir: str, branch: str) -> str:
    return f"{repo_common_dir}::{branch}"


def pr_state_key(github_repo: str, pr_number: int) -> str:
    return f"{github_repo.lower()}#{int(pr_number)}"


def lookup_author_binding(
    state: Mapping[str, Any],
    ctx: GitContext | None,
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    if ctx is None:
        return None, None, None
    if ctx.branch:
        b_entry = state.get("branches", {}).get(branch_state_key(ctx.repo_common_dir, ctx.branch))
        if isinstance(b_entry, dict) and isinstance(b_entry.get("author_profile"), str):
            return b_entry["author_profile"], f"branch:{ctx.branch}", b_entry
    w_entry = state.get("worktrees", {}).get(ctx.git_dir)
    if isinstance(w_entry, dict) and isinstance(w_entry.get("author_profile"), str):
        w_branch = w_entry.get("branch")
        if ctx.branch is None or w_branch == ctx.branch or w_branch is None:
            return w_entry["author_profile"], "worktree", w_entry
    return None, None, None


def lookup_bound_pr(state: Mapping[str, Any], ctx: GitContext | None) -> int | None:
    if ctx is None:
        return None
    if ctx.branch:
        b_entry = state.get("branches", {}).get(branch_state_key(ctx.repo_common_dir, ctx.branch))
        if isinstance(b_entry, dict) and isinstance(b_entry.get("pr_number"), int):
            return b_entry["pr_number"]
    w_entry = state.get("worktrees", {}).get(ctx.git_dir)
    if isinstance(w_entry, dict) and isinstance(w_entry.get("pr_number"), int):
        w_branch = w_entry.get("branch")
        if ctx.branch is None or w_branch == ctx.branch or w_branch is None:
            return w_entry["pr_number"]
    return None


def bind_author(
    ctx: GitContext,
    profile: Profile,
    *,
    pr_number: int | None = None,
    branch_override: str | None = None,
    auto_bind: bool = False,
) -> None:
    target_branch = branch_override if branch_override is not None else ctx.branch
    now = utc_now_iso()

    def mutate(state: dict[str, Any]) -> None:
        if branch_override is None or branch_override == ctx.branch:
            existing_wt = state["worktrees"].get(ctx.git_dir) or {}
            wt_pr = pr_number if pr_number is not None else (
                existing_wt.get("pr_number") if existing_wt.get("branch") == target_branch else None
            )
            state["worktrees"][ctx.git_dir] = {
                "repo_common_dir": ctx.repo_common_dir,
                "github_repo": ctx.github_repo,
                "worktree_path": ctx.worktree_path,
                "branch": target_branch,
                "author_profile": profile.name,
                "author_app_id": profile.github_app_id,
                "author_bot_user_id": profile.bot_user_id,
                "author_app_slug": profile.app_slug,
                "pr_number": wt_pr,
                "updated_at": now,
            }

        should_bind_branch = bool(target_branch) and (not auto_bind or target_branch not in DEFAULT_BRANCH_NAMES)
        if should_bind_branch and target_branch is not None:
            bkey = branch_state_key(ctx.repo_common_dir, target_branch)
            existing_br = state["branches"].get(bkey) or {}
            br_pr = pr_number if pr_number is not None else existing_br.get("pr_number")
            state["branches"][bkey] = {
                "repo_common_dir": ctx.repo_common_dir,
                "github_repo": ctx.github_repo,
                "branch": target_branch,
                "author_profile": profile.name,
                "author_app_id": profile.github_app_id,
                "author_bot_user_id": profile.bot_user_id,
                "author_app_slug": profile.app_slug,
                "pr_number": br_pr,
                "updated_at": now,
            }

        if pr_number is not None and ctx.github_repo:
            pkey = pr_state_key(ctx.github_repo, pr_number)
            existing_pr = dict(state["pull_requests"].get(pkey) or {})
            existing_pr.update(
                {
                    "github_repo": ctx.github_repo,
                    "pr_number": int(pr_number),
                    "repo_common_dir": ctx.repo_common_dir,
                    "branch": target_branch,
                    "author_profile": profile.name,
                    "author_app_id": profile.github_app_id,
                    "author_bot_user_id": profile.bot_user_id,
                    "author_login": profile.bot_login,
                    "updated_at": now,
                }
            )
            state["pull_requests"][pkey] = existing_pr

    update_state(mutate)


def bind_reviewer(
    github_repo: str,
    pr_number: int,
    reviewer: Profile,
    *,
    actual_author_id: int | None = None,
    actual_author_login: str | None = None,
) -> None:
    now = utc_now_iso()
    norm_repo = github_repo.lower()
    pkey = pr_state_key(norm_repo, pr_number)

    def mutate(state: dict[str, Any]) -> None:
        entry = dict(state["pull_requests"].get(pkey) or {})
        entry["github_repo"] = norm_repo
        entry["pr_number"] = int(pr_number)
        if actual_author_id is not None:
            entry["author_bot_user_id"] = actual_author_id
        if actual_author_login is not None:
            entry["author_login"] = actual_author_login
        entry["reviewer_profile"] = reviewer.name
        entry["reviewer_app_id"] = reviewer.github_app_id
        entry["reviewer_bot_user_id"] = reviewer.bot_user_id
        entry["reviewer_app_slug"] = reviewer.app_slug
        entry["updated_at"] = now
        state["pull_requests"][pkey] = entry

    update_state(mutate)


# ---------------------------------------------------------------------------
# Git config isolation & session environment
# ---------------------------------------------------------------------------


def _is_filtered_git_key(key: str) -> bool:
    norm = key.lower()
    if norm.startswith("credential."):
        return True
    if norm.startswith("url.") and norm.endswith((".insteadof", ".pushinsteadof")):
        return True
    if norm == "http.extraheader" or (norm.startswith("http.") and norm.endswith(".extraheader")):
        return True
    if norm in FILTERED_GIT_KEYS:
        return True
    return False


def filtered_inherited_git_config(source: Mapping[str, str]) -> list[tuple[str, str]]:
    try:
        count = max(0, min(int(source.get("GIT_CONFIG_COUNT", "0")), 10000))
    except ValueError:
        count = 0
    retained: list[tuple[str, str]] = []
    for index in range(count):
        key = source.get(f"GIT_CONFIG_KEY_{index}")
        value = source.get(f"GIT_CONFIG_VALUE_{index}")
        if key is None or value is None:
            continue
        if _is_filtered_git_key(key):
            continue
        retained.append((key, value))
    return retained


def config_snapshot(scope: str, source: Mapping[str, str]) -> Path:
    """Make a private, filtered snapshot of system/global Git settings."""
    git = external_path("git", source.get("PATH"))
    if not git:
        raise AgentRunError("Git is required for session configuration")
    query_env = dict(source)
    query_env.pop("GIT_CONFIG_PARAMETERS", None)
    try:
        count = int(query_env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    for index in range(max(0, min(count, 10000))):
        query_env.pop(f"GIT_CONFIG_KEY_{index}", None)
        query_env.pop(f"GIT_CONFIG_VALUE_{index}", None)
    query_env.pop("GIT_CONFIG_COUNT", None)
    query_env.pop("GIT_CONFIG_NOSYSTEM", None)
    result = subprocess.run([git, "config", scope, "--null", "--list"], env=query_env, capture_output=True, check=False)
    if result.returncode != 0:
        if b"No such file or directory" not in result.stderr:
            raise AgentRunError(f"cannot read {scope[2:]} Git configuration for the agent session")
        raw_entries: list[bytes] = []
    else:
        raw_entries = [entry for entry in result.stdout.split(b"\0") if entry]
    entries: list[tuple[str, str]] = []
    for entry in raw_entries:
        key, separator, value = entry.partition(b"\n")
        if not separator:
            continue
        try:
            name = key.decode()
            content = value.decode()
        except UnicodeDecodeError:
            continue
        norm = name.lower()
        if _is_filtered_git_key(norm):
            continue
        if norm.startswith("include.") or norm.startswith("includeif."):
            continue
        entries.append((name, content))
    encoded = b"v2\0" + scope.encode() + b"\0" + b"\0".join(
        key.encode() + b"\n" + value.encode() for key, value in entries
    )
    digest = hashlib.sha256(encoded).hexdigest()
    ensure_private_dir(cache_dir())
    directory = cache_dir() / "git-config"
    ensure_private_dir(directory)
    path = directory / f"{scope[2:]}-{digest}.config"
    if not path.exists():
        fd, temp_name = tempfile.mkstemp(prefix=".gitconfig.", dir=directory)
        os.close(fd)
        temp_path = Path(temp_name)
        try:
            for key, value in entries:
                write = subprocess.run(
                    [git, "config", "--file", str(temp_path), "--add", key, value],
                    capture_output=True,
                    check=False,
                )
                if write.returncode != 0:
                    raise AgentRunError("cannot build filtered Git config for the agent session")
            temp_path.chmod(0o600)
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)
    else:
        path.chmod(0o600)
    return path


def validate_local_github_rewrites(source: Mapping[str, str]) -> None:
    git = external_path("git", source.get("PATH"))
    if not git:
        return
    query_env = dict(source)
    query_env.pop("GIT_CONFIG_PARAMETERS", None)
    try:
        count = int(query_env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    for index in range(max(0, min(count, 10000))):
        query_env.pop(f"GIT_CONFIG_KEY_{index}", None)
        query_env.pop(f"GIT_CONFIG_VALUE_{index}", None)
    query_env.pop("GIT_CONFIG_COUNT", None)
    result = subprocess.run(
        [git, "config", "--local", "--null", "--get-regexp", r"^url\..*\.(insteadof|pushinsteadof)$"],
        env=query_env,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return
    for entry in result.stdout.split(b"\0"):
        if not entry:
            continue
        key, separator, value = entry.partition(b"\n")
        if not separator:
            continue
        try:
            name = key.decode().lower()
            prefix = value.decode()
        except UnicodeDecodeError:
            continue
        if not prefix.startswith(("git@github.com:", "ssh://git@github.com/")):
            continue
        base = name[len("url.") :].rsplit(".", 1)[0]
        if not re.match(r"^(?:https?://github\.com/|ssh://git@github\.com/|git@github\.com:)", base, re.IGNORECASE):
            raise AgentRunError(
                "repository-local GitHub URL rewrite conflicts with the agent session; adjust that url.*.insteadOf rule before launching"
            )


def reject_embedded_github_credentials(source: Mapping[str, str]) -> None:
    git = external_path("git", source.get("PATH"))
    if not git:
        return
    result = subprocess.run(
        [git, "config", "--local", "--null", "--get-regexp", r"^remote\..*\.(url|pushurl)$"],
        env=dict(source),
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return
    for entry in result.stdout.split(b"\0"):
        if not entry:
            continue
        _, separator, raw_url = entry.partition(b"\n")
        if not separator:
            continue
        try:
            value = raw_url.decode()
        except UnicodeDecodeError:
            continue
        if re.match(r"^https?://[^/@]+@github\.com/", value, re.IGNORECASE):
            raise AgentRunError("a GitHub remote contains embedded URL credentials; remove them before launching the agent")


def _coerce_profile(cfg: Profile | Mapping[str, Any]) -> Profile:
    if isinstance(cfg, Profile):
        return cfg
    slug = str(cfg["app_slug"])
    return Profile(
        name=str(cfg.get("name", slug)),
        github_app_id=int(cfg["github_app_id"]),
        app_slug=slug,
        installation_id=int(cfg["installation_id"]),
        bot_user_id=int(cfg["bot_user_id"]),
        private_key_path=str(cfg["private_key_path"]),
    )


def session_env(
    cfg: Profile | Mapping[str, Any],
    *,
    source: Mapping[str, str] | None = None,
    real_gh: str | None = None,
    harness: str | None = None,
    model: str | None = None,
    mode: str = "author",
    review_repo: str | None = None,
    review_pr: int | None = None,
) -> dict[str, str]:
    profile = _coerce_profile(cfg)
    original = dict(os.environ if source is None else source)
    env = original.copy()
    for key in list(env):
        if key.startswith("GIT_CONFIG_KEY_") or key.startswith("GIT_CONFIG_VALUE_"):
            env.pop(key, None)
    for key in (
        "GIT_CONFIG_PARAMETERS",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GH_HOST",
        "AGENT_RUN_REVIEW_REPO",
        "AGENT_RUN_REVIEW_PR",
    ):
        env.pop(key, None)

    retained = filtered_inherited_git_config(original)
    git = external_path("git", original.get("PATH"))
    if git:
        env["GIT_CONFIG_GLOBAL"] = str(config_snapshot("--global", original))
        env["GIT_CONFIG_SYSTEM"] = str(config_snapshot("--system", original))

    author_name = format_author_name(profile, harness, model)
    bot_email = profile.bot_email
    committer_name = profile.bot_login

    credential = str(shim_dir() / "agent-git-credential")
    helper = "!" + shlex.quote(credential)
    config = retained + [
        ("credential.helper", ""),
        ("credential.https://github.com.helper", ""),
        ("credential.https://github.com.helper", helper),
        ("http.extraheader", ""),
        ("http.https://github.com/.extraheader", ""),
        ("url.https://github.com/.insteadOf", "git@github.com:"),
        ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
        ("user.name", author_name),
        ("user.email", bot_email),
        ("author.name", author_name),
        ("author.email", bot_email),
        ("committer.name", committer_name),
        ("committer.email", bot_email),
        ("commit.gpgsign", "false"),
        ("tag.gpgsign", "false"),
    ]
    env["GIT_CONFIG_COUNT"] = str(len(config))
    for index, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value

    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GH_CONFIG_DIR"] = str(ensure_isolated_gh_config())
    env["GH_PROMPT_DISABLED"] = "1"

    chosen_gh = real_gh or external_path("gh", original.get("PATH"))
    if chosen_gh:
        env["AGENT_RUN_REAL_GH"] = os.path.realpath(chosen_gh)
    env["AGENT_RUN_SESSION"] = "1"
    env["AGENT_RUN_MODE"] = mode
    env["AGENT_RUN_PROFILE"] = profile.name
    if mode == "review":
        if review_repo:
            env["AGENT_RUN_REVIEW_REPO"] = review_repo.lower()
        if review_pr is not None:
            env["AGENT_RUN_REVIEW_PR"] = str(int(review_pr))

    if harness:
        env["AGENT_RUN_HARNESS"] = harness
    else:
        env.pop("AGENT_RUN_HARNESS", None)
    if model:
        env["AGENT_RUN_MODEL"] = model
    else:
        env.pop("AGENT_RUN_MODEL", None)

    shim_path = str(shim_dir())
    path_parts = [
        p for p in env.get("PATH", os.defpath).split(os.pathsep) if os.path.realpath(p or ".") != os.path.realpath(shim_path)
    ]
    env["PATH"] = os.pathsep.join([shim_path, *path_parts])
    return env


# ---------------------------------------------------------------------------
# PR / repo URL parsing, GitHub verification & `gh` command classification
# ---------------------------------------------------------------------------


def parse_github_repo_spec(spec: str) -> str:
    raw = spec.strip()
    if not raw:
        raise UsageError("repository specification must not be empty")
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme.lower() not in {"https", "http"} or (parsed.hostname or "").lower() != "github.com":
            raise UsageError(f"only github.com repositories are supported: {spec}")
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) != 2:
            raise UsageError(f"invalid GitHub repository URL: {spec}")
        owner, repo = parts[0], parts[1]
        if repo.endswith(".git"):
            repo = repo[:-4]
        return f"{owner}/{repo}".lower()
    parts = raw.split("/")
    if len(parts) == 3 and parts[0].lower() == "github.com":
        return f"{parts[1]}/{parts[2]}".lower()
    if len(parts) == 2 and all(parts) and "." not in parts[0]:
        return f"{parts[0]}/{parts[1]}".lower()
    raise UsageError(f"invalid or non-github.com repository specification: {spec}")


def parse_pr_spec(spec: str) -> tuple[str | None, int]:
    raw = spec.strip()
    if raw.isdigit() and int(raw) > 0:
        return None, int(raw)
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme.lower() not in {"https", "http"} or (parsed.hostname or "").lower() != "github.com":
            raise UsageError(f"only github.com PR URLs are supported: {spec}")
        match = re.fullmatch(
            r"/([^/]+)/([^/]+)/pull/(\d+)(?:/(?:files|commits(?:/[0-9a-fA-F]+)?|checks)?)?/?",
            parsed.path,
            re.IGNORECASE,
        )
        if not match:
            raise UsageError(f"invalid GitHub pull request URL: {spec}")
        pr_num = int(match.group(3))
        if pr_num <= 0:
            raise UsageError(f"invalid pull request number in URL: {spec}")
        return f"{match.group(1)}/{match.group(2)}".lower(), pr_num
    raise UsageError(f"expected positive PR number or github.com PR URL, got: {spec}")


def fetch_pr_metadata(real_gh: str, token: str, github_repo: str, pr_number: int) -> dict[str, Any]:
    result = real_gh_api(real_gh, token, f"repos/{github_repo}/pulls/{pr_number}")
    if result.returncode != 0:
        raise AgentRunError(
            f"cannot verify PR #{pr_number} on {github_repo} via GitHub API; refusing review (fail-closed)"
        )
    try:
        payload = json.loads(result.stdout or "")
    except json.JSONDecodeError as exc:
        raise AgentRunError(
            f"GitHub API returned malformed PR metadata for {github_repo}#{pr_number}; refusing review"
        ) from exc
    if not isinstance(payload, dict):
        raise AgentRunError(f"unexpected PR metadata payload for {github_repo}#{pr_number}; refusing review")
    user = payload.get("user")
    if not isinstance(user, dict):
        raise AgentRunError(f"PR #{pr_number} on {github_repo} did not include author metadata; refusing review")
    author_id = user.get("id")
    author_login = user.get("login")
    author_type = user.get("type")
    if not isinstance(author_id, int) or isinstance(author_id, bool) or author_id <= 0:
        raise AgentRunError(f"PR #{pr_number} on {github_repo} has invalid author ID; refusing review")
    if not isinstance(author_login, str) or not author_login.strip():
        raise AgentRunError(f"PR #{pr_number} on {github_repo} has invalid author login; refusing review")
    return {
        "number": int(pr_number),
        "author_id": author_id,
        "author_login": author_login.strip(),
        "author_type": str(author_type) if isinstance(author_type, str) else None,
        "state": payload.get("state"),
        "html_url": payload.get("html_url"),
    }


def lookup_open_pr_for_branch(real_gh: str, token: str, github_repo: str, head_spec: str) -> int:
    encoded_head = urllib.parse.quote(head_spec, safe=":")
    result = real_gh_api(real_gh, token, f"repos/{github_repo}/pulls?head={encoded_head}&state=open&per_page=2")
    if result.returncode != 0:
        raise AgentRunError(
            f"could not resolve open PR for {head_spec} in {github_repo}; pass an explicit PR number"
        )
    try:
        items = json.loads(result.stdout or "")
    except json.JSONDecodeError as exc:
        raise AgentRunError(f"malformed PR list response for {github_repo}") from exc
    if not isinstance(items, list) or len(items) != 1:
        count = len(items) if isinstance(items, list) else 0
        raise AgentRunError(
            f"expected 1 open PR for {head_spec} in {github_repo}, found {count}; pass an explicit PR number"
        )
    number = items[0].get("number") if isinstance(items[0], dict) else None
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise AgentRunError(f"invalid PR number returned for {head_spec} in {github_repo}")
    return number


def fetch_review_decision(real_gh: str, token: str, github_repo: str, pr_number: int) -> str | None:
    owner, _, name = github_repo.partition("/")
    if not owner or not name:
        return None
    query = (
        "query($owner:String!,$name:String!,$number:Int!){"
        "repository(owner:$owner,name:$name){pullRequest(number:$number){reviewDecision}}}"
    )
    result = real_gh_api(
        real_gh,
        token,
        "graphql",
        extra_args=["-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={pr_number}"],
    )
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout or "")
        decision = payload["data"]["repository"]["pullRequest"]["reviewDecision"]
        return str(decision) if isinstance(decision, str) and decision else None
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


def verify_review_identity(
    reviewer: Profile,
    github_repo: str,
    pr_number: int,
    *,
    real_gh: str,
    record_binding: bool = True,
) -> dict[str, Any]:
    validate_profile_key(reviewer)
    token_data = get_token(reviewer, real_gh=real_gh)
    permissions = token_data.get("permissions")
    if isinstance(permissions, dict) and permissions and permissions.get("pull_requests") != "write":
        raise AgentRunError(
            f"reviewer profile '{reviewer.name}' ({reviewer.bot_login}) lacks 'pull_requests: write' permission "
            f"(granted: {permissions.get('pull_requests', 'none')})"
        )
    pr_meta = fetch_pr_metadata(real_gh, token_data["token"], github_repo, pr_number)
    if profile_matches_github_user(reviewer, pr_meta["author_id"], pr_meta["author_login"], pr_meta["author_type"]):
        raise AgentRunError(
            f"self-review rejected: profile '{reviewer.name}' ({reviewer.bot_login}, user_id={reviewer.bot_user_id}) "
            f"matches actual GitHub PR #{pr_number} author ({pr_meta['author_login']}, user_id={pr_meta['author_id']}). "
            "Configure and select a distinct GitHub App profile."
        )
    if record_binding:
        bind_reviewer(
            github_repo,
            pr_number,
            reviewer,
            actual_author_id=pr_meta["author_id"],
            actual_author_login=pr_meta["author_login"],
        )
    return {"token_data": token_data, "pr": pr_meta}


def _consume_flag_value(
    argv: list[str],
    idx: int,
    flag: str,
    short: str | None = None,
    *,
    strict: bool = False,
) -> tuple[str | None, int]:
    token = argv[idx]
    if token == flag or (short and token == short):
        if idx + 1 < len(argv):
            return argv[idx + 1], idx + 2
        if strict:
            raise UsageError(f"{token} requires a value")
        return "", idx + 1
    if token.startswith(flag + "="):
        return token[len(flag) + 1 :], idx + 1
    if short and not token.startswith("--") and token.startswith(short) and len(token) > len(short):
        rest = token[len(short) :]
        if rest.startswith("="):
            rest = rest[1:]
        return rest, idx + 1
    return None, idx


def _extract_graphql_text_from_fields(fields: list[str], input_files: list[str]) -> tuple[list[str], bool]:
    texts: list[str] = []
    uses_stdin = False
    for raw in fields:
        texts.append(raw)
        _, sep, val = raw.partition("=")
        candidate = val if sep else raw
        if candidate == "@-":
            uses_stdin = True
        elif candidate.startswith("@") and len(candidate) > 1:
            file_path = Path(candidate[1:]).expanduser()
            try:
                texts.append(file_path.read_text(errors="ignore"))
            except OSError:
                pass
    for inp in input_files:
        if inp == "-":
            uses_stdin = True
        elif inp:
            try:
                texts.append(Path(inp).expanduser().read_text(errors="ignore"))
            except OSError:
                pass
    return texts, uses_stdin


def _contains_graphql_review_mutation(text: str) -> bool:
    lowered = text.lower()
    return any(mut in lowered for mut in GRAPHQL_REVIEW_MUTATIONS)


def classify_gh_command(argv: list[str], *, cwd: str | None = None) -> dict[str, Any]:
    if not argv or argv[0] in {"help", "-h", "--help"}:
        return {"kind": "passthrough"}

    if len(argv) >= 2 and argv[0] == "pr" and argv[1] == "review":
        repo_flag: str | None = None
        target: str | None = None
        idx = 2
        while idx < len(argv):
            tok = argv[idx]
            if tok == "--":
                if idx + 1 < len(argv) and target is None:
                    target = argv[idx + 1]
                break
            val, next_idx = _consume_flag_value(argv, idx, "--repo", "-R")
            if val is not None:
                repo_flag = val
                idx = next_idx
                continue
            skipped = False
            for long_f, short_f in (("--body", "-b"), ("--body-file", "-F"), ("--attach", None)):
                v, nidx = _consume_flag_value(argv, idx, long_f, short_f)
                if v is not None:
                    idx = nidx
                    skipped = True
                    break
            if skipped:
                continue
            if tok in {"-h", "--help"}:
                return {"kind": "passthrough"}
            if tok.startswith("-"):
                idx += 1
                continue
            if target is None:
                target = tok
            idx += 1
        return {"kind": "pr_review", "repo": repo_flag, "target": target}

    if len(argv) >= 2 and argv[0] == "pr" and argv[1] == "create":
        repo_flag = None
        head_flag: str | None = None
        idx = 2
        while idx < len(argv):
            tok = argv[idx]
            if tok == "--":
                break
            val, next_idx = _consume_flag_value(argv, idx, "--repo", "-R")
            if val is not None:
                repo_flag = val
                idx = next_idx
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--head", "-H")
            if val is not None:
                head_flag = val
                idx = next_idx
                continue
            skipped = False
            for long_f, short_f in (
                ("--base", "-B"),
                ("--title", "-t"),
                ("--body", "-b"),
                ("--body-file", "-F"),
                ("--assignee", "-a"),
                ("--label", "-l"),
                ("--milestone", "-m"),
                ("--project", "-p"),
                ("--reviewer", "-r"),
                ("--template", "-T"),
                ("--recover", None),
            ):
                v, nidx = _consume_flag_value(argv, idx, long_f, short_f)
                if v is not None:
                    idx = nidx
                    skipped = True
                    break
            if skipped:
                continue
            if tok in {"-h", "--help", "-w", "--web", "--dry-run"}:
                return {"kind": "passthrough"}
            idx += 1
        return {"kind": "pr_create", "repo": repo_flag, "head": head_flag}

    if argv[0] == "api":
        explicit_method: str | None = None
        fields: list[str] = []
        input_files: list[str] = []
        hostname_flag: str | None = None
        endpoint: str | None = None
        idx = 1
        while idx < len(argv):
            tok = argv[idx]
            if tok == "--":
                if idx + 1 < len(argv) and endpoint is None:
                    endpoint = argv[idx + 1]
                break
            val, next_idx = _consume_flag_value(argv, idx, "--method", "-X")
            if val is not None:
                explicit_method = val.strip().upper()
                idx = next_idx
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--raw-field", "-f")
            if val is not None:
                fields.append(val)
                idx = next_idx
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--field", "-F")
            if val is not None:
                fields.append(val)
                idx = next_idx
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--input", None)
            if val is not None:
                input_files.append(val)
                idx = next_idx
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--hostname", None)
            if val is not None:
                hostname_flag = val.strip().lower()
                idx = next_idx
                continue
            skipped = False
            for long_f, short_f in (
                ("--header", "-H"),
                ("--jq", "-q"),
                ("--template", "-t"),
                ("--cache", None),
                ("--preview", "-p"),
            ):
                v, nidx = _consume_flag_value(argv, idx, long_f, short_f)
                if v is not None:
                    idx = nidx
                    skipped = True
                    break
            if skipped:
                continue
            if tok in {"-h", "--help"}:
                return {"kind": "passthrough"}
            if tok.startswith("-"):
                idx += 1
                continue
            if endpoint is None:
                endpoint = tok
            idx += 1

        if not endpoint:
            return {"kind": "passthrough"}

        non_github_host = bool(hostname_flag and hostname_flag != "github.com")
        norm = endpoint.strip()
        if "://" in norm:
            parsed = urllib.parse.urlparse(norm)
            host = (parsed.hostname or "").lower()
            if host != "api.github.com":
                non_github_host = True
            norm = parsed.path
            if parsed.query:
                norm = f"{norm}?{parsed.query}"
        norm = norm.lstrip("/")

        if re.match(r"^graphql(?:[/?#].*)?$", norm, re.IGNORECASE):
            return {
                "kind": "api_graphql",
                "fields": fields,
                "input_files": input_files,
                "non_github_host": non_github_host,
            }

        method = explicit_method if explicit_method is not None else ("POST" if (fields or input_files) else "GET")
        is_write = method in {"POST", "PUT", "PATCH", "DELETE"}
        if is_write:
            expanded = norm
            if "{owner}" in expanded or "{repo}" in expanded:
                repo_tuple = current_repository(cwd=cwd)
                if repo_tuple:
                    expanded = expanded.replace("{owner}", repo_tuple[0]).replace("{repo}", repo_tuple[1])
            match = re.match(
                r"^repos/([^/]+)/([^/]+)/pulls/(\d+)/reviews(?:/\d+/events)?(?:[/?#].*)?$",
                expanded,
                re.IGNORECASE,
            )
            if match:
                owner, repo_name, pr_str = match.group(1), match.group(2), match.group(3)
                unresolved = "{owner}" in owner or "{repo}" in repo_name
                return {
                    "kind": "api_pr_review_write",
                    "repo": None if unresolved else f"{owner}/{repo_name}".lower(),
                    "pr_number": int(pr_str),
                    "non_github_host": non_github_host,
                }
        return {"kind": "passthrough"}

    return {"kind": "passthrough"}


def is_gh_review_write_invocation(argv: list[str], *, cwd: str | None = None) -> bool:
    if not argv or Path(argv[0]).name != "gh":
        return False
    info = classify_gh_command(argv[1:], cwd=cwd)
    if info["kind"] in {"pr_review", "api_pr_review_write"}:
        return True
    if info["kind"] == "api_graphql":
        texts, uses_stdin = _extract_graphql_text_from_fields(info["fields"], info["input_files"])
        return uses_stdin or any(_contains_graphql_review_mutation(t) for t in texts)
    return False


# ---------------------------------------------------------------------------
# Shims: `gh` and `agent-git-credential`
# ---------------------------------------------------------------------------


def _resolve_pr_review_target(
    info: Mapping[str, Any],
    *,
    real_gh: str,
    token: str,
) -> tuple[str, int]:
    repo_flag = info.get("repo")
    target = info.get("target")
    explicit_repo = parse_github_repo_spec(repo_flag) if repo_flag else None

    if target is not None:
        if "://" in target or target.isdigit():
            url_repo, pr_num = parse_pr_spec(target)
            if explicit_repo and url_repo and explicit_repo != url_repo:
                raise AgentRunError(f"conflicting repository: -R {explicit_repo} vs PR URL {url_repo}")
            repo = url_repo or explicit_repo
            if not repo:
                cur = current_repository()
                if not cur:
                    raise AgentRunError("cannot determine GitHub repository for PR review; pass -R owner/repo or a PR URL")
                repo = f"{cur[0]}/{cur[1]}".lower()
            return repo, pr_num
        # Target is a branch name
        repo = explicit_repo
        if not repo:
            cur = current_repository()
            if not cur:
                raise AgentRunError("cannot determine GitHub repository for branch PR review; pass -R owner/repo")
            repo = f"{cur[0]}/{cur[1]}".lower()
        owner = repo.split("/", 1)[0]
        head_spec = target if ":" in target else f"{owner}:{target}"
        pr_num = lookup_open_pr_for_branch(real_gh, token, repo, head_spec)
        return repo, pr_num

    # No positional PR argument: resolve from current branch
    ctx = detect_git_context()
    repo = explicit_repo or (ctx.github_repo if ctx else None)
    if not repo:
        raise AgentRunError("cannot determine GitHub repository for PR review; pass an explicit PR number or URL")
    if not ctx or not ctx.branch:
        raise AgentRunError("cannot infer PR from detached HEAD; pass an explicit PR number or URL")
    owner = repo.split("/", 1)[0]
    pr_num = lookup_open_pr_for_branch(real_gh, token, repo, f"{owner}:{ctx.branch}")
    return repo, pr_num


def gh_main(argv: list[str]) -> int:
    if os.environ.get("AGENT_RUN_SESSION") != "1":
        print("agent-run gh shim was invoked outside an agent session", file=sys.stderr)
        return 2
    real_gh = os.environ.get("AGENT_RUN_REAL_GH")
    if not real_gh or not Path(real_gh).is_file():
        print("agent-run cannot locate the real GitHub CLI", file=sys.stderr)
        return 127

    profile_name = os.environ.get("AGENT_RUN_PROFILE")
    try:
        app_cfg = load_config(config_path(), check_keys=False)
        if profile_name:
            if profile_name not in app_cfg.profiles:
                raise AgentRunError(f"unknown session profile '{profile_name}' in AGENT_RUN_PROFILE")
            profile = app_cfg.profiles[profile_name]
        elif app_cfg.format_version == 1 and len(app_cfg.profiles) == 1:
            profile = next(iter(app_cfg.profiles.values()))
        else:
            raise AgentRunError("AGENT_RUN_PROFILE is not set in active agent-run session")
        validate_profile_key(profile)
        token_data = get_token(profile, real_gh=real_gh)
        token = token_data["token"]
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return exc.exit_code

    env = os.environ.copy()
    for key in ("GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_HOST"):
        env.pop(key, None)
    env["GH_TOKEN"] = token
    env["GH_CONFIG_DIR"] = str(ensure_isolated_gh_config())
    env["GH_PROMPT_DISABLED"] = "1"

    info = classify_gh_command(argv)
    kind = info["kind"]

    if kind == "pr_review":
        try:
            target_repo, target_pr = _resolve_pr_review_target(info, real_gh=real_gh, token=token)
            if os.environ.get("AGENT_RUN_MODE") == "review":
                bound_repo = (os.environ.get("AGENT_RUN_REVIEW_REPO") or "").lower()
                bound_pr = os.environ.get("AGENT_RUN_REVIEW_PR") or ""
                if (bound_repo and bound_repo != target_repo) or (bound_pr and bound_pr != str(target_pr)):
                    raise AgentRunError(
                        f"review session is bound to {bound_repo}#{bound_pr}, refusing review on {target_repo}#{target_pr}"
                    )
            verify_review_identity(profile, target_repo, target_pr, real_gh=real_gh, record_binding=True)
        except AgentRunError as exc:
            print(f"agent-run: {exc}", file=sys.stderr)
            return exc.exit_code

    elif kind == "api_pr_review_write":
        try:
            if info.get("non_github_host"):
                raise AgentRunError("refusing PR review write to non-github.com API host")
            target_repo = info.get("repo")
            target_pr = info.get("pr_number")
            if not target_repo or not target_pr:
                raise AgentRunError("cannot resolve target repository/PR for `gh api` review write; refusing (fail-closed)")
            if os.environ.get("AGENT_RUN_MODE") == "review":
                bound_repo = (os.environ.get("AGENT_RUN_REVIEW_REPO") or "").lower()
                bound_pr = os.environ.get("AGENT_RUN_REVIEW_PR") or ""
                if (bound_repo and bound_repo != target_repo) or (bound_pr and bound_pr != str(target_pr)):
                    raise AgentRunError(
                        f"review session is bound to {bound_repo}#{bound_pr}, refusing review write on {target_repo}#{target_pr}"
                    )
            verify_review_identity(profile, target_repo, int(target_pr), real_gh=real_gh, record_binding=True)
        except AgentRunError as exc:
            print(f"agent-run: {exc}", file=sys.stderr)
            return exc.exit_code

    elif kind == "api_graphql":
        try:
            if info.get("non_github_host"):
                raise AgentRunError("refusing GraphQL API request to non-github.com host")
            texts, uses_stdin = _extract_graphql_text_from_fields(info["fields"], info["input_files"])
            if any(_contains_graphql_review_mutation(t) for t in texts):
                raise AgentRunError(
                    "PR review mutations via `gh api graphql` are blocked; use `agent-run review` or `gh pr review` "
                    "so distinct-reviewer enforcement can verify the PR author."
                )
            if uses_stdin:
                if sys.stdin.isatty():
                    raise AgentRunError(
                        "interactive stdin to `gh api graphql` cannot be verified; pass a file/argument or use `gh pr review`"
                    )
                buffered = sys.stdin.buffer.read()
                if _contains_graphql_review_mutation(buffered.decode("utf-8", errors="ignore")):
                    raise AgentRunError(
                        "PR review mutations via `gh api graphql` stdin are blocked; use `agent-run review` or `gh pr review`."
                    )
                result = subprocess.run([real_gh, *argv], env=env, input=buffered, check=False)
                return result.returncode
        except AgentRunError as exc:
            print(f"agent-run: {exc}", file=sys.stderr)
            return exc.exit_code

    elif kind == "pr_create":
        try:
            result = subprocess.run([real_gh, *argv], env=env, check=False)
        except OSError as exc:
            print(f"agent-run: cannot execute GitHub CLI: {exc}", file=sys.stderr)
            return 127
        if result.returncode == 0:
            _capture_pr_after_create(info, profile, real_gh=real_gh, token=token)
        return result.returncode

    try:
        os.execve(real_gh, [real_gh, *argv], env)
    except OSError as exc:
        print(f"agent-run: cannot execute GitHub CLI: {exc}", file=sys.stderr)
        return 127
    return 127


def _capture_pr_after_create(info: Mapping[str, Any], profile: Profile, *, real_gh: str, token: str) -> None:
    try:
        ctx = detect_git_context()
        repo_flag = info.get("repo")
        github_repo = parse_github_repo_spec(repo_flag) if repo_flag else (ctx.github_repo if ctx else None)
        if not github_repo:
            return
        head_flag = info.get("head")
        owner = github_repo.split("/", 1)[0]
        head_branch: str | None = None
        if head_flag:
            head_spec = head_flag if ":" in head_flag else f"{owner}:{head_flag}"
            head_branch = head_flag.split(":", 1)[1] if ":" in head_flag else head_flag
        elif ctx and ctx.branch:
            head_spec = f"{owner}:{ctx.branch}"
            head_branch = ctx.branch
        else:
            return
        pr_number = lookup_open_pr_for_branch(real_gh, token, github_repo, head_spec)
        if ctx:
            eff_ctx = dataclasses.replace(ctx, github_repo=github_repo)
            bind_author(
                eff_ctx,
                profile,
                pr_number=pr_number,
                branch_override=head_branch if head_flag else None,
            )
        else:
            pkey = pr_state_key(github_repo, pr_number)
            now = utc_now_iso()

            def mutate(state: dict[str, Any]) -> None:
                entry = dict(state["pull_requests"].get(pkey) or {})
                entry.update(
                    {
                        "github_repo": github_repo.lower(),
                        "pr_number": int(pr_number),
                        "repo_common_dir": None,
                        "branch": head_branch,
                        "author_profile": profile.name,
                        "author_app_id": profile.github_app_id,
                        "author_bot_user_id": profile.bot_user_id,
                        "author_login": profile.bot_login,
                        "updated_at": now,
                    }
                )
                state["pull_requests"][pkey] = entry

            update_state(mutate)
    except AgentRunError as exc:
        print(f"agent-run: warning: PR created, but could not auto-bind PR number: {exc}", file=sys.stderr)


def credential_main(argv: list[str]) -> int:
    operation = argv[0] if argv else "get"
    fields: dict[str, str] = {}
    for line in sys.stdin:
        line = line.rstrip("\r\n")
        if not line:
            break
        if "=" in line:
            key, value = line.split("=", 1)
            fields[key] = value
    if operation in {"store", "erase"} or operation != "get":
        return 0
    if fields.get("protocol") != "https" or fields.get("host", "").lower() != "github.com":
        return 1
    try:
        app_cfg = load_config(config_path(), check_keys=False)
        in_session = os.environ.get("AGENT_RUN_SESSION") == "1"
        env_profile = os.environ.get("AGENT_RUN_PROFILE")
        if in_session:
            if not env_profile or env_profile not in app_cfg.profiles:
                raise AgentRunError("AGENT_RUN_PROFILE is missing or unknown in active session")
            profile = app_cfg.profiles[env_profile]
        else:
            if app_cfg.default_profile and app_cfg.default_profile in app_cfg.profiles:
                profile = app_cfg.profiles[app_cfg.default_profile]
            elif len(app_cfg.profiles) == 1:
                profile = next(iter(app_cfg.profiles.values()))
            else:
                raise AgentRunError(
                    "multiple profiles configured and credential helper invoked outside an agent-run session"
                )
        validate_profile_key(profile)
        token = get_token(profile)["token"]
    except AgentRunError as exc:
        print(f"agent-run credential helper: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(f"username=x-access-token\npassword={token}\n\n")
    return 0


def create_shims() -> None:
    directory = shim_dir()
    ensure_private_dir(directory)
    executable = launcher_path().resolve()
    for name in ("gh", "agent-git-credential"):
        target = directory / name
        if target.is_symlink() and target.resolve() == executable:
            continue
        if target.exists() or target.is_symlink():
            raise AgentRunError(f"refusing to overwrite existing shim: {target}")
        target.symlink_to(executable)


# ---------------------------------------------------------------------------
# Profile resolution for Author & Review modes
# ---------------------------------------------------------------------------


def resolve_author_profile(
    app_cfg: AppConfig,
    *,
    cli_profile: str | None,
    source_env: Mapping[str, str],
    ctx: GitContext | None,
    state: Mapping[str, Any],
) -> tuple[Profile, str]:
    if cli_profile is not None:
        if cli_profile not in app_cfg.profiles:
            raise AgentRunError(
                f"unknown profile '{cli_profile}'. Available profiles: {', '.join(sorted(app_cfg.profiles))}"
            )
        return app_cfg.profiles[cli_profile], "cli"

    env_profile = source_env.get("AGENT_RUN_PROFILE")
    if env_profile:
        if env_profile not in app_cfg.profiles:
            raise AgentRunError(
                f"unknown profile '{env_profile}' in AGENT_RUN_PROFILE. Available profiles: {', '.join(sorted(app_cfg.profiles))}"
            )
        return app_cfg.profiles[env_profile], "env"

    bound_name, bound_src, _ = lookup_author_binding(state, ctx)
    if bound_name:
        if bound_name not in app_cfg.profiles:
            raise AgentRunError(
                f"bound profile '{bound_name}' ({bound_src}) no longer exists in {config_path()}. "
                "Reassign with `agent-run reassign <profile>`."
            )
        return app_cfg.profiles[bound_name], bound_src or "state"

    if app_cfg.default_profile and app_cfg.default_profile in app_cfg.profiles:
        return app_cfg.profiles[app_cfg.default_profile], "default"

    if len(app_cfg.profiles) == 1:
        sole = next(iter(app_cfg.profiles.values()))
        return sole, "sole"

    raise UsageError(
        f"multiple profiles configured ({', '.join(sorted(app_cfg.profiles))}) and no default or binding applies. "
        "Specify `--profile <name>` or run `agent-run assign <name>`."
    )


# ---------------------------------------------------------------------------
# Commands: run, review, setup, doctor, profiles, status, assign, unassign, cleanup
# ---------------------------------------------------------------------------


def run_command(
    argv: list[str],
    *,
    cli_profile: str | None = None,
    cli_harness: Any = _UNSET,
    cli_model: Any = _UNSET,
) -> int:
    if not argv:
        print(USAGE_TEXT, file=sys.stderr)
        return 2
    try:
        app_cfg = load_config(config_path(), check_keys=False, repair_permissions=True)
        harness, model = resolve_attribution(
            cli_harness=cli_harness,
            cli_model=cli_model,
            source_env=os.environ,
            review_mode=False,
        )
        ctx = detect_git_context()
        state = load_state_readonly()
        profile, _ = resolve_author_profile(
            app_cfg,
            cli_profile=cli_profile,
            source_env=os.environ,
            ctx=ctx,
            state=state,
        )
        validate_profile_key(profile)

        # Auto-bind worktree/branch on explicit --profile unless this is a direct gh review write.
        if cli_profile is not None and ctx is not None and not is_gh_review_write_invocation(argv):
            existing_name, existing_src, _ = lookup_author_binding(state, ctx)
            if existing_name is None:
                bind_author(ctx, profile, auto_bind=True)
            elif existing_name != profile.name:
                print(
                    f"agent-run: note: current {existing_src} is bound to profile '{existing_name}'; "
                    f"using '{profile.name}' for this command only (run `agent-run reassign {profile.name}` to change binding).",
                    file=sys.stderr,
                )

        create_shims()
        validate_local_github_rewrites(os.environ)
        reject_embedded_github_credentials(os.environ)
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return exc.exit_code

    real_gh = external_path("gh")
    env = session_env(
        profile,
        real_gh=real_gh,
        harness=harness,
        model=model,
        mode="author",
    )
    command = argv[0]
    path = shutil.which(command, path=env.get("PATH")) if os.sep not in command else command
    if not path:
        print(f"agent-run: command not found: {command}", file=sys.stderr)
        return 127
    try:
        os.execvpe(path, argv, env)
    except OSError as exc:
        print(f"agent-run: cannot execute {command}: {exc}", file=sys.stderr)
        return 126
    return 126


def cmd_review(
    argv: list[str],
    *,
    global_profile: str | None = None,
    global_harness: Any = _UNSET,
    global_model: Any = _UNSET,
) -> int:
    review_profile: str | None = None
    pr_arg: str | None = None
    repo_arg: str | None = None
    review_harness: Any = _UNSET
    review_model: Any = _UNSET
    check_only = False
    cmd_argv: list[str] = []

    idx = 0
    try:
        while idx < len(argv):
            tok = argv[idx]
            if tok == "--":
                cmd_argv = argv[idx + 1 :]
                break
            if tok in {"-h", "--help"}:
                print(REVIEW_USAGE_TEXT)
                return 0
            if tok == "--check":
                check_only = True
                idx += 1
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--profile", "-p", strict=True)
            if val is not None:
                if not val:
                    raise UsageError("--profile requires a value")
                review_profile = val
                idx = next_idx
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--pr", None, strict=True)
            if val is not None:
                if not val:
                    raise UsageError("--pr requires a value")
                pr_arg = val
                idx = next_idx
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--repo", "-R", strict=True)
            if val is not None:
                if not val:
                    raise UsageError("--repo requires a value")
                repo_arg = val
                idx = next_idx
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--harness", None, strict=True)
            if val is not None:
                review_harness = val
                idx = next_idx
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--model", None, strict=True)
            if val is not None:
                review_model = val
                idx = next_idx
                continue
            if tok.startswith("-"):
                raise UsageError(f"unknown review option: {tok}")
            cmd_argv = argv[idx:]
            break
    except UsageError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return exc.exit_code

    try:
        if check_only and cmd_argv:
            raise UsageError("`agent-run review` accepts either `--check` or `<command>`, not both")
        if not check_only and not cmd_argv:
            raise UsageError("`agent-run review` requires `--check` or `<command> [args...]`")

        if global_profile is not None and review_profile is not None and global_profile != review_profile:
            raise UsageError(f"conflicting --profile values: {global_profile!r} vs {review_profile!r}")
        chosen_profile_name = review_profile if review_profile is not None else global_profile

        if global_harness is not _UNSET and review_harness is not _UNSET and global_harness != review_harness:
            raise UsageError("conflicting --harness values before and after `review`")
        eff_harness = review_harness if review_harness is not _UNSET else global_harness

        if global_model is not _UNSET and review_model is not _UNSET and global_model != review_model:
            raise UsageError("conflicting --model values before and after `review`")
        eff_model = review_model if review_model is not _UNSET else global_model

        harness, model = resolve_attribution(
            cli_harness=eff_harness,
            cli_model=eff_model,
            source_env=os.environ,
            review_mode=True,
        )

        app_cfg = load_config(config_path(), check_keys=False, repair_permissions=not check_only)
        real_gh = external_path("gh")
        if not real_gh:
            raise AgentRunError("GitHub CLI (`gh`) is required for review verification")

        ctx = detect_git_context()
        state = load_state_readonly()

        # Resolve repo & PR target
        explicit_repo = parse_github_repo_spec(repo_arg) if repo_arg else None
        url_repo: str | None = None
        target_pr: int | None = None
        branch_target: str | None = None
        if pr_arg is not None:
            url_repo, target_pr = parse_pr_spec(pr_arg)
            if explicit_repo and url_repo and explicit_repo != url_repo:
                raise UsageError(f"conflicting --repo {explicit_repo} vs --pr URL {url_repo}")
        elif cmd_argv and Path(cmd_argv[0]).name == "gh":
            gh_info = classify_gh_command(cmd_argv[1:])
            if gh_info["kind"] == "pr_review":
                if gh_info.get("repo"):
                    gh_repo = parse_github_repo_spec(gh_info["repo"])
                    if explicit_repo and explicit_repo != gh_repo:
                        raise UsageError(f"conflicting --repo {explicit_repo} vs gh -R {gh_repo}")
                    explicit_repo = gh_repo
                raw_target = gh_info.get("target")
                if raw_target and ("://" in raw_target or raw_target.isdigit()):
                    url_repo, target_pr = parse_pr_spec(raw_target)
                    if explicit_repo and url_repo and explicit_repo != url_repo:
                        raise UsageError(f"conflicting --repo {explicit_repo} vs gh PR URL {url_repo}")
                elif raw_target:
                    branch_target = raw_target
            elif gh_info["kind"] == "api_pr_review_write":
                if gh_info.get("non_github_host"):
                    raise UsageError("non-github.com API host is not supported")
                if gh_info.get("repo"):
                    url_repo = gh_info["repo"]
                if gh_info.get("pr_number"):
                    target_pr = int(gh_info["pr_number"])

        github_repo = url_repo or explicit_repo or (ctx.github_repo if ctx else None)
        if not github_repo:
            raise UsageError("cannot determine target GitHub repository; pass `--repo owner/repo` or `--pr <url>`")

        # Determine reviewer profile (NEVER falls back to AGENT_RUN_PROFILE / author binding / default_profile)
        if chosen_profile_name is None:
            env_rev = os.environ.get("AGENT_RUN_REVIEW_PROFILE")
            if env_rev:
                chosen_profile_name = env_rev
            elif target_pr is not None:
                pr_entry = state.get("pull_requests", {}).get(pr_state_key(github_repo, target_pr))
                if isinstance(pr_entry, dict) and isinstance(pr_entry.get("reviewer_profile"), str):
                    chosen_profile_name = pr_entry["reviewer_profile"]
            elif ctx:
                bound_pr = lookup_bound_pr(state, ctx)
                if bound_pr is not None:
                    pr_entry = state.get("pull_requests", {}).get(pr_state_key(github_repo, bound_pr))
                    if isinstance(pr_entry, dict) and isinstance(pr_entry.get("reviewer_profile"), str):
                        chosen_profile_name = pr_entry["reviewer_profile"]

        if not chosen_profile_name:
            raise UsageError(
                "no reviewer profile selected. Pass `--profile <name>` (or set AGENT_RUN_REVIEW_PROFILE). "
                f"Configured profiles: {', '.join(sorted(app_cfg.profiles))}"
            )
        if chosen_profile_name not in app_cfg.profiles:
            raise AgentRunError(
                f"unknown reviewer profile '{chosen_profile_name}'. Configured profiles: {', '.join(sorted(app_cfg.profiles))}"
            )
        reviewer = app_cfg.profiles[chosen_profile_name]
        validate_profile_key(reviewer)

        # If PR number still omitted, infer open PR for branch_target (from wrapped gh pr review <branch>) or current branch.
        if target_pr is None:
            owner = github_repo.split("/", 1)[0]
            if branch_target:
                head_spec = branch_target if ":" in branch_target else f"{owner}:{branch_target}"
            elif ctx and ctx.branch:
                head_spec = f"{owner}:{ctx.branch}"
            else:
                raise UsageError("cannot infer PR number outside a branch; pass `--pr <number|url>`")
            token_tmp = get_token(reviewer, real_gh=real_gh)["token"]
            target_pr = lookup_open_pr_for_branch(real_gh, token_tmp, github_repo, head_spec)

        verified = verify_review_identity(
            reviewer,
            github_repo,
            target_pr,
            real_gh=real_gh,
            record_binding=not check_only,
        )

        if check_only:
            decision = fetch_review_decision(real_gh, verified["token_data"]["token"], github_repo, target_pr)
            pr_meta = verified["pr"]
            print(f"OK    Reviewer eligible: {reviewer.name} ({reviewer.bot_login}, user_id={reviewer.bot_user_id})")
            print(f"PR:   {github_repo}#{target_pr} (author: {pr_meta['author_login']}, user_id={pr_meta['author_id']})")
            print(f"GitHub reviewDecision: {decision or 'none (no required-review policy or unavailable)'}")
            print("Note: review submission proves bot review posting only; GitHub branch protection/rulesets determine required approval.")
            return 0

        create_shims()
        validate_local_github_rewrites(os.environ)
        reject_embedded_github_credentials(os.environ)
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return exc.exit_code

    env = session_env(
        reviewer,
        real_gh=real_gh,
        harness=harness,
        model=model,
        mode="review",
        review_repo=github_repo,
        review_pr=target_pr,
    )
    command = cmd_argv[0]
    path = shutil.which(command, path=env.get("PATH")) if os.sep not in command else command
    if not path:
        print(f"agent-run: command not found: {command}", file=sys.stderr)
        return 127
    try:
        os.execvpe(path, cmd_argv, env)
    except OSError as exc:
        print(f"agent-run: cannot execute {command}: {exc}", file=sys.stderr)
        return 126
    return 126


def cmd_profiles(argv: list[str]) -> int:
    as_json = False
    for tok in argv:
        if tok == "--json":
            as_json = True
        elif tok in {"-h", "--help"}:
            print("Usage: agent-run profiles [--json]")
            return 0
        else:
            print(f"agent-run: unknown option for profiles: {tok}", file=sys.stderr)
            return 2
    try:
        app_cfg = load_config(config_path(), check_keys=False, repair_permissions=False)
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return exc.exit_code

    alias_groups = find_alias_groups(app_cfg.profiles)
    entries: list[dict[str, Any]] = []
    for name in sorted(app_cfg.profiles):
        p = app_cfg.profiles[name]
        key_status = "ok"
        key_mode: str | None = None
        kp = Path(p.private_key_path)
        if not kp.is_file():
            key_status = "missing"
        elif not os.access(kp, os.R_OK):
            key_status = "unreadable"
        else:
            mode = stat.S_IMODE(kp.stat().st_mode)
            key_mode = f"{mode:04o}"
            if mode & 0o077:
                key_status = f"too_open ({key_mode})"
        entries.append(
            {
                "name": p.name,
                "default": p.name == app_cfg.default_profile,
                "github_app_id": p.github_app_id,
                "app_slug": p.app_slug,
                "bot_login": p.bot_login,
                "bot_user_id": p.bot_user_id,
                "installation_id": p.installation_id,
                "private_key_path": p.private_key_path,
                "key_status": key_status,
                "key_mode": key_mode,
            }
        )

    if as_json:
        print(
            json.dumps(
                {
                    "config_path": str(config_path()),
                    "format_version": app_cfg.format_version,
                    "default_profile": app_cfg.default_profile,
                    "profiles": entries,
                    "same_bot_aliases": alias_groups,
                },
                indent=2,
            )
        )
        return 0

    print(f"Config: {config_path()} (format v{app_cfg.format_version})")
    for item in entries:
        mark = " [default]" if item["default"] else ""
        print(
            f"  {item['name']}{mark}: {item['bot_login']} "
            f"(app_id={item['github_app_id']}, inst={item['installation_id']}, bot_user_id={item['bot_user_id']}, "
            f"key={item['key_status']})"
        )
    for group in alias_groups:
        print(
            f"WARNING: profiles {', '.join(group)} share the same underlying GitHub App/bot identity and cannot review each other."
        )
    return 0


def cmd_status(argv: list[str]) -> int:
    as_json = False
    do_check = False
    for tok in argv:
        if tok == "--json":
            as_json = True
        elif tok == "--check":
            do_check = True
        elif tok in {"-h", "--help"}:
            print("Usage: agent-run status [--json] [--check]")
            return 0
        else:
            print(f"agent-run: unknown option for status: {tok}", file=sys.stderr)
            return 2

    try:
        app_cfg = load_config(config_path(), check_keys=False, repair_permissions=False)
        state = load_state_readonly()
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return exc.exit_code

    ctx = detect_git_context()
    effective_name: str | None = None
    effective_source: str | None = None
    effective_error: str | None = None
    try:
        eff_profile, effective_source = resolve_author_profile(
            app_cfg,
            cli_profile=None,
            source_env=os.environ,
            ctx=ctx,
            state=state,
        )
        effective_name = eff_profile.name
    except AgentRunError as exc:
        effective_error = str(exc)

    bound_pr = lookup_bound_pr(state, ctx)
    pr_entry: dict[str, Any] | None = None
    if bound_pr is not None and ctx and ctx.github_repo:
        raw_pr = state.get("pull_requests", {}).get(pr_state_key(ctx.github_repo, bound_pr))
        if isinstance(raw_pr, dict):
            pr_entry = raw_pr

    github_check: dict[str, Any] | None = None
    if do_check:
        if bound_pr is None or not ctx or not ctx.github_repo:
            github_check = {"status": "skipped", "reason": "no bound GitHub PR for current worktree/branch"}
        else:
            real_gh = external_path("gh")
            check_profile_name = effective_name or (pr_entry.get("reviewer_profile") if pr_entry else None)
            if not real_gh or not check_profile_name or check_profile_name not in app_cfg.profiles:
                github_check = {"status": "error", "reason": "no valid profile or gh binary available for --check"}
            else:
                try:
                    check_profile = app_cfg.profiles[check_profile_name]
                    validate_profile_key(check_profile)
                    tok = get_token(check_profile, real_gh=real_gh)["token"]
                    pr_meta = fetch_pr_metadata(real_gh, tok, ctx.github_repo, bound_pr)
                    decision = fetch_review_decision(real_gh, tok, ctx.github_repo, bound_pr)
                    github_check = {
                        "status": "ok",
                        "pr_state": pr_meta.get("state"),
                        "actual_author_login": pr_meta["author_login"],
                        "actual_author_id": pr_meta["author_id"],
                        "review_decision": decision,
                    }
                except AgentRunError as exc:
                    github_check = {"status": "error", "reason": str(exc)}

    payload: dict[str, Any] = {
        "session": {
            "active": os.environ.get("AGENT_RUN_SESSION") == "1",
            "mode": os.environ.get("AGENT_RUN_MODE"),
            "profile": os.environ.get("AGENT_RUN_PROFILE"),
            "harness": os.environ.get("AGENT_RUN_HARNESS"),
            "model": os.environ.get("AGENT_RUN_MODEL"),
            "review_repo": os.environ.get("AGENT_RUN_REVIEW_REPO"),
            "review_pr": os.environ.get("AGENT_RUN_REVIEW_PR"),
        },
        "git": dataclasses.asdict(ctx) if ctx else None,
        "effective_author_profile": effective_name,
        "effective_source": effective_source,
        "effective_error": effective_error,
        "bound_pr": bound_pr,
        "pr_binding": pr_entry,
    }
    if do_check:
        payload["github_check"] = github_check

    if as_json:
        print(json.dumps(payload, indent=2))
        return 0

    if ctx:
        print(f"Repo:     {ctx.github_repo or ctx.repo_common_dir}")
        print(f"Worktree: {ctx.worktree_path} (branch: {ctx.branch or 'detached'})")
    else:
        print("Repo:     not inside a Git repository")
    if effective_name:
        prof = app_cfg.profiles[effective_name]
        print(f"Author:   {effective_name} ({prof.bot_login}) [via {effective_source}]")
    else:
        print(f"Author:   unresolved ({effective_error})")
    if bound_pr is not None:
        rev_info = (
            f"{pr_entry['reviewer_profile']} ({pr_entry.get('reviewer_app_slug', '')}[bot])"
            if pr_entry and pr_entry.get("reviewer_profile")
            else "none"
        )
        print(f"PR:       #{bound_pr} (reviewer binding: {rev_info})")
    if payload["session"]["active"]:
        s = payload["session"]
        print(
            f"Session:  active (mode={s['mode']}, profile={s['profile']}, "
            f"harness={s['harness'] or '-'}, model={s['model'] or '-'})"
        )
    if do_check and github_check:
        if github_check["status"] == "ok":
            print(
                f"GitHub:   PR #{bound_pr} state={github_check['pr_state']} "
                f"author={github_check['actual_author_login']} "
                f"reviewDecision={github_check['review_decision'] or 'none'}"
            )
        else:
            print(f"GitHub:   {github_check['status']} ({github_check.get('reason', '')})")
    return 0


def cmd_assign(argv: list[str], *, force: bool = False) -> int:
    profile_arg: str | None = None
    pr_arg: int | None = None
    branch_arg: str | None = None
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok in {"-h", "--help"}:
            print("Usage: agent-run assign <profile> [--pr <num>] [--branch <name>] [--force]")
            return 0
        if tok == "--force":
            force = True
            idx += 1
            continue
        val, next_idx = _consume_flag_value(argv, idx, "--pr", None)
        if val is not None:
            if not val.isdigit() or int(val) <= 0:
                print(f"agent-run: --pr must be a positive integer, got: {val}", file=sys.stderr)
                return 2
            pr_arg = int(val)
            idx = next_idx
            continue
        val, next_idx = _consume_flag_value(argv, idx, "--branch", None)
        if val is not None:
            if not val.strip():
                print("agent-run: --branch requires a non-empty name", file=sys.stderr)
                return 2
            branch_arg = val.strip()
            idx = next_idx
            continue
        if tok.startswith("-"):
            print(f"agent-run: unknown option for assign: {tok}", file=sys.stderr)
            return 2
        if profile_arg is None:
            profile_arg = tok
            idx += 1
            continue
        print(f"agent-run: unexpected argument for assign: {tok}", file=sys.stderr)
        return 2

    if not profile_arg:
        print("Usage: agent-run assign <profile> [--pr <num>] [--branch <name>] [--force]", file=sys.stderr)
        return 2

    try:
        app_cfg = load_config(config_path(), check_keys=False)
        if profile_arg not in app_cfg.profiles:
            raise AgentRunError(
                f"unknown profile '{profile_arg}'. Configured profiles: {', '.join(sorted(app_cfg.profiles))}"
            )
        profile = app_cfg.profiles[profile_arg]
        ctx = detect_git_context()
        if ctx is None:
            raise AgentRunError("`agent-run assign` must be run inside a Git repository")
        state = load_state_readonly()
        check_ctx = dataclasses.replace(ctx, branch=branch_arg) if branch_arg is not None else ctx
        existing_name, existing_src, _ = lookup_author_binding(state, check_ctx)
        if existing_name and existing_name != profile.name and not force:
            raise AgentRunError(
                f"current {existing_src} is already bound to profile '{existing_name}'. "
                f"Use `agent-run assign {profile.name} --force` or `agent-run reassign {profile.name}` to replace it."
            )
        target_branch = branch_arg if branch_arg is not None else ctx.branch
        if target_branch in DEFAULT_BRANCH_NAMES:
            print(
                f"agent-run: warning: binding default branch '{target_branch}'; avoid committing directly to protected branches.",
                file=sys.stderr,
            )
        if pr_arg is not None and ctx.github_repo:
            pr_entry = state.get("pull_requests", {}).get(pr_state_key(ctx.github_repo, pr_arg))
            if isinstance(pr_entry, dict) and pr_entry.get("reviewer_profile"):
                rev_name = pr_entry["reviewer_profile"]
                rev_prof = app_cfg.profiles.get(rev_name)
                if rev_prof and profiles_same_bot(profile, rev_prof):
                    print(
                        f"agent-run: warning: PR #{pr_arg} already records reviewer '{rev_name}' with the same bot identity ({profile.bot_login}).",
                        file=sys.stderr,
                    )
        bind_author(ctx, profile, pr_number=pr_arg, branch_override=branch_arg, auto_bind=False)
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return exc.exit_code

    pr_suffix = f", PR #{pr_arg}" if pr_arg is not None else ""
    print(f"Assigned profile '{profile.name}' ({profile.bot_login}) to {target_branch or ctx.worktree_path}{pr_suffix}.")
    return 0


def cmd_unassign(argv: list[str]) -> int:
    pr_arg: int | None = None
    branch_arg: str | None = None
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok in {"-h", "--help"}:
            print("Usage: agent-run unassign [--pr <num>] [--branch <name>]")
            return 0
        val, next_idx = _consume_flag_value(argv, idx, "--pr", None)
        if val is not None:
            if not val.isdigit() or int(val) <= 0:
                print(f"agent-run: --pr must be a positive integer, got: {val}", file=sys.stderr)
                return 2
            pr_arg = int(val)
            idx = next_idx
            continue
        val, next_idx = _consume_flag_value(argv, idx, "--branch", None)
        if val is not None:
            branch_arg = val.strip()
            idx = next_idx
            continue
        print(f"agent-run: unknown argument for unassign: {tok}", file=sys.stderr)
        return 2

    try:
        ctx = detect_git_context()
        if ctx is None:
            raise AgentRunError("`agent-run unassign` must be run inside a Git repository")

        def mutate(state: dict[str, Any]) -> int:
            removed = 0
            if pr_arg is not None:
                if ctx.github_repo:
                    pkey = pr_state_key(ctx.github_repo, pr_arg)
                    if pkey in state["pull_requests"]:
                        del state["pull_requests"][pkey]
                        removed += 1
                for section in ("worktrees", "branches"):
                    for entry in state[section].values():
                        if (
                            isinstance(entry, dict)
                            and entry.get("repo_common_dir") == ctx.repo_common_dir
                            and entry.get("pr_number") == pr_arg
                        ):
                            entry["pr_number"] = None
                            removed += 1
            if branch_arg is not None:
                bkey = branch_state_key(ctx.repo_common_dir, branch_arg)
                if bkey in state["branches"]:
                    del state["branches"][bkey]
                    removed += 1
                wt = state["worktrees"].get(ctx.git_dir)
                if isinstance(wt, dict) and wt.get("branch") == branch_arg:
                    del state["worktrees"][ctx.git_dir]
                    removed += 1
            if pr_arg is None and branch_arg is None:
                if ctx.git_dir in state["worktrees"]:
                    del state["worktrees"][ctx.git_dir]
                    removed += 1
                if ctx.branch:
                    bkey = branch_state_key(ctx.repo_common_dir, ctx.branch)
                    if bkey in state["branches"]:
                        del state["branches"][bkey]
                        removed += 1
            return removed

        count = update_state(mutate)
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return exc.exit_code

    print(f"Removed {count} binding update(s).")
    return 0


def _git_branch_exists(repo_common_dir: str, branch: str) -> bool:
    git = external_path("git")
    if not git or not Path(repo_common_dir).exists():
        return False
    res = subprocess.run(
        [git, f"--git-dir={repo_common_dir}", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        check=False,
    )
    return res.returncode == 0


def cmd_cleanup(argv: list[str]) -> int:
    stale = False
    caches = False
    clean_all = False
    dry_run = False
    for tok in argv:
        if tok in {"-h", "--help"}:
            print("Usage: agent-run cleanup [--stale] [--caches] [--all] [--dry-run]")
            return 0
        if tok == "--stale":
            stale = True
        elif tok == "--caches":
            caches = True
        elif tok == "--all":
            clean_all = True
        elif tok == "--dry-run":
            dry_run = True
        else:
            print(f"agent-run: unknown option for cleanup: {tok}", file=sys.stderr)
            return 2
    if not (stale or caches or clean_all):
        stale = True

    actions: list[str] = []
    try:
        if stale or clean_all:
            if dry_run:
                state = load_state_readonly()
                if clean_all:
                    for section in ("worktrees", "branches", "pull_requests"):
                        for key in sorted(state[section]):
                            actions.append(f"remove state {section}: {key}")
                else:
                    for gdir in sorted(state["worktrees"]):
                        if not Path(gdir).exists():
                            actions.append(f"remove stale worktree: {gdir}")
                    for bkey, entry in sorted(state["branches"].items()):
                        cdir = entry.get("repo_common_dir", "")
                        bname = entry.get("branch", "")
                        if not cdir or not Path(cdir).exists() or not _git_branch_exists(cdir, bname):
                            actions.append(f"remove stale branch: {bkey}")
            else:
                def mutate(state: dict[str, Any]) -> None:
                    if clean_all:
                        for section in ("worktrees", "branches", "pull_requests"):
                            for key in sorted(state[section]):
                                actions.append(f"removed state {section}: {key}")
                            state[section].clear()
                        return
                    for gdir in list(state["worktrees"]):
                        if not Path(gdir).exists():
                            del state["worktrees"][gdir]
                            actions.append(f"removed stale worktree: {gdir}")
                    for bkey, entry in list(state["branches"].items()):
                        cdir = entry.get("repo_common_dir", "")
                        bname = entry.get("branch", "")
                        if not cdir or not Path(cdir).exists() or not _git_branch_exists(cdir, bname):
                            del state["branches"][bkey]
                            actions.append(f"removed stale branch: {bkey}")

                if state_path().exists():
                    update_state(mutate)

        if caches or clean_all:
            cdir = cache_dir()
            for legacy_name in ("installation-token.json", "installation-token.lock"):
                target = cdir / legacy_name
                if target.exists():
                    actions.append(f"{'remove' if dry_run else 'removed'} legacy cache: {target}")
                    if not dry_run:
                        target.unlink(missing_ok=True)
            git_cfg_dir = cdir / "git-config"
            if git_cfg_dir.is_dir():
                for item in sorted(git_cfg_dir.iterdir()):
                    if item.is_file():
                        actions.append(f"{'remove' if dry_run else 'removed'} git-config snapshot: {item}")
                        if not dry_run:
                            item.unlink(missing_ok=True)
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return exc.exit_code

    if not actions:
        print("Nothing to clean up.")
    else:
        prefix = "[dry-run] " if dry_run else ""
        for line in actions:
            print(f"{prefix}{line}")
    return 0


# ---------------------------------------------------------------------------
# Setup wizard (legacy-preserving + multi-profile support)
# ---------------------------------------------------------------------------


def installation_list(real_gh: str, app_id: int, key_path: str) -> list[dict[str, Any]]:
    result = token_cli(real_gh, ["installations", "--key", key_path, "--app-id", str(app_id)])
    if result.returncode != 0:
        raise AgentRunError("could not list GitHub App installations; verify the App ID and private key")
    try:
        value = json.loads(result.stdout or "")
        if isinstance(value, dict):
            value = value.get("installations", [])
        return [item for item in value if isinstance(item, dict)]
    except (json.JSONDecodeError, TypeError):
        raise AgentRunError("gh-token returned an unexpected installations response")


def app_metadata(real_gh: str, app_id: int, key_path: str) -> dict[str, Any] | None:
    result = token_cli(real_gh, ["generate", "--key", key_path, "--app-id", str(app_id), "--jwt", "--duration", "1"])
    if result.returncode != 0:
        return None
    jwt = (result.stdout or "").strip()
    if not jwt:
        return None
    request = urllib.request.Request(
        f"{GITHUB_API}/app",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {jwt}",
            "User-Agent": "agent-run",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            value = json.loads(response.read())
        if isinstance(value, dict) and value.get("id") == app_id:
            return value
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        pass
    return None


def public_api_json(path: str) -> dict[str, Any] | None:
    request = urllib.request.Request(
        f"{GITHUB_API}{path}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "agent-run"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            value = json.loads(response.read())
        return value if isinstance(value, dict) else None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None


def prompt_value(label: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{label}{suffix}: ").strip()
    return value or (default or "")


def discover_key_path() -> Path | None:
    env_path = os.environ.get("GITHUB_APP_PRIVATE_KEY_PATH") or os.environ.get("GH_APP_PRIVATE_KEY_PATH")
    candidates: list[Path] = [Path(env_path).expanduser()] if env_path else []
    candidates.extend(
        [
            home() / ".config" / "github-app" / "private-key.pem",
            home() / ".config" / "agent-run" / "private-key.pem",
            home() / ".keys" / "github-app.pem",
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def setup(argv: list[str] | None = None, *, global_profile: str | None = None) -> int:
    argv = list(argv or [])
    profile_arg: str | None = None
    update_existing = False
    set_default = False
    clear_default = False

    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok in {"-h", "--help"}:
            print("Usage: agent-run setup [--profile <name>] [--update] [--set-default | --clear-default]")
            return 0
        if tok == "--update":
            update_existing = True
            idx += 1
            continue
        if tok == "--set-default":
            set_default = True
            idx += 1
            continue
        if tok == "--clear-default":
            clear_default = True
            idx += 1
            continue
        val, next_idx = _consume_flag_value(argv, idx, "--profile", "-p")
        if val is not None:
            if not val:
                print("agent-run: --profile requires a value", file=sys.stderr)
                return 2
            profile_arg = val
            idx = next_idx
            continue
        print(f"agent-run: unknown option for setup: {tok}", file=sys.stderr)
        return 2

    if set_default and clear_default:
        print("agent-run: cannot pass both --set-default and --clear-default", file=sys.stderr)
        return 2
    if global_profile and profile_arg and global_profile != profile_arg:
        print(f"agent-run: conflicting --profile values: {global_profile!r} vs {profile_arg!r}", file=sys.stderr)
        return 2
    target_name = profile_arg or global_profile
    if set_default and not target_name:
        print("agent-run: --set-default requires --profile <name>", file=sys.stderr)
        return 2
    if update_existing and not target_name:
        print("agent-run: --update requires --profile <name>", file=sys.stderr)
        return 2

    existing_cfg: AppConfig | None = None
    if config_path().exists():
        try:
            existing_cfg = load_config(config_path(), check_keys=False)
        except AgentRunError as exc:
            print(f"Existing configuration at {config_path()} is invalid: {exc}", file=sys.stderr)
            return 1

    # Direct default_profile updates without re-running the App wizard
    if clear_default:
        if existing_cfg is None:
            print("agent-run: configuration not found; run `agent-run setup` first.", file=sys.stderr)
            return 1
        updated = AppConfig(format_version=2, profiles=dict(existing_cfg.profiles), default_profile=None)
        write_app_config(updated)
        print(f"Cleared default_profile in {config_path()} (explicit --profile or binding now required).")
        return 0

    if set_default and target_name and not update_existing and existing_cfg and target_name in existing_cfg.profiles:
        updated = AppConfig(format_version=2, profiles=dict(existing_cfg.profiles), default_profile=target_name)
        write_app_config(updated)
        print(f"Set default_profile = {target_name!r} in {config_path()}.")
        return 0

    if existing_cfg and target_name is None and not update_existing:
        names = ", ".join(sorted(existing_cfg.profiles))
        print(f"agent-run is already configured at {config_path()} (profiles: {names}).")
        print("Add another GitHub App: `agent-run setup --profile <name>`")
        print("Update an existing profile: `agent-run setup --profile <name> --update`")
        return 0

    if existing_cfg and target_name and target_name in existing_cfg.profiles and not update_existing:
        print(
            f"agent-run: profile '{target_name}' already exists; pass `--update` to modify it or `--set-default` to make it default.",
            file=sys.stderr,
        )
        return 1

    if target_name is not None:
        try:
            validate_profile_name(target_name)
        except AgentRunError as exc:
            print(f"agent-run: {exc}", file=sys.stderr)
            return 1

    prior_profile = existing_cfg.profiles.get(target_name) if (existing_cfg and target_name) else None
    existing_fields: dict[str, Any] = prior_profile.to_dict() if prior_profile else {}

    real_gh = external_path("gh")
    if not real_gh:
        print("GitHub CLI (`gh`) is required. Install it, then rerun `agent-run setup`.", file=sys.stderr)
        return 1
    try:
        print(f"Using {extension_version(real_gh)}.")
    except AgentRunError as exc:
        print(f"{exc}\nInstall it with: gh extension install Link-/gh-token", file=sys.stderr)
        return 1

    env_app_id = os.environ.get("GITHUB_APP_ID") or os.environ.get("GH_APP_ID")
    default_app_id = str(existing_fields["github_app_id"]) if existing_fields.get("github_app_id") else None
    app_value: Any = env_app_id if update_existing else (existing_fields.get("github_app_id") or env_app_id)
    while True:
        if not app_value:
            app_value = prompt_value("GitHub App ID", default_app_id)
        try:
            app_id = int(app_value)
            if app_id <= 0:
                raise ValueError()
            break
        except ValueError:
            print("Enter a positive numeric App ID.")
            app_value = ""

    env_key_path = os.environ.get("GITHUB_APP_PRIVATE_KEY_PATH") or os.environ.get("GH_APP_PRIVATE_KEY_PATH")
    default_key = str(existing_fields.get("private_key_path") or discover_key_path() or "")
    key_value = env_key_path if update_existing else (existing_fields.get("private_key_path") or env_key_path or "")
    if key_value:
        candidate = Path(str(key_value)).expanduser().resolve()
        if not candidate.is_file() or not os.access(candidate, os.R_OK):
            print(f"Configured private key is missing or unreadable: {candidate}")
            key_value = ""
    if not key_value:
        key_value = prompt_value("Path to GitHub App private PEM key", default_key)
    key_path = Path(str(key_value)).expanduser().resolve()
    if not key_path.is_file() or not os.access(key_path, os.R_OK):
        print(f"Private key is missing or unreadable: {key_path}", file=sys.stderr)
        return 1
    try:
        key_path.chmod(0o600)
    except OSError as exc:
        print(f"Cannot restrict private key permissions at {key_path}: {exc}", file=sys.stderr)
        return 1

    try:
        installations = installation_list(real_gh, app_id, str(key_path))
    except AgentRunError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not installations:
        metadata = app_metadata(real_gh, app_id, str(key_path))
        slug = metadata.get("slug") if metadata else None
        if isinstance(slug, str) and APP_SLUG_RE.fullmatch(slug):
            print(
                f"App key verified for {slug}, but this App has no installations. "
                f"Install it at https://github.com/apps/{slug}/installations/new and rerun `agent-run setup`.",
                file=sys.stderr,
            )
        else:
            print(
                "No installations were returned for this App. Verify the App ID/key and install the App on an account, then rerun setup.",
                file=sys.stderr,
            )
        return 1

    same_app_as_existing = bool(existing_fields) and existing_fields.get("github_app_id") == app_id
    env_inst_id = os.environ.get("GITHUB_APP_INSTALLATION_ID")
    chosen_id = (
        env_inst_id or (existing_fields.get("installation_id") if same_app_as_existing else None)
        if update_existing
        else (existing_fields.get("installation_id") or env_inst_id)
    )
    chosen = next((item for item in installations if str(item.get("id")) == str(chosen_id)), None) if chosen_id else None
    if chosen is None and len(installations) == 1:
        chosen = installations[0]
    elif chosen is None:
        print("Select the installation to use:")
        for index, item in enumerate(installations, 1):
            account = (item.get("account") or {}).get("login", "unknown account")
            print(f"  {index}. {account} (installation {item.get('id')})")
        while chosen is None:
            value = prompt_value("Installation number")
            try:
                chosen = installations[int(value) - 1]
            except (ValueError, IndexError):
                print("Choose one of the listed installation numbers.")

    app_slug = (
        chosen.get("app_slug") or (existing_fields.get("app_slug") if same_app_as_existing else None)
        if update_existing
        else (existing_fields.get("app_slug") or chosen.get("app_slug"))
    )
    while not isinstance(app_slug, str) or not APP_SLUG_RE.fullmatch(app_slug):
        app_slug = prompt_value("GitHub App slug")

    env_bot_id = os.environ.get("GITHUB_APP_BOT_USER_ID")
    same_slug_as_existing = same_app_as_existing and existing_fields.get("app_slug") == app_slug
    user_id = (
        env_bot_id or (existing_fields.get("bot_user_id") if same_slug_as_existing else None)
        if update_existing
        else (existing_fields.get("bot_user_id") or env_bot_id)
    )
    if not user_id:
        bot = public_api_json(f"/users/{app_slug}[bot]")
        if bot and isinstance(bot.get("id"), int):
            user_id = bot["id"]
    if not user_id:
        default_uid = str(existing_fields["bot_user_id"]) if same_slug_as_existing and existing_fields.get("bot_user_id") else None
        user_id = prompt_value(f"Numeric GitHub user ID for {app_slug}[bot]", default_uid)
    try:
        user_id = int(user_id)
        if user_id <= 0:
            raise ValueError()
    except (TypeError, ValueError):
        print("Bot user ID must be a positive integer.", file=sys.stderr)
        return 1

    try:
        installation_id = int(chosen["id"])
        if installation_id <= 0:
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        print("The selected installation did not contain a valid numeric ID.", file=sys.stderr)
        return 1

    final_name = target_name or str(app_slug)
    try:
        validate_profile_name(final_name)
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return 1

    new_profile = Profile(
        name=final_name,
        github_app_id=app_id,
        app_slug=str(app_slug),
        installation_id=installation_id,
        bot_user_id=user_id,
        private_key_path=str(key_path),
    )
    try:
        token = get_token(new_profile, force_refresh=True, real_gh=real_gh)
        profiles_map = dict(existing_cfg.profiles) if existing_cfg else {}
        profiles_map[final_name] = new_profile
        if set_default:
            new_default: str | None = final_name
        elif existing_cfg is not None:
            new_default = existing_cfg.default_profile
        else:
            new_default = final_name
        write_app_config(AppConfig(format_version=2, profiles=profiles_map, default_profile=new_default))
        create_shims()
    except (AgentRunError, KeyError, ValueError) as exc:
        print(f"Setup could not verify GitHub App authentication: {exc}", file=sys.stderr)
        return 1

    expires = dt.datetime.fromtimestamp(token["expires_at"], dt.timezone.utc).isoformat(timespec="minutes")
    print(f"Configured profile '{final_name}' ({new_profile.bot_login}); token authentication succeeded (expires {expires}).")
    print(f"Configuration: {config_path()}")
    return 0


# ---------------------------------------------------------------------------
# Diagnostics (`agent-run doctor`)
# ---------------------------------------------------------------------------


def doctor(argv: list[str] | None = None, *, global_profile: str | None = None) -> int:
    argv = list(argv or [])
    profile_arg: str | None = None
    check_all = False

    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok in {"-h", "--help"}:
            print("Usage: agent-run doctor [--profile <name> | --all]")
            return 0
        if tok == "--all":
            check_all = True
            idx += 1
            continue
        val, next_idx = _consume_flag_value(argv, idx, "--profile", "-p")
        if val is not None:
            if not val:
                print("agent-run: --profile requires a value", file=sys.stderr)
                return 2
            profile_arg = val
            idx = next_idx
            continue
        print(f"agent-run: unknown option for doctor: {tok}", file=sys.stderr)
        return 2

    if global_profile and profile_arg and global_profile != profile_arg:
        print(f"agent-run: conflicting --profile values: {global_profile!r} vs {profile_arg!r}", file=sys.stderr)
        return 2
    selected_name = profile_arg or global_profile
    if selected_name and check_all:
        print("agent-run: cannot pass both --profile and --all to doctor", file=sys.stderr)
        return 2

    failures = 0

    def report(label: str, ok: bool, detail: str) -> None:
        nonlocal failures
        print(f"{'OK' if ok else 'FAIL'}  {label}: {detail}")
        if not ok:
            failures += 1

    def report_shim() -> None:
        try:
            create_shims()
            session_path = os.pathsep.join([str(shim_dir()), os.environ.get("PATH", os.defpath)])
            resolved = shutil.which("gh", path=session_path)
            shim_ok = bool(resolved and Path(resolved).resolve() == launcher_path().resolve())
            report("GitHub CLI shim", shim_ok, str(resolved) if resolved else "not found")
        except AgentRunError as exc:
            report("GitHub CLI shim", False, str(exc))

    python_version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    report("Python", sys.version_info >= (3, 11), python_version)
    git = external_path("git")
    gh = external_path("gh")
    if git:
        git_res = subprocess.run([git, "--version"], text=True, capture_output=True, check=False)
        git_lines = (git_res.stdout or git_res.stderr or "").splitlines()
        report("git", git_res.returncode == 0, git_lines[0].strip() if git_lines else "version unavailable")
    else:
        report("git", False, "not found")
    if gh:
        gh_res = subprocess.run([gh, "--version"], text=True, capture_output=True, check=False)
        gh_lines = (gh_res.stdout or gh_res.stderr or "").splitlines()
        report("gh", gh_res.returncode == 0, gh_lines[0].strip() if gh_lines else "version unavailable")
    else:
        report("gh", False, "not found")
    for command in ("codex", "claude", "opencode"):
        found = external_path(command)
        version = "not installed"
        if found:
            result = subprocess.run([found, "--version"], text=True, capture_output=True, timeout=5, check=False)
            version = (result.stdout or result.stderr).splitlines()[0] if (result.stdout or result.stderr) else "installed"
        report(command, bool(found), version)

    if not config_path().is_file():
        report("configuration", False, f"missing; run `agent-run setup` ({config_path()})")
        report_shim()
        return 1

    try:
        app_cfg = load_config(config_path(), check_keys=False, repair_permissions=False)
        report(
            "configuration",
            True,
            f"{config_path()} (format v{app_cfg.format_version}, {len(app_cfg.profiles)} profile(s))",
        )
        cfg_file_mode = stat.S_IMODE(config_path().stat().st_mode)
        cfg_dir_mode = stat.S_IMODE(config_dir().stat().st_mode)
        config_permissions_ok = cfg_file_mode & 0o077 == 0 and cfg_dir_mode & 0o077 == 0
        report("configuration permissions", config_permissions_ok, f"directory {cfg_dir_mode:04o}, file {cfg_file_mode:04o}")
    except AgentRunError as exc:
        report("configuration", False, str(exc).splitlines()[0])
        report_shim()
        return 1

    try:
        isolated = ensure_isolated_gh_config()
        iso_mode = stat.S_IMODE(isolated.stat().st_mode)
        iso_ok = (iso_mode & 0o077 == 0) and not (isolated / "hosts.yml").exists()
        report("isolated gh config", iso_ok, f"{isolated} (mode {iso_mode:04o}, hosts.yml absent)")
    except AgentRunError as exc:
        report("isolated gh config", False, str(exc))

    try:
        load_state_readonly()
        if state_path().exists():
            st_mode = stat.S_IMODE(state_path().stat().st_mode)
            st_dir_mode = stat.S_IMODE(state_dir().stat().st_mode)
            report(
                "state store",
                (st_mode & 0o077 == 0) and (st_dir_mode & 0o077 == 0),
                f"{state_path()} (dir {st_dir_mode:04o}, file {st_mode:04o})",
            )
        else:
            report("state store", True, f"not created yet ({state_path()})")
    except AgentRunError as exc:
        report("state store", False, str(exc))

    for group in find_alias_groups(app_cfg.profiles):
        print(f"WARN  same-bot aliases: {', '.join(group)} share one GitHub App/bot identity and cannot review each other")

    try:
        gh_token_ver = extension_version(gh) if gh else ""
        report("gh-token", bool(gh_token_ver), gh_token_ver or "install with `gh extension install Link-/gh-token`")
    except AgentRunError as exc:
        gh_token_ver = ""
        report("gh-token", False, str(exc))

    if selected_name:
        if selected_name not in app_cfg.profiles:
            report("profile", False, f"unknown profile '{selected_name}'")
            return 1
        profiles_to_check = [app_cfg.profiles[selected_name]]
    else:
        profiles_to_check = [app_cfg.profiles[name] for name in sorted(app_cfg.profiles)]

    repo = current_repository()
    for profile in profiles_to_check:
        prefix = f"[{profile.name}] " if len(profiles_to_check) > 1 else ""
        try:
            validate_profile_key(profile)
            key_mode = stat.S_IMODE(Path(profile.private_key_path).stat().st_mode)
            report(f"{prefix}private key", True, f"exists; mode {key_mode:04o}")
            key_ok = True
        except AgentRunError as exc:
            report(f"{prefix}private key", False, str(exc).splitlines()[0])
            key_ok = False

        auth_data: dict[str, Any] | None = None
        if key_ok and gh and gh_token_ver:
            try:
                auth_data = get_token(profile, force_refresh=True, real_gh=gh)
                expiry = dt.datetime.fromtimestamp(auth_data["expires_at"], dt.timezone.utc).isoformat(timespec="minutes")
                report(f"{prefix}installation authentication", True, f"valid; expires {expiry}")
                cache_file, lock_file = token_cache_paths(profile)
                tdir_mode = stat.S_IMODE(cache_file.parent.stat().st_mode)
                cfile_mode = stat.S_IMODE(cache_file.stat().st_mode)
                lfile_mode = stat.S_IMODE(lock_file.stat().st_mode)
                cache_ok = (tdir_mode & 0o077 == 0) and (cfile_mode & 0o077 == 0) and (lfile_mode & 0o077 == 0)
                report(
                    f"{prefix}token cache permissions",
                    cache_ok,
                    f"dir {tdir_mode:04o}, cache {cfile_mode:04o}, lock {lfile_mode:04o}",
                )
                permissions = auth_data.get("permissions") or {}
                if permissions:
                    values = ", ".join(f"{k}: {v}" for k, v in sorted(permissions.items()))
                    report(f"{prefix}App permissions", True, values)
                else:
                    report(f"{prefix}App permissions", False, "not returned by gh-token")
                repos = real_gh_api(gh, auth_data["token"], "/installation/repositories?per_page=1")
                if repos.returncode == 0:
                    payload = json.loads(repos.stdout)
                    report(f"{prefix}accessible repositories", True, f"{int(payload.get('total_count', 0))} repository/repositories")
                else:
                    report(
                        f"{prefix}accessible repositories",
                        False,
                        "installation token could not list repositories; check Metadata permission",
                    )
            except (AgentRunError, subprocess.SubprocessError, OSError, json.JSONDecodeError) as exc:
                report(f"{prefix}installation authentication", False, str(exc))
        else:
            report(f"{prefix}installation authentication", False, "key, gh, or gh-token unavailable")

        env: dict[str, str] | None = None
        try:
            create_shims()
            env = session_env(profile, real_gh=gh)
            shims = [p for p in env["PATH"].split(os.pathsep) if os.path.realpath(p) == os.path.realpath(shim_dir())]
            resolved = shutil.which("gh", path=env["PATH"])
            shim_ok = bool(shims and resolved and Path(resolved).resolve() == launcher_path().resolve())
            report(f"{prefix}GitHub CLI shim", shim_ok, str(resolved) if resolved else "not found")
            author = subprocess.run([git or "git", "var", "GIT_AUTHOR_IDENT"], env=env, text=True, capture_output=True, check=False)
            committer = subprocess.run([git or "git", "var", "GIT_COMMITTER_IDENT"], env=env, text=True, capture_output=True, check=False)
            identities_ok = (
                author.returncode == 0
                and committer.returncode == 0
                and profile.bot_email in author.stdout
                and profile.bot_email in committer.stdout
            )
            report(
                f"{prefix}Git author/committer",
                identities_ok,
                f"{author.stdout.strip()} / {committer.stdout.strip()}" if identities_ok else "could not verify effective bot identity",
            )
            helper = subprocess.run(
                [git or "git", "config", "--get-all", "credential.https://github.com.helper"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            helper_ok = helper.returncode == 0 and str(shim_dir() / "agent-git-credential") in helper.stdout
            report(f"{prefix}Git credential helper", helper_ok, "configured for https://github.com only" if helper_ok else "not configured")
            signing = subprocess.run([git or "git", "config", "--bool", "commit.gpgsign"], env=env, text=True, capture_output=True, check=False)
            report(
                f"{prefix}commit signing override",
                signing.stdout.strip() == "false",
                "disabled inside agent session" if signing.stdout.strip() == "false" else "could not disable inherited signing",
            )
        except (AgentRunError, OSError) as exc:
            report(f"{prefix}session configuration", False, str(exc))

        if repo and gh and auth_data:
            owner, name = repo
            result = real_gh_api(gh, auth_data["token"], f"repos/{owner}/{name}")
            report(
                f"{prefix}current repository",
                result.returncode == 0,
                f"{owner}/{name} is accessible" if result.returncode == 0 else f"{owner}/{name} is not accessible to this installation",
            )
            if result.returncode == 0 and env:
                raw_remote = subprocess.run(
                    [git or "git", "config", "--get", "remote.origin.url"],
                    text=True,
                    capture_output=True,
                    check=False,
                ).stdout.strip()
                has_userinfo = bool(re.match(r"^https?://[^/]*@github\.com/", raw_remote, re.IGNORECASE))
                if has_userinfo:
                    report(f"{prefix}GitHub Git access", False, "origin has embedded URL credentials; remove them before testing Git access")
                else:
                    git_access = subprocess.run([git or "git", "ls-remote", "origin"], env=env, text=True, capture_output=True, check=False)
                    report(
                        f"{prefix}GitHub Git access",
                        git_access.returncode == 0,
                        "read-only ls-remote succeeded via the App helper" if git_access.returncode == 0 else "read-only ls-remote failed via the App helper",
                    )
        elif repo:
            report(f"{prefix}current repository", False, "could not check without installation authentication")
        else:
            report(f"{prefix}current repository", True, "not in a GitHub repository; skipped")

    return 1 if failures else 0


# ---------------------------------------------------------------------------
# Entry point & strict global option parser
# ---------------------------------------------------------------------------

USAGE_TEXT = """Usage:
  agent-run [global-opts] [--] <command> [arguments...]
  agent-run [global-opts] review [review-opts] [--] <command> [arguments...]
  agent-run [global-opts] review [review-opts] --check
  agent-run setup [--profile <name>] [--update] [--set-default | --clear-default]
  agent-run doctor [--profile <name> | --all]
  agent-run profiles [--json]
  agent-run status [--json] [--check]
  agent-run assign <profile> [--pr <num>] [--branch <name>] [--force]
  agent-run reassign <profile> [--pr <num>] [--branch <name>]
  agent-run unassign [--pr <num>] [--branch <name>]
  agent-run cleanup [--stale] [--caches] [--all] [--dry-run]

Global options (must precede subcommand or <command>):
  -p, --profile <name>    Explicit GitHub App profile
  --harness <name>        Git commit author harness ("" clears harness & model)
  --model <name>          Git commit author model ("" clears inherited model)
  -V, --version           Print version
  -h, --help              Print usage"""

REVIEW_USAGE_TEXT = """Usage:
  agent-run review [review-opts] [--] <command> [arguments...]
  agent-run review [review-opts] --check

Review options:
  -p, --profile <name>    Reviewer GitHub App profile (distinct from PR author)
  --pr <number|url>       Target PR number or github.com PR URL
  --repo <owner/repo>     Target GitHub repository (defaults to origin)
  --harness <name>        Optional Git commit author harness
  --model <name>          Optional Git commit author model
  --check                 Verify distinct-reviewer eligibility & reviewDecision only"""


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    invoked = os.environ.get("AGENT_RUN_INVOKED_AS", Path(sys.argv[0]).name)
    if invoked == "gh":
        return gh_main(argv)
    if invoked == "agent-git-credential":
        return credential_main(argv)

    global_profile: str | None = None
    global_harness: Any = _UNSET
    global_model: Any = _UNSET
    explicit_exec = False

    idx = 0
    try:
        while idx < len(argv):
            tok = argv[idx]
            if tok == "--":
                explicit_exec = True
                idx += 1
                break
            if tok in {"--version", "-V"}:
                print(f"agent-run {VERSION}")
                return 0
            if tok in {"--help", "-h"}:
                print(USAGE_TEXT)
                return 0
            val, next_idx = _consume_flag_value(argv, idx, "--profile", "-p", strict=True)
            if val is not None:
                if not val:
                    raise UsageError("--profile requires a value")
                global_profile = val
                idx = next_idx
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--harness", None, strict=True)
            if val is not None:
                global_harness = val
                idx = next_idx
                continue
            val, next_idx = _consume_flag_value(argv, idx, "--model", None, strict=True)
            if val is not None:
                global_model = val
                idx = next_idx
                continue
            if tok.startswith("-"):
                raise UsageError(f"unknown option: {tok}\nUse `--` before commands starting with `-`.")
            break
    except UsageError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return exc.exit_code

    rest = argv[idx:]
    if not rest:
        print(USAGE_TEXT, file=sys.stderr)
        return 2

    if not explicit_exec and rest[0] in RESERVED_SUBCOMMANDS:
        sub = rest[0]
        sub_argv = rest[1:]
        if sub == "help":
            print(USAGE_TEXT)
            return 0
        if sub == "setup":
            return setup(sub_argv, global_profile=global_profile)
        if sub == "doctor":
            return doctor(sub_argv, global_profile=global_profile)
        if sub in {"profiles", "list"}:
            return cmd_profiles(sub_argv)
        if sub == "status":
            return cmd_status(sub_argv)
        if sub == "assign":
            return cmd_assign(sub_argv, force=False)
        if sub == "reassign":
            return cmd_assign(sub_argv, force=True)
        if sub == "unassign":
            return cmd_unassign(sub_argv)
        if sub in {"cleanup", "prune"}:
            return cmd_cleanup(sub_argv)
        if sub == "review":
            return cmd_review(
                sub_argv,
                global_profile=global_profile,
                global_harness=global_harness,
                global_model=global_model,
            )

    return run_command(
        rest,
        cli_profile=global_profile,
        cli_harness=global_harness,
        cli_model=global_model,
    )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except EOFError:
        print(
            "agent-run setup requires interactive input; run it from a terminal or provide the documented environment variables.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        raise SystemExit(exc.exit_code)
