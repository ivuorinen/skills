#!/usr/bin/env python3
"""Build bounded repository context packs so raw source never enters the model context.

Ships inside the nitpicker skill: stdlib-only, Python 3.11+, no uv required.

The problem this exists for: an agent asked to "read only relevant files" reads
whole files, because a whole file is never wrong. Keeping repository bytes out
of context was previously a convention enforced by an external plugin's hook,
which means it evaporated in every harness that lacked the plugin — Copilot,
pi, CI, a bare spec-conforming host. This module makes the containment a
property of nitpicker itself: it answers with *coordinates and reasons*
(path, line range, enclosing symbol, why it matched), never with file bodies.

Four modes, matching the context-acquisition ladder in `_conventions.md`:

    inventory  Level A — what exists, in what language, how big, and the
               formatters the project configures (`FORMATTERS`). No source.
    symbols    Level B — declaration outlines. Signature lines only.
    diff       Level B — changed hunks and the symbol enclosing each.
    evidence   Level C — the smallest ranges matching the goal's terms.

No mode returns a full file. That is deliberate and is the whole point: Level D
is a direct read the caller performs itself, after this tool has told it which
few lines to open. The invariant the callers are held to lives in the
conventions: compression may decide what to inspect next, only original source
may prove a finding.

Budgets are enforced against an *estimate* (four characters per token). That is
adequate for deciding how much to pack and is explicitly not adequate as a CI
gate — see `scripts/check-context-tokens.py`, which says the same thing about
its own numbers. A pack reports both its estimate and the bytes behind it so a
caller can judge.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re

# git plumbing only, argv lists, never shell=True. The reason sits above the
# suppression, never after it: bandit reads whatever trails the marker as a list
# of test ids, so a prose clause there becomes one bogus "not a test name"
# warning per word. That applies to prose *about* the marker too — spelling it
# out in a comment is itself picked up, which is why this note does not.
import subprocess  # nosec B404
import sys
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, cast

# Tokens are estimated at four characters each. Every consumer of this constant
# labels the result an estimate; nothing gates on it.
CHARS_PER_TOKEN = 4

# Seconds any one git call may take. Generous for `ls-files` on a large
# repository, short enough that a git which blocks — a credential helper waiting
# on a TTY, a filter driver, an unresponsive network mount under `.git` —
# surfaces as a failure instead of a hang. Unbounded was worse here than in a
# hook: `mcp_server` is a single-threaded stdio loop, so one wedged git stalls
# every later tool call on the server, and a call that never returns is never
# recorded as "errored" either.
GIT_TIMEOUT = 60

# Largest file `_read` will load, in bytes (perf-379e4ae8). Every mode that
# reads source reads it whole, so an uncapped read of a multi-GB asset — model
# weights, a database dump — allocated about twice its size inside the
# long-lived, single-threaded MCP server before the decode failed and the file
# was discarded anyway. 2 MiB is well past any source file a lens can use as
# evidence, and a file skipped for size is counted in `omitted` as
# `files_oversize`, never folded into "unreadable" or "absent".
MAX_READ_BYTES = 2 * 1024 * 1024

# Bytes sniffed for a NUL before a file is read in full. A NUL in the head marks
# a binary, which is skipped without reading the rest of it.
_SNIFF_BYTES = 8192

MODES = ("inventory", "symbols", "diff", "evidence")

# Extension -> language label. Not exhaustive by design: an unmapped extension
# reports as its bare suffix rather than being dropped, because a file the
# inventory omits is a file no lens can decide to skip on purpose.
LANGUAGES = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".rb": "ruby",
    ".php": "php",
    ".java": "java",
    ".kt": "kotlin",
    ".swift": "swift",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".sh": "shell",
    ".bash": "shell",
    ".sql": "sql",
    ".tf": "terraform",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".json": "json",
    ".toml": "toml",
    ".md": "markdown",
    ".html": "html",
    ".css": "css",
    ".scss": "css",
    ".vue": "vue",
    ".svelte": "svelte",
}

# Declaration shapes for the non-Python fallback. Python uses `ast`; everything
# else gets one regex per family, which finds declarations well enough to give a
# candidate an enclosing name and deliberately does not pretend to be a parser.
# It runs on the line with its whitespace collapsed to single spaces (see
# _regex_symbols), so every separator is one literal space. `(?:modifier\s+)*`
# nests a quantifier in a repeated group, which opengrep's regex-dos rule flags;
# `(?:modifier\s|\s)*` avoids that but lets a long whitespace run split many
# ways (16,000 spaces took 11 s).
_DECL = re.compile(
    r"(?:export (?:default )?)?(?:(?:public|private|protected|static|async) )*"
    r"(?:function|class|interface|type|struct|enum|trait|impl|def|fn|func|const|resource|module|job)"
    r" [\"']?([A-Za-z_$][\w$.-]*)"
)

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")

# Constructs whose signature is punctuation, and which lexical matching therefore
# cannot reach at all. `_WORD` needs three characters, so an unsound cast — whose
# whole signature is the two-character `as` — has no term for a goal to match,
# and the safe `isUser()` in the same file carries `as` too. An entire defect
# family was invisible to `evidence` mode for that reason: unsound casts,
# non-null assertions, loose equality.
#
# A construct is activated by a goal that NAMES it, through `aliases` — a lens
# asks for `unchecked cast ...` and gets the operator, without the caller
# learning a new argument. Nothing activates on its own, so a goal that names no
# construct packs exactly what it did before.
#
# Regexes, not a parser: these are shipped stdlib-only tools, so tree-sitter and
# an LSP are both out. That is the ceiling and it is a real one — this finds the
# construct's *shape*, never its meaning, so `as User` and the legitimate
# `as Record<string, unknown>` inside a type guard both match. Ranking two
# candidates where there were none is the improvement; telling them apart needs
# the syntax-aware provider this deliberately is not.
#
# `languages` is matched against `_language()`. Every construct names its own;
# there is no "all languages" spelling, because each of these is punctuation that
# means something different elsewhere — `as` is an import in Python, `!` is
# negation nearly everywhere.
_CONSTRUCTS: dict[str, tuple[frozenset[str], frozenset[str], re.Pattern[str]]] = {
    # `x as T` — a type assertion that silently unchecks everything downstream.
    # `as const` is excluded: it narrows rather than widens, so it is the one
    # spelling of this operator that asserts nothing.
    "unsound-cast": (
        frozenset({"cast", "casts", "assertion", "assertions", "coercion", "unsound"}),
        frozenset({"typescript", "javascript"}),
        re.compile(r"\bas\s+(?!const\b)[A-Z_$]"),
    ),
    # `value!.field` / `value!` — asserts non-null to the checker and to nobody
    # else. The lookarounds keep `!=` and a leading `!` negation out.
    "non-null-assertion": (
        frozenset({"non-null", "nonnull", "assertion", "assertions", "bang"}),
        frozenset({"typescript"}),
        re.compile(r"[\w\)\]]!(?=\s*[.\[(;,)]|\s*$)"),
    ),
    # `==` / `!=` where the language has a strict form — type coercion at a
    # comparison. Excludes `===`, `!==`, `<=`, `>=` and `=>`.
    "loose-equality": (
        frozenset({"equality", "coercion", "comparison", "loose"}),
        frozenset({"typescript", "javascript", "php"}),
        re.compile(r"(?<![=!<>])(?:==|!=)(?!=)"),
    ),
}


def _active_constructs(terms: set[str], language: str) -> list[tuple[str, re.Pattern[str]]]:
    """Constructs this goal named, narrowed to those meaningful in `language`.

    Both halves matter. Without the alias test every pack would carry every
    construct and `loose-equality` alone would match most of a JavaScript file.
    Without the language test, `as User` would be hunted in Python, where `as`
    is an import and a context manager and never a cast.
    """
    return [
        (name, pattern)
        for name, (aliases, languages, pattern) in _CONSTRUCTS.items()
        if terms & aliases and language in languages
    ]


# Directories never worth walking when git cannot enumerate the tree for us.
_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "dist",
        "build",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "target",
        "vendor",
        ".next",
    }
)


class PackError(Exception):
    """A usage failure: the caller passed something this module cannot act on.

    Reported at exit 2 by the CLI and as a bad argument by the MCP tool, so the
    caller's next move is to fix the call.
    """


class PackEnvironmentError(PackError):
    """The host could not run the work — git absent, broken, or hung.

    Subclasses `PackError` so every existing `except PackError` site keeps
    catching it, but carries the opposite instruction: nothing about the call
    was wrong, so retrying with different arguments cannot help. Reported at
    exit 1, which is what lets `_conventions.md`'s preflight rule record the
    tool as unavailable rather than record the run as clean. Collapsing the two
    onto one code left an agent retrying argument variations against a host
    with no git.
    """


@dataclass(frozen=True)
class Candidate:
    """One source region worth opening, described without quoting it.

    `reason` carries the signals that selected the region so a caller can judge
    the pack rather than trusting its ranking. `symbol` is the enclosing
    declaration where one was resolvable — the unit a reader actually wants,
    since a bare line range severed from its function is evidence nobody can
    check.
    """

    path: str
    start: int
    end: int
    score: float
    reason: tuple[str, ...]
    symbol: str = ""
    tokens: int = 0


@dataclass
class Pack:
    """A mode's result plus what it refused to include and why.

    `omitted` is not bookkeeping. A pack that silently drops most of the
    repository reads exactly like a repository with nothing in it, which is the
    failure every "clean result" rule in this skill exists to prevent.
    """

    mode: str
    goal: str
    # Rows are JSON objects whose value types vary per mode, hence `Any`; the
    # budget holds only counts and a unit, while `omitted` also carries evidence
    # mode's matched-term list (types-93a4d6bd).
    budget: dict[str, int | str] = field(default_factory=dict[str, int | str])
    candidates: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    files: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    omitted: dict[str, int | str | list[str]] = field(
        default_factory=dict[str, int | str | list[str]]
    )
    notes: list[str] = field(default_factory=list[str])
    # `inventory` only. None in every other mode, which means "not looked for":
    # an empty list there would read as a project with no formatter.
    formatters: list[dict[str, str]] | None = None


def estimate_tokens(text: str) -> int:
    """Characters divided by four. An estimate, never a gate — see the module docstring."""
    return (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def _git(root: Path, *args: str) -> str:
    """Run one git plumbing command, or raise PackError naming what failed.

    Returns stdout. A non-zero exit is an error rather than an empty result:
    treating a failed `git diff` as "nothing changed" would report a broken
    invocation as a clean diff.

    The three failure shapes are classified apart, because the caller's next
    move differs: an absent or hung binary is the host's problem
    (`PackEnvironmentError`, exit 1) while a rejected argument — a revision that
    does not resolve — is the call's (`PackError`, exit 2).

    The audited tree's own `.git/config` is hostile input (security-02c0e5c1):
    a tree delivered with its `.git` directory can set `core.fsmonitor`, which
    git runs during `ls-files` and `diff`, or a hook git fires on an index
    write. Both are switched off here for every call; `_diff` adds
    `--no-ext-diff --no-textconv` for the diff drivers. `core.quotePath=false`
    keeps a non-ASCII name as itself in the hunk headers rather than as an
    octal-escaped quoted string no path matches (audit-90ca5e17). `LC_ALL=C`
    keeps git's stderr in English, which `_tracked_files` matches on.

    Output is decoded as UTF-8 with `surrogateescape` rather than by `text=True`
    (audit-204c7123). quotePath=false makes git print a name's raw bytes, so a
    strict decode raised UnicodeDecodeError on one Latin-1 file name — out of
    `ls-files`, which every mode runs — and `diff` output carries the changed
    files' own bytes as well. `surrogateescape` cannot raise, and it is the
    decode `os.fsdecode` applies on a POSIX host, so a name round-trips to the
    same file `Path` opens and serialises as `\\udcXX` in the JSON.

    Ceiling: a `filter.<driver>.clean` command named by an in-tree
    `.gitattributes` still runs when `git diff` re-reads a stat-dirty file.
    Driver names are arbitrary, so no fixed `-c` can switch them all off, and
    names outside quotePath's reach — a tab, newline, quote or backslash —
    are still quoted in the hunk headers. On a host whose filesystem encoding
    is not UTF-8, a non-UTF-8 name decodes but does not round-trip.
    """
    try:
        # fixed argv, no shell, git only — reason above the marker, see the
        # `import subprocess` note on why nothing may trail it.
        proc = subprocess.run(  # nosec B603
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.quotePath=false",
                *args,
            ],
            cwd=root,
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise PackEnvironmentError(f"git {' '.join(args)} timed out after {GIT_TIMEOUT}s") from exc
    except OSError as exc:
        raise PackEnvironmentError(f"git is not available: {exc}") from exc
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "surrogateescape").strip()
        raise PackError(f"git {' '.join(args)} failed: {stderr or proc.returncode}")
    # Text mode's newline translation is not reproduced: git ends its own lines
    # with `\n`, and a `\r` inside a diff body is the changed file's content.
    return proc.stdout.decode("utf-8", "surrogateescape")


def _rev(base: str) -> str:
    """`base` if it can only be read as a revision, else a PackError.

    git parses any argument starting with `-` as an option, and `git diff`
    accepts options that write files, read files and run filters. `base` reaches
    this module from wherever the caller got it — a branch name, a PR base ref,
    the free text after `/nitpicker review` — so a value like
    `--output=/path/to/write` turns a read-only pack into an arbitrary file
    write. Callers pass `--` after the revision as well; this is the check that
    makes the option interpretation impossible in the first place.
    """
    if not base or base.startswith("-"):
        raise PackError(
            f"--base must name a revision, not an option. Received: {base!r}. "
            "Pass a branch, tag, or commit (for example HEAD, main, or a sha)."
        )
    return base


def _tracked_files(root: Path, unlistable: list[Path] | None = None) -> list[Path]:
    """Every tracked file, from git where possible and a filtered walk otherwise.

    git is preferred because it applies `.gitignore` for free; the walk is the
    fallback for a checkout that is not a repository, and skips the build and
    dependency directories git would have excluded anyway.

    `--cached --others --exclude-standard` is the working tree minus what
    `.gitignore` excludes — tracked files *and* untracked ones. Plain `ls-files`
    lists only what is committed, so any directory whose contents are new
    enumerated as empty: a freshly scaffolded subproject, a generated tree, work
    in progress. The pack then reported zero files, which is exactly the
    "indistinguishable from an empty repository" answer `omitted` exists to
    prevent. An audit reads the working tree, not the index.

    Only "not a git repository" falls back (errors-f3991c07). Every other
    failure — a corrupt index, an absent or hung git — raised nothing before:
    the walk ran instead, which does not apply `.gitignore`, so a secrets file
    and build output joined the pack with exit 0 and no note. Nothing in this
    call came from the caller, so any other failure is `PackEnvironmentError`.

    Names are deduplicated in first-seen order (audit-f3e79009): during a merge
    conflict `ls-files --cached` prints an unmerged path once per index stage,
    so a conflicted file was enumerated up to three times — tripling its budget
    cost and skewing every count at exactly the moment it most needs review.
    `--deduplicate` would do the same but needs git 2.31 or later.

    `unlistable` collects the directories the walk could not list; git reports
    no equivalent, so it stays empty on the git path.
    """
    try:
        listing = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    except PackError as exc:
        if "not a git repository" in str(exc):
            return sorted(_walk(root, unlistable))
        raise PackEnvironmentError(str(exc)) from exc
    names = dict.fromkeys(name for name in listing.split("\0") if name)
    return [root / name for name in names]


def _changed_files(root: Path, base: str) -> list[Path]:
    """Every path git reports changed against `base`, deletions included, under `root`.

    audit-90ca5e17: `--name-only` printed names relative to the repository top
    level and quoted non-ASCII ones, so both missed when joined onto a
    subdirectory `root`. `--relative` scopes and strips to `root`, and `-z`
    turns quoting off.
    """
    listing = _git(root, "diff", "--name-only", "-z", "--relative", _rev(base), "--")
    return [root / name for name in listing.split("\0") if name]


def _walk(root: Path, unlistable: list[Path] | None = None) -> list[Path]:
    """Filtered recursive walk, used only when git cannot enumerate the tree.

    Symlinked entries are skipped outright. `is_dir()` follows a link, so
    `sub/link -> ..` would push its own ancestor back on the stack and the walk
    would never terminate — and this is the non-git path, so the tree is exactly
    the kind nobody vetted. `GIT_TIMEOUT` does not bound it (no git runs here),
    and `mcp_server` serves stdio single-threaded, so one such call would stall
    every later tool call in the session. The containment test in `_read`
    guards the read, not the traversal.

    A directory whose listing fails is appended to `unlistable` rather than
    skipped in silence (errors-77dd5132): its whole subtree goes unread, and
    `build` reports it so a mode-000 directory never reads as absent.
    """
    out: list[Path] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            if unlistable is not None:
                unlistable.append(current)
            continue
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.name not in _SKIP_DIRS:
                    stack.append(entry)
            elif entry.is_file():
                out.append(entry)
    return out


def _language(path: Path) -> str:
    return LANGUAGES.get(path.suffix.lower(), path.suffix.lstrip(".") or "none")


def _real(path: Path) -> Path:
    """`path` with every link followed.

    Not `Path.resolve`, which raises RuntimeError on a symlink loop before Python
    3.13. A loop is one file that cannot be read, and no reason to fail the pack.
    """
    return Path(os.path.realpath(path))


def _read(path: Path, root: Path) -> tuple[str | None, bool]:
    """`(text, oversize)`; text is None when unreadable, not text, too large, or outside `root`.

    Binary and undecodable files are skipped rather than raised on: a pack over
    a repository containing one PNG must still answer.

    The containment test is the security-relevant half, and it belongs here
    rather than at each call site because this is the single choke point every
    mode reads through. A repository may contain a tracked *symlink* pointing
    anywhere on the host — `~/.aws/credentials`, `/etc/passwd`, a sibling
    checkout — and following it would rank, range and return that file's
    contents under an in-repo path. `skill-safety` and `deps` exist to audit
    untrusted third-party trees, which are exactly the ones likely to carry a
    hostile symlink and the ones where a plausible in-repo path in a pack draws
    no attention. `_real` collapses the link before the test.

    Decoded as `utf-8-sig` rather than `utf-8`: a BOM left in place survives as
    a leading `\\ufeff`, which makes `ast.parse` raise and stops the regex
    fallback's `^\\s*` from matching, so a BOM'd file reported zero declarations
    — an empty outline indistinguishable from a file that genuinely has none.

    perf-379e4ae8: this called `read_text` on every file with no size or
    binary check, so a 400 MB weights file was read whole — peak memory about
    twice its size — before the decode failed and the file was discarded. Three
    bounds now apply before any decode. `stat` refuses a file over
    `MAX_READ_BYTES` without opening it. The first `_SNIFF_BYTES` are checked
    for a NUL, so a binary is refused after one small read. And the full read
    itself stops at `MAX_READ_BYTES + 1`, because `stat` can understate — a file
    growing while it is read, or a pseudo-file reporting size zero — and a cap
    that trusted it would be no cap.

    `oversize` is returned rather than folded into `None` because the callers
    count it into `omitted` as its own key: a file skipped for size is not
    unreadable and not absent, and a caller deciding whether to read it directly
    needs to know which. Text mode's newline translation is kept by hand, since
    the bytes are now decoded here rather than by `read_text`.
    """
    try:
        if not _real(path).is_relative_to(root):
            return None, False
        if path.stat().st_size > MAX_READ_BYTES:
            return None, True
        with path.open("rb") as handle:
            head = handle.read(_SNIFF_BYTES)
            if b"\0" in head:
                return None, False
            # Clamped at zero: `read` with a negative size reads to EOF, the
            # unbounded read this function exists to prevent.
            data = head + handle.read(max(0, MAX_READ_BYTES + 1 - len(head)))
        if len(data) > MAX_READ_BYTES:
            return None, True
        text = data.decode("utf-8-sig")
    except (OSError, UnicodeError):
        return None, False
    return text.replace("\r\n", "\n").replace("\r", "\n"), False


def _line_count(path: Path, root: Path) -> int | None:
    """Lines in a file, counted without decoding it. None when unreadable.

    `inventory` needs a size, not text, and previously reached through `_read`
    to get one — so Level A, the mode whose whole contract is metadata without
    source, decoded every file in the repository to tally newlines. `build`'s
    docstring names a large repository as the case the design exists for, and
    the inventory is the mode a lens runs first, on the whole tree, before it
    knows what it wants.

    Counting bytes also fixes what the decode got wrong: `count("\\n") + 1`
    reported a newline-terminated file — the normal case — one line too many,
    systematically rather than randomly, so the error survived averaging. And
    `None` for unreadable is distinguishable from `0`, where the old path
    reported a binary file as an empty text file.

    The containment test `_read` performs is kept: a tracked symlink pointing
    at `~/.aws/credentials` must not be ranged or sized under an in-repo path.

    A last line with no terminator still counts (audit-029db16b): counting
    newlines alone reported a one-line file without one as empty.
    """
    try:
        if not _real(path).is_relative_to(root):
            return None
        count, last = 0, b"\n"
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                count += chunk.count(b"\n")
                last = chunk[-1:]
        return count + int(last != b"\n")
    except OSError:
        return None


def _scoped(root: Path, files: list[Path], paths: list[str]) -> list[Path]:
    """Narrow `files` to the caller's path prefixes, refusing any that escape the root."""
    if not paths:
        return files
    prefixes: list[Path] = []
    for raw in paths:
        resolved = _real(root / raw)
        if not resolved.is_relative_to(_real(root)):
            raise PackError(f"path escapes the project root: {raw}")
        prefixes.append(resolved)
    return [f for f in files if any(_real(f).is_relative_to(p) for p in prefixes)]


# --------------------------------------------------------------------------- symbols


def _lines(text: str) -> list[str]:
    """`text` split on `\\n` only, numbered the way git, editors and `ast` number it.

    audit-3837502b: `str.splitlines()` also breaks on \\v, \\f, \\x1c-\\x1e,
    \\x85, U+2028 and U+2029, so one form feed in GNU-style C or U+2028 in a
    JavaScript string shifted every later coordinate, and a range could end
    past EOF. `_read` has already folded `\\r\\n` and `\\r` into `\\n`. A
    trailing newline ends the last line rather than opening an empty one, which
    is what `splitlines()` did and what `wc -l` counts.
    """
    parts = text.split("\n")
    if parts[-1] == "":
        parts.pop()
    return parts


def _python_symbols(source: str) -> list[tuple[str, int, int]]:
    """(name, start, end) for every top-level and nested declaration, via `ast`.

    Returns [] on a syntax error rather than raising: a repository mid-edit
    still deserves an outline of the files that do parse, and the regex fallback
    covers the one that does not.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    out: list[tuple[str, int, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            out.append((node.name, node.lineno, node.end_lineno or node.lineno))
    return sorted(out, key=lambda item: item[1])


def _regex_symbols(source: str) -> list[tuple[str, int, int]]:
    """(name, start, end) from declaration lines, for languages with no bundled parser.

    The end line is the line before the next declaration, which is an
    approximation and is stated as one: it is enough to name the symbol
    enclosing a hunk, and not enough to slice a body exactly.
    """
    starts: list[tuple[str, int]] = []
    lines = _lines(source)
    for index, line in enumerate(lines, start=1):
        match = _DECL.match(" ".join(line.split()))
        if match:
            starts.append((match.group(1), index))
    total = len(lines)
    return [
        (name, line, (starts[i + 1][1] - 1) if i + 1 < len(starts) else total)
        for i, (name, line) in enumerate(starts)
    ]


def symbols_of(path: Path, source: str) -> list[tuple[str, int, int]]:
    """Declaration outline for one file: `ast` for Python, regex for everything else."""
    if _language(path) == "python":
        found = _python_symbols(source)
        if found:
            return found
    return _regex_symbols(source)


def _enclosing(outline: list[tuple[str, int, int]], line: int) -> str:
    """The innermost declaration containing `line`, or "" when none does.

    Innermost wins so a method reports its own name rather than its class: the
    method is the unit a reader opens.
    """
    best = ""
    best_span = None
    for name, start, end in outline:
        if start <= line <= end:
            span = end - start
            if best_span is None or span < best_span:
                best, best_span = name, span
    return best


# --------------------------------------------------------------------------- formatters

# The names a project gives the entry point that formats everything, per runner.
_MISE_NAMES = ("format", "fmt", "fix")
_NPM_NAMES = ("format", "fmt", "lint:fix")
_MAKE_NAMES = ("fmt", "format")
# The names GNU make looks for, in its order: it reads the first one that is there.
_MAKEFILES = ("GNUmakefile", "makefile", "Makefile")
# mise's file-task naming: `format.sh` runs as `format`, and so does
# `format/_default`. Only an executable file is a task.
_MISE_FILES = ("{}", "{}.sh", "{}.py", "{}.js", "{}.ps1", "{}/_default")
# A rule line: one or more targets, then `:` or `::`. Not the `:=`, `::=` or `:::=` of an
# assignment, and not `fmt: FLAGS = -w`, which sets a variable and makes no target.
# Spaces may lead it, but no tab: that line is a recipe's, or an error. A directive's
# name may not: `export fmt:` exports a variable.
_MAKE_RULE = re.compile(
    r"(?: [ \t]*)?(?!(?:(?:un)?export|undefine|vpath|(?:-|s)?include|-?load)[ \t])"
    r"([A-Za-z0-9_.-]+(?:[ \t]+[A-Za-z0-9_.-]+)*)[ \t]*::?(?![:=])"
    r"(?![ \t]*(?:(?:override|export|unexport|private)[ \t]+)*"
    r"[^\s:#=;$]+[ \t]*(?:[+?!]|:{1,3})?=)"
)
# A line goes on in the next one after an odd number of backslashes, not after an even one.
_MAKE_CONTINUED = re.compile(r"(?<!\\)((?:\\\\)*)\\\n")
# The lines that open and close a block. After a tab, make takes one for a recipe's where
# a rule is open, and that can depend on the branches it took before. `_outside_defines`
# and `_outside_conditionals` say what each does then.
_MAKE_DEFINE = re.compile(r"[ \t]*(?:(?:override|export|private)[ \t]+)*define(?=[ \t]|$)")
_MAKE_ENDEF = re.compile(r"(?: [ \t]*)?endef(?:[ \t]+#|[ \t]*$)")
# A line in a `define` that nests or ends it only in a branch make takes, or only in one
# that it does not.
_MAKE_UNCLEAR = re.compile(r"[ \t]*(?:define|endef)(?=[ \t#]|$)")
_MAKE_IF = re.compile(r"[ \t]*if(?:n?eq|n?def)(?=[ \t(]|$)")
_MAKE_ENDIF = re.compile(r"[ \t]*endif[ \t]*(?:#|$)")
# A line that is an error where no block is open.
_MAKE_STRAY = re.compile(r"(?: [ \t]*)?(?:else|endif|endef)(?=[ \t#]|$)")
# A line that can begin a rule: any but a blank one, a comment and one after a tab.
_MAKE_BEGINS = re.compile(r"(?!\t)\s*[^\s#]")

# What `inventory` reports under `formatters`: aggregators, which run the project's own
# code; then single tools, which format the files they are given; then `.editorconfig` as
# the style source, reported only when nothing above it is. markdownlint-cli2 adds the
# `globs` of its configuration to those files unless told not to, and reads their names
# as globs, which `_conventions.md` has a run prevent.
# Each row is (kind, source, how the source is read, entry), and `{}` in an
# entry is the task, script or target name found. This tuple is the list:
# `_conventions.md` § Execution says how a run uses the rows, never which exist.
FORMATTERS: tuple[tuple[str, str, str, str], ...] = (
    ("aggregator", ".pre-commit-config.yaml", "exists", "pre-commit run --files"),
    ("aggregator", "mise.toml", "mise-toml", "mise run {}"),
    ("aggregator", ".mise.toml", "mise-toml", "mise run {}"),
    ("aggregator", "mise-tasks", "mise-dir", "mise run {}"),
    ("aggregator", ".mise-tasks", "mise-dir", "mise run {}"),
    ("aggregator", ".mise/tasks", "mise-dir", "mise run {}"),
    ("aggregator", ".config/mise/tasks", "mise-dir", "mise run {}"),
    ("aggregator", "package.json", "npm-script", "npm run {}"),
    *(("aggregator", name, "make-target", "make {}") for name in _MAKEFILES),
    ("formatter", "pyproject.toml", "tool-ruff", "ruff format"),
    ("formatter", "ruff.toml", "exists", "ruff format"),
    ("formatter", ".ruff.toml", "exists", "ruff format"),
    ("formatter", "package.json", "prettier-key", "prettier --write"),
    *(
        ("formatter", name, "exists", "prettier --write")
        for name in (
            ".prettierrc",
            ".prettierrc.json",
            ".prettierrc.yml",
            ".prettierrc.yaml",
            ".prettierrc.json5",
            ".prettierrc.js",
            ".prettierrc.ts",
            ".prettierrc.mjs",
            ".prettierrc.mts",
            ".prettierrc.cjs",
            ".prettierrc.cts",
            ".prettierrc.toml",
            "prettier.config.js",
            "prettier.config.ts",
            "prettier.config.mjs",
            "prettier.config.mts",
            "prettier.config.cjs",
            "prettier.config.cts",
        )
    ),
    *(
        ("formatter", name, "exists", "markdownlint-cli2 --no-globs --fix")
        for name in (
            ".markdownlint-cli2.jsonc",
            ".markdownlint-cli2.yaml",
            ".markdownlint-cli2.cjs",
            ".markdownlint-cli2.mjs",
        )
    ),
    *(
        ("formatter", name, "exists", "markdownlint --fix")
        for name in (
            ".markdownlint.jsonc",
            ".markdownlint.json",
            ".markdownlint.yaml",
            ".markdownlint.yml",
        )
    ),
    ("formatter", "rustfmt.toml", "exists", "rustfmt"),
    ("formatter", ".rustfmt.toml", "exists", "rustfmt"),
    ("formatter", "go.mod", "exists", "gofmt -w"),
    ("style", ".editorconfig", "exists", ""),
)


def _table(parsed: object, *path: str) -> dict[str, object]:
    """The table at `path` in parsed JSON or TOML; empty when absent.

    A value of the wrong shape (`"scripts": []`) reads as an empty one: the file
    parsed, and it declares nothing this module can run.
    """
    for key in path:
        parsed = cast("dict[str, object]", parsed).get(key) if isinstance(parsed, dict) else None
    return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else {}


def _mise_toml(text: str) -> list[str]:
    tasks = _table(tomllib.loads(text), "tasks")
    return [n for n in _MISE_NAMES if n in tasks]


def _npm_scripts(text: str) -> list[str]:
    """npm has no script where the value is no string, and an empty one does nothing."""
    scripts = _table(json.loads(text), "scripts")
    return [n for n in _NPM_NAMES if isinstance(run := scripts.get(n), str) and run.strip()]


def _outside_defines(text: str) -> list[str]:
    """The lines of a Makefile outside every `define`.

    Where it cannot be told which those are, the file counts as one that does not parse:
    it sets the prefix of a recipe's lines, it has a `define` after a tab, which can be a
    recipe's line, or it has a line that ends or nests a `define` only in a branch that
    make takes, or only in one that it does not. So does one that leaves a `define` open:
    make refuses it.
    """
    if ".RECIPEPREFIX" in text:
        raise ValueError("the Makefile sets .RECIPEPREFIX")
    lines: list[str] = []
    defining = False
    for line in _MAKE_CONTINUED.sub(r"\1 ", text).split("\n"):
        if defining:
            defining = not _MAKE_ENDEF.match(line)
            if defining and _MAKE_UNCLEAR.match(line):
                raise ValueError("the end of a define cannot be told")
        elif _MAKE_DEFINE.match(line):
            defining = True
            if line.startswith("\t"):
                raise ValueError("a define can be a recipe's line")
        else:
            lines.append(line)
    if defining:
        raise ValueError("a define has no end")
    return lines


def _outside_conditionals(lines: list[str]) -> list[str]:
    """Those of `lines` outside every conditional.

    make is not run, so which branch it takes is not known, and a line that it can skip is
    left out. For that, `open_ifs` is never less than what make has open: an `if` after a
    tab always counts, although it can be a recipe's line, and an `endif` after a tab
    closes only such an `if` with no line in between that can begin a rule. Those two are
    both a recipe's lines or neither is.

    Where one is left open, or a line ends or continues a block that is not there, make
    refuses the file or its lines cannot be told apart, and it counts as one that does not
    parse.
    """
    outside: list[str] = []
    open_ifs = after_tab = 0
    for line in lines:
        tab = line.startswith("\t")
        if _MAKE_BEGINS.match(line):
            after_tab = 0
        if _MAKE_IF.match(line):
            open_ifs += 1
            after_tab += tab
        elif not open_ifs:
            if _MAKE_STRAY.match(line):
                raise ValueError("a line ends or continues a block that is not there")
            outside.append(line)
        elif _MAKE_ENDIF.match(line) and (after_tab or not tab):
            open_ifs -= 1
            after_tab -= bool(after_tab)
    if open_ifs:
        raise ValueError("a conditional has no end")
    return outside


def _make_targets(text: str) -> list[str]:
    """The formatting targets that make has whatever branches it takes."""
    rules = map(_MAKE_RULE.match, _outside_conditionals(_outside_defines(text)))
    declared = {name for rule in rules if rule for name in rule[1].split()}
    return [n for n in _MAKE_NAMES if n in declared]


def _tool_ruff(text: str) -> list[str]:
    return [""] if "ruff" in _table(tomllib.loads(text), "tool") else []


def _prettier_key(text: str) -> list[str]:
    return [""] if "prettier" in _table(json.loads(text)) else []


_FORMATTER_READERS = {
    "mise-toml": _mise_toml,
    "npm-script": _npm_scripts,
    "make-target": _make_targets,
    "tool-ruff": _tool_ruff,
    "prettier-key": _prettier_key,
}


def _contained_file(path: Path, root: Path) -> bool:
    """A regular file inside `root` once links are resolved: see `_read`'s docstring."""
    try:
        return _real(path).is_relative_to(root) and path.is_file()
    except OSError:
        return False


def _mise_file_tasks(root: Path, directory: Path) -> list[str]:
    found: list[str] = []
    for name in _MISE_NAMES:
        for pattern in _MISE_FILES:
            path = directory / pattern.format(name)
            if _contained_file(path, root) and os.access(path, os.X_OK):
                found.append(name)
                break
    return found


def _makefile(root: Path) -> str:
    """The file `make` reads in `root`, or "" where there is none.

    make goes by the names in the directory's listing. A directory or a broken link
    there keeps it from the next name, although it cannot read that one.
    """
    try:
        listed = {path.name for path in root.iterdir()}
    except OSError:
        return ""
    return next((name for name in _MAKEFILES if name in listed), "")


def _declared(root: Path, source: str, read: str) -> list[str] | None:
    """The names `source` declares, `[""]` for a bare match, None when unparseable."""
    path = root / source
    if read == "mise-dir":
        return _mise_file_tasks(root, path)
    if not _contained_file(path, root) or (read == "make-target" and source != _makefile(root)):
        return []
    if read == "exists":
        return [""]
    text, _ = _read(path, root)
    if text is None:
        return None
    try:
        return _FORMATTER_READERS[read](text)
    except (ValueError, RecursionError):
        # `json.JSONDecodeError`, `tomllib.TOMLDecodeError` and the refusal of a Makefile
        # are ValueErrors. Text nested deeper than the parser can follow is not.
        return None


def _formatters(root: Path, notes: list[str]) -> list[dict[str, str]]:
    """The project's formatter entry points, read from configuration only.

    Nothing is run: a project's format script is that project's code, and
    `inventory` runs against third-party trees too. A source that has to be
    read for its entry and does not parse is named in `notes` rather than dropped,
    because a config this module could not read is not a project without a
    formatter. One that `FORMATTERS` reads as `exists` is not opened: it has its row
    whatever is in it, and an error in it is the tool's to report.
    """
    rows: list[dict[str, str]] = []
    unparsed: list[str] = []
    for kind, source, read, entry in FORMATTERS:
        names = _declared(root, source, read)
        if names is None:
            unparsed.append(source)
            continue
        rows.extend({"source": source, "kind": kind, "entry": entry.format(n)} for n in names)
    if unparsed:
        notes.append(f"formatters: could not parse {json.dumps(sorted(set(unparsed)))}")
    tools = [row for row in rows if row["kind"] != "style"]
    return tools or rows


# --------------------------------------------------------------------------- modes


def _inventory(root: Path, files: list[Path], pack: Pack) -> None:
    """Level A: one row per file — path, language, bytes, lines. No source at all.

    Every skipped file is counted into `omitted`. A bare `continue` here made a
    pack over a tree with unreadable files indistinguishable from a pack over a
    tree that does not contain them — which is exactly what `Pack.omitted`'s
    docstring says this module exists to prevent, and what `_conventions.md`
    forbids reporting as clean. Deleted-but-still-indexed paths reach here
    routinely (`git ls-files --cached` lists them), so the count is not an edge
    case.
    """
    by_language: dict[str, int] = {}
    unstatable = 0
    unreadable = 0
    for path in sorted(files):
        try:
            size = path.stat().st_size
        except OSError:
            unstatable += 1
            continue
        language = _language(path)
        by_language[language] = by_language.get(language, 0) + 1
        lines = _line_count(path, root)
        if lines is None:
            unreadable += 1
        pack.files.append(
            {
                "path": path.relative_to(root).as_posix(),
                "language": language,
                "bytes": size,
                "lines": lines,
            }
        )
    pack.omitted = {
        "files_unstatable": unstatable,
        "files_unreadable": unreadable,
        "reason": "stat failed (row omitted), or not readable as bytes (row kept, lines null)",
    }
    pack.notes.append(f"languages: {json.dumps(by_language, sort_keys=True)}")
    # Project-wide: neither `paths` nor `changed_only` narrows it, since the
    # root's formatter formats a file in a scoped call too.
    pack.formatters = _formatters(root, pack.notes)


def _symbols(root: Path, files: list[Path], pack: Pack) -> None:
    """Level B: declaration outlines, signature coordinates only, never bodies.

    A file refused by the size cap is counted as `files_oversize`, apart from
    the unreadable ones in `files` (perf-379e4ae8), so an outline missing a
    large file never reads as a tree without it.
    """
    skipped = 0
    oversize = 0
    for path in sorted(files):
        source, too_big = _read(path, root)
        if source is None:
            oversize += too_big
            skipped += not too_big
            continue
        outline = symbols_of(path, source)
        if not outline:
            continue
        pack.files.append(
            {
                "path": path.relative_to(root).as_posix(),
                "language": _language(path),
                "symbols": [{"name": n, "lines": [s, e]} for n, s, e in outline],
            }
        )
    pack.omitted = {
        "files": skipped,
        "files_oversize": oversize,
        "max_read_bytes": MAX_READ_BYTES,
        "reason": "unreadable or not text (files), or larger than max_read_bytes (files_oversize)",
    }


def _diff_reason(count: int, current: Path | None) -> tuple[str, ...]:
    """Why a hunk was selected, distinguishing a deleted file from deleted lines.

    Three cases the caller acts on differently: the file is gone
    (`deleted-file`, nothing to open in the working tree), lines were removed
    from a file that survives (`deleted-lines`, open the range in `base`), or
    lines exist in the post-image (`changed-hunk`).
    """
    if current is None:
        return ("deleted-file",)
    return ("changed-hunk",) if count else ("deleted-lines",)


def _header_name(line: str) -> str:
    """The path in a `--- `/`+++ ` diff header, without git's trailing TAB.

    audit-31dcb352: git ends a header line with a TAB when the name contains a
    space, and `core.quotePath` does not affect it. Taking `line[4:]` whole
    produced `my file.py\\t`, which never matched the changed-file scope, so
    every hunk of that file was dropped while `omitted` stayed empty. A name
    that genuinely ends in a tab is C-quoted by git, so stripping one trailing
    TAB cannot eat part of a real name.
    """
    return line[4:].removesuffix("\t")


def _diff(root: Path, files: list[Path], pack: Pack, base: str) -> None:
    """Level B for review workloads: changed hunks plus the symbol enclosing each.

    Whole changed files are deliberately not returned. The report's own finding
    is that a review reading entire changed files pays for unchanged code it
    already trusts, while still missing the unchanged *callers* a contract
    change breaks — which a hunk's enclosing symbol names and a file dump does
    not.
    """
    scope = {_real(f) for f in files}
    # `--no-prefix` because the a/ and b/ prefixes are not fixed: a user with
    # `diff.mnemonicPrefix` set gets c/ and w/ instead, and a parser keyed to
    # `+++ b/` silently returns zero hunks on their machine. `--relative`
    # matches `_changed_files`: paths come back relative to a subdirectory root.
    raw = _git(
        root,
        "diff",
        "--no-prefix",
        "--unified=0",
        "--relative",
        "--no-ext-diff",
        "--no-textconv",
        _rev(base),
        "--",
    )
    current: Path | None = None
    previous: Path | None = None
    outline: list[tuple[str, int, int]] = []
    in_header = False
    oversize = 0
    # `\n` only (audit-3837502b): a form feed inside a changed line split it,
    # and a half reading `@@ -1 +40 @@` matched `_HUNK` as a phantom hunk.
    for line in _lines(raw):
        # Every entry resets the per-file state here. Keying only on `+++ `
        # meant a deleted file — whose post-image header is `+++ /dev/null` —
        # left `current` pointing at the *previous* entry, so its hunks were
        # emitted as candidates on an unrelated file while the deletion itself
        # produced none.
        if line.startswith("diff --git "):
            current, previous, outline, in_header = None, None, [], True
            continue
        # Headers are accepted only between `diff --git` and the entry's first
        # `@@` (audit-d308a1c1). The reset above alone did not stop a *content*
        # line being read as one: an added line whose text is `++ b/foo`
        # renders as `+++ b/foo`, re-pointed `current` at another file and
        # dropped every later hunk of this one — and this repo's docs quote diffs.
        if in_header and line.startswith("--- "):
            previous = None if line == "--- /dev/null" else root / _header_name(line)
            continue
        if in_header and line.startswith("+++ "):
            current = None if line == "+++ /dev/null" else root / _header_name(line)
            source, too_big = _read(current, root) if current else (None, False)
            oversize += too_big
            outline = symbols_of(current, source) if source and current else []
            continue
        hunk = _HUNK.match(line)
        in_header = in_header and not hunk
        # A deleted file has no post-image, so its hunks are attributed to the
        # pre-image path — the file the reader has to look at in `base`.
        target = current if current is not None else previous
        if not hunk or target is None or _real(target) not in scope:
            continue
        first = int(hunk.group(1))
        count = int(hunk.group(2)) if hunk.group(2) else 1
        # A pure deletion is `+N,0`: no post-image lines exist, and N is the line
        # the removed content sat before. Point at that line rather than emitting
        # the empty range `N..N-1`, which reads as a malformed candidate.
        start = max(1, first if count else first + 1)
        end = max(start, first + count - 1)
        pack.candidates.append(
            asdict(
                Candidate(
                    path=target.relative_to(root).as_posix(),
                    start=start,
                    end=end,
                    score=1.0,
                    reason=_diff_reason(count, current),
                    symbol=_enclosing(outline, start),
                )
            )
        )
    # A hunk in a file over the size cap is still emitted; only its enclosing
    # symbol is unresolved. Counted so an empty `symbol` on such a hunk reads as
    # "not looked up", not as "top-level code" (perf-379e4ae8).
    pack.omitted = {
        "files_oversize": oversize,
        "max_read_bytes": MAX_READ_BYTES,
        "reason": "enclosing symbol not resolved: file larger than max_read_bytes",
    }
    pack.notes.append(f"base: {base}")


def _terms(goal: str) -> set[str]:
    """Distinct search terms from the goal text, lowercased, stop-words dropped."""
    stop = {"the", "and", "for", "with", "that", "this", "find", "any", "all", "are", "not"}
    return {w.lower() for w in _WORD.findall(goal)} - stop


# What JavaScript has in a name besides what every Python has: `$` anywhere, and two joiners
# after its first character, where a digit can stand too.
_NAME_PARTS = str.maketrans({"$": "_", "\u200c": "0", "\u200d": "0"})


def _is_name(text: str) -> bool:
    """True when `text` is one identifier, in Python or in JavaScript."""
    return text.translate(_NAME_PARTS).isidentifier()


def _named(goal: str) -> str:
    """The identifier that a goal is, when it gives no term, else "".

    `f`, `id` and `find` are names too, and a command asks for the callers of a symbol by
    its name. As part of a line such a name would match nearly everywhere.
    """
    name = goal.strip()
    return name if _is_name(name) and not _terms(goal) else ""


def _has_name(line: str, name: str) -> bool:
    """True when `line` holds `name` as a whole identifier.

    `\\w` leaves out the combining marks that go on with one.
    """
    padded = f" {line} "
    return any(
        not _is_name("_" + padded[m.start() - 1]) and not _is_name("_" + padded[m.end()])
        for m in re.finditer(re.escape(name), padded)
    )


def _evidence(root: Path, files: list[Path], pack: Pack, goal: str, budget: int) -> None:
    """Level C: the smallest ranges matching the goal's terms, packed to the budget.

    Ranges are windows around a match, snapped to the enclosing declaration when
    one is resolvable, because a match severed from its function cannot be
    judged. Packing stops at the budget and records how many candidates were
    left behind — a truncated pack that says nothing reads like a thorough one.
    """
    terms, named = _terms(goal), _named(goal)
    if not terms and not named:
        raise PackError("goal contains no searchable term; state what is being looked for")
    found: list[Candidate] = []
    unreadable = 0
    oversize = 0
    for path in sorted(files):
        source, too_big = _read(path, root)
        if source is None:
            oversize += too_big
            unreadable += not too_big
            continue
        found.extend(_file_candidates(root, path, source, terms, named))
    found.sort(key=lambda c: (-c.score, c.path, c.start))
    packed, spent = _pack_to_budget(found, budget)
    pack.candidates = [asdict(c) for c in packed]
    pack.budget = {"requested": budget, "estimated": spent, "unit": "estimated-tokens"}
    pack.omitted = {
        "files_scanned": len(files),
        "files_unmatched": len(files) - unreadable - oversize - len({c.path for c in found}),
        "files_unreadable": unreadable,
        # perf-379e4ae8: a file refused by the size cap was never searched, so
        # it is neither unmatched nor unreadable and is counted on its own.
        "files_oversize": oversize,
        "max_read_bytes": MAX_READ_BYTES,
        "candidates_over_budget": len(found) - len(packed),
        "terms": sorted(terms) or [named],
        "reason": (
            "no goal term matched, the candidate did not fit the token budget, "
            "or the file exceeded max_read_bytes and was not searched"
        ),
    }


def _file_candidates(
    root: Path, path: Path, source: str, terms: set[str], named: str
) -> list[Candidate]:
    """Matching ranges in one file, one per matched line, snapped to enclosing symbols.

    A line matches on a goal TERM, on a CONSTRUCT the goal named, or on both; for a goal
    that is one name without a term (`_named`), on that name.
    Construct matching runs against the raw line rather than the lowercased copy
    the term scan uses: `as User` is distinguished from `as user` by case, and
    lowercasing first would have made the cast pattern match a variable called
    `as_user`.
    """
    lines = _lines(source)
    offsets = _offsets(lines)
    outline = symbols_of(path, source)
    constructs = _active_constructs(terms, _language(path))
    # Once per file, not per matched line: `relative_to` was over half of a
    # 40k-match file's time once the merge stopped dominating (perf-52fa0982).
    relative = path.relative_to(root).as_posix()
    out: list[Candidate] = []
    for index, line in enumerate(lines, start=1):
        lowered = line.lower()
        matched = tuple(sorted(t for t in terms if t in lowered)) + tuple(
            sorted(name for name, pattern in constructs if pattern.search(line))
        )
        if named and _has_name(line, named):
            matched = (named,)
        if not matched:
            continue
        symbol = _enclosing(outline, index)
        start, end = _range_for(outline, symbol, index, len(lines))
        out.append(
            Candidate(
                path=relative,
                start=start,
                end=end,
                score=float(len(matched)),
                reason=matched,
                symbol=symbol,
                tokens=_span_tokens(offsets, start, end),
            )
        )
    return _merge(out, offsets)


def _offsets(lines: list[str]) -> list[int]:
    """Prefix sums of `len(line) + 1`: `offsets[k]` is where line `k + 1` starts.

    perf-52fa0982: built once per file so `_span_tokens` prices any range in
    O(1). Re-joining the range's text on every merge made evidence mode
    quadratic in a file's matched lines — 2.7s at 40k lines of a lockfile, and
    the single-threaded MCP server stalls every later call behind it.
    """
    out = [0]
    for line in lines:
        out.append(out[-1] + len(line) + 1)
    return out


def _span_tokens(offsets: list[int], start: int, end: int) -> int:
    """`estimate_tokens("\\n".join(lines[start - 1 : end]))`, without the join.

    Exact, not approximate: the bounds are clipped the way the slice clips
    them, and the joined text is the lines' lengths plus one `\\n` between each
    pair — the span's offsets minus the terminator of its last line.
    """
    total = len(offsets) - 1
    first, last = min(max(start - 1, 0), total), min(max(end, 0), total)
    if last <= first:
        return 0
    # `estimate_tokens`'s rounding, applied to a length instead of a string.
    return (offsets[last] - offsets[first] - 1 + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def _range_for(
    outline: list[tuple[str, int, int]], symbol: str, line: int, total: int
) -> tuple[int, int]:
    """The enclosing declaration's span, or a small window when no symbol encloses the line."""
    for name, start, end in outline:
        if name == symbol and start <= line <= end:
            return start, end
    return max(1, line - 8), min(total, line + 8)


def _merge(items: list[Candidate], offsets: list[int]) -> list[Candidate]:
    """Collapse overlapping ranges in one file into a single candidate.

    Without this, a term appearing eight times in one function yields eight
    candidates covering identical lines, and the budget is spent proving the
    same thing repeatedly.

    `offsets` is the file's `_offsets`, so the merged estimate is recomputed
    from the merged range itself (audit-3fe3c6ad) in O(1) (perf-52fa0982).
    """
    out: list[Candidate] = []
    for item in sorted(items, key=lambda c: (c.start, c.end)):
        if out and item.start <= out[-1].end:
            previous = out[-1]
            end = max(previous.end, item.end)
            out[-1] = Candidate(
                path=previous.path,
                start=previous.start,
                end=end,
                score=previous.score + item.score,
                reason=tuple(sorted(set(previous.reason) | set(item.reason))),
                symbol=previous.symbol or item.symbol,
                # Recomputed from the merged range, neither `max` nor a sum.
                # `max` under-counted a range wider than either input — a
                # no-symbol window (line ±8) overlapping a symbol's span widens
                # it (audit-2635df3b). Summing fixed that and broke the common
                # case: every matched line snaps to the same symbol span, so a
                # symbol with N matches was estimated at N times its size and
                # `_pack_to_budget` skipped the best-matching evidence as over
                # budget (audit-3fe3c6ad). The range's own text is exact for
                # both.
                tokens=_span_tokens(offsets, previous.start, end),
            )
        else:
            out.append(item)
    return out


def _pack_to_budget(items: list[Candidate], budget: int) -> tuple[list[Candidate], int]:
    """Take candidates in rank order, skipping any that does not fit the budget.

    A candidate is never truncated to fit: half a function is not evidence, and
    a range whose end was clipped invites a finding proved from the part that
    fit. Skipping rather than stopping is deliberate — one oversized candidate
    early in the ranking would otherwise discard every smaller one behind it.
    """
    packed: list[Candidate] = []
    spent = 0
    for item in items:
        if spent + item.tokens > budget:
            continue
        packed.append(item)
        spent += item.tokens
    return packed, spent


# --------------------------------------------------------------------------- entry


def build(
    root: Path,
    goal: str,
    mode: str,
    budget_tokens: int = 6000,
    paths: list[str] | None = None,
    changed_only: bool = False,
    base: str = "HEAD",
) -> dict[str, Any]:
    """Build one context pack. The single entry point the CLI and MCP tool share.

    `changed_only` narrows every mode to files git reports as changed against
    `base`, which is what makes `evidence` affordable on a large repository
    during review.
    """
    if mode not in MODES:
        raise PackError(f"--mode must be one of {', '.join(MODES)}. Received: {mode!r}")
    if budget_tokens < 256:
        raise PackError(f"--budget-tokens must be at least 256. Received: {budget_tokens}")
    # Validated here, at the boundary, rather than only where git is invoked:
    # `evidence` without `changed_only` never touches `base`, so a call-site-only
    # check let a hostile value through whenever the mode happened not to use it,
    # and would silently reopen the hole the next time a mode started using it.
    base = _rev(base)
    root = _real(root)
    if not root.is_dir():
        raise PackError(f"not a directory: {root}")

    # Diff mode scopes by the changed set itself, not its intersection with
    # `ls-files`: a staged deletion is gone from `ls-files`, so the intersection
    # dropped exactly the change a reviewer most needs to see (audit-90ca5e17).
    unlistable: list[Path] = []
    if mode == "diff":
        files = _changed_files(root, base)
    else:
        files = _tracked_files(root, unlistable)
        if changed_only:
            changed = {_real(f) for f in _changed_files(root, base)}
            files = [f for f in files if _real(f) in changed]
    files = _scoped(root, files, paths or [])

    pack = Pack(mode=mode, goal=goal)
    if mode == "inventory":
        _inventory(root, files, pack)
    elif mode == "symbols":
        _symbols(root, files, pack)
    elif mode == "diff":
        _diff(root, files, pack, base)
    else:
        _evidence(root, files, pack, goal, budget_tokens)
    # Added after the mode ran because every mode replaces `omitted` whole
    # (errors-77dd5132). Ceiling: not narrowed by `paths`, so a scoped call can
    # report an unread directory outside its scope — over-reporting is the
    # direction that cannot pass for clean.
    if unlistable:
        pack.omitted["dirs_unlistable"] = len(unlistable)
        names = sorted(d.relative_to(root).as_posix() for d in unlistable)
        pack.notes.append(f"dirs_unlistable (subtree not read): {json.dumps(names)}")

    result = asdict(pack)
    result["verification"] = (
        "Coordinates only. Re-read the original source at these ranges before filing a finding."
    )
    return result


def self_test(root: Path) -> dict[str, Any]:
    """Known-positive control: prove the retriever still finds something known to exist.

    A retriever that silently returns nothing is indistinguishable from a
    repository with nothing in it, which is exactly the "clean result" failure
    the conventions forbid. Two controls run against this module — a symbol it
    is guaranteed to contain — and one against `root`, so an empty pack over the
    caller's own tree is reported as a broken retriever rather than a clean one.
    """
    own = Path(__file__)
    outline = symbols_of(own, own.read_text(encoding="utf-8"))
    here = build(root=own.parent, goal="build context pack", mode="evidence")
    there = build(root=root, goal="self test", mode="inventory")
    checks = [
        {"control": "symbols-of-self", "passed": any(n == "build" for n, _, _ in outline)},
        {"control": "evidence-returns-candidates", "passed": bool(here["candidates"])},
        {"control": "inventory-lists-root", "passed": bool(there["files"])},
    ]
    return {"passed": all(c["passed"] for c in checks), "checks": checks}


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="context-pack",
        description="Bounded repository context packs: coordinates and reasons, never file bodies.",
        epilog="Exit codes: 0 success, 1 runtime/IO error, 2 usage error.",
    )
    p.add_argument("--root", default=".", help="project root (default: cwd)")
    p.add_argument(
        "--goal", default="", help="what is being looked for; required for evidence mode"
    )
    p.add_argument("--mode", default="inventory", choices=MODES, help="acquisition level")
    p.add_argument("--budget-tokens", type=int, default=6000, help="estimated-token ceiling")
    p.add_argument("--paths", nargs="*", default=[], help="narrow to these path prefixes")
    p.add_argument("--changed-only", action="store_true", help="only files changed against --base")
    p.add_argument("--base", default="HEAD", help="diff base (default: HEAD)")
    p.add_argument("--self-test", action="store_true", help="run the known-positive controls")
    return p


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Structured JSON to stdout, diagnostics to stderr."""
    args = _parser().parse_args(argv)
    try:
        if args.self_test:
            result = self_test(Path(args.root))
            print(json.dumps(result, separators=(",", ":")))
            return 0 if result["passed"] else 1
        result = build(
            root=Path(args.root),
            goal=args.goal,
            mode=args.mode,
            budget_tokens=args.budget_tokens,
            paths=args.paths,
            changed_only=args.changed_only,
            base=args.base,
        )
    # Order matters: PackEnvironmentError subclasses PackError, so the
    # environment case must be caught first or it reports as a usage error and
    # tells an agent to fix arguments that were never wrong.
    except PackEnvironmentError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except PackError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
