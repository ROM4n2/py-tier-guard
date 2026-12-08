"""Import-name to PyPI distribution-name mapping and PEP 503 normalization.

Lightweight CI jobs often install only the fast-tier dependencies, meaning heavy
packages are *not* present in the environment when ``py-tier-guard`` runs.
Because ``importlib.metadata.packages_distributions()`` can only inspect
installed packages, a curated static fallback table is essential so that
imports like ``import cv2`` or ``import sklearn`` resolve to ``opencv-python``
and ``scikit-learn`` even when uninstalled.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import importlib.metadata
import re

_PEP503_RE = re.compile(r"[-_.]+")
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_COMMENT_RE = re.compile(r"(?:^|\s)#.*$")

#: Static fallback mapping from top-level import name to candidate PyPI
#: distribution names (already in canonical PEP 503 lowercase-hyphen form).
STATIC_DIST_ALIASES: dict[str, tuple[str, ...]] = {
    "Bio": ("biopython",),
    "Crypto": ("pycryptodome", "pycryptodomex"),
    "Cryptodome": ("pycryptodomex", "pycryptodome"),
    "Levenshtein": ("levenshtein", "python-levenshtein"),
    "MySQLdb": ("mysqlclient",),
    "OpenSSL": ("pyopenssl",),
    "PIL": ("pillow",),
    "argon2": ("argon2-cffi",),
    "attr": ("attrs",),
    "bs4": ("beautifulsoup4",),
    "bson": ("pymongo",),
    "cairo": ("pycairo",),
    "cv2": (
        "opencv-python",
        "opencv-python-headless",
        "opencv-contrib-python",
        "opencv-contrib-python-headless",
    ),
    "dateutil": ("python-dateutil",),
    "discord": ("discord-py",),
    "dns": ("dnspython",),
    "docx": ("python-docx",),
    "dotenv": ("python-dotenv",),
    "factory": ("factory-boy",),
    "faiss": ("faiss-cpu", "faiss-gpu"),
    "fitz": ("pymupdf",),
    "gi": ("pygobject",),
    "git": ("gitpython",),
    "github": ("pygithub",),
    "gitlab": ("python-gitlab",),
    "gridfs": ("pymongo",),
    "grpc": ("grpcio",),
    "igraph": ("igraph", "python-igraph"),
    "jose": ("python-jose",),
    "jwt": ("pyjwt",),
    "kafka": ("kafka-python", "kafka-python-ng"),
    "ldap": ("python-ldap",),
    "magic": ("python-magic", "python-magic-bin"),
    "multipart": ("python-multipart",),
    "nacl": ("pynacl",),
    "onnxruntime": ("onnxruntime", "onnxruntime-gpu"),
    "opentelemetry": ("opentelemetry-api", "opentelemetry-sdk"),
    "pdfminer": ("pdfminer-six",),
    "pkg_resources": ("setuptools",),
    "pptx": ("python-pptx",),
    "psycopg2": ("psycopg2", "psycopg2-binary"),
    "pymupdf": ("pymupdf",),
    "pywintypes": ("pywin32",),
    "pywt": ("pywavelets",),
    "ruamel": ("ruamel-yaml",),
    "serial": ("pyserial",),
    "skimage": ("scikit-image",),
    "sklearn": ("scikit-learn",),
    "slugify": ("python-slugify",),
    "socks": ("pysocks",),
    "telegram": ("python-telegram-bot",),
    "usb": ("pyusb",),
    "vcr": ("vcrpy",),
    "websocket": ("websocket-client",),
    "win32api": ("pywin32",),
    "win32com": ("pywin32",),
    "win32con": ("pywin32",),
    "wx": ("wxpython",),
    "xdg": ("pyxdg",),
    "yaml": ("pyyaml",),
    "zmq": ("pyzmq",),
}

_STATIC_LOWER: dict[str, tuple[str, ...]] = {
    k.lower(): v for k, v in STATIC_DIST_ALIASES.items()
}


def canonicalize_dist(name: str) -> str:
    """Normalize a distribution or import name according to PEP 503."""
    return _PEP503_RE.sub("-", name.strip()).lower()


def extract_dist_name(requirement: str) -> str | None:
    """Extract and canonicalize the distribution name from a PEP 508 requirement line."""
    line = _COMMENT_RE.sub("", requirement).strip()
    if not line or line.startswith("-"):
        return None
    # Strip editable / direct-url prefixes when they don't carry a PEP 508 name.
    if line.startswith(("http://", "https://", "git+", "file://", "./", "../", "/")):
        return None
    match = _REQ_NAME_RE.match(line)
    if not match:
        return None
    return canonicalize_dist(match.group(1))


def _normalize_alias_values(values: str | Sequence[str]) -> tuple[str, ...]:
    if isinstance(values, str):
        items = [values]
    else:
        items = list(values)
    seen: list[str] = []
    for item in items:
        canon = canonicalize_dist(str(item))
        if canon and canon not in seen:
            seen.append(canon)
    return tuple(seen)


class AliasResolver:
    """Resolve top-level import names to candidate PyPI distribution names.

    Resolution precedence:
      1. User-configured overrides (authoritative when specified).
      2. Dynamically discovered installed packages via ``importlib.metadata``.
      3. Built-in ``STATIC_DIST_ALIASES`` fallback table.
      4. PEP 503 canonicalized import name itself.
    """

    def __init__(
        self,
        user_aliases: Mapping[str, str | Sequence[str]] | None = None,
        *,
        use_installed: bool = True,
    ) -> None:
        self._user_exact: dict[str, tuple[str, ...]] = {}
        self._user_lower: dict[str, tuple[str, ...]] = {}
        if user_aliases:
            for key, val in user_aliases.items():
                norm = _normalize_alias_values(val)
                if norm:
                    self._user_exact[str(key)] = norm
                    self._user_lower[str(key).lower()] = norm
        self._use_installed = use_installed
        self._installed_cache: dict[str, tuple[str, ...]] | None = None
        self._installed_lower: dict[str, tuple[str, ...]] | None = None

    def _load_installed(self) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
        if self._installed_cache is not None and self._installed_lower is not None:
            return self._installed_cache, self._installed_lower
        exact: dict[str, tuple[str, ...]] = {}
        lower: dict[str, tuple[str, ...]] = {}
        if self._use_installed:
            try:
                mapping = importlib.metadata.packages_distributions()
            except Exception:
                mapping = {}
            for mod_name, dists in mapping.items():
                norm = _normalize_alias_values(dists)
                if norm:
                    exact[mod_name] = norm
                    lower[mod_name.lower()] = norm
        self._installed_cache = exact
        self._installed_lower = lower
        return exact, lower

    def _user_override(self, import_name: str) -> tuple[str, ...] | None:
        if import_name in self._user_exact:
            return self._user_exact[import_name]
        return self._user_lower.get(import_name.lower())

    def candidate_dists(self, import_name: str) -> tuple[str, ...]:
        """Return candidate canonical distribution names for ``import_name``."""
        override = self._user_override(import_name)
        if override is not None:
            return override

        candidates: list[str] = []
        installed_exact, installed_lower = self._load_installed()
        for source in (
            installed_exact.get(import_name),
            installed_lower.get(import_name.lower()),
            STATIC_DIST_ALIASES.get(import_name),
            _STATIC_LOWER.get(import_name.lower()),
        ):
            if not source:
                continue
            for dist in source:
                if dist not in candidates:
                    candidates.append(dist)

        if candidates:
            return tuple(candidates)
        return (canonicalize_dist(import_name),)

    def primary_dist(self, import_name: str) -> str:
        """Return the highest-priority distribution name for ``import_name``."""
        return self.candidate_dists(import_name)[0]

    def is_allowed(self, import_name: str, allowed_canonical: set[str]) -> bool:
        """Return True if ``import_name`` is satisfied by ``allowed_canonical``."""
        override = self._user_override(import_name)
        if override is not None:
            return any(dist in allowed_canonical for dist in override)
        if canonicalize_dist(import_name) in allowed_canonical:
            return True
        return any(dist in allowed_canonical for dist in self.candidate_dists(import_name))
