# agent-run

`agent-run` launches local commands and AI coding agents with GitHub App installation identities, cleanly separating **GitHub authentication** (which GitHub App bot owns tokens, PRs, and reviews) from **Git commit attribution** (which harness and model authored a commit). It is provider-independent, stdlib-only Python `>= 3.11`, and works from Bash, xonsh, or any shell without shell functions.

For full architectural rationale and failure-mode specifications, see [docs/design.md](docs/design.md).

## Install, upgrade, backup, and rollback

Install or upgrade from a local checkout using the reproducible installer (preserves executable modes `0755`/`0644`, backs up prior `~/.local/bin/agent-run` and `~/.local/share/agent-run` privately under `$XDG_STATE_HOME/agent-run/backups/` mode `0700` with SHA-256 checksums, runs non-destructive smoke checks, and **never** touches `~/.config/agent-run`, PEM keys, or state):

```bash
./scripts/install.py install
./scripts/install.py status
./scripts/install.py rollback            # 1-command rollback to latest backup
```

### Runtime layout (XDG-aware)
- Launcher: `~/.local/bin/agent-run` (`0755`)
- Implementation, docs, tests, and shims: `${XDG_DATA_HOME:-$HOME/.local/share}/agent-run/`
- Config: `${XDG_CONFIG_HOME:-$HOME/.config}/agent-run/config.toml` (`0600` in `0700` dir)
- Token caches, locks, filtered Git config snapshots, and isolated `gh` config: `${XDG_CACHE_HOME:-$HOME/.cache}/agent-run/` (`0700`, files `0600`)
- Persistent repo/worktree/branch/PR bindings & upgrade backups: `${XDG_STATE_HOME:-$HOME/.local/state}/agent-run/` (`0700`, files `0600`)

The token generator is the `Link-/gh-token` GitHub CLI extension:

```bash
gh extension install Link-/gh-token
agent-run setup
```

## Configuration

`agent-run` works with `1..N` peer GitHub Apps and maintains **zero-touch backward compatibility** with v0.1.0 single-app configurations.

### Legacy flat format (single App — still supported unchanged)

```toml
# ~/.config/agent-run/config.toml
github_app_id = 123456
app_slug = "mikadore-opencode"
installation_id = 12345678
bot_user_id = 364517690
private_key_path = "/home/me/.config/github-app/private-key.pem"
```

### Multi-profile format (`1..N` peer Apps)

Add additional peer Apps safely with `agent-run setup --profile <name>` (verifies token minting before writing; automatically preserves an existing legacy App entry when upgrading to v2):

```toml
# ~/.config/agent-run/config.toml
version = 2
default_profile = "opencode"   # optional; omit to require explicit --profile or binding

[profiles.opencode]
github_app_id = 123456
app_slug = "mikadore-opencode"
installation_id = 12345678
bot_user_id = 364517690
private_key_path = "/home/me/.config/github-app/mikadore-opencode.pem"

[profiles.codex-rev]
github_app_id = 234567
app_slug = "mikadore-codex"
installation_id = 23456789
bot_user_id = 987654321
private_key_path = "/home/me/.config/github-app/mikadore-codex.pem"
```

Manage defaults or update profiles:

```bash
agent-run setup --profile codex-rev                 # add a new peer App
agent-run setup --profile codex-rev --update        # update an existing profile
agent-run setup --profile opencode --set-default    # change default_profile without wizard
agent-run setup --clear-default                     # require explicit --profile or binding
agent-run profiles                                  # offline read-only profile & alias check
agent-run doctor                                    # verify all configured profiles
```

> **Bot identity equality:** Two profiles sharing the same `github_app_id`, `bot_user_id`, or normalized bot login are aliases of the **same bot** and can never review each other's PRs.

## Commit attribution vs. GitHub authentication

Global `agent-run` options must precede the subcommand or wrapped `<command>` (use `--` if launching an external command whose name matches a subcommand):

- `-p, --profile <name>` (or `AGENT_RUN_PROFILE`) selects the GitHub App authentication identity.
- `--harness <name>` (or `AGENT_RUN_HARNESS`) and `--model <name>` (or `AGENT_RUN_MODEL`) set descriptive Git author display metadata:
  - Both set -> `OpenCode (GLM 5.3)`
  - Only `--harness` -> `OpenCode` (**models are never guessed or inferred**)
  - Neither set -> `<app_slug>[bot]` (exact v0.1.0 legacy behavior)
  - `--model` without `--harness`/`AGENT_RUN_HARNESS` -> rejected (exit `2`)
  - `--model ""` clears an inherited model; `--harness ""` clears both harness and model; switching `--harness <Other>` without `--model` drops stale inherited `AGENT_RUN_MODEL`.
- **GitHub email & committer mapping:**
  - `Author` email and `Committer` email are always `<bot_user_id>+<app_slug>[bot]@users.noreply.github.com` so GitHub maps commits cleanly to the real bot account.
  - `Committer` name is `<app_slug>[bot]` (auditing which GitHub App backend executed commits/rebases).
- **Rebase / cherry-pick / amend author preservation:** Git identity is configured via `GIT_CONFIG_COUNT` (`user.*`, `author.*`, `committer.*`) with `GIT_AUTHOR_*`/`GIT_COMMITTER_*` unset, overriding repo-local config while preserving original commit authors across `git rebase`, `git cherry-pick`, and `git commit --amend --no-edit`.

## Profile selection & persistent bindings

Author profile resolution order:
1. CLI `-p` / `--profile <name>`
2. Environment `AGENT_RUN_PROFILE`
3. Persistent binding in `$XDG_STATE_HOME/agent-run/state.json` (branch binding -> worktree binding, rebase-aware)
4. Config `default_profile`, or sole profile when only 1 profile is configured
5. Otherwise fails closed (exit `2`) listing available profiles

Binding commands:

```bash
agent-run status [--json] [--check]                      # offline by default; --check queries reviewDecision
agent-run assign <profile> [--pr <num>] [--branch <br>] [--force]
agent-run reassign <profile> [--pr <num>] [--branch <br>]
agent-run unassign [--pr <num>] [--branch <br>]
agent-run cleanup [--stale] [--caches] [--all] [--dry-run]
```

Concurrent worktrees are isolated by per-session environment variables (`AGENT_RUN_PROFILE`, `AGENT_RUN_MODE`, etc.), `flock`-serialized atomic `state.json` writes, content-addressed Git config snapshots, and per-`(github_app_id, installation_id)` token caches and locks. Automatic pool allocation across agents is intentionally out of scope for v1.

## Fail-closed PR reviews (`agent-run review`)

Use `agent-run review` to launch a **fresh review session** (recommended for independent reviewer context) or run a direct review command:

```bash
agent-run review --profile codex-rev --pr 42 --check
agent-run review --profile codex-rev --pr 42 --harness Codex --model "GPT-5.4" codex
agent-run review --profile codex-rev --pr 42 -- gh pr review 42 --approve -b "Verified."
```

Fail-closed enforcement guarantees:
- Always queries the **actual PR author on GitHub** via authenticated REST API (`GET /repos/{owner}/{repo}/pulls/{pr}`), never trusting local state alone.
- Rejects self-review (same `bot_user_id`, `github_app_id`, or normalized bot login), unknown profiles, unverifiable PR authors, read-only `pull_requests` permissions, missing/broken keys, and cross-PR reviews inside a bound review session.
- Persists `reviewer_profile` on the PR entry **without mutating** worktree/branch/PR `author_profile`.
- Intercepts direct wrapped `gh pr review ...`, `gh api` REST review writes (`.../pulls/<n>/reviews`), and `gh api graphql` review mutations (`addPullRequestReview`/`submitPullRequestReview`), while letting read-only `GET` and `--help` calls pass through.
- Isolates `GH_CONFIG_DIR` to an empty private directory (no `hosts.yml`) and strips `GH_TOKEN`/`GITHUB_TOKEN` so `gh` **never** falls back to personal GitHub credentials.
- Reports GitHub's `reviewDecision` separately from review submission (`--check` / `status --check`): posting a bot review proves submission only, while repository branch protection and rulesets determine whether required approvals are satisfied.

## End-to-end walkthrough: OpenCode (`GLM 5.3` -> `DeepSeek V3`) + Codex review

```bash
# 1. Start feature in a worktree using profile `opencode` (OpenCode + GLM 5.3)
git worktree add ../repo-cache -b codex/cache-isolation master
cd ../repo-cache
agent-run assign opencode
agent-run --harness OpenCode --model "GLM 5.3" git commit -m "feat: per-app token cache"
# Author:    OpenCode (GLM 5.3) <364517690+mikadore-opencode[bot]@users.noreply.github.com>
# Committer: mikadore-opencode[bot] <364517690+mikadore-opencode[bot]@users.noreply.github.com>

# 2. Switch model mid-task to DeepSeek V3 (profile `opencode` stays bound)
agent-run --harness OpenCode --model "DeepSeek V3" git commit -m "test: concurrent locks"
# Author:    OpenCode (DeepSeek V3) <364517690+mikadore-opencode[bot]@users.noreply.github.com>
# Committer: mikadore-opencode[bot] <364517690+mikadore-opencode[bot]@users.noreply.github.com>

# 3. Rebase onto master (both original authors preserved!), push, and open PR #42
agent-run --harness OpenCode --model "DeepSeek V3" git rebase master
agent-run git push -u origin codex/cache-isolation
agent-run gh pr create --fill
# PR #42 opened by mikadore-opencode[bot]; PR #42 auto-bound in state.json

# 4. Self-review is rejected fail-closed
agent-run review --profile opencode --pr 42 -- gh pr review 42 --approve -b "LGTM"
# -> exit 1 (self-review rejected)

# 5. Review via Codex using a second peer GitHub App (`codex-rev`, fresh session)
agent-run review --profile codex-rev --pr 42 --harness Codex --model "GPT-5.4" codex
# Inside that review session (or directly):
agent-run review --profile codex-rev --pr 42 -- gh pr review 42 --approve -b "LGTM."
# Review posted by mikadore-codex[bot]; author binding on branch/PR remains `opencode`
```

## Diagnostics and tests

```bash
agent-run doctor
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
```

Automated tests use fake `gh` binaries, local temporary Git repos/worktrees, dummy PEM fixtures, and fully isolated temporary XDG directories (`XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, `XDG_STATE_HOME`, `XDG_DATA_HOME`); they make zero network calls, zero live config/install mutations, and require zero paid model sessions.

## Security and enforcement boundaries

`agent-run` is a user-space identity wrapper, **not an OS sandbox**. Processes running as your Unix user can still invoke raw `gh` outside `agent-run` (or after resetting `PATH`/`GH_CONFIG_DIR`), call `api.github.com` directly with `curl`, read PEM keys directly, or act through IDE/browser integrations. Authoritative merge-gate enforcement comes from GitHub itself (which rejects self-approval by the same account) and repository branch protection / rulesets.

Keep PEM private keys mode `0600`, never commit `config.toml`, `state.json`, caches, or `.pem` files, and do not expose process environments to untrusted users.
