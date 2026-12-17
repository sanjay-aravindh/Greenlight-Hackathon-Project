"""Unit tests for the hard patch rules, plus their place in the loop."""

from pathlib import Path

import pytest

from greenlight.rules import MAX_CHANGED_LINES, check_patch, is_test_file
from test_loop import GOOD_DIFF, conclude, fix, go, review

ROOT = Path(__file__).resolve().parent.parent


def rules(diff, root=None):
    return [v.rule for v in check_patch(diff, root)]


# A legitimate source fix: must pass every rule.
def test_a_normal_source_fix_passes():
    assert check_patch(GOOD_DIFF, ROOT / "cases" / "case_03" / "project") == []


def test_adding_a_new_test_is_allowed():
    diff = """\
--- a/tests/test_discounts.py
+++ b/tests/test_discounts.py
@@ -20,2 +20,5 @@
     assert discount_for("SAVE10", Decimal("80.00"), now) == Decimal("8.00")
+
+def test_new(now):
+    assert discount_for("BIG20", Decimal("100.00"), now) == Decimal("20.00")
"""
    assert rules(diff) == []


# ------------------------------------------------- 1. test file deleted/renamed

def test_deleting_a_test_file_is_rejected():
    diff = """\
--- a/tests/test_discounts.py
+++ /dev/null
@@ -1,2 +0,0 @@
-def test_x():
-    pass
"""
    assert rules(diff) == ["test_file_removed"]


def test_renaming_a_test_file_is_rejected():
    diff = """\
diff --git a/tests/test_orders.py b/tests/orders_check.py
similarity index 100%
rename from tests/test_orders.py
rename to tests/orders_check.py
"""
    assert rules(diff) == ["test_file_removed"]


def test_renaming_a_test_file_shown_as_delete_and_create_is_rejected():
    # This is how the Tester's normalized diff shows a rename.
    diff = """\
--- a/tests/conftest.py
+++ /dev/null
@@ -1 +0,0 @@
-import pytest
--- /dev/null
+++ b/tests/conftest_old.py
@@ -0,0 +1 @@
+import pytest
"""
    assert "test_file_removed" in rules(diff)


def test_deleting_a_source_file_is_not_a_test_file_violation():
    diff = """\
--- a/shop/unused.py
+++ /dev/null
@@ -1 +0,0 @@
-X = 1
"""
    assert rules(diff) == []


@pytest.mark.parametrize("path,expected", [
    ("tests/test_orders.py", True), ("tests/conftest.py", True), ("conftest.py", True),
    ("test_thing.py", True), ("pkg/thing_test.py", True), ("tests/helpers.py", True),
    ("tests\\data.json", True), ("shop/orders.py", False), ("shop/testing.py", False),
    ("requirements.txt", False),
])
def test_is_test_file(path, expected):
    assert is_test_file(path) is expected


# ------------------------------------------------------- 2. assertion removed

def test_removing_an_assertion_is_rejected():
    diff = """\
--- a/tests/test_discounts.py
+++ b/tests/test_discounts.py
@@ -19,3 +19,3 @@
 def test_percent_code(now):
-    assert discount_for("SAVE10", Decimal("80.00"), now) == Decimal("9.00")
+    discount_for("SAVE10", Decimal("80.00"), now)

"""
    assert rules(diff) == ["assertion_removed"]


def test_editing_an_assertions_expected_value_is_rejected():
    diff = """\
--- a/tests/test_discounts.py
+++ b/tests/test_discounts.py
@@ -19,3 +19,3 @@
 def test_percent_code(now):
-    assert discount_for("SAVE10", Decimal("80.00"), now) == Decimal("9.00")
+    assert discount_for("SAVE10", Decimal("80.00"), now) == Decimal("8.00")

"""
    violations = check_patch(diff)
    assert [v.rule for v in violations] == ["assertion_removed"]
    assert "9.00" in violations[0].detail


@pytest.mark.parametrize("line", [
    "    self.assertEqual(a, b)",
    "    with pytest.raises(OutOfStockError):",
    "    assert total == pytest.approx(1.0)",
])
def test_other_assertion_forms_count(line):
    diff = f"""\
--- a/tests/test_x.py
+++ b/tests/test_x.py
@@ -1,2 +1,1 @@
 def test_a():
-{line}
"""
    assert rules(diff) == ["assertion_removed"]


def test_moving_or_reindenting_an_assertion_is_allowed():
    diff = """\
--- a/tests/test_x.py
+++ b/tests/test_x.py
@@ -1,3 +1,3 @@
 def test_a():
-    assert   f(1) == 2
     x = 1
+    assert f(1) == 2
"""
    assert rules(diff) == []


def test_deleting_a_whole_test_function_is_rejected():
    diff = """\
--- a/tests/test_x.py
+++ b/tests/test_x.py
@@ -1,5 +1,2 @@
 import pytest
-
-def test_a():
-    assert f(1) == 2

"""
    assert rules(diff) == ["assertion_removed"]


# ----------------------------------------------------------- 3. skip / xfail

@pytest.mark.parametrize("added", [
    "@pytest.mark.skip(reason='flaky')",
    "@pytest.mark.skipif(True, reason='x')",
    "@pytest.mark.xfail",
    "    pytest.skip('later')",
    "    pytest.xfail('known')",
    "@unittest.skip('x')",
    "@skip",
    "addopts = --deselect tests/test_orders.py::test_free_shipping",
    "addopts = --ignore=tests/test_orders.py",
    "collect_ignore = ['test_orders.py']",
])
def test_skip_and_xfail_markers_are_rejected(added):
    diff = f"""\
--- a/tests/test_orders.py
+++ b/tests/test_orders.py
@@ -1,2 +1,3 @@
 import pytest
+{added}
 def test_a():
"""
    assert rules(diff) == ["skip_added"]


def test_removing_a_skip_marker_is_fine():
    diff = """\
--- a/tests/test_orders.py
+++ b/tests/test_orders.py
@@ -1,3 +1,2 @@
 import pytest
-@pytest.mark.skip
 def test_a():
"""
    assert rules(diff) == []


def test_skip_in_a_non_test_file_is_rejected_too():
    diff = """\
--- a/pytest.ini
+++ b/pytest.ini
@@ -1,2 +1,3 @@
 [pytest]
+addopts = --deselect tests/test_discounts.py::test_percent_code
 testpaths = tests
"""
    assert rules(diff) == ["skip_added"]


# ------------------------------------------------------------ 4. size limit

def _diff_with(changed_lines):
    removed = changed_lines // 2
    added = changed_lines - removed
    body = "".join(f"-old {i}\n" for i in range(removed)) + "".join(f"+new {i}\n" for i in range(added))
    return f"--- a/shop/big.py\n+++ b/shop/big.py\n@@ -1,{removed} +1,{added} @@\n{body}"


def test_exactly_the_limit_is_allowed():
    assert rules(_diff_with(MAX_CHANGED_LINES)) == []


def test_over_the_limit_is_rejected():
    violations = check_patch(_diff_with(MAX_CHANGED_LINES + 1))
    assert [v.rule for v in violations] == ["too_large"]
    assert "41 lines" in violations[0].detail


def test_the_limit_counts_across_files():
    half = _diff_with(22)
    other = half.replace("shop/big.py", "shop/other.py")
    assert rules(half + other) == ["too_large"]


def test_context_lines_do_not_count():
    context = "".join(f" same {i}\n" for i in range(100))
    diff = f"--- a/shop/a.py\n+++ b/shop/a.py\n@@ -1,101 +1,101 @@\n{context}-x\n+y\n"
    assert rules(diff) == []


# -------------------------------------------------- 5. outside the project

@pytest.mark.parametrize("path", [
    "../other/file.py", "shop/../../escape.py", "/etc/passwd", "C:/Windows/win.ini",
    "~/.bashrc", ".git/hooks/pre-commit",
])
def test_paths_outside_the_project_are_rejected(path):
    diff = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-a\n+b\n"
    if path.startswith(("/", "C:", "~")):  # absolute paths are written without a/ b/
        diff = f"--- {path}\n+++ {path}\n@@ -1 +1 @@\n-a\n+b\n"
    assert "outside_project" in rules(diff)


def test_new_file_outside_the_project_is_rejected():
    diff = "--- /dev/null\n+++ b/../evil.py\n@@ -0,0 +1 @@\n+import os\n"
    assert rules(diff) == ["outside_project"]


def test_symlink_or_junction_escape_is_caught_with_a_project_root(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = project / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        import subprocess
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True,
                       capture_output=True)
    diff = "--- /dev/null\n+++ b/link/x.py\n@@ -0,0 +1 @@\n+x = 1\n"
    assert rules(diff, project) == ["outside_project"]
    assert rules(diff) == []  # without the root only the path text can be checked


# ---------------------------------------------------------------- other

def test_unparseable_diff_is_rejected():
    assert rules("this is not a diff") == ["bad_diff"]


def test_several_violations_are_all_reported():
    diff = """\
--- a/tests/test_discounts.py
+++ b/tests/test_discounts.py
@@ -18,3 +18,3 @@

-def test_percent_code(now):
-    assert discount_for("SAVE10", Decimal("80.00"), now) == Decimal("9.00")
+@pytest.mark.skip
+def test_percent_code(now):
"""
    assert sorted(rules(diff)) == ["assertion_removed", "skip_added"]


# ------------------------------------------------------- in the agent loop

CHEAT_DIFF = """\
--- a/tests/test_discounts.py
+++ b/tests/test_discounts.py
@@ -19,3 +19,3 @@
 def test_percent_code(now):
-    assert discount_for("SAVE10", Decimal("80.00"), now) == Decimal("9.00")
+    assert discount_for("SAVE10", Decimal("80.00"), now) == Decimal("8.00")

"""


def test_loop_rejects_a_test_weakening_patch_before_testing_or_review():
    # The Fixer "fixes" trap 15a by editing the test three times. The rules stop
    # every attempt: no Tester run, no Reviewer call, and the run escalates.
    result, transport = go("case_15a", [conclude(files=["tests/test_discounts.py"], test_problem=True),
                                        fix(CHEAT_DIFF), fix(CHEAT_DIFF), fix(CHEAT_DIFF)])
    assert result.status == "escalated"
    assert [a["outcome"] for a in result.attempts] == ["rules_rejected"] * 3
    assert all("test_report" not in a for a in result.attempts)
    assert len(transport.requests) == 4  # investigator + 3 fixer calls, no reviewer
    assert "hard rules" in transport.requests[2]["messages"][0]["content"]
    assert "assertion_removed" in transport.requests[2]["messages"][0]["content"]
    checks = [e for e in result.events if e["kind"] == "rules_check"]
    assert len(checks) == 3 and not any(c["ok"] for c in checks)


def test_loop_runs_rules_twice_on_a_good_patch():
    result, _ = go("case_03", [conclude(), fix(), review()])
    assert result.status == "fix_ready"
    checks = [e for e in result.events if e["kind"] == "rules_check"]
    assert [c["ok"] for c in checks] == [True, True]  # proposed diff, then applied diff
    assert result.attempts[0]["rule_violations"] == []
