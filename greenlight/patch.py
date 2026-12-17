"""Parse and apply unified diffs.

Model-written diffs often have wrong line numbers in their @@ headers, so a
hunk is placed by finding its context and removed lines in the file (the match
nearest the stated line wins), not by trusting the numbers. Applying is all or
nothing: every file's new content is computed first and nothing is written
unless every hunk matches.
"""

import re
from dataclasses import dataclass, field

HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class PatchError(Exception):
    """The diff is malformed or does not match the files."""


@dataclass
class Hunk:
    old_start: int
    new_start: int
    lines: list[tuple[str, str]] = field(default_factory=list)  # (" " | "-" | "+", text)

    @property
    def old_lines(self) -> list[str]:
        return [text for tag, text in self.lines if tag in " -"]

    @property
    def new_lines(self) -> list[str]:
        return [text for tag, text in self.lines if tag in " +"]

    @property
    def removed(self) -> list[str]:
        return [text for tag, text in self.lines if tag == "-"]

    @property
    def added(self) -> list[str]:
        return [text for tag, text in self.lines if tag == "+"]


@dataclass
class FilePatch:
    old_path: str | None  # None for a new file
    new_path: str | None  # None for a deleted file
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def path(self) -> str:
        return self.new_path or self.old_path

    @property
    def is_new(self) -> bool:
        return self.old_path is None

    @property
    def is_deleted(self) -> bool:
        return self.new_path is None

    @property
    def is_rename(self) -> bool:
        return bool(self.old_path and self.new_path and self.old_path != self.new_path)

    @property
    def lines_changed(self) -> int:
        return sum(len(h.removed) + len(h.added) for h in self.hunks)


# ----------------------------------------------------------------- parsing

def _clean_path(raw: str) -> str | None:
    path = raw.split("\t")[0].strip()  # drop a trailing timestamp
    if path == "/dev/null":
        return None
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return path


def parse_diff(text: str) -> list[FilePatch]:
    lines = text.replace("\r\n", "\n").split("\n")
    patches: list[FilePatch] = []
    current: FilePatch | None = None
    hunk: Hunk | None = None
    rename_from = None
    i = 0
    while i < len(lines):
        line = lines[i]
        next_line = lines[i + 1] if i + 1 < len(lines) else ""

        # "--- x" followed by "+++ y" starts a file, even inside a hunk.
        if line.startswith("--- ") and next_line.startswith("+++ "):
            current = FilePatch(_clean_path(line[4:]), _clean_path(next_line[4:]))
            patches.append(current)
            hunk = None
            i += 2
            continue
        if line.startswith("diff --git "):
            hunk, current, rename_from = None, None, None
        elif line.startswith("rename from "):
            rename_from = line[len("rename from "):].strip()
        elif line.startswith("rename to ") and rename_from:
            # A pure rename has no ---/+++ lines.
            current = FilePatch(rename_from, line[len("rename to "):].strip())
            patches.append(current)
        elif line.startswith("@@"):
            match = HUNK_HEADER.match(line)
            if not match or current is None:
                raise PatchError(f"bad hunk header or hunk before any file header: {line!r}")
            hunk = Hunk(old_start=int(match.group(1)), new_start=int(match.group(3)))
            current.hunks.append(hunk)
        elif hunk is not None and line[:1] in (" ", "-", "+"):
            hunk.lines.append((line[0], line[1:]))
        elif hunk is not None and line == "" and i < len(lines) - 1:
            # Models often drop the leading space of an empty context line.
            hunk.lines.append((" ", ""))
        elif line.startswith("\\"):
            pass  # "\ No newline at end of file"
        else:
            hunk = None  # anything else ends the hunk
        i += 1

    # Trailing empty context lines are an artefact of the text ending in "\n".
    for patch in patches:
        for h in patch.hunks:
            while h.lines and h.lines[-1] == (" ", ""):
                h.lines.pop()
    patches = [p for p in patches if p.hunks or p.is_rename or p.is_deleted]
    if not patches:
        raise PatchError("no file changes found in the diff")
    for patch in patches:
        if patch.path is None:
            raise PatchError("a file header has /dev/null on both sides")
    return patches


# ---------------------------------------------------------------- applying

def apply_to_text(original: str, patch: FilePatch) -> str:
    """Return `original` with the patch's hunks applied."""
    lines = original.split("\n")
    offset = 0      # how far earlier hunks have shifted line numbers
    search_from = 0  # hunks must apply in order and not overlap
    for number, hunk in enumerate(patch.hunks, start=1):
        old, new = hunk.old_lines, hunk.new_lines
        hint = max(hunk.old_start - 1 + offset, 0)
        pos = _find(lines, old, hint, search_from)
        if pos is None:
            raise PatchError(f"{patch.path}: hunk {number} does not match the file "
                             "(its context or removed lines are not in the file)")
        lines[pos:pos + len(old)] = new
        offset += len(new) - len(old)
        search_from = pos + len(new)
    return "\n".join(lines)


def _find(lines: list[str], block: list[str], hint: int, start: int) -> int | None:
    if not block:  # pure insertion with no context
        return min(max(hint, start), len(lines))
    for normalize in (lambda s: s, str.rstrip):  # exact first, then ignore trailing spaces
        target = [normalize(s) for s in block]
        candidates = [i for i in range(start, len(lines) - len(block) + 1)
                      if [normalize(s) for s in lines[i:i + len(block)]] == target]
        if candidates:
            return min(candidates, key=lambda i: abs(i - hint))
    return None


def new_file_text(patch: FilePatch) -> str:
    text = "\n".join(line for h in patch.hunks for line in h.added)
    return text + "\n" if text else ""
