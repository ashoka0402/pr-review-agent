"""Exercise the packaged script independently, using real local Git snapshots."""

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from scripts.package_agent_skill import FILES, package

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills/pr-review-agent/scripts/review.py"


def git(repo, *args):
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "main.py").write_text("print('old')\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    return repo, git(repo, "rev-parse", "HEAD")


def commit(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change")
    return git(repo, "rev-parse", "HEAD")


def review(repo, base, *extra, script=SCRIPT, tools=False):
    args = [sys.executable, "-I", str(script), "--repo", str(repo), "--base", base]
    if not tools:
        args.append("--no-tools")
    proc = subprocess.run([*args, *extra], capture_output=True, text=True, timeout=120, check=False)
    return proc.returncode, json.loads(proc.stdout)


def test_collects_pinned_syntax_evidence_without_executing(repository):
    repo, base = repository
    (repo / "a file.py").write_text("def broken(:\n", encoding="utf-8")
    (repo / "main.py").write_text(
        "from pathlib import Path\nPath('executed').write_text('bad')\n", encoding="utf-8"
    )
    head = commit(repo)
    (repo / "a file.py").write_text("pass\n", encoding="utf-8")  # uncommitted fix
    before = git(repo, "status", "--porcelain")
    code, data = review(repo, base)
    assert code == 0
    assert data["head"] == head and data["merge_base"] == base
    assert data["total_files"] == 2
    assert any(
        f["path"] == "a file.py" and f["line"] == 1 and f["tool"] == "ast" and "def broken" in f["evidence"]
        for f in data["findings"]
    )
    assert not (repo / "executed").exists()
    assert git(repo, "status", "--porcelain") == before
    assert data["files"][0]["analyzers"]["ruff"]["head"] == "disabled"


def test_uses_merge_base_not_tip(repository):
    repo, base = repository
    git(repo, "branch", "base")
    (repo / "main.py").write_text("print('feature')\n", encoding="utf-8")
    head = commit(repo)
    git(repo, "checkout", "-q", "base")
    (repo / "unrelated.py").write_text("pass\n", encoding="utf-8")
    next_base = commit(repo)
    code, data = review(repo, next_base, "--head", head)
    assert code == 0
    assert data["base_tip"] == next_base and data["merge_base"] == base
    assert [f["path"] for f in data["files"]] == ["main.py"]


def test_sensitive_binary_deleted_and_unsupported_files(repository):
    repo, base = repository
    (repo / ".env").write_text("DO_NOT_EXPOSE=private\n", encoding="utf-8")
    (repo / "data.py").write_text('api_key = "test-secret-value"\n', encoding="utf-8")
    (repo / "blob.dat").write_bytes(b"abc\x00def")
    (repo / "logic.js").write_text("const value = 2;\n", encoding="utf-8")
    (repo / "main.py").unlink()
    (repo / "link").symlink_to(".env")
    commit(repo)
    code, data = review(repo, base)
    assert code == 0
    files = {f["path"]: f for f in data["files"]}
    assert "sensitive" in files[".env"]["coverage"]
    assert "credential" in files["data.py"]["coverage"]
    assert "Binary" in files["blob.dat"]["coverage"]
    assert "unsupported language" in files["logic.js"]["static_analysis"]
    assert "deleted" in files["main.py"]["coverage"]
    assert "Non-regular" in files["link"]["coverage"]
    assert "test-secret-value" not in json.dumps(data)
    assert "DO_NOT_EXPOSE" not in json.dumps(data)


def test_renames_and_bounded_scope(repository):
    repo, base = repository
    git(repo, "mv", "main.py", "renamed.py")
    (repo / "z.py").write_text("print(2)\n", encoding="utf-8")
    commit(repo)
    code, data = review(repo, base, "--max-files", "1")
    assert code == 0
    assert data["total_files"] == 2 and data["omitted_files"] == 1
    renamed = data["files"][0]
    assert renamed["old_path"] == "main.py" and renamed["path"] == "renamed.py"
    assert renamed["added_lines"] == []


def test_bad_ref_fails_with_json(repository):
    repo, _ = repository
    code, data = review(repo, "does-not-exist")
    assert code == 2
    assert "error" in data


def test_baseline_and_real_analyzers(repository, monkeypatch):
    repo, _ = repository
    # The developer requirements install tools next to the Python interpreter.
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    if not all(shutil.which(tool) for tool in ("ruff", "bandit", "radon")):
        pytest.skip("Optional analyzer executables not installed")
    (repo / "main.py").write_text("print(existing_name)\n", encoding="utf-8")
    base = commit(repo)
    (repo / "main.py").write_text(
        "print(existing_name)\nprint(new_name)\nimport subprocess\nsubprocess.run(input(), shell=True)\n",
        encoding="utf-8",
    )
    commit(repo)
    code, data = review(repo, base, tools=True)
    assert code == 0
    cover = data["files"][0]["analyzers"]
    assert all(cover[tool]["head"] == "ok" for tool in ("ruff", "bandit", "radon"))
    findings = data["findings"]
    assert any(f["tool"] == "ruff" and f["rule"] == "F821" and f["line"] == 2 for f in findings)
    assert any(f["tool"] == "bandit" and f["line"] == 4 for f in findings)
    assert not any(f["line"] == 1 for f in findings)


def test_reproducible_package_and_independent_script(repository, tmp_path):
    repo, base = repository
    (repo / "main.py").write_text("def broken(:\n", encoding="utf-8")
    commit(repo)
    first, second = package(tmp_path / "one.zip"), package(tmp_path / "two.zip")
    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        assert set(archive.namelist()) == set(FILES)
        assert archive.testzip() is None
        script = tmp_path / "standalone.py"
        script.write_bytes(archive.read("scripts/review.py"))
        assert len(script.read_bytes()) < 20_000
    code, data = review(repo, base, script=script)
    assert code == 0
    assert any(f["tool"] == "ast" for f in data["findings"])


def test_repository_root_required(repository):
    repo, base = repository
    sub = repo / "nested"
    sub.mkdir()
    code, data = review(sub, base)
    assert code == 2
    assert "error" in data


def test_missing_analyzers_are_reported(repository, tmp_path, monkeypatch):
    repo, base = repository
    (repo / "main.py").write_text("print('new')\n", encoding="utf-8")
    commit(repo)
    only_git = tmp_path / "trusted-tools"
    only_git.mkdir()
    (only_git / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", str(only_git))
    code, data = review(repo, base, tools=True)
    assert code == 0
    analyzers = data["files"][0]["analyzers"]
    assert analyzers["ast"]["head"] == "ok"
    assert all(analyzers[tool]["head"] == "unavailable" for tool in ("ruff", "bandit", "radon"))
