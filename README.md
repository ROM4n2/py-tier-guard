# py-tier-guard

[![CI](https://github.com/ROM4n2/py-tier-guard/actions/workflows/ci.yml/badge.svg)](https://github.com/ROM4n2/py-tier-guard/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/py-tier-guard)](https://pypi.org/project/py-tier-guard/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

A zero-dependency, pure-stdlib AST import-closure auditor, cross-module symbol-drift checker, and tiered budget-enforced test runner for Python (`>=3.11`).

## Why `py-tier-guard`?

Fast PR checks and heavy scientific/integration suites often share one repository:

1. **Silent fast-tier dependency leaks**: a fast test imports a helper that imports `scipy` or `torch` three hops deep. Locally it passes (your dev `.venv` has everything), then fails in lightweight CI.
2. **Cross-module symbol drift**: refactoring splits `src/pkg/core.py` and drops `build_summary`, while `from pkg.core import build_summary` sits untested until late in a pipeline.
3. **Slow-test bloat**: a 45-second numerical test quietly lands in the default test directory and turns 2-second PR feedback into minutes.

`py-tier-guard` catches all three before code executes (via `ast`) and enforces per-tier runtime budgets during isolated test execution.

## Features

- **Zero runtime dependencies**: pure Python 3.11+ standard library (`ast`, `tomllib`, `importlib.metadata`, `concurrent.futures`, `subprocess`, `argparse`, `json`).
- **Three-state AST import classification**:
  - **Hard imports** (module-level / class-level): fail if an undeclared third-party package is reachable through any chain of local imports.
  - **Lazy imports** (function/method body): surfaced as warnings with full leak chains, or promoted to failures via `--strict-lazy`.
  - **Optional imports** (`try ... except ImportError / ModuleNotFoundError / Exception` or `if TYPE_CHECKING:`): safely ignored.

  > **Why `except Exception:` is treated as `OPTIONAL`:** Native and binary extensions (especially on Windows) can fail at import time with `OSError` or `RuntimeError` rather than `ImportError`. Keep guarded `try` blocks as narrow as possible so required dependencies are not accidentally hidden inside a broad `except Exception:` handler.
- **Static + dynamic distribution alias engine**: ships a built-in fallback table (`cv2 -> opencv-python`, `PIL -> pillow`, `fitz -> pymupdf`, `sklearn -> scikit-learn`, `yaml -> pyyaml`, `bs4 -> beautifulsoup4`, etc.) so lightweight CI jobs can audit uninstalled heavy packages, layered with `importlib.metadata.packages_distributions()` and `[tool.py-tier-guard.dist_aliases]` overrides with PEP 503 normalization.
- **Cross-module symbol verification**: checks `from local_pkg import sym` against target AST definitions, `__all__`, re-exports, relative imports, and submodules.
- **Tiered, change-aware, budget-enforced runner**:
  - Zero silent skips: every test file under `test_roots` is discovered; unregistered tests default to `default_tier`.
  - AST-only `TEST_TIER = "heavy"` and `WATCHED_PATHS = (...)` markers (no import side effects).
  - `--changed` combines `git diff` with a reverse AST module dependency graph and `WATCHED_PATHS`.
  - Isolated per-module subprocesses (`unittest`, `pytest`, or custom command template) with concurrent workers, `--enforce-budget`, and configurable `unset_env`.
  - `--json` CI matrix export for split GitHub Actions jobs.

## Installation

Run once without installing using `uvx`:

```bash
uvx py-tier-guard --help
```

Or add to a project / environment:

```bash
uv add --dev py-tier-guard
# or with pip:
pip install py-tier-guard
```

Alternatively, install directly from source:

```bash
pip install git+https://github.com/ROM4n2/py-tier-guard.git
```

## Quick Start

Configure tiers in `pyproject.toml`:

```toml
[tool.py-tier-guard]
local_roots = ["src", "tests"]
test_roots = ["tests"]
default_tier = "fast"
runner = "pytest" # or "unittest"
budget_seconds = 15.0
soft_warn_seconds = 5.0
unset_env = ["MY_LOCAL_OVERRIDE"]
shared_core_prefixes = ["src/my_pkg/config.py"]

[tool.py-tier-guard.tiers.fast]
allowed_dists = ["pytest", "pyyaml"]
# Or derive from pyproject / requirements files:
# pyproject_groups = ["dependencies", "group:fast"]
# requirements_files = ["requirements-fast.txt"]

[tool.py-tier-guard.dist_aliases]
my_c_ext = "my-custom-dist"
```

Mark slow or heavy-stack test modules with top-level AST literals:

```python
TEST_TIER = "heavy"
WATCHED_PATHS = ("src/my_pkg/solver.py", "data/fixtures/")
```

Run the static audit and tiered tests:

```bash
# Audit fast-tier transitive import closure + cross-module symbols
py-tier-guard check-imports

# Treat function-local lazy leaks as errors too
py-tier-guard check-imports --strict-lazy

# Run fast tier with concurrent workers and per-module budget enforcement
py-tier-guard run --tier fast --enforce-budget --workers 4

# Run only tests impacted by current git changes (plus watched paths)
py-tier-guard run --changed --base origin/main

# Export heavy-tier CI matrix JSON
py-tier-guard list --tier heavy --json
```

## CLI Reference

```text
py-tier-guard check-imports [--config PATH] [--root PATH] [--tier NAME] [--all] [--strict-lazy] [--no-symbol-check] [--json]
py-tier-guard run           [--config PATH] [--root PATH] [--tier NAME | --changed [--base REF] [--files PATH ...]] [--enforce-budget] [--budget-seconds FLOAT] [--workers N] [--unset-env VAR ...] [--runner {unittest,pytest}] [--python PATH]
py-tier-guard list          [--config PATH] [--root PATH] [--tier NAME | --changed [--base REF] [--files PATH ...]] [--json]
```

You can also invoke it as a module:

```bash
python -m py_tier_guard --help
```

## Configuration Reference

All settings live under `[tool.py-tier-guard]` in `pyproject.toml`, a standalone `py-tier-guard.toml`, or a `.json` config passed via `--config`:

| Key | Default | Description |
| --- | --- | --- |
| `local_roots` | `["src", "scripts", "tests"]` | Directories treated as first-party code for closure and symbol checks. |
| `test_roots` | `["tests"]` | Directories scanned for test modules. |
| `test_patterns` | `["test_*.py"]` | Glob patterns for test discovery. |
| `include_root_modules` | `true` | Treat `*.py` files at repo root as first-party modules. |
| `default_tier` | `"fast"` | Fallback tier for tests without a `TEST_TIER` marker or config entry. |
| `runner` | `"unittest"` | Subprocess runner backend: `"unittest"`, `"pytest"`, or `"custom"`. |
| `runner_command` | `[]` | Command template tokens (`{python}`, `{module}`, `{path}`) when `runner = "custom"`. |
| `budget_seconds` | `15.0` | Default per-module runtime budget for `default_tier`. |
| `soft_warn_seconds` | `5.0` | Warning threshold below the hard budget. |
| `unset_env` | `[]` | Environment variables stripped from test subprocesses. |
| `env_defaults` | `{}` | Default environment variables injected via `setdefault`. |
| `shared_core_prefixes` | `[]` | File/directory prefixes that trigger all tests under `--changed`. |
| `always_run_default_tier_on_changed` | `false` | Always include `default_tier` tests when using `--changed`. |
| `dist_aliases` | `{}` | Mapping of import name to PyPI distribution name(s). |

Each `[tool.py-tier-guard.tiers.<name>]` table supports:

- `allowed_dists`: explicit list of allowed PyPI distribution names.
- `requirements_files`: paths to `requirements*.txt` files (supports `-r` includes).
- `pyproject_groups`: selectors against `pyproject.toml` (`"dependencies"`, `"optional:<extra>"`, `"group:<name>"`, `"*"`, or bare group/extra names).
- `budget_seconds` / `soft_warn_seconds`: per-tier runtime thresholds.
- `modules`: map of module dotted name (or relative path) to watched path prefixes.

## GitHub Actions Split-CI Example

```yaml
jobs:
  fast-tier:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - run: pip install py-tier-guard pytest
      - run: py-tier-guard check-imports --strict-lazy
      - run: py-tier-guard run --tier fast --enforce-budget

  discover-heavy:
    runs-on: ubuntu-latest
    outputs:
      has_heavy: ${{ steps.list.outputs.has_heavy }}
      matrix: ${{ steps.list.outputs.matrix }}
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - id: list
        run: |
          pip install py-tier-guard
          python - <<'PY'
          import json, os, subprocess
          data = json.loads(subprocess.check_output(["py-tier-guard", "list", "--tier", "heavy", "--json"], text=True))
          with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
              fh.write(f"has_heavy={'true' if data['has_tests'] else 'false'}\n")
              fh.write(f"matrix={json.dumps(data['matrix'])}\n")
          PY

  heavy-tier:
    needs: discover-heavy
    if: needs.discover-heavy.outputs.has_heavy == 'true'
    runs-on: ubuntu-latest
    strategy:
      matrix: ${{ fromJson(needs.discover-heavy.outputs.matrix) }}
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - run: pip install -e ".[heavy]" py-tier-guard
      - run: pytest -q "${{ matrix.path }}"
```

## License

MIT License — Copyright (c) 2026 Haoyu Xi. See [LICENSE](LICENSE).
