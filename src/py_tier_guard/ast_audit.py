"""Pure-stdlib AST import-integrity auditor.

Performs two static checks without importing or executing target code:

1. **Transitive dependency closure**: follows local module imports (hard,
   lazy, and optional) from every test in a tier to verify that no
   undeclared third-party distribution is reachable.
2. **Cross-module symbol resolution**: verifies that ``from local_pkg import sym``
   targets a real definition, re-export, ``__all__`` entry, or submodule in the
   destination module's AST.
"""
from __future__ import annotations

import ast
from collections import deque
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import sys
from typing import Any

from .aliases import AliasResolver
from .config import GuardConfig, resolve_tier_allowed_dists

STDLIB_MODULES: frozenset[str] = frozenset(sys.stdlib_module_names) | {"__future__"}
_IGNORED_DIRS: frozenset[str] = frozenset(
    {".git", ".hg", ".svn", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", "build", "dist"}
)
_TRY_NODES: tuple[type[ast.AST], ...] = (
    (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
)


class ImportKind(str, Enum):
    """Execution timing / guard classification for an AST import statement."""

    HARD = "hard"
    LAZY = "lazy"
    OPTIONAL = "optional"


@dataclass(frozen=True)
class ImportSite:
    """Single import statement extracted from a Python module's AST."""

    lineno: int
    module: str
    names: tuple[str, ...]
    level: int
    kind: ImportKind
    is_star: bool = False


@dataclass(frozen=True)
class DependencyViolation:
    """An undeclared third-party dependency reached from a test module."""

    entry_module: str
    entry_path: str
    source_path: str
    lineno: int
    import_name: str
    distributions: tuple[str, ...]
    kind: str
    chain: tuple[str, ...]

    def format(self) -> str:
        chain_str = " -> ".join(self.chain)
        dists = ", ".join(self.distributions)
        return (
            f"{self.source_path}:{self.lineno} ({self.kind}) imports '{self.import_name}' "
            f"[dist: {dists}] via {chain_str}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_module": self.entry_module,
            "entry_path": self.entry_path,
            "source_path": self.source_path,
            "lineno": self.lineno,
            "import_name": self.import_name,
            "distributions": list(self.distributions),
            "kind": self.kind,
            "chain": list(self.chain),
        }


@dataclass(frozen=True)
class SymbolViolation:
    """A ``from local_module import symbol`` whose symbol is missing in target AST."""

    source_path: str
    lineno: int
    target_module: str
    symbol: str

    def format(self) -> str:
        return (
            f"{self.source_path}:{self.lineno} imports '{self.symbol}' from '{self.target_module}', "
            "which does not define or re-export it"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "lineno": self.lineno,
            "target_module": self.target_module,
            "symbol": self.symbol,
        }


@dataclass(frozen=True)
class ParseFailure:
    """A Python file that could not be read or parsed."""

    path: str
    error: str

    def format(self) -> str:
        return f"{self.path}: cannot parse ({self.error})"

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "error": self.error}


@dataclass(frozen=True)
class AuditReport:
    """Structured result of ``audit_imports``."""

    tier: str
    strict_lazy: bool
    audited_modules: tuple[str, ...]
    allowed_distributions: tuple[str, ...]
    hard_violations: tuple[DependencyViolation, ...]
    lazy_warnings: tuple[DependencyViolation, ...]
    symbol_violations: tuple[SymbolViolation, ...]
    parse_errors: tuple[ParseFailure, ...]

    @property
    def ok(self) -> bool:
        if self.hard_violations or self.symbol_violations or self.parse_errors:
            return False
        if self.strict_lazy and self.lazy_warnings:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tier": self.tier,
            "strict_lazy": self.strict_lazy,
            "audited_modules": list(self.audited_modules),
            "allowed_distributions": list(self.allowed_distributions),
            "hard_violations": [v.to_dict() for v in self.hard_violations],
            "lazy_warnings": [w.to_dict() for w in self.lazy_warnings],
            "symbol_violations": [s.to_dict() for s in self.symbol_violations],
            "parse_errors": [p.to_dict() for p in self.parse_errors],
        }


def _matches_import_exception(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in {"ImportError", "ModuleNotFoundError", "Exception"}
    if isinstance(expr, ast.Attribute):
        return expr.attr in {"ImportError", "ModuleNotFoundError", "Exception"}
    if isinstance(expr, ast.Tuple):
        return any(_matches_import_exception(elt) for elt in expr.elts)
    return False


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    if isinstance(test, ast.Attribute):
        return test.attr == "TYPE_CHECKING"
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return any(_is_type_checking_guard(val) for val in test.values)
    return False


def extract_imports(tree: ast.Module) -> list[ImportSite]:
    """Classify every import in ``tree`` as ``HARD``, ``LAZY``, or ``OPTIONAL``."""
    sites: list[ImportSite] = []

    def classify(in_function: bool, in_optional: bool) -> ImportKind:
        if in_optional:
            return ImportKind.OPTIONAL
        if in_function:
            return ImportKind.LAZY
        return ImportKind.HARD

    def visit_node(node: ast.AST, in_function: bool, in_optional: bool) -> None:
        if isinstance(node, ast.Import):
            kind = classify(in_function, in_optional)
            for alias in node.names:
                sites.append(
                    ImportSite(
                        lineno=node.lineno,
                        module=alias.name,
                        names=(),
                        level=0,
                        kind=kind,
                        is_star=False,
                    )
                )
            return

        if isinstance(node, ast.ImportFrom):
            kind = classify(in_function, in_optional)
            is_star = any(alias.name == "*" for alias in node.names)
            names = tuple(alias.name for alias in node.names if alias.name != "*")
            sites.append(
                ImportSite(
                    lineno=node.lineno,
                    module=node.module or "",
                    names=names,
                    level=node.level,
                    kind=kind,
                    is_star=is_star,
                )
            )
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Decorators, defaults, and annotations execute at definition time.
            for expr in node.decorator_list:
                visit_node(expr, in_function, in_optional)
            for arg_default in [*node.args.defaults, *node.args.kw_defaults]:
                if arg_default is not None:
                    visit_node(arg_default, in_function, in_optional)
            if node.returns is not None:
                visit_node(node.returns, in_function, in_optional)
            for stmt in node.body:
                visit_node(stmt, True, in_optional)
            return

        if isinstance(node, _TRY_NODES):
            catches_import = any(
                h.type is None or _matches_import_exception(h.type) for h in node.handlers
            )
            body_optional = in_optional or catches_import
            for stmt in node.body:
                visit_node(stmt, in_function, body_optional)
            for handler in node.handlers:
                for stmt in handler.body:
                    visit_node(stmt, in_function, in_optional)
            for stmt in node.orelse:
                visit_node(stmt, in_function, in_optional)
            for stmt in node.finalbody:
                visit_node(stmt, in_function, in_optional)
            return

        if isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            for stmt in node.body:
                visit_node(stmt, in_function, True)
            for stmt in node.orelse:
                visit_node(stmt, in_function, in_optional)
            return

        for child in ast.iter_child_nodes(node):
            visit_node(child, in_function, in_optional)

    for top_stmt in tree.body:
        visit_node(top_stmt, False, False)

    return sites


class LocalModuleResolver:
    """Resolve repo-local dotted modules and relative imports across repository layouts.

    Supports:
      - Prefixed imports (``from src.pkg.mod import x``)
      - Standard ``src/``-layout imports (``from pkg.mod import x`` under ``local_roots``)
      - Top-level single-file modules at the repository root (``import run_all``)
      - Namespace packages without ``__init__.py``
    """

    def __init__(self, root: Path, config: GuardConfig) -> None:
        self.root = root.resolve()
        self.local_roots = tuple(r.strip("/\\") for r in config.local_roots if r.strip("/\\"))
        self.test_roots = tuple(r.strip("/\\") for r in config.test_roots if r.strip("/\\"))
        self.include_root_modules = config.include_root_modules
        self.root_modules: frozenset[str] = (
            frozenset(p.stem for p in self.root.glob("*.py") if p.is_file())
            if self.include_root_modules and self.root.is_dir()
            else frozenset()
        )
        self._local_root_dirs: tuple[Path, ...] = tuple(self.root / lr for lr in self.local_roots)

    def rel_posix(self, path: Path) -> str:
        resolved = path.resolve()
        if resolved.is_relative_to(self.root):
            return resolved.relative_to(self.root).as_posix()
        return str(path)

    def _candidate_bases(self, dotted_module: str) -> list[Path]:
        parts = [p for p in dotted_module.split(".") if p]
        if not parts:
            return []
        bases: list[Path] = []
        if parts[0] in self.local_roots:
            bases.append(self.root.joinpath(*parts))
        for lr_dir in self._local_root_dirs:
            bases.append(lr_dir.joinpath(*parts))
        if len(parts) == 1 and parts[0] in self.root_modules:
            bases.append(self.root / parts[0])
        return bases

    def resolve_module(self, dotted_module: str) -> Path | None:
        """Return the ``.py`` or ``__init__.py`` path for a repo-local dotted module."""
        for base in self._candidate_bases(dotted_module):
            py_file = base.with_suffix(".py")
            if py_file.is_file():
                return py_file.resolve()
            init_file = base / "__init__.py"
            if init_file.is_file():
                return init_file.resolve()
        return None

    def is_local_module(self, dotted_module: str) -> bool:
        """Return True if ``dotted_module`` maps to a local file or namespace directory."""
        if not dotted_module:
            return False
        if self.resolve_module(dotted_module) is not None:
            return True
        parts = [p for p in dotted_module.split(".") if p]
        if not parts:
            return False
        if parts[0] in self.local_roots and self.root.joinpath(*parts).is_dir():
            return True
        for lr_dir in self._local_root_dirs:
            if lr_dir.joinpath(*parts).is_dir():
                return True
        return False

    def resolve_relative_base(self, current_path: Path, level: int, module: str) -> Path | None:
        """Compute the filesystem base path for a relative import from ``current_path``."""
        if level <= 0:
            return None
        base_dir = current_path.resolve().parent
        for _ in range(level - 1):
            base_dir = base_dir.parent
        if not base_dir.is_relative_to(self.root):
            return None
        if not module:
            return base_dir
        return base_dir.joinpath(*module.split("."))

    def resolve_base_to_file(self, base: Path) -> Path | None:
        """Resolve a base path (without ``.py``) to ``base.py`` or ``base/__init__.py``."""
        if not base.is_relative_to(self.root):
            return None
        py_file = base.with_suffix(".py")
        if py_file.is_file():
            return py_file.resolve()
        init_file = base / "__init__.py"
        if init_file.is_file():
            return init_file.resolve()
        return None

    def resolve_relative(self, current_path: Path, level: int, module: str) -> Path | None:
        """Resolve a relative ``from ...module import ...`` target to a file path."""
        base = self.resolve_relative_base(current_path, level, module)
        if base is None:
            return None
        return self.resolve_base_to_file(base)

    def relative_target_name(self, current_path: Path, level: int, module: str) -> str:
        """Return a readable dotted name for a relative import target."""
        base = self.resolve_relative_base(current_path, level, module)
        if base is None:
            return "." * level + module
        rel = base.relative_to(self.root)
        return ".".join(rel.parts) if rel.parts else "." * level

    def ancestor_init_paths(self, target_file: Path) -> list[Path]:
        """Return parent package ``__init__.py`` files executed before ``target_file``."""
        resolved = target_file.resolve()
        inits: list[Path] = []
        cursor = resolved.parent
        while cursor.is_relative_to(self.root) and cursor != self.root:
            init_file = (cursor / "__init__.py").resolve()
            if not init_file.is_file():
                break
            if init_file != resolved:
                inits.append(init_file)
            cursor = cursor.parent
        inits.reverse()
        return inits

    def iter_first_party_files(self) -> list[Path]:
        """Return all deduplicated first-party ``.py`` files in deterministic order."""
        files: set[Path] = set()
        if self.include_root_modules and self.root.is_dir():
            for py in self.root.glob("*.py"):
                if py.is_file():
                    files.add(py.resolve())

        for rel_dir in (*self.local_roots, *self.test_roots):
            base = self.root / rel_dir
            if not base.is_dir():
                continue
            for py in base.rglob("*.py"):
                if any(part in _IGNORED_DIRS for part in py.parts):
                    continue
                if py.is_file():
                    files.add(py.resolve())
        return sorted(files)


@dataclass
class _ModuleSymbols:
    defined: set[str]
    all_exports: set[str] | None
    star_sources: list[tuple[int, str]]
    has_dynamic_getattr: bool


def _extract_literal_strings(expr: ast.expr) -> list[str] | None:
    if not isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return None
    items: list[str] = []
    for elt in expr.elts:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            items.append(elt.value)
        else:
            return None
    return items


def _assign_targets(target: ast.expr) -> set[str]:
    names: set[str] = set()
    if isinstance(target, ast.Name):
        names.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names |= _assign_targets(elt)
    elif isinstance(target, ast.Starred):
        names |= _assign_targets(target.value)
    return names


def _parse_module_symbols(tree: ast.Module) -> _ModuleSymbols:
    defined: set[str] = set()
    all_exports: set[str] | None = None
    star_sources: list[tuple[int, str]] = []
    has_dynamic_getattr = False

    def collect_stmt(stmt: ast.stmt) -> None:
        nonlocal all_exports, has_dynamic_getattr

        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defined.add(stmt.name)
            if stmt.name == "__getattr__":
                has_dynamic_getattr = True
            return

        if isinstance(stmt, ast.ClassDef):
            defined.add(stmt.name)
            return

        if hasattr(ast, "TypeAlias") and isinstance(stmt, ast.TypeAlias):
            if isinstance(stmt.name, ast.Name):
                defined.add(stmt.name.id)
            return

        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                defined.update(_assign_targets(target))
                if isinstance(target, ast.Name) and target.id == "__all__":
                    vals = _extract_literal_strings(stmt.value)
                    if vals is not None:
                        all_exports = set(vals)
            return

        if isinstance(stmt, ast.AugAssign):
            if isinstance(stmt.target, ast.Name):
                defined.add(stmt.target.id)
                if stmt.target.id == "__all__" and isinstance(stmt.op, ast.Add):
                    vals = _extract_literal_strings(stmt.value)
                    if vals is not None:
                        all_exports = (all_exports or set()) | set(vals)
            return

        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            if (
                isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "__all__"
                and call.func.attr == "extend"
                and len(call.args) == 1
            ):
                vals = _extract_literal_strings(call.args[0])
                if vals is not None:
                    all_exports = (all_exports or set()) | set(vals)
            return

        if isinstance(stmt, ast.AnnAssign):
            defined.update(_assign_targets(stmt.target))
            return

        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                defined.add(alias.asname or alias.name.split(".")[0])
            return

        if isinstance(stmt, ast.ImportFrom):
            has_star = False
            for alias in stmt.names:
                if alias.name == "*":
                    has_star = True
                else:
                    defined.add(alias.asname or alias.name)
            if has_star:
                star_sources.append((stmt.level, stmt.module or ""))
            return

        if isinstance(stmt, ast.If):
            for sub in stmt.body:
                collect_stmt(sub)
            for sub in stmt.orelse:
                collect_stmt(sub)
            return

        if isinstance(stmt, _TRY_NODES):
            for sub in stmt.body:
                collect_stmt(sub)
            for handler in stmt.handlers:
                for sub in handler.body:
                    collect_stmt(sub)
            for sub in stmt.orelse:
                collect_stmt(sub)
            for sub in stmt.finalbody:
                collect_stmt(sub)
            return

        if isinstance(stmt, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor)):
            for sub in stmt.body:
                collect_stmt(sub)
            if hasattr(stmt, "orelse"):
                for sub in getattr(stmt, "orelse"):
                    collect_stmt(sub)
            return

        if hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            for case in stmt.cases:
                for sub in case.body:
                    collect_stmt(sub)

    for top_stmt in tree.body:
        collect_stmt(top_stmt)

    return _ModuleSymbols(
        defined=defined,
        all_exports=all_exports,
        star_sources=star_sources,
        has_dynamic_getattr=has_dynamic_getattr,
    )


class ModuleIndex:
    """Cached AST parser and cross-module symbol index."""

    def __init__(self, resolver: LocalModuleResolver) -> None:
        self.resolver = resolver
        self._trees: dict[Path, ast.Module | None] = {}
        self._errors: dict[Path, str] = {}
        self._raw_symbols: dict[Path, _ModuleSymbols | None] = {}
        self._resolved_exports: dict[Path, tuple[set[str], bool] | None] = {}

    def parse(self, path: Path) -> ast.Module | None:
        resolved = path.resolve()
        if resolved not in self._trees:
            try:
                text = resolved.read_text(encoding="utf-8")
                self._trees[resolved] = ast.parse(text, filename=str(resolved))
            except (OSError, SyntaxError, UnicodeDecodeError) as exc:
                self._trees[resolved] = None
                self._errors[resolved] = str(exc)
        return self._trees[resolved]

    def parse_error(self, path: Path) -> str | None:
        resolved = path.resolve()
        self.parse(resolved)
        return self._errors.get(resolved)

    def _raw(self, path: Path) -> _ModuleSymbols | None:
        resolved = path.resolve()
        if resolved not in self._raw_symbols:
            tree = self.parse(resolved)
            self._raw_symbols[resolved] = _parse_module_symbols(tree) if tree is not None else None
        return self._raw_symbols[resolved]

    def exported_names(self, path: Path) -> tuple[set[str], bool] | None:
        """Return ``(names, allow_unknown)`` for ``path``, resolving local star re-exports."""
        resolved = path.resolve()
        if resolved in self._resolved_exports:
            return self._resolved_exports[resolved]

        raw = self._raw(resolved)
        if raw is None:
            self._resolved_exports[resolved] = None
            return None

        names = set(raw.defined)
        if raw.all_exports is not None:
            names |= raw.all_exports
        allow_unknown = raw.has_dynamic_getattr

        for level, mod in raw.star_sources:
            target = (
                self.resolver.resolve_relative(resolved, level, mod)
                if level > 0
                else self.resolver.resolve_module(mod)
            )
            if target is None:
                allow_unknown = True
                continue
            sub_exports = self._star_exports(target, visited={resolved})
            if sub_exports is None:
                allow_unknown = True
            else:
                sub_names, sub_unknown = sub_exports
                names |= sub_names
                if sub_unknown:
                    allow_unknown = True

        result = (names, allow_unknown)
        self._resolved_exports[resolved] = result
        return result

    def _star_exports(self, path: Path, visited: set[Path]) -> tuple[set[str], bool] | None:
        resolved = path.resolve()
        if resolved in visited:
            return set(), False
        visited = visited | {resolved}
        raw = self._raw(resolved)
        if raw is None:
            return None

        if raw.all_exports is not None:
            return set(raw.all_exports), raw.has_dynamic_getattr

        names = {n for n in raw.defined if not n.startswith("_")}
        allow_unknown = raw.has_dynamic_getattr
        for level, mod in raw.star_sources:
            target = (
                self.resolver.resolve_relative(resolved, level, mod)
                if level > 0
                else self.resolver.resolve_module(mod)
            )
            if target is None:
                allow_unknown = True
                continue
            sub_exports = self._star_exports(target, visited=visited)
            if sub_exports is None:
                allow_unknown = True
            else:
                sub_names, sub_unknown = sub_exports
                names |= sub_names
                if sub_unknown:
                    allow_unknown = True
        return names, allow_unknown


def _resolve_site_local_targets(
    current_path: Path,
    site: ImportSite,
    resolver: LocalModuleResolver,
) -> tuple[bool, list[Path]]:
    """Return ``(is_local, target_files)`` for an import statement."""
    targets: list[Path] = []
    seen: set[Path] = set()

    def add_target(path: Path | None) -> None:
        if path is None:
            return
        for anc in resolver.ancestor_init_paths(path):
            if anc not in seen and anc != current_path:
                seen.add(anc)
                targets.append(anc)
        if path not in seen and path != current_path:
            seen.add(path)
            targets.append(path)

    if site.level > 0:
        base = resolver.resolve_relative_base(current_path, site.level, site.module)
        if base is not None:
            add_target(resolver.resolve_base_to_file(base))
            for name in site.names:
                add_target(resolver.resolve_base_to_file(base / name))
        return True, targets

    if not site.module:
        return True, targets

    top = site.module.split(".")[0]
    if top in STDLIB_MODULES:
        return True, targets

    direct = resolver.resolve_module(site.module)
    submodules = [resolver.resolve_module(f"{site.module}.{name}") for name in site.names]
    is_local = (
        direct is not None
        or any(sub is not None for sub in submodules)
        or resolver.is_local_module(site.module)
    )
    if not is_local:
        return False, targets

    add_target(direct)
    for sub in submodules:
        add_target(sub)
    return True, targets


def _audit_entry_closure(
    entry_module: str,
    entry_path: Path,
    resolver: LocalModuleResolver,
    index: ModuleIndex,
    alias_resolver: AliasResolver,
    allowed_dists: set[str],
    parse_errors_map: dict[str, ParseFailure],
) -> tuple[list[DependencyViolation], list[DependencyViolation]]:
    entry_rel = resolver.rel_posix(entry_path)
    hard_violations: list[DependencyViolation] = []
    lazy_warnings: list[DependencyViolation] = []
    seen_hard_keys: set[tuple[str, int, str]] = set()
    seen_lazy_keys: set[tuple[str, int, str]] = set()

    # Phase A: Hard (module-level) transitive dependency closure.
    hard_queue: deque[tuple[Path, tuple[str, ...]]] = deque([(entry_path.resolve(), (entry_rel,))])
    visited_hard: set[Path] = {entry_path.resolve()}

    while hard_queue:
        curr_path, chain = hard_queue.popleft()
        tree = index.parse(curr_path)
        if tree is None:
            rel = resolver.rel_posix(curr_path)
            parse_errors_map.setdefault(rel, ParseFailure(rel, index.parse_error(curr_path) or "unknown error"))
            continue

        curr_rel = resolver.rel_posix(curr_path)
        for site in extract_imports(tree):
            if site.kind != ImportKind.HARD:
                continue
            is_local, targets = _resolve_site_local_targets(curr_path, site, resolver)
            if is_local:
                for target in targets:
                    if target not in visited_hard:
                        visited_hard.add(target)
                        hard_queue.append((target, (*chain, resolver.rel_posix(target))))
                continue

            top = site.module.split(".")[0]
            if alias_resolver.is_allowed(top, allowed_dists):
                continue
            key = (curr_rel, site.lineno, top)
            if key in seen_hard_keys:
                continue
            seen_hard_keys.add(key)
            hard_violations.append(
                DependencyViolation(
                    entry_module=entry_module,
                    entry_path=entry_rel,
                    source_path=curr_rel,
                    lineno=site.lineno,
                    import_name=top,
                    distributions=alias_resolver.candidate_dists(top),
                    kind=ImportKind.HARD.value,
                    chain=(*chain, top),
                )
            )

    # Phase B: Lazy (function-local) transitive closure.
    lazy_queue: deque[tuple[Path, tuple[str, ...], bool]] = deque(
        [(entry_path.resolve(), (entry_rel,), False)]
    )
    visited_lazy: set[tuple[Path, bool]] = {(entry_path.resolve(), False)}

    while lazy_queue:
        curr_path, chain, used_lazy = lazy_queue.popleft()
        tree = index.parse(curr_path)
        if tree is None:
            continue

        curr_rel = resolver.rel_posix(curr_path)
        for site in extract_imports(tree):
            if site.kind == ImportKind.OPTIONAL:
                continue
            step_lazy = used_lazy or (site.kind == ImportKind.LAZY)
            is_local, targets = _resolve_site_local_targets(curr_path, site, resolver)
            if is_local:
                for target in targets:
                    state = (target, step_lazy)
                    if state not in visited_lazy:
                        visited_lazy.add(state)
                        lazy_queue.append((target, (*chain, resolver.rel_posix(target)), step_lazy))
                continue

            if not step_lazy:
                continue
            top = site.module.split(".")[0]
            if alias_resolver.is_allowed(top, allowed_dists):
                continue
            key = (curr_rel, site.lineno, top)
            if key in seen_hard_keys or key in seen_lazy_keys:
                continue
            seen_lazy_keys.add(key)
            lazy_warnings.append(
                DependencyViolation(
                    entry_module=entry_module,
                    entry_path=entry_rel,
                    source_path=curr_rel,
                    lineno=site.lineno,
                    import_name=top,
                    distributions=alias_resolver.candidate_dists(top),
                    kind=ImportKind.LAZY.value,
                    chain=(*chain, top),
                )
            )

    return hard_violations, lazy_warnings


def _check_cross_module_symbols(
    resolver: LocalModuleResolver,
    index: ModuleIndex,
    parse_errors_map: dict[str, ParseFailure],
) -> list[SymbolViolation]:
    violations: list[SymbolViolation] = []
    for path in resolver.iter_first_party_files():
        rel = resolver.rel_posix(path)
        tree = index.parse(path)
        if tree is None:
            parse_errors_map.setdefault(rel, ParseFailure(rel, index.parse_error(path) or "unknown error"))
            continue

        for site in extract_imports(tree):
            if site.kind == ImportKind.OPTIONAL or site.is_star or not site.names:
                continue

            if site.level > 0:
                base = resolver.resolve_relative_base(path, site.level, site.module)
                if base is None:
                    continue
                target_file = resolver.resolve_base_to_file(base)
                if target_file is None:
                    continue
                target_label = resolver.relative_target_name(path, site.level, site.module)
            else:
                if not site.module:
                    continue
                top = site.module.split(".")[0]
                if top in STDLIB_MODULES or not resolver.is_local_module(site.module):
                    continue
                target_file = resolver.resolve_module(site.module)
                if target_file is None:
                    continue  # Namespace package directory: no __init__.py to inspect.
                target_label = site.module

            exports = index.exported_names(target_file)
            if exports is None:
                target_rel = resolver.rel_posix(target_file)
                parse_errors_map.setdefault(
                    target_rel,
                    ParseFailure(target_rel, index.parse_error(target_file) or "unknown error"),
                )
                continue

            exported_names, allow_unknown = exports
            if allow_unknown:
                continue

            for name in site.names:
                if name in exported_names:
                    continue
                if site.level > 0:
                    base = resolver.resolve_relative_base(path, site.level, site.module)
                    if base is not None and (
                        resolver.resolve_base_to_file(base / name) is not None or (base / name).is_dir()
                    ):
                        continue
                elif resolver.is_local_module(f"{site.module}.{name}"):
                    continue
                violations.append(
                    SymbolViolation(
                        source_path=rel,
                        lineno=site.lineno,
                        target_module=target_label,
                        symbol=name,
                    )
                )
    return violations


def audit_imports(
    config: GuardConfig,
    *,
    tier: str | None = None,
    entry_modules: list[tuple[str, Path]] | None = None,
    strict_lazy: bool = False,
    check_symbols: bool = True,
    use_installed_dists: bool = True,
) -> AuditReport:
    """Audit transitive import closure for ``tier`` and cross-module symbol integrity."""
    target_tier = tier or config.default_tier
    resolver = LocalModuleResolver(config.root, config)
    index = ModuleIndex(resolver)
    alias_resolver = AliasResolver(config.dist_aliases, use_installed=use_installed_dists)

    allowed_by_tier: dict[str, set[str]] = {}
    if entry_modules is None:
        from .runner import discover_tests

        discovered = discover_tests(config.root, config)
        if target_tier == "all" and "all" not in config.tiers:
            entry_specs = [(t.module, t.path, t.tier) for t in discovered]
        else:
            entry_specs = [(t.module, t.path, target_tier) for t in discovered if t.tier == target_tier]
    else:
        entry_specs = [(mod_name, mod_path, target_tier) for mod_name, mod_path in entry_modules]

    parse_errors_map: dict[str, ParseFailure] = {}
    hard_violations: list[DependencyViolation] = []
    lazy_warnings: list[DependencyViolation] = []

    for mod_name, mod_path, mod_tier in entry_specs:
        if mod_tier not in allowed_by_tier:
            allowed_by_tier[mod_tier] = resolve_tier_allowed_dists(config, mod_tier)
        hard, lazy = _audit_entry_closure(
            mod_name,
            mod_path,
            resolver,
            index,
            alias_resolver,
            allowed_by_tier[mod_tier],
            parse_errors_map,
        )
        hard_violations.extend(hard)
        lazy_warnings.extend(lazy)

    if allowed_by_tier:
        union_allowed: set[str] = set().union(*allowed_by_tier.values())
    else:
        union_allowed = resolve_tier_allowed_dists(config, target_tier) if target_tier != "all" else set()

    symbol_violations: list[SymbolViolation] = []
    if check_symbols:
        symbol_violations = _check_cross_module_symbols(resolver, index, parse_errors_map)

    return AuditReport(
        tier=target_tier,
        strict_lazy=strict_lazy,
        audited_modules=tuple(mod for mod, _, _ in entry_specs),
        allowed_distributions=tuple(sorted(union_allowed)),
        hard_violations=tuple(hard_violations),
        lazy_warnings=tuple(lazy_warnings),
        symbol_violations=tuple(symbol_violations),
        parse_errors=tuple(parse_errors_map[k] for k in sorted(parse_errors_map)),
    )
