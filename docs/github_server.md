# GitHub's official MCP server (read-only)

The reviewer reads PR data (info, changed files, diff, CI status) through **GitHub's official MCP server**
(D1), run **locally** as a pinned, checksum-verified binary. Only one tool is enabled: `pull_request_read`,
in read-only mode. The server is not part of this repository and is never committed.
D-numbers (such as D1) refer to the design decisions in [PROJECT_SPEC.md](../PROJECT_SPEC.md#3-decisions-made-do-not-change-without-asking).

## Version

| Item | Value |
|---|---|
| Release | [v2.4.1](https://github.com/github/github-mcp-server/releases/tag/v2.4.1) (17 Dec 2026, immutable release) |
| Windows asset | `github-mcp-server_Windows_x86_64.zip` |
| sha256 | `afd67ae06e307298d63335ff9621d2294e50bcdd05acf96f2437686593c87c99` |
| Binary reports | `Version: 2.4.1`, `Commit: f93e28a5369e3519df8a5edbad0cb7e1df10a76b` |

Other platforms: pick your asset from the same release (`Darwin_arm64`, `Linux_x86_64`, ...) and check it
against `github-mcp-server_2.4.1_checksums.txt`.

## 1. The token

Use a **fine-grained** personal access token with **Repository access: Public repositories** (read-only,
no extra permissions), for example with a 90-day expiry. GitHub: *"Tokens always include read-only access to
all public repositories on GitHub"*, which covers PR info, files and diffs of public repos. The token cannot
write anything or read private repos. Put it in `.env` as `GITHUB_READ_TOKEN` (git-ignored). Never paste it
into a chat or a committed file.

## 2. Download and verify (Git Bash)

```
mkdir -p ~/Downloads/ghmcp && cd ~/Downloads/ghmcp
B=https://github.com/github/github-mcp-server/releases/download/v2.4.1
curl -fL --retry 5 --retry-all-errors -o github-mcp-server_Windows_x86_64.zip "$B/github-mcp-server_Windows_x86_64.zip"
curl -fL --retry 5 -o checksums.txt "$B/github-mcp-server_2.4.1_checksums.txt"
sha256sum -c --ignore-missing checksums.txt      # must print: github-mcp-server_Windows_x86_64.zip: OK
```

Also compare `sha256sum github-mcp-server_Windows_x86_64.zip` with the sha256 in the table above.
**If it does not match, do not use the file.** A cut-off download also fails this check. On a flaky
connection, delete the file and download it again.

Unzip to a fixed folder outside the repo and check the version:

```
mkdir -p ~/.local/github-mcp-server/2.4.1
unzip -o github-mcp-server_Windows_x86_64.zip -d ~/.local/github-mcp-server/2.4.1
~/.local/github-mcp-server/2.4.1/github-mcp-server.exe --version     # Version: 2.4.1
```

## 3. Register it in Claude Code (local scope)

Run from the repository folder (where `.env` is). The token is read straight from `.env`, so it is never
typed or shown:

```
TOK="$(sed -n 's/^GITHUB_READ_TOKEN=//p' .env | tr -d '\r')"
claude mcp add github -s local -e "GITHUB_PERSONAL_ACCESS_TOKEN=$TOK" \
  -- '<absolute path>\github-mcp-server.exe' stdio --read-only --tools pull_request_read
unset TOK
```

- Put the name (`github`) **before** `-e`: `-e` accepts several values, so a name after it is read as another variable.
- **Local scope** stores the entry (with the token) in your `~/.claude.json`, for this project only. Nothing
  is committed, and there is no `.mcp.json`. Storing the token there is acceptable because it is a
  public-only, read-only token. Do not share `~/.claude.json`.
- `--read-only`: write tools are disabled even if requested ("takes precedence over any other configuration").
- `--tools pull_request_read`: the only tool exposed (checked: Claude Code lists exactly
  `mcp__github__pull_request_read`). `--tools` alone does **not** turn on the default toolsets.
- Lockdown mode stays off. It hides public-repo content from users without push access, which could
  hide the PR being reviewed. All PR content is treated as untrusted anyway (D14).
- `claude` not on PATH? See the bundled-CLI note in [analysis_server.md](analysis_server.md).

Check: `claude mcp list` -> `github: ... - ✔ Connected`. Avoid `claude mcp get github`: it prints the env
values, including the token.

When the token expires or is replaced: `claude mcp remove github -s local`, then register again.

## 4. What `pull_request_read` can do

One tool with a `method` argument (plus `owner`, `repo`, `pullNumber`; `page`/`perPage` for lists):
`get`, `get_diff`, `get_files`, `get_status` (combined commit status), `get_check_runs`, `get_commits`,
`get_reviews`, `get_review_comments`, `get_comments`.

## Example questions

1. *"Using the github server, list the changed files of psf/requests PR #6963 and show the diff."*
2. *"What CI check runs are attached to the head commit of psf/requests PR #6963?"*
3. *"Who opened psf/requests PR #6963, and what does its description say?"* (method `get`)

### Real run (`claude -p`, 2026-12-22)

`claude -p "...psf/requests pull request #6963: (1) get_files, (2) get_diff, (3) get_check_runs..."
--allowedTools "mcp__github__pull_request_read"`: 5 turns, 0 permission denials, ~36 s.

- `get_files` -> 2 files: `src/requests/utils.py` (+1 −8), `tests/test_utils.py` (+19 −0), with patches.
- `get_diff` -> the full unified diff (2,150 characters).
- `get_check_runs` -> no error, `{"check_runs":[],"total_count":0}`. The public API without a token also shows
  0 check runs, 0 commit statuses and 0 Actions runs for that commit, so it really has none attached.

Claude's summary (excerpt): *"The PR simplifies `get_netrc_auth` in `src/requests/utils.py` by removing the
`try/except KeyError` around `os.path.expanduser(f)` ... It also adds a `TestGetNetrcAuth` test class ... one
checks that a tricky URL (`http://example.com:@evil.com/...`) doesn't leak `example.com`'s credentials to
another host."*

In its answer Claude guessed that `&apos;` in the test URL (`.../evil.com/&apos;"`) was "probably an
HTML-escaped `'` added by the tool". **That guess was wrong.** GitHub's raw diff (REST API with
`Accept: application/vnd.github.v3.diff`, no MCP) contains the same literal `&apos;`. It is in the PR's
source, and the server returned the text unchanged. Lesson for 5.x: the model's guesses about the data need
checking, which is what the code checks in validation (5.4) are for.
