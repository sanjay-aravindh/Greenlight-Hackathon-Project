"""Every third-party package the shop imports must be listed in requirements.txt."""

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Import names that differ from the package name on PyPI.
DISTRIBUTION_NAMES = {"dateutil": "python-dateutil"}


def third_party_imports() -> set[str]:
    found = set()
    for path in (ROOT / "shop").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top not in sys.stdlib_module_names and top != "shop":
                    found.add(top)
    return found


def declared_requirements() -> set[str]:
    declared = set()
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line:
            declared.add(re.split(r"[<>=!~\[; ]", line, maxsplit=1)[0].lower())
    return declared


def test_shop_has_third_party_imports():
    # Guards the check below against passing with nothing to check.
    assert third_party_imports()


def test_every_third_party_import_is_declared():
    declared = declared_requirements()
    needed = {DISTRIBUTION_NAMES.get(name, name).lower() for name in third_party_imports()}
    missing = sorted(needed - declared)
    assert not missing, f"missing from requirements.txt: {missing}"
