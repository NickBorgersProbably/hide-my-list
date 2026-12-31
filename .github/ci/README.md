# `.github/ci/` — CI agent container

Dedicated CI-only container image used by every automated agent
workflow in this repo (`codex`, `codex-diagnose-workflow-failure`,
`review-coverage-evaluator`, `review-reviewer`, `review-fixer`). Every
one of those runs on Codex, tiered by judgment weight — see
`.github/ci/agent-models.env` and
`docs/agentic-pipeline-learnings.md` §2.12. This image is distinct
from `.devcontainer/Dockerfile`, which is for human IDE workflows.

## Why the split

Running CI agents through the devcontainer was fragile across the
self-hosted runner's shared-docker-socket topology — bind-mount sources
had to live under the host-visible `/tmp/runner-work` tree, the inner
container needed to be writable by the runner's UID, and every path
assumption had to be re-verified. Splitting into a purpose-built CI
image eliminates the whole class of "devcontainer abstraction leaks
through the shared socket" bugs.

## Files

| File | Purpose |
|---|---|
| `Dockerfile` | Image recipe. `ubuntu:24.04` base, UID-1000 `ci` user, pinned Claude Code / Codex / actionlint / Node major. Installs shellcheck, yamllint, gh, Mermaid npm globals, envsubst. Claude Code stays baked in for local/manual debugging even though no CI workflow invokes it. |
| `versions.env` | Single source of truth for CLI version pins. Consumed by `.github/workflows/ci-image.yml` as `--build-arg`s. |
| `agent-models.env` | Single source of truth for the Codex model id + reasoning-effort behind the "frontier" and "luna" tiers. Every CI role that calls Codex sources this file; which tier a role uses is decided where that role is wired up (e.g. the role case statement in `review-reviewer.yml`), not here. |
| `caveman-rules.md` | Canonical CI-only caveman prompt contract. `review-codex-run` and `review-codex-resume` prepend it to review prompts and validate its pinned source version against `CAVEMAN_VERSION`. |
| `README.md` | This file. |

## Relationship to `.devcontainer/`

| Aspect | `.devcontainer/` | `.github/ci/` |
|---|---|---|
| Audience | Human developers | CI agent workflows |
| Lifecycle hooks | Yes (`initializeCommand`, `postCreateCommand`) | None |
| Host bind mounts | Yes (credentials passthrough, host config) | None |
| Credential passthrough | Copied from host files via `init-host-credentials.sh` | `-e` env vars at `docker run` time |
| User | `vscode` via `updateRemoteUserUID` | `ci` (UID 1000) baked in |
| Base image | `mcr.microsoft.com/devcontainers/base:ubuntu` | `ubuntu:24.04` |
| Cache image | `ghcr.io/nickborgersprobably/hide-my-list-devcontainer:latest` | `ghcr.io/nickborgersprobably/hide-my-list-ci:latest` |
| Build pipeline | (existing) | `.github/workflows/ci-image.yml` |

## How workflows consume the image

Review pipeline v2 uses two direct-`docker run` composite actions
against the CI image, both Codex:

- `./.github/actions/review-codex-run` — read-only reviewers; also the fresh-Codex fixer fallback (human PRs, missing-trailer cases) with `read_only: false`
- `./.github/actions/review-codex-resume` — resumed Codex author session as fixer (`codex exec resume --last`)

The other agent workflows (`codex`, `codex-diagnose-workflow-failure`,
`review-coverage-evaluator`) invoke `docker run` inline, also Codex.

All of them call `scripts/ensure-ci-image.sh` before launch. The helper
tries `docker pull` first and, if the configured tag is missing in GHCR
or otherwise unavailable, rebuilds the CI image locally from
`.github/ci/Dockerfile` using the pinned versions in `versions.env`.

They then follow the same topology rules learned from the
home-automation refactor:

- **Mount sources must be host-visible**. The runner is a container on
  dockergeneric with a shared `/var/run/docker.sock`, so bind-mount
  sources resolve against the *host's* filesystem, not the runner's.
  Only `/tmp/runner-work/*` (= `$GITHUB_WORKSPACE`, `$RUNNER_TEMP`) is
  bind-mounted from host → runner, so all staging lives there.
- **Files mounted into the container must be readable by UID 1000**.
  Files created by the runner's user (typically UID 1001) need
  `chmod 644` or looser so the `ci` user inside can read them.
- **Output captured via tee must write to a pre-chmod-777 staging
  directory** under `$RUNNER_TEMP`, then be copied back to the
  caller-requested path on the runner side. (Review pipeline v2
  sidesteps this because it writes its structured JSON output directly
  to `.review-output/` inside the bind-mounted workspace.)
- **No `sudo` on the runner.** The isolated homelab runners (one
  rootless Docker daemon per repo, a fresh container per job) have no
  sudo and no pip. To get back files the container wrote, call
  `scripts/reclaim-ownership.sh <image> <dir>`, which runs the chown in a
  throwaway container. For host-side Python tools, use
  `actions/setup-python` first. Both work on the legacy runners too.
- **Always `--network host`** so the nested container inherits the
  runner's Tailscale connection to LiteLLM at
  `https://llm-cloud.featherback-mermaid.ts.net/v1`.
- **Every role goes through `.devcontainer/configure-codex.sh`**, which
  writes `~/.codex/config.toml` from `CODEX_MODEL` /
  `CODEX_MODEL_REASONING_EFFORT` (sourced from `.github/ci/agent-models.env`
  by the calling workflow) against the OpenAI-compatible LiteLLM path.

## Issue Resolution Agent issue-resolution entry points

`.github/workflows/codex.yml` contains a `resolve-issue` job that opens
PRs for trusted issue-resolution requests. It has two entry points:

- Issue lifecycle events: `opened`, `reopened`, or `unlabeled` after
  `codex-started` or `claude-started`
- `/autoresolve [codex|claude]` issue comments on open non-PR issues
  from trusted original authors

Every run authors with Codex on the frontier model tier
(`.github/ci/agent-models.env`). `/autoresolve claude` and the
`agent:claude` label are still accepted (back-compat for old
comments/labels) but always redirect to `codex` — the workflow posts a
one-time explanatory comment on the issue when that happens. Agent
resolution order:
1. `/autoresolve codex` or `/autoresolve claude` comment command (`claude` redirects)
2. `agent:codex` or `agent:claude` issue label (`claude` redirects)
3. Repo default (Codex)

The author's session is packed and uploaded as the
`author-session-codex-<run-id>` workflow artifact, and an
`Author-Session: codex/<run-id>` trailer is written into the PR body.
The v2 fixer parses the trailer, downloads the artifact from the
original `resolve-issue` run, and resumes the original author session
for context-aware fixes rather than using a fresh model.

The comment-command path is intentionally narrower than "any
collaborator can point Codex at any issue": the commenter still has to
pass the workflow's collaborator authorization gate, and the underlying
issue must already have been opened by an `OWNER`, `MEMBER`, or
`COLLABORATOR`. That preserves the same trust boundary as the
issue-lifecycle path before the self-hosted resolver reads issue
content or runs with write-capable credentials.

## Rebuilding the image locally

```bash
# From repo root:
source .github/ci/versions.env
docker build \
  -f .github/ci/Dockerfile \
  --build-arg CLAUDE_CODE_VERSION="$CLAUDE_CODE_VERSION" \
  --build-arg CODEX_CLI_VERSION="$CODEX_CLI_VERSION" \
  --build-arg ACTIONLINT_VERSION="$ACTIONLINT_VERSION" \
  --build-arg NODE_MAJOR="$NODE_MAJOR" \
  -t hide-my-list-ci-local .

# Verify the toolchain:
docker run --rm hide-my-list-ci-local -lc '
  set -e
  claude --version
  codex --version
  gh --version
  actionlint -version
  node --version
  shellcheck --version | head -2
  yamllint --version
  node -e "require(\"mermaid\")"
'

# Exercise against a real workspace:
docker run --rm \
  -v "$(pwd):/workspace" \
  -w /workspace \
  hide-my-list-ci-local \
  -lc 'shellcheck scripts/*.sh'
```

## Version bumps

Pinned versions live in `versions.env`. Bump the values there, then
rebuild the image (or let the next `ci-image.yml` run on a merge to
main pick them up via its `paths:` filter).
