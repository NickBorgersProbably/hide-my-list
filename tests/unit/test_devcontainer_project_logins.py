"""The devcontainer must work with persistent logins mounted over its own.

A launcher may mount a per-project directory over ~/.config/gh and ~/.codex so
that logins survive recreating the container.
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
