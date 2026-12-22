"""Parse a unified diff (git format, as GitHub returns it) into changed line numbers.

"Changed lines" = the new-file line numbers of ADDED lines (approved in 4.2). Lines that were only
deleted have no line in the new file, so a deleted-only change is invisible here (known limit).

The parser follows each hunk's line counts instead of guessing from the first characters, so a
content line such as "+++ x" or "--- y" inside a hunk is not mistaken for a file header.
"""

import re

HUNK_HEADER = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
NO_NEWLINE = "\\ No newline at end of file"


class DiffParseError(Exception):
    """The diff does not have the expected unified-diff structure."""


def _path(header_value: str) -> str | None:
    """Path from a '--- a/x' / '+++ b/x' value; None for /dev/null. Handles git's quoted paths."""
    value = header_value.rstrip("\r")
    if "\t" in value:  # some tools append a timestamp after a tab
        value = value.split("\t", 1)[0]
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape").encode(
            "latin-1").decode("utf-8")
    if value == "/dev/null":
        return None
    if value.startswith(("a/", "b/")):
        return value[2:]
    return value


def changed_lines(diff: str) -> dict[str, list[int]]:
    """Map each file in the diff (new path) to the sorted new-file line numbers of its added lines.

    Files that exist after the change are included even with no added lines (e.g. a pure rename or a
    deletion-only change: empty list). Deleted files are left out.
    """
    result: dict[str, list[int]] = {}
    lines = diff.splitlines()
    i = 0
    current: str | None = None  # new path of the file being read (None: deleted file or no file yet)
    while i < len(lines):
        line = lines[i].rstrip("\r")
        if line.startswith("diff --git "):
            current = None
            rename_to = None
            i += 1
            # Extended header lines until the first hunk or the next file.
            while i < len(lines) and not lines[i].startswith(("diff --git ", "@@ ")):
                header = lines[i].rstrip("\r")
                if header.startswith("rename to "):
                    rename_to = header[len("rename to "):]
                elif header.startswith("+++ "):
                    current = _path(header[4:])
                i += 1
            if current is None and rename_to is not None:  # rename without content changes
                current = rename_to
            if current is None:
                # No '+++' line: a binary or mode-only change. Take the path from 'diff --git a/x b/y'.
                current = _path_from_git_header(line)
            if current is not None and not _is_deleted(lines, i):
                result.setdefault(current, [])
            continue
        if line.startswith("@@ "):
            match = HUNK_HEADER.match(line)
            if not match:
                raise DiffParseError(f"Bad hunk header: {line[:80]!r}")
            old_count = int(match.group(1)) if match.group(1) is not None else 1
            new_start = int(match.group(2))
            new_count = int(match.group(3)) if match.group(3) is not None else 1
            i = _read_hunk(lines, i + 1, old_count, new_start, new_count, result.get(current) if current else None)
            continue
        i += 1  # text before the first file header (e.g. an email preamble); ignored
    return {path: sorted(set(numbers)) for path, numbers in result.items()}


def _path_from_git_header(line: str) -> str | None:
    """New path from 'diff --git a/X b/Y', used only when there is no '+++' line (binary / mode-only).

    Git quotes paths with special characters ("b/caf\\303\\251.py") but not paths with spaces, so an
    unquoted 'a/X b/X' is split in the middle (both halves equal, since there is no rename here).
    """
    rest = line[len("diff --git "):].rstrip("\r")
    quoted = re.match(r'^(?:"a/.*"|a/\S+) "b/(.*)"$', rest)
    if quoted:
        return _path(f'"b/{quoted.group(1)}"')
    half = (len(rest) - 5) // 2  # rest == "a/" + p + " b/" + p
    p = rest[2:2 + half]
    if rest == f"a/{p} b/{p}":
        return p
    return None


def _is_deleted(lines: list[str], header_end: int) -> bool:
    """True if the file section that ends at `header_end` says the file was deleted."""
    j = header_end - 1
    while j >= 0 and not lines[j].startswith("diff --git "):
        text = lines[j].rstrip("\r")
        if text.startswith("deleted file mode") or text == "+++ /dev/null":
            return True
        j -= 1
    return False


def _read_hunk(lines: list[str], i: int, old_left: int, new_line: int, new_left: int, added: list[int] | None) -> int:
    """Read one hunk's body; record added line numbers into `added` (None: deleted file, ignore)."""
    while (old_left > 0 or new_left > 0) and i < len(lines):
        text = lines[i].rstrip("\r")
        if text == NO_NEWLINE:
            i += 1
            continue
        marker = text[:1]
        if marker == "+":
            if added is not None:
                added.append(new_line)
            new_line += 1
            new_left -= 1
        elif marker == "-":
            old_left -= 1
        elif marker == " " or text == "":  # context line ("" = a context line whose space was stripped)
            new_line += 1
            new_left -= 1
            old_left -= 1
        else:
            raise DiffParseError(f"Unexpected line inside a hunk: {text[:80]!r}")
        i += 1
    if old_left > 0 or new_left > 0:
        raise DiffParseError("Diff ended in the middle of a hunk")
    while i < len(lines) and lines[i].rstrip("\r") == NO_NEWLINE:
        i += 1
    return i
