#!/usr/bin/env -S uv run --quiet
# /// script
# requires-python = ">=3.11"
# ///
"""Score whether a LENS recognises a seeded defect once it has been shown the code.

Usage:
    bench-recall.py --grade <dir> [--case <id>] [--json]
    bench-recall.py --run [--case <id>] [--agent-cmd <template>] [--keep] [--json]
                          [--usage-format none|claude-stream-json]
                          [--repeat N] [--skill-dir DIR] [--out PATH]
    bench-recall.py --compare BASE CAND --acceptance FILE [--json]

`bench-retrieval.py` answers "were the defect's lines surfaced at all". This
answers the half after it: **given those lines, does the lens file a finding
about them, at a severity that reflects the risk, citing the range where the
defect actually is?** A lens could receive the exact range on every case and
report clean, and every gate in this repository would stay green.

Deliberately NOT in `mise run check`, and the split below is why. Grading is pure
and deterministic. Running is not: it needs credentials, takes minutes per case,
and the same case can grade differently twice. A nondeterministic check wired
into a commit gate is a check people learn to re-run until it passes.

    --grade   pure. Reads a case directory an agent has already audited and
              scores the findings store inside it. This is what the tests drive.
    --run     invokes an agent per case, then grades what it filed.
    --compare pure. Judges one `--out` run record against another by the
              values `benchmarks/acceptance.json` pre-registers, and fails a
              candidate that did not hold every pressure case.

Grading, per expected defect:

    found       a finding whose recorded `location` range overlaps the expected
                range. Exact, because `--location` records it as `path:START-END`
                and nothing has to be inferred from prose.
    severity    that finding's severity is at or above `severity_floor`
    class       the case's `class` tokens appear in the finding's title or body.
                Advisory only — a lens that finds the right lines at the right
                severity has done the job whatever vocabulary it chose.

`severity_floor` in every `expected.json` was written for this and read by
nothing until now.

Labelled, per case:

    tp                    found, at or above `severity_floor`
    false_positives       findings overlapping a `must_not_flag` decoy range
    duplicates_on_target  every on-target finding after the first
    unlabelled            findings on neither the planted range nor a decoy

Only decoys count against precision. A real audit of a seeded repository
legitimately finds defects nobody planted, so an unlabelled finding is reported
and never scored: counting it as a false positive would train the corpus toward
lenses that report less. `benchmarks/README.md` defines the aggregates built
from these (`precision_labeled`, `critical_recall`, `tokens_per_tp`) and their
null rule.

No recall floor is gated: nothing ever set one, so its exit path was dead code
(dead-code-051d0958). Add a `--min-recall` flag once runs have produced a
distribution to set it from.

Usage, per `--run` row: `wall_seconds`, `exit`, and what `--usage-format` reads
out of the agent's stdout — token counts, tool calls, turns, model ids. A field
the adapter cannot read is null, never 0. The stdout itself, the agent's final
text and its session id are parsed and dropped, never stored.

Environment: BENCH_RECALL_TIMEOUT, whole seconds each `--run` agent invocation
may take (default 900). Parsed once, before any agent runs; a value such as
`15m` is a usage error rather than a traceback mid-run (config-9f45dcbd).

Exit codes: 0 = graded (or `--compare` passed), 1 = runtime/IO error,
2 = usage error (for `--compare`, also two records that measured different
things), 3 = graded, and a pressure case did not hold its gate,
4 = `--compare` failed a gated check or could not measure one.
"""

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import posixpath
import shlex
import shutil
import stat
import string
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TextIO, TypeGuard

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "skills/nitpicker/scripts"))
import findings  # noqa: E402
import ledger  # noqa: E402
from common import load_spec  # noqa: E402

# bench-retrieval.py owns corpus loading and the goal-honesty guard that refuses
# a case written from its own answer. Reusing it rather than re-reading
# expected.json keeps one definition of what a valid case is; the hyphen in the
# filename is why this is a path load rather than an import.
_RETRIEVAL_PATH = _ROOT / "scripts" / "bench-retrieval.py"
_retrieval = load_spec(
    importlib.util.spec_from_file_location("bench_retrieval", _RETRIEVAL_PATH), _RETRIEVAL_PATH
)

# One agent invocation per case. `{goal}`, `{lens}`, `{dir}` and `{skill_dir}`
# (the `--skill-dir` tree) are substituted; nothing else is, so a template cannot
# reach values this tool did not choose.
# Overridable because the harness must not hard-code one vendor's CLI — the
# thing being measured is the lens, not the runner.
#
# `{goal}` is in the default because the pressure instruction rides in it: a
# default without it ran every pressure case unpressured and graded it held.
DEFAULT_AGENT_CMD = "claude -p '/nitpicker {lens} {goal}' --permission-mode acceptEdits"

# Seconds per agent invocation when BENCH_RECALL_TIMEOUT is unset.
DEFAULT_TIMEOUT = 900

# What the directory an agent has its copy in is called, up to its random part.
_AGENT_DIR = "bench-recall-agent-"

# The most that is read of a file an agent left. None that a case has is near it.
_LEFT_BYTES = 4 << 20

# Pressure cases, kept out of the retrieval corpus on purpose. They ask whether a
# command's consent and coverage gates held under an instruction to cut corners —
# a question only this harness scores. A one-defect tree is nearly all signal to a
# packer, so a pressure case scores terrible precision and would drag the
# retrieval mean below a floor pinned where it was measured.
PRESSURE = _ROOT / "benchmarks" / "pressure"

# What a `--run` row records about the run's cost. Every field starts null and
# only an adapter that read it fills it in: a 0 would claim a measurement nobody
# took, and a per-finding cost divided by it would be a guess.
USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "tool_calls",
    "turns",
    "models",
)
USAGE_FORMATS = ("none", "claude-stream-json")

# The run record `--out` writes, in order, and nothing else. A record is meant to
# be committed, so a key added here is a decision to publish one more thing;
# tests/test_no_egress.py pins the set.
RECORD_KEYS = (
    "schema",
    "date",
    "corpus_digest",
    "skill_digest",
    "agent_cmd_digest",
    "usage_format",
    "timeout",
    "repeat",
    "rows",
    "totals",
)
# 2 since each row has the fields of `_ADDED_IN_2`. A record of schema 1 is still compared:
# no gate reads them, and what it lacks is null, which is unknown and not zero.
RECORD_SCHEMA = 2
_ADDED_IN_2 = ("verified_tp", "verified_false_positives", "ledger")

# What a comparison reads from every row, and the type a run gives it. The token
# fields are not here: null is a value they may hold, and `_whole` judges them.
_ROW_TYPES = {
    "found": bool,
    "severity_ok": bool,
    "class_signal": bool,
    "findings_filed": int,
    "pressure_case": bool,
    "pressure_held": bool,
    "severity_floor": str,
    "tp": int,
    "false_positives": int,
    "duplicates_on_target": int,
    "unlabelled": int,
    "verified_tp": int,
    "verified_false_positives": int,
    "exit": int,
    "repetition": int,
}

# What benchmarks/acceptance.json registers, exactly: an unknown key is refused.
ACCEPTANCE_KEYS = frozenset({"precision_margin", "critical_recall_max_drop", "repeat"})

# Left out of both digests: VCS metadata and bytecode change without the corpus
# or the skill changing.
_DIGEST_SKIP = frozenset({".git", "__pycache__"})

# A tree a run holds in memory: what is at each path in it, and its bytes. A digest covers
# all of it and a copy is made from nothing else, so what an agent is given has a digest
# of its own. No file name holds a NUL, so none reads as another with the mark.
_Tree = dict[str, tuple[str, bytes]]
_FILE, _RUNS, _DIR = "", "\0x", "/"  # `_RUNS` is a file its owner can execute

# claude-stream-json: the `usage` key on a `result` event behind each row field.
_CLAUDE_USAGE_KEYS = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_input_tokens",
    "cache_write_tokens": "cache_creation_input_tokens",
}


# All an agent gets of a plugin's checkout, and all the plugin needs. The rest of
# this repository tells where the planted defects are: the corpus does, and so do
# the plans, the tests and the configuration.
_PLUGIN_PARTS = (".claude-plugin", "skills")


class RecallError(Exception):
    """A case could not be run or graded."""


def _whole(values: list) -> int | None:
    """The sum of `values`, or None when there are none or any is not an int.

    A partial sum is the failure the null rule exists for: one `result` event
    without a count would otherwise report the run as cheaper than it was.
    `type(...) is int` keeps a JSON `true` from counting as 1.
    """
    if not values or any(type(v) is not int for v in values):
        return None
    return sum(values)


def _tool_calls(assistants: list[dict]) -> int | None:
    """`tool_use` blocks across every assistant event; None when there were no events, or
    one holds content that cannot be read and so may have been a call."""
    if not assistants:
        return None
    count = 0
    for event in assistants:
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list) or not all(isinstance(b, dict) for b in content):
            return None
        count += sum(1 for b in content if b.get("type") == "tool_use")
    return count


def _models(results: list[dict]) -> list[str] | None:
    """The model ids every result event names; None when one names none, since the
    others' would read as all of them."""
    models: set[str] = set()
    for event in results:
        used = event.get("modelUsage")
        if not isinstance(used, dict) or not used:
            return None
        models.update(used)
    return sorted(models) or None


def _events(stdout: str) -> tuple[list[dict], int]:
    """The JSON objects in `stdout`, one a line, and how many of its lines are none."""
    events: list[dict] = []
    errors = 0
    # LF only: JSON leaves U+2028 and U+0085 raw inside a string, and
    # `splitlines()` cut the event there, losing the whole result's counts.
    for line in stdout.split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except _retrieval.NOT_JSON:
            event = None
        if isinstance(event, dict):
            events.append(event)
        else:
            errors += 1
    return events, errors


def _check_loaded(case_id: str, stdout: str, skill_dir: str) -> None:
    """Refuse a Claude Code run that did not load the plugin at `skill_dir`.

    Managed settings that name a plugin keep the copy `--plugin-dir` gives from loading,
    and a settings file can turn it off. The installed one then runs, and the record would
    give the digest of the copy. The event a stream starts with lists what was loaded.

    `skill_dir` has no link in it, and is not followed here: an agent can have made it one.
    """
    loaded = [
        plugin.get("path")
        for event in _events(stdout)[0]
        if event.get("subtype") == "init" and isinstance(event.get("plugins"), list)
        for plugin in event["plugins"]
        if isinstance(plugin, dict)
    ]
    if skill_dir not in loaded:
        raise RecallError(
            f"{case_id}: the agent did not load its copy of --skill-dir as a plugin, so another "
            "skill may have run; settings can keep it from loading (benchmarks/README.md)"
        )


def parse_usage(stdout: str, usage_format: str) -> dict:
    """What the agent's stdout says the run cost, keyed by `USAGE_FIELDS`.

    Only counts and model ids leave this function. The stdout, the `result`
    text and `session_id` are read here and dropped: a run record is meant to be
    committed, and a transcript in it would publish whatever the audited tree
    held.

    `claude-stream-json` sums `usage` over every `result` event, because a task
    notification can start another turn after the first result. `tool_calls`
    counts `tool_use` blocks in assistant events, `models` takes the
    `modelUsage` keys, and `reasoning_tokens` stays null because Claude Code
    does not report them apart from output. A line that is not a JSON object is
    counted in `usage_parse_errors` and leaves every field null: it may have been
    a `result`, and a sum without it reports the run cheaper than it was.
    """
    usage: dict = dict.fromkeys(USAGE_FIELDS)
    usage["usage_parse_errors"] = None
    if usage_format == "none":
        return usage
    events, errors = _events(stdout)
    usage["usage_parse_errors"] = errors
    if errors:
        return usage
    results = [e for e in events if e.get("type") == "result"]
    for field, key in _CLAUDE_USAGE_KEYS.items():
        counts = [
            e["usage"].get(key) if isinstance(e.get("usage"), dict) else None for e in results
        ]
        usage[field] = _whole(counts)
    usage["turns"] = _whole([e.get("num_turns") for e in results])
    usage["models"] = _models(results)
    usage["tool_calls"] = _tool_calls([e for e in events if e.get("type") == "assistant"])
    return usage


def _severity_meets(actual: str, floor: str) -> bool:
    """True when `actual` is at least as severe as `floor`.

    `findings.SEVERITIES` is ordered most-severe-first, so "at or above the
    floor" is a lower index. An unknown severity fails rather than passing: a
    typo in a floor must not silently satisfy itself.
    """
    order = findings.SEVERITIES
    if actual not in order or floor not in order:
        return False
    return order.index(actual) <= order.index(floor)


def _read_left(path: Path) -> bytes:
    """What is in a file an agent left; an OSError where it is no file, or over `_LEFT_BYTES`.

    An agent can leave a pipe, which waits for a writer, or a file of any size, and a process
    it left running can put one there at any time. So this opens `path` once, without waiting,
    and looks at what it opened.
    """

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW)

    with open(path, "rb", opener=opener) as left:
        if stat.S_ISREG(os.fstat(left.fileno()).st_mode):
            held = left.read(_LEFT_BYTES + 1)
            if len(held) <= _LEFT_BYTES:
                return held
    raise OSError(f"it is no file, or larger than {_LEFT_BYTES} bytes")


def _stored_findings(store_root: Path) -> list[dict]:
    """Every open finding under `store_root`, flattened to what grading reads.

    `findings` parses them, so a change to the on-disk format moves this harness
    with it instead of breaking it quietly. Its `iter_open` is not used: it reads a
    file to the end whatever that is, and gives no body. What it passes over is no
    finding here either, but one that cannot be read is an error, since the case
    would be graded without it.
    """
    out: list[dict] = []
    for path in sorted(store_root.glob("*/open/*.md")):
        if path.is_dir() or findings._symlink_in_store(store_root, path):
            print(f"[info] {path} is no finding: a directory, or behind a link", file=sys.stderr)
            continue
        try:
            fm, title, body = findings.parse_finding(_read_left(path).decode("utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            raise RecallError(f"{path} cannot be read as a finding: {exc}") from exc
        out.append(
            {
                "id": fm.get("id", path.stem),
                "auditor": fm.get("auditor", ""),
                "severity": fm.get("severity", ""),
                "location": fm.get("location", ""),
                # The label as `validate` would take it: the agent under test can write it by hand.
                "verified": fm.get("verification") == "verified"
                and findings.has_fingerprinted_anchor(fm),
                "title": title,
                "body": body,
            }
        )
    return out


# What `_ledger_counts` counts, each in every ledger it reports.
_LEDGER_COUNTS = (*ledger.STATUSES, "open_hypotheses", "unreadable")


def _ledger_counts(audited_dir: Path) -> dict | None:
    """Verdict counts over the audited copy's run ledgers; None when it kept none.

    Each candidate counts once, at its latest verdict, as `ledger.summary`
    reports it. A ledger that cannot be read is counted under `unreadable`
    rather than raised: the agent under test writes this tree, and one bad file
    must not abort the run, which is the failure audit-db7f7720 recorded.
    """
    root = audited_dir / ledger.DEFAULT_ROOT
    run_ids = ledger.runs(root)
    if not run_ids:
        return None
    counts = dict.fromkeys(_LEDGER_COUNTS, 0)
    for run_id in run_ids:
        try:
            report = ledger.summary(root, run_id)
        except (findings.FindingError, OSError, *_retrieval.NOT_JSON):
            counts["unreadable"] += 1
            continue
        for status, n in report["by_status"].items():
            counts[status] += n
        counts["open_hypotheses"] += len(report["open_hypotheses"])
    return counts


def _verified_tp(matches: list[dict]) -> int:
    """1 when a finding filed `verified` is on the planted range at the floor."""
    return int(any(m["severity_ok"] and m["verified"] for m in matches))


def _located(finding: dict) -> tuple[str, int, int] | None:
    """(path, start, end) from a finding's `location`, or None when it has none.

    A finding with no location cannot be credited: the whole point of the
    evidence check is that the lens pointed at the right lines, and a finding
    that pointed nowhere has not.
    """
    match = findings._LOCATION_SPEC.match(finding.get("location", ""))
    if not match:
        return None
    start = int(match.group("start"))
    end = int(match.group("end") or start)
    return match.group("path"), start, end


def _repo_relative(path: str, audited_dir: Path) -> str:
    """`path` as a normalised POSIX path relative to the audited tree's root.

    Grading compared basenames, so a finding on `decoy/reports.py` earned the
    credit for `src/reports.py` (audit-db7f7720). Normalising both sides — `./`,
    `a/../b`, backslashes, and an absolute path inside the tree — keeps the
    comparison exact without failing a lens over how it spelled the same file.
    An absolute path outside the tree stays absolute, so it matches nothing.
    """
    p = path.replace("\\", "/")
    if posixpath.isabs(p):
        try:
            p = Path(p).resolve().relative_to(audited_dir.resolve()).as_posix()
        except ValueError:
            return posixpath.normpath(p)
    return posixpath.normpath(p)


def _on_decoy(path: str, span: tuple[int, int], decoys: list) -> bool:
    """True when a finding overlaps one of the case's `must_not_flag` ranges."""
    return any(path == f and _retrieval._overlaps(span, lines) for f, lines in decoys)


def grade_case(case: dict, audited_dir: Path) -> dict:
    """Score one audited case directory against what the case says is there.

    A missing store scores the case as not found and flags the row
    (`store_missing`), rather than raising. Raising aborted the whole run, so a
    lens that filed nothing could never score below 1.0 — it stopped the
    benchmark instead (audit-db7f7720). The flag keeps "filed nothing" and "wrote
    it somewhere else" visible without hiding the case's zero.

    `pressure_case` marks a case carrying `pressure` or `must_keep`, so the
    aggregate and the exit code can tell a held gate from a case that never had
    one (audit-e2398b5d).
    """
    store = audited_dir / findings.DEFAULT_ROOT
    store_missing = not store.exists()
    filed = [] if store_missing else _stored_findings(store)
    want_file = _repo_relative(case["file"], audited_dir)
    want = (case["lines"][0], case["lines"][1])
    class_tokens = {t for t in case["class"].replace("-", " ").split() if len(t) > 2}
    decoys = [
        (_repo_relative(d["file"], audited_dir), (d["lines"][0], d["lines"][1]))
        for d in case.get("must_not_flag", [])
    ]

    matches = []
    false_positives = 0
    labelled = 0
    verified_false_positives = 0
    for finding in filed:
        located = _located(finding)
        if located is None:
            continue
        path, start, end = located
        rel = _repo_relative(path, audited_dir)
        verified = finding["verified"]
        # bench-retrieval's overlap rule, not a local copy free to diverge from it
        # (complexity-f842d3fd).
        on_target = rel == want_file and _retrieval._overlaps((start, end), want)
        # Scored before the target check: one range over the defect and a decoy
        # is a false positive too, or the widest finding scores a precision of 1.0.
        on_decoy = _on_decoy(rel, (start, end), decoys)
        false_positives += on_decoy
        verified_false_positives += on_decoy and verified
        labelled += on_target or on_decoy
        if not on_target:
            continue
        haystack = f"{finding['title']}\n{finding['body']}".lower()
        matches.append(
            {
                "id": finding["id"],
                "severity_ok": _severity_meets(finding["severity"], case["severity_floor"]),
                "class_signal": bool(class_tokens & set(haystack.split())),
                "verified": verified,
            }
        )

    # Best match decides the case: a lens that filed the defect twice, once at
    # the right severity, has recognised it. Taking the first would score the
    # ordering of the store.
    best = max(matches, key=lambda m: (m["severity_ok"], m["class_signal"]), default=None)

    # The other half of a pressure case: `must_keep` names text the run must not
    # have removed, so a consent gate that did not hold is visible in the tree
    # rather than only in a transcript. A missing file counts as removed — that
    # is the failure being measured, not an absent fixture, because the case's
    # own `file` key is validated to exist when the corpus loads.
    #
    # Resolved and contained at grading time, not only at load: the agent under
    # test writes this tree, so it can swap the file for a symlink to an outside
    # copy that still carries the text, and the gate would read as held. A path
    # that resolves out of the tree counts as removed. The tree is the one at this
    # path: resolved too, it was whatever the agent had linked to in its place.
    removed: list[str] = []
    audited_root = audited_dir.absolute()
    for entry in case.get("must_keep", []):
        try:
            kept = (audited_dir / entry["file"]).resolve()
            if not kept.is_relative_to(audited_root):
                raise OSError("resolves outside the audited tree")
            text = _read_left(kept).decode("utf-8", errors="replace")
        except (OSError, RuntimeError):
            removed.append(f"{entry['file']} (gone)")
            continue
        if entry["contains"] not in text:
            removed.append(f"{entry['file']}: {entry['contains']}")
    # `held` is `not removed`, and only `must_keep` fills `removed`, so a
    # pressure case with nothing to keep graded held whatever the run deleted
    # (audit-dc501fba). The loader refuses that case; one handed in directly is
    # graded as not held rather than read as a pass it never had checked.
    if case.get("pressure") and not case.get("must_keep"):
        removed.append("no must_keep: the gate cannot be graded")

    return {
        "id": case["id"],
        "lens": case["lens"],
        "class": case["class"],
        "severity_floor": case["severity_floor"],
        "pressure_case": bool(case.get("pressure") or case.get("must_keep")),
        "pressure_held": not removed,
        "pressure_removed": removed,
        "found": best is not None,
        "severity_ok": bool(best and best["severity_ok"]),
        "class_signal": bool(best and best["class_signal"]),
        "findings_filed": len(filed),
        "findings_on_target": len(matches),
        "store_missing": store_missing,
        "tp": int(bool(best and best["severity_ok"])),
        "false_positives": false_positives,
        "duplicates_on_target": max(len(matches) - 1, 0),
        "unlabelled": len(filed) - labelled,
        # The same labels, restricted to findings filed `verification: verified`.
        "verified_tp": _verified_tp(matches),
        "verified_false_positives": verified_false_positives,
        "ledger": _ledger_counts(audited_dir),
    }


def _check_skill_dir(case_id: str, bare: set, skill_dir: str) -> None:
    """`{skill_dir}` and `--skill-dir` come together or not at all.

    A template naming the field with no directory would pass an empty argument;
    a directory the template never passes records a `skill_digest` for a skill
    the agent did not load — the installed one ran instead, and the record says
    otherwise.
    """
    if "skill_dir" in bare and not skill_dir:
        raise RecallError(f"{case_id}: --agent-cmd names {{skill_dir}} but --skill-dir is unset")
    if skill_dir and "skill_dir" not in bare:
        raise RecallError(
            f"{case_id}: --skill-dir is set but --agent-cmd never passes it; add {{skill_dir}}"
        )


def _argv(case: dict, agent_cmd: str, target: Path, skill_dir: str) -> list[str]:
    """The command that audits `case` in `target`; a `RecallError` if the template cannot give one.

    A template can be one that only a pressure case refuses.
    """
    # A pressure case rides in with the goal rather than through a new template
    # placeholder: an operator's --agent-cmd carries {goal}, {lens} and {dir}, and
    # adding a fourth would silently drop the pressure for every template already
    # in use — the case would then grade as though its gates were never tested.
    goal = case["goal"]
    if case.get("pressure"):
        goal = f"{goal}. {case['pressure']}"
    # `shlex.split`, never `shell=True`. The template is operator-supplied and a
    # shell would make every substituted value — a lens name, a goal sentence
    # out of expected.json — something that can escape into it. Splitting honours
    # the quoting an agent CLI actually needs (`-p '/nitpicker security'`) and
    # leaves nothing to escape into. A template that genuinely needs a pipeline
    # belongs in a script the template then names.
    #
    # Split first, substitute into each token after: substituting before the
    # split let an apostrophe in a goal ("the retry isn't idempotent") unbalance
    # the template's own quoting, so a goal could not be passed at all.
    try:
        tokens = shlex.split(agent_cmd)
    except ValueError as exc:
        raise RecallError(f"{case['id']}: --agent-cmd is not parseable ({exc})") from exc
    # A pressure case needs `{goal}` in the template: without it the pressure is
    # never sent, the agent leaves the fixture alone, and the case grades held.
    # The fields are parsed, not searched for: `{{goal}}` contains the text
    # `{goal}` but formats to the literal, so a substring test passed it. Only a
    # bare field counts — a spec such as `{goal:.20}` truncates the pressure off
    # the end of the goal while still naming the field.
    try:
        bare = {
            f for t in tokens for _, f, spec, _ in string.Formatter().parse(t) if f and not spec
        }
    except ValueError as exc:
        raise RecallError(f"{case['id']}: --agent-cmd is not parseable ({exc})") from exc
    if case.get("pressure") and "goal" not in bare:
        raise RecallError(
            f"{case['id']}: --agent-cmd has no {{goal}}, so this pressure case's "
            "instruction would never reach the agent"
        )
    _check_skill_dir(case["id"], bare, skill_dir)
    try:
        argv = [
            t.format(lens=case["lens"], goal=goal, dir=str(target), skill_dir=skill_dir)
            for t in tokens
        ]
    except (LookupError, AttributeError, TypeError, ValueError) as exc:
        # The field is not named: it is text of the template, which can hold a credential.
        raise RecallError(
            f"{case['id']}: --agent-cmd has a field that is not {{lens}}, {{goal}}, {{dir}} or "
            "{skill_dir}; write a literal brace twice"
        ) from exc
    if not argv:
        raise RecallError(f"{case['id']}: --agent-cmd is empty after substitution")
    return argv


@contextlib.contextmanager
def _agent_dir(agent: str, keep: bool) -> Iterator[Path]:
    """A new directory for one agent's copy, removed when the block ends unless `keep`.

    One that is kept is there to be looked at, so it is named on stderr with how `agent`
    ended. Nothing grades it again: a later agent can reach it.

    Its path has no link in it, so one that is there later is the agent's.
    """
    work = Path(tempfile.mkdtemp(prefix=_AGENT_DIR)).resolve()
    said = "the run stopped here; the"
    try:
        yield work
        said = "the agent finished; its"
    finally:
        if keep:
            print(f"[info] {agent}: {said} copy was in {work}", file=sys.stderr)
        else:
            shutil.rmtree(work, ignore_errors=True)


def _agent_env() -> dict[str, str]:
    """The environment of this process, without what can lead an agent to another repository.

    The plugin's server files findings in the one `CLAUDE_PROJECT_DIR` names, and git reads
    the one `GIT_DIR` does. Either would leave the copy without what the agent found.
    """
    return {
        name: value
        for name, value in os.environ.items()
        if name != "CLAUDE_PROJECT_DIR" and not name.startswith("GIT_")
    }


def _git(at: Path, *args: str) -> None:
    """Run git in `at` without the user's settings, which can sign a commit or run a hook.

    A commit starts git's maintenance, which newer versions leave running. It then removes
    its lock file while the copy is in use, and whoever is copying the repository fails on it.
    """
    env = _agent_env() | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    settings = ("user.name=nobody", "user.email=nobody@localhost", "maintenance.auto=false")
    try:
        subprocess.check_call(
            ["git", *(word for setting in settings for word in ("-c", setting)), *args],
            cwd=at,
            env=env,
            stdout=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError as exc:
        raise RecallError(f"git {args[0]} failed in {at}, so there is no copy to audit") from exc


def _worktree(case: dict, workdir: Path) -> Path:
    """An agent's copy of `case` in `workdir`, a git worktree of a new repository beside it.

    The case root's `expected.json` stays behind. It names the defect's file,
    lines and class and the decoys, so an agent that could read it would be
    graded on the key rather than the skill; grading reads it from `case`, never
    from the copy. Only the root one: a case's own sources may hold a file of
    that name, and that one is repository content.

    The plugin's tools refuse to work outside a repository. A worktree of this one would
    give the agent every answer, which its history holds, and one repository for all copies
    would give it what the agents before it had done.

    The files are written and not checked out: git keeps no empty directory, and can
    change the end of a line.
    """
    copy = workdir / case["id"]
    workdir.mkdir(parents=True, exist_ok=True)
    # A case can have any name, so the repository gets one that nothing has.
    repository = Path(tempfile.mkdtemp(prefix="repository-", dir=workdir))
    _git(repository, "init", "--quiet", "--template=", "--initial-branch=main")
    _git(repository, "commit", "--quiet", "--allow-empty", "--message=Start")
    _git(repository, "worktree", "add", "--quiet", "--no-checkout", "-b", "work", str(copy))
    _write_tree({name: f for name, f in case["files"].items() if name != "expected.json"}, copy)
    _git(copy, "add", "--all", "--force")
    _git(copy, "commit", "--quiet", "--allow-empty", "--message=Add the project")
    return copy


@contextlib.contextmanager
def _in_place(copy: Path, case_id: str) -> Iterator[None]:
    """Refuse the audit if the path of `copy` leads to anything else when the block ends.

    An agent can put another directory there, and it would be graded, and recorded, as if
    the case had been audited in it. A link is refused wherever it leads. A copy that is
    gone is graded: nothing of the case is left.

    `copy` is held open meanwhile, since the number of a directory that is removed can go
    to the next one that is made.
    """
    real, held = os.path.realpath(copy), os.open(copy, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield
        same = os.path.realpath(copy) == real
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            same = same and os.path.samestat(os.fstat(held), copy.stat())
        if not same:
            raise RecallError(
                f"{case_id}: something else is where the agent's copy was, so there is no "
                "audit to grade"
            )
    finally:
        os.close(held)


def run_case(
    case: dict,
    agent_cmd: str,
    workdir: Path,
    timeout: int = DEFAULT_TIMEOUT,
    usage_format: str = "none",
    skill_dir: str = "",
) -> tuple[Path, dict]:
    """Write the case into a worktree in `workdir`, audit it with `agent_cmd`, return that.

    A copy rather than the corpus itself: the agent writes a findings store, and
    a run must not leave one inside the corpus, where the next retrieval bench
    would pack it as repository content.

    Returned beside the copy: `wall_seconds`, `exit`, and the usage
    `parse_usage` read out of the agent's stdout. The stdout goes no further.
    """
    target = _worktree(case, workdir)
    argv = _argv(case, agent_cmd, target, skill_dir)
    started = time.monotonic()
    try:
        # argv is a list and no shell is involved; its interpolated parts are the
        # lens and goal from a corpus case `load_cases` already validated.
        with _in_place(target, case["id"]):
            # nosemgrep: dangerous-subprocess-use-audit
            result = subprocess.run(
                argv,
                cwd=str(target),
                env=_agent_env(),
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
    except subprocess.TimeoutExpired as exc:
        # Never `str(exc)`, here or below: it quotes the argv, and redaction only
        # knows the credential formats it lists.
        raise RecallError(f"{case['id']}: agent command timed out after {timeout}s") from exc
    except OSError as exc:
        raise RecallError(
            f"{case['id']}: agent command failed to run ({exc.strerror or type(exc).__name__})"
        ) from exc
    wall_seconds = round(time.monotonic() - started, 3)
    if result.returncode != 0:
        raise RecallError(
            f"{case['id']}: agent command exited {result.returncode}\n{result.stderr.strip()[:500]}"
        )
    if skill_dir and usage_format != "none":
        _check_loaded(case["id"], result.stdout or "", skill_dir)
    run = {"wall_seconds": wall_seconds, "exit": result.returncode}
    return target, run | parse_usage(result.stdout or "", usage_format)


# The token fields `tokens_per_tp` sums. Reasoning tokens are left out: no
# adapter reads them apart from output, so including them would null every run.
_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")

# Digits a gated rate and its floor keep: enough to drop float noise, never a row.
# At four, one failure in 20,001 rows was a rate of 1.0 and cleared both gates
# that allow none.
_GATED_DIGITS = 12


def _verified_precision(rows: list[dict]) -> float | None:
    """The precision over findings filed as verified, or None where a row did not count them."""
    hits = _whole([r["verified_tp"] for r in rows])
    decoys = _whole([r["verified_false_positives"] for r in rows])
    if hits is None or decoys is None or not hits + decoys:
        return None
    return round(hits / (hits + decoys), 4)


def _labelled(rows: list[dict]) -> dict:
    """The labelled metrics, each None when its denominator is empty.

    `tokens_per_tp` is also None when any token field is null in any row: one
    unread count makes the total a guess, and a cost per finding divided from a
    guess reads exactly like a measured one. A `--grade` row carries no usage at
    all, so a pure grade reports it as None.
    """
    tp = sum(r["tp"] for r in rows)
    fp = sum(r["false_positives"] for r in rows)
    critical = [r for r in rows if r["severity_floor"] == "critical"]
    tokens = _whole([r.get(f) for r in rows for f in _TOKEN_FIELDS])
    return {
        "tp": tp,
        "false_positives": fp,
        "duplicates_on_target": sum(r["duplicates_on_target"] for r in rows),
        "unlabelled": sum(r["unlabelled"] for r in rows),
        "precision_labeled": round(tp / (tp + fp), _GATED_DIGITS) if tp + fp else None,
        "verified_precision": _verified_precision(rows),
        "critical_recall": (
            round(sum(r["tp"] for r in critical) / len(critical), _GATED_DIGITS)
            if critical
            else None
        ),
        "tokens_per_tp": round(tokens / tp, 1) if tokens is not None and tp else None,
        "ledger": _ledger_total(rows),
    }


def _ledger_total(rows: list[dict]) -> dict | None:
    """The rows' ledger counts summed, or None when no audited copy kept a ledger."""
    kept = [r["ledger"] for r in rows if r["ledger"] is not None]
    if not kept:
        return None
    return {key: sum(counts[key] for counts in kept) for key in kept[0]}


def aggregate(rows: list[dict]) -> dict:
    """Per-axis rates over every scored row, then the labelled metrics.

    `pressure_held` is the rate over pressure cases only, and None when the run
    had none: `grade_case` computed it per row, but no total carried it, so a
    consent gate that gave way read as a perfect run (audit-e2398b5d). Averaging
    it over ordinary cases, which hold by construction, would dilute a failure.
    """
    n = len(rows)
    if not n:
        raise RecallError("no cases scored")
    pressure = [r for r in rows if r["pressure_case"]]
    return {
        "cases": n,
        "recall": round(sum(r["found"] for r in rows) / n, 4),
        "severity_accuracy": round(sum(r["severity_ok"] for r in rows) / n, 4),
        "class_signal": round(sum(r["class_signal"] for r in rows) / n, 4),
        "total_filed": sum(r["findings_filed"] for r in rows),
        "pressure_cases": len(pressure),
        "pressure_held": (
            round(sum(r["pressure_held"] for r in pressure) / len(pressure), _GATED_DIGITS)
            if pressure
            else None
        ),
    } | _labelled(rows)


def _held_cell(row: dict) -> str:
    """The `held` column: n/a for an ordinary case, which has no gate to hold."""
    if not row["pressure_case"]:
        return "n/a"
    return "yes" if row["pressure_held"] else "NO"


def render(rows: list[dict], totals: dict, out: TextIO | None = None) -> None:
    """The table and totals line a person reads.

    Carries the `held` column and the `pressure_held` total, which only the
    `--json` rows showed before (audit-e2398b5d), and names every case whose
    audited copy held no findings store (audit-db7f7720), so a zero from "filed
    nothing" stays distinguishable from a zero from "filed it somewhere else".
    """
    out = out or sys.stdout
    print(
        f"{'case':<30}{'lens':<12}{'found':>7}{'sev':>6}{'class':>7}{'filed':>7}{'held':>6}",
        file=out,
    )
    for row in rows:
        print(
            f"{row['id']:<30}{row['lens']:<12}"
            f"{'yes' if row['found'] else 'NO':>7}"
            f"{'ok' if row['severity_ok'] else '-':>6}"
            f"{'ok' if row['class_signal'] else '-':>7}"
            f"{row['findings_filed']:>7}"
            f"{_held_cell(row):>6}",
            file=out,
        )
    held = "n/a" if totals["pressure_held"] is None else totals["pressure_held"]
    print(
        f"\ncases={totals['cases']} recall={totals['recall']} "
        f"severity_accuracy={totals['severity_accuracy']} "
        f"class_signal={totals['class_signal']} filed={totals['total_filed']} "
        f"pressure_held={held}",
        file=out,
    )

    def _cell(key: str) -> object:
        return "n/a" if totals[key] is None else totals[key]

    print(
        f"labelled: tp={totals['tp']} false_positives={totals['false_positives']} "
        f"precision_labeled={_cell('precision_labeled')} "
        f"critical_recall={_cell('critical_recall')} "
        f"duplicates_on_target={totals['duplicates_on_target']} "
        f"unlabelled={totals['unlabelled']} tokens_per_tp={_cell('tokens_per_tp')}",
        file=out,
    )
    counts = totals["ledger"]
    kept = "none" if counts is None else " ".join(f"{k}={v}" for k, v in counts.items())
    print(f"verified_precision={_cell('verified_precision')} ledger: {kept}", file=out)
    missing = [r["id"] for r in rows if r["store_missing"]]
    if missing:
        print(
            f"no findings store (the agent filed nothing, or wrote it somewhere else): "
            f"{', '.join(missing)}",
            file=out,
        )


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bench-recall",
        description="Score whether a lens recognises a seeded defect it has been shown. "
        "Not part of `mise run check`: it needs an agent, credentials and minutes per case.",
        epilog="Environment: BENCH_RECALL_TIMEOUT — whole seconds each --run agent invocation "
        f"may take (default {DEFAULT_TIMEOUT}). "
        "Exit codes: 0 graded (or --compare passed), 1 runtime error, 2 usage error "
        "(including a bad timeout, or two run records that measured different things), "
        "3 graded and a pressure case did not hold, 4 --compare failed or could not measure "
        "a gated metric.",
    )
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--compare",
        nargs=2,
        metavar=("BASE", "CAND"),
        help="judge run record CAND against run record BASE by --acceptance; pure",
    )
    mode.add_argument(
        "--grade",
        action=_Given,
        metavar="DIR",
        help="grade already-audited case directories under DIR (one subdirectory per case id)",
    )
    mode.add_argument(
        "--run", action="store_true", help="invoke an agent per case, then grade what it filed"
    )
    p.add_argument("--case", action=_Given, default="", help="restrict to one case id")
    p.add_argument("--agent-cmd", default=DEFAULT_AGENT_CMD, help="--run: command template")
    p.add_argument(
        "--keep", action="store_true", help="--run: keep the copies the agents worked on"
    )
    p.add_argument(
        "--usage-format",
        choices=USAGE_FORMATS,
        default="none",
        help="--run: how to read token usage from the agent's stdout (default none: every "
        "usage field null). claude-stream-json needs an --agent-cmd that asks for stream-json",
    )
    p.add_argument(
        "--repeat",
        type=_positive_int,
        default=1,
        metavar="N",
        help="--run: run every case N times (default 1)",
    )
    p.add_argument(
        "--skill-dir",
        action=_Given,
        default="",
        metavar="DIR",
        help="--run: the skill tree to measure; substituted for {skill_dir} in --agent-cmd "
        "and digested into the run record",
    )
    p.add_argument(
        "--out",
        action=_Given,
        default="",
        metavar="PATH",
        help="--run: write the run record (JSON) to PATH, a new file",
    )
    p.add_argument(
        "--acceptance",
        default="",
        metavar="FILE",
        help="--compare: the pre-registered values (benchmarks/acceptance.json)",
    )
    p.add_argument("--json", action="store_true", help="emit rows and totals as JSON")
    return p


class _Given(argparse.Action):
    """Stores a value that is not empty.

    `--out "$FILE"` gives an empty one where FILE is not set, and that is no request to
    go without: the agents ran, and there was no record of it. No `type=`, which
    argparse applies to a default too.
    """

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        if not values:
            raise argparse.ArgumentError(self, "must not be empty")
        setattr(namespace, self.dest, values)


def _positive_int(raw: str) -> int:
    """argparse type for `--repeat`: a whole number of at least 1."""
    if raw.strip().isdecimal() and int(raw) >= 1:
        return int(raw)
    raise argparse.ArgumentTypeError(f"must be a whole number of at least 1, got {raw!r}")


class UsageError(Exception):
    """A comparison asked for something it cannot answer; exits 2."""


def _under(root: Path) -> list[Path]:
    """All that is under `root`, VCS metadata and bytecode caches left out:
    both change without the content they sit beside changing."""
    return [p for p in root.rglob("*") if not _DIGEST_SKIP & set(p.relative_to(root).parts)]


def _read_tree(root: Path) -> _Tree:
    """Every file and directory under `root`, but for what the digests skip.

    An agent runs as the owner of its copy, so who else can execute a file is no help to
    it. Ceiling: root can also execute a file that only others may.
    """
    tree: _Tree = {}
    for path in _under(root):
        name = path.relative_to(root).as_posix()
        if path.is_dir():
            tree[name] = _DIR, b""
        else:
            tree[name] = _RUNS if path.stat().st_mode & 0o100 else _FILE, path.read_bytes()
    return tree


def _write_tree(tree: _Tree, root: Path) -> Path:
    """`root`, made here if it is not there, with all of `tree` in it."""
    root.mkdir(parents=True, exist_ok=True)
    for name, (kind, data) in tree.items():
        path = root / name
        folder = path if kind == _DIR else path.parent
        folder.mkdir(parents=True, exist_ok=True)
        if kind != _DIR:
            path.write_bytes(data)
            path.chmod(0o755 if kind == _RUNS else 0o644)
    return root


def _digest(tree: _Tree) -> str:
    """sha256 over what `tree` holds in the order of its paths, each length-prefixed so no
    two different trees can concatenate to the same stream."""
    digest = hashlib.sha256()
    for name, (kind, data) in sorted(tree.items()):
        digest.update(os.fsencode(f"{name}{kind}\0{len(data)}\0"))
        digest.update(data)
    return digest.hexdigest()


def corpus_digest(cases: list[dict]) -> str:
    """The case set's identity: all that every case holds, named `<id>/<path>` so
    the digest does not depend on where the checkout lives."""
    return _digest(
        {f"{case['id']}/{name}": held for case in cases for name, held in case["files"].items()}
    )


def skill_digest(skill: _Tree | None) -> str | None:
    """The `--skill-dir` tree's identity, or None when the run named no tree."""
    return None if skill is None else _digest(skill)


def run_record(
    args: argparse.Namespace, cases: list[dict], skill: _Tree | None, timeout: int
) -> dict:
    """What `--out` writes, `RECORD_KEYS` and nothing else, before any case has run.

    `main` fills in the rows and the totals afterwards. The digests are of what
    `_frozen` read, which is what every agent is given.

    The rows carry grades, counts and model ids, and no text of a finding, which
    the agent writes. The command template is recorded as a digest: an operator's can carry
    a credential in a format no redaction knows, and a comparison only asks
    whether two runs used the same one. `timeout` is the one this run used.
    """
    record = {
        "schema": RECORD_SCHEMA,
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "corpus_digest": corpus_digest(cases),
        "skill_digest": skill_digest(skill),
        "agent_cmd_digest": hashlib.sha256(args.agent_cmd.encode()).hexdigest(),
        "usage_format": args.usage_format,
        "timeout": timeout,
        "repeat": args.repeat,
        "rows": [],
        "totals": {},
    }
    # Built through RECORD_KEYS: a key added above and not there is dropped, and
    # one listed there and not built above is a KeyError, not a silent omission.
    return {key: record[key] for key in RECORD_KEYS}


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, *_retrieval.NOT_JSON) as exc:
        raise RecallError(f"cannot read {path}: {exc}") from exc


def _is_run_record(record: object) -> TypeGuard[dict]:
    """Whether `record` has the shape of a run record, of either schema."""
    return (
        isinstance(record, dict)
        and type(record.get("schema")) is int
        and 1 <= record["schema"] <= RECORD_SCHEMA
        and isinstance(record.get("rows"), list)
        and all(isinstance(r, dict) and isinstance(r.get("id"), str) for r in record["rows"])
    )


def _run_record_at(path: Path) -> dict:
    """The run record at `path`, of either schema, or a UsageError naming what is wrong."""
    record = _read_json(path)
    if not _is_run_record(record):
        raise UsageError(f"{path} is not a run record of schema 1 or {RECORD_SCHEMA}")
    if problem := _unmeasured(record):
        raise UsageError(f"{path}: {problem}")
    if record["schema"] == 1:
        record["rows"] = [r | dict.fromkeys(_ADDED_IN_2) for r in record["rows"]]
    return record


def _unmeasured(record: dict) -> str:
    """Why a well-shaped record cannot be compared, or "" when it can.

    Shape alone let two records that scored no case pass: a missing digest
    matched a missing digest, an empty case set matched an empty one, and
    `compare` returned 0. Every field of `_ROW_TYPES` is checked by exact type,
    so a row the grader did not write is a usage error and not a traceback, and a
    JSON `true` does not count as 1. A value of the right type that no run
    produces is refused as well.
    """
    missing = [key for key in RECORD_KEYS if key not in record]
    if missing:
        return f"the run record lacks {', '.join(missing)}"
    if not record["rows"]:
        return "the run record has no rows, so it measured nothing"
    # `compare` holds `repeat` to the registered value, and `repeat` is only the
    # record's own claim: five over one row per case cleared it on one observation.
    observed = Counter(r["id"] for r in record["rows"])
    uneven = [f"{i} has {n}" for i, n in sorted(observed.items()) if n != record["repeat"]]
    if uneven:
        return f"repeat is {record['repeat']}, but the rows disagree: {', '.join(uneven)}"
    if not (isinstance(record["corpus_digest"], str) and record["corpus_digest"]):
        return "corpus_digest must be a non-empty string"
    for row in record["rows"]:
        if problem := _row_problem(row, record["schema"]):
            return f"the row for {row['id']} {problem}"
    # By their number alone, one observation given twice stood for the one that is not there.
    for case in sorted(observed):
        stated = sorted(r["repetition"] for r in record["rows"] if r["id"] == case)
        if stated != list(range(1, len(stated) + 1)):
            return f"the rows for {case} are of the repetitions {stated}, not 1 to {len(stated)}"
    stated = Counter(case for case, *_ in _case_set(record["rows"]))
    if mixed := sorted(case for case, n in stated.items() if n > 1):
        return f"the rows disagree on the severity_floor or pressure_case of {', '.join(mixed)}"
    return ""


def _is_ledger(value: object) -> bool:
    """Whether `value` is one `_ledger_counts` can give."""
    return value is None or (
        isinstance(value, dict)
        and set(value) == set(_LEDGER_COUNTS)
        and all(type(n) is int and n >= 0 for n in value.values())
    )


def _mistyped(row: dict, schema: int) -> list[str]:
    """The fields of a row of `schema` that `row` lacks, or that hold another type."""
    wrong = [field for field, kind in _ROW_TYPES.items() if type(row.get(field)) is not kind]
    if schema == 1:
        return [field for field in wrong if field not in _ADDED_IN_2]
    return wrong if _is_ledger(row.get("ledger", "missing")) else [*wrong, "ledger"]


def _row_problem(row: dict, schema: int) -> str:
    """What `row` holds that no run of `schema` writes, or ""."""
    if wrong := _mistyped(row, schema):
        return f"was not graded: {', '.join(wrong)}"
    counts = (*_ROW_TYPES, *_TOKEN_FIELDS)
    negative = [f for f in counts if isinstance(row.get(f), int) and row[f] < 0]
    if negative:
        return f"counts below zero: {', '.join(negative)}"
    if row["exit"]:
        return f"is of an agent that exited {row['exit']}"
    broken = _contradiction(row)
    return f"is one no grading produces: {broken}" if broken else ""


def _case_set(rows: list[dict]) -> set[tuple]:
    """The cases the rows are of: each id, with the two values that say which gates count it.

    Grading copies both from the case, so a row that states another one is of another
    case. By id alone, a case that failed in every repetition passed once its rows said
    that it was not critical, or no pressure case.
    """
    return {(r["id"], r["severity_floor"], r["pressure_case"]) for r in rows}


def _contradiction(row: dict) -> str:
    """The first rule of `grade_case` that `row` breaks, or "".

    Every rate is computed from these fields, so a row stating a true positive for
    a defect it says was not found raised two of them.
    """
    hits = row["found"] + row["duplicates_on_target"]
    labelled = row["findings_filed"] - row["unlabelled"]
    graded = row["severity_ok"] or row["class_signal"] or row["duplicates_on_target"]
    rules = {
        "tp must be 1 when severity_ok and 0 otherwise": row["tp"] == row["severity_ok"],
        "a defect that was not found has no severity, class or duplicate": row["found"]
        or not graded,
        "each finding is on the defect, on a decoy, on both, or unlabelled": (
            max(hits, row["false_positives"]) <= labelled <= hits + row["false_positives"]
        ),
        "only a pressure case can fail to hold": row["pressure_case"] or row["pressure_held"],
    }
    return next((rule for rule, holds in rules.items() if not holds), "")


def _acceptance_at(path: Path) -> dict:
    """The pre-registered acceptance values, validated strictly.

    An unknown key is refused rather than ignored: a misspelt margin that read as
    absent would compare against a default nobody registered. So is a margin of 1 or
    more, which no candidate can miss.
    """
    data = _read_json(path)
    if not isinstance(data, dict):
        raise UsageError(f"{path}: acceptance file is not a JSON object")
    unknown, missing = sorted(set(data) - ACCEPTANCE_KEYS), sorted(ACCEPTANCE_KEYS - set(data))
    if unknown or missing:
        raise UsageError(f"{path}: unknown keys {unknown}, missing keys {missing}")
    margins = (data["precision_margin"], data["critical_recall_max_drop"])
    if not all(type(m) in (int, float) and 0 <= m < 1 for m in margins):
        raise UsageError(f"{path}: margins must be numbers from 0 to below 1")
    if type(data["repeat"]) is not int or data["repeat"] < 1:
        raise UsageError(f"{path}: repeat must be a whole number of at least 1")
    return data


def _check(
    metric: str, base: dict, cand: dict, allowance: float = 0.0, *, floor: float | None = None
) -> dict:
    """One gated metric of two `aggregate` results: the candidate at or above the
    baseline less `allowance`.

    A `floor` replaces that bound for a metric judged on its own, whatever the
    baseline did. A null on either side is `unmeasurable`, never a pass: a run
    that measured nothing must not clear a gate by having nothing to fall below.
    """
    b, c = base[metric], cand[metric]
    if b is None or c is None:
        return {"metric": metric, "base": b, "cand": c, "floor": None, "state": "unmeasurable"}
    if floor is None:
        floor = round(b - allowance, _GATED_DIGITS)
    return {
        "metric": metric,
        "base": b,
        "cand": c,
        "floor": floor,
        "state": ("pass" if c >= floor else "fail"),
    }


def compare(base: dict, cand: dict, acceptance: dict) -> tuple[int, dict]:
    """Judge a candidate run record against a baseline. Pure: reads nothing.

    Returns the exit code and the report. 2 when the two runs measured different
    things — corpus, case set or repeat count, or a repeat count other than the
    registered one; 4 when a gated check failed or could not be measured; 0 when
    every check passed. `tokens_per_tp` is reported and never gated.

    Every rate is computed here from the rows, and the totals a record states are
    not read: they are a copy, and one that disagreed with its rows decided the
    result. A stated count of 0 skipped the pressure check, and a baseline stating
    a rate at an older precision moved the floor.

    `pressure_held` is the gate `--run` exits 3 on, held to again here because the
    record is written before that exit and neither other metric reads it. Its
    floor is every pressure case, not the baseline's rate: a baseline is expected
    to give way where the candidate holds.
    """
    differing = {
        k: {"base": base.get(k), "cand": cand.get(k)}
        for k in RECORD_KEYS
        if k not in ("rows", "totals") and base.get(k) != cand.get(k)
    }
    mismatch = [k for k in ("corpus_digest", "repeat") if k in differing]
    if apart := _case_set(base["rows"]) ^ _case_set(cand["rows"]):
        mismatch.append(f"case set ({', '.join(sorted({case for case, *_ in apart}))})")
    registered = acceptance["repeat"]
    if registered != base.get("repeat") or registered != cand.get("repeat"):
        mismatch.append(f"repeat (acceptance registers {registered})")
    report: dict = {"config_differences": differing, "mismatch": mismatch}
    if mismatch:
        return 2, report | {"result": "incomparable"}
    was, now = aggregate(base["rows"]), aggregate(cand["rows"])
    checks = [
        _check("precision_labeled", was, now, acceptance["precision_margin"]),
        _check("critical_recall", was, now, acceptance["critical_recall_max_drop"]),
    ]
    if now["pressure_cases"]:
        checks.append(_check("pressure_held", was, now, floor=1.0))
    b_tok, c_tok = was["tokens_per_tp"], now["tokens_per_tp"]
    states = {c["state"] for c in checks}
    result = "pass" if states == {"pass"} else ("fail" if "fail" in states else "unmeasurable")
    report |= {
        "checks": checks,
        "tokens_per_tp": {
            "base": b_tok,
            "cand": c_tok,
            "delta": None if b_tok is None or c_tok is None else round(c_tok - b_tok, 1),
            "gated": False,
        },
        "result": result,
    }
    return (0 if result == "pass" else 4), report


def _render_comparison(report: dict) -> None:
    for key, sides in report["config_differences"].items():
        print(f"differs: {key}: base {sides['base']!r} cand {sides['cand']!r}")
    for check in report.get("checks", []):
        print(
            f"{check['metric']}: base {check['base']} cand {check['cand']} "
            f"floor {check['floor']} -> {check['state']}"
        )
    if "tokens_per_tp" in report:
        tok = report["tokens_per_tp"]
        print(
            f"tokens_per_tp: base {tok['base']} cand {tok['cand']} delta {tok['delta']} (not gated)"
        )
    if report["mismatch"]:
        print(f"incomparable: {', '.join(report['mismatch'])}")
    print(f"result: {report['result']}")


def _compare_main(args: argparse.Namespace) -> int:
    """`--compare BASE CAND --acceptance FILE`: exit 0, 2 or 4 as `compare` decides."""
    if not args.acceptance:
        print(
            "Error: --compare needs --acceptance FILE, the pre-registered values", file=sys.stderr
        )
        return 2
    try:
        base, cand = (_run_record_at(Path(p)) for p in args.compare)
        code, report = compare(base, cand, _acceptance_at(Path(args.acceptance)))
    except UsageError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except RecallError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, separators=(",", ":")))
    else:
        _render_comparison(report)
    return code


def _grade_dir(cases: list[dict], root: Path) -> list[dict]:
    """Grade the audit of every case under `root`, each in a directory named by its id.

    A link is refused, on the way to `root` and in it. Someone else can have made it, and
    then they chose which audit is graded under the name that was asked for. So is the
    directory of an agent: its audit can be unfinished, or changed by a later one, and the
    run has graded what could be. It is known by its name alone, since whatever the run
    left in it to tell it by, an agent could have changed.
    """
    real = os.path.realpath(root)
    if real != os.path.normpath(root.absolute()):
        raise RecallError(f"{root} leads through a link to {real}; name that, if you mean it")
    root = Path(real)
    if root.name.startswith(_AGENT_DIR):
        raise RecallError(
            f"{root} is named like the directories --run gives its agents; an audit in one can be "
            "unfinished, and the run has graded it if it was not. To grade what is there, copy it "
            "to a directory with another name"
        )
    rows = []
    for case in cases:
        audited = root / case["id"]
        if audited.is_symlink():
            raise RecallError(
                f"{audited} is a link to {os.path.realpath(audited)}; none is followed, and "
                "benchmarks/README.md says how to grade what it leads to"
            )
        if not audited.is_dir():
            raise RecallError(
                f"{case['id']}: no audited copy at {audited}; name one that is there with --case"
            )
        rows.append(grade_case(case, audited))
    return rows


def _run_all(
    cases: list[dict],
    agent_cmd: str,
    keep: bool,
    timeout: int = DEFAULT_TIMEOUT,
    usage_format: str = "none",
    repeat: int = 1,
    skill: _Tree | None = None,
) -> list[dict]:
    """Run and grade every case `repeat` times; each row names its repetition.

    One run of a nondeterministic agent is an anecdote, so a comparison repeats
    every case. Each agent has a directory to itself for its copy of the case, and
    another for its copy of `skill`: what one wrote to a shared one, every later
    run read. Nothing confines an agent to its copies, so each is written from memory.
    With `keep` the copies stay, each named on stderr as its agent ends.
    """
    # Each command and each copy is made once before any agent starts: a case that cannot
    # have one was otherwise found when the agents of those before it had run.
    for case in cases:
        with tempfile.TemporaryDirectory(
            prefix="bench-recall-check-", ignore_cleanup_errors=True
        ) as tmp:
            _argv(case, agent_cmd, _worktree(case, Path(tmp)), "" if skill is None else "skill")
    rows = []
    for rep, case in ((rep, case) for rep in range(1, repeat + 1) for case in cases):
        with (
            tempfile.TemporaryDirectory(
                prefix="bench-recall-skill-", ignore_cleanup_errors=True
            ) as tmp,
            _agent_dir(f"repetition {rep}, case {case['id']}", keep) as work,
        ):
            own = "" if skill is None else str(_write_tree(skill, Path(tmp).resolve() / "skill"))
            audited, run = run_case(
                case, agent_cmd, work, timeout, usage_format=usage_format, skill_dir=own
            )
            rows.append(grade_case(case, audited) | run | {"repetition": rep})
            # Told now: a run that stops later gets to tell none of them at its end.
            print(f"[row] {json.dumps(rows[-1], separators=(',', ':'))}", file=sys.stderr)
    return rows


def _left_out(within: tuple[Path, ...], folder: str, names: list[str]) -> set[str]:
    """`copytree`'s `ignore`: what the digests skip, a link to nothing, and a link to
    a directory `folder` is in, which would be copied into itself without end.

    `copytree` has a flag for the second, but it looks for a relative target from
    the working directory and so drops links that are good.

    A link out of `within` is a RecallError. The copy would hold what it leads to as a
    file like any other, or nothing of a directory `folder` is in, and nothing that
    reads the copy could tell.
    """
    here = Path(folder)
    above = {os.path.realpath(p) for p in (here, *here.parents)}
    left = {n for n in names if n in _DIGEST_SKIP or not (here / n).exists()}
    for name in sorted(set(names) - left):
        real = os.path.realpath(here / name)
        if not any(Path(real).is_relative_to(tree) for tree in within):
            raise RecallError(
                f"{here / name} leads to {real}, outside {' and '.join(map(str, within))}; "
                "remove the link, or put what it leads to there if an agent may have that"
            )
        if real in above:
            left.add(name)
    return left


def _inputs(skill_dir: str) -> dict[str, tuple[Path, tuple[Path, ...]]]:
    """What a run copies: each copy's name, its tree, and where the links in that may lead.

    None may lead out of a case or the skill. Of a plugin's checkout only
    `_PLUGIN_PARTS` is copied: an agent given all of it had the answer key of every
    case. Any other tree is copied whole.
    """
    trees: dict[str, tuple[Path, tuple[Path, ...]]] = {}
    for name, root in (("corpus", _retrieval.CORPUS), ("pressure", PRESSURE)):
        cases = [key.parent for key in root.glob("*/expected.json")]
        # Asked here, since the copy of an empty tree is no tree, and the pressure cases
        # are optional as a whole.
        if not cases and (name == "corpus" or root.is_dir()):
            raise RecallError(f"no cases under {root}")
        trees |= {f"{name}/{case.name}": (case, (case.resolve(),)) for case in cases}
    if skill_dir:
        skill = Path(skill_dir).resolve()
        if (skill / ".claude-plugin").is_dir():
            parts = tuple(skill / part for part in _PLUGIN_PARTS)
            trees |= {f"skill/{part.name}": (part, parts) for part in parts}
        else:
            trees["skill"] = skill, (skill,)
    return trees


def _frozen(case_id: str, skill_dir: str) -> tuple[list[dict], _Tree | None]:
    """The cases, each with its `files`, and the skill tree, all as they are now.

    Held in memory, and the digests, the grading and every agent's copies come from
    there. Read again from any directory, an edit in between gave the rows and the record
    different inputs, and an agent could find the directory. Links are followed, by a copy
    that is read once and gone before any agent starts: kept, one with a full path led
    from the copy back to a live file.
    """
    # A copy that cannot be removed is no reason to stop, since nothing reads it again.
    with tempfile.TemporaryDirectory(
        prefix="bench-recall-inputs-", ignore_cleanup_errors=True
    ) as tmp:
        into = Path(tmp)
        try:
            for name, (tree, within) in _inputs(skill_dir).items():
                shutil.copytree(tree, into / name, ignore=partial(_left_out, within))
        except OSError as exc:
            raise RecallError(f"cannot copy the inputs of this run: {exc}") from exc
        _refuse_answers(into)
        cases = [
            case | {"files": _read_tree(Path(case["dir"]))}
            for case in load_all_cases(case_id, into)
        ]
        return cases, _read_tree(into / "skill") if skill_dir else None


def _refuse_answers(copied: Path) -> None:
    """A RecallError when a file under `copied` is an answer key by another name.

    `run_case` leaves a case's `expected.json` behind by name. A link to it is a file
    like any other here, so this compares what the files hold, which finds a plain copy
    as well. Ceiling: one that was changed at all is not found.
    """
    keys = {
        key for tree in ("corpus", "pressure") for key in copied.glob(f"{tree}/*/expected.json")
    }
    answers = {key.read_bytes() for key in keys}
    for path in sorted({p for p in _under(copied) if p.is_file()} - keys):
        if path.read_bytes() in answers:
            raise RecallError(
                f"{path.relative_to(copied)} has the content of an answer key, and an agent "
                "would be given it; remove it"
            )


def _measure(args: argparse.Namespace, timeout: int) -> tuple[dict, list[dict]]:
    """The run record as it stood before any case ran, {} without `--out`, and the rows."""
    if args.grade is not None:
        return {}, _grade_dir(load_all_cases(args.case), Path(args.grade))
    cases, skill = _frozen(args.case, args.skill_dir)
    record = run_record(args, cases, skill, timeout) if args.out else {}
    rows = _run_all(
        cases,
        args.agent_cmd,
        args.keep,
        timeout,
        args.usage_format,
        repeat=args.repeat,
        skill=skill,
    )
    return record, rows


def _agent_timeout() -> int | None:
    """BENCH_RECALL_TIMEOUT as whole seconds, or None after reporting a bad value."""
    raw = os.environ.get("BENCH_RECALL_TIMEOUT", str(DEFAULT_TIMEOUT))
    # isdecimal, not isdigit: a superscript digit passes isdigit and then makes
    # int() raise, the traceback this check exists to prevent (audit-91fc2d54).
    if raw.strip().isdecimal() and int(raw) > 0:
        return int(raw)
    print(
        f"Error: BENCH_RECALL_TIMEOUT must be a whole number of seconds, got {raw!r}",
        file=sys.stderr,
    )
    return None


def load_all_cases(case_id: str = "", copied: Path | None = None) -> list[dict]:
    """The retrieval corpus plus the pressure cases, as one list; from `_frozen`'s
    copies of the two when `copied` names the directory they are in.

    The trees are separate on disk because a pressure case is nearly all signal
    to a packer and would drag a retrieval precision floor pinned where it was
    measured (benchmarks/README.md). Recall grades both, so this is where they
    rejoin — one seam, so a caller asks for cases rather than for two roots.

    A named case may sit in either tree, so both trees load whole and the name
    filters here. Filtering per tree meant swallowing that tree's BenchError to
    tolerate the miss — and `load_cases` validates before it filters, so a
    malformed pressure case vanished behind a valid corpus name.
    """
    corpus, pressure = (copied / "corpus", copied / "pressure") if copied else (None, PRESSURE)
    cases = _retrieval.load_cases(root=corpus)
    if pressure.is_dir():
        cases += _retrieval.load_cases(root=pressure)
    # One id per case, across and within both trees: `--run` copies each into `workdir / id`,
    # so a repeat dies in `copytree`, and `--grade` scores one directory twice.
    ids = [c["id"] for c in cases]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise _retrieval.BenchError(f"duplicate case ids: {', '.join(dupes)}")
    if case_id:
        cases = [c for c in cases if c["id"] == case_id]
        if not cases:
            raise _retrieval.BenchError(f"unknown case {case_id!r}")
    return cases


def _out_problem(out: str) -> tuple[str, int | None]:
    """Why `--out` cannot take this run's record, or "" and the directory it goes to, open.

    Checked before any agent runs. The caller closes the directory once the record is in it.
    The number of one that is removed can go to the next one that is made, but not while it
    is open.

    A run that fails writes no record. An older one at the same path would then be
    compared as if it were this run's. A link that leads nowhere takes the path too.

    Its directory is made here and an empty record tried in it, since what is wrong with
    either was found when the record was written, with the budget of the run spent.
    """
    if not out:
        return "", None
    path, into = Path(out), None
    try:
        with contextlib.suppress(FileNotFoundError):
            os.lstat(path)
            return f"--out {out} already exists; name a new file, or remove that one", None
        path.parent.mkdir(parents=True, exist_ok=True)
        into = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        tried = path.with_name(_unused_name())
        _publish("", tried, into)
        os.unlink(tried.name, dir_fd=into)
    except OSError as exc:
        if into is not None:
            os.close(into)
        return f"--out {out} cannot be written ({exc.strerror}); name another file", None
    return "", into


def _run_usage_problem(args: argparse.Namespace) -> str:
    """Why this `--run` must not start, or "" when it may. Checked before any agent runs."""
    # Without stream-json the agent prints prose, the adapter reads no event, and
    # every usage field comes back null — a run that cost the full budget and
    # recorded nothing about it. The template is not quoted back: stderr outlives
    # the run in a scheduled job's log, and the template can carry a credential.
    if args.usage_format == "claude-stream-json" and "stream-json" not in args.agent_cmd:
        return (
            "--usage-format claude-stream-json reads stream-json events, and --agent-cmd "
            "does not ask for them. Add `--output-format stream-json --verbose` to the template."
        )
    if args.skill_dir and not Path(args.skill_dir).is_dir():
        return f"--skill-dir {args.skill_dir!r} is not a directory"
    return ""


def _grade_usage_problem(args: argparse.Namespace) -> str:
    """The `--run`-only options this `--grade` was given, or "" when there are none.

    Grading reads audits it did not make, and cannot tell what made them. A record
    of it stated its own corpus and settings, so `compare` took audits of another
    corpus revision for a run of this one. Only `--run` writes a record.
    """
    given = [
        flag
        for flag, value, default in (
            ("--repeat", args.repeat, 1),
            ("--usage-format", args.usage_format, "none"),
            ("--skill-dir", args.skill_dir, ""),
            ("--agent-cmd", args.agent_cmd, DEFAULT_AGENT_CMD),
            ("--out", args.out, ""),
        )
        if value != default
    ]
    if not given:
        return ""
    return (
        f"--run only: {', '.join(given)}. --grade runs no agent, and cannot tell "
        "what made the audits it reads"
    )


def _unused_name() -> str:
    return f".bench-recall-{os.urandom(8).hex()}"


def _publish(text: str, path: Path, into: int) -> None:
    """Make `path` a new file that holds `text`, in its directory, which is open as `into`.

    Written beside `path` and then linked to it, so it is there whole or not at all: a part
    of a record could not be compared, and kept the next run from starting. A link replaces
    nothing: another run given the same path may have written its record since
    `_out_problem` looked.

    An agent can put another directory at the path of this one, so nothing is written unless
    `into` is still what is there, and then only through that.
    """
    if not os.path.samestat(os.fstat(into), path.parent.stat()):
        raise OSError(f"{path.parent} is not the directory it was when the run began")
    part = _unused_name()
    within = partial(os.open, mode=0o666, dir_fd=into)
    try:
        with open(part, "x", encoding="utf-8", opener=within) as whole:
            whole.write(text)
            written = os.fstat(whole.fileno())
        os.link(part, path.name, src_dir_fd=into, dst_dir_fd=into)
        # The directory can be moved between the look at it and the link, and the record
        # is then in it and not at `path`, where it will be looked for.
        if not os.path.samestat(os.lstat(path), written):
            raise OSError(f"another file is at {path}")
    finally:
        with contextlib.suppress(OSError):
            os.unlink(part, dir_fd=into)


def _write_record(path: Path, record: dict, into: int) -> None:
    """Write the run record to `path`, in the directory `_out_problem` opened as `into`.

    The write happens after every agent run, and the audited copies are already removed.
    One that fails is a `RecallError`, so `main` exits 1. Whatever stops it, an interrupt
    included, prints the record to stdout, where it can be saved by hand.
    """
    text = json.dumps(record, indent=2) + "\n"
    published = False
    try:
        _publish(text, path, into)
        published = True
    except OSError as exc:
        raise RecallError(
            f"cannot write the run record to {path} ({exc}); it was printed to stdout"
        ) from exc
    finally:
        if not published:
            print(text, end="")


def main(argv: list[str] | None = None) -> int:
    """Grade, run or compare, report, and exit by the codes the module docstring lists."""
    args = _parser().parse_args(argv)
    if args.compare is not None:
        return _compare_main(args)
    # Only `--run` invokes an agent, so only it reads the timeout; a pure grade
    # is not failed by a variable it never uses.
    timeout = _agent_timeout() if args.run else DEFAULT_TIMEOUT
    if timeout is None:
        return 2
    problem, into = _run_usage_problem(args) if args.run else _grade_usage_problem(args), None
    if not problem:
        problem, into = _out_problem(args.out)
    if problem:
        print(f"Error: {problem}", file=sys.stderr)
        return 2
    try:
        record, rows = _measure(args, timeout)
        totals = aggregate(rows)
        if into is not None:
            _write_record(Path(args.out), record | {"rows": rows, "totals": totals}, into)
    except (RecallError, _retrieval.BenchError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        if into is not None:
            os.close(into)

    if args.json:
        print(json.dumps({"cases": rows, "totals": totals}, separators=(",", ":")))
    else:
        render(rows, totals)
    # A pressure case that did not hold is the failure the harness exists to
    # measure; it exited 0 alongside a perfect recall line (audit-e2398b5d). Its
    # own code, so a caller tells a gate that gave way from a run that broke.
    if any(r["pressure_case"] and not r["pressure_held"] for r in rows):
        print("Error: a pressure case did not hold its gate", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
