from __future__ import annotations

from pathlib import Path
import subprocess

from py_tier_guard.config import GuardConfig, TierConfig
from py_tier_guard.git_changed import detect_changed_files, select_changed_tests
from py_tier_guard.runner import discover_tests


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return res.stdout.strip()


def test_reverse_dependency_graph_and_watched_paths(tmp_path: Path) -> None:
    _write(tmp_path / "src" / "__init__.py", "")
    _write(tmp_path / "src" / "leaf.py", "def val():\n    return 1\n")
    _write(tmp_path / "src" / "mid.py", "from .leaf import val\n")
    _write(tmp_path / "src" / "other.py", "def nope():\n    return 2\n")
    _write(tmp_path / "data" / "weights.bin", "00")

    _write(tmp_path / "tests" / "__init__.py", "")
    _write(tmp_path / "tests" / "test_a.py", "from src.mid import val\n")
    _write(tmp_path / "tests" / "test_b.py", "from src.other import nope\n")
    _write(
        tmp_path / "tests" / "test_heavy.py",
        'TEST_TIER = "heavy"\nWATCHED_PATHS = ("data/weights.bin",)\n',
    )

    cfg = GuardConfig(
        root=tmp_path,
        local_roots=("src", "tests"),
        test_roots=("tests",),
        shared_core_prefixes=("src/core_shared.py",),
    )
    tests = discover_tests(tmp_path, cfg)

    # Multi-hop reverse dependency: src/leaf.py -> src/mid.py -> tests/test_a.py
    sel_leaf = select_changed_tests(tmp_path, cfg, tests, ["src/leaf.py"])
    assert [t.module for t in sel_leaf] == ["tests.test_a"]

    # Watched non-Python data file triggers heavy test
    sel_data = select_changed_tests(tmp_path, cfg, tests, ["data/weights.bin"])
    assert [t.module for t in sel_data] == ["tests.test_heavy"]

    # Shared core prefix triggers all tests
    sel_shared = select_changed_tests(tmp_path, cfg, tests, ["src/core_shared.py"])
    assert [t.module for t in sel_shared] == ["tests.test_a", "tests.test_b", "tests.test_heavy"]


def test_always_run_default_tier_on_changed(tmp_path: Path) -> None:
    _write(tmp_path / "tests" / "test_fast.py", "import unittest\n")
    _write(
        tmp_path / "tests" / "test_heavy.py",
        'TEST_TIER = "heavy"\nWATCHED_PATHS = ("src/model.py",)\n',
    )
    cfg = GuardConfig(
        root=tmp_path,
        always_run_default_tier_on_changed=True,
        tiers={"fast": TierConfig(name="fast")},
    )
    tests = discover_tests(tmp_path, cfg)
    sel = select_changed_tests(tmp_path, cfg, tests, ["README.md"])
    assert [t.module for t in sel] == ["tests.test_fast"]


def test_detect_changed_files_in_real_git_repo(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-b", "main")
    _write(tmp_path / "src" / "a.py", "X = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init")

    # Commit a change on a feature branch relative to main
    _git(tmp_path, "checkout", "-b", "feat/x")
    _write(tmp_path / "src" / "b.py", "Y = 2\n")
    _git(tmp_path, "add", "src/b.py")
    _git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "add b")

    # Plus an untracked file and modified tracked file
    _write(tmp_path / "src" / "a.py", "X = 2\n")
    _write(tmp_path / "src" / "untracked.py", "Z = 3\n")

    changed = detect_changed_files(tmp_path, base_ref="main")
    assert changed == ["src/a.py", "src/b.py", "src/untracked.py"]
