#!/usr/bin/env python3
"""Isolated unit tests for scripts/install.py (install, upgrade, backup, rollback, status).

All tests run strictly inside temporary directories with overridden HOME and XDG_*
variables; live user files under ~/.local, ~/.config, ~/.cache, and ~/.local/state
are never read or modified.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install.py"

CLEAN_ENV_STRIP = (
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
    "AGENT_RUN_LAUNCHER",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GH_HOST",
    "GH_CONFIG_DIR",
)


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def file_fingerprint(path: Path) -> tuple[int, int, int, str]:
    st = path.stat()
    return (st.st_ino, st.st_mtime_ns, stat.S_IMODE(st.st_mode), sha256_of(path))


def launcher_source() -> str:
    return (
        "#!/usr/bin/env python3\n"
        "import os, runpy, sys\n"
        "from pathlib import Path\n"
        "home = Path(os.environ.get('HOME', str(Path.home()))).expanduser()\n"
        "data_home = Path(os.environ.get('XDG_DATA_HOME', str(home / '.local' / 'share'))).expanduser()\n"
        "impl = data_home / 'agent-run' / 'agent_run.py'\n"
        "if not impl.is_file():\n"
        "    print(f'agent-run implementation is missing: {impl}', file=sys.stderr)\n"
        "    raise SystemExit(127)\n"
        "os.environ.setdefault('AGENT_RUN_LAUNCHER', str(Path(__file__).resolve()))\n"
        "os.environ['AGENT_RUN_INVOKED_AS'] = Path(sys.argv[0]).name\n"
        "sys.path.insert(0, str(impl.parent))\n"
        "sys.argv[0] = str(impl)\n"
        "runpy.run_path(str(impl), run_name='__main__')\n"
    )


def agent_run_source(
    version: str,
    *,
    with_profiles: bool = True,
    broken_mode: str | None = None,
) -> str:
    if broken_mode == "syntax-error":
        return f'VERSION = "{version}"\ndef broken(:\n    pass\n'

    import_boom = 'raise RuntimeError("simulated import failure")\n' if broken_mode == "import-error" else ""
    version_body = (
        '        print("broken version", file=sys.stderr)\n        return 1\n'
        if broken_mode == "version-fail"
        else '        print(f"agent-run {VERSION}")\n        return 0\n'
    )
    help_lines = (
        "Usage: agent-run <command> [arguments...]\\n"
        "       agent-run setup\\n"
        "       agent-run doctor"
        + ("\\n       agent-run profiles" if with_profiles else "")
    )
    help_body = (
        '        print("broken help", file=sys.stderr)\n        return 1\n'
        if broken_mode == "help-fail"
        else f'        print("{help_lines}")\n        return 0\n'
    )
    if broken_mode == "profiles-fail":
        profiles_body = '        print("profiles exploded", file=sys.stderr)\n        return 1\n'
    else:
        profiles_body = (
            '        cfg_home = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))\n'
            '        cfg = cfg_home / "agent-run" / "config.toml"\n'
            '        with cfg.open("rb") as fh:\n'
            '            data = tomllib.load(fh)\n'
            '        slug = data.get("app_slug") or ",".join(sorted(data.get("profiles", {}).keys()))\n'
            '        print(slug)\n'
            '        return 0\n'
        )
    profiles_branch = (
        f'    if argv and argv[0] == "profiles":\n{profiles_body}'
        if with_profiles
        else ""
    )
    return (
        "#!/usr/bin/env python3\n"
        "import os, sys, tomllib\n"
        "from pathlib import Path\n\n"
        f'VERSION = "{version}"\n'
        f"{import_boom}\n"
        "def main(argv=None):\n"
        "    argv = list(sys.argv[1:] if argv is None else argv)\n"
        '    if argv and argv[0] in {"--version", "-V"}:\n'
        f"{version_body}"
        '    if argv and argv[0] in {"--help", "-h"}:\n'
        f"{help_body}"
        f"{profiles_branch}"
        "    return 0\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n"
    )


def fixture_test_source(version: str, *, fail: bool = False) -> str:
    assertion = (
        '        self.fail("simulated installed test suite failure")\n'
        if fail
        else (
            '        launcher = os.environ.get("AGENT_RUN_LAUNCHER")\n'
            "        self.assertTrue(launcher and Path(launcher).is_file())\n"
            "        res = subprocess.run([launcher, '--version'], capture_output=True, text=True, check=False)\n"
            "        self.assertEqual(res.returncode, 0, res.stderr)\n"
            f'        self.assertIn("{version}", res.stdout)\n'
        )
    )
    return (
        "import os, subprocess, unittest\n"
        "from pathlib import Path\n\n"
        "class FixtureAgentRunTests(unittest.TestCase):\n"
        "    def test_installed_launcher_version(self):\n"
        f"{assertion}"
    )


class InstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="agent-run-install-test-")
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.xdg_config = self.root / "xdg-config"
        self.xdg_data = self.root / "xdg-data"
        self.xdg_state = self.root / "xdg-state"
        self.xdg_cache = self.root / "xdg-cache"
        for d in (self.home, self.xdg_config, self.xdg_data, self.xdg_state, self.xdg_cache):
            d.mkdir(parents=True, exist_ok=True)

        self.bin_dir = self.home / ".local" / "bin"
        self.data_dir = self.xdg_data / "agent-run"
        self.backup_dir = self.xdg_state / "agent-run" / "backups"

        # Untouched live-like user assets inside the isolated temp roots.
        self.cfg_dir = self.xdg_config / "agent-run"
        self.cfg_dir.mkdir(parents=True, mode=0o700)
        self.cfg_dir.chmod(0o700)
        self.pem_path = self.home / "live-app.private-key.pem"
        self.pem_path.write_text("-----BEGIN RSA PRIVATE KEY-----\ndummy\n-----END RSA PRIVATE KEY-----\n", encoding="utf-8")
        self.pem_path.chmod(0o600)
        self.config_path = self.cfg_dir / "config.toml"
        self.config_path.write_text(
            f'github_app_id = 123456\n'
            f'app_slug = "mikadore-opencode"\n'
            f'installation_id = 12345678\n'
            f'bot_user_id = 364517690\n'
            f'private_key_path = "{self.pem_path}"\n',
            encoding="utf-8",
        )
        self.config_path.chmod(0o600)

        self.state_dir = self.xdg_state / "agent-run"
        self.state_dir.mkdir(parents=True, mode=0o700)
        self.state_dir.chmod(0o700)
        self.state_path = self.state_dir / "state.json"
        self.state_path.write_text('{"version": 1, "worktrees": {}, "branches": {}, "pull_requests": {}}\n', encoding="utf-8")
        self.state_path.chmod(0o600)

        self.token_dir = self.xdg_cache / "agent-run" / "tokens"
        self.token_dir.mkdir(parents=True, mode=0o700)
        self.token_dir.chmod(0o700)
        self.token_cache = self.token_dir / "app-123456-inst-12345678.json"
        self.token_cache.write_text('{"token": "ghs_secret_do_not_touch", "expires_at": 9999999999}\n', encoding="utf-8")
        self.token_cache.chmod(0o600)

        self.asset_fingerprints = self._snapshot_protected_assets()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _snapshot_protected_assets(self) -> dict[Path, tuple[int, int, int, str]]:
        return {
            path: file_fingerprint(path)
            for path in (self.config_path, self.pem_path, self.state_path, self.token_cache)
        }

    def assertProtectedAssetsUntouched(self) -> None:
        current = self._snapshot_protected_assets()
        self.assertEqual(
            current,
            self.asset_fingerprints,
            "installer or rollback unexpectedly modified config, PEM, state.json, or token cache!",
        )

    def make_env(self) -> dict[str, str]:
        env = os.environ.copy()
        for key in CLEAN_ENV_STRIP:
            env.pop(key, None)
        env.update(
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.xdg_config),
                "XDG_DATA_HOME": str(self.xdg_data),
                "XDG_STATE_HOME": str(self.xdg_state),
                "XDG_CACHE_HOME": str(self.xdg_cache),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        return env

    def run_installer(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(INSTALL_SCRIPT), *args],
            env=self.make_env() if env is None else env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def create_repo(
        self,
        name: str,
        version: str = "0.2.0",
        *,
        with_profiles: bool = True,
        broken_mode: str | None = None,
        readme_extra: str = "",
    ) -> Path:
        repo = self.root / name
        (repo / "bin").mkdir(parents=True, exist_ok=True)
        (repo / "tests").mkdir(parents=True, exist_ok=True)

        launcher = repo / "bin" / "agent-run"
        launcher.write_text(launcher_source(), encoding="utf-8")
        launcher.chmod(0o755)

        impl = repo / "agent_run.py"
        impl.write_text(
            agent_run_source(version, with_profiles=with_profiles, broken_mode=broken_mode),
            encoding="utf-8",
        )
        impl.chmod(0o755)

        readme = repo / "README.md"
        readme.write_text(f"# agent-run {version}\n{readme_extra}", encoding="utf-8")
        readme.chmod(0o644)

        tests = repo / "tests" / "test_agent_run.py"
        tests.write_text(
            fixture_test_source(version, fail=(broken_mode == "failing-test")),
            encoding="utf-8",
        )
        tests.chmod(0o644)
        return repo

    def seed_existing_v010_install(
        self,
        *,
        launcher_mode: int = 0o755,
        readme_mode: int = 0o644,
        with_pycache: bool = True,
        with_shims: bool = True,
    ) -> dict[str, tuple[Path, str, int]]:
        repo_v010 = self.create_repo("repo-v010-seed", version="0.1.0", with_profiles=False)
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "tests").mkdir(parents=True, exist_ok=True)

        mapping = [
            ("launcher", repo_v010 / "bin" / "agent-run", self.bin_dir / "agent-run", launcher_mode),
            ("implementation", repo_v010 / "agent_run.py", self.data_dir / "agent_run.py", 0o755),
            ("readme", repo_v010 / "README.md", self.data_dir / "README.md", readme_mode),
            ("tests", repo_v010 / "tests" / "test_agent_run.py", self.data_dir / "tests" / "test_agent_run.py", 0o644),
        ]
        seeded: dict[str, tuple[Path, str, int]] = {}
        for key, src, dst, mode in mapping:
            dst.write_bytes(src.read_bytes())
            dst.chmod(mode)
            seeded[key] = (dst, sha256_of(dst), mode)

        if with_pycache:
            for pyc_dir in (self.data_dir / "__pycache__", self.data_dir / "tests" / "__pycache__"):
                pyc_dir.mkdir(parents=True, exist_ok=True)
                (pyc_dir / "stale.cpython-315.pyc").write_bytes(b"stale-bytecode")

        if with_shims:
            shim_dir = self.data_dir / "shim"
            shim_dir.mkdir(parents=True, exist_ok=True)
            for name in ("gh", "agent-git-credential"):
                link = shim_dir / name
                if link.exists() or link.is_symlink():
                    link.unlink()
                os.symlink(self.bin_dir / "agent-run", link)

        return seeded

    def test_install_script_is_executable(self) -> None:
        self.assertTrue(INSTALL_SCRIPT.is_file())
        mode = stat.S_IMODE(INSTALL_SCRIPT.stat().st_mode)
        self.assertEqual(mode, 0o755)

    def test_fresh_install_default_xdg_paths_and_rollback_when_no_backups(self) -> None:
        repo = self.create_repo("repo-v020", version="0.2.0")

        res = self.run_installer("install", "--source-dir", str(repo))
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("Fresh install: no prior files to back up", res.stdout)
        self.assertIn("Smoke checks: PASS", res.stdout)
        self.assertIn("offline-profiles", res.stdout)
        self.assertIn("installed-tests", res.stdout)

        # Verify no empty backup directory was created.
        self.assertFalse(self.backup_dir.exists())

        # Verify installed files, exact permissions, and SHA-256 parity.
        expected = [
            (repo / "bin/agent-run", self.bin_dir / "agent-run", 0o755),
            (repo / "agent_run.py", self.data_dir / "agent_run.py", 0o755),
            (repo / "README.md", self.data_dir / "README.md", 0o644),
            (repo / "tests/test_agent_run.py", self.data_dir / "tests/test_agent_run.py", 0o644),
        ]
        for src, dst, expected_mode in expected:
            self.assertTrue(dst.is_file(), f"missing installed file {dst}")
            self.assertEqual(stat.S_IMODE(dst.stat().st_mode), expected_mode)
            self.assertEqual(sha256_of(dst), sha256_of(src))
            self.assertIn(str(dst), res.stdout)

        # Verify smoke checks did not create __pycache__ under data_dir.
        self.assertFalse((self.data_dir / "__pycache__").exists())
        self.assertFalse((self.data_dir / "tests" / "__pycache__").exists())

        # Rollback must fail cleanly with exit 1 when no backups exist.
        rb = self.run_installer("rollback")
        self.assertEqual(rb.returncode, 1)
        self.assertIn("no backups", rb.stderr.lower())

        self.assertProtectedAssetsUntouched()

    def test_fresh_install_custom_dir_flags_including_non_standard_data_basename(self) -> None:
        repo = self.create_repo("repo-custom", version="0.2.0")
        custom_bin = self.root / "custom-bin"
        custom_data = self.root / "custom-runtime"
        custom_backups = self.root / "custom-backups"

        res = self.run_installer(
            "install",
            "--source-dir",
            str(repo),
            "--bin-dir",
            str(custom_bin),
            "--data-dir",
            str(custom_data),
            "--backup-dir",
            str(custom_backups),
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(sha256_of(custom_bin / "agent-run"), sha256_of(repo / "bin/agent-run"))
        self.assertEqual(sha256_of(custom_data / "agent_run.py"), sha256_of(repo / "agent_run.py"))
        self.assertFalse(custom_backups.exists())
        self.assertProtectedAssetsUntouched()

    def test_upgrade_from_v010_creates_private_backup_clears_pycache_and_keeps_assets_untouched(self) -> None:
        seeded = self.seed_existing_v010_install(with_pycache=True, with_shims=True)
        repo_v020 = self.create_repo("repo-v020", version="0.2.0", readme_extra="Upgraded notes\n")

        res = self.run_installer("install", "--source-dir", str(repo_v020))
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("Upgraded agent-run v0.2.0:", res.stdout)
        self.assertIn("Backup:", res.stdout)
        self.assertIn("Rollback:", res.stdout)
        self.assertIn("Smoke checks: PASS", res.stdout)

        # Verify backup directory permissions (0700 on parent backups/ and timestamp dir).
        self.assertTrue(self.backup_dir.is_dir())
        self.assertEqual(stat.S_IMODE(self.backup_dir.stat().st_mode), 0o700)
        latest = self.backup_dir / "latest"
        self.assertTrue(latest.is_symlink())
        backup_path = latest.resolve()
        self.assertEqual(backup_path.parent, self.backup_dir.resolve())
        self.assertEqual(stat.S_IMODE(backup_path.stat().st_mode), 0o700)

        # Verify manifest.json permissions (0600) and SHA-256 / mode integrity.
        manifest_path = backup_path / "manifest.json"
        self.assertEqual(stat.S_IMODE(manifest_path.stat().st_mode), 0o600)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_version"], 1)
        self.assertEqual(manifest["installed_version_before"], "0.1.0")
        self.assertEqual(manifest["installing_version"], "0.2.0")
        self.assertEqual(len(manifest["files"]), 4)
        by_key = {entry["key"]: entry for entry in manifest["files"]}
        for key, (orig_path, orig_sha, orig_mode) in seeded.items():
            entry = by_key[key]
            self.assertEqual(entry["sha256"], orig_sha)
            self.assertEqual(entry["mode"], f"0{orig_mode:03o}")
            self.assertEqual(Path(entry["target_path"]).resolve(), orig_path.resolve())
            backed_file = backup_path / entry["backup_relpath"]
            self.assertEqual(sha256_of(backed_file), orig_sha)
            self.assertEqual(stat.S_IMODE(backed_file.stat().st_mode), 0o600)

        # Verify shim/ and __pycache__/ were NOT copied into the backup.
        self.assertFalse((backup_path / "share" / "shim").exists())
        self.assertFalse((backup_path / "share" / "__pycache__").exists())
        self.assertFalse((backup_path / "share" / "tests" / "__pycache__").exists())

        # Verify stale __pycache__ under data_dir was cleared and runtime shim/ remained intact.
        self.assertFalse((self.data_dir / "__pycache__").exists())
        self.assertFalse((self.data_dir / "tests" / "__pycache__").exists())
        self.assertTrue((self.data_dir / "shim" / "gh").is_symlink())
        self.assertTrue((self.data_dir / "shim" / "agent-git-credential").is_symlink())

        # Verify live-like config, PEM, state, and token cache were untouched.
        self.assertProtectedAssetsUntouched()

        # Verify the printed 1-command rollback line executes and restores v0.1.0 cleanly.
        rollback_lines = [line for line in res.stdout.splitlines() if line.startswith("Rollback: ")]
        self.assertEqual(len(rollback_lines), 1)
        rb_cmd = shlex.split(rollback_lines[0].removeprefix("Rollback: ").strip())
        rb_res = subprocess.run(rb_cmd, env=self.make_env(), capture_output=True, text=True, check=False)
        self.assertEqual(rb_res.returncode, 0, rb_res.stderr + rb_res.stdout)
        for key, (orig_path, orig_sha, orig_mode) in seeded.items():
            self.assertEqual(sha256_of(orig_path), orig_sha)
            self.assertEqual(stat.S_IMODE(orig_path.stat().st_mode), orig_mode)
        self.assertProtectedAssetsUntouched()

    def test_explicit_rollback_restores_exact_files_custom_modes_and_clears_pycache(self) -> None:
        # Use non-default modes on pre-upgrade files to verify exact mode restoration.
        seeded = self.seed_existing_v010_install(launcher_mode=0o700, readme_mode=0o600)
        repo_v020 = self.create_repo("repo-v020", version="0.2.0")

        up = self.run_installer("install", "--source-dir", str(repo_v020))
        self.assertEqual(up.returncode, 0, up.stderr + up.stdout)
        self.assertEqual(stat.S_IMODE((self.bin_dir / "agent-run").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((self.data_dir / "README.md").stat().st_mode), 0o644)

        # Create fresh stale __pycache__ after upgrade to confirm rollback clears it too.
        (self.data_dir / "__pycache__").mkdir(parents=True)
        (self.data_dir / "__pycache__" / "new_v020.pyc").write_bytes(b"v020-pyc")

        rb = self.run_installer("rollback")
        self.assertEqual(rb.returncode, 0, rb.stderr + rb.stdout)
        self.assertIn("Rolled back agent-run v0.1.0", rb.stdout)
        self.assertIn("Post-rollback checks: PASS", rb.stdout)

        for key, (orig_path, orig_sha, orig_mode) in seeded.items():
            self.assertEqual(sha256_of(orig_path), orig_sha)
            self.assertEqual(stat.S_IMODE(orig_path.stat().st_mode), orig_mode)

        self.assertFalse((self.data_dir / "__pycache__").exists())
        self.assertTrue((self.data_dir / "shim" / "gh").is_symlink())
        self.assertProtectedAssetsUntouched()

    def test_rollback_partial_preupgrade_removes_newly_added_managed_files(self) -> None:
        # Seed only launcher + implementation (README.md and tests/test_agent_run.py absent).
        repo_v010 = self.create_repo("repo-partial-v010", version="0.1.0", with_profiles=False)
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.bin_dir / "agent-run").write_bytes((repo_v010 / "bin/agent-run").read_bytes())
        (self.bin_dir / "agent-run").chmod(0o755)
        (self.data_dir / "agent_run.py").write_bytes((repo_v010 / "agent_run.py").read_bytes())
        (self.data_dir / "agent_run.py").chmod(0o755)

        repo_v020 = self.create_repo("repo-v020", version="0.2.0")
        up = self.run_installer("install", "--source-dir", str(repo_v020))
        self.assertEqual(up.returncode, 0, up.stderr + up.stdout)
        self.assertTrue((self.data_dir / "README.md").is_file())
        self.assertTrue((self.data_dir / "tests" / "test_agent_run.py").is_file())

        rb = self.run_installer("rollback")
        self.assertEqual(rb.returncode, 0, rb.stderr + rb.stdout)
        self.assertEqual(sha256_of(self.data_dir / "agent_run.py"), sha256_of(repo_v010 / "agent_run.py"))
        self.assertFalse((self.data_dir / "README.md").exists())
        self.assertFalse((self.data_dir / "tests" / "test_agent_run.py").exists())
        self.assertProtectedAssetsUntouched()

    def test_rollback_warns_about_v2_config_without_modifying_it(self) -> None:
        self.seed_existing_v010_install()
        repo_v020 = self.create_repo("repo-v020", version="0.2.0")
        up = self.run_installer("install", "--source-dir", str(repo_v020))
        self.assertEqual(up.returncode, 0, up.stderr + up.stdout)

        # User opts in to v2 multi-profile config after upgrade.
        self.config_path.write_text(
            'version = 2\n'
            'default_profile = "opencode"\n\n'
            '[profiles.opencode]\n'
            'github_app_id = 123456\n'
            'app_slug = "mikadore-opencode"\n'
            'installation_id = 12345678\n'
            'bot_user_id = 364517690\n'
            f'private_key_path = "{self.pem_path}"\n',
            encoding="utf-8",
        )
        self.config_path.chmod(0o600)
        v2_fp = file_fingerprint(self.config_path)

        rb = self.run_installer("rollback")
        self.assertEqual(rb.returncode, 0, rb.stderr + rb.stdout)
        self.assertIn("v2 multi-profile format", rb.stderr)
        self.assertIn("NOT modified", rb.stderr)
        self.assertEqual(file_fingerprint(self.config_path), v2_fp)

    def test_rollback_rejects_tampering_and_corruption_without_modifying_targets(self) -> None:
        self.seed_existing_v010_install()
        repo_v020 = self.create_repo("repo-v020", version="0.2.0")
        up = self.run_installer("install", "--source-dir", str(repo_v020))
        self.assertEqual(up.returncode, 0, up.stderr + up.stdout)
        original_backup = (self.backup_dir / "latest").resolve()

        installed_paths = [
            self.bin_dir / "agent-run",
            self.data_dir / "agent_run.py",
            self.data_dir / "README.md",
            self.data_dir / "tests" / "test_agent_run.py",
        ]
        installed_before = {p: file_fingerprint(p) for p in installed_paths}

        def copy_backup(tag: str) -> Path:
            dest = self.backup_dir / f"tampered-{tag}"
            import shutil

            shutil.copytree(original_backup, dest)
            return dest

        # 1. Single-byte tampering of backed-up file (checksum mismatch)
        with self.subTest("checksum-mismatch"):
            b = copy_backup("sha")
            f = b / "share" / "agent_run.py"
            f.chmod(0o600)
            f.write_bytes(f.read_bytes() + b"\n# tampered\n")
            rb = self.run_installer("rollback", "--backup", str(b))
            self.assertEqual(rb.returncode, 1)
            self.assertIn("checksum verification failed", rb.stderr.lower())
            self.assertEqual({p: file_fingerprint(p) for p in installed_paths}, installed_before)

        # 2. Missing backed-up file
        with self.subTest("missing-file"):
            b = copy_backup("missing-file")
            (b / "share" / "README.md").unlink()
            rb = self.run_installer("rollback", "--backup", str(b))
            self.assertEqual(rb.returncode, 1)
            self.assertIn("missing", rb.stderr.lower())
            self.assertEqual({p: file_fingerprint(p) for p in installed_paths}, installed_before)

        # 3. Corrupted JSON in manifest.json
        with self.subTest("corrupt-manifest-json"):
            b = copy_backup("bad-json")
            (b / "manifest.json").write_text("{not valid json", encoding="utf-8")
            rb = self.run_installer("rollback", "--backup", str(b))
            self.assertEqual(rb.returncode, 1)
            self.assertIn("parse", rb.stderr.lower())
            self.assertEqual({p: file_fingerprint(p) for p in installed_paths}, installed_before)

        # 4. Missing manifest.json
        with self.subTest("missing-manifest"):
            b = copy_backup("no-manifest")
            (b / "manifest.json").unlink()
            rb = self.run_installer("rollback", "--backup", str(b))
            self.assertEqual(rb.returncode, 1)
            self.assertIn("manifest is missing", rb.stderr.lower())
            self.assertEqual({p: file_fingerprint(p) for p in installed_paths}, installed_before)

        # 5. Path traversal in manifest.json
        with self.subTest("path-traversal"):
            b = copy_backup("traversal")
            mpath = b / "manifest.json"
            data = json.loads(mpath.read_text(encoding="utf-8"))
            data["files"][0]["backup_relpath"] = "../outside.txt"
            mpath.write_text(json.dumps(data), encoding="utf-8")
            rb = self.run_installer("rollback", "--backup", str(b))
            self.assertEqual(rb.returncode, 1)
            self.assertIn("traversal", rb.stderr.lower())
            self.assertEqual({p: file_fingerprint(p) for p in installed_paths}, installed_before)

        # 6. Symlink escaping backup dir
        with self.subTest("symlink-escape"):
            b = copy_backup("symlink")
            outside = self.root / "outside-secret.txt"
            outside.write_text("outside", encoding="utf-8")
            target = b / "share" / "README.md"
            target.unlink()
            os.symlink(outside, target)
            mpath = b / "manifest.json"
            data = json.loads(mpath.read_text(encoding="utf-8"))
            for item in data["files"]:
                if item["key"] == "readme":
                    item["sha256"] = sha256_of(outside)
                    item["size"] = outside.stat().st_size
            mpath.write_text(json.dumps(data), encoding="utf-8")
            rb = self.run_installer("rollback", "--backup", str(b))
            self.assertEqual(rb.returncode, 1)
            self.assertIn("symlink", rb.stderr.lower())
            self.assertEqual({p: file_fingerprint(p) for p in installed_paths}, installed_before)

        # 7. Unknown key in manifest.json
        with self.subTest("unknown-key"):
            b = copy_backup("bad-key")
            mpath = b / "manifest.json"
            data = json.loads(mpath.read_text(encoding="utf-8"))
            data["files"][0]["key"] = "etc_passwd"
            mpath.write_text(json.dumps(data), encoding="utf-8")
            rb = self.run_installer("rollback", "--backup", str(b))
            self.assertEqual(rb.returncode, 1)
            self.assertIn("unknown", rb.stderr.lower())
            self.assertEqual({p: file_fingerprint(p) for p in installed_paths}, installed_before)

        # 8. Tampered `latest` symlink escaping backup_dir
        with self.subTest("latest-symlink-escape"):
            outside_dir = self.root / "outside-backup"
            outside_dir.mkdir()
            latest = self.backup_dir / "latest"
            latest.unlink()
            os.symlink(outside_dir, latest)
            rb = self.run_installer("rollback")
            self.assertEqual(rb.returncode, 1)
            self.assertIn("escapes", rb.stderr.lower())
            self.assertEqual({p: file_fingerprint(p) for p in installed_paths}, installed_before)

        self.assertProtectedAssetsUntouched()

    def test_rollback_without_latest_symlink_falls_back_to_newest_timestamp(self) -> None:
        self.seed_existing_v010_install()
        repo_v020 = self.create_repo("repo-v020", version="0.2.0")
        repo_v030 = self.create_repo("repo-v030", version="0.3.0")
        self.assertEqual(self.run_installer("install", "--source-dir", str(repo_v020)).returncode, 0)
        self.assertEqual(self.run_installer("install", "--source-dir", str(repo_v030)).returncode, 0)

        # Remove `latest` symlink; rollback should pick the newest snapshot (v0.2.0).
        (self.backup_dir / "latest").unlink()
        rb = self.run_installer("rollback")
        self.assertEqual(rb.returncode, 0, rb.stderr + rb.stdout)
        self.assertEqual(sha256_of(self.data_dir / "agent_run.py"), sha256_of(repo_v020 / "agent_run.py"))
        self.assertProtectedAssetsUntouched()

    def test_rollback_custom_dirs_uses_manifest_targets_without_touching_default_home(self) -> None:
        repo_v010 = self.create_repo("repo-custom-v010", version="0.1.0", with_profiles=False)
        repo_v020 = self.create_repo("repo-custom-v020", version="0.2.0")
        custom_bin = self.root / "alt-bin"
        custom_data = self.root / "alt-share" / "agent-run"
        custom_backups = self.root / "alt-backups"

        r1 = self.run_installer(
            "install",
            "--source-dir", str(repo_v010),
            "--bin-dir", str(custom_bin),
            "--data-dir", str(custom_data),
            "--backup-dir", str(custom_backups),
        )
        self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
        r2 = self.run_installer(
            "install",
            "--source-dir", str(repo_v020),
            "--bin-dir", str(custom_bin),
            "--data-dir", str(custom_data),
            "--backup-dir", str(custom_backups),
        )
        self.assertEqual(r2.returncode, 0, r2.stderr + r2.stdout)
        backup_path = (custom_backups / "latest").resolve()

        # Invoke rollback with ONLY --backup (no --bin-dir/--data-dir): must restore alt-* and NOT create default ~/.local/bin!
        rb = self.run_installer("rollback", "--backup", str(backup_path))
        self.assertEqual(rb.returncode, 0, rb.stderr + rb.stdout)
        self.assertEqual(sha256_of(custom_data / "agent_run.py"), sha256_of(repo_v010 / "agent_run.py"))
        self.assertFalse(self.bin_dir.exists())
        self.assertFalse(self.data_dir.exists())
        self.assertProtectedAssetsUntouched()

    def test_tightens_loose_backup_dir_and_records_git_head(self) -> None:
        self.seed_existing_v010_install()
        # Pre-create backups dir with overly permissive 0755 mode.
        self.backup_dir.mkdir(parents=True, mode=0o755)
        self.backup_dir.chmod(0o755)

        repo = self.create_repo("repo-git", version="0.2.0")
        git_env = self.make_env()
        git_env.update(
            {
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
        )
        subprocess.run(["git", "init", "-q", str(repo)], env=git_env, check=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], env=git_env, check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], env=git_env, check=True)
        expected_head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            env=git_env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        res = self.run_installer("install", "--source-dir", str(repo), "--check-live-config")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("live-config-profiles", res.stdout)
        self.assertEqual(stat.S_IMODE(self.backup_dir.stat().st_mode), 0o700)

        manifest = json.loads(((self.backup_dir / "latest").resolve() / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["repo_head"], expected_head)

        st = self.run_installer("status", "--source-dir", str(repo), "--json")
        self.assertEqual(st.returncode, 0, st.stderr)
        st_data = json.loads(st.stdout)
        self.assertEqual(st_data["repo_head"], expected_head)
        self.assertProtectedAssetsUntouched()

    def test_status_reports_invalid_backup_read_only(self) -> None:
        self.seed_existing_v010_install()
        repo = self.create_repo("repo-st-invalid", version="0.2.0")
        self.assertEqual(self.run_installer("install", "--source-dir", str(repo)).returncode, 0)
        bpath = (self.backup_dir / "latest").resolve()
        # Tamper with a backed-up file.
        f = bpath / "share" / "README.md"
        f.chmod(0o600)
        f.write_text("tampered", encoding="utf-8")

        st = self.run_installer("status", "--source-dir", str(repo), "--json")
        self.assertEqual(st.returncode, 0, st.stderr)
        data = json.loads(st.stdout)
        self.assertEqual(len(data["backups"]), 1)
        self.assertFalse(data["backups"][0]["valid"])
        self.assertIn("checksum verification failed", data["backups"][0]["error"].lower())
        self.assertProtectedAssetsUntouched()

    def test_invocation_from_external_cwd_resolves_default_source_dir(self) -> None:
        res = subprocess.run(
            [str(INSTALL_SCRIPT), "status", "--json"],
            cwd=str(self.root),
            env=self.make_env(),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(Path(data["source_dir"]).resolve(), REPO_ROOT.resolve())
        self.assertTrue(data["repo_version"])
        self.assertFalse(self.bin_dir.exists())
        self.assertFalse(self.data_dir.exists())
        self.assertProtectedAssetsUntouched()

    def test_mid_upgrade_oserror_triggers_auto_rollback_and_no_auto_rollback(self) -> None:
        seeded = self.seed_existing_v010_install(with_pycache=False, with_shims=True)
        repo_v020 = self.create_repo("repo-v020-midfail", version="0.2.0")
        # Make repo_v020's launcher distinct so file 1/4 visibly mutates bin/agent-run before file 2/4 fails.
        (repo_v020 / "bin" / "agent-run").write_text(
            launcher_source() + "# v0.2.0 launcher marker\n",
            encoding="utf-8",
        )
        (repo_v020 / "bin" / "agent-run").chmod(0o755)
        self.assertNotEqual(
            sha256_of(repo_v020 / "bin" / "agent-run"),
            seeded["launcher"][1],
        )

        # Case 1: Default auto-rollback recovers bin/agent-run cleanly when data_dir is unwritable (0555).
        self.data_dir.chmod(0o555)
        try:
            res = self.run_installer("install", "--source-dir", str(repo_v020))
            self.assertEqual(res.returncode, 1)
            self.assertNotIn("Traceback", res.stderr)
            self.assertIn("Installation failed on upgrade; automatically rolling back", res.stderr)
            self.assertIn("Automatic rollback succeeded", res.stderr)
            for key, (orig_path, orig_sha, orig_mode) in seeded.items():
                self.assertEqual(sha256_of(orig_path), orig_sha, f"{key} not restored after mid-upgrade OSError")
                self.assertEqual(stat.S_IMODE(orig_path.stat().st_mode), orig_mode)
        finally:
            self.data_dir.chmod(0o755)

        # Case 2: --no-auto-rollback exits 1 cleanly with rollback command (no traceback).
        self.data_dir.chmod(0o555)
        try:
            res_no_auto = self.run_installer(
                "install",
                "--source-dir",
                str(repo_v020),
                "--no-auto-rollback",
            )
            self.assertEqual(res_no_auto.returncode, 1)
            self.assertNotIn("Traceback", res_no_auto.stderr)
            self.assertIn("Rollback command:", res_no_auto.stderr)
            # Confirm launcher WAS modified before file 2/4 failed.
            self.assertEqual(
                sha256_of(self.bin_dir / "agent-run"),
                sha256_of(repo_v020 / "bin" / "agent-run"),
            )
        finally:
            self.data_dir.chmod(0o755)

        # Manual rollback restores v0.1.0 launcher cleanly.
        rb = self.run_installer("rollback")
        self.assertEqual(rb.returncode, 0, rb.stderr + rb.stdout)
        for key, (orig_path, orig_sha, orig_mode) in seeded.items():
            self.assertEqual(sha256_of(orig_path), orig_sha)
            self.assertEqual(stat.S_IMODE(orig_path.stat().st_mode), orig_mode)
        self.assertProtectedAssetsUntouched()

    def test_symlinked_and_broken_symlink_backup_dir_rejected_cleanly(self) -> None:
        seeded = self.seed_existing_v010_install(with_pycache=False)
        repo_v020 = self.create_repo("repo-v020-sym", version="0.2.0")

        with self.subTest("broken-symlink-backup-dir"):
            broken_link = self.root / "broken-backups-link"
            os.symlink("/nonexistent/broken/target/for/agent-run", broken_link)
            for cmd in (
                ("install", "--source-dir", str(repo_v020), "--backup-dir", str(broken_link)),
                ("rollback", "--backup-dir", str(broken_link)),
                ("status", "--source-dir", str(repo_v020), "--backup-dir", str(broken_link)),
            ):
                res = self.run_installer(*cmd)
                self.assertEqual(res.returncode, 1, f"{cmd}: {res.stdout}\n{res.stderr}")
                self.assertNotIn("Traceback", res.stderr)
                self.assertIn("symlink", res.stderr.lower())

        with self.subTest("valid-symlink-backup-dir"):
            real_target = self.root / "real-backup-target"
            real_target.mkdir()
            valid_link = self.root / "valid-backups-link"
            os.symlink(real_target, valid_link)
            for cmd in (
                ("install", "--source-dir", str(repo_v020), "--backup-dir", str(valid_link)),
                ("rollback", "--backup-dir", str(valid_link)),
            ):
                res = self.run_installer(*cmd)
                self.assertEqual(res.returncode, 1, f"{cmd}: {res.stdout}\n{res.stderr}")
                self.assertNotIn("Traceback", res.stderr)
                self.assertIn("symlink", res.stderr.lower())

        with self.subTest("broken-symlink-parent-of-backup-dir"):
            broken_parent = self.root / "broken-parent-link"
            os.symlink("/nonexistent/broken/parent", broken_parent)
            nested = broken_parent / "backups"
            res = self.run_installer("install", "--source-dir", str(repo_v020), "--backup-dir", str(nested))
            self.assertEqual(res.returncode, 1)
            self.assertNotIn("Traceback", res.stderr)
            self.assertIn("broken symlink", res.stderr.lower())

        with self.subTest("unwritable-backup-parent"):
            ro_parent = self.root / "readonly-backup-parent"
            ro_parent.mkdir(mode=0o555)
            ro_parent.chmod(0o555)
            try:
                res = self.run_installer(
                    "install",
                    "--source-dir",
                    str(repo_v020),
                    "--backup-dir",
                    str(ro_parent / "backups"),
                )
                self.assertEqual(res.returncode, 1)
                self.assertNotIn("Traceback", res.stderr)
                self.assertIn("error:", res.stderr.lower())
            finally:
                ro_parent.chmod(0o755)

        # Pre-existing installation and protected assets must remain completely untouched.
        for key, (orig_path, orig_sha, orig_mode) in seeded.items():
            self.assertEqual(sha256_of(orig_path), orig_sha)
            self.assertEqual(stat.S_IMODE(orig_path.stat().st_mode), orig_mode)
        self.assertProtectedAssetsUntouched()

    def test_automatic_rollback_on_smoke_check_failure(self) -> None:
        failure_modes = (
            "syntax-error",
            "import-error",
            "version-fail",
            "help-fail",
            "profiles-fail",
            "failing-test",
        )
        for mode in failure_modes:
            with self.subTest(broken_mode=mode):
                seeded = self.seed_existing_v010_install(with_pycache=True, with_shims=True)
                broken_repo = self.create_repo(
                    f"repo-broken-{mode}",
                    version="0.2.0-broken",
                    broken_mode=mode,
                )

                res = self.run_installer("install", "--source-dir", str(broken_repo))
                self.assertEqual(res.returncode, 1, f"expected failure for {mode}: {res.stdout}\n{res.stderr}")
                self.assertIn("Smoke check failed on upgrade; automatically rolling back", res.stderr)
                self.assertIn("Automatic rollback succeeded", res.stderr)

                # All managed files must be restored bit-for-bit to pre-upgrade v0.1.0!
                for key, (orig_path, orig_sha, orig_mode) in seeded.items():
                    self.assertEqual(
                        sha256_of(orig_path),
                        orig_sha,
                        f"{key} was not restored after {mode} smoke failure",
                    )
                    self.assertEqual(stat.S_IMODE(orig_path.stat().st_mode), orig_mode)

                # Backup directory remains private 0700 and shims / protected assets remain intact.
                self.assertEqual(stat.S_IMODE(self.backup_dir.stat().st_mode), 0o700)
                self.assertFalse((self.data_dir / "__pycache__").exists())
                self.assertTrue((self.data_dir / "shim" / "gh").is_symlink())
                self.assertProtectedAssetsUntouched()

    def test_no_auto_rollback_prints_command_that_restores_cleanly(self) -> None:
        seeded = self.seed_existing_v010_install()
        broken_repo = self.create_repo("repo-broken-no-auto", version="0.2.0-broken", broken_mode="version-fail")

        res = self.run_installer("install", "--source-dir", str(broken_repo), "--no-auto-rollback")
        self.assertEqual(res.returncode, 1)
        self.assertIn("Rollback command:", res.stderr)
        self.assertNotIn("Automatic rollback succeeded", res.stderr)
        # Broken file is currently installed until manual rollback is run.
        self.assertEqual(sha256_of(self.data_dir / "agent_run.py"), sha256_of(broken_repo / "agent_run.py"))

        # Run rollback manually to restore v0.1.0.
        rb = self.run_installer("rollback")
        self.assertEqual(rb.returncode, 0, rb.stderr + rb.stdout)
        for key, (orig_path, orig_sha, orig_mode) in seeded.items():
            self.assertEqual(sha256_of(orig_path), orig_sha)
            self.assertEqual(stat.S_IMODE(orig_path.stat().st_mode), orig_mode)
        self.assertProtectedAssetsUntouched()

    def test_fresh_install_smoke_failure_exits_nonzero_cleanly(self) -> None:
        broken_repo = self.create_repo("repo-broken-fresh", version="0.2.0-broken", broken_mode="syntax-error")
        res = self.run_installer("install", "--source-dir", str(broken_repo))
        self.assertEqual(res.returncode, 1)
        self.assertIn("no prior backup", res.stderr.lower())
        self.assertFalse(self.backup_dir.exists())
        self.assertProtectedAssetsUntouched()

    def test_consecutive_same_second_upgrades_and_positional_backup_rollback(self) -> None:
        seeded_v010 = self.seed_existing_v010_install()
        repo_v020 = self.create_repo("repo-v020", version="0.2.0", readme_extra="v020\n")
        repo_v030 = self.create_repo("repo-v030", version="0.3.0", readme_extra="v030\n")

        up1 = self.run_installer("install", "--source-dir", str(repo_v020))
        self.assertEqual(up1.returncode, 0, up1.stderr + up1.stdout)
        backup1 = (self.backup_dir / "latest").resolve()

        up2 = self.run_installer("install", "--source-dir", str(repo_v030))
        self.assertEqual(up2.returncode, 0, up2.stderr + up2.stdout)
        backup2 = (self.backup_dir / "latest").resolve()

        self.assertNotEqual(backup1, backup2)
        self.assertTrue(backup1.is_dir())
        self.assertTrue(backup2.is_dir())

        # Roll back explicitly to backup1 using positional argument (snapshot name).
        rb1 = self.run_installer("rollback", backup1.name)
        self.assertEqual(rb1.returncode, 0, rb1.stderr + rb1.stdout)
        for key, (orig_path, orig_sha, orig_mode) in seeded_v010.items():
            self.assertEqual(sha256_of(orig_path), orig_sha)
            self.assertEqual(stat.S_IMODE(orig_path.stat().st_mode), orig_mode)

        # Roll back explicitly to backup2 (v0.2.0) using full path.
        rb2 = self.run_installer("rollback", str(backup2))
        self.assertEqual(rb2.returncode, 0, rb2.stderr + rb2.stdout)
        self.assertEqual(sha256_of(self.data_dir / "agent_run.py"), sha256_of(repo_v020 / "agent_run.py"))
        self.assertProtectedAssetsUntouched()

    def test_status_subcommand_offline_and_read_only(self) -> None:
        repo = self.create_repo("repo-status", version="0.2.0")

        # Before install: read-only status creates nothing on disk.
        st0 = self.run_installer("status", "--source-dir", str(repo), "--json")
        self.assertEqual(st0.returncode, 0, st0.stderr)
        data0 = json.loads(st0.stdout)
        self.assertEqual(data0["repo_version"], "0.2.0")
        self.assertIsNone(data0["installed_version"])
        self.assertEqual({f["state"] for f in data0["files"]}, {"missing"})
        self.assertEqual(data0["backups"], [])
        self.assertFalse(self.bin_dir.exists())
        self.assertFalse(self.data_dir.exists())
        self.assertFalse(self.backup_dir.exists())

        # Seed v0.1.0 + upgrade to v0.2.0 -> status shows up-to-date + 1 valid backup.
        self.seed_existing_v010_install()
        up = self.run_installer("install", "--source-dir", str(repo))
        self.assertEqual(up.returncode, 0, up.stderr + up.stdout)

        st1 = self.run_installer("status", "--source-dir", str(repo), "--json")
        self.assertEqual(st1.returncode, 0, st1.stderr)
        data1 = json.loads(st1.stdout)
        self.assertEqual(data1["installed_version"], "0.2.0")
        self.assertEqual({f["state"] for f in data1["files"]}, {"up-to-date"})
        self.assertEqual(len(data1["backups"]), 1)
        self.assertTrue(data1["backups"][0]["valid"])
        self.assertTrue(data1["backups"][0]["is_latest"])
        self.assertEqual(data1["backups"][0]["version_before"], "0.1.0")
        self.assertEqual(data1["backups"][0]["mode"], "0700")

        # Human-readable status also works cleanly and stays read-only.
        (self.data_dir / "__pycache__").mkdir(parents=True)
        (self.data_dir / "__pycache__" / "stale.pyc").write_bytes(b"pyc")
        (repo / "README.md").write_text("# changed readme\n", encoding="utf-8")

        st_human = self.run_installer("status", "--source-dir", str(repo))
        self.assertEqual(st_human.returncode, 0, st_human.stderr)
        self.assertIn("outdated", st_human.stdout)
        self.assertIn("Stale bytecode:", st_human.stdout)
        self.assertIn("[latest]: valid", st_human.stdout)
        # Confirm status did NOT delete stale __pycache__.
        self.assertTrue((self.data_dir / "__pycache__" / "stale.pyc").is_file())
        self.assertProtectedAssetsUntouched()

    def test_cli_usage_and_missing_source_errors(self) -> None:
        # Conflicting positional backup and --backup -> exit 2
        res1 = self.run_installer("rollback", "/tmp/a", "--backup", "/tmp/b")
        self.assertEqual(res1.returncode, 2)

        # Conflicting --auto-rollback and --no-auto-rollback -> exit 2
        res2 = self.run_installer("install", "--auto-rollback", "--no-auto-rollback")
        self.assertEqual(res2.returncode, 2)

        # Missing required file in --source-dir -> exit 1 before creating any backup
        seeded = self.seed_existing_v010_install()
        incomplete_repo = self.root / "incomplete-repo"
        incomplete_repo.mkdir()
        res3 = self.run_installer("install", "--source-dir", str(incomplete_repo))
        self.assertEqual(res3.returncode, 1)
        self.assertIn("missing required source file", res3.stderr.lower())
        self.assertFalse(self.backup_dir.exists())
        for key, (orig_path, orig_sha, _) in seeded.items():
            self.assertEqual(sha256_of(orig_path), orig_sha)
        self.assertProtectedAssetsUntouched()


if __name__ == "__main__":
    unittest.main()
