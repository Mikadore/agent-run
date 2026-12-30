#!/usr/bin/env python3
"""Provider-independent GitHub App identity wrapper for local agent sessions."""

from __future__ import annotations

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
import urllib.request
from pathlib import Path
from typing import Any

VERSION = "0.1.0"
REFRESH_MARGIN = 300
GITHUB_API = "https://api.github.com"
REQUIRED_CONFIG = (
    "github_app_id",
    "app_slug",
    "installation_id",
    "bot_user_id",
    "private_key_path",
)


class AgentRunError(Exception):
    pass


def home() -> Path:
    return Path(os.environ.get("HOME", str(Path.home()))).expanduser()


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", str(home() / ".config"))) / "agent-run"


def config_path() -> Path:
    return config_dir() / "config.toml"


def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", str(home() / ".cache"))) / "agent-run"


def data_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME", str(home() / ".local" / "share"))) / "agent-run"


def shim_dir() -> Path:
    return data_dir() / "shim"


def launcher_path() -> Path:
    return home() / ".local" / "bin" / "agent-run"


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except OSError as exc:
        raise AgentRunError(f"cannot set private permissions on {path}: {exc}") from exc


def parse_toml(path: Path) -> dict[str, Any]:
    try:
        import tomllib
    except ImportError as exc:
        raise AgentRunError("Python 3.11 or newer is required (tomllib is unavailable)") from exc
    try:
        if path.exists() and stat.S_IMODE(path.stat().st_mode) & 0o077:
            path.chmod(0o600)
        if path.parent.exists() and stat.S_IMODE(path.parent.stat().st_mode) & 0o077:
            path.parent.chmod(0o700)
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError as exc:
        raise AgentRunError(f"configuration not found: {path}\nRun `agent-run setup` to configure the GitHub App.") from exc
    except (OSError, ValueError) as exc:
        raise AgentRunError(f"cannot read {path}: {exc}") from exc

    # Accept only the five expected flat values. This avoids treating the file as code
    # and makes typos actionable instead of silently ignoring them.
    missing = [key for key in REQUIRED_CONFIG if key not in data]
    unknown = sorted(set(data) - set(REQUIRED_CONFIG))
    if missing:
        raise AgentRunError(f"configuration is missing: {', '.join(missing)}\nRun `agent-run setup` to complete it.")
    if unknown:
        raise AgentRunError(f"unknown configuration field(s): {', '.join(unknown)}")

    app_id = data["github_app_id"]
    installation_id = data["installation_id"]
    bot_id = data["bot_user_id"]
    if not isinstance(app_id, int) or isinstance(app_id, bool) or app_id <= 0:
        raise AgentRunError("github_app_id must be a positive integer")
    if not isinstance(installation_id, int) or isinstance(installation_id, bool) or installation_id <= 0:
        raise AgentRunError("installation_id must be a positive integer")
    if not isinstance(bot_id, int) or isinstance(bot_id, bool) or bot_id <= 0:
        raise AgentRunError("bot_user_id must be a positive integer")
    slug = data["app_slug"]
    if not isinstance(slug, str) or not re.fullmatch(r"[a-zA-Z0-9-]+", slug):
        raise AgentRunError("app_slug must contain only letters, digits, or hyphens")
    if not isinstance(data["private_key_path"], str) or not data["private_key_path"]:
        raise AgentRunError("private_key_path must be a non-empty path string")
    key_path = Path(data["private_key_path"]).expanduser()
    if not key_path.is_absolute():
        key_path = (config_dir() / key_path).resolve()
    else:
        key_path = key_path.resolve()
    if not key_path.is_file():
        raise AgentRunError(f"GitHub App private key does not exist: {key_path}\nCheck private_key_path or run `agent-run setup`.")
    if not os.access(key_path, os.R_OK):
        raise AgentRunError(f"GitHub App private key is not readable: {key_path}")
    if stat.S_IMODE(key_path.stat().st_mode) & 0o077:
        raise AgentRunError(f"GitHub App private key permissions are too open: {key_path}\nRun `chmod 600 {shlex.quote(str(key_path))}` or rerun `agent-run setup`.")

    return {
        "github_app_id": app_id,
        "app_slug": slug,
        "installation_id": installation_id,
        "bot_user_id": bot_id,
        "private_key_path": str(key_path),
    }


def toml_quote(value: str) -> str:
    # JSON basic strings are valid TOML basic strings for these values.
    return json.dumps(value, ensure_ascii=False)


def write_config(data: dict[str, Any]) -> None:
    directory = config_dir()
    ensure_private_dir(directory)
    path = config_path()
    text = (
        f"github_app_id = {int(data['github_app_id'])}\n"
        f"app_slug = {toml_quote(str(data['app_slug']))}\n"
        f"installation_id = {int(data['installation_id'])}\n"
        f"bot_user_id = {int(data['bot_user_id'])}\n"
        f"private_key_path = {toml_quote(str(Path(data['private_key_path']).resolve()))}\n"
    )
    atomic_write(path, text.encode(), 0o600)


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


def external_path(name: str, path_value: str | None = None) -> str | None:
    path_value = path_value if path_value is not None else os.environ.get("PATH", os.defpath)
    shim = str(shim_dir())
    clean = os.pathsep.join(part for part in path_value.split(os.pathsep) if os.path.realpath(part or ".") != os.path.realpath(shim))
    return shutil.which(name, path=clean)


def token_cli(real_gh: str, args: list[str], *, capture: bool = True) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    # gh-token itself signs an App JWT; do not let an inherited personal token affect
    # its behavior or leak into child processes.
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_HOST"):
        env.pop(key, None)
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
        raise AgentRunError("GitHub CLI extension `gh token` is unavailable; install it with `gh extension install Link-/gh-token`.")
    return (result.stdout or "").strip().splitlines()[0] if result.stdout else "unknown version"


def parse_expiry(value: str) -> float:
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except (ValueError, TypeError) as exc:
        raise AgentRunError("gh-token returned an invalid token expiration time") from exc


def generate_token(cfg: dict[str, Any], real_gh: str) -> dict[str, Any]:
    result = token_cli(
        real_gh,
        [
            "generate",
            "--key",
            cfg["private_key_path"],
            "--app-id",
            str(cfg["github_app_id"]),
            "--installation-id",
            str(cfg["installation_id"]),
        ],
    )
    if result.returncode != 0:
        # Suppress extension output: errors can include sensitive material in future
        # versions, and a failed App auth must never fall back to another credential.
        raise AgentRunError("GitHub App token generation failed; check the App ID, installation ID, PEM key, and gh-token extension version.")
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


def get_token(cfg: dict[str, Any], *, force_refresh: bool = False, real_gh: str | None = None) -> dict[str, Any]:
    real_gh = real_gh or external_path("gh")
    if not real_gh:
        raise AgentRunError("GitHub CLI (`gh`) is required")
    # Fail early with a clear message if the preferred extension is not available.
    extension_version(real_gh)
    directory = cache_dir()
    ensure_private_dir(directory)
    cache_path = directory / "installation-token.json"
    lock_path = directory / "installation-token.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        cached = read_cache(cache_path)
        now = time.time()
        if not force_refresh and cached and float(cached["expires_at"]) > now + REFRESH_MARGIN:
            return cached
        fresh = generate_token(cfg, real_gh)
        if fresh["expires_at"] <= now + 60:
            raise AgentRunError("gh-token returned a token that is already expired or too close to expiration")
        atomic_write(cache_path, json.dumps(fresh, separators=(",", ":")).encode(), 0o600)
        return fresh
    finally:
        os.close(fd)


def filtered_inherited_git_config(source: dict[str, str]) -> list[tuple[str, str]]:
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
        norm = key.lower()
        if norm.startswith("credential.") or norm.startswith("url.") and norm.endswith((".insteadof", ".pushinsteadof")):
            continue
        if norm == "http.extraheader" or norm.startswith("http.") and norm.endswith(".extraheader"):
            continue
        if norm in {"user.name", "user.email", "user.signingkey", "commit.gpgsign", "gpg.format"}:
            continue
        retained.append((key, value))
    return retained


def config_snapshot(scope: str, source: dict[str, str]) -> Path:
    """Make a private, filtered snapshot of system/global Git settings.

    Git has no environment-only way to remove global URL rewrites or HTTP auth
    headers. Snapshotting the effective config lets this session drop those and
    inherited credential helpers without touching the user's actual config.
    """
    git = external_path("git", source.get("PATH"))
    if not git:
        raise AgentRunError("Git is required for session configuration")
    query_env = source.copy()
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
        # Git exits 128 when its default system/global config file does not exist.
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
        if norm.startswith("credential."):
            continue
        if norm.startswith("url.") and norm.endswith((".insteadof", ".pushinsteadof")):
            continue
        if norm == "http.extraheader" or norm.startswith("http.") and norm.endswith(".extraheader"):
            continue
        if norm.startswith("include.") or norm.startswith("includeif."):
            continue
        if norm in {"user.name", "user.email", "user.signingkey", "commit.gpgsign", "gpg.format"}:
            continue
        entries.append((name, content))
    encoded = scope.encode() + b"\0" + b"\0".join(key.encode() + b"\n" + value.encode() for key, value in entries)
    digest = hashlib.sha256(encoded).hexdigest()
    directory = cache_dir() / "git-config"
    ensure_private_dir(directory)
    path = directory / f"{scope[2:]}-{digest}.config"
    if not path.exists():
        fd, temp_name = tempfile.mkstemp(prefix=".gitconfig.", dir=directory)
        os.close(fd)
        temp_path = Path(temp_name)
        try:
            for key, value in entries:
                write = subprocess.run([git, "config", "--file", str(temp_path), "--add", key, value], capture_output=True, check=False)
                if write.returncode != 0:
                    raise AgentRunError("cannot build filtered Git config for the agent session")
            temp_path.chmod(0o600)
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)
    else:
        path.chmod(0o600)
    return path


def validate_local_github_rewrites(source: dict[str, str]) -> None:
    git = external_path("git", source.get("PATH"))
    if not git:
        return
    query_env = source.copy()
    query_env.pop("GIT_CONFIG_PARAMETERS", None)
    try:
        count = int(query_env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    for index in range(max(0, min(count, 10000))):
        query_env.pop(f"GIT_CONFIG_KEY_{index}", None)
        query_env.pop(f"GIT_CONFIG_VALUE_{index}", None)
    query_env.pop("GIT_CONFIG_COUNT", None)
    result = subprocess.run([git, "config", "--local", "--null", "--get-regexp", r"^url\..*\.(insteadof|pushinsteadof)$"], env=query_env, capture_output=True, check=False)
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
            raise AgentRunError("repository-local GitHub URL rewrite conflicts with the agent session; adjust that url.*.insteadOf rule before launching")


def reject_embedded_github_credentials(source: dict[str, str]) -> None:
    git = external_path("git", source.get("PATH"))
    if not git:
        return
    result = subprocess.run([git, "config", "--local", "--null", "--get-regexp", r"^remote\..*\.(url|pushurl)$"], env=source, capture_output=True, check=False)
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


def session_env(cfg: dict[str, Any], *, source: dict[str, str] | None = None, real_gh: str | None = None) -> dict[str, str]:
    original = dict(os.environ if source is None else source)
    env = original.copy()
    for key in list(env):
        if key.startswith("GIT_CONFIG_KEY_") or key.startswith("GIT_CONFIG_VALUE_"):
            env.pop(key, None)
    env.pop("GIT_CONFIG_PARAMETERS", None)
    retained = filtered_inherited_git_config(original)
    git = external_path("git", original.get("PATH"))
    if git:
        env["GIT_CONFIG_GLOBAL"] = str(config_snapshot("--global", original))
        env["GIT_CONFIG_SYSTEM"] = str(config_snapshot("--system", original))

    credential = str(shim_dir() / "agent-git-credential")
    helper = "!" + shlex.quote(credential)
    config = retained + [
        # Reset every inherited helper list before adding the scoped GitHub helper.
        ("credential.helper", ""),
        ("credential.https://github.com.helper", ""),
        ("credential.https://github.com.helper", helper),
        ("http.extraheader", ""),
        ("http.https://github.com/.extraheader", ""),
        ("url.https://github.com/.insteadOf", "git@github.com:"),
        ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
        ("user.name", f"{cfg['app_slug']}[bot]"),
        ("user.email", f"{cfg['bot_user_id']}+{cfg['app_slug']}[bot]@users.noreply.github.com"),
        ("commit.gpgsign", "false"),
    ]
    env["GIT_CONFIG_COUNT"] = str(len(config))
    for index, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value

    env["GIT_AUTHOR_NAME"] = f"{cfg['app_slug']}[bot]"
    env["GIT_AUTHOR_EMAIL"] = f"{cfg['bot_user_id']}+{cfg['app_slug']}[bot]@users.noreply.github.com"
    env["GIT_COMMITTER_NAME"] = env["GIT_AUTHOR_NAME"]
    env["GIT_COMMITTER_EMAIL"] = env["GIT_AUTHOR_EMAIL"]
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("GIT_ASKPASS", None)
    env.pop("SSH_ASKPASS", None)

    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_HOST"):
        env.pop(key, None)
    chosen_gh = real_gh or external_path("gh", original.get("PATH"))
    if chosen_gh:
        env["AGENT_RUN_REAL_GH"] = os.path.realpath(chosen_gh)
    env["AGENT_RUN_SESSION"] = "1"
    shim_path = str(shim_dir())
    path_parts = [p for p in env.get("PATH", os.defpath).split(os.pathsep) if os.path.realpath(p or ".") != os.path.realpath(shim_path)]
    env["PATH"] = os.pathsep.join([shim_path, *path_parts])
    return env


def gh_main(argv: list[str]) -> int:
    if os.environ.get("AGENT_RUN_SESSION") != "1":
        print("agent-run gh shim was invoked outside an agent session", file=sys.stderr)
        return 2
    real_gh = os.environ.get("AGENT_RUN_REAL_GH")
    if not real_gh or not Path(real_gh).is_file():
        print("agent-run cannot locate the real GitHub CLI", file=sys.stderr)
        return 127
    try:
        cfg = parse_toml(config_path())
        token = get_token(cfg, real_gh=real_gh)["token"]
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return 1
    env = os.environ.copy()
    env.pop("GITHUB_TOKEN", None)
    env.pop("GH_ENTERPRISE_TOKEN", None)
    env["GH_TOKEN"] = token
    try:
        os.execve(real_gh, [real_gh, *argv], env)
    except OSError as exc:
        print(f"agent-run: cannot execute GitHub CLI: {exc}", file=sys.stderr)
        return 127
    return 127


def credential_main(argv: list[str]) -> int:
    operation = argv[0] if argv else "get"
    # Git sends the requested protocol/host on stdin. Git may also ask to store or
    # erase a credential; this helper is deliberately non-persistent.
    fields: dict[str, str] = {}
    for line in sys.stdin:
        line = line.rstrip("\r\n")
        if not line:
            break
        if "=" in line:
            key, value = line.split("=", 1)
            fields[key] = value
    if operation in {"store", "erase"}:
        return 0
    if operation != "get":
        return 0
    if fields.get("protocol") != "https" or fields.get("host", "").lower() != "github.com":
        return 1
    try:
        cfg = parse_toml(config_path())
        token = get_token(cfg)["token"]
    except AgentRunError as exc:
        print(f"agent-run credential helper: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(f"username=x-access-token\npassword={token}\n\n")
    return 0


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


def setup() -> int:
    existing: dict[str, Any] = {}
    if config_path().exists():
        try:
            import tomllib
            existing = tomllib.loads(config_path().read_text())
        except Exception:
            print(f"Existing configuration at {config_path()} is invalid; fix or remove it before setup.", file=sys.stderr)
            return 1
    if all(key in existing for key in REQUIRED_CONFIG):
        try:
            cfg = parse_toml(config_path())
            print(f"agent-run is already configured at {config_path()} ({cfg['app_slug']}[bot]).")
            return 0
        except AgentRunError:
            pass

    real_gh = external_path("gh")
    if not real_gh:
        print("GitHub CLI (`gh`) is required. Install it, then rerun `agent-run setup`.", file=sys.stderr)
        return 1
    try:
        print(f"Using {extension_version(real_gh)}.")
    except AgentRunError as exc:
        print(f"{exc}\nInstall it with: gh extension install Link-/gh-token", file=sys.stderr)
        return 1

    app_value = existing.get("github_app_id") or os.environ.get("GITHUB_APP_ID") or os.environ.get("GH_APP_ID")
    while True:
        if not app_value:
            app_value = prompt_value("GitHub App ID")
        try:
            app_id = int(app_value)
            if app_id <= 0:
                raise ValueError()
            break
        except ValueError:
            print("Enter a positive numeric App ID.")
            app_value = ""

    key_value = existing.get("private_key_path") or os.environ.get("GITHUB_APP_PRIVATE_KEY_PATH") or ""
    default_key = str(discover_key_path() or "")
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
        if isinstance(slug, str) and re.fullmatch(r"[a-zA-Z0-9-]+", slug):
            print(f"App key verified for {slug}, but this App has no installations. Install it at https://github.com/apps/{slug}/installations/new and rerun `agent-run setup`.", file=sys.stderr)
        else:
            print("No installations were returned for this App. Verify the App ID/key and install the App on an account, then rerun setup.", file=sys.stderr)
        return 1
    chosen_id = existing.get("installation_id") or os.environ.get("GITHUB_APP_INSTALLATION_ID")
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
    app_slug = existing.get("app_slug") or chosen.get("app_slug")
    while not isinstance(app_slug, str) or not re.fullmatch(r"[a-zA-Z0-9-]+", app_slug):
        app_slug = prompt_value("GitHub App slug")
    user_id = existing.get("bot_user_id") or os.environ.get("GITHUB_APP_BOT_USER_ID")
    if not user_id:
        bot = public_api_json(f"/users/{app_slug}[bot]")
        if bot and isinstance(bot.get("id"), int):
            user_id = bot["id"]
    if not user_id:
        user_id = prompt_value(f"Numeric GitHub user ID for {app_slug}[bot]")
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

    data = {
        "github_app_id": app_id,
        "app_slug": str(app_slug),
        "installation_id": installation_id,
        "bot_user_id": user_id,
        "private_key_path": str(key_path),
    }
    try:
        # Validate App authentication before replacing a prior config file.
        token = get_token(data, force_refresh=True, real_gh=real_gh)
        write_config(data)
        create_shims()
    except (AgentRunError, KeyError, ValueError) as exc:
        print(f"Setup could not verify GitHub App authentication: {exc}", file=sys.stderr)
        return 1
    expires = dt.datetime.fromtimestamp(token["expires_at"], dt.timezone.utc).isoformat(timespec="minutes")
    print(f"Configured {data['app_slug']}[bot]; token authentication succeeded (expires {expires}).")
    print(f"Configuration: {config_path()}")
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


def run_command(argv: list[str]) -> int:
    if not argv:
        print("Usage: agent-run <command> [arguments...]\n       agent-run setup\n       agent-run doctor", file=sys.stderr)
        return 2
    try:
        cfg = parse_toml(config_path())
        create_shims()
        validate_local_github_rewrites(os.environ)
        reject_embedded_github_credentials(os.environ)
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        return 1
    real_gh = external_path("gh")
    env = session_env(cfg, real_gh=real_gh)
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


def real_gh_api(real_gh: str, token: str, endpoint: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in ("GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_HOST"):
        env.pop(key, None)
    env["GH_TOKEN"] = token
    return subprocess.run([real_gh, "api", endpoint], env=env, text=True, capture_output=True, check=False)


def current_repository() -> tuple[str, str] | None:
    try:
        raw = subprocess.run(["git", "remote", "get-url", "origin"], text=True, capture_output=True, check=False).stdout.strip()
    except OSError:
        return None
    if not raw:
        return None
    # Strip any accidental URL userinfo before parsing. SSH remotes are also accepted.
    raw = re.sub(r"^[^/@:]+:[^@]+@", "", raw)
    patterns = (
        r"^(?:https?|ssh)://(?:[^@/]+@)?github\.com/([^/]+)/([^/#]+?)(?:\.git)?/?$",
        r"^git@github\.com:([^/]+)/([^/#]+?)(?:\.git)?/?$",
    )
    for pattern in patterns:
        match = re.match(pattern, raw, re.IGNORECASE)
        if match:
            return match.group(1), match.group(2)
    return None


def doctor() -> int:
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
    report("git", bool(git), subprocess.run([git, "--version"], text=True, capture_output=True).stdout.strip() if git else "not found")
    report("gh", bool(gh), subprocess.run([gh, "--version"], text=True, capture_output=True).stdout.splitlines()[0] if gh else "not found")
    for command in ("codex", "claude", "opencode"):
        found = external_path(command)
        version = "not installed"
        if found:
            result = subprocess.run([found, "--version"], text=True, capture_output=True, timeout=5, check=False)
            version = (result.stdout or result.stderr).splitlines()[0] if (result.stdout or result.stderr) else "installed"
        report(command, bool(found), version)

    if not config_path().is_file():
        report("configuration", False, f"missing; run `agent-run setup` ({config_path()})")
        report("configuration permissions", False, "configuration file not created")
        report("private key", False, "not configured")
        try:
            version = extension_version(gh) if gh else ""
            report("gh-token", bool(version), version or "install with `gh extension install Link-/gh-token`")
        except AgentRunError as exc:
            report("gh-token", False, str(exc))
        report("App authentication", False, "not configured")
        report("App permissions", False, "not configured")
        report("accessible repositories", False, "not configured")
        report("token cache permissions", False, "token cache not created")
        report("Git author/committer", False, "not configured")
        report("Git credential helper", False, "not configured")
        report("commit signing override", False, "not configured")
        report("current repository", False, "not checked")
        report("GitHub Git access", False, "not checked")
        report("Token renewal", False, "not configured")
        report_shim()
        return 1
    try:
        cfg = parse_toml(config_path())
        report("configuration", True, str(config_path()))
        cfg_file_mode = stat.S_IMODE(config_path().stat().st_mode)
        cfg_dir_mode = stat.S_IMODE(config_dir().stat().st_mode)
        config_permissions_ok = cfg_file_mode & 0o077 == 0 and cfg_dir_mode & 0o077 == 0
        report("configuration permissions", config_permissions_ok, f"directory {cfg_dir_mode:04o}, file {cfg_file_mode:04o}")
    except AgentRunError as exc:
        report("configuration", False, str(exc).splitlines()[0])
        report("configuration permissions", False, "configuration did not validate")
        report("private key", False, str(exc).splitlines()[0])
        try:
            version = extension_version(gh) if gh else ""
            report("gh-token", bool(version), version or "install with `gh extension install Link-/gh-token`")
        except AgentRunError as ext_exc:
            report("gh-token", False, str(ext_exc))
        report("installation authentication", False, "configuration must validate first")
        report("App permissions", False, "unavailable until configuration is valid")
        report("accessible repositories", False, "unavailable until configuration is valid")
        report("token cache permissions", False, "unavailable until configuration is valid")
        report("Git author/committer", False, "configuration must validate first")
        report("Git credential helper", False, "configuration must validate first")
        report("commit signing override", False, "configuration must validate first")
        report("current repository", False, "not checked")
        report("GitHub Git access", False, "not checked")
        report("Token renewal", False, "not verified")
        report_shim()
        return 1

    key = Path(cfg["private_key_path"])
    key_mode = stat.S_IMODE(key.stat().st_mode)
    report("private key", key_mode & 0o077 == 0, f"exists; mode {key_mode:04o}" + ("" if key_mode & 0o077 == 0 else " (run setup to restrict permissions)"))
    try:
        version = extension_version(gh) if gh else ""
        report("gh-token", bool(version), version or "install with `gh extension install Link-/gh-token`")
    except AgentRunError as exc:
        version = ""
        report("gh-token", False, str(exc))

    auth_data: dict[str, Any] | None = None
    if gh and version:
        try:
            auth_data = get_token(cfg, force_refresh=True, real_gh=gh)
            expiry = dt.datetime.fromtimestamp(auth_data["expires_at"], dt.timezone.utc).isoformat(timespec="minutes")
            report("installation authentication", True, f"valid; expires {expiry}")
            cache_file = cache_dir() / "installation-token.json"
            lock_file = cache_dir() / "installation-token.lock"
            cache_dir_mode = stat.S_IMODE(cache_dir().stat().st_mode)
            cache_file_mode = stat.S_IMODE(cache_file.stat().st_mode)
            lock_file_mode = stat.S_IMODE(lock_file.stat().st_mode)
            cache_permissions_ok = cache_dir_mode & 0o077 == 0 and cache_file_mode & 0o077 == 0 and lock_file_mode & 0o077 == 0
            report("token cache permissions", cache_permissions_ok, f"directory {cache_dir_mode:04o}, cache {cache_file_mode:04o}, lock {lock_file_mode:04o}")
            permissions = auth_data.get("permissions") or {}
            if permissions:
                values = ", ".join(f"{k}: {v}" for k, v in sorted(permissions.items()))
                report("App permissions", True, values)
            else:
                report("App permissions", False, "not returned by gh-token")
            repos = real_gh_api(gh, auth_data["token"], "/installation/repositories?per_page=1")
            if repos.returncode == 0:
                payload = json.loads(repos.stdout)
                report("accessible repositories", True, f"{int(payload.get('total_count', 0))} repository/repositories")
            else:
                report("accessible repositories", False, "installation token could not list repositories; check Metadata permission")
        except (AgentRunError, subprocess.SubprocessError, OSError, json.JSONDecodeError) as exc:
            report("installation authentication", False, str(exc))
            report("App permissions", False, "unavailable until authentication succeeds")
            report("accessible repositories", False, "unavailable until authentication succeeds")
    else:
        report("installation authentication", False, "gh or gh-token is unavailable")
        report("App permissions", False, "unavailable")
        report("accessible repositories", False, "unavailable")

    try:
        create_shims()
        env = session_env(cfg, real_gh=gh)
        shims = [p for p in env["PATH"].split(os.pathsep) if os.path.realpath(p) == os.path.realpath(shim_dir())]
        resolved = shutil.which("gh", path=env["PATH"])
        shim_ok = bool(shims and resolved and Path(resolved).resolve() == launcher_path().resolve())
        report("GitHub CLI shim", shim_ok, str(resolved) if resolved else "not found")
        author = subprocess.run([git or "git", "var", "GIT_AUTHOR_IDENT"], env=env, text=True, capture_output=True, check=False)
        committer = subprocess.run([git or "git", "var", "GIT_COMMITTER_IDENT"], env=env, text=True, capture_output=True, check=False)
        expected_email = f"{cfg['bot_user_id']}+{cfg['app_slug']}[bot]@users.noreply.github.com"
        identities_ok = author.returncode == 0 and committer.returncode == 0 and expected_email in author.stdout and expected_email in committer.stdout
        report("Git author/committer", identities_ok, f"{author.stdout.strip()} / {committer.stdout.strip()}" if identities_ok else "could not verify effective bot identity")
        helper = subprocess.run([git or "git", "config", "--get-all", "credential.https://github.com.helper"], env=env, text=True, capture_output=True, check=False)
        helper_ok = helper.returncode == 0 and str(shim_dir() / "agent-git-credential") in helper.stdout
        report("Git credential helper", helper_ok, "configured for https://github.com only" if helper_ok else "not configured")
        signing = subprocess.run([git or "git", "config", "--bool", "commit.gpgsign"], env=env, text=True, capture_output=True, check=False)
        report("commit signing override", signing.stdout.strip() == "false", "disabled inside agent session" if signing.stdout.strip() == "false" else "could not disable inherited signing")
    except (AgentRunError, OSError) as exc:
        report("session configuration", False, str(exc))
        env = None

    repo = current_repository()
    if repo and gh and auth_data:
        owner, name = repo
        result = real_gh_api(gh, auth_data["token"], f"repos/{owner}/{name}")
        report("current repository", result.returncode == 0, f"{owner}/{name} is accessible" if result.returncode == 0 else f"{owner}/{name} is not accessible to this installation")
        if result.returncode == 0 and env:
            raw_remote = subprocess.run([git or "git", "config", "--get", "remote.origin.url"], text=True, capture_output=True, check=False).stdout.strip()
            has_userinfo = bool(re.match(r"^https?://[^/]*@github\.com/", raw_remote, re.IGNORECASE))
            if has_userinfo:
                report("GitHub Git access", False, "origin has embedded URL credentials; remove them before testing Git access")
            else:
                git_access = subprocess.run([git or "git", "ls-remote", "origin"], env=env, text=True, capture_output=True, check=False)
                report("GitHub Git access", git_access.returncode == 0, "read-only ls-remote succeeded via the App helper" if git_access.returncode == 0 else "read-only ls-remote failed via the App helper")
    elif repo:
        report("current repository", False, "could not check without installation authentication")
        report("GitHub Git access", False, "could not check without installation authentication")
    else:
        report("current repository", True, "not in a GitHub repository; skipped")
        report("GitHub Git access", True, "not in a GitHub repository; skipped")

    print("Token renewal: refreshes under 5 minutes remaining; doctor forced and verified a fresh token." if auth_data else "Token renewal: not verified")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    invoked = os.environ.get("AGENT_RUN_INVOKED_AS", Path(sys.argv[0]).name)
    if invoked == "gh":
        return gh_main(argv)
    if invoked == "agent-git-credential":
        return credential_main(argv)
    if argv and argv[0] in {"--version", "-V"}:
        print(f"agent-run {VERSION}")
        return 0
    if argv and argv[0] in {"--help", "-h", "help"}:
        print("Usage: agent-run <command> [arguments...]\n       agent-run setup\n       agent-run doctor")
        return 0
    if argv and argv[0] == "setup":
        return setup()
    if argv and argv[0] == "doctor":
        return doctor()
    return run_command(argv)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except EOFError:
        print("agent-run setup requires interactive input; run it from a terminal or provide the documented environment variables.", file=sys.stderr)
        raise SystemExit(1)
    except AgentRunError as exc:
        print(f"agent-run: {exc}", file=sys.stderr)
        raise SystemExit(1)
