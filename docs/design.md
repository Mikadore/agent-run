# `agent-run` Multi-Identity & Attribution Design

- **Status:** Draft for Milestone 2 review
- **Target runtime:** Stdlib-only Python `>= 3.11` (verified on Python `3.15.3`, Git `2.56.1`, `gh` `2.108.0`, `Link-/gh-token` `v2.0.10`)
- **Design principle:** Keep the implementation a small, auditable, stdlib-only single core module (`agent_run.py`) plus tiny launcher (`bin/agent-run`) and installer (`scripts/install.py`), preserving 100% zero-touch backward compatibility with v0.1.0 single-app configurations.

---

## 1. Goals and Non-Goals

### Goals
1. **Separate Git commit attribution from GitHub authentication:** Display the actual agent harness and model in new commit author names (e.g., `OpenCode (GLM 5.3)`) while keeping the authenticated GitHub App's noreply email and bot identity for GitHub attribution and API/Git auth.
2. **Preserve commit authors across history rewrites:** Never clobber original authors during `git rebase`, `git cherry-pick`, or `git commit --amend`.
3. **Support a configurable pool of `1..N` peer GitHub Apps:** Work seamlessly with the single existing App (`mikadore-opencode`) and scale to 2, 3, or more peer Apps without requiring a fixed count.
4. **Explicit profile selection & persistent repo/worktree/branch/PR binding:** Keep an author task pinned to one GitHub App backend across harness/model switches and concurrent worktrees.
5. **Fail-closed separate review invocation:** Provide `agent-run review` and wrapped `gh` review interception that verify the actual PR author on GitHub, require a distinct authenticated bot, reject self-review/unknown/broken credentials, and never fall back to personal GitHub credentials.
6. **Reproducible install, upgrade, private backup, and 1-command rollback:** Upgrade `~/.local/bin/agent-run` and `~/.local/share/agent-run` safely without touching live config, PEM keys, or state.

### Explicit Non-Goals (Deferred from v1)
- **Automatic pool allocator / lease scheduler:** Automatically choosing a free App from a pool across concurrent agents is explicitly out of scope for v1. Profiles are selected explicitly (`--profile`, env var, persistent binding, or unambiguous default). The config and state schemas include an explicit extension seam (`profiles` pool + `worktrees`/`branches`/`pull_requests` bindings) so an allocator can be added later without breaking storage formats.
- **OS-level sandboxing:** Like v0.1.0, `agent-run` is a user-space identity wrapper, not a security sandbox (see Section 7.5).
- **Model auto-detection / guessing:** `agent-run` never probes harness configs, API keys, or child arguments to infer a model name.
- **Desktop notification popups in core execution:** Although `/usr/bin/notify-send` (`0.8.9`) and GNOME `org.freedesktop.Notifications` are available on the workstation, core CLI flows remain strictly non-blocking stderr/stdout; notifications are not emitted automatically during automated runs.

---

## 2. Domain Model: Authentication vs. Attribution

`agent-run` models two strictly orthogonal concepts:

1. **Bot Identity (GitHub Authentication Backend):**
   Defined by a configured GitHub App profile:
   - `github_app_id: int`
   - `app_slug: str` (e.g., `mikadore-opencode`)
   - `installation_id: int`
   - `bot_user_id: int` (e.g., `364517690`)
   - `private_key_path: str`
   - Derived canonical login: `bot_login = f"{app_slug}[bot]"`
   - Derived noreply email: `bot_email = f"{bot_user_id}+{app_slug}[bot]@users.noreply.github.com"`

   **Bot equality invariant:** Different profile names, copied PEM files, or different `installation_id`s pointing to the **same GitHub App** represent the **same bot identity** and can **never** serve as distinct reviewers for one another. Two identities `A` and `B` are equal if **any** of the following hold:
   - `A.github_app_id == B.github_app_id` (when comparing two local profiles),
   - `A.bot_user_id == B.bot_user_id` (comparing profile vs. profile or profile vs. GitHub REST `pull.user.id`), or
   - Both represent bot accounts (`user.type == "Bot"` or login ends with `[bot]` or starts with `app/`) and `normalize_bot_login(A.login) == normalize_bot_login(B.login)` where `normalize_bot_login` lowercases and strips an optional leading `app/` prefix and trailing `[bot]` suffix (handling both GitHub REST `slug[bot]` and GraphQL `app/slug` / `slug` forms without falsely matching a human user named `slug` whose `user.type == "User"`).

2. **Commit Attribution Metadata (Harness + Model):**
   Purely descriptive metadata naming the harness and model authoring new Git commits:
   - `harness: str | None` (`--harness` / `AGENT_RUN_HARNESS`)
   - `model: str | None` (`--model` / `AGENT_RUN_MODEL`)

   Formatting rules for `author_display_name`:
   | `harness` | `model` | Resulting `author.name` | Notes |
   |---|---|---|---|
   | `"OpenCode"` | `"GLM 5.3"` | `OpenCode (GLM 5.3)` | Both explicit |
   | `"OpenCode"` | `None` / `""` | `OpenCode` | Never guesses a model |
   | `None` | `None` | `<app_slug>[bot]` | Exact v0.1.0 legacy behavior |
   | `None` | `"GLM 5.3"` | **Error (exit 2)** | `--model` requires `--harness` or `AGENT_RUN_HARNESS` (never invents a harness) |

   Validation: strip outer whitespace; reject NUL, CR/LF, other control chars, `<`, `>`, or length `> 128` (Git strips `<`/`>`/newlines from ident fields).

   **Precedence & clearing rules (never cross-contaminate stale models):**
   1. Explicit CLI flags (`--harness`, `--model`) on the current invocation
   2. Environment variables (`AGENT_RUN_HARNESS`, `AGENT_RUN_MODEL`)
   3. Unset -> legacy `<app_slug>[bot]`

   **Cross-harness & clearing invariants:**
   - Passing `--model ""` (or `AGENT_RUN_MODEL=""`) explicitly clears any inherited `AGENT_RUN_MODEL`.
   - Passing `--harness ""` explicitly clears **both** inherited `AGENT_RUN_HARNESS` and `AGENT_RUN_MODEL` (returning to legacy `<app_slug>[bot]`); combining `--harness ""` with a non-empty `--model` fails closed with exit `2`.
   - When CLI `--harness <H>` differs from inherited `AGENT_RUN_HARNESS` and CLI `--model` is **omitted**, inherited `AGENT_RUN_MODEL` is **dropped** (yielding `<H>`, never a fabricated cross-harness pair like `Codex (GLM 5.3)`).
   - When CLI `--harness` is omitted (or matches inherited `AGENT_RUN_HARNESS`) and CLI `--model <M>` is given, it combines with inherited `AGENT_RUN_HARNESS` (enabling clean mid-task model switches).
   - `agent-run review` **never** inherits `AGENT_RUN_HARNESS` or `AGENT_RUN_MODEL` from an outer `AGENT_RUN_MODE=author` session; it uses only explicit review CLI flags (or legacy `<reviewer_slug>[bot]`).

   `agent-run` exports resolved `AGENT_RUN_HARNESS` and `AGENT_RUN_MODEL` into the child session (removing either variable if unset/cleared), so an already-running agent can override just `--model` mid-task while keeping `AGENT_RUN_HARNESS`, or invoke `agent-run --harness OpenCode --model "GLM 5.3" git commit ...` explicitly from outside a session.

---

## 3. Git Commit Identity, Email Mapping & Rebase Preservation

### 3.1 Author vs. Committer & GitHub Account Mapping
- **Author name:** `author_display_name` (e.g., `OpenCode (GLM 5.3)`, `OpenCode`, or legacy `<app_slug>[bot]`).
- **Author email:** ALWAYS `<bot_user_id>+<app_slug>[bot]@users.noreply.github.com`.
- **Committer name:** ALWAYS `<app_slug>[bot]` (the authenticated GitHub App backend performing the commit/rebase/cherry-pick).
- **Committer email:** ALWAYS `<bot_user_id>+<app_slug>[bot]@users.noreply.github.com`.

**Why GitHub maps this accurately:** GitHub attributes commits to a GitHub account (avatar, bot badge, account link) by matching the commit email against the account's verified/noreply address (`<bot_user_id>+<app_slug>[bot]@users.noreply.github.com`), while displaying the commit's `Author` name (`OpenCode (GLM 5.3)`) in `git log`, commit views, and PR commit lists. Keeping `Committer` as `<app_slug>[bot]` records both the authoring harness/model (`Author`) and the executing GitHub App backend (`Committer`) in `git log --format=fuller`, and reduces to identical `Author == Committer == <app_slug>[bot]` when attribution metadata is omitted (100% legacy parity).

### 3.2 Proven Git 2.56.1 Configuration Mechanism (Empirically Verified)

Empirical experiments were executed on local Git `2.56.1` in temporary repositories comparing:
- **Config mechanism:** `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_*` / `GIT_CONFIG_VALUE_*` setting `user.*`, `author.*`, and `committer.*`, with `GIT_AUTHOR_*` and `GIT_COMMITTER_*` **unset**.
- **Legacy v0.1.0 env mechanism:** exporting `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME`, `GIT_COMMITTER_EMAIL`.

**Empirical findings on Git 2.56.1:**
1. **Setting `user.*` alone is insufficient (bug avoided):** When a repository has local `.git/config` `[author] name = ...` or `[committer] name = ...`, Git gives `author.*`/`committer.*` precedence over higher-scope `user.*`. Setting `user.name`/`user.email` alone leaked `Repo Local Author` / `Repo Local Committer`. Setting `author.name`, `author.email`, `committer.name`, `committer.email` **alongside** `user.name`, `user.email` via `GIT_CONFIG_COUNT` completely overrides repo-local `[user]`, `[author]`, and `[committer]`.
2. **Ambient `GIT_AUTHOR_*` / `GIT_COMMITTER_*` MUST be popped:** If left in the environment, an inherited `GIT_AUTHOR_NAME="Ambient Leak"` beats `GIT_CONFIG_KEY_*` (`author.name`) and leaks into new commits.
3. **Why NOT export `GIT_AUTHOR_*` / `GIT_COMMITTER_*`:** Exporting `GIT_AUTHOR_NAME` blocks per-command `-c author.name=...` overrides (verified on Git 2.56.1) and causes hooks, third-party Git libraries (`libgit2`, `gitpython`), and older porcelain scripts that read `GIT_AUTHOR_*` unconditionally to clobber original authors.
4. **History-rewrite preservation verified on Git 2.56.1** with the config mechanism (after creating commits as `Human Dev`, `OpenCode (GLM 5.3)`, and `OpenCode (DeepSeek V3)`, then running under a `Claude (Sonnet)` or `Codex (GPT-5)` session):
   - `git commit` (new): `Author = current session author`, `Committer = <app_slug>[bot]`
   - `git commit --amend --no-edit`: **preserves original Author** (`OpenCode (DeepSeek V3)`), updates Committer to `<app_slug>[bot]`
   - `git commit --amend --reset-author`: intentionally updates Author to current session author
   - `git rebase main` (ort backend), `git rebase --apply main`, conflict + `git rebase --continue`, and `git rebase -i` (`fixup`/`squash`): **all preserve original Authors** (`OpenCode (GLM 5.3)`, `OpenCode (DeepSeek V3)`, `Human Dev`) while updating Committer to `<app_slug>[bot]`
   - `git cherry-pick <sha>`, `git commit -C <sha>`, `git am`: **all preserve original Author**
   - `git commit --author="..."` and `git -c author.name="..." commit`: explicit per-command overrides still work
   - `git var GIT_AUTHOR_IDENT`, `git var GIT_COMMITTER_IDENT`, and plumbing `git commit-tree`: all resolve the configured session `author.*` and `committer.*` cleanly.

**Required session Git environment changes (from v0.1.0):**
1. **Unset** inherited `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME`, `GIT_COMMITTER_EMAIL`, `GIT_CONFIG_PARAMETERS`, `GIT_ASKPASS`, `SSH_ASKPASS` (and in author mode, explicitly pop any stale `AGENT_RUN_REVIEW_REPO` and `AGENT_RUN_REVIEW_PR`).
2. **Filter out** `author.name`, `author.email`, `committer.name`, `committer.email`, and `tag.gpgsign` in addition to v0.1.0's `user.{name,email,signingkey}`, `commit.gpgsign`, `gpg.format`, `credential.*`, `url.*.(insteadOf|pushInsteadOf)`, `http*.extraheader`, and `include*.*` in both `config_snapshot()` and `filtered_inherited_git_config()`.
3. **Bump `config_snapshot()` cache hash prefix** (e.g., `b"v2\0" + scope.encode() + ...`) so upgraded `agent-run` never reuses a pre-upgrade v0.1.0 snapshot that may contain unfiltered `author.*`/`committer.*` keys.
4. **Append via `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_*` / `GIT_CONFIG_VALUE_*`:**
   - `credential.helper` = `""`
   - `credential.https://github.com.helper` = `""`
   - `credential.https://github.com.helper` = `"!<quoted shim>/agent-git-credential"`
   - `http.extraheader` = `""`
   - `http.https://github.com/.extraheader` = `""`
   - `url.https://github.com/.insteadOf` = `"git@github.com:"`
   - `url.https://github.com/.insteadOf` = `"ssh://git@github.com/"`
   - `user.name` = `<author_display_name>`
   - `user.email` = `<bot_email>`
   - `author.name` = `<author_display_name>`
   - `author.email` = `<bot_email>`
   - `committer.name` = `<app_slug>[bot]`
   - `committer.email` = `<bot_email>`
   - `commit.gpgsign` = `"false"`
   - `tag.gpgsign` = `"false"`

### 3.3 Model Switches Within One Task
When an agent switches models mid-task (e.g., `OpenCode (GLM 5.3)` -> `OpenCode (DeepSeek V3)`):
- The persistent worktree/branch binding keeps the **same GitHub App profile** (same `bot_email`, same installation token, same PR author).
- New commits receive `Author: OpenCode (DeepSeek V3) <bot_email>`, `Committer: <app_slug>[bot] <bot_email>`.
- Earlier commits retain `Author: OpenCode (GLM 5.3) <bot_email>` even across subsequent rebases and amends.

### 3.4 Test Isolation for `bin/agent-run` and `tests/test_agent_run.py`
In v0.1.0, `tests/test_agent_run.py` hardcodes `XDG_DATA_HOME=~/.local/share`, `~/.local/bin/agent-run`, and `~/.local/share/agent-run/shim/gh`, causing test runs to execute the live installed launcher and call `create_shims()` against the live `shim/` directory.
- **Fix:** Have `bin/agent-run` set `os.environ.setdefault("AGENT_RUN_LAUNCHER", str(Path(__file__).resolve()))` before `runpy.run_path`, and update `launcher_path()` in `agent_run.py` to honor `AGENT_RUN_LAUNCHER` (falling back to `~/.local/bin/agent-run`).
- In `tests/test_agent_run.py`, set `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, `XDG_STATE_HOME`, and `XDG_DATA_HOME` all inside `TemporaryDirectory`, place a symlink/copy of the module under test (`Path(__file__).resolve().parents[1] / "agent_run.py"`) into `temp/data/agent-run/agent_run.py`, and locate the launcher via `AGENT_RUN_LAUNCHER` -> `<repo>/bin/agent-run` (if present) -> `~/.local/bin/agent-run` (read-only). Tests then work identically from both a repo checkout and an installed `~/.local/share/agent-run/tests` directory with **zero writes to live `~/.local`, `~/.config`, `~/.cache`, or `~/.local/state`**.

---

## 4. Configuration Schema, Peer App Pool & Token Isolation

### 4.1 Config Path & Strict Permissions
- Location: `${XDG_CONFIG_HOME:-$HOME/.config}/agent-run/config.toml`
- Permissions: directory `0700`, file `0600`, private PEM keys must have no group/other bits (`mode & 0o077 == 0`).
- Secrets (private key contents, JWTs, installation tokens) are never stored in `config.toml`, Git, state files, logs, or stdout/stderr.

### 4.2 Backward-Compatible Legacy Format (v0.1.0 Flat TOML)
Existing live configurations continue working with **zero manual changes**:

```toml
# ~/.config/agent-run/config.toml (legacy v0.1.0 flat format — still supported)
github_app_id = 123456
app_slug = "mikadore-opencode"
installation_id = 12345678
bot_user_id = 364517690
private_key_path = "/var/home/mikadore/mikadore-opencode.2026-12-03.private-key.pem"
```

Internally normalized on load to a single-profile config:
- `profiles = {"mikadore-opencode": Profile(...)}`
- `default_profile = "mikadore-opencode"`
- `format_version = 1`

### 4.3 Multi-Profile Format (v2 TOML, `1..N` Peer Apps)
Works with 1, 2, 3, or any number of peer GitHub Apps:

```toml
# ~/.config/agent-run/config.toml (v2 multi-profile format)
version = 2
default_profile = "opencode"   # optional; omit to require explicit --profile or binding

[profiles.opencode]
github_app_id = 123456
app_slug = "mikadore-opencode"
installation_id = 12345678
bot_user_id = 364517690
private_key_path = "/var/home/mikadore/mikadore-opencode.2026-12-03.private-key.pem"

[profiles.reviewer]
github_app_id = 234567
app_slug = "mikadore-reviewer"
installation_id = 23456789
bot_user_id = 987654321
private_key_path = "/var/home/mikadore/.config/github-app/mikadore-reviewer.pem"
```

### 4.4 Validation Rules
- **No mixed schemas:** Top-level legacy keys (`github_app_id`, etc.) cannot be combined with `version` or `[profiles.*]`.
- **Strict key allowlist:**
  - v2 top-level allows only `version` (must equal `2`), optional `default_profile` (must match an existing profile key), and `profiles` (non-empty dict).
  - Profile names must match `^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$`.
  - Each `[profiles.<name>]` requires exactly the 5 fields (`github_app_id`, `app_slug`, `installation_id`, `bot_user_id`, `private_key_path`); unknown or missing fields fail immediately with an actionable error.
- **Lazy key-file checks on non-selected profiles:** Structural/type validation runs on all profiles at config load time; filesystem checks on `private_key_path` (exists, readable, `mode & 0o077 == 0`) run for the **selected profile** at launch/shim time and for **all profiles** in `doctor` and `profiles`. Thus a rotated/missing PEM on an unused profile does not break an unrelated healthy profile, while selecting a broken profile always fails closed.
- **Duplicate-bot alias detection:** If two profiles share `github_app_id` or `bot_user_id`, `profiles` and `doctor` display an explicit warning that they are aliases of the same bot and cannot review each other.

### 4.5 Migration & `agent-run setup`
- **Zero-touch upgrade:** Upgrading `agent-run` does not rewrite an existing flat `config.toml`.
- **Adding a peer App:** `agent-run setup --profile reviewer`
  1. Reads existing flat or v2 config.
  2. If existing config is flat (v1), converts its entry in memory to `[profiles.<existing_app_slug>]` with `default_profile = "<existing_app_slug>"`.
  3. Refuses to overwrite an already-existing profile name unless `--update` is passed.
  4. Runs interactive/env discovery (`gh token installations`, `/users/<slug>[bot]`, `chmod 0600` on PEM).
  5. Mints and verifies a live installation token for the new profile **before** modifying `config.toml`.
  6. Atomically writes v2 `config.toml` (`0600`) and ensures shims exist.
- **Setting/changing default:** `agent-run setup --profile <existing> --set-default` and `agent-run setup --clear-default` update `default_profile` directly in `config.toml` (atomically, `0600`) without re-running the interactive App/key wizard. (If `--profile <new> --set-default` names a new profile, it runs the wizard for `<new>` and sets it as default.)
- **Bare `agent-run setup`:** If already configured, prints configured profiles and exact commands to add (`--profile <new>`) or update (`--profile <existing> --update`) without overwriting anything.

### 4.6 Per-Identity & Installation Cache, Lock, and `gh` Config Isolation
Under `${XDG_CACHE_HOME:-$HOME/.cache}/agent-run/` (dir `0700`):
- **Token cache:** `tokens/app-<github_app_id>-inst-<installation_id>.json` (`0600`)
- **Token lock:** `tokens/app-<github_app_id>-inst-<installation_id>.lock` (`0600`, `fcntl.flock(LOCK_EX)`)
- **Git config snapshots:** `git-config/{global,system}-<sha256>.config` (`0600`, content-addressed, `v2` hash prefix)
- **Isolated `gh` config dir:** `gh-config/` (`0700`, containing only `config.yml` with `git_protocol: https\nprompt: disabled\n` — **no `hosts.yml`**)

**Why key caches/locks by `(github_app_id, installation_id)`:**
- Two distinct Apps (or two installations of the same App) never share a cache file or lock.
- Two profile aliases for the exact same `(app_id, installation_id)` share one lock and avoid minting races.
- Purely integer filenames eliminate path-traversal or profile-rename cache bugs.
- Legacy `$XDG_CACHE_HOME/agent-run/installation-token.json` is never read by v2 code (preventing accidental cross-profile token reuse) and can be pruned via `agent-run cleanup --caches`.
- Short-lived token lifecycle is unchanged: minted via `gh token generate`, `REFRESH_MARGIN = 300` seconds, reject tokens expiring within `<= 60` seconds, atomic temp write + `fsync` + `os.replace`.

**Empirical `GH_CONFIG_DIR` isolation proof:** Tested on `gh 2.108.0` + `Link-/gh-token v2.0.10`: setting `GH_CONFIG_DIR` to an empty `0700` directory still executes `gh token --version` (extensions live under `$XDG_DATA_HOME/gh/extensions`), while completely blocking `gh` from reading personal `~/.config/gh/hosts.yml` (`gh auth status` and `gh api /user` fail closed when `GH_TOKEN` is absent). Setting `GH_CONFIG_DIR` in both `session_env()` and `gh_main()` eliminates personal-credential fallback even if `GH_TOKEN` is cleared inside a session.

---

## 5. CLI Specification

### 5.1 Parsing Rule
Global `agent-run` options are parsed **strictly before** the subcommand or `<command>` (stopping at the first non-option token or `--`), guaranteeing zero interference with child command flags (e.g., `agent-run git commit -m ...`, `agent-run codex --model ...`, `agent-run gh pr view --json ...`). Use `--` if launching an external binary whose name matches a subcommand (e.g., `agent-run -- status`).

### 5.2 Commands & Flags

```text
Global options (before subcommand or <command>):
  -p, --profile <name>    Explicit GitHub App profile
  --harness <name>        Git commit author harness (e.g. "OpenCode", "Codex"; "" clears harness+model)
  --model <name>          Git commit author model (e.g. "GLM 5.3"; "" clears inherited model)
  -V, --version           Print version
  -h, --help              Print usage

Author execution (default):
  agent-run [global-opts] [--] <command> [args...]

Dedicated PR review (fail-closed):
  agent-run [global-opts] review [review-opts] [--] <command> [args...]
  agent-run [global-opts] review [review-opts] --check
    review-opts:
      -p, --profile <name>     Reviewer profile (also accepted as global opt; conflicting values exit 2)
      --pr <number|url>        Target PR number or GitHub PR URL (/pull/<N>[/files|/commits|/checks][?...][#...])
      --repo <owner/repo>      Target GitHub repo (defaults to origin remote; conflicts with --pr URL exit 2)
      --harness <name>         Optional attribution harness (does not inherit outer author harness)
      --model <name>           Optional attribution model (does not inherit outer author model)
      --check                  Verify distinct-reviewer eligibility & reviewDecision only
    (Passing both --check and <command>, or omitting both, exits 2.)

Profile & binding management:
  agent-run setup [--profile <name>] [--update] [--set-default | --clear-default]
  agent-run doctor [--profile <name> | --all]        (default: checks all configured profiles)
  agent-run profiles [--json]                        (alias: list; strictly offline & read-only)
  agent-run status [--json] [--check]                (default: offline & read-only; --check queries GitHub reviewDecision)
  agent-run assign <profile> [--pr <num>] [--branch <name>] [--force]
  agent-run reassign <profile> [--pr <num>] [--branch <name>]   (shorthand for assign --force)
  agent-run unassign [--pr <num>] [--branch <name>]
  agent-run cleanup [--stale] [--caches] [--all] [--dry-run]    (alias: prune)
```

> **`doctor` multi-profile behavior:** Bare `agent-run doctor` (without `--profile`) inspects **all** configured profiles (equivalent to `--all`), so a multi-profile config without `default_profile` never fails as ambiguous. It checks per-profile PEM permissions, `tokens/app-<id>-inst-<id>.{json,lock}` permissions (`0600` in `0700`), isolated `gh-config/` (`0700`, no `hosts.yml`), alias warnings, shims, Git identity/signing overrides, and repo access; `real_gh_api()` also enforces `GH_CONFIG_DIR` and `GH_PROMPT_DISABLED=1`.
> **Offline read-only guarantee:** `agent-run profiles` and default `agent-run status` (without `--check`) perform zero network calls and zero writes to config, cache, state, or `shim/`.

### 5.3 Environment Variables
| Variable | Direction | Meaning |
|---|---|---|
| `AGENT_RUN_PROFILE` | Input & exported | Active profile in session; overrides persistent binding unless CLI `-p/--profile` is given |
| `AGENT_RUN_REVIEW_PROFILE` | Input (review only) | Explicit reviewer profile fallback for `agent-run review` when `-p` is omitted |
| `AGENT_RUN_HARNESS` | Input & exported | Explicit Git author harness name |
| `AGENT_RUN_MODEL` | Input & exported | Explicit Git author model name (empty string clears) |
| `AGENT_RUN_SESSION` | Exported (`"1"`) | Marks an active `agent-run` session for shims |
| `AGENT_RUN_MODE` | Exported (`"author"` \| `"review"`) | Active session mode; read by `gh` shim |
| `AGENT_RUN_REVIEW_REPO` | Exported (review only) | Verified `owner/repo` bound to the review session (explicitly unset in author mode) |
| `AGENT_RUN_REVIEW_PR` | Exported (review only) | Verified PR number bound to the review session (explicitly unset in author mode) |
| `AGENT_RUN_REAL_GH` | Exported | Realpath to external `gh` binary |
| `AGENT_RUN_LAUNCHER` | Internal (`bin/agent-run`) | Realpath to launcher used for `create_shims()` (enables isolated testing) |
| `GH_CONFIG_DIR` | Exported (isolated) | Points to `$XDG_CACHE_HOME/agent-run/gh-config` (blocks personal `hosts.yml`) |
| `GH_PROMPT_DISABLED` | Exported (`"1"`) | Prevents interactive auth prompts |

### 5.4 Author Profile Resolution Order
1. Explicit CLI `-p` / `--profile <name>`
2. Environment `AGENT_RUN_PROFILE`
3. Persistent state binding for current Git repository (Section 6.2)
4. Config `default_profile` (always set for legacy flat `config.toml`), or the sole profile if only 1 profile exists
5. Otherwise **fail closed (exit 2)** listing configured profiles and suggesting `--profile <name>` or `agent-run assign <name>`.

### 5.5 Exit Codes
- `0`: Success (or child command exit `0`)
- `1`: Runtime/auth/config/enforcement failure (missing config, broken key, token mint failure, self-review rejected, unverifiable PR author)
- `2`: CLI usage error or ambiguous profile selection
- `126` / `127`: Child command not executable / not found
- Child exit status passed through verbatim otherwise.

---

## 6. Persistent State Storage & Concurrent Worktrees

### 6.1 Storage Format & Concurrency
- **State file:** `${XDG_STATE_HOME:-$HOME/.local/state}/agent-run/state.json` (dir `0700`, file `0600`)
- **Lock file:** `${XDG_STATE_HOME:-$HOME/.local/state}/agent-run/state.lock` (`0600`, `fcntl.flock(LOCK_EX)`)
- All updates execute a read-modify-write under `LOCK_EX` and commit via atomic temp file + `fsync` + `os.replace` + directory `fsync`.
- **No secrets stored:** only repo paths/slugs, branch names, PR numbers, profile names, non-secret bot metadata, and UTC timestamps.

```json
{
  "version": 1,
  "worktrees": {
    "/var/data/code/ingrid_soc_reborn/.git/worktrees/w3": {
      "repo_common_dir": "/var/data/code/ingrid_soc_reborn/.git",
      "github_repo": "mikadore/ingrid_soc",
      "worktree_path": "/var/data/code/ingrid_soc_reborn_w3",
      "branch": "codex/cache-isolation",
      "author_profile": "opencode",
      "author_app_id": 123456,
      "author_bot_user_id": 364517690,
      "author_app_slug": "mikadore-opencode",
      "pr_number": 42,
      "updated_at": "2026-12-30T02:00:00Z"
    }
  },
  "branches": {
    "/var/data/code/ingrid_soc_reborn/.git::codex/cache-isolation": {
      "repo_common_dir": "/var/data/code/ingrid_soc_reborn/.git",
      "github_repo": "mikadore/ingrid_soc",
      "branch": "codex/cache-isolation",
      "author_profile": "opencode",
      "author_app_id": 123456,
      "author_bot_user_id": 364517690,
      "author_app_slug": "mikadore-opencode",
      "pr_number": 42,
      "updated_at": "2026-12-30T02:00:00Z"
    }
  },
  "pull_requests": {
    "mikadore/ingrid_soc#42": {
      "github_repo": "mikadore/ingrid_soc",
      "pr_number": 42,
      "repo_common_dir": "/var/data/code/ingrid_soc_reborn/.git",
      "branch": "codex/cache-isolation",
      "author_profile": "opencode",
      "author_app_id": 123456,
      "author_bot_user_id": 364517690,
      "author_login": "mikadore-opencode[bot]",
      "reviewer_profile": "reviewer",
      "reviewer_app_id": 234567,
      "reviewer_bot_user_id": 987654321,
      "reviewer_app_slug": "mikadore-reviewer",
      "updated_at": "2026-12-30T02:15:00Z"
    }
  }
}
```

### 6.2 Keying, Lookup & Rebase-Safe Stability
- **Canonical repo ID:** `repo_common_dir = realpath(git rev-parse --path-format=absolute --git-common-dir)` (shared identically across main checkout and all linked worktrees, verified on Git 2.56.1) plus normalized lowercase `github_repo = "<owner>/<repo>"` from `origin` when present.
- **Worktree ID:** `git_dir = realpath(git rev-parse --path-format=absolute --git-dir)` (unique per worktree).
- **Effective branch detection (rebase-aware):**
  - Normally `git symbolic-ref --quiet --short HEAD`.
  - During an in-progress rebase (detached HEAD), inspect `<git_dir>/rebase-merge/head-name` or `<git_dir>/rebase-apply/head-name` and strip `refs/heads/` so the branch binding stays active throughout conflict resolution!
- **Lookup precedence inside a repo:**
  1. If on a named branch `B`: `branches["<repo_common_dir>::<B>"]`
  2. `worktrees["<git_dir>"]` if `entry.branch == B` or `B is None` (detached HEAD)
- **Auto-bind & stability rules:**
  - When an author command passes explicit `--profile <P>` inside a repo and **no active binding exists** (i.e., neither step 1 nor step 2 of the lookup precedence above matched for the current branch/worktree): persist `<P>` to `worktrees[git_dir]` and (when on a non-default named branch `B`, i.e., not `main`/`master`) to `branches["<common_dir>::<B>"]`.
  - **Review-command exception (no author pollution):** Skip worktree/branch author auto-binding whenever the wrapped command is a `gh` review write (`gh pr review ...` or a detected `gh api` PR review write, excluding `-h`/`--help`), so running `agent-run --profile reviewer gh pr review 42 --approve` in an unbound worktree/branch never pollutes `worktrees`/`branches` `author_profile`.
  - When an active binding **already exists** for `<A>` and a command passes `--profile <B>` (`B != A`): use `<B>` for that single command without clobbering the persisted binding, and print a stderr note directing the user to `agent-run reassign <B>` (`assign <B> --force`) if reassignment is intended.
  - **`assign` / `reassign` / `unassign` rules:**
    - `assign <profile>` (and `reassign <profile>`): requires being inside a Git repository and validates that `<profile>` exists in `config.toml`; refuses to overwrite a different existing author binding unless `--force` (`reassign`) is used. If `--pr <N>` is given and `pull_requests["<owner/repo>#<N>"]` already records a `reviewer_profile` with the **same bot identity**, warns explicitly without silently mutating `reviewer_profile`.
    - `unassign [--branch <B>] [--pr <N>]`: without flags, removes the current worktree entry (`worktrees[git_dir]`) and current branch entry (`branches[common_dir::B]` when on a named branch); `--branch <B>` removes `branches[common_dir::B]` (and `worktrees[git_dir]` if currently on `<B>`); `--pr <N>` removes `pull_requests["<owner/repo>#<N>"]` and clears matching `pr_number` fields on local worktree/branch entries.
  - **PR binding capture:**
    - When `gh_main()` runs `gh pr create` (excluding `-h`/`--help`, `-w`/`--web`, and `--dry-run`): execute `real_gh` via `subprocess.run()` without redirecting stdio (preserving full interactive TTY support!). On exit code `0`, perform a best-effort read-only lookup (`GET /repos/{owner}/{repo}/pulls?head={head_spec}&state=open`, honoring explicit `-R/--repo` and `-H/--head` if provided and otherwise defaulting to `origin` + `<owner>:<current_branch>`) with the session token; if exactly one matching open PR is found, record `pr_number` into `worktrees`, `branches`, and `pull_requests["<owner/repo>#<pr_number>"]`. If the lookup fails or is ambiguous (e.g., cross-fork PR), emit a non-fatal warning and preserve exit `0`.
    - Users can also bind explicitly via `agent-run assign <profile> --pr <N>`.
- **Cleanup (`agent-run cleanup`):**
  - `--stale` (default when neither `--stale`, `--caches`, nor `--all` is given): removes `worktrees` entries whose `git_dir` no longer exists on disk, and removes `branches` entries whose `repo_common_dir` no longer exists on disk or whose `refs/heads/<branch>` no longer exists in `repo_common_dir`.
  - `--caches`: removes legacy `installation-token.json`/`installation-token.lock` and outdated git-config snapshots.
  - `--all`: clears all `worktrees`, `branches`, and `pull_requests` bindings in `state.json` and removes legacy/stale caches.
  - `--dry-run`: prints what would be removed without mutating disk.

### 6.3 Concurrent Worktree Safety
Multiple concurrent agent sessions in sibling worktrees (e.g., `ingrid_soc_reborn_w3` with `opencode` and `ingrid_soc_reborn_w5` with `reviewer`) never interfere because:
1. **Shims are stateless with respect to global mutable state:**
   - `gh_main()` requires `AGENT_RUN_SESSION=1` and a valid `AGENT_RUN_PROFILE` in its inherited environment (failing closed if absent or unknown) — never consulting "last used profile" on disk.
   - `credential_main()` requires a valid `AGENT_RUN_PROFILE` whenever `AGENT_RUN_SESSION=1` (failing closed if absent or unknown); when invoked directly outside a session (`AGENT_RUN_SESSION != "1"`), it allows **only** a legacy/sole profile or explicit `default_profile`, otherwise failing closed (exit `1`).
2. **Token caches and locks are isolated** per `(github_app_id, installation_id)` with `flock(LOCK_EX)` and atomic writes.
3. **State writes are serialized** via `state.lock` (`flock(LOCK_EX)`) and atomic writes.
4. **Git config snapshots are content-addressed** by SHA-256 and atomically replaced, while per-session Git identity (`author.*`, `committer.*`, `user.*`) lives purely in that process's `GIT_CONFIG_KEY_*`/`VALUE_*` environment.

---

## 7. Separate Review Invocation & Fail-Closed Enforcement

### 7.1 `agent-run review` Semantics
`agent-run review` launches a review tool/session or single review command with strict pre-flight verification:

1. **Validate CLI & resolve target `(owner/repo, pr_number)`:**
   - Must supply **either** `--check` **or** `<command> [args...]` (omitting both or passing both exits `2`).
   - Accept `--pr <number>` or GitHub PR URL `https://github.com/<owner>/<repo>/pull/<N>` (allowing optional `/files`, `/commits`, `/checks`, `?query`, `#fragment`); reject non-`github.com` hosts in `--pr`, `--repo`, or `-R` (exit `2`), and reject conflicting `--repo` vs. `--pr <url>` or conflicting global vs. review flags (exit `2`).
   - Otherwise extract PR target from wrapped `gh pr review <num|url>` arguments, or infer from `origin` + current branch's open PR via authenticated GitHub API.
   - If target `(owner/repo, pr_number)` cannot be determined unambiguously -> **fail closed (exit 2)**.
2. **Resolve reviewer profile (never silently defaults to author):**
   - Precedence: CLI `-p/--profile` -> `AGENT_RUN_REVIEW_PROFILE` -> remembered `pull_requests["<owner/repo>#<pr_number>"].reviewer_profile`.
   - Deliberately does **NOT** fall back to `AGENT_RUN_PROFILE`, the worktree/branch author binding, or `default_profile`. If unspecified and unremembered -> **fail closed (exit 2)** listing configured profiles.
   - If the requested profile does not exist in `config.toml` -> **fail closed (exit 1)**.
3. **Authenticate reviewer profile (no fallback):**
   - Validate reviewer PEM key permissions (`0600`) and obtain installation token via `get_token(reviewer_profile)` under isolated `GH_CONFIG_DIR`.
   - If token minting fails -> **fail closed (exit 1)**; never fall back to personal credentials or another profile.
   - If cached token metadata includes `permissions` and `permissions.get("pull_requests") != "write"` -> **fail closed (exit 1)** with actionable permission error.
4. **Verify actual PR author on GitHub (never trust local state alone):**
   - Query `GET /repos/{owner}/{repo}/pulls/{pr_number}` via `real_gh api` with ONLY `GH_TOKEN=<reviewer_token>` and `GH_CONFIG_DIR=<isolated>`.
   - Require HTTP 200 and valid integer `user.id` and non-empty string `user.login`. Any API/network/parse failure -> **fail closed (exit 1)**.
   - Compare `reviewer_profile` against the actual GitHub PR author using the bot identity equality invariant (Section 2):
     - If `reviewer_profile.bot_user_id == pull.user.id` OR `normalize_bot_login(reviewer_profile.bot_login) == normalize_bot_login(pull.user.login)` -> **REJECT (exit 1, self-review forbidden)**!
     - Note: A PR authored by a human account (different `user.id` and login) **can** be reviewed by a configured bot profile.
5. **Persist reviewer binding without mutating author binding:**
   - Under `state.lock`, update ONLY `pull_requests["<owner/repo>#<pr_number>"]` with `reviewer_profile`, `reviewer_app_id`, `reviewer_bot_user_id`, `reviewer_app_slug`, and observed `author_bot_user_id` / `author_login`.
   - **Never** modify `worktrees[...]`, `branches[...]`, or `pull_requests[...].author_profile`.
6. **Launch child command:**
   - Export `AGENT_RUN_MODE=review`, `AGENT_RUN_PROFILE=<reviewer_profile>`, `AGENT_RUN_REVIEW_REPO=<owner/repo>`, `AGENT_RUN_REVIEW_PR=<pr_number>`, isolated `GH_CONFIG_DIR`, `AGENT_RUN_SESSION=1`, and reviewer Git identity.
   - **No author attribution leakage:** Do **not** inherit `AGENT_RUN_HARNESS` or `AGENT_RUN_MODEL` from an outer `AGENT_RUN_MODE=author` session; set them only if explicitly passed on the `agent-run review` invocation (otherwise pop both so Git author defaults to `<reviewer_slug>[bot]`).
   - **Fresh review session recommendation:** Documentation and `agent-run review` guidance strongly recommend running reviews in a **fresh agent session** (and ideally a separate clean worktree or read-only checkout) so the reviewer has independent context rather than inheriting the author's reasoning trace.

### 7.2 Direct Wrapped `gh` Review Interception (Inside `gh_main`)
Every `gh` invocation routed through the shim (including `agent-run gh pr review ...`, `gh pr review ...` inside an author or review session, and `gh api` review writes) is inspected **before** `os.execve(real_gh, ...)`. Calls carrying `-h` / `--help` pass straight through to `real_gh` without triggering review verification or PR capture:

1. **`gh pr review ...`:**
   - Parse target PR (`<num|url|branch>` or implicit current branch) and `-R/--repo` (accepting `/pull/<N>` URLs with optional `/files|/commits|/checks|?|#` and rejecting non-`github.com` hosts fail-closed). When the PR argument is omitted or a branch name, resolve the open PR via authenticated REST lookup (`GET /repos/{owner}/{repo}/pulls?head={owner}:{branch}&state=open`); if 0 or >1 PRs match, **fail closed (exit 1)** and require an explicit PR number.
   - If `AGENT_RUN_MODE == "review"` and target differs from `(AGENT_RUN_REVIEW_REPO, AGENT_RUN_REVIEW_PR)`: **reject (exit 1)** (prevents a review session authorized for PR #42 from submitting a review on PR #99).
   - Run the exact same fail-closed GitHub verification (steps 3–4 above) for the session's active `AGENT_RUN_PROFILE` against the target PR's actual author on GitHub.
   - If self-review, unknown profile, unverifiable PR author, or missing/broken creds -> **reject (exit 1)** before invoking `real_gh`!
   - If distinct authenticated bot -> record/refresh `reviewer_*` on `pull_requests["<owner/repo>#<pr_number>"]` (leaving author bindings untouched) and proceed to `real_gh`.
2. **`gh api` PR review writes:**
   - Endpoint normalization: strip an optional `https://api.github.com/` prefix and leading `/` before matching (rejecting non-`api.github.com` full URLs if targeting PR review paths). Resolve `{owner}`/`{repo}` placeholders from `origin` (when present).
   - HTTP method determination (case-insensitive): if `-X`/`--method` is explicitly specified (handling space, `=`, and attached `-XGET`/`-XPOST` forms), use that method (`GET`/`HEAD`/`OPTIONS` = read-only; `POST`/`PUT`/`PATCH`/`DELETE` = write). Apply implicit `POST` from `-f`/`-F`/`--field`/`--raw-field`/`--input` **only when `-X`/`--method` is NOT explicitly specified** (so `gh api -X GET repos/o/r/pulls/42/reviews -f per_page=100` stays read-only).
   - REST write detection: normalized endpoint matching `^repos/([^/]+)/([^/]+)/pulls/(\d+)/reviews(?:/\d+/events)?(?:[/?#].*)?$` with a write method extracts `(owner/repo, pr_number)` and applies the identical fail-closed verification! Read-only `GET` calls pass through unimpeded.
   - GraphQL write detection: normalized endpoint matching `^graphql(?:[/?#].*)?$` inspects inline `-f`/`-F`/`--field`/`--raw-field` values, readable `@<path>` / `--input <path>` file payloads, and (for non-TTY stdin `@-` / `--input -`) buffered stdin for `addPullRequestReview` or `submitPullRequestReview` (case-insensitive) -> **fail closed (exit 1)** instructing the caller to use `agent-run review` / `gh pr review` (because GraphQL mutation payloads take opaque node IDs that cannot be reliably mapped to a PR author without duplicating a GraphQL parser).

### 7.3 Review Submission vs. Required Approval (`reviewDecision`)
Submitting a review (`gh pr review --approve` exiting `0`) confirms **only** that the bot's review event was posted to GitHub. It does **not** prove the PR satisfies repository branch protection or ruleset required approvals (e.g., CODEOWNERS requirements, minimum approval count, human/team approval requirements, or stale-review dismissal).
- `agent-run review --check` and `agent-run status --check` (when a PR is bound) query GraphQL `reviewDecision` (`APPROVED`, `CHANGES_REQUESTED`, `REVIEW_REQUIRED`, or `null` when no required-review rule applies) and report **both** separately:
  - `Review submitted by`: `<reviewer_slug>[bot]`
  - `GitHub reviewDecision`: `APPROVED | REVIEW_REQUIRED | CHANGES_REQUESTED | none (no required-review policy)`

### 7.4 Zero Personal-Credential Fallback
- `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`, and `GH_HOST` are always stripped before minting tokens and inside `session_env()`.
- `GH_CONFIG_DIR` points to `$XDG_CACHE_HOME/agent-run/gh-config` (empty of `hosts.yml`) and `GH_PROMPT_DISABLED=1` is set in `session_env()`, `gh_main()`, and `real_gh_api()`.
- `gh_main()` never invokes `real_gh` if token acquisition or review verification fails.
- `agent-git-credential` answers only `https://github.com` and fails closed on auth error; `GIT_TERMINAL_PROMPT=0`, `GIT_ASKPASS` and `SSH_ASKPASS` are cleared, and inherited credential helpers are reset.

### 7.5 Explicit Enforcement Boundaries
`agent-run` runs as the same Unix user and is **not an OS sandbox**:
- **Enforced:** `agent-run review`, `agent-run gh ...`, all `gh` shim calls inside `agent-run` sessions (`gh pr review` and standard `gh api` REST/GraphQL review writes), and `agent-git-credential`.
- **Not enforceable by `agent-run`:** raw `gh` run outside `agent-run` (or after manually unsetting `GH_CONFIG_DIR`/`PATH`), raw `curl`/Python HTTP scripts reading personal tokens or the PEM key directly, intentionally obfuscated GraphQL payloads (e.g., Unicode escapes or dynamically assembled queries bypassing literal mutation-name matching), or IDE/browser GitHub UI actions.
- **Authoritative server-side enforcement:** GitHub itself rejects self-approval by the same bot/user account, and repository branch protection / rulesets are the authoritative gate for merge approvals.

---

## 8. Key Design Tradeoffs

| Decision | Chosen Design | Alternative Considered | Rationale |
|---|---|---|---|
| **Code structure** | Single stdlib-only `agent_run.py` + `bin/agent-run` + `scripts/install.py` | Multi-module Python package (`pyproject.toml` + `pip`/`venv`) | Zero packaging/venv friction on Fedora/Distrobox, preserves exact XDG launcher model, trivial atomic install & rollback. |
| **Git identity mechanism** | `GIT_CONFIG_COUNT` (`user.*`, `author.*`, `committer.*`) + unset `GIT_AUTHOR_*`/`GIT_COMMITTER_*` | Exporting `GIT_AUTHOR_*`/`GIT_COMMITTER_*` (v0.1.0) | Empirically proven on Git 2.56.1 to override repo-local `[author]`/`[committer]` while preserving original authors on rebase/cherry-pick/amend and allowing `-c author.name=...`. |
| **Committer display name** | `<app_slug>[bot]` | Same as `Author` (`OpenCode (GLM 5.3)`) | Preserves audit trail of which GitHub App backend executed commits/rebases in `git log --format=fuller`, while `Author` shows harness/model and legacy mode remains identical. |
| **PR author verification API** | GitHub REST `GET /repos/{o}/{r}/pulls/{n}` | GraphQL `gh pr view --json author` | REST returns integer `user.id` matching `bot_user_id` AND canonical `slug[bot]` login without GraphQL `[bot]`-suffix inconsistency. |
| **Token cache keying** | `tokens/app-<app_id>-inst-<inst_id>.{json,lock}` | Keyed by profile name | Prevents stampede across aliases, isolates distinct installations, immune to profile renames and path traversal. |
| **PR capture on `gh pr create`** | Run `real_gh` with untouched stdio, then best-effort REST lookup on exit `0` | Pipe/capture `gh pr create` stdout | Preserves 100% interactive TTY behavior while still auto-binding PR numbers. |
| **Legacy config compatibility** | Read both v1 flat TOML and v2 `[profiles.*]` transparently | Mandatory one-shot migration on upgrade | Zero-risk upgrade for existing live `mikadore-opencode` installation; clean rollback never encounters an unreadable v2 config unless user opted in to adding a second profile. |

---

## 9. Failure Modes & Error Handling

| Failure Mode | Trigger | Behavior & Exit Code |
|---|---|---|
| Legacy config present, no `--profile` | Upgraded binary with existing flat `config.toml` | Loads flat config as sole/default profile (`mikadore-opencode`); runs normally (`0`). |
| Multi-profile config, no `default_profile`, no binding, no `-p` | Ambiguous author invocation | Fails closed (`2`) listing profiles and suggesting `-p` / `agent-run assign`. |
| `--model` without harness (or `--harness ""` + `--model`) | `agent-run --model "GLM 5.3" git commit` | Fails closed (`2`); never fabricates a harness name. |
| Invalid `review` CLI args or non-`github.com` host | Both/neither `--check` & `<cmd>`, conflicting `--repo`/`--pr`, or non-`github.com` URL | Fails closed (`2`) before any network or process launch. |
| Unknown `--profile` | `agent-run -p nope ...` or `agent-run review -p nope ...` | Fails closed (`1`) listing valid configured profiles. |
| Missing/unreadable/world-readable PEM key (`mode & 0o077 != 0`) | Selected profile has bad key perms | Fails closed (`1`) with exact `chmod 600` remediation; never falls back. |
| `gh-token` missing or token mint failure | Network error, bad App/installation ID, revoked installation | Fails closed (`1`), suppresses raw extension stderr (no secret leak), never falls back to personal `gh` auth. |
| Self-review via same profile or alias of same App | Same `github_app_id`, `bot_user_id`, or normalized bot login as GitHub PR author | Rejected (`1`) in both `agent-run review` and `gh` shim (`gh pr review` / `gh api` review writes). |
| Unverifiable PR author (404/403/offline) | Network down or App lacks repo access during review | Fails closed (`1`) before invoking `real_gh` or review tool. |
| Reviewer token lacks `pull_requests: write` | Read-only App attempting review | Fails closed (`1`) with explicit permission diagnostic. |
| Review session targeting wrong PR | `gh pr review 99` inside `agent-run review --pr 42` | Rejected (`1`) by `gh` shim. |
| GraphQL review mutation via `gh api graphql` | `addPullRequestReview` / `submitPullRequestReview` | Rejected (`1`); directs caller to `agent-run review` / `gh pr review`. |
| Corrupt `state.json` | Truncated/invalid JSON in `$XDG_STATE_HOME` | Fails closed (`1`) with exact path and recovery guidance (never silently overwrites). |
| Conflicting local GitHub URL rewrite or embedded remote credentials | Existing v0.1.0 safety guards | Fails closed (`1`) before launch (unchanged from v0.1.0). |

---

## 10. End-to-End Walkthrough

### Scenario
Two peer GitHub Apps are configured in `~/.config/agent-run/config.toml`:
- `opencode`: `mikadore-opencode` (`github_app_id=111111`, `bot_user_id=364517690`, email `364517690+mikadore-opencode[bot]@users.noreply.github.com`)
- `codex-rev`: `mikadore-codex` (`github_app_id=222222`, `bot_user_id=400000002`, email `400000002+mikadore-codex[bot]@users.noreply.github.com`)

### Step 1 — Start feature with OpenCode + GLM 5.3 (`opencode` App)
```bash
git worktree add ../ingrid_soc_reborn-cache -b codex/cache-isolation master
cd ../ingrid_soc_reborn-cache

# Assign worktree/branch explicitly (or auto-bind on first --profile invocation)
agent-run assign opencode

# Commit 1 via OpenCode + GLM 5.3
agent-run --harness OpenCode --model "GLM 5.3" git commit -m "feat: isolate per-app token caches"
```
- **Commit 1 headers:**
  - `Author: OpenCode (GLM 5.3) <364517690+mikadore-opencode[bot]@users.noreply.github.com>`
  - `Committer: mikadore-opencode[bot] <364517690+mikadore-opencode[bot]@users.noreply.github.com>`
- **State (`state.json`):** `worktrees[<wt_git_dir>]` and `branches[<common_dir>::codex/cache-isolation]` bound to `author_profile = "opencode"`.

### Step 2 — Switch model mid-task to DeepSeek V3 (same `opencode` App)
```bash
# No --profile needed: branch/worktree binding keeps profile `opencode` stable
agent-run --harness OpenCode --model "DeepSeek V3" git commit -m "test: cover concurrent per-app flock"
```
- **Commit 2 headers:**
  - `Author: OpenCode (DeepSeek V3) <364517690+mikadore-opencode[bot]@users.noreply.github.com>`
  - `Committer: mikadore-opencode[bot] <364517690+mikadore-opencode[bot]@users.noreply.github.com>`

### Step 3 — Rebase onto updated `master`, push, and open PR #42
```bash
agent-run --harness OpenCode --model "DeepSeek V3" git rebase master
agent-run git push -u origin codex/cache-isolation
agent-run gh pr create --fill
```
- **Commit headers after rebase (original authors preserved!):**
  - Commit 1: `Author: OpenCode (GLM 5.3) <364517690+mikadore-opencode[bot]@users.noreply.github.com>` | `Committer: mikadore-opencode[bot] <...>`
  - Commit 2: `Author: OpenCode (DeepSeek V3) <364517690+mikadore-opencode[bot]@users.noreply.github.com>` | `Committer: mikadore-opencode[bot] <...>`
- **GitHub PR #42:** Opened by **`mikadore-opencode[bot]`**; commits display `OpenCode (GLM 5.3)` and `OpenCode (DeepSeek V3)` linked to `mikadore-opencode[bot]`.
- **State:** `gh pr create` auto-captures `pr_number = 42` in `worktrees[...]`, `branches[...]`, and `pull_requests["mikadore/ingrid_soc#42"]`.

### Step 4 — Self-review is rejected (fail-closed)
```bash
# Fails closed (exit 1): actual PR #42 author on GitHub is mikadore-opencode[bot]
agent-run review --profile opencode --pr 42 -- gh pr review 42 --approve -b "LGTM"

# Also fails closed (exit 1) via gh shim even without `agent-run review`:
agent-run gh pr review 42 --approve -b "LGTM"
```

### Step 5 — Independent review through Codex using `codex-rev` (second App)
```bash
# Recommended: fresh Codex session with independent context (e.g., clean checkout/worktree)
agent-run review --profile codex-rev --pr 42 --harness Codex --model "GPT-5.4" codex

# Inside that review session (or as a direct wrapped review command):
gh pr review 42 --approve -b "Verified cache key isolation, flock scope, and rebase tests."
# Direct equivalent:
agent-run review --profile codex-rev --pr 42 -- gh pr review 42 --approve -b "Verified cache key isolation, flock scope, and rebase tests."
```
- **Verification:** `agent-run` mints a `codex-rev` token, fetches `GET /repos/mikadore/ingrid_soc/pulls/42`, confirms `pull.user.id (364517690) != codex-rev.bot_user_id (400000002)`, submits the review as **`mikadore-codex[bot]`**, and records `reviewer_profile = "codex-rev"` **only** on `pull_requests["mikadore/ingrid_soc#42"]`.
- **Author binding preserved:** `agent-run status` in `../ingrid_soc_reborn-cache` still shows `author_profile = "opencode"`, `pr_number = 42`, `reviewer_profile = "codex-rev"`.
- **Approval honesty:** `agent-run review --profile codex-rev --pr 42 --check` reports `reviewDecision` separately from review submission.

> **Testing note:** Every step in this walkthrough is exercised deterministically in the automated `unittest` suite using fake `gh` executables, local temporary Git repos/worktrees, dummy PEM fixtures, and mocked REST/GraphQL payloads — no paid LLM sessions or live GitHub writes are required.

---

## 11. Reproducible Install, Upgrade, Private Backup & Rollback

Provide a stdlib-only Python script `scripts/install.py` (`0755`) supporting three subcommands: `install`, `rollback`, and `status`.

### 11.1 Managed Files & Modes
- Target launcher: `${HOME}/.local/bin/agent-run` (`0755`) <- repo `bin/agent-run`
- Target runtime dir: `${XDG_DATA_HOME:-$HOME/.local/share}/agent-run/` (`0755`):
  - `agent_run.py` (`0755`) <- repo `agent_run.py`
  - `README.md` (`0644`) <- repo `README.md`
  - `tests/test_agent_run.py` (`0644`) <- repo `tests/test_agent_run.py`

### 11.2 Untouched Live Assets (Strict Guarantee)
`scripts/install.py` **never reads, copies, modifies, or deletes**:
- `${XDG_CONFIG_HOME:-$HOME/.config}/agent-run/` (`config.toml`)
- Any private PEM key files
- `${XDG_STATE_HOME:-$HOME/.local/state}/agent-run/state.json`
- `${XDG_CACHE_HOME:-$HOME/.cache}/agent-run/` (token caches/locks)

### 11.3 Private Backup Layout
Before overwriting any existing live file, `scripts/install.py install` ensures `${XDG_STATE_HOME:-$HOME/.local/state}/agent-run/backups/` exists with mode `0700` and snapshots existing managed files (excluding `__pycache__`, `*.pyc`, and `shim/`) into:
- `${XDG_STATE_HOME:-$HOME/.local/state}/agent-run/backups/<YYYYMMDDTHHMMSSZ>/` (dir `0700`)
- Contains only the managed files that existed prior to upgrade (`bin/agent-run`, `share/agent_run.py`, `share/README.md`, `share/tests/test_agent_run.py`) plus `manifest.json` (`0600`) recording file SHA-256 digests, octal modes, and repo `HEAD` SHA.
- Updates `backups/latest` symlink atomically to the new backup directory.
- **Fresh install (zero pre-existing managed files):** Skips creating an empty backup snapshot (printing `"Fresh install: no prior files to back up"`); invoking `rollback` when no backup exists fails cleanly with exit `1`.

### 11.4 Atomic Install & Non-Destructive Smoke Checks
1. Stage each file to a temporary sibling in its destination directory, `chmod` to exact target mode (`0755` / `0644`), `fsync`, and `os.replace()` into place.
2. Clear stale `__pycache__` directories under `<data_dir>` (`<data_dir>/__pycache__` and `<data_dir>/tests/__pycache__`) so old `.pyc` bytecode never lingers across versions.
3. Run non-destructive post-install smoke checks (with `PYTHONDONTWRITEBYTECODE=1` and isolated temp `XDG_CONFIG_HOME`/`XDG_CACHE_HOME`/`XDG_STATE_HOME`/`XDG_DATA_HOME` for unit tests):
   - `<launcher> --version` exits `0` and matches expected version
   - `<launcher> --help` exits `0`
   - Installed test suite (`AGENT_RUN_LAUNCHER=<launcher> python3 -B -m unittest discover -s <installed>/tests -v`) passes completely inside temp XDG roots without touching live config/cache/state
   - If live `config.toml` exists: read-only `<launcher> profiles` (zero network calls, zero cache writes) exits `0`, verifying backward compatibility with the live config!
4. If any smoke check fails, print the exact 1-command rollback command (or revert automatically when invoked with `--auto-rollback`).

### 11.5 1-Command Tested Rollback
```bash
./scripts/install.py rollback              # restores backups/latest
./scripts/install.py rollback <backup-dir> # restores a specific snapshot
```
- Verifies every SHA-256 in `manifest.json` before modifying any target file.
- Atomically restores launcher and runtime files with exact recorded modes (`0755`/`0644`) and clears stale `__pycache__` directories under `<data_dir>`.
- Runs `<launcher> --version` to verify restoration.
- Never touches live `config.toml`, PEM keys, or `state.json`.
- **v2-config rollback note:** If `config.toml` remained in legacy v0.1.0 flat format (the zero-touch upgrade default), rollback to v0.1.0 works immediately. If the user later added peer profiles (upgrading `config.toml` to v2) and then rolls back to v0.1.0, `rollback` detects `version = 2` / `[profiles]` in `config.toml` and prints a clear warning (without modifying `config.toml`) that v0.1.0 expects flat 5-key TOML.

---

## 12. Test Plan (Milestone 3 Verification Matrix)

All automated tests run via `PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v` inside isolated `TemporaryDirectory` XDG roots (`XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, `XDG_STATE_HOME`, `XDG_DATA_HOME`) using fake `gh` scripts and dummy PEM fixtures — **zero live files mutated, zero network calls, zero paid model sessions**:

1. **Attribution & Git identity preservation:**
   - `--harness` + `--model` -> `OpenCode (GLM 5.3)`; `--harness` only -> `OpenCode` (no guessed model); neither -> `<app_slug>[bot]`; `--model` alone or `--harness ""` + non-empty `--model` -> exit `2`; `--model ""` clears inherited `AGENT_RUN_MODEL`; `--harness ""` clears both; switching `--harness Codex` without `--model` drops inherited `AGENT_RUN_MODEL` (`Codex`, never `Codex (GLM 5.3)`).
   - `agent-run review` ignores outer `AGENT_RUN_MODE=author` harness/model env vars; author-mode `session_env()` pops stale `AGENT_RUN_REVIEW_REPO`/`AGENT_RUN_REVIEW_PR`.
   - CLI flags override `AGENT_RUN_HARNESS`/`AGENT_RUN_MODEL`; invalid characters (`<`, `>`, `\n`) rejected.
   - Real Git repo tests: new commits, model switch mid-task, repo-local `[user]`/`[author]`/`[committer]` override, ambient `GIT_AUTHOR_NAME` popped, `git rebase` (normal + conflict `--continue` + `-i fixup`), `git cherry-pick`, `git commit --amend --no-edit` (preserves author) vs `--amend --reset-author` (updates author), `git var GIT_AUTHOR_IDENT`/`GIT_COMMITTER_IDENT`.
2. **Config schema & peer App pool:**
   - Legacy flat 5-key `config.toml` loads unchanged with zero migration.
   - Multi-profile v2 TOML with 1, 2, and 3 peer Apps; mixed v1/v2 rejected; unknown keys/invalid profile names rejected; bad PEM permissions (`0644`) rejected for selected profile while healthy sibling profile still works.
   - `setup --profile <new>` upgrades legacy flat config to v2 preserving original profile, verifying token mint before writing.
   - Bot equality detects aliases sharing `github_app_id`, `bot_user_id`, or normalized login.
3. **Cache, lock & `GH_CONFIG_DIR` isolation:**
   - Separate `tokens/app-<id>-inst-<id>.{json,lock}` per App and per installation (`0600` in `0700`).
   - Concurrent multiprocessing mint test (same key mints once; two distinct keys mint independently without cross-contamination).
   - `GH_CONFIG_DIR` isolation verified: fake/real `gh` never sees user `hosts.yml` when `GH_TOKEN` is absent.
4. **Profile selection, persistent state & concurrent worktrees:**
   - Precedence: `-p` > `AGENT_RUN_PROFILE` > branch binding > worktree binding > `default_profile`/sole profile > fail closed (`2`).
   - Concurrent processes writing `state.json` under `state.lock` produce valid, complete bindings with no lost updates.
   - Linked Git worktrees on different branches stay isolated in state and session shims; detached-HEAD rebase resolves branch binding cleanly.
   - `gh pr create` auto-captures `pr_number` into state; `status`, `assign`, `reassign`, `unassign`, `cleanup --stale --dry-run` verified.
5. **Review fail-closed enforcement:**
   - `agent-run review` against mocked GitHub REST `pulls/<n>`: distinct bot succeeds and persists `reviewer_profile` without mutating `author_profile`; CLI usage errors (both/neither `--check` & `<command>`, conflicting `--repo`/`--pr`, non-`github.com` host) exit `2`.
   - Direct `agent-run -p reviewer gh pr review 42 --approve` in an unbound worktree/branch does **not** auto-bind `author_profile` on `worktrees`/`branches`, persisting only `reviewer_*` on `pull_requests`.
   - Same profile, alias of same App (`bot_user_id`/`github_app_id` match), unknown profile, missing/broken PEM, token mint failure, read-only `pull_requests` permission, 404/403/unverifiable PR author, and wrong-PR target in review session are **all rejected fail-closed** with zero personal-token fallback.
   - Direct `agent-run gh pr review ...`, in-session `gh pr review ...`, `gh api` REST review writes (including full `https://api.github.com/repos/...` URLs and `{owner}`/`{repo}` placeholders), and `gh api graphql` / `/graphql` review mutations (inline, `@file`/`--input`, and stdin) are intercepted and enforced; read-only `gh api -X GET .../reviews -f per_page=100` and `-h`/`--help` calls pass through; `gh pr create --web`/`--dry-run`/`--help` skip PR auto-capture.
   - `review --check` and `status --check` report `reviewDecision` separately from submission eligibility; default `status` and `profiles` make zero network calls or writes.
6. **Installer, backup & rollback (`scripts/install.py`):**
   - Fresh install into empty temp `HOME`/`XDG_DATA_HOME` sets exact `0755`/`0644` modes, skips empty backup cleanly, and passes smoke checks.
   - Upgrade ensures `0700` `backups/` parent and timestamped dir with verified `manifest.json` SHA-256s, clears stale `__pycache__`, and leaves live `config.toml`/PEM/`state.json` untouched (verified via `stat`/hash).
   - `rollback` restores previous version bit-for-bit with exact modes, clears stale `__pycache__`, and passes smoke checks (and exits `1` cleanly when no backup exists).
