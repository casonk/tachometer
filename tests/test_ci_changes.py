from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "ci_changes.sh"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("bash"), reason="needs a POSIX bash"
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _commit(repo: Path, path: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"{path}\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", path, "--no-verify", "--no-gpg-sign")


def _decide(repo: Path, *args: str) -> dict[str, str]:
    result = subprocess.run(
        ["bash", str(SCRIPT), *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _commit(tmp_path, "seed.txt")
    return tmp_path


@pytest.mark.parametrize(
    ("path", "tests", "install"),
    [
        ("docs/diagram.puml", "false", "false"),
        ("CHANGELOG.md", "false", "false"),
        ("README.md", "false", "true"),
        ("config/example.toml", "true", "false"),
        ("src/pkg/mod.py", "true", "true"),
        ("pyproject.toml", "true", "true"),
        (".github/workflows/ci.yml", "true", "true"),
    ],
)
def test_jobs_follow_changed_path(repo: Path, path: str, tests: str, install: str) -> None:
    _commit(repo, path)
    assert _decide(repo, "HEAD~1") == {"tests": tests, "install": install}


def test_earlier_code_commit_still_counts(repo: Path) -> None:
    _commit(repo, "src/pkg/mod.py")
    _commit(repo, "CHANGELOG.md")
    assert _decide(repo, "HEAD~2") == {"tests": "true", "install": "true"}


def test_moving_code_into_docs_counts(repo: Path) -> None:
    _commit(repo, "src/pkg/mod.py")
    (repo / "docs").mkdir()
    _git(repo, "mv", "src/pkg/mod.py", "docs/mod.py")
    _git(repo, "commit", "-qm", "move", "--no-verify", "--no-gpg-sign")
    assert _decide(repo, "HEAD~1") == {"tests": "true", "install": "true"}


@pytest.mark.parametrize("args", [(), ("",), ("0" * 40,)])
def test_unknown_base_runs_everything(repo: Path, args: tuple[str, ...]) -> None:
    assert _decide(repo, *args) == {"tests": "true", "install": "true"}
