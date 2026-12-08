from __future__ import annotations

import os
from pathlib import Path
import sys
from unittest import mock

import pytest

from py_tier_guard.config import GuardConfig, TierConfig
from py_tier_guard.runner import build_test_env, discover_tests, format_list_json, run_tests


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def test_discovery_never_drops_unregistered_tests(tmp_path: Path) -> None:
    _write(tmp_path / "tests" / "test_one.py", "import unittest\n")
    _write(
        tmp_path / "tests" / "test_two.py",
        'TEST_TIER: str = "heavy"\nWATCHED_PATHS: tuple[str, ...] = ("src/solver.py",)\n',
    )
    _write(tmp_path / "tests" / "test_three.py", "import unittest\n")

    cfg = GuardConfig(
        root=tmp_path,
        tiers={
            "fast": TierConfig(name="fast", budget_seconds=15.0),
            "heavy": TierConfig(name="heavy", modules={"tests.test_three": ("src/other.py",)}),
        },
    )
    discovered = discover_tests(tmp_path, cfg)
    by_mod = {t.module: t for t in discovered}
    assert by_mod["tests.test_one"].tier == "fast"
    assert by_mod["tests.test_two"].tier == "heavy"
    assert by_mod["tests.test_two"].watched_paths == ("src/solver.py",)
    assert by_mod["tests.test_three"].tier == "heavy"
    assert by_mod["tests.test_three"].watched_paths == ("src/other.py",)

    payload = format_list_json("heavy", discovered, [t for t in discovered if t.tier == "heavy"])
    assert payload["has_tests"] is True
    assert payload["count"] == 2
    assert len(payload["matrix"]["include"]) == 2


def test_unset_env_and_cli_override(tmp_path: Path) -> None:
    cfg = GuardConfig(
        root=tmp_path,
        unset_env=("SECRET_PROFILE",),
        env_defaults={"SOURCE_DATE_EPOCH": "0"},
    )
    with mock.patch.dict(os.environ, {"SECRET_PROFILE": "prod", "EXTRA_FLAG": "1"}):
        env = build_test_env(cfg, extra_unset=("EXTRA_FLAG",))
        assert "SECRET_PROFILE" not in env
        assert "EXTRA_FLAG" not in env
        assert env["SOURCE_DATE_EPOCH"] == "0"


def test_runner_unittest_budget_soft_warn_and_skip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path / "tests" / "__init__.py", "")
    _write(
        tmp_path / "tests" / "test_slow.py",
        "import time, unittest\n"
        "class S(unittest.TestCase):\n"
        "    def test_wait(self):\n"
        "        time.sleep(0.2)\n",
    )
    _write(
        tmp_path / "tests" / "test_skip.py",
        "import unittest\n"
        "class Sk(unittest.TestCase):\n"
        "    @classmethod\n"
        "    def setUpClass(cls):\n"
        "        raise unittest.SkipTest('expected')\n"
        "    def test_x(self):\n"
        "        pass\n",
    )
    _write(
        tmp_path / "tests" / "test_env.py",
        "import os, unittest\n"
        "class E(unittest.TestCase):\n"
        "    def test_clean(self):\n"
        "        self.assertNotIn('DEMO_PROFILE', os.environ)\n",
    )

    cfg = GuardConfig(
        root=tmp_path,
        runner="unittest",
        unset_env=("DEMO_PROFILE",),
        tiers={"fast": TierConfig(name="fast", budget_seconds=0.05, soft_warn_seconds=0.01)},
    )
    tests = discover_tests(tmp_path, cfg)

    with mock.patch.dict(os.environ, {"DEMO_PROFILE": "local"}):
        # Exceeding budget with enforce_budget=True fails with exit code 1.
        rc_fail = run_tests(
            tmp_path,
            [t for t in tests if t.module == "tests.test_slow"],
            cfg,
            python_bin=sys.executable,
            enforce_budget=True,
        )
        assert rc_fail == 1
        out_fail = capsys.readouterr().out
        assert "[BUDGET]" in out_fail

        # Soft warn passes without failing when under budget.
        cfg_soft = GuardConfig(
            root=tmp_path,
            runner="unittest",
            unset_env=("DEMO_PROFILE",),
            tiers={"fast": TierConfig(name="fast", budget_seconds=10.0, soft_warn_seconds=0.05)},
        )
        rc_soft = run_tests(
            tmp_path,
            [t for t in tests if t.module == "tests.test_slow"],
            cfg_soft,
            python_bin=sys.executable,
            enforce_budget=True,
        )
        assert rc_soft == 0
        captured = capsys.readouterr()
        assert "[WARN]" in captured.err

        # Zero-test skip and env cleanup across concurrent workers.
        rc_ok = run_tests(
            tmp_path,
            [t for t in tests if t.module in ("tests.test_skip", "tests.test_env")],
            cfg_soft,
            python_bin=sys.executable,
            workers=2,
        )
        assert rc_ok == 0
        out_ok = capsys.readouterr().out
        assert "[SKIP]" in out_ok
        assert "[PASS]" in out_ok


def test_runner_pytest_and_custom_command(tmp_path: Path) -> None:
    _write(
        tmp_path / "tests" / "test_pt.py",
        "def test_add():\n    assert 1 + 1 == 2\n",
    )
    cfg_pytest = GuardConfig(root=tmp_path, runner="pytest")
    tests = discover_tests(tmp_path, cfg_pytest)
    assert run_tests(tmp_path, tests, cfg_pytest, python_bin=sys.executable) == 0

    cfg_custom = GuardConfig(
        root=tmp_path,
        runner="custom",
        runner_command=("{python}", "-m", "pytest", "-q", "{path}"),
    )
    assert run_tests(tmp_path, tests, cfg_custom, python_bin=sys.executable) == 0
