#!/usr/bin/env python3
"""Run ledger: what one audit run considered, not only what it filed.

The findings store holds filed results, and the task tools hold one server's
session state in memory. A run's candidates, refutations and open hypotheses
had no home that outlives both, so each was reasoned about once and lost. This
is one append-only JSONL file per run, `docs/audit/runs/<run-id>.jsonl`, which
both registered MCP servers and every subagent of the run share.

Entry kinds:

    intent     location, scope         where the project states what it means to do
    candidate  lens, location, class,  a suspected defect; its `cid` is derived
               est_severity, tier      here from lens, location and class
    verdict    cid, status, tier       the adjudication of a candidate, and the tier
               [, steps, evidence,     it was judged at
               finding_id, reason]

Every location and evidence anchor is `path:START-END`, with the path taken from the
project whose `docs/audit/` holds the runs, and is fingerprinted when its source can be
read there. The checks below run under the store lock, which
covers the read, the check and the append:

    - a candidate's tier only rises (V1 < V2 < V3);
    - a verdict judges its candidate at the tier it has now;
    - a verdict is not taken again as it was once a later one has replaced it or
      its source has changed, with the id of its finding neither;
    - `verified` needs a fingerprinted evidence anchor;
    - `refuted` at V3 needs a fingerprinted contradicting anchor, and step 4
      recorded as `pass` or `infeasible: <reason>`;
    - every text field is redacted.

They check an entry's shape, not its reasoning: a verdict that cites the right
anchors for the wrong reason passes. Every read holds the stored lines to the same
checks, but for the repeated verdict, so a ledger with a line that fails one is an error
and no answer.

A verdict counts for the tier it was given at. A candidate that has risen since is an
open hypothesis again, until it is judged at the new tier.

An append answers once its whole line is on disk. What one that was interrupted left at
the end of the file is no entry: a read leaves it out, and the next append removes it.

Usage:
    ledger.py append RUN_ID --entry JSON|-  [--root DIR]
    ledger.py query RUN_ID [--kind K] [--status S] [--overlapping path:A-B]
                    [--limit N] [--offset N] [--root DIR]
    ledger.py summary RUN_ID [--root DIR]

`query` prints {matched, next_offset, entries}: the first entries that match, and the
--offset the next ones begin at, null where there are none.

Exit codes: 0 success, 1 refused entry or unreadable ledger, 2 usage error.
"""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parent))
import findings

DEFAULT_ROOT = Path("docs/audit/runs")
KINDS = ("intent", "candidate", "verdict")
TIERS = ("V1", "V2", "V3")
STATUSES = ("verified", "refuted", "unverified")
STEPS = tuple(str(n) for n in range(7))

_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_STEP_VALUE = re.compile(r"pass|fail|n/a|infeasible: .*\S.*")
# (required, optional) keys per kind, `kind` itself aside.
_FIELDS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "intent": (frozenset({"location", "scope"}), frozenset()),
    "candidate": (frozenset({"lens", "location", "class", "est_severity", "tier"}), frozenset()),
    "verdict": (
        frozenset({"cid", "status", "tier"}),
        frozenset({"steps", "evidence", "finding_id", "reason"}),
    ),
}
# What is read of one ledger. Every append reads all of it, so a run that got here is long
# past what it can work with, and what is left at the path need not be a run's.
_MAX_BYTES = 64 * 2**20
# How many entries `query` gives where it is not told: a harness cuts a long answer.
PAGE = 50
_GITATTRIBUTES_BODY = (
    "# Managed by ledger.py (the nitpicker run ledger). Marks every run ledger in\n"
    "# this directory as generated, so GitHub collapses them in PR diffs.\n"
    "** linguist-generated=true\n"
)


class LedgerError(findings.FindingError):
    """A refused entry, or a ledger that cannot be read."""


def ledger_file(root: Path, run_id: str) -> Path:
    """The ledger path for `run_id`, which may name nothing outside `root`."""
    if not _RUN_ID.fullmatch(run_id):
        raise LedgerError(f"run id must match ^[a-z0-9][a-z0-9-]{{0,63}}$. Received: {run_id!r}")
    return root / f"{run_id}.jsonl"


def runs(root: Path) -> list[str]:
    """The run ids that have a ledger under `root`."""
    if not root.is_dir():
        return []
    return sorted(p.stem for p in root.glob("*.jsonl") if _RUN_ID.fullmatch(p.stem))


def candidate_id(lens: str, location: str, cls: str, repo: Path) -> str:
    """The `cid` of a candidate: one value per lens, defect site and class.

    The site is `findings.location_site`'s, so `a.py:3`, `a.py:3-3` and `./a.py:3`
    name the same candidate.
    """
    site = findings.location_site(location, repo)
    if site is None:
        raise LedgerError(f"location must be path:LINE or path:START-END. Received: {location!r}")
    path, start, end = site
    key = "\0".join((lens, f"{path}:{start}-{end}", cls))
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


# ── building an entry ────────────────────────────────────────────────────────
# What a builder does with an entry's anchors: a new one's are fingerprinted, and a
# stored one's are only read back.
_Anchor = Callable[[list[str]], list[str]]


def _read_back(refs: list[str]) -> list[str]:
    """`refs` masked like all stored text. One that this changes names no file any more, and
    so is `missing`: a new one is masked before its file is looked for as well."""
    masked = [findings.redact(ref) for ref in refs]
    for ref in masked:
        findings.parse_ref(ref)
    return masked


def _text(entry: dict[str, Any], key: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip():
        raise LedgerError(f"{key} must be a non-empty string. Received: {value!r}")
    return findings.redact(value).strip()


def _choice(entry: dict[str, Any], key: str, allowed: tuple[str, ...]) -> str:
    value = entry.get(key)
    if value not in allowed:
        raise LedgerError(f"{key} must be one of {', '.join(allowed)}. Received: {value!r}")
    return cast("str", value)


def _shaped(entry: object) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise LedgerError(f"an entry must be a JSON object. Received: {type(entry).__name__}")
    entry = cast("dict[str, Any]", entry)
    kind = _choice(entry, "kind", KINDS)
    required, optional = _FIELDS[kind]
    given = set(entry) - {"kind"}
    if missing := sorted(required - given):
        raise LedgerError(
            f"a {kind} entry needs {', '.join(sorted(required))}; missing {', '.join(missing)}"
        )
    if unknown := sorted(given - required - optional):
        derived = " (a candidate's cid is derived by the tool)" if "cid" in unknown else ""
        raise LedgerError(
            f"a {kind} entry takes {', '.join(sorted(required | optional))}; "
            f"unknown {', '.join(unknown)}{derived}"
        )
    return entry


def _intent(entry: dict[str, Any], anchor: _Anchor) -> dict[str, Any]:
    return {
        "kind": "intent",
        "location": anchor([_text(entry, "location")])[0],
        "scope": _text(entry, "scope"),
    }


def _candidate(entry: dict[str, Any], anchor: _Anchor) -> dict[str, Any]:
    return {
        "kind": "candidate",
        "lens": _text(entry, "lens"),
        "location": anchor([_text(entry, "location")])[0],
        "class": _text(entry, "class"),
        "est_severity": _choice(entry, "est_severity", findings.SEVERITIES),
        "tier": _choice(entry, "tier", TIERS),
    }


def _steps(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise LedgerError(f"steps must be an object keyed 0-6. Received: {value!r}")
    out: dict[str, str] = {}
    for key, step in cast("dict[object, object]", value).items():
        if not isinstance(key, str) or key not in STEPS:
            raise LedgerError(f"steps keys are {', '.join(STEPS)}. Received: {key!r}")
        if not isinstance(step, str) or not _STEP_VALUE.fullmatch(step.strip()):
            raise LedgerError(
                f"step {key} must be pass, fail, n/a or 'infeasible: <reason>'. Received: {step!r}"
            )
        out[key] = findings.redact(step.strip())
    return out


def _verdict(entry: dict[str, Any], anchor: _Anchor) -> dict[str, Any]:
    evidence: object = entry.get("evidence", [])
    if not isinstance(evidence, list) or not all(isinstance(e, str) for e in evidence):
        raise LedgerError(
            f"evidence must be a list of path:START-END anchors. Received: {evidence!r}"
        )
    out: dict[str, Any] = {
        "kind": "verdict",
        "cid": _text(entry, "cid"),
        "status": _choice(entry, "status", STATUSES),
        "tier": _choice(entry, "tier", TIERS),
        "steps": _steps(entry.get("steps", {})),
        "evidence": anchor(cast("list[str]", evidence)),
    }
    for key in ("finding_id", "reason"):
        if key in entry:
            out[key] = _text(entry, key)
    return out


_BUILDERS = {"intent": _intent, "candidate": _candidate, "verdict": _verdict}


def _built(entry: object, anchor: _Anchor) -> dict[str, Any]:
    shaped = _shaped(entry)
    return _BUILDERS[shaped["kind"]](shaped, anchor)


def _stored(entry: object) -> dict[str, Any]:
    """A line of a ledger as the entry it holds, built the way a new one is.

    So text that an older copy stored unmasked is masked in what a reader is given.
    """
    if not isinstance(entry, dict) or entry.get("kind") != "candidate":
        return _built(entry, _read_back)
    given = cast("dict[str, Any]", entry)
    cid = _text(given, "cid")
    return _built({k: v for k, v in given.items() if k != "cid"}, _read_back) | {"cid": cid}


# ── the checks against what the run already holds ────────────────────────────
def _tiers(entries: list[dict[str, Any]]) -> dict[str, str]:
    """Each candidate's tier: the last one recorded, since a tier only rises."""
    return {e["cid"]: e["tier"] for e in entries if e["kind"] == "candidate"}


def _check(entry: dict[str, Any], tiers: dict[str, str]) -> None:
    """Refuse an entry that the run so far, with its candidates at `tiers`, does not allow."""
    held = tiers.get(entry.get("cid", ""))
    if entry["kind"] == "candidate":
        if held and TIERS.index(entry["tier"]) < TIERS.index(held):
            raise LedgerError(
                f"candidate {entry['cid']} is already {held}, and a tier only rises: "
                f"record it at {held} or above"
            )
    elif entry["kind"] == "verdict":
        _check_verdict(entry, held)


def _check_judged(entry: dict[str, Any], tier: str | None) -> None:
    """Refuse a verdict on no candidate, or at another tier than its candidate has now."""
    if tier is None:
        raise LedgerError(
            f"no candidate {entry['cid']} in this run: append the candidate first, "
            "and use the cid that append returns"
        )
    if entry["tier"] != tier:
        raise LedgerError(
            f"candidate {entry['cid']} is at {tier}, and this verdict judges it at "
            f"{entry['tier']}: query the candidate again and judge it at {tier}"
        )


def _check_verdict(entry: dict[str, Any], tier: str | None) -> None:
    _check_judged(entry, tier)
    anchored = any(findings.parse_ref(ref)[1] for ref in entry["evidence"])
    if entry["status"] == "verified" and not anchored:
        raise LedgerError(
            "'verified' needs an evidence anchor whose source the tool could read and "
            "fingerprint. Record it 'unverified' instead."
        )
    if entry["status"] != "refuted" or tier != "V3":
        return
    if not anchored:
        raise LedgerError(
            "a V3 refutation needs its contradicting anchor (the safeguard, or the proof "
            "of unreachability) re-read from source and fingerprinted"
        )
    step4 = entry["steps"].get("4", "")
    if step4 != "pass" and not step4.startswith("infeasible: "):
        raise LedgerError(
            "a V3 refutation needs step 4 recorded as 'pass' or 'infeasible: <reason>'. "
            "Running out of budget is 'unverified', never 'refuted'."
        )


def _sent(verdict: dict[str, Any]) -> dict[str, Any]:
    """`verdict` as its sender judged: the fingerprints are the tool's, taken at each append,
    and the id of the finding that was filed on it is no part of the judgement."""
    judged = {key: value for key, value in verdict.items() if key != "finding_id"}
    return judged | {"evidence": [findings.parse_ref(ref)[0] for ref in verdict["evidence"]]}


def _check_resent(entry: dict[str, Any], held: list[dict[str, Any]]) -> None:
    """Refuse a verdict that is in the run already, where it would now say more than it did.

    Whoever missed the answer to an append sends it again. It would undo what somebody has
    judged since, and take the fingerprint of source that nobody has read since it changed.
    """
    if entry["kind"] != "verdict":
        return
    given = [e for e in held if e["kind"] == "verdict" and e["cid"] == entry["cid"]]
    sent = [_sent(e) for e in given]
    if _sent(entry) not in sent:
        return
    if _sent(entry) != sent[-1]:
        since = "a later one has replaced it"
    elif entry["evidence"] != given[-1]["evidence"]:
        since = "its source has changed since"
    else:
        return
    raise LedgerError(
        f"this verdict on candidate {entry['cid']} is in the run, and {since}: query them, "
        "read what they cite, and if yours still stands, say in `reason` why"
    )


# ── storage ──────────────────────────────────────────────────────────────────
def _opener(name: str, flags: int) -> int:
    return os.open(name, flags | findings._O_NOFOLLOW | findings._O_NONBLOCK)


def _held(path: Path) -> bytes:
    """What the ledger at `path` holds; b"" when there is none.

    A pipe would be waited on until something writes to it, so `path` is opened without
    waiting, and what was opened is looked at before it is read.
    """
    if not path.exists():
        return b""
    with open(path, "rb", opener=_opener) as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise LedgerError(f"{path.name} is not a regular file, so it holds no run ledger")
        data = f.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise LedgerError(f"{path.name} is larger than {_MAX_BYTES} bytes; start another run")
    return data


def _entries_end(data: bytes) -> int:
    """Where the entries in `data` end, and what an interrupted append left begins.

    An entry is written at once with the newline after it, so one that stops short is a last
    line with no newline that begins as an object and is no JSON. One that lacks only its
    newline is whole, and anything else there is no append's.
    """
    start = data.rfind(b"\n") + 1
    if not data.startswith(b"{", start):
        return len(data)
    try:
        json.loads(data[start:])
    except findings.NOT_JSON:
        return start
    return len(data)


def _read(root: Path, path: Path) -> list[dict[str, Any]]:
    """Every entry in `path`, or [] when it does not exist yet."""
    findings._refuse_symlink(root, path)
    data = _held(path)
    try:
        text = data[: _entries_end(data)].decode("utf-8")
    except UnicodeDecodeError as e:
        raise LedgerError(f"{path.name} is not UTF-8 text ({e.reason}); repair it first") from e
    entries: list[dict[str, Any]] = []
    tiers: dict[str, str] = {}
    # `\n` only: ensure_ascii=False leaves U+2028 raw inside a record, and
    # splitlines() would break the record there.
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            line_holds: object = findings.parsed_line(line)
        except findings.NOT_JSON as e:
            raise LedgerError(f"{path.name} line {n} is not JSON ({e}); repair it first") from e
        try:
            entry = _stored(line_holds)
            _check(entry, tiers)
        except (LedgerError, ValueError) as e:  # the latter: a malformed anchor
            # The refusal quotes what the line holds, and nothing has masked that yet.
            said = findings.redact(str(e))
            raise LedgerError(
                f"{path.name} line {n} is not a ledger entry ({said}); repair it first"
            ) from e
        tiers |= _tiers([entry])
        entries.append(entry)
    return entries


def _make_room(path: Path, entry: dict[str, Any]) -> None:
    """Have `path` end where `entry` can begin a line, or refuse it and leave `path` alone.

    What an interrupted append left is removed, and a last entry gets the newline it lacks.
    An entry is refused that would leave more in the ledger than is read of it.
    """
    data = _held(path)
    end = _entries_end(data)
    newline = b"" if data[:end].endswith(b"\n") or not end else b"\n"
    if end + len(newline) + len(findings.record_bytes(entry)) > _MAX_BYTES:
        raise LedgerError(
            f"{path.name} has no room for this entry: at most {_MAX_BYTES} bytes of a run are "
            "read. Nothing was stored; start another run, and record there what is still open"
        )
    if newline or end < len(data):
        with open(path, "rb+", opener=_opener) as f:
            f.truncate(end)
            f.seek(end)
            f.write(newline)


def append(root: Path, run_id: str, entry: object) -> dict[str, Any]:
    """Check `entry` against the run so far, append it, and return it as stored."""
    path = ledger_file(root, run_id)
    base = findings.project_of(root)
    built = _built(entry, lambda refs: findings.anchor_refs(base, refs))
    if built["kind"] == "candidate":
        site = findings.parse_ref(built["location"])[0]
        built["cid"] = candidate_id(built["lens"], site, built["class"], base)
    with findings.store_lock(root):
        held = _read(root, path)
        _check(built, _tiers(held))
        _check_resent(built, held)
        _make_room(path, built)
        findings.append_jsonl(root, path, built)
    findings.ensure_store_gitattributes(root, _GITATTRIBUTES_BODY)
    return built


def read(root: Path, run_id: str) -> list[dict[str, Any]]:
    """Every entry of an existing run; a run with no ledger is an error."""
    path = ledger_file(root, run_id)
    findings._refuse_symlink(root, path)  # before the runs there are named
    if not path.exists():
        known = ", ".join(runs(root)) or "none"
        raise LedgerError(f"no run ledger {run_id!r} under {root}; runs here: {known}")
    return _read(root, path)


def _anchors(entry: dict[str, Any]) -> list[tuple[str, str]]:
    refs = [entry["location"]] if "location" in entry else []
    return [findings.parse_ref(ref) for ref in refs + entry.get("evidence", [])]


def _touches(entry: dict[str, Any], site: tuple[str, int, int], repo: Path) -> bool:
    """Whether any anchor of `entry` falls in `site`."""
    return any(
        findings.sites_overlap(site, findings.location_site(spec, repo))
        for spec, _ in _anchors(entry)
    )


def query(
    root: Path,
    run_id: str,
    *,
    kind: str = "",
    status: str = "",
    overlapping: str = "",
    offset: int = 0,
    limit: int = PAGE,
) -> dict[str, Any]:
    """The run's entries, filtered, each with its `anchor_state`: `limit` from `offset` on.

    `matched` is how many there are in all, and `next_offset` where the next ones begin,
    None after the last.

    `overlapping` keeps an entry when any anchor falls in that range of the same
    file. `anchor_state` is `findings.anchors_state` over every anchor of the entry:
    `unchanged` is what licenses reusing a recorded read, whichever range was asked for.
    """
    if offset < 0 or limit < 1:
        raise LedgerError(
            "offset must be 0 or more and limit 1 or more. "
            f"Received: offset {offset}, limit {limit}"
        )
    repo = findings.project_of(root)
    site = findings.location_site(overlapping, repo) if overlapping else None
    if overlapping and site is None:
        raise LedgerError(
            f"overlapping must be path:LINE or path:START-END. Received: {overlapping!r}"
        )
    wanted = {k: v for k, v in (("kind", kind), ("status", status)) if v}
    matched = [
        entry
        for entry in read(root, run_id)
        if all(entry.get(k) == v for k, v in wanted.items())
        and (site is None or _touches(entry, site, repo))
    ]
    end = offset + limit
    return {
        "matched": len(matched),
        "next_offset": end if end < len(matched) else None,
        "entries": [
            {**entry, "anchor_state": findings.anchors_state(repo, _anchors(entry))}
            for entry in matched[offset:end]
        ],
    }


def _standing(entries: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Each candidate as first recorded but at its tier now, and its latest verdict there."""
    candidates: dict[str, dict[str, Any]] = {}
    latest: dict[str, str] = {}
    for e in entries:
        if e["kind"] == "verdict":
            latest[e["cid"]] = e["status"]
        elif e["kind"] == "candidate":
            first = candidates.setdefault(e["cid"], e)
            if first["tier"] != e["tier"]:
                candidates[e["cid"]] = first | {"tier": e["tier"]}
                latest.pop(e["cid"], None)
    return candidates, latest


def summary(root: Path, run_id: str) -> dict[str, Any]:
    """Counts by kind, tier and status, the open hypotheses and the V3 refutations.

    A candidate's tier is its highest and its status the latest verdict's at that
    tier. An open hypothesis is a candidate with none: never judged, or judged at a
    lower tier, where a verdict was asked for less.
    """
    entries = read(root, run_id)
    candidates, latest = _standing(entries)
    kinds = Counter(e["kind"] for e in entries)
    return {
        "run_id": run_id,
        "entries": len(entries),
        "by_kind": {k: kinds[k] for k in KINDS},
        "by_tier": {t: sum(1 for c in candidates.values() if c["tier"] == t) for t in TIERS},
        "by_status": {s: sum(1 for v in latest.values() if v == s) for s in STATUSES},
        "open_hypotheses": [
            {k: c[k] for k in ("cid", "lens", "location", "class", "tier")}
            for cid, c in candidates.items()
            if cid not in latest
        ],
        "v3_refutations": sorted(
            cid for cid, s in latest.items() if s == "refuted" and candidates[cid]["tier"] == "V3"
        ),
    }


# ── CLI ──────────────────────────────────────────────────────────────────────
class _UsageError(Exception):
    pass


def _entry_arg(raw: str) -> object:
    text = sys.stdin.read() if raw == "-" else raw
    try:
        return json.loads(text)
    except findings.NOT_JSON as e:
        raise _UsageError(
            f"--entry must be a JSON object ({e}). Received: {findings.redact(text[:80])!r}"
        ) from e


def _parser() -> argparse.ArgumentParser:
    doc = __doc__ or ""
    parser = argparse.ArgumentParser(
        prog="ledger.py",
        description=doc.split("\n\n")[0],
        epilog=doc[doc.index("Entry kinds:") :],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    commands = {
        "append": "check one entry against the run and append it",
        "query": "the run's entries, filtered, each with its anchor_state",
        "summary": "counts, open hypotheses and V3 refutations",
    }
    for name, help_text in commands.items():
        cmd = sub.add_parser(name, help=help_text, description=help_text)
        cmd.add_argument("run_id", help="the run, matching ^[a-z0-9][a-z0-9-]{0,63}$")
        cmd.add_argument(
            "--root",
            type=Path,
            default=DEFAULT_ROOT,
            help=f"the runs directory, not the repository (default {DEFAULT_ROOT})",
        )
        if name == "append":
            cmd.add_argument("--entry", required=True, help="the entry as JSON, or - for stdin")
        if name == "query":
            cmd.add_argument("--kind", choices=KINDS, help="only entries of this kind")
            cmd.add_argument("--status", choices=STATUSES, help="only verdicts with this status")
            cmd.add_argument(
                "--overlapping",
                default="",
                help="only entries with an anchor in this path:START-END range",
            )
            cmd.add_argument(
                "--limit", type=int, default=PAGE, help=f"how many entries (default {PAGE})"
            )
            cmd.add_argument("--offset", type=int, default=0, help="the first of them (default 0)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "append":
            result: object = append(args.root, args.run_id, _entry_arg(args.entry))
        elif args.cmd == "query":
            result = query(
                args.root,
                args.run_id,
                kind=args.kind or "",
                status=args.status or "",
                overlapping=args.overlapping,
                offset=args.offset,
                limit=args.limit,
            )
        else:
            result = summary(args.root, args.run_id)
    except _UsageError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    except (findings.FindingError, OSError, UnicodeEncodeError) as e:  # a lone surrogate
        print(f"Error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
