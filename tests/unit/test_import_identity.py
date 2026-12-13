"""Flat imports are the one convention for pipeline/ modules.

Wherever both the repository root and pipeline/ are on sys.path (``python -m``
from the checkout puts the current directory there), ``import X`` and
``from pipeline import X`` load two distinct module objects for the same file. Exception classes then differ by
identity — an ``AppBindingError`` raised by the flat copy is not caught by an
``except`` clause holding the package copy — and monkeypatches land on only
one of the twins. ``pipeline/`` carries no ``__init__.py``, so the package form
resolves as an implicit namespace package and succeeds silently; only this
scan makes it a failure. The dispatcher itself puts only pipeline/ on
sys.path, so there the package form cannot resolve and a root-level module
cannot shadow anything (tests/unit/test_cli_dispatch.py runs that case).

The pattern tracks the directory name. When ``scripts/`` became
``pipeline/`` the old pattern kept passing while guarding a directory that no
longer existed — a control that cannot fail proves nothing.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

import cli

ROOT = Path(__file__).resolve().parents[2]

_PACKAGE_FORM = re.compile(r"^\s*(?:from pipeline[.\s]|import pipeline\b)", re.MULTILINE)


def test_no_package_form_imports_of_pipeline_modules() -> None:
    offenders: list[str] = []
    for base in ("pipeline", "tests"):
        for path in sorted((ROOT / base).rglob("*.py")):
            if _PACKAGE_FORM.search(path.read_text(encoding="utf-8")):
                offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_the_scan_would_catch_a_real_package_import(tmp_path: Path) -> None:
    """Reversion control: the pattern must actually match the form it forbids."""

    for forbidden in (
        "from pipeline import status\n",
        "from pipeline.status import main\n",
        "import pipeline.status\n",
        "    import pipeline\n",
    ):
        assert _PACKAGE_FORM.search(forbidden), forbidden
    for allowed in ("import status\n", "from status import main\n", "import pipelines\n"):
        assert not _PACKAGE_FORM.search(allowed), allowed


# Imports the module with only pipeline/ and the standard library importable
# (``-I -S``: no environment, current directory, or site .pth entries), then
# reports whether the repository root joined sys.path; an import failure
# still reports what happened before it.
_PROBE = """
import importlib, os, sys
pipeline, root, name = sys.argv[1:4]
sys.path.insert(0, pipeline)
try:
    importlib.import_module(name)
except ImportError:
    pass
finally:
    key = os.path.normcase(os.path.realpath(root))
    print(any(os.path.normcase(os.path.realpath(entry or ".")) == key for entry in sys.path))
"""

@pytest.mark.parametrize(
    "module", sorted({"cli", *(target[0] for target in cli.COMMANDS.values())})
)
def test_dispatched_modules_never_put_the_repository_root_on_sys_path(
    tmp_path: Path, module: str
) -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", _PROBE, str(ROOT / "pipeline"), str(ROOT), module],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False", result.stderr
