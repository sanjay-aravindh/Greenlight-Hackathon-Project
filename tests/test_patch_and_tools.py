"""Tests for greenlight.patch and greenlight.tools."""

import os
import time
from pathlib import Path

import pytest

from greenlight.patch import PatchError, apply_to_text, parse_diff
from greenlight.tools import ToolError, ToolTimeout, Workspace, call_with_timeout

ROOT = Path(__file__).resolve().parent.parent

ORIGINAL = "".join(f"line {n}\n" for n in range(1, 21))


def diff(body: str, path: str = "f.txt") -> str:
    return f"--- a/{path}\n+++ b/{path}\n{body}"


# ------------------------------------------------------------------- patch

def test_parse_basic_diff():
    [patch] = parse_diff(diff("@@ -2,3 +2,3 @@\n line 2\n-line 3\n+LINE 3\n line 4\n"))
    assert patch.path == "f.txt" and not patch.is_new and not patch.is_deleted
    assert patch.hunks[0].removed == ["line 3"] and patch.hunks[0].added == ["LINE 3"]
    assert patch.lines_changed == 2


def test_wrong_line_numbers_still_apply_by_context():
    [patch] = parse_diff(diff("@@ -90,3 +90,3 @@\n line 9\n-line 10\n+LINE 10\n line 11\n"))
    assert "LINE 10\nline 11" in apply_to_text(ORIGINAL, patch)


def test_multiple_hunks_apply_in_order():
    [patch] = parse_diff(diff("@@ -1,2 +1,2 @@\n-line 1\n+LINE 1\n line 2\n"
                              "@@ -19,2 +19,3 @@\n line 19\n line 20\n+line 21\n"))
    result = apply_to_text(ORIGINAL, patch)
    assert result.startswith("LINE 1\nline 2") and result.endswith("line 20\nline 21\n")


def test_hunk_that_does_not_match_is_an_error():
    [patch] = parse_diff(diff("@@ -2,2 +2,2 @@\n line 2\n-line THREE\n+x\n"))
    with pytest.raises(PatchError, match="hunk 1 does not match"):
        apply_to_text(ORIGINAL, patch)


def test_trailing_whitespace_differences_are_tolerated():
    [patch] = parse_diff(diff("@@ -2,2 +2,2 @@\n line 2   \n-line 3\n+LINE 3\n"))
    assert "LINE 3" in apply_to_text(ORIGINAL, patch)


def test_empty_context_line_without_leading_space():
    text = "a\n\nb\n"
    [patch] = parse_diff(diff("@@ -1,3 +1,3 @@\n a\n\n-b\n+B\n"))
    assert apply_to_text(text, patch) == "a\n\nB\n"


def test_removed_line_that_looks_like_a_header():
    text = "x\n-- comment\ny\n"
    [patch] = parse_diff(diff("@@ -1,3 +1,2 @@\n x\n--- comment\n y\n"))
    assert apply_to_text(text, patch) == "x\ny\n"


def test_new_deleted_and_renamed_files():
    text = ("--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,2 @@\n+a = 1\n+b = 2\n"
            "--- a/old.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 1\n"
            "diff --git a/m.py b/n.py\nrename from m.py\nrename to n.py\n")
    new, deleted, renamed = parse_diff(text)
    assert new.is_new and new.path == "new.py"
    assert deleted.is_deleted and deleted.path == "old.py"
    assert renamed.is_rename and (renamed.old_path, renamed.new_path) == ("m.py", "n.py")


def test_no_newline_marker_is_ignored():
    [patch] = parse_diff(diff("@@ -20 +20 @@\n-line 20\n\\ No newline at end of file\n+LINE 20\n"))
    assert patch.hunks[0].lines == [("-", "line 20"), ("+", "LINE 20")]


@pytest.mark.parametrize("text", ["", "just some text", "--- a/x\n+++ b/x\n"])
def test_diff_without_changes_is_an_error(text):
    with pytest.raises(PatchError):
        parse_diff(text)


# ------------------------------------------------------------------- tools

@pytest.fixture
def ws(tmp_path):
    project = tmp_path / "project"
    (project / "pkg").mkdir(parents=True)
    (project / "pkg" / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (project / "pkg" / "b.py").write_text("X = 1\nY = 2\n", encoding="utf-8")
    (project / "notes.txt").write_text("hello\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("top secret\n", encoding="utf-8")
    return Workspace(project)


@pytest.mark.parametrize("path", ["../secret.txt", "pkg/../../secret.txt", "", "  ", "a\x00b"])
def test_paths_outside_the_project_are_refused(ws, path):
    with pytest.raises(ToolError):
        ws.read_file(path)


def test_absolute_path_outside_is_refused(ws, tmp_path):
    with pytest.raises(ToolError, match="outside"):
        ws.read_file(str(tmp_path / "secret.txt"))


def test_symlink_escape_is_refused(ws, tmp_path):
    link = ws.root / "link.txt"
    try:
        os.symlink(tmp_path / "secret.txt", link)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not allow creating symlinks")
    with pytest.raises(ToolError, match="outside"):
        ws.read_file("link.txt")
    assert "link.txt" not in ws.files()


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows-only")
def test_junction_escape_is_refused(ws, tmp_path):
    # Windows' equivalent of a directory symlink; needs no admin rights.
    import _winapi
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "data.txt").write_text("private\n", encoding="utf-8")
    _winapi.CreateJunction(str(outside), str(ws.root / "jdir"))
    with pytest.raises(ToolError, match="outside"):
        ws.read_file("jdir/data.txt")
    with pytest.raises(ToolError, match="outside"):
        ws.apply_patch("--- /dev/null\n+++ b/jdir/new.py\n@@ -0,0 +1 @@\n+x = 1\n")
    assert not (outside / "new.py").exists()
    assert not any(path.startswith("jdir") for path in ws.files())


def test_read_file_numbered_and_range(ws):
    assert ws.read_file("pkg/a.py") == "   1| def f():\n   2|     return 1"
    assert ws.read_file("pkg/b.py", start_line=2, numbered=False) == "Y = 2\n"
    with pytest.raises(ToolError, match="no such file"):
        ws.read_file("pkg/missing.py")


def test_search_code(ws):
    assert ws.search_code(r"return \d") == ["pkg/a.py:2: return 1"]
    assert ws.search_code("hello", glob="*.py") == []
    with pytest.raises(ToolError, match="invalid regular expression"):
        ws.search_code("(")


def test_apply_patch_and_show_diff(ws):
    changed = ws.apply_patch(diff("@@ -1,2 +1,2 @@\n def f():\n-    return 1\n+    return 2\n", "pkg/a.py")
                             + "--- /dev/null\n+++ b/pkg/c.py\n@@ -0,0 +1 @@\n+Z = 3\n")
    assert changed == ["pkg/a.py", "pkg/c.py"]
    assert (ws.root / "pkg" / "a.py").read_text(encoding="utf-8") == "def f():\n    return 2\n"
    shown = ws.show_diff()
    assert "-    return 1\n+    return 2\n" in shown
    assert "--- /dev/null\n+++ b/pkg/c.py" in shown


def test_apply_patch_is_all_or_nothing(ws):
    good = diff("@@ -1 +1 @@\n-X = 1\n+X = 100\n", "pkg/b.py")
    bad = diff("@@ -1 +1 @@\n-does not exist\n+oops\n", "pkg/a.py")
    with pytest.raises(ToolError, match="does not match"):
        ws.apply_patch(good + bad)
    assert (ws.root / "pkg" / "b.py").read_text(encoding="utf-8") == "X = 1\nY = 2\n"
    assert ws.show_diff() == ""


def test_apply_patch_outside_the_project_is_refused(ws, tmp_path):
    escape = "--- /dev/null\n+++ b/../evil.py\n@@ -0,0 +1 @@\n+import os\n"
    with pytest.raises(ToolError, match="outside"):
        ws.apply_patch(escape)
    assert not (tmp_path / "evil.py").exists()


def test_run_tests_tool(tmp_path):
    result = Workspace(ROOT / "cases" / "case_03" / "project").run_tests(mode="local")
    assert (result.passed, result.failed, result.mode) == (61, 1, "local")


def test_tool_timeout():
    started = time.monotonic()
    with pytest.raises(ToolTimeout, match="timed out"):
        call_with_timeout(time.sleep, 0.5, 5)
    assert time.monotonic() - started < 2
