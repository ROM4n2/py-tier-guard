from __future__ import annotations

from unittest import mock

from py_tier_guard.aliases import AliasResolver, canonicalize_dist, extract_dist_name


def test_canonicalize_and_extract_dist_name() -> None:
    assert canonicalize_dist("Scikit_Learn") == "scikit-learn"
    assert canonicalize_dist("ruamel.yaml") == "ruamel-yaml"
    assert extract_dist_name("scikit_learn>=1.5 ; python_version >= '3.11'") == "scikit-learn"
    assert extract_dist_name("Pillow[webp]==10.0  # image lib") == "pillow"
    assert extract_dist_name("# comment only") is None
    assert extract_dist_name("-r other.txt") is None


def test_static_fallback_works_without_installed_packages() -> None:
    resolver = AliasResolver(use_installed=False)
    assert resolver.is_allowed("cv2", {"opencv-python"})
    assert resolver.is_allowed("cv2", {"opencv-python-headless"})
    assert resolver.is_allowed("fitz", {"pymupdf"})
    assert resolver.is_allowed("pymupdf", {"pymupdf"})
    assert resolver.is_allowed("yaml", {"pyyaml"})
    assert resolver.is_allowed("PIL", {"pillow"})
    assert resolver.is_allowed("sklearn", {"scikit-learn"})
    assert resolver.is_allowed("bs4", {"beautifulsoup4"})
    assert resolver.is_allowed("dateutil", {"python-dateutil"})
    assert resolver.is_allowed("dotenv", {"python-dotenv"})
    assert not resolver.is_allowed("scipy", {"numpy"})


def test_dynamic_installed_discovery_and_user_override_precedence() -> None:
    fake_installed = {"custom_mod": ["Custom_Pkg"], "yaml": ["pyyaml"]}
    with mock.patch("importlib.metadata.packages_distributions", return_value=fake_installed):
        resolver = AliasResolver(
            user_aliases={"yaml": "vendored-yaml", "fast_ext": ["Fast_Ext_Wheel"]},
            use_installed=True,
        )
        assert resolver.candidate_dists("custom_mod") == ("custom-pkg",)
        assert resolver.is_allowed("custom_mod", {"custom-pkg"})
        assert resolver.candidate_dists("yaml") == ("vendored-yaml",)
        assert resolver.is_allowed("yaml", {"vendored-yaml"})
        assert not resolver.is_allowed("yaml", {"pyyaml"})
        assert resolver.is_allowed("fast_ext", {"fast-ext-wheel"})
