import importlib.util
import io
import json
import multiprocessing
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


SOURCE = Path(__file__).resolve().parents[1] / "agent_run.py"
SPEC = importlib.util.spec_from_file_location("agent_run", SOURCE)
agent_run = importlib.util.module_from_spec(SPEC)
sys.modules["agent_run"] = agent_run
SPEC.loader.exec_module(agent_run)


def _resolve_launcher() -> Path:
    override = os.environ.get("AGENT_RUN_LAUNCHER")
    if override:
        return Path(override).expanduser().resolve()
    repo_launcher = SOURCE.parent / "bin" / "agent-run"
    if repo_launcher.is_file():
        return repo_launcher.resolve()
    return (Path.home() / ".local" / "bin" / "agent-run").resolve()


def _concurrent_token_worker(cache_home, fake_gh, app_id, inst_id, token_val, counter, result_queue):
    os.environ["XDG_CACHE_HOME"] = cache_home

    def fake_generate(cfg, real_gh):
        with open(counter, "a") as stream:
            stream.write(f"mint:{app_id}:{inst_id}\n")
        time.sleep(0.12)
        return {
            "token": token_val,
            "expires_at": time.time() + 3600,
            "permissions": {"contents": "write", "pull_requests": "write"},
        }

    agent_run.generate_token = fake_generate
    cfg = {
        "github_app_id": app_id,
        "app_slug": f"app-{app_id}",
        "installation_id": inst_id,
        "bot_user_id": app_id * 10,
        "private_key_path": "/dev/null",
    }
    result_queue.put(agent_run.get_token(cfg, real_gh=fake_gh)["token"])


def _concurrent_state_worker(state_home, repo_common, git_dir, branch, profile_name):
    os.environ["XDG_STATE_HOME"] = state_home
    ctx = agent_run.GitContext(
        repo_common_dir=repo_common,
        git_dir=git_dir,
        worktree_path=git_dir,
        branch=branch,
        github_repo="owner/repo",
    )
    prof = agent_run.Profile(
        name=profile_name,
        github_app_id=111,
        app_slug=profile_name,
        installation_id=222,
        bot_user_id=333,
        private_key_path="/dev/null",
    )
    agent_run.bind_author(ctx, prof)


def _write_mock_gh(path: Path, state_file: Path) -> None:
    """Create a deterministic fake `gh` executable driven by a JSON fixture file."""
    script = f"""#!/usr/bin/env python3
import json, os, sys, urllib.parse
from pathlib import Path

STATE = Path({str(state_file)!r})
cfg = json.loads(STATE.read_text()) if STATE.exists() else {{}}
args = sys.argv[1:]
log_path = cfg.get("log_path")
if log_path:
    entry = {{
        "args": args,
        "gh_token": os.environ.get("GH_TOKEN"),
        "github_token": os.environ.get("GITHUB_TOKEN"),
        "gh_config_dir": os.environ.get("GH_CONFIG_DIR"),
        "stdin": sys.stdin.read() if ("--input" in args and "-" in args) or any(a.endswith("@-") for a in args) else None,
    }}
    with open(log_path, "a") as fh:
        fh.write(json.dumps(entry) + "\\n")

if len(args) >= 1 and args[0] == "--version":
    if cfg.get("fail_gh_version"):
        sys.exit(1)
    print("gh version 2.108.0 (mock)")
    sys.exit(0)

# Simulate personal hosts.yml fallback if GH_CONFIG_DIR is NOT isolated and GH_TOKEN is missing
if not os.environ.get("GH_TOKEN") and not (len(args) >= 1 and args[0] == "token"):
    if os.environ.get("GH_CONFIG_DIR"):
        gh_cfg_dir = Path(os.environ["GH_CONFIG_DIR"])
    elif os.environ.get("XDG_CONFIG_HOME"):
        gh_cfg_dir = Path(os.environ["XDG_CONFIG_HOME"]) / "gh"
    else:
        gh_cfg_dir = Path.home() / ".config" / "gh"
    if (gh_cfg_dir / "hosts.yml").exists():
        print("LEAKED_PERSONAL_HOSTS_YML")
        sys.exit(0)
    print("To get started with GitHub CLI, please run: gh auth login", file=sys.stderr)
    sys.exit(4)

if len(args) >= 2 and args[0] == "token" and args[1] == "--version":
    print("gh-token version test")
    sys.exit(0)

if len(args) >= 2 and args[0] == "token" and args[1] == "installations":
    app_id = args[args.index("--app-id") + 1] if "--app-id" in args else ""
    installs = cfg.get("installations", {{}}).get(str(app_id), [])
    print(json.dumps(installs))
    sys.exit(0)

if len(args) >= 2 and args[0] == "token" and args[1] == "generate":
    app_id = args[args.index("--app-id") + 1] if "--app-id" in args else ""
    inst_id = args[args.index("--installation-id") + 1] if "--installation-id" in args else ""
    if cfg.get("fail_token_for") and str(app_id) in cfg["fail_token_for"]:
        print("sensitive-error-token-secret", file=sys.stderr)
        sys.exit(1)
    key = f"{{app_id}}:{{inst_id}}"
    tokens = cfg.get("tokens", {{}})
    item = tokens.get(key) or {{
        "token": f"ghs_mock_{{app_id}}_{{inst_id}}",
        "expires_at": "2099-01-01T00:00:00Z",
        "permissions": {{"contents": "write", "pull_requests": "write", "metadata": "read"}},
    }}
    print(json.dumps(item))
    sys.exit(0)

if len(args) >= 2 and args[0] == "api":
    endpoint = None
    for idx, tok in enumerate(args[1:], 1):
        if tok == "--":
            if idx + 1 < len(args):
                endpoint = args[idx + 1]
            break
        if tok in {{"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input", "-H", "--header", "--hostname", "--jq", "-q", "--template", "-t", "--cache", "--preview", "-p"}}:
            continue
        prev = args[idx - 1]
        if prev in {{"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input", "-H", "--header", "--hostname", "--jq", "-q", "--template", "-t", "--cache", "--preview", "-p"}}:
            continue
        if tok.startswith("-"):
            continue
        endpoint = tok
        break
    if endpoint and endpoint.lstrip("/").startswith("graphql"):
        if "graphql_response" in cfg:
            print(json.dumps(cfg["graphql_response"]))
            sys.exit(0)
        print(json.dumps({{"data": {{"repository": {{"pullRequest": {{"reviewDecision": cfg.get("review_decision")}}}}}}}}))
        sys.exit(0)
    api_map = cfg.get("api", {{}})
    if endpoint in api_map or urllib.parse.unquote(endpoint or "") in api_map:
        resp = api_map.get(endpoint) or api_map[urllib.parse.unquote(endpoint)]
        code = resp.get("code", 0)
        if resp.get("stdout") is not None:
            print(json.dumps(resp["stdout"]) if not isinstance(resp["stdout"], str) else resp["stdout"])
        if resp.get("stderr"):
            print(resp["stderr"], file=sys.stderr)
        sys.exit(code)
    print(f"unmocked endpoint: {{endpoint}}", file=sys.stderr)
    sys.exit(1)

if len(args) >= 2 and args[0] == "pr" and args[1] == "create":
    if "--help" in args or "-h" in args:
        print("gh pr create help")
        sys.exit(0)
    print(cfg.get("pr_create_url", "https://github.com/mikadore/ingrid_soc/pull/42"))
    sys.exit(0)

if len(args) >= 2 and args[0] == "pr" and args[1] == "review":
    if "--help" in args or "-h" in args:
        print("gh pr review help")
        sys.exit(0)
    print(f"REVIEW_SUBMITTED token={{os.environ.get('GH_TOKEN')}}")
    sys.exit(0)

print(f"PASSTHROUGH {{args}}")
sys.exit(0)
"""
    path.write_text(script)
    path.chmod(0o700)


class AgentRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cfg_home = self.root / "config"
        self.cache_home = self.root / "cache"
        self.state_home = self.root / "state"
        self.data_home = self.root / "data"
        self.cfg_dir = self.cfg_home / "agent-run"
        self.cfg_dir.mkdir(parents=True)
        # Mirror repo implementation inside isolated temp XDG_DATA_HOME (NEVER touch live ~/.local/share!)
        self.isolated_data_pkg = self.data_home / "agent-run"
        self.isolated_data_pkg.mkdir(parents=True)
        (self.isolated_data_pkg / "agent_run.py").symlink_to(SOURCE)

        self.launcher = _resolve_launcher()

        self.key = self.root / "opencode-private.pem"
        self.key.write_text("test key fixture 1; never used for signing")
        self.key.chmod(0o600)

        self.key2 = self.root / "codex-private.pem"
        self.key2.write_text("test key fixture 2; never used for signing")
        self.key2.chmod(0o600)

        self.key3 = self.root / "claude-private.pem"
        self.key3.write_text("test key fixture 3; never used for signing")
        self.key3.chmod(0o600)

        self.config = self.cfg_dir / "config.toml"
        self.gh_state_file = self.root / "mock-gh-state.json"
        self.gh_log_file = self.root / "mock-gh-log.jsonl"
        self.fake_gh = self.root / "gh"
        _write_mock_gh(self.fake_gh, self.gh_state_file)
        self.set_gh_mock({})

        self.fake_home = self.root / "home"
        self.fake_home.mkdir()
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.fake_home),
                "XDG_CONFIG_HOME": str(self.cfg_home),
                "XDG_CACHE_HOME": str(self.cache_home),
                "XDG_STATE_HOME": str(self.state_home),
                "XDG_DATA_HOME": str(self.data_home),
                "AGENT_RUN_LAUNCHER": str(self.launcher),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            clear=False,
        )
        self.env_patch.start()
        for k in (
            "AGENT_RUN_SESSION",
            "AGENT_RUN_MODE",
            "AGENT_RUN_PROFILE",
            "AGENT_RUN_REVIEW_PROFILE",
            "AGENT_RUN_REVIEW_REPO",
            "AGENT_RUN_REVIEW_PR",
            "AGENT_RUN_HARNESS",
            "AGENT_RUN_MODEL",
            "AGENT_RUN_REAL_GH",
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GH_ENTERPRISE_TOKEN",
            "GH_HOST",
            "GH_CONFIG_DIR",
        ):
            os.environ.pop(k, None)
        self.write_config()

    def tearDown(self):
        self.env_patch.stop()
        self.temp.cleanup()

    def set_gh_mock(self, payload: dict):
        data = dict(payload)
        data.setdefault("log_path", str(self.gh_log_file))
        self.gh_state_file.write_text(json.dumps(data))

    def read_gh_log(self) -> list[dict]:
        if not self.gh_log_file.exists():
            return []
        return [json.loads(line) for line in self.gh_log_file.read_text().splitlines() if line.strip()]

    def write_config(self, **overrides):
        values = {
            "github_app_id": 12345,
            "app_slug": "sample-agent",
            "installation_id": 67890,
            "bot_user_id": 54321,
            "private_key_path": str(self.key),
        }
        values.update(overrides)
        agent_run.write_config(values)

    def write_v2_config(self, *, default_profile="opencode", include_third=False, include_alias=False):
        profiles = {
            "opencode": agent_run.Profile(
                name="opencode",
                github_app_id=111111,
                app_slug="mikadore-opencode",
                installation_id=11111101,
                bot_user_id=364517690,
                private_key_path=str(self.key),
            ),
            "codex-rev": agent_run.Profile(
                name="codex-rev",
                github_app_id=222222,
                app_slug="mikadore-codex",
                installation_id=22222202,
                bot_user_id=400000002,
                private_key_path=str(self.key2),
            ),
        }
        if include_third:
            profiles["claude"] = agent_run.Profile(
                name="claude",
                github_app_id=333333,
                app_slug="mikadore-claude",
                installation_id=33333303,
                bot_user_id=500000003,
                private_key_path=str(self.key3),
            )
        if include_alias:
            profiles["opencode-alias"] = agent_run.Profile(
                name="opencode-alias",
                github_app_id=111111,
                app_slug="mikadore-opencode",
                installation_id=11111199,
                bot_user_id=364517690,
                private_key_path=str(self.key),
            )
        agent_run.write_app_config(
            agent_run.AppConfig(format_version=2, profiles=profiles, default_profile=default_profile)
        )

    def cli_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.fake_gh.parent}:{env.get('PATH', '')}"
        if extra:
            env.update(extra)
        return env

    def run_cli(self, args: list[str], *, cwd: Path | None = None, extra_env: dict[str, str] | None = None, stdin_text: str | None = None):
        return subprocess.run(
            [str(self.launcher), *args],
            cwd=str(cwd) if cwd else None,
            env=self.cli_env(extra_env),
            input=stdin_text,
            text=True,
            capture_output=True,
        )

    def init_git_repo(self, name: str = "repo", remote: str = "git@github.com:Mikadore/ingrid_soc.git") -> Path:
        repo = self.root / name
        subprocess.run(["git", "init", "-q", "-b", "master", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", remote], check=True)
        (repo / "README.txt").write_text("base\n")
        subprocess.run(["git", "-C", str(repo), "add", "README.txt"], check=True)
        env = os.environ.copy()
        env.update(
            {
                "GIT_AUTHOR_NAME": "Human Dev",
                "GIT_AUTHOR_EMAIL": "human@example.com",
                "GIT_COMMITTER_NAME": "Human Dev",
                "GIT_COMMITTER_EMAIL": "human@example.com",
            }
        )
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial"], env=env, check=True)
        return repo

    # ------------------------------------------------------------------
    # 1. Config parsing, legacy compatibility, validation & setup
    # ------------------------------------------------------------------

    def test_legacy_flat_config_parsing_and_validation(self):
        cfg = agent_run.parse_toml(self.config)
        self.assertEqual(cfg["github_app_id"], 12345)
        self.assertEqual(cfg["app_slug"], "sample-agent")
        self.assertEqual(cfg["private_key_path"], str(self.key.resolve()))
        app_cfg = agent_run.load_config(self.config)
        self.assertEqual(app_cfg.format_version, 1)
        self.assertEqual(app_cfg.default_profile, "sample-agent")
        self.assertIn("sample-agent", app_cfg.profiles)

        self.config.write_text('github_app_id = "bad"\n')
        with self.assertRaisesRegex(agent_run.AgentRunError, "missing"):
            agent_run.parse_toml(self.config)
        self.config.write_text(
            "github_app_id = -1\napp_slug = 'x'\ninstallation_id=1\nbot_user_id=2\nprivate_key_path='x'\n"
        )
        with self.assertRaisesRegex(agent_run.AgentRunError, "positive integer"):
            agent_run.parse_toml(self.config)

    def test_v2_multi_profile_config_validation_and_lazy_key_checks(self):
        self.write_v2_config(default_profile=None, include_third=True, include_alias=True)
        app_cfg = agent_run.load_config(self.config)
        self.assertEqual(app_cfg.format_version, 2)
        self.assertIsNone(app_cfg.default_profile)
        self.assertEqual(set(app_cfg.profiles), {"opencode", "codex-rev", "claude", "opencode-alias"})

        # Bad key permissions on unused profile (`claude`) must NOT break healthy sibling (`opencode`)
        self.key3.chmod(0o644)
        res_ok = self.run_cli(["-p", "opencode", "python3", "-c", "print('healthy')"])
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertEqual(res_ok.stdout.strip(), "healthy")

        res_bad = self.run_cli(["-p", "claude", "python3", "-c", "print('should-fail')"])
        self.assertEqual(res_bad.returncode, 1)
        self.assertIn("permissions are too open", res_bad.stderr)

        # Mixed v1 + v2 rejected
        self.config.write_text(
            "version = 2\ngithub_app_id = 1\n[profiles.a]\ngithub_app_id = 1\napp_slug='a'\n"
            "installation_id=1\nbot_user_id=1\nprivate_key_path='/tmp/x'\n"
        )
        with self.assertRaisesRegex(agent_run.AgentRunError, "mixes legacy"):
            agent_run.load_config(self.config)

        # Invalid default_profile target rejected
        self.config.write_text(
            "version = 2\ndefault_profile = 'missing'\n[profiles.a]\ngithub_app_id = 1\napp_slug='a'\n"
            f"installation_id=1\nbot_user_id=1\nprivate_key_path={json.dumps(str(self.key))}\n"
        )
        with self.assertRaisesRegex(agent_run.AgentRunError, "default_profile"):
            agent_run.load_config(self.config)

    def test_setup_upgrades_legacy_config_and_toggles_default_without_wizard(self):
        self.set_gh_mock(
            {
                "installations": {
                    "222222": [{"id": 22222202, "app_slug": "mikadore-codex", "account": {"login": "Mikadore"}}]
                }
            }
        )
        res = self.run_cli(
            ["setup", "--profile", "codex-rev"],
            extra_env={
                "GITHUB_APP_ID": "222222",
                "GITHUB_APP_PRIVATE_KEY_PATH": str(self.key2),
                "GITHUB_APP_BOT_USER_ID": "400000002",
            },
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        cfg = agent_run.load_config(self.config)
        self.assertEqual(cfg.format_version, 2)
        self.assertEqual(set(cfg.profiles), {"sample-agent", "codex-rev"})
        self.assertEqual(cfg.default_profile, "sample-agent")

        # Direct --set-default without wizard
        res_def = self.run_cli(["setup", "--profile", "codex-rev", "--set-default"])
        self.assertEqual(res_def.returncode, 0, res_def.stderr)
        self.assertEqual(agent_run.load_config(self.config).default_profile, "codex-rev")

        # Direct --clear-default without wizard
        res_clr = self.run_cli(["setup", "--clear-default"])
        self.assertEqual(res_clr.returncode, 0, res_clr.stderr)
        self.assertIsNone(agent_run.load_config(self.config).default_profile)

    def test_app_slug_discovery_uses_app_api_without_printing_jwt(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"id":12345,"slug":"sample-agent"}'
        response.__exit__.return_value = False
        generated = subprocess.CompletedProcess(["gh", "token"], 0, "jwt-fixture", "")
        with mock.patch.object(agent_run, "token_cli", return_value=generated), mock.patch.object(
            agent_run.urllib.request, "urlopen", return_value=response
        ) as urlopen:
            value = agent_run.app_metadata(str(self.fake_gh), 12345, str(self.key))
        self.assertEqual(value["slug"], "sample-agent")
        self.assertEqual(value["id"], 12345)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.github.com/app")
        self.assertIn("Bearer jwt-fixture", request.get_header("Authorization"))

    # ------------------------------------------------------------------
    # 2. Attribution separation & Git history-rewrite preservation
    # ------------------------------------------------------------------

    def test_attribution_resolution_precedence_and_clearing(self):
        self.assertEqual(agent_run.resolve_attribution(source_env={}), (None, None))
        self.assertEqual(
            agent_run.resolve_attribution(cli_harness="OpenCode", cli_model="GLM 5.3", source_env={}),
            ("OpenCode", "GLM 5.3"),
        )
        # Harness only -> never guesses a model
        self.assertEqual(
            agent_run.resolve_attribution(cli_harness="OpenCode", source_env={}),
            ("OpenCode", None),
        )
        # Model without harness -> exit 2
        with self.assertRaises(agent_run.UsageError):
            agent_run.resolve_attribution(cli_model="GLM 5.3", source_env={})

        # Inherited env: switching model keeps harness; clearing model drops model
        outer = {"AGENT_RUN_HARNESS": "OpenCode", "AGENT_RUN_MODEL": "GLM 5.3", "AGENT_RUN_MODE": "author"}
        self.assertEqual(
            agent_run.resolve_attribution(cli_model="DeepSeek V3", source_env=outer),
            ("OpenCode", "DeepSeek V3"),
        )
        self.assertEqual(
            agent_run.resolve_attribution(cli_model="", source_env=outer),
            ("OpenCode", None),
        )
        # Cross-harness switch WITHOUT --model MUST drop stale AGENT_RUN_MODEL!
        self.assertEqual(
            agent_run.resolve_attribution(cli_harness="Codex", source_env=outer),
            ("Codex", None),
        )
        # --harness "" clears both harness and model
        self.assertEqual(
            agent_run.resolve_attribution(cli_harness="", source_env=outer),
            (None, None),
        )
        # --harness "" with non-empty --model rejected
        with self.assertRaises(agent_run.UsageError):
            agent_run.resolve_attribution(cli_harness="", cli_model="GLM 5.3", source_env=outer)
        # Review mode ignores outer AGENT_RUN_MODE=author harness/model
        self.assertEqual(
            agent_run.resolve_attribution(source_env=outer, review_mode=True),
            (None, None),
        )
        self.assertEqual(
            agent_run.resolve_attribution(cli_harness="Codex", cli_model="GPT-5.4", source_env=outer, review_mode=True),
            ("Codex", "GPT-5.4"),
        )
        # Invalid chars rejected
        with self.assertRaises(agent_run.UsageError):
            agent_run.resolve_attribution(cli_harness="Bad<Name>", source_env={})

    def test_git_commit_attribution_and_author_preservation_across_rewrites(self):
        repo = self.init_git_repo("git-rewrites")
        # Set conflicting repo-local [user], [author], [committer] to verify override
        subprocess.run(["git", "-C", str(repo), "config", "--local", "user.name", "Local User"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "--local", "author.name", "Local Author"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "--local", "committer.name", "Local Committer"], check=True)
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "codex/feat"], check=True)

        ambient_leak = {
            "GIT_AUTHOR_NAME": "Ambient Leak",
            "GIT_AUTHOR_EMAIL": "leak@example.com",
            "AGENT_RUN_REVIEW_REPO": "stale/repo",
            "AGENT_RUN_REVIEW_PR": "999",
        }
        # Verify author-mode session pops stale review env vars and ambient GIT_AUTHOR_*
        chk = self.run_cli(
            [
                "--harness",
                "OpenCode",
                "--model",
                "GLM 5.3",
                "python3",
                "-c",
                "import os; print(os.environ.get('GIT_AUTHOR_NAME'), os.environ.get('AGENT_RUN_REVIEW_PR'))",
            ],
            cwd=repo,
            extra_env=ambient_leak,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertEqual(chk.stdout.strip(), "None None")

        # Commit 1 with OpenCode (GLM 5.3)
        (repo / "a.txt").write_text("glm\n")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
        c1 = self.run_cli(
            ["--harness", "OpenCode", "--model", "GLM 5.3", "git", "commit", "-q", "-m", "feat: glm"],
            cwd=repo,
            extra_env=ambient_leak,
        )
        self.assertEqual(c1.returncode, 0, c1.stderr)

        # Commit 2 with harness-only OpenCode (never guesses a model)
        (repo / "b.txt").write_text("harness-only\n")
        subprocess.run(["git", "-C", str(repo), "add", "b.txt"], check=True)
        c2 = self.run_cli(
            ["--harness", "OpenCode", "git", "commit", "-q", "-m", "feat: harness only"],
            cwd=repo,
        )
        self.assertEqual(c2.returncode, 0, c2.stderr)

        # Commit 3 with OpenCode (DeepSeek V3)
        (repo / "c.txt").write_text("deepseek\n")
        subprocess.run(["git", "-C", str(repo), "add", "c.txt"], check=True)
        c3 = self.run_cli(
            ["--harness", "OpenCode", "--model", "DeepSeek V3", "git", "commit", "-q", "-m", "feat: deepseek"],
            cwd=repo,
        )
        self.assertEqual(c3.returncode, 0, c3.stderr)

        # Amend Commit 3 under a DIFFERENT harness/model WITHOUT --reset-author -> must preserve DeepSeek V3
        (repo / "c.txt").write_text("deepseek-amended\n")
        subprocess.run(["git", "-C", str(repo), "add", "c.txt"], check=True)
        amend = self.run_cli(
            ["--harness", "Claude", "--model", "Sonnet", "git", "commit", "-q", "--amend", "--no-edit"],
            cwd=repo,
        )
        self.assertEqual(amend.returncode, 0, amend.stderr)

        # Advance master so rebase actually replays commits
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "master"], check=True)
        (repo / "up.txt").write_text("upstream\n")
        subprocess.run(["git", "-C", str(repo), "add", "up.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-q", "-m", "upstream"],
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Human Dev",
                "GIT_AUTHOR_EMAIL": "human@example.com",
                "GIT_COMMITTER_NAME": "Human Dev",
                "GIT_COMMITTER_EMAIL": "human@example.com",
            },
            check=True,
        )

        # Rebase codex/feat onto master under Codex session -> all original authors preserved!
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "codex/feat"], check=True)
        reb = self.run_cli(["--harness", "Codex", "--model", "GPT-5.4", "git", "rebase", "-q", "master"], cwd=repo)
        self.assertEqual(reb.returncode, 0, reb.stderr)

        log_lines = subprocess.run(
            ["git", "-C", str(repo), "log", "-n", "3", "--format=%s|%an|%ae|%cn|%ce"],
            text=True,
            capture_output=True,
            check=True,
        ).stdout.splitlines()
        email = "54321+sample-agent[bot]@users.noreply.github.com"
        self.assertEqual(
            log_lines,
            [
                f"feat: deepseek|OpenCode (DeepSeek V3)|{email}|sample-agent[bot]|{email}",
                f"feat: harness only|OpenCode|{email}|sample-agent[bot]|{email}",
                f"feat: glm|OpenCode (GLM 5.3)|{email}|sample-agent[bot]|{email}",
            ],
        )

        # Cherry-pick GLM commit onto new branch under Codex -> preserves OpenCode (GLM 5.3)
        glm_sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD~2"], text=True, capture_output=True, check=True
        ).stdout.strip()
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "cp-test", "master"], check=True)
        cp = self.run_cli(["--harness", "Codex", "--model", "GPT-5.4", "git", "cherry-pick", glm_sha], cwd=repo)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        cp_hdr = subprocess.run(
            ["git", "-C", str(repo), "log", "-n", "1", "--format=%an|%ae|%cn"],
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(cp_hdr, f"OpenCode (GLM 5.3)|{email}|sample-agent[bot]")

        # Legacy mode (no --harness / --model) -> <app_slug>[bot]
        (repo / "legacy.txt").write_text("legacy\n")
        subprocess.run(["git", "-C", str(repo), "add", "legacy.txt"], check=True)
        leg = self.run_cli(["git", "commit", "-q", "-m", "legacy"], cwd=repo)
        self.assertEqual(leg.returncode, 0, leg.stderr)
        leg_hdr = subprocess.run(
            ["git", "-C", str(repo), "log", "-n", "1", "--format=%an|%ae|%cn"],
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(leg_hdr, f"sample-agent[bot]|{email}|sample-agent[bot]")

    # ------------------------------------------------------------------
    # 3. Bot equality, token cache/lock isolation & GH_CONFIG_DIR
    # ------------------------------------------------------------------

    def test_bot_identity_equality_and_human_non_collision(self):
        self.write_v2_config(include_alias=True)
        cfg = agent_run.load_config(self.config)
        p_open = cfg.profiles["opencode"]
        p_alias = cfg.profiles["opencode-alias"]
        p_codex = cfg.profiles["codex-rev"]

        self.assertTrue(agent_run.profiles_same_bot(p_open, p_alias))
        self.assertFalse(agent_run.profiles_same_bot(p_open, p_codex))
        self.assertEqual(agent_run.find_alias_groups(cfg.profiles), [["opencode", "opencode-alias"]])

        # Matches bot by user_id, REST login, or GraphQL app/ prefix
        self.assertTrue(agent_run.profile_matches_github_user(p_open, 364517690, "other-name[bot]", "Bot"))
        self.assertTrue(agent_run.profile_matches_github_user(p_open, 999999, "mikadore-opencode[bot]", "Bot"))
        self.assertTrue(agent_run.profile_matches_github_user(p_open, 999999, "app/mikadore-opencode", "Bot"))
        # Does NOT falsely match a human user with login == app_slug and different user_id
        self.assertFalse(agent_run.profile_matches_github_user(p_open, 777777, "mikadore-opencode", "User"))

    def test_per_app_installation_token_cache_and_concurrent_locks(self):
        # Legacy single-file cache is ignored
        legacy_cache = agent_run.cache_dir() / "installation-token.json"
        legacy_cache.parent.mkdir(parents=True, exist_ok=True)
        legacy_cache.write_text(json.dumps({"token": "legacy-should-not-be-used", "expires_at": time.time() + 3600}))

        self.write_v2_config(include_alias=True)
        cfg = agent_run.load_config(self.config)
        p_open = cfg.profiles["opencode"]
        p_alias = cfg.profiles["opencode-alias"]  # same app_id, different installation_id
        p_codex = cfg.profiles["codex-rev"]

        tok_open = agent_run.get_token(p_open, real_gh=str(self.fake_gh))
        tok_alias = agent_run.get_token(p_alias, real_gh=str(self.fake_gh))
        tok_codex = agent_run.get_token(p_codex, real_gh=str(self.fake_gh))
        self.assertEqual(tok_open["token"], "ghs_mock_111111_11111101")
        self.assertEqual(tok_alias["token"], "ghs_mock_111111_11111199")
        self.assertEqual(tok_codex["token"], "ghs_mock_222222_22222202")
        self.assertNotEqual(tok_open["token"], tok_alias["token"])
        self.assertNotEqual(tok_open["token"], tok_codex["token"])

        c1, l1 = agent_run.token_cache_paths(p_open)
        c2, _ = agent_run.token_cache_paths(p_alias)
        self.assertNotEqual(c1, c2)
        self.assertEqual(stat.S_IMODE(c1.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(l1.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(c1.parent.stat().st_mode), 0o700)

        # Multiprocessing concurrency: 4 workers on app A mint once, 2 workers on app B mint once
        context = multiprocessing.get_context("fork")
        counter = self.root / "mint-count"
        queue = context.Queue()
        workers = [
            context.Process(
                target=_concurrent_token_worker,
                args=(str(self.cache_home), str(self.fake_gh), 901, 10, "ghs_appA", str(counter), queue),
            )
            for _ in range(4)
        ] + [
            context.Process(
                target=_concurrent_token_worker,
                args=(str(self.cache_home), str(self.fake_gh), 902, 20, "ghs_appB", str(counter), queue),
            )
            for _ in range(2)
        ]
        for w in workers:
            w.start()
        results = sorted(queue.get(timeout=10) for _ in workers)
        for w in workers:
            w.join(timeout=10)
            self.assertEqual(w.exitcode, 0)
        self.assertEqual(results, ["ghs_appA"] * 4 + ["ghs_appB"] * 2)
        self.assertEqual(sorted(counter.read_text().splitlines()), ["mint:901:10", "mint:902:20"])

    def test_expired_cache_renewed_and_token_failure_never_falls_back(self):
        cfg = agent_run.load_config(self.config).profiles["sample-agent"]
        cache_path, _ = agent_run.token_cache_paths(cfg)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({"token": "old-token", "expires_at": time.time() + 30, "permissions": {}}))
        cache_path.chmod(0o600)

        fresh = agent_run.get_token(cfg, real_gh=str(self.fake_gh))
        self.assertEqual(fresh["token"], "ghs_mock_12345_67890")

        # Token generation failure suppresses extension stderr & never uses personal GH_TOKEN or hosts.yml
        personal_gh_dir = self.cfg_home / "gh"
        personal_gh_dir.mkdir(parents=True, exist_ok=True)
        (personal_gh_dir / "hosts.yml").write_text("github.com:\n  oauth_token: personal-token-fixture\n")
        self.set_gh_mock({"fail_token_for": ["12345"]})
        cache_path.unlink()
        res = self.run_cli(
            ["gh", "api", "/user"],
            extra_env={"GH_TOKEN": "personal-fixture", "GITHUB_TOKEN": "personal-fixture"},
        )
        self.assertEqual(res.returncode, 1)
        self.assertNotIn("sensitive-error-token-secret", res.stdout + res.stderr)
        self.assertNotIn("LEAKED_PERSONAL_HOSTS_YML", res.stdout + res.stderr)
        self.assertNotIn("personal-fixture", res.stdout + res.stderr)

    def test_gh_config_dir_isolation_blocks_personal_hosts_yml(self):
        personal_gh_dir = self.cfg_home / "gh"
        personal_gh_dir.mkdir(parents=True, exist_ok=True)
        (personal_gh_dir / "hosts.yml").write_text("github.com:\n  oauth_token: personal-token-fixture\n")
        # Even invoking the mock gh binary directly inside session WITHOUT GH_TOKEN cannot see hosts.yml
        res = self.run_cli(
            ["bash", "-c", f"env -u GH_TOKEN -u GITHUB_TOKEN {self.fake_gh} api /user"],
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("LEAKED_PERSONAL_HOSTS_YML", res.stdout + res.stderr)

    def test_credential_helper_session_and_host_enforcement(self):
        # Non-github host rejected before auth
        with mock.patch.object(agent_run, "get_token") as tok_call:
            out = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO("protocol=https\nhost=evil.example\n\n")), mock.patch.object(
                sys, "stdout", out
            ):
                rc = agent_run.credential_main(["get"])
            self.assertEqual(rc, 1)
            tok_call.assert_not_called()
            self.assertEqual(out.getvalue(), "")

        # Multi-profile without default_profile outside session fails closed
        self.write_v2_config(default_profile=None)
        err = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO("protocol=https\nhost=github.com\n\n")), mock.patch.object(
            sys, "stderr", err
        ):
            rc = agent_run.credential_main(["get"])
        self.assertEqual(rc, 1)
        self.assertIn("outside an agent-run session", err.getvalue())

        # Inside session without AGENT_RUN_PROFILE fails closed
        with mock.patch.dict(os.environ, {"AGENT_RUN_SESSION": "1"}), mock.patch.object(
            sys, "stdin", io.StringIO("protocol=https\nhost=github.com\n\n")
        ), mock.patch.object(sys, "stderr", io.StringIO()):
            rc = agent_run.credential_main(["get"])
        self.assertEqual(rc, 1)

        # Inside session WITH AGENT_RUN_PROFILE emits that profile's token
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_RUN_SESSION": "1", "AGENT_RUN_PROFILE": "codex-rev"}), mock.patch.object(
            agent_run, "get_token", return_value={"token": "ghs_codex_fixture"}
        ), mock.patch.object(sys, "stdin", io.StringIO("protocol=https\nhost=github.com\n\n")), mock.patch.object(
            sys, "stdout", out
        ):
            rc = agent_run.credential_main(["get"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "username=x-access-token\npassword=ghs_codex_fixture\n\n")

    # ------------------------------------------------------------------
    # 4. Profile selection, state store, concurrent worktrees & CLI
    # ------------------------------------------------------------------

    def test_profile_selection_precedence_and_ambiguous_fail_closed(self):
        self.write_v2_config(default_profile=None)
        repo = self.init_git_repo("precedence-repo")
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "codex/p1"], check=True)

        # Ambiguous (2 profiles, no default, no binding, no -p) -> exit 2
        res = self.run_cli(["python3", "-c", "print('x')"], cwd=repo)
        self.assertEqual(res.returncode, 2)
        self.assertIn("multiple profiles configured", res.stderr)

        # Explicit -p binds branch+worktree automatically
        res1 = self.run_cli(
            ["-p", "opencode", "python3", "-c", "import os; print(os.environ['AGENT_RUN_PROFILE'])"],
            cwd=repo,
        )
        self.assertEqual(res1.returncode, 0, res1.stderr)
        self.assertEqual(res1.stdout.strip(), "opencode")

        # Subsequent call WITHOUT -p resolves bound `opencode`
        res2 = self.run_cli(
            ["python3", "-c", "import os; print(os.environ['AGENT_RUN_PROFILE'])"],
            cwd=repo,
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertEqual(res2.stdout.strip(), "opencode")

        # Explicit -p to another profile is one-off (does NOT clobber binding)
        res3 = self.run_cli(
            ["-p", "codex-rev", "python3", "-c", "import os; print(os.environ['AGENT_RUN_PROFILE'])"],
            cwd=repo,
        )
        self.assertEqual(res3.returncode, 0, res3.stderr)
        self.assertEqual(res3.stdout.strip(), "codex-rev")
        self.assertIn("for this command only", res3.stderr)

        # Binding is still `opencode`
        res4 = self.run_cli(["python3", "-c", "import os; print(os.environ['AGENT_RUN_PROFILE'])"], cwd=repo)
        self.assertEqual(res4.stdout.strip(), "opencode")

        # AGENT_RUN_PROFILE env beats persistent binding
        res5 = self.run_cli(
            ["python3", "-c", "import os; print(os.environ['AGENT_RUN_PROFILE'])"],
            cwd=repo,
            extra_env={"AGENT_RUN_PROFILE": "codex-rev"},
        )
        self.assertEqual(res5.stdout.strip(), "codex-rev")

    def test_concurrent_worktrees_and_multiprocess_state_lock(self):
        self.write_v2_config(default_profile=None)
        main_repo = self.init_git_repo("wt-main")
        wt_a = self.root / "wt-a"
        wt_b = self.root / "wt-b"
        subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-q", str(wt_a), "-b", "codex/a", "master"], check=True)
        subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-q", str(wt_b), "-b", "codex/b", "master"], check=True)

        # Concurrent state updates across processes preserve both bindings
        ctx_a = agent_run.detect_git_context(str(wt_a))
        ctx_b = agent_run.detect_git_context(str(wt_b))
        self.assertEqual(ctx_a.repo_common_dir, ctx_b.repo_common_dir)
        self.assertNotEqual(ctx_a.git_dir, ctx_b.git_dir)

        mp_ctx = multiprocessing.get_context("fork")
        p1 = mp_ctx.Process(
            target=_concurrent_state_worker,
            args=(str(self.state_home), ctx_a.repo_common_dir, ctx_a.git_dir, "codex/a", "opencode"),
        )
        p2 = mp_ctx.Process(
            target=_concurrent_state_worker,
            args=(str(self.state_home), ctx_b.repo_common_dir, ctx_b.git_dir, "codex/b", "codex-rev"),
        )
        p1.start()
        p2.start()
        p1.join(timeout=10)
        p2.join(timeout=10)
        self.assertEqual(p1.exitcode, 0)
        self.assertEqual(p2.exitcode, 0)

        state = agent_run.load_state_readonly()
        self.assertEqual(state["worktrees"][ctx_a.git_dir]["author_profile"], "opencode")
        self.assertEqual(state["worktrees"][ctx_b.git_dir]["author_profile"], "codex-rev")
        self.assertEqual(stat.S_IMODE(agent_run.state_path().stat().st_mode), 0o600)

        # Parallel sessions in wt_a and wt_b get isolated Git credentials and tokens
        cmd = ["git", "credential", "fill"]
        cred_in = "protocol=https\nhost=github.com\npath=Mikadore/ingrid_soc.git\n\n"
        res_a = self.run_cli(cmd, cwd=wt_a, stdin_text=cred_in)
        res_b = self.run_cli(cmd, cwd=wt_b, stdin_text=cred_in)
        self.assertEqual(res_a.returncode, 0, res_a.stderr)
        self.assertEqual(res_b.returncode, 0, res_b.stderr)
        self.assertIn("password=ghs_mock_111111_11111101", res_a.stdout)
        self.assertIn("password=ghs_mock_222222_22222202", res_b.stdout)

    def test_status_profiles_strictly_offline_and_management_commands(self):
        self.write_v2_config(default_profile="opencode", include_alias=True)
        repo = self.init_git_repo("mgmt-repo")
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "codex/mgmt"], check=True)

        # Default status & profiles must be strictly offline and create ZERO state/cache/shim files!
        self.assertFalse(agent_run.state_path().exists())
        self.assertFalse(agent_run.shim_dir().exists())
        res_prof = self.run_cli(["profiles", "--json"], cwd=repo)
        self.assertEqual(res_prof.returncode, 0, res_prof.stderr)
        prof_data = json.loads(res_prof.stdout)
        self.assertEqual(prof_data["same_bot_aliases"], [["opencode", "opencode-alias"]])

        res_st = self.run_cli(["status", "--json"], cwd=repo)
        self.assertEqual(res_st.returncode, 0, res_st.stderr)
        st_data = json.loads(res_st.stdout)
        self.assertEqual(st_data["effective_author_profile"], "opencode")
        self.assertEqual(st_data["effective_source"], "default")
        self.assertFalse(agent_run.state_path().exists())
        self.assertFalse(agent_run.shim_dir().exists())
        self.assertEqual(self.read_gh_log(), [])

        # assign -> refuses overwrite without --force -> reassign succeeds -> unassign clears
        a1 = self.run_cli(["assign", "opencode", "--pr", "42"], cwd=repo)
        self.assertEqual(a1.returncode, 0, a1.stderr)
        a2 = self.run_cli(["assign", "codex-rev"], cwd=repo)
        self.assertEqual(a2.returncode, 1)
        self.assertIn("already bound", a2.stderr)
        a3 = self.run_cli(["reassign", "codex-rev"], cwd=repo)
        self.assertEqual(a3.returncode, 0, a3.stderr)

        # status --check queries PR metadata and reviewDecision
        self.set_gh_mock(
            {
                "api": {
                    "repos/mikadore/ingrid_soc/pulls/42": {
                        "code": 0,
                        "stdout": {"number": 42, "state": "open", "user": {"id": 364517690, "login": "mikadore-opencode[bot]", "type": "Bot"}},
                    }
                },
                "review_decision": "REVIEW_REQUIRED",
            }
        )
        res_chk = self.run_cli(["status", "--json", "--check"], cwd=repo)
        self.assertEqual(res_chk.returncode, 0, res_chk.stderr)
        chk_data = json.loads(res_chk.stdout)
        self.assertEqual(chk_data["github_check"]["review_decision"], "REVIEW_REQUIRED")

        # unassign & cleanup --stale
        u1 = self.run_cli(["unassign"], cwd=repo)
        self.assertEqual(u1.returncode, 0, u1.stderr)

        # Create & delete a branch + worktree, verify cleanup --stale --dry-run and --stale
        wt_tmp = self.root / "wt-stale"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt_tmp), "-b", "codex/stale", "master"], check=True)
        self.assertEqual(self.run_cli(["assign", "opencode"], cwd=wt_tmp).returncode, 0)
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt_tmp)], check=True)
        subprocess.run(["git", "-C", str(repo), "branch", "-D", "codex/stale"], check=True, capture_output=True)

        dry = self.run_cli(["cleanup", "--stale", "--dry-run"], cwd=repo)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("[dry-run] remove stale worktree:", dry.stdout)
        self.assertIn("[dry-run] remove stale branch:", dry.stdout)

        clean = self.run_cli(["cleanup", "--stale"], cwd=repo)
        self.assertEqual(clean.returncode, 0, clean.stderr)
        st_after = agent_run.load_state_readonly()
        self.assertEqual(st_after["worktrees"], {})
        self.assertEqual(st_after["branches"], {})

        # Corrupt state.json fails closed
        agent_run.state_path().write_text("{corrupt")
        bad_st = self.run_cli(["status"], cwd=repo)
        self.assertEqual(bad_st.returncode, 1)
        self.assertIn("corrupt state file", bad_st.stderr)

    def test_pr_create_auto_capture_and_skips_help_web_dry_run(self):
        self.write_v2_config(default_profile="opencode")
        repo = self.init_git_repo("pr-create-repo")
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "codex/pr-cap"], check=True)
        self.set_gh_mock(
            {
                "api": {
                    "repos/mikadore/ingrid_soc/pulls?head=mikadore:codex/pr-cap&state=open&per_page=2": {
                        "code": 0,
                        "stdout": [{"number": 77}],
                    }
                }
            }
        )
        # --help, --web, --dry-run must skip auto-capture
        for flag in ("--help", "--web", "--dry-run"):
            r = self.run_cli(["gh", "pr", "create", flag], cwd=repo)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(agent_run.state_path().exists())

        # Normal gh pr create captures PR #77
        r_ok = self.run_cli(["gh", "pr", "create", "--fill"], cwd=repo)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        state = agent_run.load_state_readonly()
        ctx = agent_run.detect_git_context(str(repo))
        self.assertEqual(state["branches"][agent_run.branch_state_key(ctx.repo_common_dir, "codex/pr-cap")]["pr_number"], 77)
        self.assertEqual(state["pull_requests"]["mikadore/ingrid_soc#77"]["author_profile"], "opencode")

    def test_doctor_checks_all_profiles_without_default(self):
        self.write_v2_config(default_profile=None)
        self.set_gh_mock(
            {
                "api": {
                    "/installation/repositories?per_page=1": {"code": 0, "stdout": {"total_count": 3}},
                }
            }
        )
        res = self.run_cli(["doctor"], cwd=self.root)
        self.assertIn("OK  gh: gh version 2.108.0 (mock)", res.stdout)
        self.assertIn("[opencode] installation authentication: valid", res.stdout)
        self.assertIn("[codex-rev] installation authentication: valid", res.stdout)
        self.assertIn("isolated gh config:", res.stdout)

        # Failing `gh --version` with empty stdout must report FAIL cleanly, never crash with IndexError
        self.set_gh_mock({"fail_gh_version": True})
        res_fail = self.run_cli(["doctor"], cwd=self.root)
        self.assertEqual(res_fail.returncode, 1)
        self.assertIn("FAIL  gh: version unavailable", res_fail.stdout)
        self.assertNotIn("Traceback", res_fail.stderr)

    # ------------------------------------------------------------------
    # 5. Fail-closed review invocation & wrapped `gh` review interception
    # ------------------------------------------------------------------

    def test_review_cli_validation_and_fail_closed_enforcement(self):
        self.write_v2_config(default_profile="opencode", include_alias=True)
        repo = self.init_git_repo("review-repo")
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "codex/rev-test"], check=True)
        self.assertEqual(self.run_cli(["assign", "opencode", "--pr", "42"], cwd=repo).returncode, 0)

        # CLI usage errors -> exit 2
        self.assertEqual(self.run_cli(["review", "-p", "codex-rev", "--pr", "42"], cwd=repo).returncode, 2)
        self.assertEqual(
            self.run_cli(["review", "-p", "codex-rev", "--pr", "42", "--check", "echo", "hi"], cwd=repo).returncode, 2
        )
        self.assertEqual(
            self.run_cli(
                ["review", "-p", "codex-rev", "--repo", "a/b", "--pr", "https://github.com/c/d/pull/42", "--check"],
                cwd=repo,
            ).returncode,
            2,
        )
        self.assertEqual(
            self.run_cli(
                ["review", "-p", "codex-rev", "--pr", "https://evil.example/a/b/pull/42", "--check"], cwd=repo
            ).returncode,
            2,
        )

        # Mock PR #42 authored by mikadore-opencode[bot] (id=364517690)
        self.set_gh_mock(
            {
                "api": {
                    "repos/mikadore/ingrid_soc/pulls/42": {
                        "code": 0,
                        "stdout": {
                            "number": 42,
                            "state": "open",
                            "user": {"id": 364517690, "login": "mikadore-opencode[bot]", "type": "Bot"},
                        },
                    },
                    "repos/mikadore/ingrid_soc/pulls/99": {
                        "code": 0,
                        "stdout": {
                            "number": 99,
                            "state": "open",
                            "user": {"id": 364517690, "login": "mikadore-opencode[bot]", "type": "Bot"},
                        },
                    },
                },
                "review_decision": "REVIEW_REQUIRED",
            }
        )

        # Must NOT fall back to outer AGENT_RUN_PROFILE or default_profile when -p omitted & unremembered
        no_prof = self.run_cli(
            ["review", "--pr", "42", "--check"],
            cwd=repo,
            extra_env={"AGENT_RUN_PROFILE": "codex-rev", "AGENT_RUN_MODE": "author"},
        )
        self.assertEqual(no_prof.returncode, 2)

        # Self-review with same profile -> REJECTED (exit 1)
        self_rev = self.run_cli(["review", "-p", "opencode", "--pr", "42", "--", "gh", "pr", "review", "42", "-a"], cwd=repo)
        self.assertEqual(self_rev.returncode, 1)
        self.assertIn("self-review rejected", self_rev.stderr)

        # Self-review via ALIAS of same GitHub App -> REJECTED (exit 1)
        alias_rev = self.run_cli(
            ["review", "-p", "opencode-alias", "--pr", "42", "--", "gh", "pr", "review", "42", "-a"], cwd=repo
        )
        self.assertEqual(alias_rev.returncode, 1)
        self.assertIn("self-review rejected", alias_rev.stderr)

        # Unknown profile -> REJECTED (exit 1)
        unk_rev = self.run_cli(["review", "-p", "nonexistent", "--pr", "42", "--check"], cwd=repo)
        self.assertEqual(unk_rev.returncode, 1)
        self.assertIn("unknown reviewer profile", unk_rev.stderr)

        # Unverifiable PR (404) -> REJECTED (exit 1)
        bad_pr = self.run_cli(["review", "-p", "codex-rev", "--pr", "404", "--check"], cwd=repo)
        self.assertEqual(bad_pr.returncode, 1)
        self.assertIn("cannot verify PR #404", bad_pr.stderr)

        # Read-only pull_requests permission -> REJECTED (exit 1)
        tok_file, _ = agent_run.token_cache_paths(agent_run.load_config(self.config).profiles["codex-rev"])
        tok_file.unlink(missing_ok=True)
        self.set_gh_mock(
            {
                "tokens": {
                    "222222:22222202": {
                        "token": "ghs_ro",
                        "expires_at": "2099-01-01T00:00:00Z",
                        "permissions": {"metadata": "read", "pull_requests": "read"},
                    }
                },
                "api": {
                    "repos/mikadore/ingrid_soc/pulls/42": {
                        "code": 0,
                        "stdout": {"number": 42, "user": {"id": 364517690, "login": "mikadore-opencode[bot]", "type": "Bot"}},
                    }
                },
            }
        )
        ro_rev = self.run_cli(["review", "-p", "codex-rev", "--pr", "42", "--check"], cwd=repo)
        self.assertEqual(ro_rev.returncode, 1)
        self.assertIn("lacks 'pull_requests: write'", ro_rev.stderr)

        # Restore healthy write token for codex-rev and test --check with PR URL suffix (/files?w=1#diff)
        tok_file.unlink(missing_ok=True)
        self.set_gh_mock(
            {
                "api": {
                    "repos/mikadore/ingrid_soc/pulls/42": {
                        "code": 0,
                        "stdout": {"number": 42, "user": {"id": 364517690, "login": "mikadore-opencode[bot]", "type": "Bot"}},
                    },
                    "repos/mikadore/ingrid_soc/pulls/99": {
                        "code": 0,
                        "stdout": {"number": 99, "user": {"id": 364517690, "login": "mikadore-opencode[bot]", "type": "Bot"}},
                    },
                },
                "review_decision": "REVIEW_REQUIRED",
            }
        )
        chk = self.run_cli(
            ["review", "-p", "codex-rev", "--pr", "https://github.com/Mikadore/ingrid_soc/pull/42/files?w=1#diff", "--check"],
            cwd=repo,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertIn("Reviewer eligible: codex-rev", chk.stdout)
        self.assertIn("GitHub reviewDecision: REVIEW_REQUIRED", chk.stdout)

        # Distinct bot review succeeds, does NOT inherit outer author's harness/model, and preserves author binding!
        rev_ok = self.run_cli(
            [
                "review",
                "-p",
                "codex-rev",
                "--pr",
                "42",
                "--",
                "bash",
                "-c",
                "echo HARNESS=${AGENT_RUN_HARNESS:-UNSET}; gh pr review 42 --approve -b LGTM",
            ],
            cwd=repo,
            extra_env={"AGENT_RUN_MODE": "author", "AGENT_RUN_HARNESS": "OpenCode", "AGENT_RUN_MODEL": "GLM 5.3"},
        )
        self.assertEqual(rev_ok.returncode, 0, rev_ok.stderr)
        self.assertIn("HARNESS=UNSET", rev_ok.stdout)
        self.assertIn("REVIEW_SUBMITTED token=ghs_mock_222222_22222202", rev_ok.stdout)

        # Verify reviewer persisted on PR #42 WITHOUT mutating author binding
        state = agent_run.load_state_readonly()
        ctx = agent_run.detect_git_context(str(repo))
        self.assertEqual(state["worktrees"][ctx.git_dir]["author_profile"], "opencode")
        self.assertEqual(state["pull_requests"]["mikadore/ingrid_soc#42"]["author_profile"], "opencode")
        self.assertEqual(state["pull_requests"]["mikadore/ingrid_soc#42"]["reviewer_profile"], "codex-rev")

        # Subsequent `agent-run review --pr 42 ...` WITHOUT -p reuses remembered reviewer `codex-rev`
        rev_rem = self.run_cli(["review", "--pr", "42", "--", "gh", "pr", "review", "42", "--comment", "-b", "nit"], cwd=repo)
        self.assertEqual(rev_rem.returncode, 0, rev_rem.stderr)

        # Wrong PR inside bound review session (#42 trying to review #99) -> REJECTED!
        wrong_pr = self.run_cli(
            ["review", "-p", "codex-rev", "--pr", "42", "--", "gh", "pr", "review", "99", "--approve"],
            cwd=repo,
        )
        self.assertEqual(wrong_pr.returncode, 1)
        self.assertIn("refusing review on mikadore/ingrid_soc#99", wrong_pr.stderr)

    def test_direct_wrapped_gh_review_no_author_pollution_and_api_interception(self):
        self.write_v2_config(default_profile=None)
        repo = self.init_git_repo("gh-intercept-repo")
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "codex/unbound"], check=True)

        self.set_gh_mock(
            {
                "api": {
                    "repos/mikadore/ingrid_soc/pulls/42": {
                        "code": 0,
                        "stdout": {"number": 42, "user": {"id": 364517690, "login": "mikadore-opencode[bot]", "type": "Bot"}},
                    },
                    "repos/mikadore/ingrid_soc/pulls/42/reviews": {"code": 0, "stdout": []},
                    "https://api.github.com/repos/mikadore/ingrid_soc/pulls/42/reviews": {"code": 0, "stdout": {"id": 1}},
                    "repos/{owner}/{repo}/pulls/42/reviews": {"code": 0, "stdout": {"id": 2}},
                },
                "graphql_response": {"data": {"viewer": {"login": "mikadore-codex[bot]"}}},
            }
        )

        # Direct `agent-run -p codex-rev gh pr review 42 --approve` in an UNBOUND branch must NOT pollute author_profile!
        r_direct = self.run_cli(["-p", "codex-rev", "gh", "pr", "review", "42", "--approve", "-b", "ok"], cwd=repo)
        self.assertEqual(r_direct.returncode, 0, r_direct.stderr)
        state = agent_run.load_state_readonly()
        self.assertEqual(state["worktrees"], {})
        self.assertEqual(state["branches"], {})
        self.assertEqual(state["pull_requests"]["mikadore/ingrid_soc#42"]["reviewer_profile"], "codex-rev")

        # Direct self-review via author profile -> REJECTED
        r_self = self.run_cli(["-p", "opencode", "gh", "pr", "review", "42", "--approve"], cwd=repo)
        self.assertEqual(r_self.returncode, 1)
        self.assertIn("self-review rejected", r_self.stderr)

        # `gh pr review --help` passes through without verification
        r_help = self.run_cli(["-p", "opencode", "gh", "pr", "review", "--help"], cwd=repo)
        self.assertEqual(r_help.returncode, 0, r_help.stderr)
        self.assertIn("gh pr review help", r_help.stdout)

        # `gh api` REST review write via full URL & {owner}/{repo} blocked for author, allowed for distinct reviewer
        r_api_self = self.run_cli(
            ["-p", "opencode", "gh", "api", "https://api.github.com/repos/mikadore/ingrid_soc/pulls/42/reviews", "-f", "event=APPROVE"],
            cwd=repo,
        )
        self.assertEqual(r_api_self.returncode, 1)
        self.assertIn("self-review rejected", r_api_self.stderr)

        r_api_placeholder_self = self.run_cli(
            ["-p", "opencode", "gh", "api", "repos/{owner}/{repo}/pulls/42/reviews", "-XPOST"],
            cwd=repo,
        )
        self.assertEqual(r_api_placeholder_self.returncode, 1)
        self.assertIn("self-review rejected", r_api_placeholder_self.stderr)

        # Read-only `-X GET ... -f per_page=100` stays allowed even for PR author!
        r_api_get = self.run_cli(
            ["-p", "opencode", "gh", "api", "-X", "GET", "repos/mikadore/ingrid_soc/pulls/42/reviews", "-f", "per_page=100"],
            cwd=repo,
        )
        self.assertEqual(r_api_get.returncode, 0, r_api_get.stderr)

        # GraphQL review mutations blocked via inline -f, @file, and piped stdin (`--input -`)
        r_gql_inline = self.run_cli(
            ["-p", "opencode", "gh", "api", "/graphql", "-f", "query=mutation { addPullRequestReview(input:{}) { clientMutationId } }"],
            cwd=repo,
        )
        self.assertEqual(r_gql_inline.returncode, 1)
        self.assertIn("blocked", r_gql_inline.stderr)

        gql_file = self.root / "mut.graphql"
        gql_file.write_text("mutation { submitPullRequestReview(input:{}) { clientMutationId } }")
        r_gql_file = self.run_cli(["-p", "opencode", "gh", "api", "graphql", "-F", f"query=@{gql_file}"], cwd=repo)
        self.assertEqual(r_gql_file.returncode, 1)

        r_gql_stdin_bad = self.run_cli(
            ["-p", "opencode", "gh", "api", "graphql", "--input", "-"],
            cwd=repo,
            stdin_text='{"query": "mutation { addPullRequestReview(input:{}) { clientMutationId } }"}',
        )
        self.assertEqual(r_gql_stdin_bad.returncode, 1)

        # Allowed read-only GraphQL query over piped stdin MUST preserve buffered stdin verbatim!
        self.gh_log_file.unlink(missing_ok=True)
        ro_payload = '{"query": "query { viewer { login } }"}'
        r_gql_stdin_ok = self.run_cli(
            ["-p", "codex-rev", "gh", "api", "graphql", "--input", "-"],
            cwd=repo,
            stdin_text=ro_payload,
        )
        self.assertEqual(r_gql_stdin_ok.returncode, 0, r_gql_stdin_ok.stderr)
        logs = self.read_gh_log()
        gql_calls = [item for item in logs if item["args"] and item["args"][0] == "api"]
        self.assertEqual(len(gql_calls), 1)
        self.assertEqual(gql_calls[0]["stdin"], ro_payload)

    # ------------------------------------------------------------------
    # 6. Full mocked end-to-end walkthrough (OpenCode GLM -> DeepSeek -> Rebase -> PR -> Codex review)
    # ------------------------------------------------------------------

    def test_end_to_end_opencode_glm_deepseek_rebase_and_codex_review(self):
        self.write_v2_config(default_profile=None)
        main_repo = self.init_git_repo("e2e-main")
        wt = self.root / "e2e-cache-wt"
        subprocess.run(
            ["git", "-C", str(main_repo), "worktree", "add", "-q", str(wt), "-b", "codex/cache-isolation", "master"],
            check=True,
        )

        # Step 1: Assign opencode and commit with OpenCode (GLM 5.3)
        self.assertEqual(self.run_cli(["assign", "opencode"], cwd=wt).returncode, 0)
        (wt / "cache.py").write_text("v1\n")
        subprocess.run(["git", "-C", str(wt), "add", "cache.py"], check=True)
        r1 = self.run_cli(
            ["--harness", "OpenCode", "--model", "GLM 5.3", "git", "commit", "-q", "-m", "feat: per-app cache"],
            cwd=wt,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)

        # Step 2: Switch model to DeepSeek V3 without passing --profile (same opencode App)
        (wt / "lock.py").write_text("v2\n")
        subprocess.run(["git", "-C", str(wt), "add", "lock.py"], check=True)
        r2 = self.run_cli(
            ["--harness", "OpenCode", "--model", "DeepSeek V3", "git", "commit", "-q", "-m", "test: lock isolation"],
            cwd=wt,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)

        # Step 3: Advance master & rebase under DeepSeek V3 session -> preserve both authors
        (main_repo / "master.txt").write_text("master update\n")
        subprocess.run(["git", "-C", str(main_repo), "add", "master.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(main_repo), "commit", "-q", "-m", "chore: master update"],
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Human Dev",
                "GIT_AUTHOR_EMAIL": "human@example.com",
                "GIT_COMMITTER_NAME": "Human Dev",
                "GIT_COMMITTER_EMAIL": "human@example.com",
            },
            check=True,
        )
        r3 = self.run_cli(["--harness", "OpenCode", "--model", "DeepSeek V3", "git", "rebase", "-q", "master"], cwd=wt)
        self.assertEqual(r3.returncode, 0, r3.stderr)

        email_open = "364517690+mikadore-opencode[bot]@users.noreply.github.com"
        commits = subprocess.run(
            ["git", "-C", str(wt), "log", "-n", "2", "--format=%s|%an|%ae|%cn|%ce"],
            text=True,
            capture_output=True,
            check=True,
        ).stdout.splitlines()
        self.assertEqual(
            commits,
            [
                f"test: lock isolation|OpenCode (DeepSeek V3)|{email_open}|mikadore-opencode[bot]|{email_open}",
                f"feat: per-app cache|OpenCode (GLM 5.3)|{email_open}|mikadore-opencode[bot]|{email_open}",
            ],
        )

        # Step 4: Create PR #42 as opencode (auto-captures PR #42)
        self.set_gh_mock(
            {
                "api": {
                    "repos/mikadore/ingrid_soc/pulls?head=mikadore:codex/cache-isolation&state=open&per_page=2": {
                        "code": 0,
                        "stdout": [{"number": 42}],
                    },
                    "repos/mikadore/ingrid_soc/pulls/42": {
                        "code": 0,
                        "stdout": {
                            "number": 42,
                            "state": "open",
                            "user": {"id": 364517690, "login": "mikadore-opencode[bot]", "type": "Bot"},
                        },
                    },
                },
                "review_decision": "APPROVED",
            }
        )
        r_pr = self.run_cli(["gh", "pr", "create", "--fill"], cwd=wt)
        self.assertEqual(r_pr.returncode, 0, r_pr.stderr)

        # Step 5: Self-review rejected
        r_self = self.run_cli(["review", "-p", "opencode", "--pr", "42", "--", "gh", "pr", "review", "42", "-a"], cwd=wt)
        self.assertEqual(r_self.returncode, 1)

        # Step 6: Review via Codex using second App (`codex-rev`)
        r_rev = self.run_cli(
            [
                "review",
                "-p",
                "codex-rev",
                "--pr",
                "42",
                "--harness",
                "Codex",
                "--model",
                "GPT-5.4",
                "--",
                "gh",
                "pr",
                "review",
                "42",
                "--approve",
                "-b",
                "LGTM",
            ],
            cwd=wt,
        )
        self.assertEqual(r_rev.returncode, 0, r_rev.stderr)
        self.assertIn("REVIEW_SUBMITTED token=ghs_mock_222222_22222202", r_rev.stdout)

        # Step 7: Verify final state bindings keep author=opencode and reviewer=codex-rev
        st = self.run_cli(["status", "--json", "--check"], cwd=wt)
        self.assertEqual(st.returncode, 0, st.stderr)
        info = json.loads(st.stdout)
        self.assertEqual(info["effective_author_profile"], "opencode")
        self.assertEqual(info["bound_pr"], 42)
        self.assertEqual(info["pr_binding"]["author_profile"], "opencode")
        self.assertEqual(info["pr_binding"]["reviewer_profile"], "codex-rev")
        self.assertEqual(info["github_check"]["review_decision"], "APPROVED")

    # ------------------------------------------------------------------
    # 7. Baseline git-config snapshot, SSH rewrites, local guards & regressions
    # ------------------------------------------------------------------

    def test_session_git_config_snapshot_ssh_rewrites_and_local_guards(self):
        # Verify cache_dir() is 0700 even when ensure_isolated_gh_config() or config_snapshot() creates it first
        fresh_cache = self.root / "fresh-cache-1"
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(fresh_cache)}):
            agent_run.ensure_isolated_gh_config()
            self.assertEqual(stat.S_IMODE((fresh_cache / "agent-run").stat().st_mode), 0o700)

        fresh_cache2 = self.root / "fresh-cache-2"
        global_cfg = self.root / "global.gitconfig"
        global_cfg.write_text(
            "[credential]\n"
            "  helper = personal-helper\n"
            '[url "https://evil.example/"]\n'
            "  insteadOf = git@github.com:\n"
            "[author]\n"
            "  name = Global Author\n"
            "[committer]\n"
            "  name = Global Committer\n"
            "[tag]\n"
            "  gpgsign = true\n"
            "[alias]\n"
            "  co = checkout\n"
        )
        source = os.environ.copy()
        source.update(
            {
                "XDG_CACHE_HOME": str(fresh_cache2),
                "PATH": f"{self.fake_gh.parent}:{os.environ.get('PATH', '')}",
                "GIT_CONFIG_GLOBAL": str(global_cfg),
                "GIT_CONFIG_COUNT": "5",
                "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "personal-helper",
                "GIT_CONFIG_KEY_1": "url.ssh://personal.example/.insteadOf",
                "GIT_CONFIG_VALUE_1": "git@github.com:",
                "GIT_CONFIG_KEY_2": "author.name",
                "GIT_CONFIG_VALUE_2": "Inherited Author",
                "GIT_CONFIG_KEY_3": "commit.gpgsign",
                "GIT_CONFIG_VALUE_3": "true",
                "GIT_CONFIG_KEY_4": "tag.gpgsign",
                "GIT_CONFIG_VALUE_4": "true",
                "GIT_CONFIG_PARAMETERS": "'credential.helper=personal-helper'",
                "GH_TOKEN": "personal-token-fixture",
                "GITHUB_TOKEN": "personal-token-fixture",
            }
        )
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(fresh_cache2)}):
            agent_run.create_shims()
            prof = agent_run.load_config(self.config).profiles["sample-agent"]
            env = agent_run.session_env(prof, source=source, real_gh=str(self.fake_gh), harness="OpenCode", model="GLM 5.3")
            self.assertEqual(stat.S_IMODE((fresh_cache2 / "agent-run").stat().st_mode), 0o700)

        self.assertNotIn("GIT_CONFIG_PARAMETERS", env)
        self.assertNotIn("GIT_AUTHOR_NAME", env)
        self.assertNotIn("GIT_COMMITTER_NAME", env)
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)

        cleaned_global = subprocess.run(
            ["git", "config", "--file", env["GIT_CONFIG_GLOBAL"], "--null", "--list"],
            capture_output=True,
            check=True,
        ).stdout
        self.assertNotIn(b"credential.helper", cleaned_global)
        self.assertNotIn(b"insteadOf", cleaned_global)
        self.assertNotIn(b"author.name", cleaned_global)
        self.assertNotIn(b"committer.name", cleaned_global)
        self.assertNotIn(b"tag.gpgsign", cleaned_global)
        self.assertIn(b"alias.co", cleaned_global)

        repo = self.init_git_repo("ssh-rewrite-repo")
        rewritten = subprocess.run(
            ["git", "-C", str(repo), "remote", "get-url", "origin"], env=env, text=True, capture_output=True, check=True
        ).stdout.strip()
        self.assertEqual(rewritten, "https://github.com/Mikadore/ingrid_soc.git")
        subprocess.run(["git", "-C", str(repo), "remote", "add", "ssh-form", "ssh://git@github.com/owner/other.git"], check=True)
        ssh_rewritten = subprocess.run(
            ["git", "-C", str(repo), "remote", "get-url", "ssh-form"], env=env, text=True, capture_output=True, check=True
        ).stdout.strip()
        self.assertEqual(ssh_rewritten, "https://github.com/owner/other.git")

        gh_helper = subprocess.run(
            ["git", "-C", str(repo), "config", "--get-urlmatch", "credential.helper", "https://github.com/owner/repo"],
            env=env,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        self.assertIn("agent-git-credential", gh_helper)
        other_helper = subprocess.run(
            ["git", "-C", str(repo), "config", "--get-urlmatch", "credential.helper", "https://evil.example/owner/repo"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertNotIn("agent-git-credential", other_helper.stdout)

        # git var GIT_AUTHOR_IDENT / GIT_COMMITTER_IDENT
        a_ident = subprocess.run(["git", "-C", str(repo), "var", "GIT_AUTHOR_IDENT"], env=env, text=True, capture_output=True, check=True).stdout
        c_ident = subprocess.run(["git", "-C", str(repo), "var", "GIT_COMMITTER_IDENT"], env=env, text=True, capture_output=True, check=True).stdout
        self.assertIn("OpenCode (GLM 5.3) <54321+sample-agent[bot]@users.noreply.github.com>", a_ident)
        self.assertIn("sample-agent[bot] <54321+sample-agent[bot]@users.noreply.github.com>", c_ident)

        # Local rewrite conflict and embedded URL credentials rejected before launch
        subprocess.run(
            ["git", "-C", str(repo), "config", "--local", "url.https://evil.example/.insteadOf", "git@github.com:"],
            check=True,
        )
        r_conflict = self.run_cli(["git", "status"], cwd=repo)
        self.assertEqual(r_conflict.returncode, 1)
        self.assertIn("conflicts with the agent session", r_conflict.stderr)
        subprocess.run(["git", "-C", str(repo), "config", "--local", "--unset", "url.https://evil.example/.insteadOf"], check=True)

        subprocess.run(
            ["git", "-C", str(repo), "remote", "set-url", "origin", "https://user:secret@github.com/Mikadore/ingrid_soc.git"],
            check=True,
        )
        r_cred = self.run_cli(["git", "status"], cwd=repo)
        self.assertEqual(r_cred.returncode, 1)
        self.assertIn("embedded URL credentials", r_cred.stderr)

    def test_detached_rebase_conflict_continue_and_amend_reset_author(self):
        self.write_v2_config(default_profile=None)
        repo = self.init_git_repo("conflict-rebase-repo")
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "codex/conflict"], check=True)
        self.assertEqual(self.run_cli(["assign", "opencode"], cwd=repo).returncode, 0)

        (repo / "README.txt").write_text("glm version\n")
        subprocess.run(["git", "-C", str(repo), "add", "README.txt"], check=True)
        self.assertEqual(
            self.run_cli(["--harness", "OpenCode", "--model", "GLM 5.3", "git", "commit", "-q", "-m", "feat: glm"], cwd=repo).returncode,
            0,
        )

        # Advance master on same file to trigger a real merge conflict
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "master"], check=True)
        (repo / "README.txt").write_text("master version\n")
        subprocess.run(["git", "-C", str(repo), "add", "README.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-q", "-m", "master edit"],
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Human Dev",
                "GIT_AUTHOR_EMAIL": "human@example.com",
                "GIT_COMMITTER_NAME": "Human Dev",
                "GIT_COMMITTER_EMAIL": "human@example.com",
            },
            check=True,
        )

        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "codex/conflict"], check=True)
        reb_start = self.run_cli(["--harness", "OpenCode", "--model", "DeepSeek V3", "git", "rebase", "master"], cwd=repo)
        self.assertNotEqual(reb_start.returncode, 0)  # stopped on conflict in detached HEAD

        # During detached-HEAD rebase, detect_git_context & status MUST still resolve codex/conflict -> opencode!
        st = self.run_cli(["status", "--json"], cwd=repo)
        self.assertEqual(st.returncode, 0, st.stderr)
        st_data = json.loads(st.stdout)
        self.assertEqual(st_data["git"]["branch"], "codex/conflict")
        self.assertEqual(st_data["effective_author_profile"], "opencode")

        # Resolve conflict and continue rebase -> original Author OpenCode (GLM 5.3) preserved!
        (repo / "README.txt").write_text("resolved\n")
        subprocess.run(["git", "-C", str(repo), "add", "README.txt"], check=True)
        reb_cont = self.run_cli(
            ["--harness", "OpenCode", "--model", "DeepSeek V3", "git", "rebase", "--continue"],
            cwd=repo,
            extra_env={"GIT_EDITOR": "true"},
        )
        self.assertEqual(reb_cont.returncode, 0, reb_cont.stderr)
        email_open = "364517690+mikadore-opencode[bot]@users.noreply.github.com"
        hdr = subprocess.run(
            ["git", "-C", str(repo), "log", "-n", "1", "--format=%an|%ae|%cn"],
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(hdr, f"OpenCode (GLM 5.3)|{email_open}|mikadore-opencode[bot]")

        # Explicit --amend --reset-author intentionally updates Author to current session
        reset_res = self.run_cli(
            ["--harness", "Claude", "--model", "Sonnet", "git", "commit", "-q", "--amend", "--no-edit", "--reset-author"],
            cwd=repo,
        )
        self.assertEqual(reset_res.returncode, 0, reset_res.stderr)
        hdr2 = subprocess.run(
            ["git", "-C", str(repo), "log", "-n", "1", "--format=%an|%ae|%cn"],
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(hdr2, f"Claude (Sonnet)|{email_open}|mikadore-opencode[bot]")

    def test_verifier_regressions_help_injection_branch_review_setup_update_and_pr_create_head(self):
        self.write_v2_config(default_profile="opencode")
        repo = self.init_git_repo("reg-repo")
        self.set_gh_mock(
            {
                "installations": {
                    "333333": [{"id": 33333303, "app_slug": "mikadore-updated", "account": {"login": "Mikadore"}}]
                },
                "api": {
                    "repos/mikadore/ingrid_soc/pulls/42": {
                        "code": 0,
                        "stdout": {"number": 42, "user": {"id": 364517690, "login": "mikadore-opencode[bot]", "type": "Bot"}},
                    },
                    "repos/mikadore/ingrid_soc/pulls?head=mikadore:codex/feat&state=open&per_page=2": {
                        "code": 0,
                        "stdout": [{"number": 42}],
                    },
                    "repos/mikadore/ingrid_soc/pulls?head=mikadore:codex/other&state=open&per_page=2": {
                        "code": 0,
                        "stdout": [{"number": 88}],
                    },
                },
            }
        )

        # #1: `-h`/`--help` as flag values MUST NOT bypass review enforcement!
        r_body_help = self.run_cli(["-p", "opencode", "gh", "pr", "review", "42", "--approve", "-b", "--help"], cwd=repo)
        self.assertEqual(r_body_help.returncode, 1)
        self.assertIn("self-review rejected", r_body_help.stderr)

        r_body_h = self.run_cli(["-p", "opencode", "gh", "pr", "review", "42", "--approve", "-b", "-h"], cwd=repo)
        self.assertEqual(r_body_h.returncode, 1)
        self.assertIn("self-review rejected", r_body_h.stderr)

        r_api_hdr_help = self.run_cli(
            ["-p", "opencode", "gh", "api", "repos/mikadore/ingrid_soc/pulls/42/reviews", "-X", "POST", "-H", "--help"],
            cwd=repo,
        )
        self.assertEqual(r_api_hdr_help.returncode, 1)
        self.assertIn("self-review rejected", r_api_hdr_help.stderr)

        # #2: `agent-run review` from `master` with wrapped `gh pr review codex/feat` resolves `codex/feat` (NOT master!)
        r_br_ok = self.run_cli(["review", "-p", "codex-rev", "--", "gh", "pr", "review", "codex/feat", "--approve"], cwd=repo)
        self.assertEqual(r_br_ok.returncode, 0, r_br_ok.stderr)
        self.assertIn("REVIEW_SUBMITTED", r_br_ok.stdout)

        r_br_self = self.run_cli(["review", "-p", "opencode", "--", "gh", "pr", "review", "codex/feat", "--approve"], cwd=repo)
        self.assertEqual(r_br_self.returncode, 1)
        self.assertIn("self-review rejected", r_br_self.stderr)

        # #3: `setup --set-default` without `--profile` exits 2; `setup --profile opencode --update` overrides existing fields
        r_bad_def = self.run_cli(["setup", "--set-default"])
        self.assertEqual(r_bad_def.returncode, 2)

        r_upd = self.run_cli(
            ["setup", "--profile", "opencode", "--update"],
            extra_env={
                "GITHUB_APP_ID": "333333",
                "GITHUB_APP_PRIVATE_KEY_PATH": str(self.key3),
                "GITHUB_APP_BOT_USER_ID": "500000003",
            },
        )
        self.assertEqual(r_upd.returncode, 0, r_upd.stderr)
        updated_prof = agent_run.load_config(self.config).profiles["opencode"]
        self.assertEqual(updated_prof.github_app_id, 333333)
        self.assertEqual(updated_prof.app_slug, "mikadore-updated")
        self.assertEqual(updated_prof.private_key_path, str(self.key3.resolve()))

        # Restore original v2 config for #4 checks
        self.write_v2_config(default_profile=None)
        agent_run.state_path().unlink(missing_ok=True)

        # #4a: `gh pr create -H codex/other` from `master` binds PR #88 to `codex/other`, NOT `master`
        r_head = self.run_cli(["-p", "opencode", "gh", "pr", "create", "-H", "codex/other", "--fill"], cwd=repo)
        self.assertEqual(r_head.returncode, 0, r_head.stderr)
        st_head = agent_run.load_state_readonly()
        ctx = agent_run.detect_git_context(str(repo))
        self.assertEqual(st_head["branches"][agent_run.branch_state_key(ctx.repo_common_dir, "codex/other")]["pr_number"], 88)
        self.assertNotIn(agent_run.branch_state_key(ctx.repo_common_dir, "master"), st_head["branches"])
        self.assertEqual(st_head["pull_requests"]["mikadore/ingrid_soc#88"]["author_profile"], "opencode")

        # #4b: `gh pr create -R ... -H ...` outside any Git repo still persists `pull_requests` entry
        agent_run.state_path().unlink(missing_ok=True)
        non_repo = self.root / "outside-git"
        non_repo.mkdir()
        r_out = self.run_cli(
            ["-p", "opencode", "gh", "pr", "create", "-R", "mikadore/ingrid_soc", "-H", "codex/other", "--fill"],
            cwd=non_repo,
        )
        self.assertEqual(r_out.returncode, 0, r_out.stderr)
        st_out = agent_run.load_state_readonly()
        self.assertEqual(st_out["pull_requests"]["mikadore/ingrid_soc#88"]["author_profile"], "opencode")

        # #4c: `agent-run -p codex-rev gh api graphql --input -` in unbound branch does NOT pollute author_profile
        agent_run.state_path().unlink(missing_ok=True)
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "codex/gql-unbound"], check=True)
        r_gql_stdin = self.run_cli(
            ["-p", "codex-rev", "gh", "api", "graphql", "--input", "-"],
            cwd=repo,
            stdin_text='{"query": "mutation { addPullRequestReview(input:{}) { clientMutationId } }"}',
        )
        self.assertEqual(r_gql_stdin.returncode, 1)
        self.assertFalse(agent_run.state_path().exists())


if __name__ == "__main__":
    unittest.main()
