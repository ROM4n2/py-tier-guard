"""Command-line interface for py-tier-guard."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Sequence

from . import __version__
from .ast_audit import AuditReport, audit_imports
from .config import GuardConfig, load_config
from .git_changed import detect_changed_files, select_changed_tests
from .runner import DiscoveredTest, discover_tests, format_list_json, run_tests


def _configure_stdio() -> None:
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="py-tier-guard",
        description=(
            "Zero-dependency AST transitive import-closure auditor, symbol-drift checker, "
            "and tiered budget-enforced test runner."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    # check-imports
    p_check = subparsers.add_parser(
        "check-imports",
        help="Audit transitive dependency closure and cross-module symbol integrity.",
    )
    p_check.add_argument("--config", type=Path, default=None, help="Path to TOML or JSON config")
    p_check.add_argument("--root", type=Path, default=Path.cwd(), help="Repository root directory")
    p_check.add_argument("--tier", default=None, help="Target tier to audit (defaults to config.default_tier)")
    p_check.add_argument(
        "--all",
        action="store_true",
        help="Audit all discovered test modules across all tiers",
    )
    p_check.add_argument(
        "--strict-lazy",
        action="store_true",
        help="Treat function-local lazy imports of undeclared distributions as failures",
    )
    p_check.add_argument(
        "--no-symbol-check",
        action="store_true",
        help="Skip cross-module 'from pkg import symbol' existence verification",
    )
    p_check.add_argument("--json", action="store_true", help="Emit JSON audit report")

    # run
    p_run = subparsers.add_parser(
        "run",
        help="Run tiered or change-impacted tests in isolated subprocesses with budget checks.",
    )
    p_run.add_argument("--config", type=Path, default=None, help="Path to TOML or JSON config")
    p_run.add_argument("--root", type=Path, default=Path.cwd(), help="Repository root directory")
    run_sel = p_run.add_mutually_exclusive_group()
    run_sel.add_argument("--tier", default=None, help="Tier to execute (or 'all' for every tier)")
    run_sel.add_argument(
        "--changed",
        action="store_true",
        help="Select tests impacted by git changes via reverse dependency graph and watched paths",
    )
    p_run.add_argument("--base", default=None, help="Base git ref for --changed diff (e.g. origin/main)")
    p_run.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="Explicit changed paths (overrides git detection when using --changed)",
    )
    p_run.add_argument(
        "--enforce-budget",
        action="store_true",
        help="Fail when any module exceeds its tier's runtime budget",
    )
    p_run.add_argument(
        "--budget-seconds",
        type=float,
        default=None,
        help="Override per-module runtime budget in seconds",
    )
    p_run.add_argument(
        "--workers",
        type=int,
        default=min(4, os.cpu_count() or 1),
        help="Number of concurrent module processes (default: min(4, CPU count))",
    )
    p_run.add_argument(
        "--unset-env",
        action="append",
        default=[],
        metavar="VAR",
        help="Environment variable to strip from test subprocesses (repeatable)",
    )
    p_run.add_argument(
        "--runner",
        choices=("unittest", "pytest"),
        default=None,
        help="Override configured test runner backend",
    )
    p_run.add_argument(
        "--python",
        default=None,
        help="Python interpreter executable for test subprocesses (defaults to current interpreter)",
    )

    # list
    p_list = subparsers.add_parser(
        "list",
        help="List discovered or selected test modules (and GitHub Actions matrix JSON).",
    )
    p_list.add_argument("--config", type=Path, default=None, help="Path to TOML or JSON config")
    p_list.add_argument("--root", type=Path, default=Path.cwd(), help="Repository root directory")
    list_sel = p_list.add_mutually_exclusive_group()
    list_sel.add_argument("--tier", default=None, help="Tier to list (or 'all' for every tier)")
    list_sel.add_argument(
        "--changed",
        action="store_true",
        help="List tests impacted by git changes",
    )
    p_list.add_argument("--base", default=None, help="Base git ref for --changed diff")
    p_list.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="Explicit changed paths (overrides git detection when using --changed)",
    )
    p_list.add_argument("--json", action="store_true", help="Emit JSON including CI matrix payload")

    return parser


def _select_for_mode(
    root: Path,
    config: GuardConfig,
    all_tests: Sequence[DiscoveredTest],
    *,
    tier: str | None,
    changed: bool,
    base_ref: str | None,
    files: Sequence[str] | None,
) -> tuple[str, list[DiscoveredTest]]:
    if changed:
        changed_paths = list(files) if files is not None else detect_changed_files(root, base_ref=base_ref)
        return "changed", select_changed_tests(root, config, all_tests, changed_paths)

    target_tier = tier or config.default_tier
    if target_tier == "all" and "all" not in config.tiers:
        return "all", list(all_tests)
    return target_tier, [t for t in all_tests if t.tier == target_tier]


def _print_audit_report(report: AuditReport) -> None:
    if report.lazy_warnings:
        stream = sys.stderr if report.strict_lazy else sys.stdout
        label = "FAIL" if report.strict_lazy else "WARN"
        for warn in report.lazy_warnings:
            print(f"[{label}] Import integrity (lazy): {warn.format()}", file=stream)

    failures: list[str] = [
        *[v.format() for v in report.hard_violations],
        *[s.format() for s in report.symbol_violations],
        *[p.format() for p in report.parse_errors],
    ]
    if report.strict_lazy:
        failures.extend(w.format() for w in report.lazy_warnings)

    if not report.ok:
        print(
            f"[FAIL] Import integrity ({report.tier}): {len(failures)} violation(s).",
            file=sys.stderr,
        )
        for item in failures:
            print(f"       {item}", file=sys.stderr)
        return

    print(
        f"[PASS] Import integrity ({report.tier}): audited {len(report.audited_modules)} module(s) "
        f"against {len(report.allowed_distributions)} declared distribution(s); "
        f"{len(report.lazy_warnings)} lazy warning(s)."
    )


def _cmd_check_imports(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    config = load_config(root, args.config)
    all_tests = discover_tests(root, config)
    entry_modules = [(t.module, t.path) for t in all_tests] if args.all else None
    report = audit_imports(
        config,
        tier=args.tier,
        entry_modules=entry_modules,
        strict_lazy=args.strict_lazy,
        check_symbols=not args.no_symbol_check,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        _print_audit_report(report)
    return 0 if report.ok else 1


def _cmd_run(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    config = load_config(root, args.config)
    all_tests = discover_tests(root, config)
    _, selected = _select_for_mode(
        root,
        config,
        all_tests,
        tier=args.tier,
        changed=args.changed,
        base_ref=args.base,
        files=args.files,
    )
    return run_tests(
        root,
        selected,
        config,
        python_bin=args.python,
        enforce_budget=args.enforce_budget,
        budget_override=args.budget_seconds,
        workers=args.workers,
        extra_unset_env=args.unset_env,
        runner_override=args.runner,
    )


def _cmd_list(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    config = load_config(root, args.config)
    all_tests = discover_tests(root, config)
    mode, selected = _select_for_mode(
        root,
        config,
        all_tests,
        tier=args.tier,
        changed=args.changed,
        base_ref=args.base,
        files=args.files,
    )
    if args.json:
        print(json.dumps(format_list_json(mode, all_tests, selected), indent=2))
    else:
        for test in selected:
            print(f"{test.module} [{test.tier}] ({test.rel_path})")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``py-tier-guard``."""
    _configure_stdio()
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.command == "check-imports":
            return _cmd_check_imports(args)
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "list":
            return _cmd_list(args)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    return 2
