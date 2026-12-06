"""
Guard around the (now retired) dated Pillow exception (#157).

``.github/workflows/ci.yml``'s "Audit Web UI extra for vulnerabilities" step
formerly carried a block of ``--ignore-vuln`` flags suppressing ~40 advisories
fixed in pillow 13.0 but unreachable while gradio pinned pillow<13.0. #157
retires that exception: gradio 6.33.0 widens its pin to pillow<14,>=8 and the
UI extra now requires pillow>=13.0.0, so the resolved install takes the patched
line and the audit runs clean with no ignores.

Two defensive invariants remain enforced here. They are no longer propping up a
live audit suppression, but they are cheap, independently valuable, and keep
the "tool-compass never hands Pillow user-supplied bytes" property honest:

1. No shipped module imports ``PIL``/``Pillow`` directly (``test_no_pil_*``).
2. The Gradio UI exposes no interactive image/file-upload surface and no
   ``favicon_path=`` — both of which gradio itself decodes through Pillow
   (``test_no_upload_surface_*``).

It also covers the companion CI-side date gate
(``scripts/check_pillow_exception_expiry.py``), which stays wired as a
tripwire: with the flags gone it passes, and it would fail loudly if a dated
``--ignore-vuln`` exception were ever re-added past its reviewed date (#159).
The tests below now assert the flags are *absent* from the real workflow.

Every checker below ships with non-vacuous self-tests: planted synthetic
violations proven to actually fail the same code path that passes on this
repository's real source, so the guard cannot silently pass by never firing.
"""

from __future__ import annotations

import ast
import importlib.util
import re
from datetime import date
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_YAML_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"

# The exact module list tool-compass ships, straight from
# pyproject.toml's [tool.hatch.build.targets.wheel] only-include (minus the
# non-Python entries). That list IS the package source tree under this flat
# layout: tests/, scripts/, site/, npm/, docs/, assets/ never ship.
PACKAGE_MODULES = (
    "gateway.py",
    "ui.py",
    "cli.py",
    "indexer.py",
    "embedder.py",
    "chain_indexer.py",
    "analytics.py",
    "config.py",
    "backend_client_mcp.py",
    "backend_client_simple.py",
    "sync_manager.py",
    "tool_manifest.py",
    "bootstrap.py",
    "_version.py",
)

# Components that accept user-supplied binary payloads and route them
# through Pillow when Gradio renders/decodes them. gr.File / gr.UploadButton
# are flagged unconditionally -- both are upload surfaces by construction,
# and no kwarg turns them into something else. The others are flagged
# UNLESS the call site explicitly passes interactive=False, which is what
# makes the shipped logo.png display (ui.py) safe: a literal, repo-shipped
# file, never user input, never accepting uploads.
UNCONDITIONAL_UPLOAD_COMPONENTS = frozenset({"File", "UploadButton"})
CONDITIONAL_UPLOAD_COMPONENTS = frozenset({"Image", "ImageEditor", "Gallery"})
RISKY_COMPONENTS = UNCONDITIONAL_UPLOAD_COMPONENTS | CONDITIONAL_UPLOAD_COMPONENTS


# =============================================================================
# Checker 1: no direct PIL/Pillow import in the package source tree
# =============================================================================


def find_pil_imports(source: str) -> list[str]:
    """Return a description string for each direct PIL/Pillow import in
    ``source``.

    Parses with ``ast`` so only real ``import``/``from ... import``
    statements can match -- a docstring or comment that merely mentions
    "PIL" or "Pillow" is inert text to the parser and can never trigger
    this, and an unrelated module whose name happens to start similarly
    (``pillow_fight``, ``PILLOWCASE``) is matched on the exact dotted
    component, not a substring.
    """
    tree = ast.parse(source)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top == "PIL":
                    hits.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            if top == "PIL":
                hits.append(f"from {node.module} import ...")
    return hits


class TestFindPilImportsSelfTest:
    """Non-vacuity: prove the checker fires on planted violations before
    trusting it to clear the real tree."""

    def test_detects_planted_import_pil(self):
        assert find_pil_imports("import PIL\n") == ["import PIL"]

    def test_detects_planted_import_pil_image(self):
        assert find_pil_imports("import PIL.Image\n") == ["import PIL.Image"]

    def test_detects_planted_from_pil_import(self):
        assert find_pil_imports("from PIL import Image\n") == ["from PIL import ..."]

    def test_detects_planted_from_pil_image_import_open(self):
        assert find_pil_imports("from PIL.Image import open\n") == [
            "from PIL.Image import ..."
        ]

    def test_ignores_comments_and_docstrings(self):
        planted = (
            '"""This module intentionally does not import PIL or Pillow."""\n'
            "# TODO: do not import PIL here either.\n"
            "x = 1\n"
        )
        assert find_pil_imports(planted) == []

    def test_ignores_similarly_named_unrelated_modules(self):
        planted = "import pillow_fight\nfrom PILLOWCASE import stuff\n"
        assert find_pil_imports(planted) == []

    def test_ignores_string_literal_mentioning_pil(self):
        planted = "message = 'import PIL'\n"
        assert find_pil_imports(planted) == []


class TestNoPilImportInPackageSource:
    """The actual invariant: none of the shipped modules import PIL."""

    @pytest.mark.parametrize("module_name", PACKAGE_MODULES)
    def test_module_does_not_import_pil(self, module_name):
        path = REPO_ROOT / module_name
        source = path.read_text(encoding="utf-8")
        hits = find_pil_imports(source)
        assert hits == [], (
            f"{module_name} imports PIL/Pillow directly ({hits}), which "
            f"breaks the defensive invariant that tool-compass never hands "
            f"Pillow user-supplied bytes (formerly backed the #157 exception)."
        )


# =============================================================================
# Checker 2: no interactive image/file-upload Gradio surface, no favicon_path
# =============================================================================


def _call_target_name(call: ast.Call) -> str | None:
    """Return the trailing name of a call target.

    Matches both ``gr.Image(...)`` (attribute access) and a bare
    ``Image(...)`` after ``from gradio import Image``.
    """
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _kw_is_literal_false(call: ast.Call, kw_name: str) -> bool:
    for kw in call.keywords:
        if kw.arg == kw_name:
            return isinstance(kw.value, ast.Constant) and kw.value.value is False
    return False


def find_upload_surface_violations(source: str) -> list[str]:
    """Return a description string for each disallowed Gradio
    upload-surface component or ``favicon_path=`` kwarg found in ``source``.
    """
    tree = ast.parse(source)
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_target_name(node)
        if name in RISKY_COMPONENTS:
            if name in UNCONDITIONAL_UPLOAD_COMPONENTS:
                hits.append(f"gr.{name}(...) is an upload surface")
            elif not _kw_is_literal_false(node, "interactive"):
                hits.append(f"gr.{name}(...) without interactive=False accepts uploads")
        for kw in node.keywords:
            if kw.arg == "favicon_path":
                hits.append("favicon_path=... (decoded by Pillow at launch)")
    return hits


class TestFindUploadSurfaceViolationsSelfTest:
    """Non-vacuity: prove the checker fires on planted violations."""

    def test_detects_planted_gr_image_without_interactive_false(self):
        planted = "import gradio as gr\ngr.Image(value='x')\n"
        assert find_upload_surface_violations(planted)

    def test_detects_planted_bare_image_import(self):
        planted = "from gradio import Image\nImage(value='x')\n"
        assert find_upload_surface_violations(planted)

    def test_detects_planted_gr_image_editor(self):
        planted = "import gradio as gr\ngr.ImageEditor()\n"
        assert find_upload_surface_violations(planted)

    def test_detects_planted_gr_gallery(self):
        planted = "import gradio as gr\ngr.Gallery()\n"
        assert find_upload_surface_violations(planted)

    def test_detects_planted_gr_file_even_with_interactive_false(self):
        # File is flagged unconditionally -- it's an upload surface by
        # construction, so interactive=False does not clear it.
        planted = "import gradio as gr\ngr.File(interactive=False)\n"
        assert find_upload_surface_violations(planted)

    def test_detects_planted_gr_upload_button(self):
        planted = "import gradio as gr\ngr.UploadButton()\n"
        assert find_upload_surface_violations(planted)

    def test_detects_planted_favicon_path(self):
        planted = "import gradio as gr\ngr.Blocks(favicon_path='logo.ico')\n"
        assert find_upload_surface_violations(planted)

    def test_allows_gr_image_with_interactive_false(self):
        # This is exactly the shape ui.py uses for the static shipped logo.
        planted = (
            "import gradio as gr\n"
            "gr.Image(value='logo.png', interactive=False, show_label=False)\n"
        )
        assert find_upload_surface_violations(planted) == []

    def test_ignores_unrelated_calls_named_similarly(self):
        planted = (
            "import gradio as gr\ngr.Markdown('File and Image are just words here')\n"
        )
        assert find_upload_surface_violations(planted) == []


class TestNoUploadSurfaceInUi:
    """The actual invariant: ui.py's Gradio surface has no reachable
    upload path and no favicon_path."""

    def test_ui_module_has_no_upload_surface_violations(self):
        source = (REPO_ROOT / "ui.py").read_text(encoding="utf-8")
        hits = find_upload_surface_violations(source)
        assert hits == [], (
            f"ui.py exposes an upload-style Gradio surface ({hits}), which "
            f"breaks the defensive invariant that tool-compass never hands "
            f"Pillow user-supplied bytes (formerly backed the #157 exception)."
        )


# =============================================================================
# Checker 3: CI enforces the 2026-12-10 expiry of the --ignore-vuln block
# =============================================================================


def _load_expiry_checker():
    """Load scripts/check_pillow_exception_expiry.py by path.

    ``scripts/`` ships shell/mjs tooling, not a Python package, so this
    loads the module directly rather than requiring an ``__init__.py``
    that would change scripts/'s nature for every other file in it.
    """
    script_path = REPO_ROOT / "scripts" / "check_pillow_exception_expiry.py"
    spec = importlib.util.spec_from_file_location(
        "check_pillow_exception_expiry", script_path
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def expiry_checker():
    return _load_expiry_checker()


class TestIgnoreVulnPresentDetection:
    def test_real_ci_yaml_has_no_ignore_vuln_flags(self, expiry_checker):
        # #157 retired: pillow>=13.0.0 carries the fixes, so the Web UI audit
        # runs with no --ignore-vuln suppressions. ignore_vuln_present strips
        # YAML comments, so prose mentioning the flag does not trip it.
        text = CI_YAML_PATH.read_text(encoding="utf-8")
        assert expiry_checker.ignore_vuln_present(text) is False

    def test_true_when_flag_present_in_synthetic_text(self, expiry_checker):
        assert expiry_checker.ignore_vuln_present("--ignore-vuln FOO-1") is True

    def test_false_when_flag_absent_in_synthetic_text(self, expiry_checker):
        assert expiry_checker.ignore_vuln_present("pip-audit -r reqs.txt") is False


class TestCheckExpiryDateGate:
    """Acceptance tests from the issue: 2026-12-09 passes, 2026-12-10 and
    2026-12-11 fail (naming #157 and the date) while --ignore-vuln flags
    are present; 2026-12-10 passes if the flags are gone."""

    WITH_FLAGS = "run: |\n  pip-audit -r x.txt --ignore-vuln PYSEC-2026-1\n"
    WITHOUT_FLAGS = "run: |\n  pip-audit -r x.txt\n"

    def test_day_before_expiry_passes(self, expiry_checker):
        message = expiry_checker.check_expiry(self.WITH_FLAGS, date(2026, 12, 9))
        assert message is None

    def test_expiry_day_itself_fails(self, expiry_checker):
        message = expiry_checker.check_expiry(self.WITH_FLAGS, date(2026, 12, 10))
        assert message is not None
        assert "#157" in message
        assert "2026-12-10" in message

    def test_day_after_expiry_fails(self, expiry_checker):
        message = expiry_checker.check_expiry(self.WITH_FLAGS, date(2026, 12, 11))
        assert message is not None
        assert "#157" in message
        assert "2026-12-10" in message

    def test_expiry_day_passes_once_flags_are_removed(self, expiry_checker):
        message = expiry_checker.check_expiry(self.WITHOUT_FLAGS, date(2026, 12, 10))
        assert message is None

    def test_day_after_expiry_passes_once_flags_are_removed(self, expiry_checker):
        message = expiry_checker.check_expiry(self.WITHOUT_FLAGS, date(2026, 12, 11))
        assert message is None

    def test_well_before_expiry_passes_regardless_of_flags(self, expiry_checker):
        assert expiry_checker.check_expiry(self.WITH_FLAGS, date(2026, 1, 1)) is None
        assert expiry_checker.check_expiry(self.WITHOUT_FLAGS, date(2026, 1, 1)) is None


class TestExpiryCheckerCliAgainstRealWorkflow:
    """The script, run exactly as CI invokes it, against the committed
    workflow and today's real wall clock (2026-12-01 on this rig, well
    before the 2026-12-10 expiry) must exit cleanly."""

    def test_main_passes_on_real_ci_yaml_today(self, expiry_checker):
        rc = expiry_checker.main([str(CI_YAML_PATH)])
        assert rc == 0

    @pytest.mark.parametrize(
        "faked_today,expect_rc",
        [
            ("2026-12-09", 0),
            ("2026-12-10", 1),
            ("2026-12-11", 1),
        ],
    )
    def test_main_with_faked_today_and_ignore_vuln_present(
        self, expiry_checker, tmp_path, faked_today, expect_rc, capsys
    ):
        fake_ci = tmp_path / "ci.yml"
        fake_ci.write_text(
            "run: |\n  pip-audit -r x.txt --ignore-vuln PYSEC-2026-1\n",
            encoding="utf-8",
        )
        rc = expiry_checker.main([str(fake_ci), "--today", faked_today])
        assert rc == expect_rc
        if expect_rc != 0:
            captured = capsys.readouterr()
            assert "#157" in captured.err
            assert "2026-12-10" in captured.err

    def test_main_with_faked_expiry_day_passes_without_ignore_vuln(
        self, expiry_checker, tmp_path
    ):
        fake_ci = tmp_path / "ci.yml"
        fake_ci.write_text("run: |\n  pip-audit -r x.txt\n", encoding="utf-8")
        rc = expiry_checker.main([str(fake_ci), "--today", "2026-12-10"])
        assert rc == 0


# =============================================================================
# Checker 4: the CI step actually invokes the date-gate script
# =============================================================================


class TestCiWorkflowWiresExpiryCheck:
    def test_no_ignore_vuln_flags_remain(self, expiry_checker):
        # #157 retired the dated exception, so the Web UI audit must carry no
        # active --ignore-vuln suppressions. ignore_vuln_present strips YAML
        # comments, so the explanatory prose in the step does not trip this.
        text = CI_YAML_PATH.read_text(encoding="utf-8")
        assert expiry_checker.ignore_vuln_present(text) is False

    def test_ui_audit_step_calls_the_expiry_checker_before_pip_audit(self):
        text = CI_YAML_PATH.read_text(encoding="utf-8")
        checker_call = "python scripts/check_pillow_exception_expiry.py"
        pip_audit_call = 'pip-audit -r "$RUNNER_TEMP/requirements-ui.txt"'
        assert checker_call in text
        assert text.index(checker_call) < text.index(pip_audit_call)

    def test_zero_ignore_vuln_flag_uses(self):
        # #157 retired the exception: there must be zero actual
        # "--ignore-vuln <ID>" flag usages in the workflow. This is a drift
        # tripwire -- if this count ever goes above 0, a dated suppression was
        # re-added and must be reviewed against the expiry gate (#159). Matches
        # only real flag usages, not prose (the step's comment deliberately
        # avoids the literal token so this stays unambiguous).
        text = CI_YAML_PATH.read_text(encoding="utf-8")
        flag_uses = re.findall(r"--ignore-vuln [A-Za-z0-9-]+", text)
        assert len(flag_uses) == 0
