#!/usr/bin/env python3
"""Check the agent instruction files a session always loads.

Usage:
    check-agent-instructions.py [<project_root>]

Defaults to cwd when no argument is given.

`check-rules-anatomy.py` audits one rule file at a time. This one audits the
*set* — every instruction file the detected harnesses load each turn — because
these defects only exist across files or against a whole-set budget:

    instruction_budget    every always-loaded file's directives, counted
                          together. A harness reserves roughly 50 instructions
                          for itself, so a config past ~150 is competing with it
                          for the same attention. No single file is at fault,
                          which is why no per-file check finds it. A file an
                          `@path.md` import pulls in counts with the set.
    root_file_length      a root instruction file past 200 lines (Medium) or
                          400 (High). The directive count is blind to length.
    position_risk         a critical rule titled in the middle 20-80% of a long
                          file. The top and bottom of a file survive; the middle
                          is where an instruction goes to be skimmed past.
    cross_file_duplicate  the same directive stated in two files. Whichever copy
                          gets edited, the other becomes a second, contradicting
                          source — and this repo already forbids the practice in
                          prose without checking it.
    dangling_import       an `@path.md` import whose target does not exist. The
                          harness skips it in silence, so the author reads their
                          own file, sees the rule referenced, and never learns it
                          was never loaded.
    circular_import       an import chain that returns to a file already on it.
                          The chain is cut at a depth limit rather than followed,
                          making what actually loads depend on the entry point.
    import_too_deep       a chain running past the hops the harness will follow.
                          The file at the end never arrives, and nothing reports
                          that it did not.

Outputs a JSON report to stdout, diagnostics to stderr.

Harnesses covered: Claude Code, Cursor, GitHub Copilot, Gemini CLI, Windsurf,
Cline, Zed, Aider, Continue, plus the cross-agent AGENTS.md. A repo answering to
several at once is normal and every file found counts against one budget — they
compete for the same window whichever agent reads them.

Exit codes: 0 = no High/Critical findings, 1 = High or Critical found, or an
explicitly supplied <project_root> that holds no agent instruction files,
2 = usage error (an unknown `-`-prefixed option, or more than one <project_root>).
"""

import importlib.util
import json
import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parent))
import md_fences


def _load_sibling(stem: str) -> ModuleType:
    """Import a same-directory script whose filename contains a hyphen.

    Loaded by path the way check-context-tokens.py and mcp_server.py load theirs,
    so check-ring-deps.py resolves the edge as intra-ring.
    """
    path = Path(__file__).resolve().parent / f"{stem}.py"
    spec = importlib.util.spec_from_file_location(stem.replace("-", "_"), path)
    if spec is None or spec.loader is None:  # pragma: no cover - packaging error
        raise ImportError(f"cannot load bundled script {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Rule frontmatter has one parser, check-rules-anatomy's, which validate-rules.py
# also imports. This module kept its own and the two disagreed on the same file
# — a trailing space on the closing fence, `paths: [""]` — so a rule the anatomy
# gate passed as path-scoped was charged to this budget, or the reverse
# (arch-da222f46).
_parse_frontmatter = _load_sibling("check-rules-anatomy")._parse_frontmatter

# Instruction surfaces per harness. This tool audits somebody else's repository,
# and which agent they run is not ours to assume: a set hardcoded to Claude Code
# answered "not an agent workspace" for Cursor, Copilot, Gemini, Windsurf, Cline
# and Zed alike — telling a user their agent config is not agent config.
#
# A pattern with no glob is a *root* file: one document read start to finish, so
# position within it is meaningful. A glob names a rules directory, where each
# file is its own unit and `check-rules-anatomy.py` is the per-file authority.
#
# Rules-directory globs recurse (`**`), matching that tool's `_iter_rules`: a
# one-level glob took a rule moved into a subdirectory out of the budget gate
# entirely (audit-9efa98a4). Ceiling: pathlib's `**` does not descend through a
# symlinked subdirectory, where `_iter_rules` does.
_HARNESSES: dict[str, tuple[str, ...]] = {
    "Claude Code": ("CLAUDE.md", ".claude/CLAUDE.md", ".claude/rules/**/*.md"),
    "Cursor": (".cursorrules", ".cursor/rules/**/*.mdc", ".cursor/rules/**/*.md"),
    "GitHub Copilot": (
        ".github/copilot-instructions.md",
        ".github/instructions/**/*.instructions.md",
    ),
    "Gemini CLI": ("GEMINI.md", ".gemini/GEMINI.md"),
    "Windsurf": (".windsurfrules", ".windsurf/rules/**/*.md"),
    "Cline": (".clinerules", ".clinerules/**/*.md"),
    "Zed": (".rules",),
    "Aider": ("CONVENTIONS.md",),
    "Continue": (".continuerules",),
    # AGENTS.md is the cross-agent convention rather than any one harness's, so
    # it is listed once here instead of repeated under every entry above.
    "cross-agent": ("AGENTS.md",),
}

_ROOT_FILES = frozenset(p for pats in _HARNESSES.values() for p in pats if "*" not in p)

# The harness's own instructions occupy part of the window before a repo's do.
# The budget below is the remainder, and the warn band starts where a config is
# consuming enough that the next addition is the one that costs something. The
# numbers are calibrated on Claude Code, whose reserved share is documented; for
# the other harnesses they are the best available estimate, not a measurement.
_BUDGET_ERROR = 150
_BUDGET_WARN = 100

# A rule *statement*, not a mention of one. Tested against the line with its
# markup stripped, so the directive has to be what the line opens with.
#
# Matching the word anywhere instead scores ordinary prose, and matching only a
# heading or a bolded lead-in scores nothing here: AGENTS.md states every rule as
# a plain bullet, so requiring decoration made the file structurally exempt from
# the check written for it. Position is about where a rule sits, so what matters
# is that the line *is* a rule — decoration is how a given file happens to spell
# that, and it varies by file and by harness.
_MARKUP_RE = re.compile(r"^(?:#{1,6}\s+|[-*+]\s+|\d+\.\s+|\*\*|__)+")
_CRITICAL_RE = re.compile(r"^(?:NEVER|Never|MUST|Must|Do not|DO NOT|Don't|Always|ALWAYS)\b")
_POSITION_BAND = (0.20, 0.80)
# 50 rather than a rounder number for a measured reason: AGENTS.md is 58 lines
# and holds the hit this check exists for — "Never read or modify anything under
# .claude/agents/" at 58% depth, a constraint backed by CODEOWNERS and a
# PreToolUse hook. A floor of 60 made the one file that needed checking exempt.
_POSITION_MIN_LINES = 50


def _is_rule_statement(stripped: str) -> bool:
    """True when the line opens with an unconditional directive, markup aside."""
    return bool(_CRITICAL_RE.match(_MARKUP_RE.sub("", stripped)))


# A directive: a list item, or a sentence opening with an imperative verb. Prose
# that merely mentions a rule is not one, which is why the verb set is closed
# rather than "any sentence".
_LIST_RE = re.compile(r"^([-*+]\s+|\d+\.\s+)")
_IMPERATIVE_RE = re.compile(
    r"^(Never|Always|Do not|Don't|Must|Use|Run|Keep|Add|Write|Prefer|Treat|Read|Check|Ensure)\b"
)

_TABLE_DELIM_RE = re.compile(r"^\|[\s:|-]+\|$")

_MIN_DUPLICATE_LEN = 40


def _content_lines(text: str, markup: bool = False):
    """Yield (lineno, stripped) for lines outside fenced code, tables and quotes.

    `markup=True` keeps table and blockquote lines, for the one caller that
    judges their content rather than treating the markup as decoration:
    dropping them here is what let a directive evade the budget by being
    reformatted into a table. The import and duplicate scans keep the default,
    where a tabulated example is noise.

    A fence is closed only by a run at least as long as its opener, matching
    `check-rules-anatomy.py`. Getting this wrong in the other direction — treating
    an unclosed fence as closed — would count every code sample as instructions.
    """
    lines = text.splitlines()
    # Leading YAML frontmatter is metadata, not instructions. Its `paths:` entries
    # are list items, so counting them scored every path-scoped rule file for the
    # scoping that exempts it — and any frontmatter list inflates the budget,
    # skews position depth, and makes two files declaring the same `paths:` look
    # like they duplicate a rule. Line numbers keep counting through it so a
    # finding still names the physical line. Where the frontmatter ends is the
    # shared parser's answer, not a second fence rule (arch-da222f46); an
    # unclosed block leaves the body the whole text, so nothing is skipped.
    _, body = _parse_frontmatter(text)
    start = len(lines) - len(body.splitlines())

    fence = ""
    for i, raw in enumerate(lines, 1):
        if i <= start:
            continue
        s = raw.strip()
        if fence:
            if md_fences.closes(s, fence):
                fence = ""
            continue
        opened = md_fences.opener(s)
        if opened:
            fence = opened
            continue
        if not s or (not markup and s.startswith(("|", ">"))):
            continue
        yield i, s


def _declares_globs(value: object) -> bool:
    """True when a parsed frontmatter value is a list holding a non-empty glob.

    A scalar is not a list (check-rules-anatomy reports it `paths_not_list`), and
    an empty string scopes nothing (it reports that `empty_glob`), so neither
    takes a rule out of the budget.
    """
    return isinstance(value, list) and any(str(g).strip() for g in value)


# Globs a Copilot `applyTo:` may use to mean "every file". A file applying to
# all of them is attached to every request, so its `applyTo:` scopes nothing.
_APPLY_TO_EVERYTHING = frozenset({"**", "**/*"})


def _harness_scoped(frontmatter: dict, rel: str) -> bool:
    """True when the harness that owns `rel` loads it only on a condition.

    Keyed on the harness pattern the file matched, because each harness spells
    conditional loading under its own key, and `paths:` alone covered Claude
    Code only (audit-72ab6817). A Copilot `.instructions.md` already scoped by
    `applyTo:`, or a Cursor `.mdc` with `alwaysApply: false`, was charged to the
    always-loaded total, and the remediation this tool prints could not clear a
    budget the author had in fact already met.

    - Copilot `.github/instructions/**/*.instructions.md`: a non-empty
      `applyTo:` naming anything narrower than every file.
    - Cursor `.cursor/rules/**/*.mdc`: `alwaysApply: false`.
    - Windsurf `.windsurf/rules/**/*.md`: a `trigger:` other than `always_on`.
    """
    if rel.startswith(".github/instructions/") and rel.endswith(".instructions.md"):
        apply_to = frontmatter.get("applyTo")
        # The comma-separated scalar is Copilot's documented form; a flow list
        # is accepted as the same set of globs.
        items = apply_to if isinstance(apply_to, list) else str(apply_to or "").split(",")
        globs = {g.strip().strip("\"'") for g in items} - {""}
        return bool(globs) and not globs & _APPLY_TO_EVERYTHING
    if rel.startswith(".cursor/rules/") and rel.endswith(".mdc"):
        return frontmatter.get("alwaysApply") == "false"
    if rel.startswith(".windsurf/rules/"):
        trigger = frontmatter.get("trigger")
        return isinstance(trigger, str) and bool(trigger) and trigger != "always_on"
    return False


def is_path_scoped(text: str, rel: str = "") -> bool:
    """True when leading frontmatter makes the file load only on a condition.

    Such a file loads only when a matching file is read, so it spends no
    always-loaded budget. Counting it did two things at once: it overstated the
    total for any project that had already path-scoped its rules, and it made
    the remediation this tool prints — move what is situational into a
    path-scoped rule file — unable to lower the number it was printed against.

    `paths:` is Claude Code's key and is honoured for any file. `rel`, the
    project-relative path, selects the other harnesses' keys (see
    `_harness_scoped`); omitted, only `paths:` is judged. Shared with
    check-context-tokens.py so both tools agree on what a turn carries
    (audit-b761d1f4).

    An empty `paths:`, or one whose only globs are empty strings, scopes nothing,
    so it does not qualify. Frontmatter that never closes is malformed and loads
    as plain text, so it scopes nothing either.
    """
    fm, _ = _parse_frontmatter(text)
    if not fm:
        return False
    return _declares_globs(fm.get("paths")) or _harness_scoped(fm, rel)


def _count_instructions(text: str) -> int:
    """Directives in one file, by the shape a reader would count them.

    Table cells and blockquotes are judged too, but a table cell only against
    the imperative verbs. Excluding both wholesale made the budget evadable by
    reformatting: 200 directives moved into a table counted zero and passed the
    gate the same 200 bullets blocked. Counting every table row instead would
    charge a reference table — counts-in-prose.md's "Instead of / Write" — as
    instruction load, which is the over-count the exclusion existed to prevent.
    Judging the first cell alone keeps both out.
    """
    n = 0
    header = False
    for _, s in _content_lines(text, markup=True):
        if s.startswith("#"):
            header = False
            continue
        if _TABLE_DELIM_RE.match(s):
            # The delimiter proves the row above named columns rather than directing.
            if header:
                n -= 1
            header = False
            continue
        if s.startswith("|"):
            cell = s.strip("|").split("|")[0].strip()
            header = bool(_IMPERATIVE_RE.match(cell))
            n += header
            continue
        header = False
        if s.startswith(">"):
            s = s.lstrip(">").strip()
        if _LIST_RE.match(s) or _IMPERATIVE_RE.match(s):
            n += 1
    return n


def detect(project_root: Path) -> dict[str, list[Path]]:
    """Harness name -> its instruction files present here, harnesses with none omitted.

    A repo can answer to several at once — an AGENTS.md beside a CLAUDE.md beside
    a .cursorrules is the normal shape of a team whose members use different
    agents, and every one of those files is loaded by the agent that reads it.
    """
    out: dict[str, list[Path]] = {}
    for harness, patterns in _HARNESSES.items():
        found = []
        for pattern in patterns:
            if "*" in pattern:
                found += sorted(p for p in project_root.glob(pattern) if p.is_file())
            elif (project_root / pattern).is_file():
                found.append(project_root / pattern)
        if found:
            out[harness] = found
    return out


def _co_loaded(a: set[str], b: set[str]) -> bool:
    """True when one session can hold both files, so a duplicate contradicts itself.

    Two files read by different agents never meet: `.github/copilot-instructions.md`
    exists precisely because Copilot does not read CLAUDE.md, so text repeated
    between them is a deliberate mirror rather than a second competing source.
    Reporting that as one context window holding two rules states something false,
    which is why the check asks this question before it grades. `AGENTS.md` is the
    exception in the other direction — near enough every agent reads it, so it
    co-loads with all of them.
    """
    return bool(a & b) or "cross-agent" in a | b


def _escape_label(p: Path, project_root: Path) -> str:
    """The symlink that carried the path out, not the file behind it.

    Naming the file would enumerate the linked directory's contents — a smaller
    disclosure than reading them, and still one this refusal exists to prevent.
    check-rules-anatomy.py reports the directory for the same reason.
    """
    rel = p.relative_to(project_root)
    cur = project_root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return cur.relative_to(project_root).as_posix()
    return rel.as_posix()


def _escaping(files: list[Path], contain: Path | None) -> list[Path]:
    """The files resolving outside `contain`; empty when no boundary was given.

    A path that cannot be resolved counts as escaping: an unreadable link is one
    this check cannot vouch for, and admitting it would make the boundary depend
    on the filesystem answering.
    """
    if contain is None:
        return []
    out = []
    for p in files:
        try:
            outside = not p.resolve().is_relative_to(contain)
        except OSError:
            outside = True
        if outside:
            out.append(p)
    return out


def _dedupe(paths: Iterable[Path]) -> tuple[list[Path], dict[Path, Path]]:
    """(kept, alias -> kept): one entry per file on disk, first spelling kept.

    Keyed on the resolved path, not the spelling. `ln -s AGENTS.md CLAUDE.md` is
    the common way to serve one file to every harness, and comparing spellings
    summed that one file's directives twice, failing a budget the real per-turn
    load met (audit-e2afb050). A spelling seen twice — two patterns matching
    one path — is the same entry, not an alias.

    `resolve()` is not guarded: every path here passed `detect`'s `is_file()`,
    which a symlink loop fails, and a non-strict resolve of an existing file
    does not raise.
    """
    kept: list[Path] = []
    aliases: dict[Path, Path] = {}
    first: dict[Path, Path] = {}
    for p in paths:
        real = p.resolve()
        if real not in first:
            first[real] = p
            kept.append(p)
        elif first[real] != p:
            aliases.setdefault(p, first[real])
    return kept, aliases


def loaded_files(project_root: Path) -> list[Path]:
    """The instruction files present in this project, one per file on disk, ordered."""
    return _dedupe(p for found in detect(project_root).values() for p in found)[0]


def always_loaded_files(
    project_root: Path, harnesses: Iterable[str] | None = None
) -> list[tuple[Path, Path | None]]:
    """(file, importer) for every file a turn carries; importer None for a root.

    The one answer to "what loads every turn": the harness files `detect` finds,
    less the conditionally loaded ones `is_path_scoped` excludes, plus the
    closure of their `@path.md` imports. check-context-tokens.py kept a private
    list of names and a rules glob, and never followed an import, so it measured
    a fraction of what this tool charges (audit-13eb0777). `check` charges the
    same set, which a test pins.

    `harnesses` narrows the set to those `_HARNESSES` keys, for a caller
    reporting one agent's floor; omitted, every harness counts, as `check` does.
    Paths are under the resolved `project_root`. There is no `contain` boundary:
    the caller that confines a root calls `check`.
    """
    root, files, scoped = _split(project_root, harnesses)
    roots = [f for f in files if f not in scoped]
    _, edges = _import_findings(root, files)
    imported = _imported_targets(edges, roots, files, root)
    out: list[tuple[Path, Path | None]] = [(p, None) for p in roots]
    out += imported.items()
    return out


def path_scoped_files(project_root: Path, harnesses: Iterable[str] | None = None) -> list[Path]:
    """The harness files that load only on a condition, under the same filter as
    `always_loaded_files` — the files its roots leave out."""
    _, files, scoped = _split(project_root, harnesses)
    return [f for f in files if f in scoped]


def _split(
    project_root: Path, harnesses: Iterable[str] | None
) -> tuple[Path, list[Path], set[Path]]:
    """(resolved root, deduplicated harness files, the path-scoped subset)."""
    root = project_root.resolve()
    found = detect(root)
    if harnesses is not None:
        wanted = set(harnesses)
        found = {h: fs for h, fs in found.items() if h in wanted}
    spellings = [p for fs in found.values() for p in fs]
    files, _ = _dedupe(spellings)
    always = _unconditional(spellings, root)
    return root, files, {f for f in files if f.resolve() not in always}


def _unconditional(spellings: Iterable[Path], root: Path) -> set[Path]:
    """The resolved files some spelling loads on every turn.

    Judged per spelling, before `_dedupe` keeps one: scope is read off the
    spelling's own path, so `AGENTS.md` linked to a Cursor `.mdc` with
    `alwaysApply: false` is scoped under the Cursor name and unconditional under
    its own. Judging only the kept spelling dropped the file from the budget
    whenever the Cursor name was detected first.
    """
    return {
        p.resolve()
        for p in spellings
        if not is_path_scoped(p.read_text(encoding="utf-8", errors="replace"), _rel_to(p, root))
    }


# An `@path.md` import. Harnesses that support imports pull the target in as
# though its text were pasted at that point, and a target that does not resolve
# is skipped in silence — the author reads their own instruction file, sees the
# rule referenced, and never learns it was never loaded.
#
# Requiring a `.md` suffix is what keeps this off ordinary prose: an email
# address, a scoped npm package (`@types/node`), a Python decorator and a handle
# all carry an `@` and none of them end in `.md`. Inline code spans are stripped
# first, so `@old-rules.md` quoted as an example of the syntax is not read as a
# live import.
_IMPORT_RE = re.compile(r"(?<![\w./-])@([\w~./-]+\.md)")
_CODE_SPAN_RE = re.compile(r"`[^`]*`")


def _imports(text: str) -> list[tuple[int, str]]:
    """(lineno, target) for each `@path.md` import outside code fences and spans."""
    out = []
    for lineno, s in _content_lines(text):
        for m in _IMPORT_RE.finditer(_CODE_SPAN_RE.sub("", s)):
            out.append((lineno, m.group(1)))
    return out


def _import_findings(
    project_root: Path, files: list[Path]
) -> tuple[list[dict], dict[Path, list[tuple[Path, int, str]]]]:
    """Imports that resolve to nothing, and import cycles; plus the edge map walked.

    The edge map is returned so `check` can charge each imported file to the
    budget. The walk found every target and discarded them after judging only
    dangling, cycle and depth, so directives moved behind an `@import` counted
    zero and passed the gate the same text blocked inline (audit-312999e8).

    Resolution is relative to the *importing* file's directory, which is how the
    harnesses that support this resolve it. A `~` path is left alone: it points
    outside the repository at the machine running the agent, so its presence here
    would say nothing about whether it resolves there.

    Every resolved target is confined to `project_root` before it is opened. The
    walk reads each imported file to follow its own imports, so an unconfined
    resolve makes this function an arbitrary-`.md` reader driven by repository
    content — which is attacker-controlled on any repo being audited.
    """
    findings: list[dict] = []
    edges: dict[Path, list[tuple[Path, int, str]]] = {}
    queue = list(files)
    visited: set[Path] = set()

    while queue:
        path = queue.pop()
        if path in visited or not path.is_file():
            continue
        visited.add(path)
        rel = _rel_to(path, project_root)
        edges[path] = []
        for lineno, target in _imports(path.read_text(encoding="utf-8", errors="replace")):
            if target.startswith("~"):
                continue
            # Not `Path.resolve`, which raises RuntimeError on a symlink loop before
            # Python 3.13: a loop is an import that does not resolve, reported below.
            resolved = Path(os.path.realpath(path.parent / target))
            # Containment first, before `is_file()` and before the read below.
            # `realpath` collapses `..` and follows symlinks, so this is the
            # earliest point the real target is known — and the last point
            # before it would be opened. Without it, `@../../outside.md` or an
            # absolute `@/etc/x.md` is read, its own imports are followed, and
            # its absolute path reaches a finding (`_rel_to` leaves an outside
            # path absolute by design). Through `np_check_agent_instructions`
            # that breaks the confinement the MCP server documents and hands the
            # caller the server's filesystem layout.
            if not resolved.is_relative_to(project_root):
                findings.append(
                    {
                        "severity": "High",
                        "code": "escaping_import",
                        "file": rel,
                        "detail": f"Line {lineno} imports @{target}, which resolves outside the "
                        f"project — not followed. The target is absent from any checkout but "
                        f"this machine, so every rule it holds is missing for everyone else",
                    }
                )
                continue
            if not resolved.is_file():
                findings.append(
                    {
                        "severity": "High",
                        "code": "dangling_import",
                        "file": rel,
                        "detail": f"Line {lineno} imports @{target}, which does not exist — "
                        f"the import is skipped in silence, so every rule the target "
                        f"holds is absent from the session that reads this file",
                    }
                )
                continue
            edges[path].append((resolved, lineno, target))
            # Imported files are instruction files too, and one of them importing
            # a missing target is the same defect one level down.
            queue.append(resolved)

    findings += _import_cycles(edges, project_root)
    findings += _import_depth(edges, files, project_root)
    return findings, edges


def _imported_targets(
    edges: dict[Path, list[tuple[Path, int, str]]],
    roots: list[Path],
    files: list[Path],
    project_root: Path,
) -> dict[Path, Path]:
    """Imported file -> the file importing it, for each target a session loads.

    Breadth-first from the always-loaded, non-scoped `roots`, so each target is
    reached at its shallowest depth and one past `_MAX_IMPORT_DEPTH` — which
    never arrives, and `_import_depth` already reports — is not charged. A file
    already in the scanned set `files` is never a target: it is counted, or
    excluded as scoped, as itself. A path-scoped target is neither charged nor
    followed, since what it imports loads only when it does.

    `files` is compared resolved, because targets are: a root file that is a
    symlink matched its own import target under neither spelling, and the file
    behind it was charged twice (audit-e2afb050).
    """
    seen = {f.resolve() for f in files}
    out: dict[Path, Path] = {}
    frontier = list(roots)
    for _depth in range(_MAX_IMPORT_DEPTH):
        nxt = []
        for node in frontier:
            for target, _lineno, _spelling in edges.get(node, []):
                if target in seen:
                    continue
                seen.add(target)
                text = target.read_text(encoding="utf-8", errors="replace")
                if is_path_scoped(text, _rel_to(target, project_root)):
                    continue
                out[target] = node
                nxt.append(target)
        frontier = nxt
    return out


# Claude Code follows an import chain five hops deep and stops. The sixth file
# is not reported as skipped — it simply never arrives, which is the same silence
# as a dangling target one step further out.
_MAX_IMPORT_DEPTH = 5


def _import_depth(
    edges: dict[Path, list[tuple[Path, int, str]]],
    roots: list[Path],
    project_root: Path,
) -> list[dict]:
    """One finding per chain that runs deeper than the harness will follow.

    Measured from a root file, because depth is only meaningful from where the
    walk actually begins: the same file sitting three hops down one chain and
    six down another is loaded in the first case and not in the second.
    """
    findings: list[dict] = []
    reported: set[Path] = set()

    def walk(node: Path, depth: int, path: tuple[Path, ...]) -> None:
        """Depth-first from a root, reporting the first file past the hop limit.

        `path` carries the chain so a finding can name how it got there, and so
        the walk stops on a repeat instead of recursing until the depth limit
        trips — otherwise every cycle would also report as too deep, and the two
        checks share this edge map.
        """
        if node in path:  # a cycle; _import_cycles owns that finding
            return
        if depth > _MAX_IMPORT_DEPTH and node not in reported:
            reported.add(node)
            chain = " → ".join(_rel_to(p, project_root) for p in (*path, node))
            findings.append(
                {
                    "severity": "Medium",
                    "code": "import_too_deep",
                    "file": _rel_to(node, project_root),
                    "detail": f"Reached at depth {depth}, past the {_MAX_IMPORT_DEPTH} hops the "
                    f"harness follows: {chain} — the file never arrives, and nothing "
                    f"reports that it did not",
                }
            )
            return
        for target, _lineno, _spelling in edges.get(node, []):
            walk(target, depth + 1, (*path, node))

    for root in roots:
        walk(root, 0, ())
    return findings


def _import_cycles(
    edges: dict[Path, list[tuple[Path, int, str]]], project_root: Path
) -> list[dict]:
    """One finding per import cycle, reported at the edge that closes it."""
    findings: list[dict] = []
    state: dict[Path, int] = {}  # 1 = on the current path, 2 = finished
    reported: set[tuple[Path, Path]] = set()

    def walk(node: Path) -> None:
        """Depth-first from `node`, reporting the edge that closes each cycle.

        `state` is the three-colour marking a cycle check needs: 1 while a node
        is on the current path, 2 once finished. Testing membership of the path
        rather than of `visited` is what distinguishes a cycle from a diamond,
        which is ordinary sharing and not a defect.
        """
        state[node] = 1
        for target, lineno, spelling in edges.get(node, []):
            if state.get(target) == 1:
                if (node, target) not in reported:
                    reported.add((node, target))
                    findings.append(
                        {
                            "severity": "Medium",
                            "code": "circular_import",
                            "file": _rel_to(node, project_root),
                            "detail": f"Line {lineno} imports @{spelling}, which imports its "
                            f"way back here — the chain is cut at a depth limit rather "
                            f"than followed, so what actually loads depends on where "
                            f"the walk started",
                        }
                    )
            elif target not in state:
                walk(target)
        state[node] = 2

    for node in edges:
        if node not in state:
            walk(node)
    return findings


_OUTSIDE_ROOT = "<outside project root>"


def _rel_to(path: Path, project_root: Path) -> str:
    """`path` as a project-relative posix string; a path outside the root is elided.

    The fallback used to return `str(path)`, which put the server's absolute
    filesystem path — and the account name in it — into a finding. The import
    walk no longer follows an escaping target, so nothing should reach it; it
    stays as a guard because a symlinked instruction file could still resolve
    outside, and a guard that leaks on the one path nobody predicted is worse
    than no guard. Eliding keeps the function total without re-opening the
    disclosure `np_check_agent_instructions` is confined to prevent.
    """
    try:
        return path.relative_to(project_root).as_posix()
    except ValueError:
        return _OUTSIDE_ROOT


def _scan_file(
    rel: str,
    text: str,
    owners: dict[str, set[str]],
    seen_lines: dict[str, list[tuple[str, int]]],
) -> list[dict]:
    """Per-line findings for one file; records its lines in `seen_lines` as it goes.

    `seen_lines` is shared across the whole set and mutated here: it keeps the
    first occurrence in *every* file that states a line, and each later copy in
    another file is the finding. Keeping only the first owner graded a third
    copy against that file alone, so a duplicate splitting one Cursor session's
    rule came out Low whenever CLAUDE.md held it first (audit-9cc56f15).
    """
    findings: list[dict] = []
    body_total = len(text.splitlines())
    # Position risk is judged on the root files only — the single documents an
    # agent reads start to finish. A rules *directory* belongs to
    # check-rules-anatomy.py, which scores it with a stricter opener rule suited
    # to that file shape. Two tools reporting the same file under different
    # definitions would disagree, and the author would have no way to tell which
    # answer was the contract.
    scored_for_position = rel in _ROOT_FILES

    for lineno, s in _content_lines(text):
        depth = lineno / body_total if body_total else 0
        if (
            scored_for_position
            and body_total >= _POSITION_MIN_LINES
            and _POSITION_BAND[0] <= depth <= _POSITION_BAND[1]
            and _is_rule_statement(s)
        ):
            findings.append(
                {
                    "severity": "Low",
                    "code": "position_risk",
                    "file": rel,
                    "detail": f'Line {lineno} ({round(depth * 100)}%): "{s[:70]}" — a '
                    f"critical rule titled mid-file is the one an agent skims past",
                }
            )
        if len(s) < _MIN_DUPLICATE_LEN or s.startswith("#"):
            continue
        holders = seen_lines.setdefault(s, [])
        others = [p for p in holders if p[0] != rel]
        if len(others) == len(holders):
            holders.append((rel, lineno))
        if others:
            co = [p for p in others if _co_loaded(owners.get(p[0], set()), owners.get(rel, set()))]
            together = bool(co)
            prior = (co or others)[0]
            findings.append(
                {
                    "severity": "Medium" if together else "Low",
                    "code": "cross_file_duplicate",
                    "file": rel,
                    "detail": f"Line {lineno} repeats {prior[0]}:{prior[1]} verbatim: "
                    f'"{s[:60]}" — '
                    + (
                        "two sources for one rule in a single session, and editing "
                        "either leaves the other contradicting it"
                        if together
                        else "a mirrored rule for a different agent; no session holds "
                        "both, but editing one silently leaves the other stale"
                    ),
                }
            )
    return findings


# A root file past these line counts is one an agent reads less of: Medium warns
# while there is room to move content out, and High blocks at the point the
# agent-rules audit already grades a root file High.
_LENGTH_WARN = 200
_LENGTH_ERROR = 400


def _length_findings(rel: str, text: str) -> list[dict]:
    """A `root_file_length` finding when a root instruction file runs long.

    The directive budget cannot see length: CLAUDE.md regrew to 439 lines while
    scoring 94 directives, under the warn threshold, after a manual audit had
    already cut it once (agent-hooks-9b47171a). Line count is mechanical, so
    this gate catches the regression the next commit instead of the next audit.
    Root files only — a rules-directory file is check-rules-anatomy.py's unit.
    """
    if rel not in _ROOT_FILES:
        return []
    lines = len(text.splitlines())
    if lines > _LENGTH_ERROR:
        severity, limit = "High", f"limit {_LENGTH_ERROR}"
    elif lines > _LENGTH_WARN:
        severity, limit = "Medium", f"warn above {_LENGTH_WARN}, limit {_LENGTH_ERROR}"
    else:
        return []
    return [
        {
            "severity": severity,
            "code": "root_file_length",
            "file": rel,
            "detail": f"{lines} lines ({limit}). A root instruction file is read start to "
            f"finish every session; move what is situational into a path-scoped rule "
            f"file or an on-demand skill.",
        }
    ]


def _alias_rows(aliases: dict[Path, Path], rows: list[dict], project_root: Path) -> list[dict]:
    """One `alias_of` row per second name for a file already in `rows`.

    Listed so the report accounts for every name found, and charged nothing: the
    directives are the kept file's, already counted (audit-e2afb050).
    """
    verdict = {r["file"]: r["path_scoped"] for r in rows}
    out = []
    for alias, kept in aliases.items():
        kept_rel = kept.relative_to(project_root).as_posix()
        out.append(
            {
                "file": alias.relative_to(project_root).as_posix(),
                "instructions": 0,
                "path_scoped": verdict[kept_rel],
                "alias_of": kept_rel,
            }
        )
    return out


def check(project_root: Path, contain: Path | None = None) -> tuple[dict, bool]:
    """The report for `project_root`, and whether it blocks; (report, blocking).

    Raises ValueError when the root holds no instruction file for any known
    harness — a repo with none is not one this check has anything to say about,
    and an empty clean report would present "nothing to check" as "nothing wrong".

    `contain` refuses an instruction file resolving outside it, mirroring
    check-rules-anatomy.py's parameter of the same name — these two scan the
    same directories, so a boundary only one of them enforces is bypassed by
    calling the other. Left None by the CLI, where a rules directory symlinked
    into a shared repo is a legitimate local layout; passed by the MCP server,
    where the caller is confined to one project and every file read is returned
    over the wire.
    """
    # Canonicalised once, here, because the import walk compares a resolved
    # target against this value. `resolve()` on one side and not the other made
    # `is_relative_to` compare a real path to a symlink or a relative one, so a
    # legitimate import under a symlinked or relative root was reported as
    # `escaping_import` — the containment check firing on the files it exists to
    # admit. Every path below is derived from this, so resolving at the entry
    # point is the only place it has to happen.
    project_root = project_root.resolve()
    harnesses = detect(project_root)
    # Containment is judged per spelling, before deduplication, so an escaping
    # link is reported even when an in-root name for the same file came first.
    escaping = _escaping(list(dict.fromkeys(p for fs in harnesses.values() for p in fs)), contain)
    if escaping:
        harnesses = {h: [f for f in fs if f not in escaping] for h, fs in harnesses.items()}
        harnesses = {h: fs for h, fs in harnesses.items() if fs}
    spellings = [p for fs in harnesses.values() for p in fs]
    files, aliases = _dedupe(spellings)
    always = _unconditional(spellings, project_root)
    if not files:
        raise ValueError(
            f"{project_root} holds no agent instruction file for any known harness "
            f"({', '.join(_HARNESSES)})"
        )

    # Which harnesses read each file, so a duplicate can be judged by whether one
    # session ever holds both copies.
    owners: dict[str, set[str]] = {}
    # An alias's readers are the kept file's readers too: it is one file.
    for harness, found in harnesses.items():
        for f in found:
            f = aliases.get(f, f)
            owners.setdefault(f.relative_to(project_root).as_posix(), set()).add(harness)

    findings: list[dict] = [
        {
            "severity": "High",
            "code": "symlink_escapes_root",
            # The resolved target is deliberately absent: naming it would
            # disclose the path this branch exists to refuse to read.
            "file": label,
            "detail": "Symlink resolves outside the project root — not read",
        }
        # One finding per link, not per file behind it.
        for label in dict.fromkeys(_escape_label(p, project_root) for p in escaping)
    ]
    per_file: list[dict] = []
    seen_lines: dict[str, list[tuple[str, int]]] = {}
    total = 0
    scoped_total = 0
    roots: list[Path] = []

    for path in files:
        rel = path.relative_to(project_root).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        count = _count_instructions(text)
        scoped = path.resolve() not in always
        # Scanned either way — a path-scoped file still loads, so a duplicate or
        # a buried directive in it is still a defect. Only the budget excludes
        # it, because the budget is about what every turn carries.
        if scoped:
            scoped_total += count
        else:
            total += count
            roots.append(path)
        per_file.append({"file": rel, "instructions": count, "path_scoped": scoped})
        findings += _scan_file(rel, text, owners, seen_lines)
        findings += _length_findings(rel, text)

    per_file += _alias_rows(aliases, per_file, project_root)

    import_findings, edges = _import_findings(project_root, files)
    findings += import_findings
    # An imported file loads with the file importing it, at launch, so its
    # directives are always-loaded ones (audit-312999e8).
    imported = _imported_targets(edges, roots, files, project_root)
    for target, importer in imported.items():
        count = _count_instructions(target.read_text(encoding="utf-8", errors="replace"))
        total += count
        per_file.append(
            {
                "file": _rel_to(target, project_root),
                "instructions": count,
                "path_scoped": False,
                "imported_by": _rel_to(importer, project_root),
            }
        )
    loaded = len(files) + len(imported)

    if total > _BUDGET_ERROR:
        findings.append(
            {
                "severity": "High",
                "code": "instruction_budget",
                "file": "(always-loaded set)",
                "detail": f"{total} instructions across {loaded} always-loaded files "
                f"(limit {_BUDGET_ERROR}). A harness reserves roughly 50 internally, so "
                f"this config competes with it. Move what is situational into a "
                f"path-scoped rule file or an on-demand skill.",
            }
        )
    elif total > _BUDGET_WARN:
        findings.append(
            {
                "severity": "Low",
                "code": "instruction_budget",
                "file": "(always-loaded set)",
                "detail": f"{total} instructions across {loaded} always-loaded files "
                f"(warn above {_BUDGET_WARN}, limit {_BUDGET_ERROR}).",
            }
        )

    blocking = any(f["severity"] in ("High", "Critical") for f in findings)
    report = {
        "project_root": str(project_root),
        "harnesses": sorted(harnesses),
        "files": per_file,
        "total_instructions": total,
        "path_scoped_instructions": scoped_total,
        "budget": {"warn": _BUDGET_WARN, "limit": _BUDGET_ERROR},
        "findings": findings,
        "summary": {
            # Every row of `files`: imported targets and alias rows included, so
            # the summary reconciles with the array it summarises. `len(files)`
            # counted the scanned roots only (audit-5d9a53b7).
            "files": len(per_file),
            "findings": len(findings),
            "blocking": blocking,
        },
    }
    return report, blocking


def main() -> None:
    """CLI entry point: parse argv, print the report, exit per the outcome.

    Thin by design — `check` holds the logic so an MCP tool runs the same code.
    What lives only here is the CLI contract: usage on stderr with exit 2, a
    misconfigured root on stderr with exit 1, and exit 1 on a blocking finding so
    CI fails on it.
    """
    # --help is how an agent learns this script's interface
    # (https://agentskills.io/skill-creation/using-scripts). Checked before the
    # argument is read as a path, or `--help` resolves as a project root.
    if "--help" in sys.argv[1:] or "-h" in sys.argv[1:]:
        print(__doc__)
        return
    # An unknown flag resolved as a root and exited 1, the blocking-finding code,
    # so a wrong invocation read as a failed audit (contract-c3333311).
    if len(sys.argv) > 2 or any(a.startswith("-") for a in sys.argv[1:]):
        print(
            "Usage: check-agent-instructions.py [<project_root>]. "
            f"Received: {' '.join(sys.argv[1:])}",
            file=sys.stderr,
        )
        sys.exit(2)

    project_root = Path(sys.argv[1]).resolve() if sys.argv[1:] else Path.cwd()
    try:
        report, blocking = check(project_root)
    except ValueError as e:
        print(f"ERROR  {e}", file=sys.stderr)
        sys.exit(1)
    except OSError as e:
        print(f"ERROR  cannot read agent instruction files: {e}", file=sys.stderr)
        sys.exit(1)

    print(json.dumps(report, indent=2))
    sys.exit(1 if blocking else 0)


if __name__ == "__main__":
    main()
