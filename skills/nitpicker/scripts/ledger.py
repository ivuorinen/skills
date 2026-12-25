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
    verdict    cid, status [, steps,   the adjudication of a candidate
               evidence, finding_id,
               reason]

Every location and evidence anchor is `path:START-END` and is fingerprinted
when its source can be read. The checks below run under the store lock, which
covers the read, the check and the append:

    - a candidate's tier only rises (V1 < V2 < V3);
    - `verified` needs a fingerprinted evidence anchor;
    - `refuted` at V3 needs a fingerprinted contradicting anchor, and step 4
      recorded as `pass` or `infeasible: <reason>`;
    - every text field is redacted.

They check an entry's shape, not its reasoning: a verdict that cites the right
anchors for the wrong reason passes.

Usage:
    ledger.py append RUN_ID --entry JSON|-  [--root DIR]
    ledger.py query RUN_ID [--kind K] [--status S] [--overlapping path:A-B] [--root DIR]
    ledger.py summary RUN_ID [--root DIR]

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
        frozenset({"cid", "status"}),
        frozenset({"steps", "evidence", "finding_id", "reason"}),
    ),
}
# What is read of one ledger. Every append reads all of it, so a run that got here is long
# past what it can work with, and what is left at the path need not be a run's.
_MAX_BYTES = 64 * 2**20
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


def candidate_id(lens: str, location: str, cls: str) -> str:
    """The `cid` of a candidate: one value per lens, defect site and class.

    The site is normalised to `path:START-END`, so `a.py:3` and `a.py:3-3`
    name the same candidate.
    """
    site = findings.location_site(location)
    if site is None:
        raise LedgerError(f"location must be path:LINE or path:START-END. Received: {location!r}")
    path, start, end = site
    key = "\0".join((lens, f"{path}:{start}-{end}", cls))
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


# ── building an entry ────────────────────────────────────────────────────────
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


def _intent(entry: dict[str, Any], repo: Path) -> dict[str, Any]:
    return {
        "kind": "intent",
        "location": findings.anchor_refs(repo, [_text(entry, "location")])[0],
        "scope": _text(entry, "scope"),
    }


def _candidate(entry: dict[str, Any], repo: Path) -> dict[str, Any]:
    location = findings.anchor_refs(repo, [_text(entry, "location")])[0]
    lens, cls = _text(entry, "lens"), _text(entry, "class")
    return {
        "kind": "candidate",
        "cid": candidate_id(lens, findings.parse_ref(location)[0], cls),
        "lens": lens,
        "location": location,
        "class": cls,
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


def _verdict(entry: dict[str, Any], repo: Path) -> dict[str, Any]:
    evidence: object = entry.get("evidence", [])
    if not isinstance(evidence, list) or not all(isinstance(e, str) for e in evidence):
        raise LedgerError(
            f"evidence must be a list of path:START-END anchors. Received: {evidence!r}"
        )
    out: dict[str, Any] = {
        "kind": "verdict",
        "cid": _text(entry, "cid"),
        "status": _choice(entry, "status", STATUSES),
        "steps": _steps(entry.get("steps", {})),
        "evidence": findings.anchor_refs(repo, cast("list[str]", evidence)),
    }
    for key in ("finding_id", "reason"):
        if key in entry:
            out[key] = _text(entry, key)
    return out


_BUILDERS = {"intent": _intent, "candidate": _candidate, "verdict": _verdict}


# ── the checks against what the run already holds ────────────────────────────
def _tiers(entries: list[dict[str, Any]]) -> dict[str, str]:
    """Each candidate's highest recorded tier."""
    held: dict[str, str] = {}
    for e in entries:
        tier = e.get("tier")
        if e.get("kind") != "candidate" or tier not in TIERS:
            continue
        cid = str(e.get("cid", ""))
        if cid not in held or TIERS.index(tier) > TIERS.index(held[cid]):
            held[cid] = tier
    return held


def _check(entry: dict[str, Any], entries: list[dict[str, Any]]) -> None:
    held = _tiers(entries).get(entry.get("cid", ""))
    if entry["kind"] == "candidate":
        if held and TIERS.index(entry["tier"]) < TIERS.index(held):
            raise LedgerError(
                f"candidate {entry['cid']} is already {held}, and a tier only rises: "
                f"record it at {held} or above"
            )
    elif entry["kind"] == "verdict":
        _check_verdict(entry, held)


def _check_verdict(entry: dict[str, Any], tier: str | None) -> None:
    if tier is None:
        raise LedgerError(
            f"no candidate {entry['cid']} in this run: append the candidate first, "
            "and use the cid that append returns"
        )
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


# ── storage ──────────────────────────────────────────────────────────────────
def _held(path: Path) -> str:
    """The text of the ledger at `path`; a FileNotFoundError when there is none.

    A pipe would be waited on until something writes to it, so `path` is opened without
    waiting, and what was opened is looked at before it is read.
    """

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | findings._O_NOFOLLOW | findings._O_NONBLOCK)

    with open(path, "rb", opener=opener) as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise LedgerError(f"{path.name} is not a regular file, so it holds no run ledger")
        data = f.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise LedgerError(f"{path.name} is larger than {_MAX_BYTES} bytes; start another run")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise LedgerError(f"{path.name} is not UTF-8 text ({e.reason}); repair it first") from e


def _read(root: Path, path: Path) -> list[dict[str, Any]]:
    """Every entry in `path`, or [] when it does not exist yet."""
    findings._refuse_symlink(root, path)
    try:
        text = _held(path)
    except FileNotFoundError:
        return []
    entries: list[dict[str, Any]] = []
    # `\n` only: ensure_ascii=False leaves U+2028 raw inside a record, and
    # splitlines() would break the record there.
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            entry: object = json.loads(line)
        except (json.JSONDecodeError, RecursionError) as e:  # the latter: nested too deep
            raise LedgerError(f"{path.name} line {n} is not JSON ({e}); repair it first") from e
        if not isinstance(entry, dict) or cast("dict[str, Any]", entry).get("kind") not in KINDS:
            raise LedgerError(f"{path.name} line {n} is not a ledger entry")
        entries.append(cast("dict[str, Any]", entry))
    return entries


def append(root: Path, run_id: str, entry: object, repo: Path | None = None) -> dict[str, Any]:
    """Check `entry` against the run so far, append it, and return it as stored.

    `repo` is what anchors are resolved against; it defaults to the repository
    holding `root`.
    """
    path = ledger_file(root, run_id)
    shaped = _shaped(entry)
    built = _BUILDERS[shaped["kind"]](shaped, repo or findings.find_repo_root(root) or root)
    with findings.store_lock(root):
        _check(built, _read(root, path))
        findings.append_jsonl(root, path, built)
    findings.ensure_store_gitattributes(root, _GITATTRIBUTES_BODY)
    return built


def read(root: Path, run_id: str) -> list[dict[str, Any]]:
    """Every entry of an existing run; a run with no ledger is an error."""
    path = ledger_file(root, run_id)
    if not path.exists() and not path.is_symlink():
        known = ", ".join(runs(root)) or "none"
        raise LedgerError(f"no run ledger {run_id!r} under {root}; runs here: {known}")
    return _read(root, path)


def _anchors(entry: dict[str, Any]) -> list[tuple[str, str]]:
    refs = [entry["location"]] if "location" in entry else []
    refs += entry.get("evidence", [])
    try:
        return [findings.parse_ref(ref) for ref in refs]
    except ValueError as e:
        raise LedgerError(f"an entry holds a malformed anchor: {e}") from e


def query(
    root: Path,
    run_id: str,
    *,
    kind: str = "",
    status: str = "",
    overlapping: str = "",
    repo: Path | None = None,
) -> list[dict[str, Any]]:
    """The run's entries, filtered, each with its `anchor_state`.

    `overlapping` keeps an entry when any anchor falls in that range of the same
    file. `anchor_state` is `findings.anchors_state` over the entry's
    fingerprinted anchors: `unchanged` is what licenses reusing a recorded read.
    """
    site = findings.location_site(overlapping) if overlapping else None
    if overlapping and site is None:
        raise LedgerError(
            f"overlapping must be path:LINE or path:START-END. Received: {overlapping!r}"
        )
    repo = repo or findings.find_repo_root(root) or root
    out: list[dict[str, Any]] = []
    for entry in read(root, run_id):
        if (kind and entry["kind"] != kind) or (status and entry.get("status") != status):
            continue
        anchors = _anchors(entry)
        if site and not any(
            findings.sites_overlap(site, findings.location_site(spec)) for spec, _ in anchors
        ):
            continue
        fingerprinted = [(spec, sha) for spec, sha in anchors if sha]
        out.append({**entry, "anchor_state": findings.anchors_state(repo, fingerprinted)})
    return out


def summary(root: Path, run_id: str) -> dict[str, Any]:
    """Counts by kind, tier and status, the open hypotheses and the V3 refutations.

    A candidate's tier is its highest and its status its latest verdict's. An
    open hypothesis is a candidate with no verdict at all.
    """
    entries = read(root, run_id)
    tiers = _tiers(entries)
    candidates: dict[str, dict[str, Any]] = {}
    latest: dict[str, str] = {}
    for e in entries:
        if e["kind"] == "candidate":
            candidates.setdefault(str(e.get("cid", "")), e)
        elif e["kind"] == "verdict":
            latest[str(e.get("cid", ""))] = str(e.get("status", ""))
    kinds = Counter(e["kind"] for e in entries)
    return {
        "run_id": run_id,
        "entries": len(entries),
        "by_kind": {k: kinds[k] for k in KINDS},
        "by_tier": {t: sum(1 for v in tiers.values() if v == t) for t in TIERS},
        "by_status": {s: sum(1 for v in latest.values() if v == s) for s in STATUSES},
        "open_hypotheses": [
            {k: c.get(k) for k in ("cid", "lens", "location", "class")} | {"tier": tiers.get(cid)}
            for cid, c in candidates.items()
            if cid not in latest
        ],
        "v3_refutations": sorted(
            cid for cid, s in latest.items() if s == "refuted" and tiers.get(cid) == "V3"
        ),
    }


# ── CLI ──────────────────────────────────────────────────────────────────────
class _UsageError(Exception):
    pass


def _entry_arg(raw: str) -> object:
    text = sys.stdin.read() if raw == "-" else raw
    try:
        return json.loads(text)
    except (json.JSONDecodeError, RecursionError) as e:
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
            )
        else:
            result = summary(args.root, args.run_id)
    except _UsageError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    except (findings.FindingError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
