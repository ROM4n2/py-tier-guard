from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from py_tier_guard.cli import main


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _setup_sample_repo(root: Path) -> None:
    _write(
        root / "pyproject.toml",
        """
[project]
name = "sample"
version = "0.1.0"

[tool.pytest.ini_options]
pythonpath = ["src"]

[tool.py-tier-guard]
local_roots = ["src", "tests"]
test_roots = ["tests"]
runner = "pytest"
budget_seconds = 10.0

[tool.py-tier-guard.tiers.fast]
allowed_dists = ["pytest", "pyyaml"]
""",
    )
    _write(root / "src" / "pkg" / "__init__.py", "")
    _write(root / "src" / "pkg" / "core.py", "import json\n\ndef ok():\n    return json.loads('true')\n")
    _write(root / "tests" / "test_fast.py", "from pkg.core import ok\n\ndef test_ok():\n    assert ok()\n")
    _write(
        root / "tests" / "test_heavy.py",
        'TEST_TIER = "heavy"\nWATCHED_PATHS = ("src/pkg/core.py",)\n\ndef test_heavy():\n    assert True\n',
    )


def test_cli_check_imports_list_and_run(tmp_path: Path, capsys) -> None:
    _setup_sample_repo(tmp_path)

    rc_check = main(["check-imports", "--root", str(tmp_path), "--strict-lazy", "--json"])
    assert rc_check == 0
    check_payload = json.loads(capsys.readouterr().out)
    assert check_payload["ok"] is True
    assert check_payload["audited_modules"] == ["tests.test_fast"]

    rc_list = main(["list", "--root", str(tmp_path), "--tier", "heavy", "--json"])
    assert rc_list == 0
    list_payload = json.loads(capsys.readouterr().out)
    assert list_payload["selected"] == ["tests.test_heavy"]
    assert list_payload["matrix"]["include"][0]["path"] == "tests/test_heavy.py"

    rc_changed = main(
        ["list", "--root", str(tmp_path), "--changed", "--files", "src/pkg/core.py", "--json"]
    )
    assert rc_changed == 0
    changed_payload = json.loads(capsys.readouterr().out)
    assert changed_payload["selected"] == ["tests.test_fast", "tests.test_heavy"]

    rc_run = main(["run", "--root", str(tmp_path), "--tier", "fast", "--enforce-budget", "--workers", "1"])
    assert rc_run == 0


def test_cli_check_imports_fails_on_leak(tmp_path: Path, capsys) -> None:
    _setup_sample_repo(tmp_path)
    _write(root_bad := tmp_path / "src" / "pkg" / "core.py", "import scipy\n\ndef ok():\n    return True\n")
    assert root_bad.is_file()

    rc = main(["check-imports", "--root", str(tmp_path), "--json"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["hard_violations"][0]["import_name"] == "scipy"

    # Uninstalled package aliased via STATIC_DIST_ALIASES (yaml -> pyyaml) passes statically.
    _write(root_bad, "import yaml\n\ndef ok():\n    return True\n")
    rc_alias = main(["check-imports", "--root", str(tmp_path), "--json"])
    assert rc_alias == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_cli_check_imports_all_respects_per_tier_dists(tmp_path: Path, capsys) -> None:
    _write(
        tmp_path / "pyproject.toml",
        """
[project]
name = "sample-all"
version = "0.1.0"
dependencies = ["scipy>=1.10"]

[tool.py-tier-guard]
local_roots = ["src", "tests"]
test_roots = ["tests"]

[tool.py-tier-guard.tiers.fast]
allowed_dists = ["pytest"]
""",
    )
    _write(tmp_path / "tests" / "test_fast.py", "import pytest\n")
    _write(tmp_path / "tests" / "test_heavy.py", 'TEST_TIER = "heavy"\nimport scipy\n')

    rc = main(["check-imports", "--root", str(tmp_path), "--all", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["tier"] == "all"
    assert set(payload["audited_modules"]) == {"tests.test_fast", "tests.test_heavy"}


def test_python_module_entrypoint() -> None:
    res = subprocess.run(
        [sys.executable, "-m", "py_tier_guard", "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res.returncode == 0
    assert "py-tier-guard" in res.stdout
