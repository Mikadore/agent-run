import importlib.util
import json
import multiprocessing
import os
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
SPEC.loader.exec_module(agent_run)


def _concurrent_token_worker(cache_home, fake_gh, counter, result_queue):
    os.environ["XDG_CACHE_HOME"] = cache_home

    def fake_generate(cfg, real_gh):
        with open(counter, "a") as stream:
            stream.write("mint\n")
        time.sleep(0.15)
        return {"token": "ghs_test-concurrent", "expires_at": time.time() + 3600, "permissions": {"contents": "write"}}

    agent_run.generate_token = fake_generate
    result_queue.put(agent_run.get_token({"fixture": True}, real_gh=fake_gh)["token"])


class AgentRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cfg_home = self.root / "config"
        self.cache_home = self.root / "cache"
        self.data_home = self.root / "data"
        self.cfg_dir = self.cfg_home / "agent-run"
        self.cfg_dir.mkdir(parents=True)
        self.key = self.root / "test-private.pem"
        self.key.write_text("test key fixture; never used for signing")
        self.key.chmod(0o600)
        self.config = self.cfg_dir / "config.toml"
        self.fake_gh = self.root / "gh"
        self.fake_gh.write_text("#!/bin/sh\nif [ \"$1\" = token ] && [ \"$2\" = --version ]; then echo 'gh-token version test'; exit 0; fi\nexit 0\n")
        self.fake_gh.chmod(0o700)
        self.env_patch = mock.patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.cfg_home),
            "XDG_CACHE_HOME": str(self.cache_home),
            "XDG_DATA_HOME": str(Path.home() / ".local" / "share"),
        }, clear=False)
        self.env_patch.start()
        self.write_config()

    def tearDown(self):
        self.env_patch.stop()
        self.temp.cleanup()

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

    def test_config_parsing_and_validation(self):
        cfg = agent_run.parse_toml(self.config)
        self.assertEqual(cfg["github_app_id"], 12345)
        self.assertEqual(cfg["app_slug"], "sample-agent")
        self.assertEqual(cfg["private_key_path"], str(self.key.resolve()))
        self.config.write_text('github_app_id = "bad"\n')
        with self.assertRaisesRegex(agent_run.AgentRunError, "missing"):
            agent_run.parse_toml(self.config)
        self.config.write_text("github_app_id = -1\napp_slug = 'x'\ninstallation_id=1\nbot_user_id=2\nprivate_key_path='x'\n")
        with self.assertRaisesRegex(agent_run.AgentRunError, "positive integer"):
            agent_run.parse_toml(self.config)

    def test_app_slug_discovery_uses_app_api_without_printing_jwt(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"id":12345,"slug":"sample-agent"}'
        response.__exit__.return_value = False
        generated = subprocess.CompletedProcess(["gh", "token"], 0, "jwt-fixture", "")
        with mock.patch.object(agent_run, "token_cli", return_value=generated), mock.patch.object(agent_run.urllib.request, "urlopen", return_value=response) as urlopen:
            value = agent_run.app_metadata(str(self.fake_gh), 12345, str(self.key))
        self.assertEqual(value["slug"], "sample-agent")
        self.assertEqual(value["id"], 12345)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.github.com/app")
        self.assertIn("Bearer jwt-fixture", request.get_header("Authorization"))

    def test_expired_cache_is_renewed_and_fresh_cache_reused(self):
        cache = agent_run.cache_dir() / "installation-token.json"
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({"token": "old-token", "expires_at": time.time() + 30, "permissions": {}}))
        cache.chmod(0o600)
        calls = []

        def fake_generate(cfg, real_gh):
            calls.append(1)
            return {"token": "new-token", "expires_at": time.time() + 3600, "permissions": {"contents": "write"}}

        with mock.patch.object(agent_run, "generate_token", fake_generate):
            first = agent_run.get_token({}, real_gh=str(self.fake_gh))
            second = agent_run.get_token({}, real_gh=str(self.fake_gh))
        self.assertEqual(first["token"], "new-token")
        self.assertEqual(second["token"], "new-token")
        self.assertEqual(len(calls), 1)
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)

    def test_concurrent_token_access_mints_once(self):
        context = multiprocessing.get_context("fork")
        counter = self.root / "mint-count"
        queue = context.Queue()
        workers = [context.Process(target=_concurrent_token_worker, args=(str(self.cache_home), str(self.fake_gh), str(counter), queue)) for _ in range(5)]
        for worker in workers:
            worker.start()
        results = [queue.get(timeout=10) for _ in workers]
        for worker in workers:
            worker.join(timeout=10)
            self.assertEqual(worker.exitcode, 0)
        self.assertEqual(results, ["ghs_test-concurrent"] * 5)
        self.assertEqual(counter.read_text().splitlines(), ["mint"])

    def test_token_generation_failure_never_uses_inherited_tokens(self):
        failed = subprocess.CompletedProcess(["gh", "token"], 1, "", "secret-like extension error")
        with mock.patch.object(agent_run, "token_cli", return_value=failed):
            with self.assertRaisesRegex(agent_run.AgentRunError, "token generation failed") as caught:
                agent_run.generate_token({"private_key_path": str(self.key), "github_app_id": 1, "installation_id": 1}, str(self.fake_gh))
        self.assertNotIn("secret-like", str(caught.exception))
        self.assertEqual(os.environ.get("GH_TOKEN"), None)

    def test_gh_shim_stops_on_auth_failure_instead_of_falling_back(self):
        with mock.patch.dict(os.environ, {
            "AGENT_RUN_SESSION": "1",
            "AGENT_RUN_REAL_GH": str(self.fake_gh),
            "GH_TOKEN": "personal-token-fixture",
            "GITHUB_TOKEN": "personal-token-fixture",
        }), mock.patch.object(agent_run, "get_token", side_effect=agent_run.AgentRunError("App auth failed")), mock.patch.object(agent_run.os, "execve") as exec_call:
            stderr = self.root / "auth-error"
            with stderr.open("w") as stream, mock.patch.object(sys, "stderr", stream):
                result = agent_run.gh_main(["api", "/user"])
        self.assertEqual(result, 1)
        exec_call.assert_not_called()
        self.assertIn("App auth failed", stderr.read_text())
        self.assertNotIn("personal-token-fixture", stderr.read_text())

    def test_credential_helper_rejects_non_github_host_before_auth(self):
        stdout = self.root / "helper-output"
        old_stdout = sys.stdout
        try:
            with stdout.open("w") as stream, mock.patch.object(sys, "stdout", stream), mock.patch.object(agent_run, "get_token") as token_call, mock.patch.object(sys, "stdin") as stdin:
                stdin.__iter__.return_value = iter(["protocol=https\n", "host=evil.example\n", "\n"])
                result = agent_run.credential_main(["get"])
            self.assertEqual(result, 1)
            token_call.assert_not_called()
            self.assertEqual(stdout.read_text(), "")
        finally:
            sys.stdout = old_stdout

    def test_credential_helper_emits_github_credential_only_for_github(self):
        with mock.patch.object(agent_run, "get_token", return_value={"token": "ghs_fixture"}), mock.patch.object(sys, "stdin") as stdin, mock.patch("sys.stdout", new_callable=lambda: sys.stdout):
            stdin.__iter__.return_value = iter(["protocol=https\n", "host=github.com\n", "path=owner/repo.git\n", "\n"])
            output = self.root / "credential-output"
            with output.open("w") as stream, mock.patch.object(sys, "stdout", stream):
                result = agent_run.credential_main(["get"])
        self.assertEqual(result, 0)
        self.assertEqual(output.read_text(), "username=x-access-token\npassword=ghs_fixture\n\n")

    def test_argument_forwarding_and_exit_status(self):
        install_bin = Path.home() / ".local" / "bin" / "agent-run"
        env = os.environ.copy()
        env.update({
            "XDG_CONFIG_HOME": str(self.cfg_home),
            "XDG_CACHE_HOME": str(self.cache_home),
            "XDG_DATA_HOME": str(Path.home() / ".local" / "share"),
            "PATH": f"{install_bin.parent}:{os.environ.get('PATH', '')}",
        })
        result = subprocess.run([str(install_bin), "python3", "-c", "import sys; print(sys.argv[1]); sys.exit(23)", "forwarded"], env=env, text=True, capture_output=True)
        self.assertEqual(result.stdout.strip(), "forwarded", result.stderr)
        self.assertEqual(result.returncode, 23)
        identity = subprocess.run([str(install_bin), "bash", "-c", "git var GIT_AUTHOR_IDENT; git var GIT_COMMITTER_IDENT"], env=env, text=True, capture_output=True, check=True).stdout
        self.assertIn("sample-agent[bot] <54321+sample-agent[bot]@users.noreply.github.com>", identity)

    def test_gh_shim_injects_token_and_preserves_args_and_exit_status(self):
        agent_run.create_shims()
        runner = self.root / "fake-gh"
        runner.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = token ] && [ \"$2\" = --version ]; then echo 'gh-token version test'; exit 0; fi\n"
            "if [ \"$1\" = token ] && [ \"$2\" = generate ]; then printf '{\"token\":\"ghs_fixture-secret\",\"expires_at\":\"2099-01-01T00:00:00Z\",\"permissions\":{}}'; exit 0; fi\n"
            "if [ \"${GH_TOKEN:-}\" != ghs_fixture-secret ] || [ -n \"${GITHUB_TOKEN:-}\" ]; then exit 38; fi\n"
            "echo token-present\n"
            "printf '<%s>\\n' \"$@\"\n"
            "exit 37\n"
        )
        runner.chmod(0o700)
        env = os.environ.copy()
        env.update({
            "XDG_CONFIG_HOME": str(self.cfg_home),
            "XDG_CACHE_HOME": str(self.cache_home),
            "XDG_DATA_HOME": str(Path.home() / ".local" / "share"),
            "AGENT_RUN_SESSION": "1",
            "AGENT_RUN_REAL_GH": str(runner),
            "GH_TOKEN": "personal-token-fixture",
            "GITHUB_TOKEN": "personal-token-fixture",
        })
        shim = Path.home() / ".local" / "share" / "agent-run" / "shim" / "gh"
        result = subprocess.run([str(shim), "api", "repos/example/project"], env=env, text=True, capture_output=True)
        self.assertEqual(result.stdout, "token-present\n<api>\n<repos/example/project>\n")
        self.assertEqual(result.returncode, 37)
        self.assertNotIn("ghs_fixture-secret", result.stdout + result.stderr)

        session = agent_run.session_env(agent_run.parse_toml(self.config), real_gh=str(runner))
        github_credential = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\npath=owner/repo.git\n\n",
            env=session,
            text=True,
            capture_output=True,
        )
        self.assertEqual(github_credential.returncode, 0, github_credential.stderr)
        self.assertIn("username=x-access-token", github_credential.stdout)
        self.assertIn("password=ghs_fixture-secret", github_credential.stdout)
        other_credential = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=evil.example\n\n",
            env=session,
            text=True,
            capture_output=True,
        )
        self.assertNotEqual(other_credential.returncode, 0)
        self.assertNotIn("ghs_fixture-secret", other_credential.stdout + other_credential.stderr)

    def test_gh_shim_resolution_and_session_config(self):
        agent_run.create_shims()
        source = os.environ.copy()
        source.update({
            "PATH": f"{self.fake_gh.parent}:{os.environ.get('PATH', '')}",
            "GIT_CONFIG_COUNT": "4",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "personal-helper",
            "GIT_CONFIG_KEY_1": "url.ssh://personal.example/.insteadOf",
            "GIT_CONFIG_VALUE_1": "git@github.com:",
            "GIT_CONFIG_KEY_2": "user.name",
            "GIT_CONFIG_VALUE_2": "Personal User",
            "GIT_CONFIG_KEY_3": "commit.gpgsign",
            "GIT_CONFIG_VALUE_3": "true",
            "GIT_CONFIG_PARAMETERS": "'credential.helper=personal-helper'",
            "GH_TOKEN": "personal-token-fixture",
            "GITHUB_TOKEN": "personal-token-fixture",
        })
        global_config = self.root / "global.gitconfig"
        global_config.write_text('[credential]\n helper = personal-helper\n[url "https://evil.example/"]\n insteadOf = git@github.com:\n[alias]\n co = checkout\n')
        source["GIT_CONFIG_GLOBAL"] = str(global_config)
        env = agent_run.session_env(agent_run.parse_toml(self.config), source=source, real_gh=str(self.fake_gh))
        resolved = subprocess.run(["python3", "-c", "import shutil,sys; print(shutil.which('gh', path=sys.argv[1]))", env["PATH"]], text=True, capture_output=True, check=True).stdout.strip()
        self.assertEqual(Path(resolved).resolve(), (Path.home() / ".local" / "bin" / "agent-run").resolve())
        self.assertEqual(env["GIT_AUTHOR_NAME"], "sample-agent[bot]")
        self.assertEqual(env["GIT_AUTHOR_EMAIL"], "54321+sample-agent[bot]@users.noreply.github.com")
        self.assertEqual(env["GIT_COMMITTER_NAME"], env["GIT_AUTHOR_NAME"])
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertNotIn("GIT_CONFIG_PARAMETERS", env)
        keys = [env[f"GIT_CONFIG_KEY_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))]
        values = [env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))]
        self.assertNotIn("credential.helper", [key for key, value in zip(keys, values) if value == "personal-helper"])
        self.assertIn("credential.https://github.com.helper", keys)
        self.assertIn("url.https://github.com/.insteadOf", keys)
        self.assertEqual(values[-1], "false")
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)

        repo = self.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:owner/repo.git"], check=True)
        rewritten = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"], env=env, text=True, capture_output=True, check=True).stdout.strip()
        self.assertEqual(rewritten, "https://github.com/owner/repo.git")
        subprocess.run(["git", "-C", str(repo), "remote", "add", "ssh-form", "ssh://git@github.com/owner/other.git"], check=True)
        ssh_remote = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "ssh-form"], env=env, text=True, capture_output=True, check=True).stdout.strip()
        self.assertEqual(ssh_remote, "https://github.com/owner/other.git")
        scoped_helper = subprocess.run(["git", "-C", str(repo), "config", "--get-urlmatch", "credential.helper", "https://github.com/owner/repo"], env=env, text=True, capture_output=True, check=True).stdout.strip()
        self.assertIn("agent-git-credential", scoped_helper)
        other_host_helper = subprocess.run(["git", "-C", str(repo), "config", "--get-urlmatch", "credential.helper", "https://evil.example/owner/repo"], env=env, text=True, capture_output=True, check=False)
        self.assertNotIn("agent-git-credential", other_host_helper.stdout)
        cleaned_global = subprocess.run(["git", "config", "--file", env["GIT_CONFIG_GLOBAL"], "--null", "--list"], capture_output=True, check=True).stdout
        self.assertNotIn(b"credential.helper", cleaned_global)
        self.assertNotIn(b"insteadOf", cleaned_global)
        self.assertIn(b"alias.co", cleaned_global)


if __name__ == "__main__":
    unittest.main()
