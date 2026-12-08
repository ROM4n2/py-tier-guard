"""Zero-dependency AST import-closure auditor and tiered test runner."""
from __future__ import annotations

__version__ = "0.1.0"

from .aliases import STATIC_DIST_ALIASES, AliasResolver, canonicalize_dist, extract_dist_name
from .ast_audit import (
    AuditReport,
    DependencyViolation,
    ImportKind,
    ImportSite,
    LocalModuleResolver,
    ParseFailure,
    SymbolViolation,
    audit_imports,
    extract_imports,
)
from .config import GuardConfig, TierConfig, load_config, resolve_tier_allowed_dists
from .git_changed import build_reverse_dependency_graph, detect_changed_files, select_changed_tests
from .runner import DiscoveredTest, ModuleRunResult, discover_tests, format_list_json, run_tests

__all__ = [
    "__version__",
    "AliasResolver",
    "AuditReport",
    "DependencyViolation",
    "DiscoveredTest",
    "GuardConfig",
    "ImportKind",
    "ImportSite",
    "LocalModuleResolver",
    "ModuleRunResult",
    "ParseFailure",
    "STATIC_DIST_ALIASES",
    "SymbolViolation",
    "TierConfig",
    "audit_imports",
    "build_reverse_dependency_graph",
    "canonicalize_dist",
    "detect_changed_files",
    "discover_tests",
    "extract_dist_name",
    "extract_imports",
    "format_list_json",
    "load_config",
    "resolve_tier_allowed_dists",
    "run_tests",
    "select_changed_tests",
]
