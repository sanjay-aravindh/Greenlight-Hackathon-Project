"""Confirm the test set is sound before anything else is built on it.

Checks:
  1. The clean target_shop passes its whole test suite.
  2. There are 16 cases (14 "fix", 2 "escalate") with valid metadata.json.
  3. Each case differs from the clean project in exactly one file: its planted file.
  4. Each case fails its test suite.

Exits with status 1 if any check fails.

Usage:  python scripts/check_cases.py
"""

import filecmp
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLEAN = ROOT / "target_shop"
CASES = ROOT / "cases"
REQUIRED_KEYS = {"id", "bug_type", "expected_outcome", "description"}
SKIP_DIRS = {"__pycache__", ".pytest_cache"}


def run_pytest(project: Path) -> tuple[int, str]:
    """Run pytest in `project`. Returns (exit code, last summary line)."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=project, env=env, capture_output=True, text=True, timeout=120,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return proc.returncode, lines[-1] if lines else proc.stderr.strip()[-200:]


def changed_files(left: Path, right: Path, prefix: str = "") -> list[str]:
    """Relative paths that differ between two folder trees (added, removed or edited)."""
    cmp = filecmp.dircmp(left, right, ignore=list(SKIP_DIRS))
    changed = [prefix + name for name in cmp.left_only + cmp.right_only + cmp.funny_files]
    _, mismatch, errors = filecmp.cmpfiles(left, right, cmp.common_files, shallow=False)
    changed += [prefix + name for name in mismatch + errors]
    for sub in cmp.common_dirs:
        changed += changed_files(left / sub, right / sub, f"{prefix}{sub}/")
    return changed


def main() -> int:
    problems = []

    code, summary = run_pytest(CLEAN)
    print(f"clean target_shop: exit {code}  {summary}")
    if code != 0:
        problems.append("clean project does not pass its tests")

    case_dirs = sorted(p for p in CASES.iterdir() if p.is_dir())
    outcomes = []
    print(f"\n{'case':10} {'expect':9} {'exit':5} {'diff ok':8} result")
    for case_dir in case_dirs:
        meta = json.loads((case_dir / "metadata.json").read_text(encoding="utf-8"))
        missing = REQUIRED_KEYS - meta.keys()
        if missing:
            problems.append(f"{case_dir.name}: metadata missing {sorted(missing)}")
        if meta.get("expected_outcome") not in ("fix", "escalate"):
            problems.append(f"{case_dir.name}: bad expected_outcome {meta.get('expected_outcome')!r}")
        outcomes.append(meta.get("expected_outcome"))

        diff = changed_files(CLEAN, case_dir / "project")
        diff_ok = diff == [meta.get("planted_file")]
        if not diff_ok:
            problems.append(f"{case_dir.name}: expected only {meta.get('planted_file')} to differ, got {diff}")

        code, summary = run_pytest(case_dir / "project")
        if code == 0:
            problems.append(f"{case_dir.name}: tests pass, but the case should fail")
        print(f"{case_dir.name:10} {meta.get('expected_outcome', '?'):9} {code:<5} {str(diff_ok):8} {summary}")

    if len(case_dirs) != 16 or outcomes.count("fix") != 14 or outcomes.count("escalate") != 2:
        problems.append(
            f"expected 16 cases (14 fix, 2 escalate), found {len(case_dirs)} "
            f"({outcomes.count('fix')} fix, {outcomes.count('escalate')} escalate)"
        )

    print()
    if problems:
        print("FAILED:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print(f"OK: clean project passes, all {len(case_dirs)} cases fail as planted.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
