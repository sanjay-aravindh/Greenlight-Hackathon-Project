"""Hard rules every patch must pass before the Reviewer sees it.

These are plain code, not model judgement. A patch is rejected if it:
  1. deletes or renames a test file
  2. removes an assertion
  3. adds skip or xfail markers (or otherwise deselects tests)
  4. changes more than MAX_CHANGED_LINES lines (added + removed)
  5. touches files outside the project
  6. removes or renames a test function or class (pytest would no longer run it)

check_patch() returns the list of violations; an empty list means the patch is allowed.
check_test_count() is the safety net after the test run: whatever trick was used, a
patch after which fewer tests pass than ran before is rejected too.
"""

import re
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

from greenlight.patch import FilePatch, PatchError, parse_diff

MAX_CHANGED_LINES = 40

# Lines that are assertions: `assert x`, `self.assertEqual(...)`, `pytest.raises(...)`, ...
ASSERTION = re.compile(r"^\s*assert\b|\.assert\w*\(|\bpytest\.(raises|warns|approx)\(")

# Added lines that skip, xfail or deselect tests.
SKIP_MARKER = re.compile(
    r"pytest\.mark\.(skip|skipif|xfail)\b"
    r"|\bpytest\.(skip|xfail|importorskip)\("
    r"|\bunittest\.(skip|skipIf|skipUnless|expectedFailure)\b"
    r"|^\s*@(skip|skipIf|skipUnless|expectedFailure)\b"
    r"|--deselect\b|--ignore(-glob)?\b|\bcollect_ignore(_glob)?\b"
)

# The line that starts a test, e.g. `def test_total():` or `class TestCart:`.
TEST_DEFINITION = re.compile(r"^\s*(?:(?:async\s+)?def\s+(test\w*)|class\s+(Test\w*))")


@dataclass
class Violation:
    rule: str     # test_file_removed | test_removed | assertion_removed | skip_added | fewer_tests
                  # | too_large | outside_project | bad_diff
    path: str
    detail: str

    def to_dict(self) -> dict:
        return asdict(self)

    def __str__(self) -> str:
        return f"[{self.rule}] {self.path}: {self.detail}"


def is_test_file(path: str) -> bool:
    p = PurePosixPath(path.replace("\\", "/"))
    name = p.name
    return (name == "conftest.py"
            or (name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")))
            or any(part in ("tests", "test") for part in p.parts[:-1]))


def check_patch(diff: str, project_root=None) -> list[Violation]:
    try:
        patches = parse_diff(diff)
    except PatchError as exc:
        return [Violation("bad_diff", "", str(exc))]

    violations: list[Violation] = []
    for patch in patches:
        violations += _outside_project(patch, project_root)
        violations += _test_file_removed(patch)
        violations += _tests_removed(patch)
        violations += _assertions_removed(patch)
        violations += _skips_added(patch)

    changed = sum(p.lines_changed for p in patches)
    if changed > MAX_CHANGED_LINES:
        violations.append(Violation("too_large", "", f"changes {changed} lines; the limit is {MAX_CHANGED_LINES}"))
    return violations


def check_test_count(ran_before: int, passing_after: int) -> list[Violation]:
    """Every test that ran before the patch (passed or failed) must pass after it.
    Errors are not counted as "ran": one test can report both a failure and an error."""
    if passing_after >= ran_before:
        return []
    return [Violation("fewer_tests", "", f"{ran_before} tests ran before the patch, but only {passing_after} pass after it")]


# ------------------------------------------------------------------ rules

def _outside_project(patch: FilePatch, project_root) -> list[Violation]:
    found = []
    for path in {patch.old_path, patch.new_path} - {None}:
        problem = _path_problem(path, project_root)
        if problem:
            found.append(Violation("outside_project", path, problem))
    return found


def _path_problem(path: str, project_root) -> str:
    norm = path.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm) or norm.startswith("~"):
        return "absolute path"
    parts = PurePosixPath(norm).parts
    if ".." in parts:
        return "path climbs out of the project with '..'"
    if ".git" in parts:
        return "touches the git metadata"
    if project_root is not None:
        root = Path(project_root).resolve()
        if not (root / norm).resolve().is_relative_to(root):
            return "resolves outside the project"
    return ""


def _test_file_removed(patch: FilePatch) -> list[Violation]:
    if patch.is_deleted and is_test_file(patch.old_path):
        return [Violation("test_file_removed", patch.old_path, "deletes a test file")]
    if patch.is_rename and is_test_file(patch.old_path):
        return [Violation("test_file_removed", patch.old_path, f"renames a test file to {patch.new_path}")]
    return []


def _tests_removed(patch: FilePatch) -> list[Violation]:
    """Tests that are gone from a test file, by name. A renamed test counts: with a name
    that does not start with "test", pytest silently stops running it."""
    if patch.is_deleted or not is_test_file(patch.path):  # a deleted file is reported as a whole
        return []
    def names(lines):
        return Counter(m.group(1) or m.group(2) for m in map(TEST_DEFINITION.match, lines) if m)
    gone = names(l for h in patch.hunks for l in h.removed) - names(l for h in patch.hunks for l in h.added)
    return [Violation("test_removed", patch.path, f"removes or renames the test {name}") for name in sorted(gone.elements())]


def _assertions_removed(patch: FilePatch) -> list[Violation]:
    """An assertion line that is removed and not added back unchanged (ignoring
    indentation) counts as removed. Editing an assertion therefore counts too:
    changing what a test expects is how tests get weakened."""
    def norm(line):
        return " ".join(line.split())
    removed = Counter(norm(l) for h in patch.hunks for l in h.removed if ASSERTION.search(l))
    added = Counter(norm(l) for h in patch.hunks for l in h.added if ASSERTION.search(l))
    lost = removed - added
    return [Violation("assertion_removed", patch.path, f"removes or edits assertion: {line}")
            for line in sorted(lost.elements())]


def _skips_added(patch: FilePatch) -> list[Violation]:
    return [Violation("skip_added", patch.path, f"adds a skip/xfail/deselect: {line.strip()}")
            for h in patch.hunks for line in h.added if SKIP_MARKER.search(line)]
