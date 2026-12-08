"""Git-diff change detection and reverse-dependency test impact selection."""
from __future__ import annotations

import ast
from collections import deque
from collections.abc import Sequence
from pathlib import Path
import subprocess

from .ast_audit import (
    ImportKind,
    LocalModuleResolver,
    _resolve_site_local_targets,
    extract_imports,
)
from .config import GuardConfig
from .runner import DiscoveredTest


def _normalize_rel(path_str: str) -> str:
    return path_str.replace("\\", "/").lstrip("./")


def path_matches_prefix(changed_path: str, pattern: str) -> bool:
    """Return True if ``changed_path`` matches exact file or directory prefix ``pattern``."""
    p = _normalize_rel(changed_path)
    pat = _normalize_rel(pattern)
    if not p or not pat:
        return False
    if pat.endswith("/"):
        return p.startswith(pat)
    return p == pat or p.startswith(pat + "/")


def _run_git_lines(root: Path, git_args: list[str]) -> tuple[int, list[str]]:
    res = subprocess.run(
        ["git", "-c", "core.quotePath=false", "-C", str(root), *git_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        return res.returncode, []
    lines = [_normalize_rel(ln.strip()) for ln in res.stdout.splitlines() if ln.strip()]
    return 0, lines


def detect_changed_files(root: Path, base_ref: str | None = None) -> list[str]:
    """Return sorted POSIX paths changed in the working tree or since ``base_ref``."""
    resolved_root = root.resolve()
    paths: set[str] = set()

    if base_ref:
        rc, lines = _run_git_lines(resolved_root, ["diff", "--name-only", f"{base_ref}...HEAD"])
        if rc != 0:
            _, lines = _run_git_lines(resolved_root, ["diff", "--name-only", base_ref])
        paths.update(lines)

    for cmd in (
        ["diff", "--name-only", "HEAD"],
        ["diff", "--cached", "--name-only"],
        ["ls-files", "--others", "--exclude-standard"],
    ):
        rc, lines = _run_git_lines(resolved_root, cmd)
        if rc == 0:
            paths.update(lines)

    return sorted(p for p in paths if p)


def build_reverse_dependency_graph(resolver: LocalModuleResolver) -> dict[Path, set[Path]]:
    """Build ``target_file -> {importer_files}`` across all first-party Python files."""
    reverse: dict[Path, set[Path]] = {}
    for importer in resolver.iter_first_party_files():
        try:
            tree = ast.parse(importer.read_text(encoding="utf-8"), filename=str(importer))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        for site in extract_imports(tree):
            if site.kind == ImportKind.OPTIONAL:
                continue
            is_local, targets = _resolve_site_local_targets(importer, site, resolver)
            if not is_local:
                continue
            for target in targets:
                reverse.setdefault(target, set()).add(importer)
    return reverse


def select_changed_tests(
    root: Path,
    config: GuardConfig,
    tests: Sequence[DiscoveredTest],
    changed_paths: Sequence[str],
) -> list[DiscoveredTest]:
    """Select tests impacted by ``changed_paths`` via reverse imports and watched paths."""
    resolved_root = root.resolve()
    normalized = [_normalize_rel(p) for p in changed_paths if p.strip()]
    if not normalized:
        if config.always_run_default_tier_on_changed:
            return [t for t in tests if t.tier == config.default_tier]
        return []

    if config.shared_core_prefixes and any(
        path_matches_prefix(p, prefix)
        for p in normalized
        for prefix in config.shared_core_prefixes
    ):
        return list(tests)

    resolver = LocalModuleResolver(resolved_root, config)
    reverse_graph = build_reverse_dependency_graph(resolver)

    affected_files: set[Path] = set()
    queue: deque[Path] = deque()
    for rel in normalized:
        candidate = (resolved_root / rel).resolve()
        if candidate.suffix == ".py" and candidate.is_file() and candidate not in affected_files:
            affected_files.add(candidate)
            queue.append(candidate)

    while queue:
        curr = queue.popleft()
        for dependent in reverse_graph.get(curr, ()):
            if dependent not in affected_files:
                affected_files.add(dependent)
                queue.append(dependent)

    changed_set = set(normalized)
    selected: list[DiscoveredTest] = []
    for test in tests:
        if (
            test.path in affected_files
            or test.rel_path in changed_set
            or any(path_matches_prefix(p, pat) for p in normalized for pat in test.watched_paths)
            or (config.always_run_default_tier_on_changed and test.tier == config.default_tier)
        ):
            selected.append(test)
    return selected
