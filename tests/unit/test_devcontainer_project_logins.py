"""The devcontainer must work with persistent logins mounted over its own.

A launcher may mount a per-project directory over ~/.config/gh and ~/.codex so
that logins survive recreating the container. It may also mount the host's Claude
project state, which setup must never delete.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_DEVCONTAINER_DIR = Path(__file__).resolve().parents[2] / ".devcontainer"


def _gh_login_block() -> str:
    text = (_DEVCONTAINER_DIR / "post-create.sh").read_text(encoding="utf-8")
    start = text.index('REPO_TOKEN_FILE="$REPO_ROOT')
    return text[start : text.index("\nfi\n", start) + len("\nfi\n")]


@pytest.mark.parametrize("mounted", [True, False])
def test_host_token_never_replaces_a_mounted_gh_login(tmp_path: Path, mounted: bool) -> None:
    token = tmp_path / ".devcontainer" / ".gh-token"
    token.parent.mkdir()
    token.write_text("fake-host-token\n", encoding="utf-8")
    calls = tmp_path / "gh-calls"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in {
        "mountpoint": f"exit {0 if mounted else 1}",
        "gh": f'cat >/dev/null; echo "$@" >>"{calls}"',
    }.items():
        stub = stubs / name
        stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)

    subprocess.run(
        ["bash", "-ec", _gh_login_block()],
        check=True,
        env={
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path / "home"),
            "REPO_ROOT": str(tmp_path),
        },
    )

    assert calls.exists() is not mounted, "gh auth login must run only without a mounted gh config"
    assert not token.exists(), "the staged host token must be removed either way"


def test_codex_binary_is_installed_outside_the_codex_home() -> None:
    dockerfile = (_DEVCONTAINER_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "| CODEX_HOME=/home/vscode/.local/share/codex sh -s --" in dockerfile, (
        "the Codex installer puts its binary under CODEX_HOME; in ~/.codex a mounted login directory would hide it"
    )


@pytest.mark.parametrize("mount_below", ["", "/memory"])
def test_mounted_project_state_is_never_deleted(tmp_path: Path, mount_below: str) -> None:
    """The mounted directory *is* the host's: clearing it deletes host sessions."""
    home = tmp_path / "home"
    link = home / ".claude" / "projects" / "-w-repo"
    (link / "memory").mkdir(parents=True)
    (link / "memory" / "note.md").write_text("memory", encoding="utf-8")
    (link / "session.jsonl").write_text("session", encoding="utf-8")
    host_config = tmp_path / "host-claude"
    host_config.mkdir()
    projects = tmp_path / "host-projects"
    projects.mkdir()
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(f"1 2 0:1 / {link}{mount_below} rw - ext4 /dev/x rw\n", encoding="utf-8")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    sudo_calls = tmp_path / "sudo-calls"
    (stubs / "sudo").write_text(f'#!/bin/sh\necho "$@" >>"{sudo_calls}"\n', encoding="utf-8")
    (stubs / "sudo").chmod(0o755)

    subprocess.run(
        ["bash", str(_DEVCONTAINER_DIR / "sync-claude-config.sh")],
        check=True,
        env={
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(home),
            "CLAUDE_HOST_CONFIG_DIR": str(host_config),
            "CLAUDE_HOST_PROJECTS_DIR": str(projects),
            "CONTAINER_REPO_ROOT": "/w/repo",
            "MOUNTINFO_FILE": str(mountinfo),
        },
    )

    assert not link.is_symlink()
    assert (link / "session.jsonl").read_text(encoding="utf-8") == "session"
    assert (link / "memory" / "note.md").read_text(encoding="utf-8") == "memory"
    assert sudo_calls.exists() is bool(mount_below), "bind the whole directory only when part of it is mounted"


def test_no_host_claude_credential_is_staged(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text("fake-refresh-token", encoding="utf-8")
    staging = tmp_path / "dc"
    staging.mkdir()
    script = staging / "init-host-credentials.sh"
    script.write_bytes((_DEVCONTAINER_DIR / "init-host-credentials.sh").read_bytes())
    (staging / ".claude-credentials").write_text("fake-refresh-token", encoding="utf-8")

    subprocess.run(["bash", str(script)], check=True, env={"PATH": os.environ["PATH"], "HOME": str(home)})

    leaked = [p.name for p in staging.iterdir() if "fake-refresh-token" in p.read_text(encoding="utf-8")]
    assert leaked == []
