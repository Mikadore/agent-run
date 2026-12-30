# agent-run

`agent-run` launches any local command with a GitHub App installation identity. It is provider independent and works from Bash, xonsh, or another shell without shell functions.

## Install and configure

The executable is `~/.local/bin/agent-run`. Configuration is a flat TOML file at `$XDG_CONFIG_HOME/agent-run/config.toml`, defaulting to `~/.config/agent-run/config.toml`. The token cache is under `$XDG_CACHE_HOME/agent-run/`, defaulting to `~/.cache/agent-run/`. The implementation, tests, and `gh` shim live under `$XDG_DATA_HOME/agent-run/`, defaulting to `~/.local/share/agent-run/`.

The token generator is the `Link-/gh-token` GitHub CLI extension. This installation uses version 2.0.10. If it is missing on another machine:

```bash
gh extension install Link-/gh-token
agent-run setup
```

`setup` asks for the App ID and private PEM key path when they cannot be found in environment variables or the usual key locations. It uses `gh token installations` to discover the installation ID and app slug, looks up the bot account ID through GitHub’s public API, restricts the key to mode `0600`, and verifies that it can mint an installation token before saving configuration. When multiple installations exist, it asks which account to use. The config directory is mode `0700`; config, token cache, and lock files are mode `0600`.

The config contains only:

```toml
github_app_id = 123456
app_slug = "my-agent-app"
installation_id = 12345678
bot_user_id = 123456789
private_key_path = "/home/me/.config/github-app/private-key.pem"
```

Run `agent-run doctor` after setup.

## Use

```bash
agent-run codex
agent-run claude
agent-run opencode
agent-run bash
agent-run git push
agent-run gh pr create --fill
agent-run doctor
```

Arguments, working directory, terminal streams, signals, and exit status pass through to the launched program. `agent-run doctor` is a diagnostic command and does not launch a child process.

## How it works

- `gh token generate --key … --app-id … --installation-id …` mints an installation token. `agent-run` parses its JSON response and stores the token plus expiration in a locked, atomically replaced, user-only cache. Tokens are renewed when fewer than five minutes remain. Concurrent sessions share the lock and cache.
- Each `gh` call inside a session is routed to a small shim. The shim gets a current token, clears inherited token variables, sets `GH_TOKEN` for the real `gh` process, and then replaces itself with that process. Authentication failures stop the call; there is no personal-token fallback.
- Git identity comes from `GIT_AUTHOR_*` and `GIT_COMMITTER_*` as `<app-slug>[bot]` and `<bot-user-id>+<app-slug>[bot]@users.noreply.github.com`. Session-only Git config filters credential helpers, HTTP auth headers, URL rewrites, identity, and signing settings out of private system/global config snapshots; it preserves unrelated settings. It then disables commit signing, installs a helper scoped to HTTPS `github.com`, and rewrites `git@github.com:` and `ssh://git@github.com/` remotes to HTTPS. No global/repository config or remote URL is changed. A conflicting repository-local GitHub rewrite or a remote with embedded credentials stops launch with an actionable error.
- Git sends the helper the requested host. The helper returns credentials only for `https://github.com`; it never stores credentials and refuses other hosts.

GitHub documents installation tokens for both REST and GraphQL APIs, HTTP Git access, and repository-scoped permissions. The requested `gh api`, `gh pr create/view/comment`, and `gh issue view/comment` operations can work when the App has the required repository permissions (typically Metadata read, Contents write, Issues write, and Pull requests write). Endpoint and GraphQL permission requirements still apply. Some `gh` commands need a user account token or user-only API and therefore are not suitable for this installation identity—for example `gh auth login/switch/refresh` and gist operations. Use a user-authenticated terminal for those, or call a supported repository REST endpoint with `gh api` when an equivalent endpoint exists. See [GitHub App installation authentication](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation) and [installation-token endpoints](https://docs.github.com/en/rest/authentication/endpoints-available-for-github-app-installation-access-tokens).

## Diagnostics and tests

```bash
agent-run doctor
python3 -m unittest discover -s "${XDG_DATA_HOME:-$HOME/.local/share}/agent-run/tests" -v
```

Doctor reports tool versions, configuration/key permissions, installation authentication and expiration, granted token permissions, accessible repository count, bot Git identity, helper and shim resolution, signing override, and (inside a GitHub checkout) read-only API and `git ls-remote` access checks. It never prints token or key contents. Automated tests use fake token generators and local temporary files; they do not write to GitHub.

## Security and limits

This is an identity wrapper, not a sandbox. An agent running as your Unix user can potentially read your personal GitHub credentials and the App private key, or invoke tools outside this wrapper. The session environment reduces accidental credential use and keeps the ordinary terminal configuration unchanged; it does not isolate a process from your account.

The token is present in the protected cache and in the environment of each `gh` process; Git receives it through the credential-helper protocol. It is never put in a remote URL, CLI argument, persistent Git config, or shell history. Keep the PEM key private and do not expose agent output or process environments to untrusted users.

## Troubleshooting

- `configuration not found`: run `agent-run setup`.
- `gh-token is unavailable`: run `gh extension install Link-/gh-token`, then `agent-run doctor`.
- `No installations were returned`: setup verifies the App key and prints its install link; install the App on the intended account/repositories, then rerun `agent-run setup`.
- Token generation fails: verify the App ID, installation selection, PEM key, and that the installation is active.
- A repository is missing: install the App on that account or add the repository to the App installation’s selected repositories.
- Git push fails: check that the App has Contents write permission. Editing PRs/issues also requires the matching Pull requests/Issues write permission.
- `agent-run doctor` reports embedded URL credentials: remove credentials from `origin`; the wrapper deliberately skips Git access checks for such a remote.
- An SSH URL is unsupported: only the standard `git@github.com:` and `ssh://git@github.com/` forms are rewritten.
