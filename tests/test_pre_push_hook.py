"""main・stg・prd を守る手元のフック(.githooks/pre-push。branch-strategy.md の §4.1)。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

HOOK = Path(".githooks/pre-push").resolve()
ZERO = "0" * 40
SH = shutil.which("sh")

pytestmark = pytest.mark.skipif(SH is None, reason="sh がない")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> dict[str, str]:
    """コミットが3つの、手元だけのリポジトリ(base → a、base → b の枝分かれ)。"""
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "test")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "a")
    a = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "checkout", "-q", "-b", "other", base)
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "b")
    b = _git(tmp_path, "rev-parse", "HEAD")
    return {"dir": str(tmp_path), "base": base, "a": a, "b": b}


def _push(repo: dict[str, str], remote_ref: str, local_sha: str, remote_sha: str) -> subprocess.CompletedProcess[str]:
    # git と同じく、LF の行で渡す(Windows のテキストモードだと CRLF になり、SHA の末尾に CR が付くため、バイト列で渡す)
    line = f"refs/heads/x {local_sha} {remote_ref} {remote_sha}\n".encode()
    result = subprocess.run(
        [SH, str(HOOK), "origin", "https://example.invalid/repo.git"],
        check=False, input=line, cwd=repo["dir"], capture_output=True,
    )
    return subprocess.CompletedProcess(
        result.args, result.returncode, result.stdout.decode("utf-8"), result.stderr.decode("utf-8")
    )


def test_feature_branch_is_allowed(repo):
    assert _push(repo, "refs/heads/feature/x", repo["a"], ZERO).returncode == 0


def test_direct_push_to_main_is_rejected(repo):
    result = _push(repo, "refs/heads/main", repo["a"], repo["base"])
    assert result.returncode == 1
    assert "プルリクエスト" in result.stderr


@pytest.mark.parametrize("branch", ["main", "stg", "prd"])
def test_deleting_protected_branch_is_rejected(repo, branch):
    assert _push(repo, f"refs/heads/{branch}", ZERO, repo["a"]).returncode == 1


@pytest.mark.parametrize("branch", ["stg", "prd"])
def test_fast_forward_to_stg_prd_is_allowed(repo, branch):
    assert _push(repo, f"refs/heads/{branch}", repo["a"], repo["base"]).returncode == 0


@pytest.mark.parametrize("branch", ["stg", "prd"])
def test_creating_stg_prd_is_allowed(repo, branch):
    assert _push(repo, f"refs/heads/{branch}", repo["a"], ZERO).returncode == 0


@pytest.mark.parametrize("branch", ["stg", "prd"])
def test_non_fast_forward_to_stg_prd_is_rejected(repo, branch):
    result = _push(repo, f"refs/heads/{branch}", repo["b"], repo["a"])
    assert result.returncode == 1
    assert "早送り" in result.stderr


def test_unknown_remote_commit_is_rejected(repo):
    unknown = "1234567890" * 4
    assert _push(repo, "refs/heads/stg", repo["a"], unknown).returncode == 1
