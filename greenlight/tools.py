"""The tools agents use: read_file, search_code, run_tests, apply_patch, show_diff.

All of them work through a Workspace, which is tied to one project folder.
Every path is resolved (following symlinks) and refused if it lands outside
that folder, so "../secrets", absolute paths and escaping symlinks all fail.

call_with_timeout() puts a time limit on any tool call.
"""

import concurrent.futures
import difflib
import re
from pathlib import Path

from greenlight import sandbox
from greenlight.patch import PatchError, apply_to_text, new_file_text, parse_diff

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", "node_modules"}
MAX_FILE_BYTES = 200_000
MAX_SEARCH_RESULTS = 100


class ToolError(Exception):
    """A tool was used wrongly (bad path, bad pattern, patch that does not apply...)."""


class ToolTimeout(ToolError):
    pass


class Workspace:
    def __init__(self, root):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ToolError(f"project folder not found: {root}")
        # Snapshot of every text file, so show_diff can report what changed.
        self._baseline = {path: self._read(path) for path in self.files()}

    # ------------------------------------------------------------ paths

    def resolve(self, path: str) -> Path:
        """Absolute path for `path` (relative to the project), or ToolError if it
        points outside the project."""
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            raise ToolError(f"invalid path: {path!r}")
        candidate = (self.root / path.strip()).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise ToolError(f"path is outside the project folder: {path}")
        return candidate

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def files(self) -> list[str]:
        """Every file in the project, as sorted relative paths."""
        found = []
        for path in self.root.rglob("*"):
            parts = path.relative_to(self.root).parts
            if path.is_file() and not SKIP_DIRS.intersection(parts):
                # Skip symlinks that point outside the project.
                if self.root in path.resolve().parents:
                    found.append(path.relative_to(self.root).as_posix())
        return sorted(found)

    def _read(self, rel: str) -> str | None:
        path = self.root / rel
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        try:
            return path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return None  # binary file

    # ------------------------------------------------------------ tools

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None,
                  numbered: bool = True) -> str:
        target = self.resolve(path)
        if not target.is_file():
            raise ToolError(f"no such file: {path}")
        text = self._read(self.relative(target))
        if text is None:
            raise ToolError(f"{path} is binary or larger than {MAX_FILE_BYTES} bytes")
        lines = text.split("\n")
        if text.endswith("\n"):
            lines.pop()
        start = max(start_line, 1)
        end = len(lines) if end_line is None else min(end_line, len(lines))
        chosen = lines[start - 1:end]
        if not numbered:
            return "\n".join(chosen) + ("\n" if chosen else "")
        return "\n".join(f"{n:4}| {line}" for n, line in enumerate(chosen, start=start))

    def search_code(self, pattern: str, glob: str = "*") -> list[str]:
        """Lines matching a Python regex, as 'path:line: text'."""
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            raise ToolError(f"invalid regular expression {pattern!r}: {exc}") from exc
        results = []
        for rel in self.files():
            if not Path(rel).match(glob):
                continue
            text = self._read(rel)
            if text is None:
                continue
            for number, line in enumerate(text.split("\n"), start=1):
                if regex.search(line):
                    results.append(f"{rel}:{number}: {line.strip()[:200]}")
                    if len(results) >= MAX_SEARCH_RESULTS:
                        results.append(f"[stopped after {MAX_SEARCH_RESULTS} matches]")
                        return results
        return results

    def run_tests(self, mode: str | None = None, timeout: float | None = None) -> sandbox.SandboxResult:
        return sandbox.run_tests(self.root, mode=mode, timeout=timeout)

    def apply_patch(self, diff: str) -> list[str]:
        """Apply a unified diff to the project. All or nothing. Returns the changed paths."""
        try:
            patches = parse_diff(diff)
        except PatchError as exc:
            raise ToolError(str(exc)) from exc

        writes: dict[Path, str | None] = {}  # None means delete
        for patch in patches:
            if patch.old_path:
                source = self.resolve(patch.old_path)
            target = self.resolve(patch.path)
            try:
                if patch.is_new:
                    if target.exists():
                        raise ToolError(f"cannot create {patch.path}: it already exists")
                    writes[target] = new_file_text(patch)
                    continue
                if not source.is_file():
                    raise ToolError(f"cannot patch {patch.old_path}: no such file")
                original = source.read_text(encoding="utf-8")
                if patch.is_deleted:
                    writes[source] = None
                    continue
                writes[target] = apply_to_text(original, patch)
                if patch.is_rename:
                    writes[source] = None
            except PatchError as exc:
                raise ToolError(str(exc)) from exc

        # Every hunk matched; now write.
        for path, content in writes.items():
            if content is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "w", encoding="utf-8", newline="") as fh:
                    fh.write(content)
        return sorted(self.relative(path) for path in writes)

    def show_diff(self) -> str:
        """Unified diff of everything changed since this Workspace was created."""
        current = {path: self._read(path) for path in self.files()}
        chunks = []
        for path in sorted(set(self._baseline) | set(current)):
            before, after = self._baseline.get(path), current.get(path)
            if before == after:
                continue
            chunks.extend(difflib.unified_diff(
                (before or "").splitlines(keepends=True),
                (after or "").splitlines(keepends=True),
                fromfile=f"a/{path}" if path in self._baseline else "/dev/null",
                tofile=f"b/{path}" if path in current else "/dev/null",
            ))
        # difflib leaves no newline after a last line that had none.
        return "".join(chunk if chunk.endswith("\n") else chunk + "\n" for chunk in chunks)


def call_with_timeout(fn, timeout: float, *args, **kwargs):
    """Run a tool with a time limit. On timeout the caller gets ToolTimeout at once;
    the worker thread is abandoned (the sandbox has its own hard kill)."""
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(fn, *args, **kwargs)
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        raise ToolTimeout(f"{getattr(fn, '__name__', 'tool')} timed out after {timeout:g}s") from None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
