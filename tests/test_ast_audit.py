from __future__ import annotations

from pathlib import Path

from py_tier_guard.ast_audit import ImportKind, audit_imports, extract_imports
from py_tier_guard.config import GuardConfig, TierConfig


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _make_config(
    root: Path,
    *,
    allowed: tuple[str, ...] = ("numpy",),
    local_roots: tuple[str, ...] = ("src", "scripts", "tests"),
) -> GuardConfig:
    return GuardConfig(
        root=root,
        local_roots=local_roots,
        test_roots=("tests",),
        tiers={"fast": TierConfig(name="fast", allowed_dists=allowed)},
    )


def test_three_state_import_classification(tmp_path: Path) -> None:
    import ast

    src = """
import typing
from typing import TYPE_CHECKING
import numpy

if TYPE_CHECKING:
    import pandas

if typing.TYPE_CHECKING:
    from scipy import stats

try:
    import pymupdf
except (ImportError, ModuleNotFoundError):
    pymupdf = None

try:
    import cv2
except Exception:
    cv2 = None

def run():
    import sklearn
    return sklearn
"""
    sites = extract_imports(ast.parse(src))
    by_mod = {s.module: s.kind for s in sites}
    assert by_mod["numpy"] == ImportKind.HARD
    assert by_mod["pandas"] == ImportKind.OPTIONAL
    assert by_mod["scipy"] == ImportKind.OPTIONAL
    assert by_mod["pymupdf"] == ImportKind.OPTIONAL
    assert by_mod["cv2"] == ImportKind.OPTIONAL
    assert by_mod["sklearn"] == ImportKind.LAZY


def test_transitive_closure_leak_chain_and_lazy_strictness(tmp_path: Path) -> None:
    _write(tmp_path / "src" / "__init__.py", "")
    _write(tmp_path / "src" / "a.py", "from src.b import compute\n")
    _write(tmp_path / "src" / "b.py", "import scipy\n\ndef compute():\n    return 1\n")
    _write(tmp_path / "src" / "lazy_mod.py", "def helper():\n    import torch\n    return torch\n")
    _write(tmp_path / "tests" / "__init__.py", "")
    _write(
        tmp_path / "tests" / "test_fast.py",
        "from src.a import compute\nfrom src.lazy_mod import helper\n",
    )

    cfg = _make_config(tmp_path)
    report = audit_imports(cfg, tier="fast", use_installed_dists=False)
    assert not report.ok
    assert len(report.hard_violations) == 1
    hv = report.hard_violations[0]
    assert hv.import_name == "scipy"
    assert hv.chain == ("tests/test_fast.py", "src/a.py", "src/b.py", "scipy")

    assert len(report.lazy_warnings) == 1
    lw = report.lazy_warnings[0]
    assert lw.import_name == "torch"
    assert lw.chain == ("tests/test_fast.py", "src/lazy_mod.py", "torch")

    # Remove hard leak; lazy warning passes normally but fails with strict_lazy=True.
    _write(tmp_path / "src" / "b.py", "import numpy\n\ndef compute():\n    return 1\n")
    ok_report = audit_imports(cfg, tier="fast", strict_lazy=False, use_installed_dists=False)
    assert ok_report.ok
    assert len(ok_report.lazy_warnings) == 1

    strict_report = audit_imports(cfg, tier="fast", strict_lazy=True, use_installed_dists=False)
    assert not strict_report.ok


def test_src_layout_relative_imports_and_ancestor_init(tmp_path: Path) -> None:
    _write(tmp_path / "src" / "mypkg" / "__init__.py", "import yaml\n")
    _write(tmp_path / "src" / "mypkg" / "sub.py", "from . import leaf\n")
    _write(tmp_path / "src" / "mypkg" / "leaf.py", "VALUE = 42\n")
    _write(tmp_path / "tests" / "test_pkg.py", "from mypkg.sub import leaf\n")

    cfg_missing_yaml = _make_config(tmp_path, allowed=("numpy",), local_roots=("src", "tests"))
    rep_fail = audit_imports(cfg_missing_yaml, tier="fast", use_installed_dists=False)
    assert not rep_fail.ok
    assert rep_fail.hard_violations[0].import_name == "yaml"
    assert rep_fail.hard_violations[0].distributions == ("pyyaml",)

    cfg_with_yaml = _make_config(tmp_path, allowed=("pyyaml",), local_roots=("src", "tests"))
    rep_ok = audit_imports(cfg_with_yaml, tier="fast", use_installed_dists=False)
    assert rep_ok.ok


def test_namespace_package_and_root_module(tmp_path: Path) -> None:
    _write(tmp_path / "run_all.py", "def main():\n    return 0\n")
    _write(tmp_path / "src" / "models" / "fit.py", "def fit():\n    return 1\n")
    _write(
        tmp_path / "tests" / "test_ns.py",
        "import run_all\nfrom src.models import fit\n",
    )
    cfg = _make_config(tmp_path)
    report = audit_imports(cfg, tier="fast", use_installed_dists=False)
    assert report.ok


def test_symbol_drift_detection_including_all_star_and_getattr(tmp_path: Path) -> None:
    _write(tmp_path / "src" / "pkg" / "__init__.py", "from .impl import *\n")
    _write(tmp_path / "src" / "pkg" / "impl.py", '__all__ = ["keep_me"]\n\ndef keep_me():\n    pass\n')
    _write(tmp_path / "src" / "pkg" / "dyn.py", "def __getattr__(name):\n    return name\n")
    _write(
        tmp_path / "src" / "consumer.py",
        "from src.pkg import keep_me\nfrom src.pkg.dyn import anything\nfrom src.pkg import dropped_fn\n",
    )
    _write(tmp_path / "tests" / "test_ok.py", "import unittest\n")

    cfg = _make_config(tmp_path)
    report = audit_imports(cfg, tier="fast", use_installed_dists=False)
    assert not report.ok
    assert len(report.symbol_violations) == 1
    sv = report.symbol_violations[0]
    assert sv.source_path == "src/consumer.py"
    assert sv.symbol == "dropped_fn"
    assert sv.target_module == "src.pkg"


def test_self_repo_has_zero_third_party_runtime_imports() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    cfg = GuardConfig(
        root=repo_root,
        local_roots=("src",),
        test_roots=("src",),
        tiers={"runtime": TierConfig(name="runtime", allowed_dists=())},
    )
    entries = [
        (f"py_tier_guard.{p.stem}", p)
        for p in sorted((repo_root / "src" / "py_tier_guard").glob("*.py"))
    ]
    report = audit_imports(
        cfg,
        tier="runtime",
        entry_modules=entries,
        strict_lazy=True,
        use_installed_dists=False,
    )
    assert report.ok, report.to_dict()


def test_audit_all_tiers_uses_per_tier_allowed_dists(tmp_path: Path) -> None:
    from py_tier_guard.config import load_config

    _write(
        tmp_path / "pyproject.toml",
        """
[project]
name = "multi-tier"
version = "0.1.0"
dependencies = ["scipy>=1.10"]

[tool.py-tier-guard]
local_roots = ["src", "tests"]
test_roots = ["tests"]

[tool.py-tier-guard.tiers.fast]
allowed_dists = ["numpy"]
""",
    )
    _write(tmp_path / "tests" / "test_fast.py", "import numpy\n")
    _write(tmp_path / "tests" / "test_heavy.py", 'TEST_TIER = "heavy"\nimport scipy\n')

    cfg = load_config(tmp_path)
    report_ok = audit_imports(cfg, tier="all", use_installed_dists=False)
    assert report_ok.ok
    assert set(report_ok.audited_modules) == {"tests.test_fast", "tests.test_heavy"}
    assert set(report_ok.allowed_distributions) == {"numpy", "scipy"}

    # Putting scipy into fast tier must still fail under tier="all".
    _write(tmp_path / "tests" / "test_fast.py", "import scipy\n")
    report_fail = audit_imports(cfg, tier="all", use_installed_dists=False)
    assert not report_fail.ok
    assert len(report_fail.hard_violations) == 1
    assert report_fail.hard_violations[0].entry_module == "tests.test_fast"
