"""Test discovery, concurrent execution, budget enforcement, and CI matrix export."""
from __future__ import annotations

import ast
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

from .config import GuardConfig

_IGNORED_DIR_PARTS: frozenset[str] = frozenset(
    {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", "build", "dist"}
)
_PYTEST_SUMMARY_RE = re.compile(r"^(?:=+\s*)?(.+?)\s+in\s+[0-9.]+s(?:\s*\([^)]+\))?(?:\s*=+)?\s*$")
_PYTEST_COUNTS_RE = re.compile(r"(\d+)\s+(passed|failed|error|errors|skipped|xfailed|xpassed)")


@dataclass(frozen=True)
class DiscoveredTest:
    """Metadata for a single discovered test module."""

    module: str
    path: Path
    rel_path: str
    tier: str
    watched_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class ModuleRunResult:
    """Captured execution outcome for a single test module."""

    test: DiscoveredTest
    seconds: float
    returncode: int
    output: str
    summary: str
    ran_n: int | None


def inspect_module_markers(path: Path) -> tuple[str | None, tuple[str, ...]]:
    """Read top-level ``TEST_TIER`` and ``WATCHED_PATHS`` literals via AST."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None, ()

    tier: str | None = None
    watched: tuple[str, ...] = ()
    for node in tree.body:
        target_name: str | None = None
        value_node: ast.expr | None = None
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            target_name = node.targets[0].id
            value_node = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            target_name = node.target.id
            value_node = node.value

        if target_name not in ("TEST_TIER", "WATCHED_PATHS") or value_node is None:
            continue

        try:
            val = ast.literal_eval(value_node)
        except Exception:
            continue
        if target_name == "TEST_TIER" and isinstance(val, str):
            cleaned = val.strip().lower()
            if cleaned:
                tier = cleaned
        elif target_name == "WATCHED_PATHS" and isinstance(val, (list, tuple)):
            watched = tuple(str(item) for item in val if isinstance(item, str) and item.strip())
    return tier, watched


def _path_to_dotted_module(root: Path, path: Path) -> str:
    rel = path.relative_to(root).with_suffix("")
    return ".".join(rel.parts)


def discover_tests(root: Path, config: GuardConfig) -> list[DiscoveredTest]:
    """Discover every test module matching ``config.test_patterns`` under ``config.test_roots``."""
    resolved_root = root.resolve()
    tier_lookup: dict[str, tuple[str, tuple[str, ...]]] = {}
    for tier_name, tier_cfg in config.tiers.items():
        for mod_key, watched in tier_cfg.modules.items():
            tier_lookup[mod_key] = (tier_name, watched)

    seen_paths: set[Path] = set()
    discovered: list[DiscoveredTest] = []

    for test_root in config.test_roots:
        base = resolved_root / test_root
        if not base.is_dir():
            continue
        for pattern in config.test_patterns:
            for path in sorted(base.rglob(pattern)):
                if any(part in _IGNORED_DIR_PARTS for part in path.parts):
                    continue
                if not path.is_file():
                    continue
                resolved = path.resolve()
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)

                rel_posix = resolved.relative_to(resolved_root).as_posix()
                module = _path_to_dotted_module(resolved_root, resolved)
                marker_tier, marker_watched = inspect_module_markers(resolved)

                cfg_entry = tier_lookup.get(module) or tier_lookup.get(rel_posix)
                cfg_tier = cfg_entry[0] if cfg_entry is not None else None
                cfg_watched = cfg_entry[1] if cfg_entry is not None else ()

                tier = marker_tier or cfg_tier or config.default_tier
                combined_watched = tuple(dict.fromkeys([*cfg_watched, *marker_watched]))

                discovered.append(
                    DiscoveredTest(
                        module=module,
                        path=resolved,
                        rel_path=rel_posix,
                        tier=tier,
                        watched_paths=combined_watched,
                    )
                )

    discovered.sort(key=lambda item: item.module)
    return discovered


def build_test_env(
    config: GuardConfig,
    extra_unset: Sequence[str] = (),
) -> dict[str, str]:
    """Build a deterministic subprocess environment with configured variables stripped."""
    env = dict(os.environ)
    for key, val in config.env_defaults.items():
        env.setdefault(key, val)
    for var in (*config.unset_env, *extra_unset):
        cleaned = var.strip()
        if cleaned:
            env.pop(cleaned, None)
    return env


def build_command(
    test: DiscoveredTest,
    config: GuardConfig,
    python_bin: str,
    runner_override: str | None = None,
) -> list[str]:
    """Construct the subprocess command for running a single test module."""
    effective_runner = (runner_override or config.runner).strip().lower()
    if runner_override is None and config.runner_command:
        return [
            token.format(python=python_bin, module=test.module, path=test.rel_path)
            for token in config.runner_command
        ]
    if effective_runner == "pytest":
        return [python_bin, "-m", "pytest", "-q", test.rel_path]
    return [python_bin, "-B", "-m", "unittest", test.module]


def _parse_run_summary(output: str, returncode: int, runner: str) -> tuple[str, int | None]:
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.startswith("Ran "):
            try:
                count = int(ln.split()[1])
            except (IndexError, ValueError):
                count = None
            return ln, count

    if runner == "pytest":
        for ln in reversed(lines):
            match = _PYTEST_SUMMARY_RE.match(ln)
            if match:
                inner = match.group(1)
                if "no tests ran" in inner.lower():
                    return inner, 0
                counts = _PYTEST_COUNTS_RE.findall(inner)
                if counts:
                    total = sum(int(num) for num, _ in counts)
                    return inner, total
        if returncode == 5:
            return "no tests ran", 0

    return f"rc={returncode}", None


def _execute_single(
    root: Path,
    test: DiscoveredTest,
    config: GuardConfig,
    python_bin: str,
    env: dict[str, str],
    runner_override: str | None,
) -> ModuleRunResult:
    effective_runner = (runner_override or config.runner).strip().lower()
    cmd = build_command(test, config, python_bin, runner_override=runner_override)
    t0 = time.perf_counter()
    res = subprocess.run(
        cmd,
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    seconds = time.perf_counter() - t0
    combined = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
    summary, ran_n = _parse_run_summary(combined, res.returncode, effective_runner)
    return ModuleRunResult(
        test=test,
        seconds=seconds,
        returncode=res.returncode,
        output=combined,
        summary=summary,
        ran_n=ran_n,
    )


def _failure_log_path() -> Path:
    base = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    return base / "py_tier_guard_last_failure.log"


def run_tests(
    root: Path,
    tests: Sequence[DiscoveredTest],
    config: GuardConfig,
    *,
    python_bin: str | None = None,
    enforce_budget: bool = False,
    budget_override: float | None = None,
    workers: int = 1,
    extra_unset_env: Sequence[str] = (),
    runner_override: str | None = None,
) -> int:
    """Execute ``tests`` in isolated subprocesses, enforcing per-module budgets."""
    if not tests:
        print("[PASS] 0 test modules matched selection.")
        return 0

    py = python_bin or sys.executable
    env = build_test_env(config, extra_unset=extra_unset_env)
    max_workers = max(1, min(workers, len(tests)))

    t_all = time.perf_counter()
    if max_workers == 1:
        results = [
            _execute_single(root, t, config, py, env, runner_override) for t in tests
        ]
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            results = list(
                pool.map(
                    lambda t: _execute_single(root, t, config, py, env, runner_override),
                    tests,
                )
            )
    total_dt = time.perf_counter() - t_all

    failures: list[tuple[str, str]] = []
    budget_violations: list[str] = []
    skipped_modules: list[str] = []

    for run in results:
        tier_cfg = config.tiers.get(run.test.tier)
        budget_s = (
            budget_override
            if budget_override is not None
            else (tier_cfg.budget_seconds if tier_cfg is not None else None)
        )
        soft_warn_s = tier_cfg.soft_warn_seconds if tier_cfg is not None else None

        is_zero_skip = run.ran_n == 0 and run.returncode in (0, 5)
        failed = run.returncode != 0 and not is_zero_skip
        over_budget = budget_s is not None and not failed and not is_zero_skip and run.seconds > budget_s
        over_soft = (
            soft_warn_s is not None
            and not failed
            and not is_zero_skip
            and not over_budget
            and run.seconds > soft_warn_s
        )

        if failed:
            tag = "[FAIL]"
        elif is_zero_skip:
            tag = "[SKIP]"
        elif over_budget and enforce_budget:
            tag = "[BUDGET]"
        else:
            tag = "[PASS]"

        print(f"{tag} {run.test.module:40s} ({run.seconds:6.2f}s) {run.summary}")

        if failed:
            failures.append((run.test.module, run.output.strip()))
        elif is_zero_skip:
            skipped_modules.append(run.test.module)
        elif over_budget:
            msg = (
                f"{run.test.module} [{run.test.tier}] took {run.seconds:.2f}s > budget "
                f"{budget_s:.2f}s; consider moving slow tests to another tier via TEST_TIER."
            )
            if enforce_budget:
                budget_violations.append(msg)
            else:
                print(f"[WARN] {msg}", file=sys.stderr)
        elif over_soft:
            print(
                f"[WARN] {run.test.module} [{run.test.tier}] took {run.seconds:.2f}s > soft "
                f"threshold {soft_warn_s:.2f}s; consider moving slow tests via TEST_TIER.",
                file=sys.stderr,
            )

    if failures or budget_violations:
        log_path = _failure_log_path()
        parts = [f"=== {mod} ===\n{txt}" for mod, txt in failures]
        if budget_violations:
            parts.append("=== BUDGET VIOLATIONS ===\n" + "\n".join(budget_violations))
        report = "\n\n".join(parts)
        log_path.write_text(report + "\n", encoding="utf-8", newline="\n")
        print("\n" + report)
        print(
            f"\n[FAIL] {len(failures)} test failure(s), {len(budget_violations)} budget violation(s) "
            f"in {total_dt:.2f}s. Full log: {log_path}"
        )
        return 1

    print(f"\n[PASS] All {len(tests)} selected test module(s) passed in {total_dt:.2f}s.")
    if skipped_modules:
        print(
            f"[SKIP] {len(skipped_modules)} module(s) ran 0 tests: {', '.join(skipped_modules)}"
        )
    return 0


def format_list_json(
    mode: str,
    all_tests: Sequence[DiscoveredTest],
    selected: Sequence[DiscoveredTest],
) -> dict[str, Any]:
    """Serialize discovered and selected test modules for CI matrix consumption."""
    tiers_map: dict[str, list[str]] = {}
    for item in all_tests:
        tiers_map.setdefault(item.tier, []).append(item.module)

    return {
        "mode": mode,
        "tiers": tiers_map,
        "selected": [item.module for item in selected],
        "selected_paths": [item.rel_path for item in selected],
        "count": len(selected),
        "has_tests": bool(selected),
        "matrix": {
            "include": [
                {
                    "module": item.module,
                    "path": item.rel_path,
                    "tier": item.tier,
                }
                for item in selected
            ]
        },
    }
