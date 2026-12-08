from __future__ import annotations

import json
from pathlib import Path
import pytest

from py_tier_guard.config import load_config, resolve_tier_allowed_dists


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def test_load_defaults_when_no_config_present(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    assert cfg.default_tier == "fast"
    assert cfg.local_roots == ("src", "scripts", "tests")
    assert cfg.test_roots == ("tests",)
    assert cfg.runner == "unittest"
    assert cfg.tiers["fast"].budget_seconds == 15.0


def test_load_pyproject_toml_and_resolve_groups(tmp_path: Path) -> None:
    _write(
        tmp_path / "requirements-fast.txt",
        "# comment\nPyYAML>=6.0\n-r requirements-sub.txt\n",
    )
    _write(
        tmp_path / "requirements-sub.txt",
        "python_dateutil==2.9.0 ; python_version >= '3.11'\n-e ./localpkg\n",
    )
    _write(
        tmp_path / "pyproject.toml",
        """
[project]
name = "demo"
version = "0.1.0"
dependencies = ["requests>=2.30"]

[project.optional-dependencies]
viz = ["matplotlib>=3.9"]

[dependency-groups]
base = ["numpy>=2.0"]
dev = [{include-group = "base"}, "pytest>=8.0"]

[tool.py-tier-guard]
local_roots = ["src", "tests"]
test_roots = ["tests"]
runner = "pytest"
budget_seconds = 12.0
soft_warn_seconds = 4.0
unset_env = ["DEMO_PROFILE"]
shared_core_prefixes = ["src/demo/config.py"]

[tool.py-tier-guard.dist_aliases]
my_mod = "my-custom-dist"

[tool.py-tier-guard.tiers.fast]
allowed_dists = ["rich"]
requirements_files = ["requirements-fast.txt"]
pyproject_groups = ["dependencies", "optional:viz", "group:dev"]

[tool.py-tier-guard.tiers.heavy]
modules = { "tests.test_heavy" = ["src/demo/solver.py"] }
""",
    )

    cfg = load_config(tmp_path)
    assert cfg.runner == "pytest"
    assert cfg.unset_env == ("DEMO_PROFILE",)
    assert cfg.dist_aliases == {"my_mod": ("my-custom-dist",)}
    assert cfg.tiers["fast"].budget_seconds == 12.0
    assert cfg.tiers["heavy"].budget_seconds is None
    assert cfg.tiers["heavy"].modules == {"tests.test_heavy": ("src/demo/solver.py",)}

    fast_dists = resolve_tier_allowed_dists(cfg, "fast")
    assert fast_dists == {"rich", "pyyaml", "python-dateutil", "requests", "matplotlib", "numpy", "pytest"}

    heavy_dists = resolve_tier_allowed_dists(cfg, "heavy")
    assert heavy_dists == {"requests", "matplotlib", "numpy", "pytest"}


def test_load_standalone_toml_and_legacy_json(tmp_path: Path) -> None:
    standalone = tmp_path / "custom.toml"
    _write(
        standalone,
        """
default_tier = "unit"
budget_seconds = 8.5

[tiers.unit]
allowed_dists = ["pytest"]
""",
    )
    cfg_toml = load_config(tmp_path, standalone)
    assert cfg_toml.default_tier == "unit"
    assert cfg_toml.tiers["unit"].budget_seconds == 8.5

    legacy = tmp_path / "test_tiers.json"
    _write(
        legacy,
        json.dumps(
            {
                "fast_budget_seconds": 10.0,
                "shared_core_prefixes": ["src/config.py"],
                "heavy_modules": {"tests.test_slow": ["src/model.py"]},
                "fast_dependencies": ["numpy", "pyyaml"],
            }
        ),
    )
    cfg_json = load_config(tmp_path, legacy)
    assert cfg_json.tiers["fast"].budget_seconds == 10.0
    assert cfg_json.shared_core_prefixes == ("src/config.py",)
    assert cfg_json.tiers["heavy"].modules == {"tests.test_slow": ("src/model.py",)}
    assert resolve_tier_allowed_dists(cfg_json, "fast") == {"numpy", "pyyaml"}


def test_invalid_config_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path, tmp_path / "missing.toml")

    bad_runner = tmp_path / "bad.toml"
    _write(bad_runner, 'runner = "custom"\n')
    with pytest.raises(ValueError, match="runner_command"):
        load_config(tmp_path, bad_runner)
