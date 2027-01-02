"""Accessibility and dependency-hygiene regression guards for site/."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
DIST_DIR = SITE_DIR / "dist"


def _relative_luminance(hex_color: str) -> float:
    color = hex_color.lstrip("#")
    assert len(color) == 6, f"Expected 6-digit hex color, got {hex_color!r}"
    channels = [int(color[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    linear = [
        c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast_ratio(fg: str, bg: str) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def _extract_css_vars(css: str, selector_substring: str) -> dict[str, str]:
    pattern = re.compile(
        re.escape(selector_substring) + r"[^{]*\{([^}]*)\}",
        re.MULTILINE,
    )
    match = pattern.search(css)
    assert match is not None, f"CSS block containing {selector_substring!r} not found"
    block = match.group(1)
    return dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})\b", block))


def _parse_semver_tuple(spec: str) -> tuple[int, int, int]:
    cleaned = spec.lstrip("^~>=< ")
    parts = cleaned.split(".")
    return tuple(int(p) for p in parts[:3])  # type: ignore[return-value]


class TestSiteDependencies:
    def test_site_theme_and_security_overrides(self) -> None:
        pkg = json.loads((SITE_DIR / "package.json").read_text(encoding="utf-8"))
        site_theme = pkg["dependencies"]["@mcptoolshop/site-theme"]
        assert _parse_semver_tuple(site_theme) >= (2, 4, 2), site_theme

        overrides = pkg["overrides"]
        assert _parse_semver_tuple(overrides["postcss-selector-parser"]) >= (7, 2, 1)
        assert _parse_semver_tuple(overrides["css-what"]) >= (8, 1, 0)
        assert _parse_semver_tuple(overrides["domutils"]) >= (4, 1, 2)


class TestGlobalCssA11y:
    def test_edge_tokens_meet_sc_1_4_11(self) -> None:
        css = (SITE_DIR / "src" / "styles" / "global.css").read_text(encoding="utf-8")
        tokens = _extract_css_vars(css, "@theme")
        for token in ("--color-edge", "--color-edge-interactive"):
            assert token in tokens, f"Missing {token} in global.css @theme"
            for bg in ("#09090b", "#18181b"):
                ratio = _contrast_ratio(tokens[token], bg)
                assert (
                    ratio >= 3.0
                ), f"{token} ({tokens[token]}) on {bg} is {ratio:.2f}:1 (< 3.0:1)"

    def test_reflow_target_size_and_focus_rules(self) -> None:
        css = (SITE_DIR / "src" / "styles" / "global.css").read_text(encoding="utf-8")
        for needle in (
            "min-height: 24px;",
            "min-width: 24px;",
            "min-width: 0;",
            "max-width: 100%;",
            "flex-wrap: wrap;",
            "div:has(> table)",
            "overflow-x: auto;",
            "overflow-wrap: anywhere;",
            ":focus-visible",
        ):
            assert needle in css, f"Missing {needle!r} in global.css"

    def test_skip_link_focus_rule_is_unlayered_normal_flow(self) -> None:
        css = (SITE_DIR / "src" / "styles" / "global.css").read_text(encoding="utf-8")
        selector = 'body > a[href="#main"]:focus'
        assert selector in css, f"Missing {selector!r} override in global.css"
        # Must sit outside @layer components so it beats Tailwind v4 focus:fixed.
        layer_start = css.index("@layer components")
        rule_pos = css.index(selector)
        assert rule_pos > css.index(
            "\n}\n", layer_start
        ), "Skip-link focus override must be unlayered (after @layer components)"
        block = css[rule_pos:]
        for needle in (
            "position: static;",
            "display: flex;",
            "min-width: 24px;",
            "min-height: 24px;",
            "max-width: calc(100% - 2rem);",
        ):
            assert needle in block, f"Missing {needle!r} in skip-link focus override"


class TestStarlightThemeContrast:
    def test_dark_tokens_scoped_not_bare_root(self) -> None:
        css = (SITE_DIR / "src" / "styles" / "starlight-custom.css").read_text(
            encoding="utf-8"
        )
        assert (
            re.search(r"(?m)^:root\s*\{", css) is None
        ), "Dark tokens must not sit on bare :root"
        assert ":root:not([data-theme='light'])" in css
        assert ":root[data-theme='light']" in css

    @pytest.mark.parametrize(
        "selector",
        [":root:not([data-theme='light'])", ":root[data-theme='light']"],
    )
    def test_theme_text_and_border_contrast(self, selector: str) -> None:
        css = (SITE_DIR / "src" / "styles" / "starlight-custom.css").read_text(
            encoding="utf-8"
        )
        tokens = _extract_css_vars(css, selector)

        for fg_key in (
            "--sl-color-text",
            "--sl-color-white",
            "--sl-color-text-accent",
            "--sl-color-accent",
            "--sl-color-accent-high",
            "--sl-color-gray-2",
            "--sl-color-gray-3",
        ):
            assert fg_key in tokens, f"Missing {fg_key} in {selector}"
            for bg_key in (
                "--sl-color-bg",
                "--sl-color-bg-nav",
                "--sl-color-bg-sidebar",
            ):
                ratio = _contrast_ratio(tokens[fg_key], tokens[bg_key])
                assert ratio >= 4.5, (
                    f"{selector} {fg_key} ({tokens[fg_key]}) on {bg_key} ({tokens[bg_key]}) "
                    f"= {ratio:.2f}:1 (< 4.5:1)"
                )

        invert_ratio = _contrast_ratio(
            tokens["--sl-color-text-invert"], tokens["--sl-color-bg-accent"]
        )
        assert (
            invert_ratio >= 4.5
        ), f"{selector} invert on bg-accent = {invert_ratio:.2f}:1 (< 4.5:1)"

        for border_key in (
            "--sl-color-hairline",
            "--sl-color-hairline-light",
            "--sl-color-gray-5",
        ):
            assert border_key in tokens, f"Missing {border_key} in {selector}"
            for bg_key in ("--sl-color-bg", "--sl-color-bg-nav"):
                ratio = _contrast_ratio(tokens[border_key], tokens[bg_key])
                assert ratio >= 3.0, (
                    f"{selector} {border_key} ({tokens[border_key]}) on {bg_key} ({tokens[bg_key]}) "
                    f"= {ratio:.2f}:1 (< 3.0:1)"
                )
        # Ensure inline code keeps >= 4.5:1 contrast when --sl-color-gray-5 is raised (05c70fca)
        inline_ratio = _contrast_ratio(
            tokens["--sl-color-text"], tokens["--sl-color-bg-inline-code"]
        )
        assert inline_ratio >= 4.5, f"{selector} inline code = {inline_ratio:.2f}:1"
        assert "mobile-starlight-toc summary" in css
        assert ".pagefind-ui__search-input" in css
        assert ".sl-skip-link:focus" in css
        assert "var(--sl-nav-height" in css

        if selector == ":root[data-theme='light']":
            a_code_ratio = _contrast_ratio(
                tokens["--sl-color-accent-high"], tokens["--sl-color-bg-inline-code"]
            )
            assert a_code_ratio >= 4.5, f"light a code = {a_code_ratio:.2f}:1 (< 4.5:1)"
            hover_ratio = _contrast_ratio(tokens["--sl-color-white"], "#d4d4d8")
            assert (
                hover_ratio >= 4.5
            ), f"light a:hover code = {hover_ratio:.2f}:1 (< 4.5:1)"
            assert "site-search button[data-open-modal] > kbd" in css
            assert ".st-table-wrap" in css
            assert "display: table;" in css
            assert "margin-top: 0;" in css


class TestStarlightAndLandingWiring:
    def test_astro_config_wiring(self) -> None:
        cfg = (SITE_DIR / "astro.config.mjs").read_text(encoding="utf-8")
        assert "Search: './src/components/Search.astro'" in cfg
        assert "MarkdownContent: './src/components/MarkdownContent.astro'" in cfg
        assert "expressiveCode:" in cfg
        assert "tabIndex = 0" in cfg
        assert "role = 'region'" in cfg
        assert "aria-label" in cfg

    def test_search_override_hides_shortcut_kbd(self) -> None:
        search = (SITE_DIR / "src" / "components" / "Search.astro").read_text(
            encoding="utf-8"
        )
        assert "@astrojs/starlight/components/Search.astro" in search
        assert "shortcut.remove()" in search
        assert "display: none !important;" in search
        assert "data-st-search-label" in search
        assert "Search documentation" in search

    def test_markdown_content_wraps_tables(self) -> None:
        md = (SITE_DIR / "src" / "components" / "MarkdownContent.astro").read_text(
            encoding="utf-8"
        )
        assert "@mcptoolshop/site-theme/accessible-tables" in md
        assert "wrapAccessibleTablesHtml" in md

    def test_landing_page_resize_observer(self) -> None:
        index = (SITE_DIR / "src" / "pages" / "index.astro").read_text(encoding="utf-8")
        assert "ResizeObserver" in index
        assert "tabindex" in index
        assert "role" in index
        assert "aria-label" in index


@pytest.mark.skipif(
    not DIST_DIR.is_dir(), reason="site/dist not built in Python-only CI"
)
class TestBuiltSiteHtml:
    def test_handbook_tables_and_code_blocks_are_focusable_unique_regions(self) -> None:
        handbook_pages = sorted((DIST_DIR / "handbook").rglob("*.html"))
        assert handbook_pages, "No built handbook HTML pages found"

        for page in handbook_pages:
            html = page.read_text(encoding="utf-8")
            tables = re.findall(r"<table\b", html)
            wrapped = re.findall(
                r'<div class="st-table-wrap" tabindex="0" role="group" aria-label="[^"]+">',
                html,
            )
            assert len(wrapped) == len(
                tables
            ), f"{page}: {len(wrapped)} wrapped tables vs {len(tables)} <table> tags"

            pres = re.findall(r"<pre\b[^>]*>", html)
            for pre in pres:
                assert 'tabindex="0"' in pre, f"{page}: <pre> missing tabindex=0: {pre}"
                assert (
                    'role="region"' in pre
                ), f"{page}: <pre> missing role=region: {pre}"
                assert 'aria-label="' in pre, f"{page}: <pre> missing aria-label: {pre}"

            labels = re.findall(r'role="region"\s+aria-label="([^"]+)"', html)
            duplicates = {k: v for k, v in Counter(labels).items() if v > 1}
            assert not duplicates, f"{page}: duplicate region aria-labels: {duplicates}"

            group_labels = re.findall(r'role="group"\s+aria-label="([^"]+)"', html)
            group_dups = {k: v for k, v in Counter(group_labels).items() if v > 1}
            assert not group_dups, f"{page}: duplicate group aria-labels: {group_dups}"

            search_btn = re.search(
                r"<button[^>]*data-open-modal[\s\S]*?</button>", html
            )
            assert search_btn is not None, f"{page}: missing Search button"
            assert (
                "shortcut.remove()" in html
            ), f"{page}: missing Search button <kbd> removal script"

    def test_built_css_contains_remediations(self) -> None:
        css_bundle = "\n".join(
            p.read_text(encoding="utf-8") for p in (DIST_DIR / "_astro").glob("*.css")
        )
        assert re.search(r"--color-edge:\s*#71717a", css_bundle)
        assert re.search(r"--color-edge-interactive:\s*#71717a", css_bundle)
        assert re.search(r"min-height:\s*24px", css_bundle)
        assert re.search(r"overflow-wrap:\s*anywhere", css_bundle)
        assert ":root:not([data-theme=light])" in css_bundle
        assert ":root[data-theme=light]" in css_bundle
        assert "st-table-wrap" in css_bundle

    def test_built_landing_css_unfixes_focused_skip_link(self) -> None:
        css_bundle = "\n".join(
            [
                (DIST_DIR / "index.html").read_text(encoding="utf-8"),
                *(
                    p.read_text(encoding="utf-8")
                    for p in (DIST_DIR / "_astro").glob("*.css")
                ),
            ]
        )
        assert re.search(
            r'body\s*>\s*a\[href=(?:["\']?#main["\']?|\\#main)\]:focus\s*\{[^}]*position:\s*static',
            css_bundle,
        )
