"""Configuration loading and dependency-group resolution for py-tier-guard."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import shlex
import tomllib
from typing import Any

from .aliases import canonicalize_dist, extract_dist_name

DEFAULT_LOCAL_ROOTS: tuple[str, ...] = ("src", "scripts", "tests")
DEFAULT_TEST_ROOTS: tuple[str, ...] = ("tests",)
DEFAULT_TEST_PATTERNS: tuple[str, ...] = ("test_*.py",)
DEFAULT_BUDGET_SECONDS: float = 15.0
DEFAULT_SOFT_WARN_SECONDS: float = 5.0
VALID_RUNNERS: frozenset[str] = frozenset({"unittest", "pytest", "custom"})


@dataclass(frozen=True)
class TierConfig:
    """Configuration for a single test tier (e.g. ``fast`` or ``heavy``)."""

    name: str
    budget_seconds: float | None = None
    soft_warn_seconds: float | None = None
    allowed_dists: tuple[str, ...] = ()
    requirements_files: tuple[str, ...] = ()
    pyproject_groups: tuple[str, ...] = ()
    modules: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardConfig:
    """Resolved ``py-tier-guard`` configuration for a repository."""

    root: Path
    local_roots: tuple[str, ...] = DEFAULT_LOCAL_ROOTS
    test_roots: tuple[str, ...] = DEFAULT_TEST_ROOTS
    test_patterns: tuple[str, ...] = DEFAULT_TEST_PATTERNS
    include_root_modules: bool = True
    default_tier: str = "fast"
    runner: str = "unittest"
    runner_command: tuple[str, ...] = ()
    budget_seconds: float | None = DEFAULT_BUDGET_SECONDS
    soft_warn_seconds: float | None = DEFAULT_SOFT_WARN_SECONDS
    unset_env: tuple[str, ...] = ()
    env_defaults: dict[str, str] = field(default_factory=dict)
    shared_core_prefixes: tuple[str, ...] = ()
    always_run_default_tier_on_changed: bool = False
    dist_aliases: dict[str, tuple[str, ...]] = field(default_factory=dict)
    tiers: dict[str, TierConfig] = field(default_factory=dict)


def _as_str_tuple(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return default
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, (list, tuple)):
        return tuple(str(x) for x in value if str(x).strip())
    raise ValueError(f"Expected a list of strings, got {type(value).__name__}")


def _as_optional_float(value: Any, default: float | None) -> float | None:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError("Budget threshold must be numeric, not bool")
    if isinstance(value, (int, float)):
        return float(value)
    raise ValueError(f"Expected numeric budget threshold, got {type(value).__name__}")


def _parse_modules_map(raw: Any) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, tuple[str, ...]] = {}
    for mod, watched in raw.items():
        mod_name = str(mod).strip()
        if not mod_name:
            continue
        if isinstance(watched, (list, tuple)):
            out[mod_name] = tuple(str(w) for w in watched if str(w).strip())
        elif isinstance(watched, str) and watched.strip():
            out[mod_name] = (watched.strip(),)
        else:
            out[mod_name] = ()
    return out


def _parse_dist_aliases(raw: Any) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw, dict):
        return {}
    aliases: dict[str, tuple[str, ...]] = {}
    for key, val in raw.items():
        if isinstance(val, str):
            aliases[str(key)] = (canonicalize_dist(val),)
        elif isinstance(val, (list, tuple)):
            aliases[str(key)] = tuple(canonicalize_dist(str(v)) for v in val if str(v).strip())
    return aliases


def _parse_runner_command(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        return tuple(shlex.split(raw))
    if isinstance(raw, (list, tuple)):
        return tuple(str(part) for part in raw if str(part))
    raise ValueError(f"Expected runner_command as list or string, got {type(raw).__name__}")


def _normalize_legacy_json(raw: dict[str, Any]) -> dict[str, Any]:
    """Accept legacy ``test_tiers.json`` keys alongside the native schema."""
    data = dict(raw)
    tiers = dict(data.get("tiers") or {}) if isinstance(data.get("tiers"), dict) else {}

    if "fast_budget_seconds" in data and "budget_seconds" not in data:
        data["budget_seconds"] = data["fast_budget_seconds"]

    if "fast_dependencies" in data:
        fast_tbl = dict(tiers.get("fast") or {})
        fast_tbl.setdefault("allowed_dists", data["fast_dependencies"])
        if "fast_budget_seconds" in data and "budget_seconds" not in fast_tbl:
            fast_tbl["budget_seconds"] = data["fast_budget_seconds"]
        tiers["fast"] = fast_tbl

    if "heavy_modules" in data:
        heavy_tbl = dict(tiers.get("heavy") or {})
        heavy_tbl.setdefault("modules", data["heavy_modules"])
        tiers["heavy"] = heavy_tbl

    if tiers:
        data["tiers"] = tiers
    return data


def _build_guard_config(root: Path, raw: dict[str, Any]) -> GuardConfig:
    default_tier = str(raw.get("default_tier", "fast")).strip() or "fast"
    runner = str(raw.get("runner", "unittest")).strip().lower() or "unittest"
    if runner not in VALID_RUNNERS:
        raise ValueError(f"Invalid runner {runner!r}; expected one of {sorted(VALID_RUNNERS)}")

    runner_command = _parse_runner_command(raw.get("runner_command"))
    if runner == "custom" and not runner_command:
        raise ValueError("runner='custom' requires a non-empty runner_command")

    budget_seconds = _as_optional_float(raw.get("budget_seconds"), DEFAULT_BUDGET_SECONDS)
    soft_warn_seconds = _as_optional_float(raw.get("soft_warn_seconds"), DEFAULT_SOFT_WARN_SECONDS)

    raw_env_defaults = raw.get("env_defaults") or {}
    if not isinstance(raw_env_defaults, dict):
        raise ValueError("env_defaults must be a mapping")
    env_defaults = {str(k): str(v) for k, v in raw_env_defaults.items()}

    raw_tiers = raw.get("tiers") or {}
    if not isinstance(raw_tiers, dict):
        raise ValueError("tiers must be a mapping")

    tiers: dict[str, TierConfig] = {}
    for tier_name, tier_raw in raw_tiers.items():
        if not isinstance(tier_raw, dict):
            raise ValueError(f"Tier {tier_name!r} must be a table/object")
        t_budget = _as_optional_float(
            tier_raw.get("budget_seconds"),
            budget_seconds if tier_name == default_tier else None,
        )
        t_soft = _as_optional_float(
            tier_raw.get("soft_warn_seconds"),
            soft_warn_seconds if tier_name == default_tier else None,
        )
        tiers[str(tier_name)] = TierConfig(
            name=str(tier_name),
            budget_seconds=t_budget,
            soft_warn_seconds=t_soft,
            allowed_dists=_as_str_tuple(tier_raw.get("allowed_dists"), ()),
            requirements_files=_as_str_tuple(tier_raw.get("requirements_files"), ()),
            pyproject_groups=_as_str_tuple(tier_raw.get("pyproject_groups"), ()),
            modules=_parse_modules_map(tier_raw.get("modules")),
        )

    if default_tier not in tiers:
        tiers[default_tier] = TierConfig(
            name=default_tier,
            budget_seconds=budget_seconds,
            soft_warn_seconds=soft_warn_seconds,
        )

    return GuardConfig(
        root=root,
        local_roots=_as_str_tuple(raw.get("local_roots"), DEFAULT_LOCAL_ROOTS),
        test_roots=_as_str_tuple(raw.get("test_roots"), DEFAULT_TEST_ROOTS),
        test_patterns=_as_str_tuple(raw.get("test_patterns"), DEFAULT_TEST_PATTERNS),
        include_root_modules=bool(raw.get("include_root_modules", True)),
        default_tier=default_tier,
        runner=runner,
        runner_command=runner_command,
        budget_seconds=budget_seconds,
        soft_warn_seconds=soft_warn_seconds,
        unset_env=_as_str_tuple(raw.get("unset_env"), ()),
        env_defaults=env_defaults,
        shared_core_prefixes=_as_str_tuple(raw.get("shared_core_prefixes"), ()),
        always_run_default_tier_on_changed=bool(raw.get("always_run_default_tier_on_changed", False)),
        dist_aliases=_parse_dist_aliases(raw.get("dist_aliases")),
        tiers=tiers,
    )


def load_config(root: Path, config_path: Path | None = None) -> GuardConfig:
    """Load ``GuardConfig`` from ``pyproject.toml``, standalone TOML, or JSON."""
    resolved_root = root.resolve()
    raw: dict[str, Any] = {}

    if config_path is not None:
        cfg_file = config_path if config_path.is_absolute() else resolved_root / config_path
        if not cfg_file.is_file():
            raise FileNotFoundError(f"Configuration file not found: {cfg_file}")
        suffix = cfg_file.suffix.lower()
        if suffix == ".json":
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError(f"Expected JSON object in {cfg_file}")
            raw = _normalize_legacy_json(loaded)
        elif suffix == ".toml":
            loaded = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
            tool_section = loaded.get("tool", {}).get("py-tier-guard")
            raw = dict(tool_section) if isinstance(tool_section, dict) else dict(loaded)
        else:
            raise ValueError(f"Unsupported config format {suffix!r}; use .toml or .json")
        return _build_guard_config(resolved_root, raw)

    pyproject = resolved_root / "pyproject.toml"
    if pyproject.is_file():
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        tool_section = data.get("tool", {}).get("py-tier-guard")
        if isinstance(tool_section, dict):
            return _build_guard_config(resolved_root, dict(tool_section))

    for candidate_name in ("py-tier-guard.toml", ".py-tier-guard.toml"):
        candidate = resolved_root / candidate_name
        if candidate.is_file():
            data = tomllib.loads(candidate.read_text(encoding="utf-8"))
            return _build_guard_config(resolved_root, dict(data))

    return _build_guard_config(resolved_root, raw)


def _read_requirements_file(path: Path, visited: set[Path]) -> set[str]:
    resolved = path.resolve()
    if resolved in visited or not resolved.is_file():
        return set()
    visited.add(resolved)

    dists: set[str] = set()
    for raw_line in resolved.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith(("-r ", "--requirement ")):
            target = stripped.split(None, 1)[1].strip()
            dists |= _read_requirements_file(resolved.parent / target, visited)
            continue
        if stripped.startswith("-r") and len(stripped) > 2:
            target = stripped[2:].strip()
            dists |= _read_requirements_file(resolved.parent / target, visited)
            continue
        name = extract_dist_name(stripped)
        if name:
            dists.add(name)
    return dists


def _extract_group_items(
    items: list[Any],
    dep_groups: dict[str, Any],
    visited_groups: set[str],
) -> set[str]:
    dists: set[str] = set()
    for item in items:
        if isinstance(item, str):
            name = extract_dist_name(item)
            if name:
                dists.add(name)
        elif isinstance(item, dict) and "include-group" in item:
            target = str(item["include-group"])
            if target not in visited_groups and isinstance(dep_groups.get(target), list):
                visited_groups.add(target)
                dists |= _extract_group_items(dep_groups[target], dep_groups, visited_groups)
    return dists


def _read_pyproject_groups(root: Path, groups: tuple[str, ...]) -> set[str]:
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return set()
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()

    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    opt_deps = project.get("optional-dependencies")
    opt_map: dict[str, Any] = opt_deps if isinstance(opt_deps, dict) else {}
    dep_groups_raw = data.get("dependency-groups")
    dep_groups: dict[str, Any] = dep_groups_raw if isinstance(dep_groups_raw, dict) else {}

    dists: set[str] = set()
    for group_spec in groups:
        spec = group_spec.strip()
        if spec == "*":
            for req in project.get("dependencies") or []:
                name = extract_dist_name(str(req))
                if name:
                    dists.add(name)
            for reqs in opt_map.values():
                if isinstance(reqs, list):
                    for req in reqs:
                        name = extract_dist_name(str(req))
                        if name:
                            dists.add(name)
            for grp_name, grp_items in dep_groups.items():
                if isinstance(grp_items, list):
                    dists |= _extract_group_items(grp_items, dep_groups, {str(grp_name)})
        elif spec in ("dependencies", "project"):
            for req in project.get("dependencies") or []:
                name = extract_dist_name(str(req))
                if name:
                    dists.add(name)
        elif spec.startswith(("optional:", "extra:")):
            key = spec.split(":", 1)[1].strip()
            for req in opt_map.get(key) or []:
                name = extract_dist_name(str(req))
                if name:
                    dists.add(name)
        elif spec.startswith("group:"):
            key = spec.split(":", 1)[1].strip()
            items = dep_groups.get(key)
            if isinstance(items, list):
                dists |= _extract_group_items(items, dep_groups, {key})
        else:
            if spec in opt_map and isinstance(opt_map[spec], list):
                for req in opt_map[spec]:
                    name = extract_dist_name(str(req))
                    if name:
                        dists.add(name)
            if spec in dep_groups and isinstance(dep_groups[spec], list):
                dists |= _extract_group_items(dep_groups[spec], dep_groups, {spec})
    return dists


def resolve_tier_allowed_dists(config: GuardConfig, tier_name: str) -> set[str]:
    """Return all canonical distribution names allowed for ``tier_name``."""
    tier = config.tiers.get(tier_name)
    if tier is None:
        if tier_name != config.default_tier:
            return _read_pyproject_groups(config.root, ("*",))
        return set()

    allowed = {canonicalize_dist(d) for d in tier.allowed_dists if d.strip()}
    visited_reqs: set[Path] = set()
    for req_file in tier.requirements_files:
        req_path = Path(req_file)
        if not req_path.is_absolute():
            req_path = config.root / req_path
        allowed |= _read_requirements_file(req_path, visited_reqs)

    if tier.pyproject_groups:
        allowed |= _read_pyproject_groups(config.root, tier.pyproject_groups)

    has_explicit_sources = bool(
        tier.allowed_dists or tier.requirements_files or tier.pyproject_groups
    )
    if not has_explicit_sources and tier_name != config.default_tier:
        allowed |= _read_pyproject_groups(config.root, ("*",))

    return allowed
