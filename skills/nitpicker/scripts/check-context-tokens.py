#!/usr/bin/env python3
"""Report the size of what a session loads before it does any work.

Ships inside the nitpicker skill: stdlib-only, Python 3.11+, no uv required.

`check-agent-instructions.py` counts list items and imperative directives across
the always-loaded set and fails above a limit. That is a complexity budget, and
it is blind to size: ten terse directives rewritten as ten long paragraphs score
identically and cost several times as much. This tool measures the other half.

The payloads are measured separately:

    always-loaded   check-agent-instructions' `always_loaded_files` for Claude
                    Code and AGENTS.md: the root files, each rule without
                    `paths:` frontmatter, and every `@path.md` import they pull
                    in — read every turn whether or not the turn needs them.
    path-scoped     the rules with `paths:` frontmatter, loaded only when a
                    matching file is read.
    copilot-loaded  the same list for GitHub Copilot's files, which Claude Code
                    never reads.
    invocation      the router plus the always-loaded shared conventions plus
                    one command file — what a single `/nitpicker <cmd>` costs
                    before it has looked at any code.

**This tool does not gate, and the numbers it prints are estimates.** Token
counts are tokenizer-specific; four characters per token is close enough to
budget against and not close enough to fail a build on. Gating on an estimate
converts an approximation into a rule and then argues with contributors about a
number nobody can reproduce. Use it to see a delta between two commits: the
direction and the magnitude are reliable even where the absolute value is not.
`--baseline` takes a previous `--json` run and prints the change.

Exit codes: 0 always for a report, 1 on an I/O error, 2 on a usage error. There
is no failure exit for a large number, deliberately.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import TextIO

sys.path.insert(0, str(Path(__file__).resolve().parent))
# The four-characters-per-token estimate has one definition, in context_pack.
# This module carried an identical copy and validate-skill.py a drifted one, so
# a change to the ratio had to be made in several places (audit-c798015a).
# Every printed number carries the word "est"; the module docstring says why
# nothing gates on it.
from context_pack import estimate_tokens


def _load_sibling(stem: str) -> ModuleType:
    """Import a same-directory script whose filename contains a hyphen.

    `check-agent-instructions.py` owns the always-loaded set, and a hyphen cannot
    appear in an identifier, so a plain `import` cannot reach it. Loaded by path
    the way mcp_server.py's `_load_bundled` does, so check-ring-deps.py resolves
    the edge as intra-ring.
    """
    path = Path(__file__).resolve().parent / f"{stem}.py"
    spec = importlib.util.spec_from_file_location(stem.replace("-", "_"), path)
    if spec is None or spec.loader is None:  # pragma: no cover - packaging error
        raise ImportError(f"cannot load bundled script {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_agent_instructions = _load_sibling("check-agent-instructions")

# The harnesses whose files Claude Code reads, as `_HARNESSES` keys in
# check-agent-instructions. Which files each one means lives there, not here: a
# private list of names and a rules glob drifted from that table and never
# followed an `@path.md` import, so this report measured a fraction of what the
# budget gate charges (audit-13eb0777).
CLAUDE_HARNESSES = ("Claude Code", "cross-agent")
# Where one of these exists Claude Code reads it and not AGENTS.md, which then
# reaches a turn only through an `@AGENTS.md` import the walk already follows
# (instruction-budget.md). Rooting AGENTS.md anyway overstated the floor.
_CLAUDE_ROOT_FILES = ("CLAUDE.md", ".claude/CLAUDE.md")


def _claude_harnesses(root: Path) -> tuple[str, ...]:
    """`CLAUDE_HARNESSES`, less the cross-agent file once a CLAUDE.md is present."""
    if any((root / name).is_file() for name in _CLAUDE_ROOT_FILES):
        return ("Claude Code",)
    return CLAUDE_HARNESSES


# Another harness's per-turn files, reported as their own row. Claude Code never
# reads `.github/copilot-instructions.md`, so counting it in the set above
# inflated Claude's per-turn floor (audit-b761d1f4).
COPILOT_HARNESSES = ("GitHub Copilot",)


class UsageError(Exception):
    """A bad argument, reported at exit code 2."""


def _measure(path: Path, root: Path) -> dict:
    """One row: relative path, bytes, lines, estimated tokens.

    Decoded with `errors="replace"` rather than strictly. `UnicodeDecodeError`
    derives from `ValueError`, not `OSError`, so a strict decode escaped `main`'s
    handler and replaced the whole report with a traceback over one stray byte
    somewhere in the set. The question this tool answers is *how large*, and a
    replacement character answers it; the byte count comes from the raw bytes so
    it stays exact regardless.
    """
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    return {
        "path": path.relative_to(root).as_posix(),
        "bytes": len(raw),
        # Not `count("\n") + 1`, which overstated every newline-terminated
        # file by one (audit-029db16b).
        "lines": len(text.splitlines()),
        "est_tokens": estimate_tokens(text),
    }


def _loaded(root: Path, harnesses: tuple[str, ...]) -> list[dict]:
    """`always_loaded_files` for `harnesses`, measured; an import names its importer.

    Exactly check-agent-instructions' list, so both tools agree on what a turn
    carries: its roots, less the path-scoped files, plus the `@path.md` import
    closure, with one file under two names measured once (audit-e2afb050).
    """
    root = root.resolve()
    rows = []
    for path, importer in _agent_instructions.always_loaded_files(root, harnesses):
        row = _measure(path, root)
        if importer is not None:
            row["imported_by"] = importer.relative_to(root).as_posix()
        rows.append(row)
    return rows


def always_loaded(root: Path) -> list[dict]:
    """Every file Claude Code reads each turn, unscoped rules and imports included.

    A rule with `paths:` frontmatter loads only when a matching file is read, so
    counting it here overstated the per-turn floor, and the `--baseline` delta
    showed no saving when a rule was path-scoped — the remediation
    instruction-budget.md prescribes (audit-b761d1f4). Those rules are reported
    by `path_scoped` instead. An imported file loads with its importer, so it is
    here, carrying `imported_by` (audit-13eb0777).
    """
    return _loaded(root, _claude_harnesses(root))


def path_scoped(root: Path) -> list[dict]:
    """Claude Code's files that load only when a file matching their `paths:` is read."""
    root = root.resolve()
    files = _agent_instructions.path_scoped_files(root, _claude_harnesses(root))
    return [_measure(p, root) for p in files]


def copilot_loaded(root: Path) -> list[dict]:
    """GitHub Copilot's per-turn files: a separate harness's floor, not Claude's."""
    return _loaded(root, COPILOT_HARNESSES)


def _skill_dir(root: Path, skill: str) -> Path:
    for candidate in (root / "skills" / skill, root / ".claude" / "skills" / skill):
        if (candidate / "SKILL.md").is_file():
            return candidate
    raise UsageError(f"no SKILL.md for skill {skill!r} under {root}")


# Protocols whose trigger is a *command*, not an event inside a run: these load
# every time that command runs, so they are part of its floor. The rest of the
# protocol set is trigger-conditional — `_findings-store` on the first store
# operation, `_committing` before a commit, `_documentation` before a fix — and
# a run can finish without paying any of them.
#
# Keyed here rather than derived from `_conventions.md`'s trigger table because
# that table is prose. `tests/test_check_context_tokens.py` asserts the `audit`
# entry, so the mapping fails the build if the two drift.
_ALWAYS_FOR = {"audit": ("_audit-coverage.md",), "teach": ("_teach-formats.md",)}


def invocation(root: Path, skill: str, command: str) -> list[dict]:
    """What one `/<skill> <command>` loads before touching any repository code.

    The shared conventions are included because the router loads them
    unconditionally, and so is any protocol whose trigger is the command itself
    — `audit` loads `_audit-coverage.md` at run start, mandatorily, and `audit`
    is the default command. Excluding it on the grounds that protocols are
    conditional understated the default command's floor by roughly a fifth and
    credited this repo's own conventions split with a saving it does not take.

    Trigger-conditional protocols stay out: a run that files nothing and
    commits nothing pays for neither, so counting them would report a floor no
    invocation actually reaches.
    """
    skill_dir = _skill_dir(root, skill)
    paths = [skill_dir / "SKILL.md"]
    conventions = skill_dir / "commands" / "_conventions.md"
    if conventions.is_file():
        paths.append(conventions)
    for name in _ALWAYS_FOR.get(command, ()):
        protocol = skill_dir / "commands" / name
        if protocol.is_file():
            paths.append(protocol)
    target = skill_dir / "commands" / f"{command}.md"
    if not target.is_file():
        known = sorted(p.stem for p in (skill_dir / "commands").glob("*.md"))
        raise UsageError(f"no command {command!r} in {skill}; known: {', '.join(known)}")
    paths.append(target)
    return [_measure(p, root) for p in paths]


def report(root: Path, skill: str, command: str) -> dict:
    """Every payload plus its totals, in one JSON-serializable structure.

    `path_scoped` and `copilot_loaded` are their own sets rather than part of
    `always_loaded`, so moving a rule behind `paths:` shows as a drop in the
    per-turn total (audit-b761d1f4).
    """
    sets = {
        "always_loaded": always_loaded(root),
        "path_scoped": path_scoped(root),
        "copilot_loaded": copilot_loaded(root),
        "invocation": invocation(root, skill, command),
    }
    return {
        "root": root.name,
        "skill": skill,
        "command": command,
        "unit": "estimated tokens at 4 chars each; not a gate",
        "sets": {
            name: {
                "files": rows,
                "totals": {
                    "bytes": sum(r["bytes"] for r in rows),
                    "lines": sum(r["lines"] for r in rows),
                    "est_tokens": sum(r["est_tokens"] for r in rows),
                },
            }
            for name, rows in sets.items()
        },
    }


def _render_set(name: str, block: dict, out: TextIO) -> None:
    print(f"\n{name}  ({len(block['files'])} files)", file=out)
    for row in sorted(block["files"], key=lambda r: -r["est_tokens"]):
        via = f"  (imported by {row['imported_by']})" if "imported_by" in row else ""
        print(f"  {row['est_tokens']:>7,} est  {row['bytes']:>7,} B  {row['path']}{via}", file=out)
    totals = block["totals"]
    print(f"  {totals['est_tokens']:>7,} est  {totals['bytes']:>7,} B  TOTAL", file=out)


def render(data: dict, out: TextIO | None = None) -> None:
    """Human-readable form: one line per file, biggest first, then the total.

    `out` resolves at call time rather than defaulting to `sys.stdout` in the
    signature: a default binds the stream this module saw at import, so any
    caller that replaced `sys.stdout` afterwards — a test harness, a wrapper
    capturing output — gets nothing and no error.
    """
    stream: TextIO = out or sys.stdout
    print(f"Context payload — {data['skill']} / {data['command']}", file=stream)
    print(f"Unit: {data['unit']}", file=stream)
    for name, block in data["sets"].items():
        _render_set(name, block, stream)


def _delta(current: int, previous: int) -> str:
    if previous == 0:
        return "n/a"
    return f"{(current - previous) / previous:+.1%}"


def render_delta(data: dict, baseline: dict, out: TextIO | None = None) -> None:
    """The change against a previous `--json` run — the reading this tool is for.

    An absolute estimate is worth little; the same estimator applied to two
    commits cancels its own bias, so the delta is the number to act on.

    `out` resolves at call time; see `render` for why.
    """
    out = out or sys.stdout
    print(f"{'set':<16}{'baseline':>12}{'current':>12}{'delta':>10}", file=out)
    for name, block in data["sets"].items():
        before = baseline.get("sets", {}).get(name, {}).get("totals", {}).get("est_tokens", 0)
        after = block["totals"]["est_tokens"]
        print(f"{name:<16}{before:>12,}{after:>12,}{_delta(after, before):>10}", file=out)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="check-context-tokens",
        description="Report the estimated size of the always-loaded set and of one "
        "skill invocation. Reports only — never fails on a large number.",
        epilog="Exit codes: 0 report produced, 1 runtime/IO error, 2 usage error.",
    )
    p.add_argument("root", nargs="?", default=".", help="project root (default: cwd)")
    p.add_argument("--skill", default="nitpicker", help="skill to measure (default: nitpicker)")
    p.add_argument("--command", default="audit", help="command to measure (default: audit)")
    p.add_argument("--json", action="store_true", help="emit the report as JSON")
    p.add_argument("--baseline", help="a previous --json report; print the delta against it")
    return p


def _baseline(path: str) -> dict:
    """The report at `path`, as a previous `--json` run wrote it; a UsageError for all else."""
    held = Path(path).read_bytes()
    # A JSONDecodeError is only one ValueError: bytes that are no UTF-8 are another, and so
    # is a number of more than 4300 digits. The RecursionError is text nested too deep.
    try:
        baseline = json.loads(held.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise UsageError(f"--baseline is not valid JSON: {exc}") from exc
    # `[]` and `null` are JSON, and a truncated redirect or the wrong file produced those.
    if not isinstance(baseline, dict):
        raise UsageError(
            "--baseline must be a report object from a previous --json run. "
            f"Received a JSON {type(baseline).__name__}."
        )
    _check_sets(baseline.get("sets", {}))
    return baseline


def _check_sets(sets: object) -> None:
    """Refuse the `sets` of a baseline that `render_delta` could not walk.

    It takes `sets[name]["totals"]["est_tokens"]` and formats the number there. Parsing says
    nothing of either, so each level is checked here, where what fails is named at exit 2,
    rather than in the renderer, where it was a traceback at exit 1.
    """
    if not isinstance(sets, dict) or not all(
        isinstance(block, dict) and isinstance(block.get("totals", {}), dict)
        for block in sets.values()
    ):
        raise UsageError(
            "--baseline 'sets' must map each set name to a block with a "
            "'totals' object, as a previous --json run writes it."
        )
    counts = [block.get("totals", {}).get("est_tokens", 0) for block in sets.values()]
    if not all(type(count) is int and count >= 0 for count in counts):
        raise UsageError(
            "--baseline 'est_tokens' must be a whole number, 0 or more, in the 'totals' of "
            "every set, as a previous --json run writes it."
        )


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Report to stdout, diagnostics to stderr."""
    args = _parser().parse_args(argv)
    try:
        root = Path(args.root).resolve()
        if not root.is_dir():
            raise UsageError(f"not a directory: {args.root}")
        data = report(root, args.skill, args.command)
        # `is not None`, never truthiness — the same shape as `--grade` in
        # bench-recall.py. `--baseline` has no default, so it is None exactly
        # when omitted; `--baseline ""`, which is what an unset `$PREV` expands
        # to in `--baseline "$PREV"`, asked for a delta and would instead fall
        # through to the plain report. A caller watching the delta for a
        # regression would read that as "no change".
        if args.baseline is not None:
            render_delta(data, _baseline(args.baseline))
        elif args.json:
            print(json.dumps(data, separators=(",", ":")))
        else:
            render(data)
    except UsageError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
