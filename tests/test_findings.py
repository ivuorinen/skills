"""Tests for skills/nitpicker/scripts/findings.py — the per-finding audit store CLI."""

import errno
import hashlib
import json
import os
import re
import runpy
import shutil
import stat
import subprocess
import sys
import threading
import time
import tracemalloc
from pathlib import Path
from typing import ClassVar

import pytest
from _loader import load_path

_TOOL = Path(__file__).parent.parent / "skills" / "nitpicker" / "scripts" / "findings.py"
findings = load_path("findings", _TOOL)

BODY = """## Problem
Token compared with `==`.

## Evidence
`src/auth.py:42` uses `token == expected`.

## Impact
Timing side-channel.

## Fix
Use `hmac.compare_digest`.
"""


def _new(root, **kw):
    args = {
        "auditor": "security",
        "severity": "high",
        "category": "security",
        "area": "src/auth.py",
        "title": "Token compared with ==",
        "body": BODY,
        "found": "2026-07-08",
    }
    args.update(kw)
    return findings.new_finding(root, **args)


def test_finding_id_stable_and_prefixed():
    a = findings.finding_id("security", "src/x.py", "Token compared with ==")
    b = findings.finding_id("security", "src/x.py", "Token compared with ==")
    assert a == b
    assert a.startswith("security-")
    suffix = a.rsplit("-", 1)[-1]
    assert len(suffix) == 8
    assert set(suffix) <= set("0123456789abcdef")
    assert findings.finding_id("security", "src/y.py", "Token compared with ==") != a


def test_new_writes_open_file_that_validates(tmp_path):
    path = _new(tmp_path)
    assert path.parent == tmp_path / "security" / "open"
    assert path.stem == findings.finding_id("security", "src/auth.py", "Token compared with ==")
    assert findings.validate_file(path) == []
    text = path.read_text(encoding="utf-8")
    assert "status: open" in text
    assert "# Token compared with ==" in text


class TestWriteLedgerTempFile:
    """`write_ledger` renames its temp file over the ledger, so the temp file's
    own properties become the ledger's. Three ways that went wrong, each measured
    before it was fixed and each pinned here."""

    RECORD: ClassVar[dict] = {
        "id": "audit-00000001",
        "auditor": "audit",
        "severity": "low",
        "category": "docs",
        "area": "x",
        "title": "t",
        "status": "fixed",
        "found": "2026-01-01",
        "resolved": "2026-01-01",
        "body": "b",
    }

    @staticmethod
    def _prepared(tmp_path):
        """A store root whose ledger directory exists, plus the ledger path."""
        p = findings.ledger_path(tmp_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def test_a_stale_wide_mode_temp_file_does_not_widen_the_ledger(self, tmp_path):
        """A mode argument applies only when `os.open` *creates* the file.

        With O_CREAT|O_TRUNC and no O_EXCL, a stale temp file left by a crashed
        run kept its own mode and `replace` carried it onto the ledger —
        measured at 0o666, silently undoing the 0o600 the append path sets.
        """
        p = self._prepared(tmp_path)
        stale = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        stale.write_text("", encoding="utf-8")
        stale.chmod(0o666)

        findings.write_ledger(tmp_path, [self.RECORD])
        assert stat.S_IMODE(p.stat().st_mode) == 0o600

    def test_a_symlinked_temp_path_is_not_followed(self, tmp_path):
        """O_CREAT|O_TRUNC follows a symlink and truncates its target.

        Anyone able to pre-create the temp name in the store directory therefore
        had an arbitrary-file write: the victim was measured overwritten with
        ledger content. mkstemp's O_EXCL refuses to follow one.
        """
        p = self._prepared(tmp_path)
        victim = tmp_path / "VICTIM.txt"
        victim.write_text("IMPORTANT DATA\n", encoding="utf-8")
        p.with_name(f"{p.name}.{os.getpid()}.tmp").symlink_to(victim)

        findings.write_ledger(tmp_path, [self.RECORD])
        assert victim.read_text(encoding="utf-8") == "IMPORTANT DATA\n"
        assert p.exists()

    def test_a_failed_write_leaves_no_temp_file_behind(self, tmp_path, monkeypatch):
        """mkstemp names are random, so nothing would ever clean one up.

        The PID-derived name it replaced was at least predictable enough for a
        later run to overwrite; an abandoned random one accumulates forever.
        """
        p = self._prepared(tmp_path)

        def _boom(_record):
            """Simulate a serialization failure partway through the write."""
            raise RuntimeError("serialization failed")

        monkeypatch.setattr(findings, "_ledger_line", _boom)
        with pytest.raises(RuntimeError, match="serialization failed"):
            findings.write_ledger(tmp_path, [self.RECORD])

        assert list(p.parent.glob("*.tmp")) == []
        assert not p.exists()


def test_resolve_appends_ledger_and_deletes_open_file(tmp_path):
    path = _new(tmp_path)
    fid = path.stem
    ledger = findings.resolve_finding(
        tmp_path, fid, "fixed", "Switched to compare_digest.", date="2026-07-09"
    )
    assert not path.exists()
    assert ledger == findings.ledger_path(tmp_path)
    assert not (tmp_path / "security" / "resolved").exists()
    rec = findings.resolved_records(tmp_path)[fid]
    assert rec["status"] == "fixed"
    assert rec["resolved"] == "2026-07-09"
    assert "## Resolution" in rec["body"]
    assert "Switched to compare_digest." in rec["body"]
    # show reconstructs a valid finding document from the ledger
    shown = findings.show_finding(tmp_path, fid)
    assert "status: fixed" in shown
    assert "resolved: 2026-07-09" in shown
    assert findings.validate_store(tmp_path) == []


def test_resolve_unknown_id_raises(tmp_path):
    with pytest.raises(findings.FindingError, match="no open finding with id security-deadbeef"):
        findings.resolve_finding(tmp_path, "security-deadbeef", "fixed", "n/a")


def test_validate_rejects_status_dir_mismatch(tmp_path):
    path = _new(tmp_path)
    moved = tmp_path / "security" / "resolved" / path.name
    moved.parent.mkdir(parents=True, exist_ok=True)
    path.rename(moved)
    errors = findings.validate_file(moved)
    assert any("status" in e for e in errors)


def test_validate_rejects_bad_enums_and_id_mismatch(tmp_path):
    path = _new(tmp_path)
    text = path.read_text(encoding="utf-8").replace("severity: high", "severity: enormous")
    path.write_text(text, encoding="utf-8")
    assert any("severity" in e for e in findings.validate_file(path))

    renamed = path.with_name("security-00000000.md")
    path.rename(renamed)
    text = renamed.read_text(encoding="utf-8").replace("severity: enormous", "severity: high")
    renamed.write_text(text, encoding="utf-8")
    assert any("does not match filename" in e for e in findings.validate_file(renamed))


def test_validate_requires_sections_for_open(tmp_path):
    path = _new(tmp_path, body="## Problem\nOnly a problem.\n")
    errors = findings.validate_file(path)
    assert any("Evidence" in e for e in errors)
    assert any("Fix" in e for e in errors)


def test_validate_accepts_legacy_id(tmp_path):
    path = _new(tmp_path)
    legacy = path.with_name("N-090.md")
    text = path.read_text(encoding="utf-8").replace(f"id: {path.stem}", "id: N-090")
    legacy.write_text(text, encoding="utf-8")
    path.unlink()
    assert findings.validate_file(legacy) == []


def test_store_validate_flags_id_open_and_resolved(tmp_path):
    path = _new(tmp_path)
    fid = path.stem
    open_text = path.read_text(encoding="utf-8")
    findings.resolve_finding(tmp_path, fid, "fixed", "done", date="2026-07-09")
    # Recreate the open file directly (corruption): the id is now both an open
    # file and a ledger record — validate must catch it.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(open_text, encoding="utf-8")
    errors = findings.validate_store(tmp_path)
    assert any("also open" in e for e in errors)


def test_index_deterministic_and_counts(tmp_path):
    _new(tmp_path)
    _new(
        tmp_path,
        auditor="tests",
        severity="critical",
        title="Assertion-free test",
        area="tests/test_x.py",
        category="tests",
    )
    p = _new(
        tmp_path,
        auditor="tests",
        severity="low",
        title="Sleepy test",
        area="tests/test_y.py",
        category="tests",
    )
    findings.resolve_finding(tmp_path, p.stem, "invalid", "Not flaky after all.", date="2026-07-09")

    out1 = findings.build_index(tmp_path)
    out2 = findings.build_index(tmp_path)
    assert out1 == out2
    compact = re.sub(r" +", " ", out1)
    assert "| security | 1 | 0 | 0 |" in compact
    assert "| tests | 1 | 0 | 1 |" in compact
    # critical sorts before high in the open list
    assert out1.index("Assertion-free test") < out1.index("Token compared with ==")
    path = findings.write_index(tmp_path)
    assert path.name == "INDEX.md"


V1_DOC = """# Nitpicker Findings
Generated: 2026-04-24
Last validated: 2026-07-06

## Summary
- Total: 3 | Open: 1 | Fixed: 1 | Invalid: 1

## Open Findings

### Advisory

#### [N-090] Skill name contains reserved word
Category: conventions
Area: skills/claude-rules-auditor/SKILL.md
Problem: The name contains "claude".
Evidence: Official docs forbid it.
Impact: Platform enforcement may reject the name.
Fix: Rename in the next major version.

## Fixed

### Pass 24 — 2026-07-06

#### [N-102] Workflow has no permissions block
Fixed: 2026-07-06
Notes: Added top-level permissions.

## Invalid

### Pass 3 — 2026-05-01

#### [N-014] Suspected dead code
Notes: The code path is reachable via the CLI.
"""


def test_migrate_v1_open_files_and_resolved_ledger(tmp_path):
    src = tmp_path / "nitpicker-findings.md"
    src.write_text(V1_DOC, encoding="utf-8")
    root = tmp_path / "findings"
    count = findings.migrate_v1(src, root)
    assert count == 3

    open_file = root / "audit" / "open" / "N-090.md"
    assert open_file.exists()
    text = open_file.read_text(encoding="utf-8")
    assert "severity: advisory" in text
    assert "category: conventions" in text
    assert "area: skills/claude-rules-auditor/SKILL.md" in text
    assert "## Problem" in text and "## Fix" in text
    assert findings.validate_file(open_file) == []

    # resolved findings live in the ledger, not files
    assert not (root / "audit" / "resolved").exists()
    recs = findings.resolved_records(root)
    assert recs["N-102"]["status"] == "fixed"
    assert recs["N-102"]["resolved"] == "2026-07-06"
    assert "Added top-level permissions." in recs["N-102"]["body"]
    # provenance: v1 pass number and source file survive migration
    assert "Pass 24" in recs["N-102"]["body"]
    assert "nitpicker-findings.md" in recs["N-102"]["body"]
    assert recs["N-014"]["status"] == "invalid"
    assert recs["N-014"]["resolved"] == "2026-05-01"
    assert findings.validate_store(root) == []


@pytest.mark.parametrize(
    ("filename", "auditor"),
    [
        ("nitpicker-findings.md", "audit"),
        ("arch-findings.md", "arch"),
        ("doc-findings.md", "docs"),
        ("security-findings.md", "security"),
        ("claude-rules-auditor-findings.md", "agent-rules"),
        ("loophole-hunter-findings.md", "agent-loopholes"),
        ("hooks-enforcer-findings.md", "agent-hooks"),
        ("test-auditor-findings.md", "tests"),
        ("silent-failure-hunter-findings.md", "errors"),
    ],
)
def test_v1_auditor_mapping(filename, auditor):
    assert findings.v1_auditor(filename) == auditor


def _repo_with_store(tmp_path: Path, source: str) -> tuple[Path, Path]:
    """(repo_root, store_root) with `source` at src/auth.py.

    A real `.git` marker: `find_repo_root` walks up for it, and without one the
    fingerprint resolves paths against the store directory instead of the repo.
    """
    (tmp_path / ".git").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "auth.py").write_text(source, encoding="utf-8")
    return tmp_path, tmp_path / "docs" / "audit" / "findings"


SOURCE = "one\ntwo\nthree\nfour\nfive\n"


def test_location_fingerprint_covers_only_the_cited_range(tmp_path):
    repo, _ = _repo_with_store(tmp_path, SOURCE)
    two_to_three = findings.location_fingerprint(repo, "src/auth.py:2-3")
    assert two_to_three == findings.location_fingerprint(repo, "src/auth.py:2-3")
    assert two_to_three != findings.location_fingerprint(repo, "src/auth.py:2-4")
    assert findings.location_fingerprint(repo, "src/auth.py:2") is not None


@pytest.mark.parametrize(
    "spec",
    [
        "src/auth.py",  # no line
        "the CI pipeline",  # prose, not a path
        "src/gone.py:1",  # file absent
        "src/auth.py:99",  # start past EOF
        "src/auth.py:0",  # lines are 1-indexed
        "src/auth.py:4-2",  # inverted range
        "src/auth.py:4-6",  # end past EOF
        pytest.param(f"src/auth.py:{'1' * 4301}", id="more-digits-than-int-takes"),
        pytest.param("src/a\0b.py:1", id="a-nul-in-the-name"),
        pytest.param("src/\ud800.py:1", id="a-lone-surrogate-in-the-name"),
        "../../etc/passwd:1",  # escapes the repo
    ],
)
def test_location_fingerprint_returns_none_rather_than_raising(tmp_path, spec):
    """Provenance is an optimization; a finding must never fail to file over it."""
    repo, _ = _repo_with_store(tmp_path, SOURCE)
    assert findings.location_fingerprint(repo, spec) is None


@pytest.mark.usefixtures("resolve_before_313")
def test_location_fingerprint_returns_none_for_a_symlink_loop(tmp_path):
    """`Path.resolve` raises RuntimeError on one before Python 3.13, so a finding
    located at such a link could not be filed."""
    repo, _ = _repo_with_store(tmp_path, SOURCE)
    (repo / "loop.py").symlink_to("loop.py")
    assert findings.location_fingerprint(repo, "loop.py:1") is None


@pytest.mark.parametrize("brk", ["\x0c", "\x1c", "\u2028", "\x85"])
def test_location_fingerprint_numbers_lines_by_newline_only(tmp_path, brk):
    """audit-3837502b: `splitlines()` also breaks on form feeds, \\x1c-\\x1e and
    U+2028/U+0085, so a cited range drifted off the lines grep and an editor
    number — and a fingerprint of `path:3` hashed a different line than the one
    the finding quoted. Line 3 here is `third` by every newline-counting tool."""
    repo, _ = _repo_with_store(tmp_path, SOURCE)
    (repo / "src" / "brk.py").write_text(
        f"first{brk}still first\nsecond\nthird\n", encoding="utf-8"
    )
    (repo / "src" / "plain.py").write_text("x\ny\nthird\n", encoding="utf-8")
    assert findings.location_fingerprint(repo, "src/brk.py:3") == findings.location_fingerprint(
        repo, "src/plain.py:3"
    )
    assert findings.location_fingerprint(repo, "src/brk.py:4") is None


def test_location_fingerprint_counts_a_last_line_with_no_final_newline(tmp_path):
    # Only a final newline adds the trailing empty element that is dropped; a
    # file ending mid-line keeps its last line citable.
    repo, _ = _repo_with_store(tmp_path, SOURCE)
    (repo / "src" / "open.py").write_text("x\ny\nthird", encoding="utf-8")
    (repo / "src" / "closed.py").write_text("x\ny\nthird\n", encoding="utf-8")
    assert findings.location_fingerprint(repo, "src/open.py:3") == findings.location_fingerprint(
        repo, "src/closed.py:3"
    )
    assert findings.location_fingerprint(repo, "src/open.py:4") is None


def test_location_fingerprint_skips_a_binary_file(tmp_path):
    repo, _ = _repo_with_store(tmp_path, SOURCE)
    (repo / "src" / "blob.bin").write_bytes(b"\xff\xfe\x00")
    assert findings.location_fingerprint(repo, "src/blob.bin:1") is None


def test_new_finding_records_location_and_its_fingerprint(tmp_path):
    repo, store = _repo_with_store(tmp_path, SOURCE)
    path = findings.new_finding(
        store, "security", "high", "security", "src/auth.py", "Bad", location="src/auth.py:2-3"
    )
    fm, _, _ = findings.parse_finding(path.read_text(encoding="utf-8"))
    assert fm["location"] == "src/auth.py:2-3"
    assert fm["location_sha"] == findings.location_fingerprint(repo, "src/auth.py:2-3")


def test_location_survives_resolution_into_the_exported_row(tmp_path):
    """SARIF places a resolved result by `location`; the ledger files it in `extra`.

    `location` is not in `_KNOWN_FM`, so `_record_from_finding` moves it under
    `extra` — reading only the top level exported an empty location for every
    resolved finding that recorded one, and a consumer then falls back to
    free-text `area`, which often resolves to no file at all.
    """
    repo, store = _repo_with_store(tmp_path, SOURCE)
    path = findings.new_finding(
        store, "security", "high", "security", "src/auth.py", "Bad", location="src/auth.py:2-3"
    )
    findings.resolve_finding(store, path.stem, "fixed", notes="done")
    (row,) = [r for r in findings.gather_findings(store, status="fixed") if r["id"] == path.stem]
    assert row["location"] == "src/auth.py:2-3"
    assert repo.exists()


def test_location_is_not_part_of_the_content_hashed_id(tmp_path):
    """Folding a line range into the id would rehash the same defect after any
    unrelated edit above it, and a re-file would land as a second finding."""
    _, store = _repo_with_store(tmp_path, SOURCE)
    with_loc = findings.new_finding(
        store, "security", "high", "security", "src/auth.py", "Bad", location="src/auth.py:2-3"
    )
    assert with_loc.stem == findings.finding_id("security", "src/auth.py", "Bad")


def test_a_location_that_cannot_be_fingerprinted_still_files_the_finding(tmp_path):
    _, store = _repo_with_store(tmp_path, SOURCE)
    path = findings.new_finding(
        store, "security", "high", "security", "the CI pipeline", "Bad", location="the CI pipeline"
    )
    fm, _, _ = findings.parse_finding(path.read_text(encoding="utf-8"))
    assert fm["location"] == "the CI pipeline"
    assert "location_sha" not in fm


def test_recheck_reports_each_provenance_state(tmp_path):
    _, store = _repo_with_store(tmp_path, SOURCE)
    findings.new_finding(
        store, "security", "high", "security", "a", "Stable", location="src/auth.py:2-3"
    )
    findings.new_finding(
        store, "security", "high", "security", "b", "Moving", location="src/auth.py:3-4"
    )
    findings.new_finding(
        store, "security", "high", "security", "e", "Cut short", location="src/auth.py:3-5"
    )
    findings.new_finding(
        store, "security", "high", "security", "c", "Vanishing", location="src/auth.py:5"
    )
    findings.new_finding(store, "security", "high", "security", "d", "Bare")

    (tmp_path / "src" / "auth.py").write_text("one\ntwo\nthree\nFOUR\n", encoding="utf-8")
    states = {r["title"]: r["state"] for r in findings.recheck_locations(store)}
    assert states == {
        "Stable": "unchanged",
        "Moving": "changed",
        "Cut short": "missing",
        "Vanishing": "missing",
        "Bare": "unfingerprinted",
    }


def test_recheck_follows_every_ref_not_only_the_location(tmp_path):
    """A claim that rests on a guard elsewhere goes stale when the guard moves."""
    repo, store = _repo_with_store(tmp_path, SOURCE)
    (repo / "src" / "guard.py").write_text("check()\n", encoding="utf-8")
    (repo / "src" / "entry.py").write_text("route()\n", encoding="utf-8")
    for area, ref in (("a", "src/guard.py:1"), ("b", "src/entry.py:1"), ("c", "src/auth.py:3")):
        findings.new_finding(
            store,
            "security",
            "high",
            "security",
            area,
            f"rests on {ref}",
            location="src/auth.py:1-2",
            refs=[ref],
        )

    def states():
        return {r["title"]: r["state"] for r in findings.recheck_locations(store)}

    assert set(states().values()) == {"unchanged"}
    (repo / "src" / "guard.py").write_text("skip_check()\n", encoding="utf-8")
    (repo / "src" / "entry.py").unlink()
    assert states() == {
        "rests on src/guard.py:1": "changed",
        "rests on src/entry.py:1": "missing",
        "rests on src/auth.py:3": "unchanged",
    }


def test_recheck_counts_a_ref_sha_as_provenance_and_a_bad_refs_value_as_none(tmp_path):
    repo, store = _repo_with_store(tmp_path, SOURCE)
    findings.new_finding(
        store, "security", "high", "security", "a", "Ref only", refs=["src/auth.py:2"]
    )
    findings.new_finding(
        store, "security", "high", "security", "b", "Unhashable ref", refs=["../gone.py:1"]
    )
    damaged = findings.new_finding(
        store, "security", "high", "security", "c", "Damaged", location="src/auth.py:1"
    )
    text = damaged.read_text(encoding="utf-8")
    damaged.write_text(text.replace("verification: unverified", "refs: [oops"), encoding="utf-8")
    states = {r["title"]: r["state"] for r in findings.recheck_locations(store)}
    assert states == {
        "Ref only": "unchanged",
        "Unhashable ref": "unfingerprinted",
        "Damaged": "unfingerprinted",
    }
    assert repo.exists()


@pytest.mark.usefixtures("json_on_a_small_stack")
def test_refs_nested_too_deep_are_malformed_refs_like_any_other(tmp_path, capsys):
    """`json` gives up with a RecursionError there, which ended both commands."""
    _, store = _repo_with_store(tmp_path, SOURCE)
    _hand_written(store, f"verification: verified\nrefs: {_TOO_DEEP}\n")
    assert findings.main(["validate", "--root", str(store)]) == 1
    assert "malformed refs: " in "".join(capsys.readouterr())
    assert findings.main(["recheck", "--root", str(store)]) == 0
    assert "1 open; 1 unfingerprinted" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("location", "refs"),
    [
        ("src/gone.py:4", ["src/auth.py:2"]),
        ("the CI pipeline", ["src/auth.py:2"]),
        ("src/auth.py:1", ["src/auth.py:2", "src/gone.py:4"]),
    ],
    ids=["location-of-a-file-that-is-not-there", "location-in-words", "one-ref-of-two"],
)
def test_an_anchor_that_was_never_read_does_not_let_the_others_skip_the_finding(
    tmp_path, location, refs
):
    """`unchanged` licenses a skip, so it says that of every place the finding cites. A ref
    that still matched said it for a location whose source nobody had fingerprinted."""
    repo, store = _repo_with_store(tmp_path, SOURCE)
    _filed(store, location=location, refs=refs)

    def state():
        return [r["state"] for r in findings.recheck_locations(store)]

    assert state() == ["unfingerprinted"]
    # What is known to have moved is still named as that.
    (repo / "src" / "auth.py").write_text("1\n2\n", encoding="utf-8")
    assert state() == ["changed"]
    (repo / "src" / "auth.py").unlink()
    assert state() == ["missing"]


def test_recheck_never_skips_a_finding_with_an_unfingerprinted_anchor(tmp_path):
    """review-630f3746: one fingerprinted ref must not vouch for a location it cannot see.

    A directory location is stored without a sha, so the cited files can change
    under it while the ref's bytes stay put. Reading that as `unchanged` exempts
    the finding from adjudication on the strength of its secondary evidence.
    """
    repo, store = _repo_with_store(tmp_path, SOURCE)
    findings.new_finding(
        store,
        "security",
        "high",
        "security",
        "a",
        "Directory location",
        location="src",
        refs=["src/auth.py:1-2"],
    )
    findings.new_finding(
        store,
        "security",
        "high",
        "security",
        "b",
        "Unhashable ref",
        location="src/auth.py:1-2",
        refs=["../gone.py:1"],
    )
    states = {r["title"]: r["state"] for r in findings.recheck_locations(store)}
    assert states == {
        "Directory location": "unfingerprinted",
        "Unhashable ref": "unfingerprinted",
    }
    assert repo.exists()


def test_cli_recheck_prints_rows_and_a_tally(tmp_path, capsys):
    _, store = _repo_with_store(tmp_path, SOURCE)
    findings.new_finding(
        store, "security", "high", "security", "a", "Stable", location="src/auth.py:2-3"
    )
    assert findings.main(["recheck", "--root", str(store)]) == 0
    out = capsys.readouterr().out
    assert "unchanged" in out
    assert "1 open; 1 unchanged" in out

    assert findings.main(["recheck", "--root", str(store), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["state"] == "unchanged"


def test_cli_new_accepts_a_location(tmp_path, capsys):
    _, store = _repo_with_store(tmp_path, SOURCE)
    rc = findings.main(
        [
            "new",
            "--root",
            str(store),
            "--auditor",
            "security",
            "--severity",
            "high",
            "--category",
            "security",
            "--area",
            "src/auth.py",
            "--location",
            "src/auth.py:2-3",
            "--body",
            BODY,
            "Bad",
        ]
    )
    assert rc == 0
    written = Path(capsys.readouterr().out.strip())
    assert "location_sha:" in written.read_text(encoding="utf-8")


# ── verification and refs ────────────────────────────────────────────────────


def _filed(store, **kw):
    return findings.new_finding(
        store,
        "security",
        "high",
        "security",
        kw.pop("area", "src/auth.py"),
        "Bad",
        kw.pop("body", BODY),
        **kw,
    )


def _fm(path):
    return findings.parse_finding(path.read_text(encoding="utf-8"))[0]


def test_a_new_finding_is_unverified_unless_told_otherwise(tmp_path):
    _, store = _repo_with_store(tmp_path, SOURCE)
    fm = _fm(_filed(store))
    assert fm["verification"] == "unverified"
    assert "refs" not in fm


@pytest.mark.parametrize(
    "kw",
    [
        {},
        {"location": "the CI pipeline"},
        {"refs": ["../outside.py:1-2"]},
        {"location": "src/auth.py:9-12"},
        {"refs": ["src/auth.py:3-100"]},
    ],
    ids=[
        "no-anchor",
        "unfingerprintable-location",
        "ref-outside-the-root",
        "range-past-eof",
        "range-ending-past-eof",
    ],
)
def test_verified_without_a_fingerprinted_anchor_is_refused(tmp_path, kw):
    _, store = _repo_with_store(tmp_path, SOURCE)
    with pytest.raises(findings.FindingError, match="needs a fingerprinted anchor"):
        _filed(store, verification="verified", **kw)
    assert not list(store.glob("*/open/*.md"))


def test_a_finding_rests_on_the_project_that_holds_its_store(tmp_path):
    """A project inside a larger repository. The store read its anchors from the top of the
    repository, so a file outside the project, or one of the same name, made it `verified`."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "app.py").write_text("outside\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("outside\n", encoding="utf-8")
    project = tmp_path / "packages" / "api"
    project.mkdir(parents=True)
    (project / "app.py").write_text("inside\n", encoding="utf-8")
    store = project / findings.DEFAULT_ROOT
    for anchor in ("other.py:1", "../../other.py:1"):
        with pytest.raises(findings.FindingError, match="fingerprinted anchor"):
            _new(store, location=anchor, refs=[anchor], verification="verified")
    path = _new(store, location="app.py:1", verification="verified")
    fm = findings.parse_frontmatter(path.read_text(encoding="utf-8"))[0]
    assert fm["location_sha"] == findings.location_fingerprint(project, "app.py:1")
    assert [row["state"] for row in findings.recheck_locations(store)] == ["unchanged"]

    # In another place there is only the repository to go by.
    path = _new(tmp_path / "store", location="other.py:1", verification="verified")
    assert "location_sha: " in path.read_text(encoding="utf-8")


def _nested_store(tmp_path: Path) -> tuple[Path, Path, Path]:
    """(repo, project, store) of a project inside a repository, with one `app.py` in each."""
    (tmp_path / ".git").mkdir()
    project = tmp_path / "packages" / "api"
    project.mkdir(parents=True)
    for folder in (tmp_path, project):
        (folder / "app.py").write_text("same\n", encoding="utf-8")
    return tmp_path, project, project / findings.DEFAULT_ROOT


def _filed_before_verification(path: Path) -> None:
    """Make the finding at `path` one from before the key was recorded."""
    text = path.read_text(encoding="utf-8")
    assert text.count("verification: unverified\n") == 1
    path.write_text(text.replace("verification: unverified\n", ""), encoding="utf-8")


def test_recheck_reads_an_older_finding_where_it_was_read_then(tmp_path):
    """Its path began at the top of the repository. With the same text in the project, it
    was `unchanged` whatever became of the file that it is about."""
    repo, project, store = _nested_store(tmp_path)
    _filed_before_verification(_new(store, title="older", location="app.py:1"))
    _new(store, title="newer", location="app.py:1")

    def states() -> dict[str, str]:
        return {r["title"]: r["state"] for r in findings.recheck_locations(store)}

    assert states() == {"older": "unchanged", "newer": "unchanged"}
    (repo / "app.py").write_text("fixed\n", encoding="utf-8")
    assert states() == {"older": "changed", "newer": "unchanged"}
    (project / "app.py").write_text("fixed as well\n", encoding="utf-8")
    assert states() == {"older": "changed", "newer": "changed"}


def test_sarif_names_a_file_from_the_top_of_the_repository(tmp_path, capsys):
    """Its reader has the repository and does not know the project the store is in.

    An `area` is no coordinate: whoever filed it chose what it begins at, so it stays.
    """
    repo, _, store = _nested_store(tmp_path)
    _filed_before_verification(_new(store, title="older", location="app.py:1"))
    _new(store, title="newer", location="app.py:1")
    _new(store, title="no location", area="app.py:1")
    _new(repo / findings.DEFAULT_ROOT, title="at the top", location="./app.py:1")

    def uris(root: Path) -> dict[str, str]:
        assert findings.main(["export", "--root", str(root), "--format", "sarif"]) == 0
        return {
            r["message"]["text"]: r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
            for r in json.loads(capsys.readouterr().out)["runs"][0]["results"]
        }

    assert uris(store) == {
        "older": "app.py",
        "newer": "packages/api/app.py",
        "no location": "app.py",
    }
    assert uris(repo / findings.DEFAULT_ROOT) == {"at the top": "./app.py"}


def test_verified_rests_on_a_fingerprinted_location_or_ref(tmp_path):
    repo, store = _repo_with_store(tmp_path, SOURCE)
    by_location = _fm(_filed(store, verification="verified", location="src/auth.py:2-3"))
    assert by_location["verification"] == "verified"
    by_ref = _fm(_filed(store, area="b", verification="verified", refs=["src/auth.py:4"]))
    sha = findings.location_fingerprint(repo, "src/auth.py:4")
    assert findings.parse_refs(by_ref["refs"]) == [("src/auth.py:4", sha)]
    assert findings.validate_store(store) == []


def test_a_finding_is_verified_later_on_the_terms_it_is_filed_on(tmp_path):
    """And one that was resolved meanwhile is not written back among the open ones."""
    _, store = _repo_with_store(tmp_path, SOURCE)
    written: list[str] = []
    anchored = _filed(store, location="src/auth.py:2-3", written=written)
    before = _fm(anchored)
    findings.verify(store, anchored, written[0])
    assert _fm(anchored) == before | {"verification": "verified"}
    bare = _filed(store, area="b", written=written)
    with pytest.raises(findings.FindingError, match="needs a fingerprinted anchor"):
        findings.verify(store, bare, written[1])
    assert _fm(bare)["verification"] == "unverified"
    findings.resolve_finding(store, anchored.stem, "fixed", "bound")
    findings.verify(store, anchored, written[0])
    assert not anchored.exists()


def _sha256(path: Path) -> str:
    """What `sha256sum` prints for it."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


# What another session can have made of a finding since it was read.
_SINCE = {
    "verified": {"verification": "verified"},
    "another claim": {"body": "Another claim."},
    "moved": {"location": "src/auth.py:4"},
}


@pytest.mark.parametrize("since", _SINCE)
def test_new_if_sha256_replaces_only_the_finding_that_was_read(tmp_path, capsys, since):
    """`--force` takes whatever is there: it wrote over what another session had filed."""
    _, store = _repo_with_store(tmp_path, SOURCE)

    def refile(*more: str) -> int:
        filing = ["--auditor", "security", "--severity", "high", "--category", "security"]
        where = ["--root", str(store), "--area", "src/auth.py", "--location", "src/auth.py:4"]
        return findings.main(["new", *where, *filing, "--body", BODY, *more, "Bad"])

    assert refile("--if-sha256", "0" * 64) == 1
    assert "is not open: it was resolved since, or never filed" in capsys.readouterr().err
    path = _filed(store, location="src/auth.py:2-3", found="2026-01-02")
    read = _sha256(path)
    _filed(store, **{"location": "src/auth.py:2-3"} | _SINCE[since], force=True)
    theirs = path.read_text(encoding="utf-8")
    for not_that in (read, ""):
        assert refile("--if-sha256", not_that) == 1
        assert "is not the one that was read" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == theirs
    assert refile("--if-sha256", _sha256(path), "--verification", "verified") == 0
    held = _fm(path)
    assert (held["location"], held["verification"]) == ("src/auth.py:4", "verified")
    assert held["found"] == "2026-01-02"
    read = _sha256(path)
    findings.resolve_finding(store, path.stem, "fixed", "bound")
    assert refile("--if-sha256", read) == 1
    assert not path.exists()
    assert [r["id"] for r in findings.read_ledger(store)] == [path.stem]
    with pytest.raises(SystemExit):
        refile("--if-sha256", read, "--force")


def test_new_if_sha256_keeps_the_text_unless_it_is_given_another(tmp_path):
    """Whoever judged the finding again has read its text, and may have nothing to add."""
    _, store = _repo_with_store(tmp_path, SOURCE)
    path = _filed(store, location="src/auth.py:2-3")
    where = ["--root", str(store), "--area", "src/auth.py", "--location", "src/auth.py:4"]
    filing = ["--auditor", "security", "--severity", "high", "--category", "security", "Bad"]
    text = findings.parse_finding(path.read_text(encoding="utf-8"))[2]
    assert "Token compared with" in text
    assert findings.main(["new", *where, "--if-sha256", _sha256(path), *filing]) == 0
    assert _fm(path)["location"] == "src/auth.py:4"
    assert findings.parse_finding(path.read_text(encoding="utf-8"))[2] == text
    other = ["--body", "## Problem\nThe comparison leaks its timing."]
    assert findings.main(["new", *where, "--if-sha256", _sha256(path), *other, *filing]) == 0
    now = findings.parse_finding(path.read_text(encoding="utf-8"))[2]
    assert "leaks its timing" in now
    assert "Token compared with" not in now


def test_a_file_left_behind_by_a_resolution_is_not_filed_or_verified_again(tmp_path, monkeypatch):
    """The record is written first and the open file removed after it. Where that fails, the
    finding is resolved all the same."""
    _, store = _repo_with_store(tmp_path, SOURCE)
    written: list[str] = []
    path = _filed(store, location="src/auth.py:2-3", written=written)
    with monkeypatch.context() as patched:

        def stuck(*_args, **_kwargs):
            raise OSError(16, "Device or resource busy")

        patched.setattr(Path, "unlink", stuck)
        with pytest.raises(OSError, match="busy"):
            findings.resolve_finding(store, path.stem, "fixed", "bound")
    assert path.exists()
    findings.verify(store, path, written[0])
    with pytest.raises(findings.FindingError, match="is not open: it was resolved since"):
        _filed(store, location="src/auth.py:4", if_sha256=_sha256(path))
    assert path.read_text(encoding="utf-8") == written[0]


@pytest.mark.parametrize("since", _SINCE)
def test_resolve_if_sha256_leaves_a_finding_that_is_not_the_one_read(tmp_path, capsys, since):
    """Whoever refutes a finding looked at it before, and another session can have put its
    own there in the meantime. The record cannot be taken back."""
    _, store = _repo_with_store(tmp_path, SOURCE)
    path = _filed(store, location="src/auth.py:2-3")
    settle = ["resolve", "--root", str(store), path.stem, "--status", "invalid", "--notes", "no"]
    read = _sha256(path)
    _filed(store, **{"location": "src/auth.py:2-3"} | _SINCE[since], force=True)
    for not_that in (read, ""):
        assert findings.main([*settle, "--if-sha256", not_that]) == 1
        assert "is not the one that was read" in capsys.readouterr().err
    assert path.exists()
    assert findings.read_ledger(store) == []
    read = _sha256(path)
    assert findings.main([*settle, "--if-sha256", read]) == 0
    assert not path.exists()
    assert findings.main([*settle, "--if-sha256", read]) == 1
    assert "already resolved" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        findings.main([*settle, "--if-sha256", read, "--force"])


def test_an_unknown_verification_value_is_refused(tmp_path):
    _, store = _repo_with_store(tmp_path, SOURCE)
    with pytest.raises(findings.FindingError, match="verification must be one of"):
        _filed(store, verification="probably")


def test_a_ref_with_spaces_and_commas_in_its_path_round_trips(tmp_path):
    repo, store = _repo_with_store(tmp_path, SOURCE)
    (repo / "src" / "a b, c.py").write_text("x\ny\n", encoding="utf-8")
    fm = _fm(_filed(store, refs=["src/a b, c.py:1-2", "src/auth.py:1"]))
    assert findings.parse_refs(fm["refs"]) == [
        ("src/a b, c.py:1-2", findings.location_fingerprint(repo, "src/a b, c.py:1-2")),
        ("src/auth.py:1", findings.location_fingerprint(repo, "src/auth.py:1")),
    ]
    assert findings.validate_store(store) == []


def test_a_ref_outside_the_repository_is_stored_without_a_sha(tmp_path):
    _, store = _repo_with_store(tmp_path, SOURCE)
    (tmp_path.parent / "outside.py").write_text("x\n", encoding="utf-8")
    fm = _fm(_filed(store, refs=["../outside.py:1"]))
    assert findings.parse_refs(fm["refs"]) == [("../outside.py:1", "")]
    assert json.loads(fm["refs"]) == ["../outside.py:1"]


def test_a_ref_that_names_no_line_is_refused(tmp_path):
    _, store = _repo_with_store(tmp_path, SOURCE)
    with pytest.raises(findings.FindingError, match="ref must be path:LINE"):
        _filed(store, refs=["src/auth.py"])


def test_refs_are_redacted_before_they_are_written(tmp_path):
    _, store = _repo_with_store(tmp_path, SOURCE)
    token = "gh" + "p_" + "A" * 36
    text = _filed(store, refs=[f"src/{token}.py:1"]).read_text(encoding="utf-8")
    assert token not in text


def test_verification_and_refs_survive_resolution_under_extra(tmp_path):
    _, store = _repo_with_store(tmp_path, SOURCE)
    path = _filed(store, verification="verified", refs=["src/auth.py:2-3"])
    findings.resolve_finding(store, path.stem, "fixed", notes="done")
    (record,) = findings.read_ledger(store)
    assert record["extra"]["verification"] == "verified"
    assert findings.parse_refs(record["extra"]["refs"])[0][0] == "src/auth.py:2-3"
    assert findings.validate_store(store) == []


def _hand_written(store, extra: str) -> Path:
    path = store / "security" / "open" / "security-0000aaaa.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\nid: security-0000aaaa\nauditor: security\nseverity: high\n"
        f"category: security\narea: a\nstatus: open\nfound: 2026-01-01\n{extra}---\n\n"
        f"# Bad\n\n{BODY}",
        encoding="utf-8",
    )
    return path


def test_a_legacy_finding_without_the_keys_validates(tmp_path):
    _, store = _repo_with_store(tmp_path, SOURCE)
    assert findings.validate_file(_hand_written(store, "")) == []


_SHA = "abcdef0123456789"


def test_a_fingerprint_of_source_that_has_changed_is_still_a_valid_record(tmp_path):
    """`validate` judges the record. Whether its source moved is what `recheck` says."""
    _, store = _repo_with_store(tmp_path, SOURCE)
    for extra in (
        f"location: src/auth.py:1\nlocation_sha: {_SHA}\n",
        f'refs: ["src/auth.py:1@{_SHA}"]\n',
    ):
        path = _hand_written(store, f"verification: verified\n{extra}")
        assert findings.validate_file(path) == []
        assert [r["state"] for r in findings.recheck_locations(store)] == ["changed"]


@pytest.mark.parametrize(
    ("extra", "error"),
    [
        ("verification: probably\n", "invalid verification 'probably'"),
        ("verification: verified\n", "no anchor is fingerprinted"),
        ('verification: verified\nrefs: ["src/auth.py:1"]\n', "no anchor is fingerprinted"),
        ("refs: [src/auth.py:1]\n", "malformed refs"),
        ('refs: {"a": 1}\n', "malformed refs: refs must be a JSON array"),
        ("refs: [1]\n", "malformed refs: 1 is not path:START-END"),
        ('refs: ["src/auth.py"]\n', "malformed refs: 'src/auth.py' is not"),
        ("verification: verified\nrefs: [1]\n", "no anchor is fingerprinted"),
        # A fingerprint is one of the coordinate beside it, and of nothing without one.
        (f"verification: verified\nlocation_sha: {_SHA}\n", "no anchor is fingerprinted"),
        (
            f"verification: verified\nlocation: the CI pipeline\nlocation_sha: {_SHA}\n",
            "no anchor is fingerprinted",
        ),
        (
            "verification: verified\nlocation: src/auth.py:1\nlocation_sha: none\n",
            "no anchor is fingerprinted",
        ),
    ],
)
def test_validate_rejects_a_bad_verification_or_refs_value(tmp_path, extra, error):
    _, store = _repo_with_store(tmp_path, SOURCE)
    errors = findings.validate_file(_hand_written(store, extra))
    assert any(error in e for e in errors), errors


def test_cli_new_takes_refs_and_verification(tmp_path, capsys):
    repo, store = _repo_with_store(tmp_path, SOURCE)
    base = [
        "new",
        "--root",
        str(store),
        "--auditor",
        "security",
        "--severity",
        "high",
        "--category",
        "security",
        "--area",
        "src/auth.py",
        "--body",
        BODY,
    ]
    rc = findings.main(
        [
            *base,
            "--ref",
            "src/auth.py:1",
            "--ref",
            "src/auth.py:4-5",
            "--verification",
            "verified",
            "Bad",
        ]
    )
    assert rc == 0
    fm = _fm(Path(capsys.readouterr().out.strip()))
    assert fm["verification"] == "verified"
    assert [spec for spec, _ in findings.parse_refs(fm["refs"])] == [
        "src/auth.py:1",
        "src/auth.py:4-5",
    ]
    assert findings.main([*base, "--verification", "verified", "Other"]) == 1
    assert "needs a fingerprinted anchor" in capsys.readouterr().err
    assert repo.exists()


def test_the_index_shows_each_open_findings_verification(tmp_path):
    _, store = _repo_with_store(tmp_path, SOURCE)
    verified = _filed(store, verification="verified", location="src/auth.py:2")
    unverified = _filed(store, area="b")
    legacy = _hand_written(store, "")
    lines = {
        fid: next(line for line in findings.build_index(store).splitlines() if f"[{fid}]" in line)
        for fid in (verified.stem, unverified.stem, legacy.stem)
    }
    assert lines[verified.stem].endswith(" · verified")
    assert lines[unverified.stem].endswith(" · unverified")
    assert lines[legacy.stem].endswith(" · —")


def test_cli_export_renders_the_store_without_mutating_it(tmp_path, capsys):
    """Export is a pure read, so a CI step can run it against the tree it reports on."""
    _new(tmp_path, auditor="security", area="src/auth.py:42", title="Token compared with ==")
    before = sorted(p.name for p in tmp_path.rglob("*"))

    assert findings.main(["export", "--root", str(tmp_path), "--format", "sarif"]) == 0
    sarif = json.loads(capsys.readouterr().out)
    result = sarif["runs"][0]["results"][0]
    assert result["level"] == "error"
    assert result["locations"][0]["physicalLocation"]["region"]["startLine"] == 42

    assert findings.main(["export", "--root", str(tmp_path), "--format", "junit"]) == 0
    assert '<testsuites name="nitpicker"' in capsys.readouterr().out

    assert findings.main(["export", "--root", str(tmp_path), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["open"] == 1

    assert sorted(p.name for p in tmp_path.rglob("*")) == before


def test_cli_export_honours_the_same_filters_as_list(tmp_path, capsys):
    _new(tmp_path, auditor="security", area="a.py", title="One")
    _new(tmp_path, auditor="tests", area="b.py", title="Two")
    assert (
        findings.main(["export", "--root", str(tmp_path), "--format", "json", "--auditor", "tests"])
        == 0
    )
    data = json.loads(capsys.readouterr().out)
    assert [f["auditor"] for f in data["findings"]] == ["tests"]


def test_cli_new_list_resolve_index(tmp_path, capsys):
    rc = findings.main(
        [
            "new",
            "--root",
            str(tmp_path),
            "--auditor",
            "security",
            "--severity",
            "high",
            "--category",
            "security",
            "--area",
            "src/auth.py",
            "--body",
            BODY,
            "Token compared with ==",
        ]
    )
    assert rc == 0
    fid = findings.finding_id("security", "src/auth.py", "Token compared with ==")

    rc = findings.main(["list", "--root", str(tmp_path)])
    assert rc == 0
    assert fid in capsys.readouterr().out

    rc = findings.main(
        ["resolve", "--root", str(tmp_path), fid, "--status", "fixed", "--notes", "done"]
    )
    assert rc == 0

    rc = findings.main(["validate", "--root", str(tmp_path)])
    assert rc == 0

    rc = findings.main(["index", "--root", str(tmp_path)])
    assert rc == 0
    assert (tmp_path / "INDEX.md").exists()


# ── hostile input and lifecycle guards ────────────────────────────────────────


def test_new_refuses_to_overwrite_existing_finding(tmp_path):
    path = _new(tmp_path)
    original = path.read_text(encoding="utf-8")
    with pytest.raises(findings.FindingError, match="already exists"):
        _new(tmp_path, severity="low", body="")
    assert path.read_text(encoding="utf-8") == original
    # --force overwrites deliberately
    forced = _new(tmp_path, severity="low", body="", force=True)
    assert forced == path
    assert "severity: low" in path.read_text(encoding="utf-8")


def _open_with_foreign_key(tmp_path, found="2026-01-02"):
    """An open finding from January with an anchor, a ref, and a key that filing never writes."""
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    root = tmp_path / "docs" / "audit" / "findings"
    path = _new(root, location="a.py:1", refs=["a.py:1"], verification="verified")
    text = path.read_text(encoding="utf-8").replace("found: 2026-07-08", f"found: {found}")
    path.write_text(text.replace("status: open", "status: open\ncve: CVE-2026-1"), encoding="utf-8")
    return root, path


def test_new_force_keeps_the_date_and_the_keys_that_filing_does_not_decide(tmp_path):
    root, path = _open_with_foreign_key(tmp_path)
    before, _, _ = findings.parse_finding(path.read_text(encoding="utf-8"))
    (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")
    assert _new(root, severity="low", location="a.py:1", found=None, force=True) == path
    after, _, _ = findings.parse_finding(path.read_text(encoding="utf-8"))
    assert (after["found"], after["cve"]) == ("2026-01-02", "CVE-2026-1")
    # what filing decides is the new filing's alone, a ref it does not name included
    assert after["severity"] == "low"
    assert after["location_sha"] != before["location_sha"]
    assert (after["verification"], after.get("refs")) == ("unverified", None)
    assert findings.validate_file(path) == []


@pytest.mark.parametrize(
    ("written", "value"),
    [("'\"Security Team\"'", '"Security Team"'), ("' padded '", " padded "), ("''", "")],
)
def test_a_key_added_by_hand_keeps_its_value_whatever_the_parser_strips(tmp_path, written, value):
    root, path = _open_with_foreign_key(tmp_path)
    text = path.read_text(encoding="utf-8").replace("cve: CVE-2026-1", f"cve: {written}")
    path.write_text(text, encoding="utf-8")
    assert findings.validate_file(path) == []
    for _ in range(2):  # and the second time over what the first one wrote
        _new(root, force=True)
        text = path.read_text(encoding="utf-8")
        assert findings.parse_finding(text)[0]["cve"] == value
        assert f"\ncve: {written}\n" in text  # no trailing space for an editor to strip
    findings.resolve_finding(root, path.stem, "fixed", "done")
    assert findings.parse_finding(findings.show_finding(root, path.stem))[0]["cve"] == value


def test_new_force_takes_a_date_that_it_is_given(tmp_path):
    root, path = _open_with_foreign_key(tmp_path)
    _new(root, found="2026-03-04", force=True)
    assert findings.parse_finding(path.read_text(encoding="utf-8"))[0]["found"] == "2026-03-04"


def test_new_force_repairs_a_finding_that_cannot_be_kept(tmp_path):
    root, path = _open_with_foreign_key(tmp_path, found="last week")
    _new(root, found=None, force=True)
    assert findings.validate_file(path) == []  # a date that is none is not carried on
    path.write_bytes(b"---\nid: \xff\n---\n")
    _new(root, found=None, force=True)
    assert findings.validate_file(path) == []


def test_new_refuses_overwrite_of_resolved_finding(tmp_path):
    path = _new(tmp_path)
    findings.resolve_finding(tmp_path, path.stem, "fixed", "done")
    with pytest.raises(findings.FindingError, match="already exists"):
        _new(tmp_path)


def test_new_rejects_path_traversal_auditor(tmp_path):
    with pytest.raises(findings.FindingError, match="invalid auditor"):
        _new(tmp_path, auditor="../../escape")
    assert not (tmp_path.parent / "escape").exists()


def test_new_rejects_newline_injection_in_fields(tmp_path):
    with pytest.raises(findings.FindingError, match="single-line"):
        _new(tmp_path, area="x\nseverity: critical")
    with pytest.raises(findings.FindingError, match="single-line"):
        _new(tmp_path, title="t\nstatus: fixed")


def test_resolve_rejects_glob_metacharacters_in_id(tmp_path):
    _new(tmp_path)
    with pytest.raises(findings.FindingError, match="malformed finding id"):
        findings.resolve_finding(tmp_path, "*", "fixed", "n/a")


def test_resolve_already_resolved_requires_force(tmp_path):
    path = _new(tmp_path)
    fid = path.stem
    findings.resolve_finding(tmp_path, fid, "fixed", "done")
    with pytest.raises(findings.FindingError, match="already resolved"):
        findings.resolve_finding(tmp_path, fid, "invalid", "again")
    findings.resolve_finding(tmp_path, fid, "invalid", "again", force=True)
    rec = findings.resolved_records(tmp_path)[fid]
    assert rec["status"] == "invalid"
    # re-resolve replaced the ledger record rather than duplicating it
    assert sum(1 for r in findings.read_ledger(tmp_path) if r.get("id") == fid) == 1


def test_store_survives_non_utf8_file(tmp_path):
    _new(tmp_path)
    corrupt = tmp_path / "security" / "open" / "security-deadbeef.md"
    corrupt.write_bytes(b"\xff\xfe")
    errors = findings.validate_store(tmp_path)
    assert any("cannot read" in e for e in errors)
    # index generation skips the corrupt file instead of crashing
    out = findings.build_index(tmp_path)
    assert "Token compared with ==" in out


V1_FENCED_DOC = """# Security Findings
Generated: 2026-04-24

## Open Findings

### High

#### [N-200] Secret committed
Category: security
Area: src/cfg.py
Problem: A secret is hardcoded.
Evidence: the config contains
```python
secret = 1
```
Impact: Credential leak.
Fix: Move to env.
"""


def test_migrate_preserves_fenced_content(tmp_path):
    src = tmp_path / "security-findings.md"
    src.write_text(V1_FENCED_DOC, encoding="utf-8")
    root = tmp_path / "findings"
    assert findings.migrate_v1(src, root) == 1
    text = (root / "security" / "open" / "N-200.md").read_text(encoding="utf-8")
    assert "secret = 1" in text
    assert "Credential leak." in text
    assert findings.validate_file(root / "security" / "open" / "N-200.md") == []


# ── markdown formatting of generated files ───────────────────────────────────


def test_index_table_padded_to_column_width(tmp_path):
    _new(tmp_path)
    _new(
        tmp_path,
        auditor="tests",
        severity="critical",
        title="Assertion-free test",
        area="tests/test_x.py",
        category="tests",
    )
    out = findings.build_index(tmp_path)
    table = [ln for ln in out.splitlines() if ln.startswith("|")]
    assert len(table) >= 4
    # every row has identical length and identical pipe positions
    positions = [tuple(i for i, ch in enumerate(ln) if ch == "|") for ln in table]
    assert len(set(positions)) == 1
    # prettier style: "| Auditor  | ..." with space-padded pipes and dash-filled separator
    assert table[0].startswith("| Auditor")
    sep = table[1]
    cells = [c.strip() for c in sep.strip("|").split("|")]
    assert cells and all(c and set(c) == {"-"} for c in cells)
    assert sep.startswith("| -") and sep.endswith("- |")


def test_rendered_body_has_blank_lines_after_headings(tmp_path):
    path = _new(tmp_path, body="## Problem\np\n## Evidence\ne\n## Impact\ni\n## Fix\nf\n")
    text = path.read_text(encoding="utf-8")
    assert "## Problem\n\np" in text
    assert "## Evidence\n\ne" in text
    assert "\n\n\n" not in text
    assert text.endswith("\n") and not text.endswith("\n\n")


def test_resolve_rejects_malformed_date(tmp_path):
    """A bad --date must be rejected before it lands in the append-only ledger."""
    path = _new(tmp_path)
    with pytest.raises(findings.FindingError, match="invalid --date"):
        findings.resolve_finding(tmp_path, path.stem, "fixed", "done", date="not-a-date")
    # the open file is untouched and nothing was written to the ledger
    assert path.exists()
    assert findings.read_ledger(tmp_path) == []


def test_baseline_write_read_roundtrip_and_clear(tmp_path):
    p1 = _new(tmp_path)
    findings.write_baseline(tmp_path, [p1.stem], "2026-07-10")
    assert findings.read_baseline(tmp_path) == {p1.stem}
    assert findings.baseline_path(tmp_path).exists()
    assert findings.clear_baseline(tmp_path) is True
    assert findings.read_baseline(tmp_path) == set()
    assert findings.clear_baseline(tmp_path) is False


def _baselined_and_new(root, capsys):
    """The ids of a finding that is in the baseline and of one filed after it."""
    old = _new(root)
    assert findings.main(["baseline", "--root", str(root)]) == 0
    # a genuinely new finding filed after the baseline gets a new content-hash id
    new = _new(root, auditor="docs", title="Stale README", area="README.md", category="docs")
    capsys.readouterr()
    return old.stem, new.stem


def _list(root, capsys, *args):
    """What `list` prints on stdout, by line, once it has succeeded in silence on stderr."""
    assert findings.main(["list", "--root", str(root), *args]) == 0
    out, err = capsys.readouterr()
    assert err == ""
    return out.splitlines()


def test_cli_list_hides_a_baselined_finding_and_counts_it(tmp_path, capsys):
    """release-gate ratchet: a pre-existing finding is baselined away, a NEW one is not."""
    _old, new = _baselined_and_new(tmp_path, capsys)
    assert _list(tmp_path, capsys, "--status", "open") == [
        f"{new:24} open     high      Stale README",
        "1 baselined finding(s) not shown (--include-baseline lists them)",
    ]


def test_cli_list_marks_a_baselined_finding_when_asked_for_it(tmp_path, capsys):
    old, new = _baselined_and_new(tmp_path, capsys)
    assert _list(tmp_path, capsys, "--status", "open", "--include-baseline") == [
        f"{new:24} open     high      -         Stale README",
        f"{old:24} open     high      baselined Token compared with ==",
        "1 baselined finding(s); each one listed is marked",
    ]


def test_cli_list_mark_is_not_one_a_title_can_imitate(tmp_path, capsys):
    """The mark waives a finding, so it has a column of its own ahead of the title."""
    _new(tmp_path, title="baselined [baselined]")
    (row,) = _list(tmp_path, capsys, "--include-baseline")
    assert row.split()[3] == "-"
    (plain,) = findings.gather_findings(tmp_path, include_baseline=True)
    assert "baselined" not in plain


def test_cli_list_without_a_baseline_prints_the_rows_alone(tmp_path, capsys):
    path = _new(tmp_path)
    row = f"{path.stem:24} open     high      Token compared with =="
    assert _list(tmp_path, capsys) == [row]
    findings.write_baseline(tmp_path, [], "2026-07-10")
    assert _list(tmp_path, capsys) == [row]


def test_cli_list_count_follows_the_filters(tmp_path, capsys):
    _baselined_and_new(tmp_path, capsys)
    count = "1 baselined finding(s) not shown (--include-baseline lists them)"
    assert _list(tmp_path, capsys, "--auditor", "security") == [count]
    assert _list(tmp_path, capsys, "--severity", "high")[-1] == count
    assert _list(tmp_path, capsys, "--severity", "low") == []
    assert count not in _list(tmp_path, capsys, "--auditor", "docs")


def test_cli_list_shows_a_fixed_finding_whose_id_is_still_in_the_baseline(tmp_path, capsys):
    """The baseline waives open debt. Paid down, a finding is history and stays listed."""
    old, new = _baselined_and_new(tmp_path, capsys)
    other = _new(tmp_path, title="Another", area="src/b.py").stem
    findings.write_baseline(tmp_path, [old, other], "2026-07-10")
    findings.resolve_finding(tmp_path, old, "fixed", "done", date="2026-07-11")
    fixed = f"{old:24} fixed    high      "
    title = "Token compared with =="
    assert _list(tmp_path, capsys, "--status", "fixed") == [fixed + title]
    assert _list(tmp_path, capsys, "--status", "fixed", "--include-baseline") == [
        f"{fixed}-         {title}"
    ]
    # The count stands right after the open findings, ahead of the resolved ones.
    assert _list(tmp_path, capsys) == [
        f"{new:24} open     high      Stale README",
        "1 baselined finding(s) not shown (--include-baseline lists them)",
        fixed + title,
    ]


def test_gather_findings_limits_what_is_left_after_the_baseline(tmp_path, capsys):
    old, new = _baselined_and_new(tmp_path, capsys)
    findings.write_baseline(tmp_path, [new], "2026-07-10")  # `docs` is listed ahead of `security`
    seen: list[str] = []
    (row,) = findings.gather_findings(tmp_path, limit=1, baselined=seen)
    assert (row["id"], seen) == (old, [new])


def test_cli_list_hides_nothing_over_a_damaged_baseline(tmp_path, capsys):
    old, new = _baselined_and_new(tmp_path, capsys)
    findings.baseline_path(tmp_path).write_text("{not json", encoding="utf-8")
    assert findings.main(["list", "--root", str(tmp_path)]) == 0
    out, err = capsys.readouterr()
    assert [line.split()[0] for line in out.splitlines()] == [new, old]
    assert err.count("unreadable baseline") == 1


def test_cli_export_hides_a_baselined_finding_unless_asked_for_it(tmp_path, capsys):
    old, new = _baselined_and_new(tmp_path, capsys)
    export = ["export", "--root", str(tmp_path), "--format", "json"]
    assert findings.main(export) == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)["findings"]] == [new]
    assert findings.main([*export, "--include-baseline"]) == 0
    rows = json.loads(capsys.readouterr().out)["findings"]
    assert [(r["id"], r.get("baselined")) for r in rows] == [(new, None), (old, True)]


@pytest.mark.parametrize("command", [["list"], ["export", "--format", "json"]])
def test_cli_refuses_the_flag_that_the_default_replaced(tmp_path, capsys, command):
    with pytest.raises(SystemExit) as exit_info:
        findings.main([*command, "--root", str(tmp_path), "--exclude-baseline"])
    assert exit_info.value.code == 2
    assert "--exclude-baseline" in capsys.readouterr().err


def test_the_index_marks_a_baselined_finding(tmp_path, capsys):
    """INDEX.md lists all open findings, so it says which of them the gate waives."""
    old, new = _baselined_and_new(tmp_path, capsys)
    lines = {
        fid: next(
            line for line in findings.build_index(tmp_path).splitlines() if f"[{fid}]" in line
        )
        for fid in (old, new)
    }
    assert lines[old].endswith(" · unverified · baselined")
    assert lines[new].endswith(" · unverified")


def test_cli_baseline_rewrites_the_index_whenever_it_changes_a_mark(tmp_path):
    """A stale committed index fails `index-check`, so no `baseline` call may leave one."""
    root = ["--root", str(tmp_path)]
    index = tmp_path / "INDEX.md"
    _new(tmp_path)
    unmarked = findings.build_index(tmp_path)
    assert findings.main(["baseline", *root]) == 0
    assert index.read_text(encoding="utf-8").count("· baselined\n") == 1
    _new(tmp_path, title="Second", area="src/b.py")
    assert findings.main(["baseline", *root, "--force"]) == 0
    assert index.read_text(encoding="utf-8").count("· baselined\n") == 2
    findings.resolve_finding(
        tmp_path, findings.finding_id("security", "src/b.py", "Second"), "invalid", "no"
    )
    assert findings.main(["baseline", *root, "--clear"]) == 0
    text = index.read_text(encoding="utf-8")
    assert "baselined" not in text
    assert text.split("## Open findings")[1] == unmarked.split("## Open findings")[1]


def test_cli_baseline_remove_stops_waiving_one_finding(tmp_path, capsys):
    kept, removed = _new(tmp_path).stem, _new(tmp_path, title="Second", area="src/b.py").stem
    findings.write_baseline(tmp_path, [kept, removed], "2026-07-10")
    remove = ["baseline", "--root", str(tmp_path), "--remove"]
    assert findings.main([*remove, removed]) == 0
    assert "no longer baselined" in capsys.readouterr().out
    assert json.loads(findings.baseline_path(tmp_path).read_text(encoding="utf-8")) == {
        "created": "2026-07-10",
        "ids": [kept],
    }
    assert _list(tmp_path, capsys) == [
        f"{removed:24} open     high      Second",
        "1 baselined finding(s) not shown (--include-baseline lists them)",
    ]
    index = (tmp_path / "INDEX.md").read_text(encoding="utf-8")
    assert index == findings.build_index(tmp_path) and index.count("· baselined\n") == 1

    # A fixed finding's id can go too, and the last one leaves a baseline that accepts nothing.
    findings.resolve_finding(tmp_path, kept, "fixed", "done")
    assert findings.main([*remove, kept]) == 0
    assert findings.read_baseline(tmp_path) == set()
    capsys.readouterr()
    assert findings.main(["baseline", "--root", str(tmp_path)]) == 1
    assert "already exists" in capsys.readouterr().err


@pytest.mark.parametrize("text", [None, "{not json", '{"ids": ["docs-00000000"]}'])
def test_cli_baseline_remove_refuses_an_id_it_does_not_find(tmp_path, capsys, text):
    store = tmp_path / "store"
    baseline = findings.baseline_path(store)
    if text is not None:
        store.mkdir()
        baseline.write_text(text, encoding="utf-8")
    fid = "security-7e8ff7c9"
    assert findings.main(["baseline", "--root", str(store), "--remove", fid]) == 1
    assert f"{fid} is not in {baseline}" in capsys.readouterr().err
    if text is None:
        assert not store.exists()
    else:
        assert baseline.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("linked", ["baseline.json", ".lock"])
def test_cli_baseline_remove_refuses_a_linked_file(tmp_path, capsys, linked):
    store = tmp_path / "store"
    fid = _new(store).stem
    findings.write_baseline(store, [fid], "2026-07-10")
    outside = (store / linked).rename(tmp_path / "outside")
    before = outside.read_text(encoding="utf-8")
    (store / linked).symlink_to(outside)
    assert findings.main(["baseline", "--root", str(store), "--remove", fid]) == 1
    assert "symlink" in capsys.readouterr().err
    assert outside.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("extra", [["--clear"], ["--force"]])
def test_cli_baseline_remove_goes_with_no_other_option(tmp_path, capsys, extra):
    fid = _new(tmp_path).stem
    findings.write_baseline(tmp_path, [fid], "2026-07-10")
    with pytest.raises(SystemExit) as exit_info:
        findings.main(["baseline", "--root", str(tmp_path), "--remove", fid, *extra])
    assert exit_info.value.code == 2
    assert "--remove cannot be combined" in capsys.readouterr().err
    assert findings.read_baseline(tmp_path) == {fid}


def test_cli_baseline_remove_answers_a_malformed_id_as_a_usage_error(tmp_path, capsys):
    assert findings.main(["baseline", "--root", str(tmp_path), "--remove", "../x"]) == 2
    assert "malformed finding id" in capsys.readouterr().err


def test_reopening_a_finding_takes_it_out_of_the_baseline(tmp_path, capsys):
    """A regression comes back under the id it had, which the gate would still waive."""
    old, other = _new(tmp_path).stem, _new(tmp_path, title="Second", area="src/b.py").stem
    findings.write_baseline(tmp_path, [old, other], "2026-07-10")
    findings.resolve_finding(tmp_path, old, "fixed", "done")
    _new(tmp_path, force=True)
    assert findings.read_baseline(tmp_path) == {other}
    assert _list(tmp_path, capsys, "--status", "open")[0].startswith(old)

    # One that never closed is the same accepted debt, whatever is rewritten in it.
    _new(tmp_path, title="Second", area="src/b.py", severity="low", force=True)
    assert findings.read_baseline(tmp_path) == {other}


def test_reopening_a_finding_leaves_a_damaged_baseline_as_it_is(tmp_path):
    fid = _new(tmp_path).stem
    findings.resolve_finding(tmp_path, fid, "fixed", "done")
    baseline = findings.baseline_path(tmp_path)
    baseline.write_text(f'["{fid}"', encoding="utf-8")
    assert _new(tmp_path, force=True).exists()
    assert baseline.read_text(encoding="utf-8") == f'["{fid}"'


def test_cli_baseline_clear_with_nothing_to_clear_creates_no_store(tmp_path):
    store = tmp_path / "store"
    assert findings.main(["baseline", "--root", str(store), "--clear"]) == 0
    assert not store.exists()


def test_read_baseline_survives_malformed_file(tmp_path):
    _new(tmp_path)
    findings.baseline_path(tmp_path).write_text("{not json", encoding="utf-8")
    assert findings.read_baseline(tmp_path) == set()


def test_cli_baseline_refuses_overwrite_without_force(tmp_path, capsys):
    """The ratchet only tightens: re-baselining must be deliberate, not silent."""
    _new(tmp_path)
    assert findings.main(["baseline", "--root", str(tmp_path)]) == 0
    capsys.readouterr()
    _new(tmp_path, auditor="docs", title="New", area="n.md", category="docs")
    assert findings.main(["baseline", "--root", str(tmp_path)]) == 1  # refused
    assert "already exists" in capsys.readouterr().err
    assert findings.main(["baseline", "--root", str(tmp_path), "--force"]) == 0  # explicit


def test_pattern_covers_ignores_descendant_of_store():
    """A gitignore pattern naming a file inside the store must NOT be read as the
    whole store being ignored (else review-hygiene marking silently switches off)."""
    rel = "docs/audit/findings"
    assert findings._pattern_covers("docs/audit/findings", rel)  # exact
    assert findings._pattern_covers("docs", rel)  # ancestor
    assert not findings._pattern_covers("docs/audit/findings/resolved.jsonl", rel)  # descendant
    assert not findings._pattern_covers("docs/audit/findings/INDEX.md", rel)


def test_resolution_heading_gets_blank_line(tmp_path):
    path = _new(tmp_path)
    fid = path.stem
    findings.resolve_finding(tmp_path, fid, "fixed", "All done.", date="2026-07-09")
    shown = findings.show_finding(tmp_path, fid)
    assert "## Resolution\n\nAll done." in shown
    assert "\n\n\n" not in shown


# ── audited fixes: duplicates, frontmatter, fences, v1 parser ─────────────────


def test_migrate_duplicate_id_across_sources_errors(tmp_path):
    doc = """# Security Findings
Generated: 2026-04-24

## Open Findings

### High

#### [N-300] First version
Category: security
Area: src/a.py
Problem: p
Evidence: e
Impact: i
Fix: f
"""
    src1 = tmp_path / "one" / "security-findings.md"
    src2 = tmp_path / "two" / "security-findings.md"
    src1.parent.mkdir()
    src2.parent.mkdir()
    src1.write_text(doc, encoding="utf-8")
    src2.write_text(doc.replace("First version", "Second version"), encoding="utf-8")
    root = tmp_path / "findings"
    assert findings.migrate_v1(src1, root) == 1
    target = root / "security" / "open" / "N-300.md"
    original = target.read_text(encoding="utf-8")
    with pytest.raises(findings.FindingError, match="duplicate id N-300"):
        findings.migrate_v1(src2, root)
    assert target.read_text(encoding="utf-8") == original


def test_resolve_preserves_unknown_frontmatter_keys(tmp_path):
    path = _new(tmp_path)
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace("found: 2026-07-08", "found: 2026-07-08\ncve: CVE-2024-1234"),
        encoding="utf-8",
    )
    fid = path.stem
    findings.resolve_finding(tmp_path, fid, "fixed", "done", date="2026-07-09")
    rec = findings.resolved_records(tmp_path)[fid]
    assert rec.get("extra", {}).get("cve") == "CVE-2024-1234"
    # and it round-trips back into the shown document
    assert "cve: CVE-2024-1234" in findings.show_finding(tmp_path, fid)
    assert findings.validate_store(tmp_path) == []


def test_normalize_body_preserves_fence_content():
    body = "## Problem\n```\n# comment\n~~~\n\n\nstill fenced\n```\nafter\n\n\nend\n"
    out = findings._normalize_body(body)
    # fence content byte-for-byte: pseudo-heading, ~~~ line, double blank
    assert "```\n# comment\n~~~\n\n\nstill fenced\n```" in out
    # blank runs outside fences still collapse
    assert "after\n\nend" in out


def test_fenced_pseudo_heading_survives_new_finding(tmp_path):
    path = _new(tmp_path, body=BODY + "\n```\n# not a heading\n```\n")
    text = path.read_text(encoding="utf-8")
    assert "```\n# not a heading\n```" in text


def test_migrate_preserves_multiparagraph_field_and_prose_colon_line(tmp_path):
    doc = """# Security Findings
Generated: 2026-04-24

## Open Findings

### High

#### [N-400] Multi-paragraph evidence
Category: security
Area: src/a.py
Problem: p
Evidence: first paragraph

second paragraph
Notes: part of evidence prose
Impact: i
Fix: f
"""
    src = tmp_path / "security-findings.md"
    src.write_text(doc, encoding="utf-8")
    root = tmp_path / "findings"
    assert findings.migrate_v1(src, root) == 1
    path = root / "security" / "open" / "N-400.md"
    text = path.read_text(encoding="utf-8")
    assert "first paragraph" in text
    assert "second paragraph" in text
    assert "Notes: part of evidence prose" in text
    assert "## Impact\n\ni" in text
    assert findings.validate_file(path) == []


def test_new_force_reopens_and_clears_ledger_entry(tmp_path):
    path = _new(tmp_path)
    fid = path.stem
    findings.resolve_finding(tmp_path, fid, "fixed", "done")
    assert fid in findings.resolved_records(tmp_path)
    new_path = _new(tmp_path, force=True)
    assert new_path.parent.name == "open"
    # re-opening drops the ledger record so the id is not both open and resolved
    assert fid not in findings.resolved_records(tmp_path)
    assert findings.validate_store(tmp_path) == []


def test_new_collision_with_different_finding_named_in_error(tmp_path):
    path = _new(tmp_path)
    # hand-edited file whose title no longer matches what hashes to this id
    text = path.read_text(encoding="utf-8").replace(
        "# Token compared with ==", "# Something else entirely"
    )
    path.write_text(text, encoding="utf-8")
    with pytest.raises(findings.FindingError, match="different finding"):
        _new(tmp_path)


def test_new_whitespace_padded_title_refiles_idempotently(tmp_path):
    # A title with surrounding whitespace is stripped before hashing and before
    # writing, so re-filing the identical finding hits the "already exists"
    # branch, not a false "different finding" collision.
    _new(tmp_path, title="Padded title ")
    with pytest.raises(findings.FindingError, match="already exists"):
        _new(tmp_path, title="Padded title ")


def test_cli_migrate_missing_source_errors_cleanly(tmp_path, capsys):
    rc = findings.main(["migrate", "--root", str(tmp_path), str(tmp_path / "missing.md")])
    assert rc == 1
    assert "ERROR" in capsys.readouterr().err


# ── mutation-killing guards ───────────────────────────────────────────────────


def test_finding_id_field_boundaries():
    assert findings.finding_id("s", "ab", "c") != findings.finding_id("s", "a", "bc")


def test_resolve_rejects_open_status(tmp_path):
    path = _new(tmp_path)
    with pytest.raises(findings.FindingError, match="must be fixed"):
        findings.resolve_finding(tmp_path, path.stem, "open", "n/a")


def test_validate_rejects_malformed_dates(tmp_path):
    path = _new(tmp_path)
    text = path.read_text(encoding="utf-8").replace("found: 2026-07-08", "found: yesterday")
    path.write_text(text, encoding="utf-8")
    assert any("found date" in e for e in findings.validate_file(path))

    other = _new(tmp_path, title="Other finding")
    findings.resolve_finding(tmp_path, other.stem, "fixed", "done", date="2026-07-09")
    lp = findings.ledger_path(tmp_path)
    lp.write_text(
        lp.read_text(encoding="utf-8").replace('"resolved": "2026-07-09"', '"resolved": "someday"'),
        encoding="utf-8",
    )
    assert any("resolved date" in e for e in findings.validate_store(tmp_path))


def test_migrated_body_has_blank_lines_after_headings(tmp_path):
    src = tmp_path / "nitpicker-findings.md"
    src.write_text(V1_DOC, encoding="utf-8")
    root = tmp_path / "findings"
    findings.migrate_v1(src, root)
    open_text = (root / "audit" / "open" / "N-090.md").read_text(encoding="utf-8")
    assert "## Problem\n\nThe name" in open_text
    assert "\n\n\n" not in open_text
    fixed_shown = findings.show_finding(root, "N-102")
    assert "## Resolution\n\nAdded top-level permissions." in fixed_shown
    assert "\n\n\n" not in fixed_shown


# --- Regression tests for audit fixes (2026-07-09) ---


def test_validate_flags_required_sections_hidden_in_code_fence(tmp_path):
    body = "## Problem\nreal\n\n```\n## Evidence\n## Impact\n## Fix\n```\n"
    path = _new(tmp_path, body=body)
    errors = findings.validate_file(path)
    assert any("Evidence" in e for e in errors)
    assert any("Impact" in e for e in errors)
    assert any("Fix" in e for e in errors)


def test_force_reresolve_replaces_resolution_without_duplicate(tmp_path):
    path = _new(tmp_path)
    fid = path.stem
    findings.resolve_finding(tmp_path, fid, "fixed", "first note", date="2026-07-09")
    findings.resolve_finding(tmp_path, fid, "invalid", "second note", date="2026-07-10", force=True)
    rec = findings.resolved_records(tmp_path)[fid]
    assert rec["body"].count("## Resolution") == 1
    assert "second note" in rec["body"] and "first note" not in rec["body"]
    assert sum(1 for r in findings.read_ledger(tmp_path) if r.get("id") == fid) == 1
    assert findings.validate_store(tmp_path) == []


# --- Regression tests for audit fixes (2026-07-09, batch 2) ---


def test_migrate_skips_an_unrecognized_v1_section_out_loud(tmp_path, capsys):
    # FIX 1: a non-canonical '## ' section outside a finding must not be silently
    # dropped. One holding only prose is skipped and named on stderr; one holding
    # a finding still raises (test_migrate_v1_refuses_an_unrecognized_section_...).
    doc = "# X Findings\nGenerated: 2026-04-24\n\n## Resolved\n\nstray text\n"
    src = tmp_path / "security-findings.md"
    src.write_text(doc, encoding="utf-8")
    assert findings.migrate_v1(src, tmp_path / "findings") == 0
    assert "resolved" in capsys.readouterr().err


def test_migrate_preserves_heading_inside_finding_field(tmp_path):
    # FIX 1: '## '/'### ' lines inside a finding are field content, not boundaries.
    doc = """# Security Findings
Generated: 2026-04-24

## Open Findings

### High

#### [N-500] Heading in body
Category: security
Area: src/a.py
Problem: intro
## a heading in the problem prose
### a sub heading too
trailing prose
Evidence: e
Impact: i
Fix: f
"""
    src = tmp_path / "security-findings.md"
    src.write_text(doc, encoding="utf-8")
    root = tmp_path / "findings"
    assert findings.migrate_v1(src, root) == 1
    out = root / "security" / "open" / "N-500.md"
    text = out.read_text(encoding="utf-8")
    assert "a heading in the problem prose" in text
    assert "a sub heading too" in text
    assert "trailing prose" in text
    assert "## Evidence\n\ne" in text
    assert findings.validate_file(out) == []


def test_migrate_v1_is_idempotent(tmp_path):
    # FIX 2: re-running migrate on identical input writes nothing and changes nothing.
    src = tmp_path / "nitpicker-findings.md"
    src.write_text(V1_DOC, encoding="utf-8")
    root = tmp_path / "findings"
    assert findings.migrate_v1(src, root) == 3
    before_files = {p: p.read_text(encoding="utf-8") for p in root.glob("*/open/*.md")}
    before_ledger = findings.ledger_path(root).read_text(encoding="utf-8")
    assert findings.migrate_v1(src, root) == 0
    after_files = {p: p.read_text(encoding="utf-8") for p in root.glob("*/open/*.md")}
    assert before_files == after_files
    assert findings.ledger_path(root).read_text(encoding="utf-8") == before_ledger
    assert findings.validate_store(root) == []


def test_migrate_in_run_duplicate_writes_nothing(tmp_path):
    # FIX 2: a duplicate id within one source aborts before any file is written.
    doc = """# Security Findings
Generated: 2026-04-24

## Open Findings

### High

#### [N-600] first
Category: security
Area: src/a.py
Problem: p
Evidence: e
Impact: i
Fix: f

#### [N-600] duplicate id
Category: security
Area: src/b.py
Problem: p
Evidence: e
Impact: i
Fix: f
"""
    src = tmp_path / "security-findings.md"
    src.write_text(doc, encoding="utf-8")
    root = tmp_path / "findings"
    with pytest.raises(findings.FindingError, match="duplicate id N-600"):
        findings.migrate_v1(src, root)
    assert list(root.glob("*/open/*.md")) == []
    assert not findings.ledger_path(root).exists()


def test_new_finding_leaves_no_tmp_file(tmp_path):
    # FIX 3: atomic write leaves no '.tmp' sibling behind.
    path = _new(tmp_path)
    assert path.exists()
    assert list(tmp_path.glob("**/*.tmp")) == []


def test_index_warns_on_out_of_vocab_ledger_status(tmp_path, capsys):
    # A resolved status with no table column is surfaced on stderr, not dropped.
    path = _new(tmp_path)
    fid = path.stem
    findings.resolve_finding(tmp_path, fid, "fixed", "done", date="2026-07-09")
    lp = findings.ledger_path(tmp_path)
    lp.write_text(
        lp.read_text(encoding="utf-8").replace('"status": "fixed"', '"status": "wontfix"'),
        encoding="utf-8",
    )
    findings.build_index(tmp_path)
    assert "wontfix" in capsys.readouterr().err


# --- resolved-ledger, show, migrate-resolved, and review-hygiene (2026-07-10) ---


def test_show_open_finding_returns_file_verbatim(tmp_path):
    path = _new(tmp_path)
    assert findings.show_finding(tmp_path, path.stem) == path.read_text(encoding="utf-8")


def test_show_unknown_id_raises(tmp_path):
    with pytest.raises(findings.FindingError, match="no finding"):
        findings.show_finding(tmp_path, "security-deadbeef")


def test_list_status_fixed_reads_from_ledger(tmp_path, capsys):
    path = _new(tmp_path)
    fid = path.stem
    findings.resolve_finding(tmp_path, fid, "fixed", "done")
    findings.main(["list", "--root", str(tmp_path), "--status", "fixed"])
    out = capsys.readouterr().out
    assert fid in out and "fixed" in out


def test_validate_flags_malformed_ledger_json(tmp_path):
    _new(tmp_path)  # ensure the store dir exists
    lp = findings.ledger_path(tmp_path)
    lp.write_text('{"id": "audit-00000000"\n', encoding="utf-8")  # missing closing brace
    assert any("invalid JSON" in e for e in findings.validate_store(tmp_path))


def test_validate_flags_bad_ledger_record(tmp_path):
    lp = findings.ledger_path(tmp_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text(json.dumps({"id": "audit-00000000", "status": "open"}) + "\n", encoding="utf-8")
    errors = findings.validate_store(tmp_path)
    assert any("status" in e for e in errors)  # 'open' is not a resolved status


def test_migrate_resolved_moves_legacy_files_to_ledger(tmp_path):
    path = _new(tmp_path)
    fid = path.stem
    legacy = tmp_path / "security" / "resolved" / f"{fid}.md"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8").replace("status: open", "status: fixed")
    text = text.replace("found: 2026-07-08", "found: 2026-07-08\nresolved: 2026-07-09")
    legacy.write_text(text, encoding="utf-8")
    path.unlink()  # only the legacy resolved file remains
    appended, total = findings.migrate_resolved(tmp_path)
    assert (appended, total) == (1, 1)
    assert not (tmp_path / "security" / "resolved").exists()
    assert findings.resolved_records(tmp_path)[fid]["status"] == "fixed"
    # idempotent: nothing left to migrate
    assert findings.migrate_resolved(tmp_path) == (0, 0)


def test_new_finding_runs_inside_store_lock(tmp_path, monkeypatch):
    entered = []
    orig = findings.store_lock
    monkeypatch.setattr(findings, "store_lock", lambda root: entered.append(root) or orig(root))
    _new(tmp_path)
    assert entered, "new_finding must acquire store_lock"


def test_resolve_finding_runs_inside_store_lock(tmp_path, monkeypatch):
    path = _new(tmp_path)
    entered = []
    orig = findings.store_lock
    monkeypatch.setattr(findings, "store_lock", lambda root: entered.append(root) or orig(root))
    findings.resolve_finding(tmp_path, path.stem, "fixed", "done")
    assert entered, "resolve_finding must acquire store_lock"


def test_resolve_force_refuses_to_drop_unparseable_ledger_line(tmp_path):
    path = _new(tmp_path)
    fid = path.stem
    findings.resolve_finding(tmp_path, fid, "fixed", "done")
    ledger = findings.ledger_path(tmp_path)
    ledger.write_text(ledger.read_text(encoding="utf-8") + "{ not json\n", encoding="utf-8")
    with pytest.raises(findings.FindingError, match="would be lost"):
        findings.resolve_finding(tmp_path, fid, "invalid", "again", force=True)


def test_new_force_refuses_reopen_when_ledger_unparseable_and_writes_no_open_file(tmp_path):
    # Re-opening a resolved finding must fail BEFORE the open file is written when
    # the ledger has a corrupt line, so the store is never left both-open-and-
    # resolved (a both-state validate would flag).
    args = dict(
        auditor="security",
        severity="high",
        category="security",
        area="src/auth.py",
        title="Token compared with ==",
        body=BODY,
        found="2026-07-08",
    )
    fid = findings.new_finding(tmp_path, **args).stem
    findings.resolve_finding(tmp_path, fid, "fixed", "done")  # id now in ledger, open file gone
    ledger = findings.ledger_path(tmp_path)
    ledger.write_text(ledger.read_text(encoding="utf-8") + "{ not json\n", encoding="utf-8")
    with pytest.raises(findings.FindingError, match="unparseable"):
        findings.new_finding(tmp_path, force=True, **args)
    assert not (tmp_path / "security" / "open" / f"{fid}.md").exists()


@pytest.mark.parametrize("found", ["2026-02-30", "yesterday"])
def test_new_refuses_a_malformed_found_date_and_writes_nothing(tmp_path, found):
    # `validate` rejects the file a malformed `found` produces, so it is refused first.
    with pytest.raises(findings.FindingError, match="invalid --date"):
        findings.new_finding(
            tmp_path, "security", "high", "security", "src/a.py", "T", BODY, found=found
        )
    assert not list(tmp_path.rglob("*.md"))


def test_validate_flags_duplicate_ledger_id(tmp_path):
    path = _new(tmp_path)
    findings.resolve_finding(tmp_path, path.stem, "fixed", "done")
    ledger = findings.ledger_path(tmp_path)
    line = ledger.read_text(encoding="utf-8").strip()
    ledger.write_text(line + "\n" + line + "\n", encoding="utf-8")
    assert any("duplicate ledger id" in e for e in findings.validate_store(tmp_path))


def test_migrate_resolved_same_run_duplicate_id_conflicts(tmp_path):
    # Two legacy files share a hand-assigned id but differ in content: this must be a
    # conflict, not a silent shadow that appends both and deletes both sources.
    base = _new(tmp_path)
    text = base.read_text(encoding="utf-8").replace("status: open", "status: fixed")
    text = text.replace("found: 2026-07-08", "found: 2026-07-08\nresolved: 2026-07-09")
    text = re.sub(r"^id: .*$", "id: DUP-1", text, count=1, flags=re.M)
    base.unlink()
    for auditor, title in (("security", "First finding"), ("arch", "Second finding")):
        d = tmp_path / auditor / "resolved"
        d.mkdir(parents=True, exist_ok=True)
        (d / "DUP-1.md").write_text(
            re.sub(r"^# .*$", f"# {title}", text, count=1, flags=re.M), encoding="utf-8"
        )
    with pytest.raises(findings.FindingError, match="different content"):
        findings.migrate_resolved(tmp_path)


def test_review_hygiene_warns_without_mark_or_gitignore(tmp_path):
    (tmp_path / ".git").mkdir()
    store = tmp_path / "docs" / "audit" / "findings"
    store.mkdir(parents=True)
    assert findings.check_review_hygiene(store) is not None


def test_review_hygiene_ok_when_gitignored(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("docs/audit/findings/\n", encoding="utf-8")
    store = tmp_path / "docs" / "audit" / "findings"
    store.mkdir(parents=True)
    assert findings.is_store_gitignored(store) is True
    assert findings.check_review_hygiene(store) is None


def test_ensure_store_gitattributes_writes_mark(tmp_path):
    (tmp_path / ".git").mkdir()
    store = tmp_path / "docs" / "audit" / "findings"
    store.mkdir(parents=True)
    findings.ensure_store_gitattributes(store)
    ga = store / ".gitattributes"
    assert ga.exists() and "linguist-generated" in ga.read_text(encoding="utf-8")
    assert findings.check_review_hygiene(store) is None


def test_ensure_store_gitignore_augments_existing_without_clobbering(tmp_path):
    (tmp_path / ".git").mkdir()
    store = tmp_path / "docs" / "audit" / "findings"
    store.mkdir(parents=True)
    (store / ".gitignore").write_text("custom-artifact/\n", encoding="utf-8")
    findings.ensure_store_gitattributes(store)
    lines = (store / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "custom-artifact/" in lines  # pre-existing rule preserved
    assert ".lock" in lines and "*.tmp" in lines  # managed patterns appended


def test_ensure_store_gitattributes_skips_when_gitignored(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("docs/audit/\n", encoding="utf-8")
    store = tmp_path / "docs" / "audit" / "findings"
    store.mkdir(parents=True)
    findings.ensure_store_gitattributes(store)
    assert not (store / ".gitattributes").exists()


# ── audit-141e9b71: `--root` is the store directory, not the repository. Three
#    separate runs passed a repo root, which built a store there and replaced the
#    repository's own .gitattributes/.gitignore ──────────────────────────────────


def test_store_lock_refuses_a_project_root(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    with (
        pytest.raises(findings.FindingError, match="looks like a project root"),
        findings.store_lock(tmp_path),
    ):
        pass
    assert not (tmp_path / ".lock").exists()


def test_store_lock_allows_an_existing_store_beside_project_markers(tmp_path):
    # A real store that happens to sit next to a marker is not the mistake.
    (tmp_path / ".git").mkdir()
    (tmp_path / "INDEX.md").write_text(
        f"# Audit Findings Index\n\n{findings._INDEX_SIGNATURE}\n", encoding="utf-8"
    )
    with findings.store_lock(tmp_path):
        pass


def test_store_lock_allows_a_store_recognised_by_its_ledger(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "resolved.jsonl").write_text("", encoding="utf-8")
    with findings.store_lock(tmp_path):
        pass


@pytest.mark.parametrize(
    "index", [b"# Project index\n", b"\xff\xfe"], ids=["foreign-text", "undecodable"]
)
def test_store_lock_refuses_a_project_root_holding_its_own_index(tmp_path, index):
    """A repository's own INDEX.md is not a store; `write_index` would replace it."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "INDEX.md").write_bytes(index)
    with (
        pytest.raises(findings.FindingError, match="looks like a project root"),
        findings.store_lock(tmp_path),
    ):
        pass
    assert (tmp_path / "INDEX.md").read_bytes() == index


def test_store_lock_allows_a_store_that_does_not_exist_yet(tmp_path):
    # The first finding in a fresh repo: the store dir is absent, not a repo root.
    (tmp_path / ".git").mkdir()
    with findings.store_lock(tmp_path / "docs" / "audit" / "findings"):
        pass


def test_ensure_store_gitattributes_never_clobbers_a_foreign_file(tmp_path):
    (tmp_path / ".git").mkdir()
    store = tmp_path / "docs" / "audit" / "findings"
    store.mkdir(parents=True)
    ga = store / ".gitattributes"
    ga.write_text("*.py text eol=lf\n", encoding="utf-8")
    findings.ensure_store_gitattributes(store)
    assert ga.read_text(encoding="utf-8") == "*.py text eol=lf\n"


def test_root_flag_documents_that_it_is_the_store_directory(capsys):
    with pytest.raises(SystemExit):
        findings.main(["new", "--help"])
    assert "store directory" in capsys.readouterr().out


# ── overlap notice: several lenses audit one file, and the store was the only
#    place the overlap showed up — after both findings were already open ───────


def _file(store, auditor, area, title="A defect"):
    return findings.new_finding(
        root=store,
        auditor=auditor,
        severity="medium",
        category="maintainability",
        area=area,
        title=title,
        body="## Problem\n\nx\n\n## Evidence\n\nx\n\n## Impact\n\nx\n\n## Fix\n\nx\n",
    )


def test_an_open_finding_from_another_auditor_on_the_same_area_is_reported(tmp_path):
    store = tmp_path / "store"
    _file(store, "dead-code", "src/handlers.py", "Unreferenced helper")
    lines = findings.overlapping_open_findings(store, "unwired", "src/handlers.py")
    assert lines and "dead-code" in "\n".join(lines)
    assert "Unreferenced helper" in "\n".join(lines)


def test_the_filing_auditor_does_not_overlap_itself(tmp_path):
    store = tmp_path / "store"
    _file(store, "unwired", "src/handlers.py")
    assert findings.overlapping_open_findings(store, "unwired", "src/handlers.py") == []


def test_a_different_area_is_not_an_overlap(tmp_path):
    store = tmp_path / "store"
    _file(store, "dead-code", "src/other.py")
    assert findings.overlapping_open_findings(store, "unwired", "src/handlers.py") == []


def test_the_finding_just_filed_is_excluded(tmp_path):
    """Passing the path it just wrote, a run must not report itself as an overlap."""
    store = tmp_path / "store"
    path = _file(store, "unwired", "src/handlers.py")
    assert findings.overlapping_open_findings(store, "dead-code", "src/handlers.py", path) == []


def test_an_absent_store_reports_nothing_rather_than_raising(tmp_path):
    """Advisory output must never turn a successful filing into a failure."""
    assert findings.overlapping_open_findings(tmp_path / "gone", "unwired", "src/x.py") == []


def test_an_unreadable_store_reports_nothing_rather_than_raising(tmp_path, monkeypatch):
    """A race with a concurrent run must not fail the filing that already succeeded."""

    def _boom(_root):
        raise OSError("vanished mid-scan")

    monkeypatch.setattr(findings, "iter_open", _boom)
    assert findings.overlapping_open_findings(tmp_path, "unwired", "src/x.py") == []


def test_the_cli_prints_the_overlap_notice_on_stderr(tmp_path, capsys):
    """stderr, not stdout: `new` prints the filed path, and a caller parsing that
    must not receive an advisory notice in the same stream."""
    store = tmp_path / "store"
    body = "## Problem\n\nx\n\n## Evidence\n\nx\n\n## Impact\n\nx\n\n## Fix\n\nx\n"
    _file(store, "dead-code", "src/handlers.py", "Unreferenced helper")
    code = findings.main(
        [
            "new",
            "--root",
            str(store),
            "--auditor",
            "unwired",
            "--severity",
            "medium",
            "--category",
            "maintainability",
            "--area",
            "src/handlers.py",
            "--body",
            body,
            "Handler never registered",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "already has" in captured.err and "dead-code" in captured.err
    assert "already has" not in captured.out


def _at(store, auditor, area, location, title="A defect"):
    return findings.new_finding(
        store, auditor, "medium", "security", area, title, BODY, location=location
    )


@pytest.mark.parametrize(
    ("location", "warned"),
    [
        ("src/auth.py:3-6", True),
        ("src/auth.py:6", True),
        ("src/auth.py:1", False),
        ("src/other.py:4", False),
        ("the CI pipeline", False),
    ],
    ids=["overlapping-range", "touching-end", "disjoint-range", "other-file", "no-coordinate"],
)
def test_a_defect_site_overlap_warns_the_same_auditor_too(tmp_path, location, warned):
    """Unlike the area warning, the filing auditor is not exempt: one lens filing
    the same sink from two entry points is the duplicate this exists to catch."""
    _, store = _repo_with_store(tmp_path, SOURCE)
    _at(store, "security", "src/auth.py", "src/auth.py:4-6", "Injection via /search")
    path = _at(store, "security", "entry two", location, "Injection via /export")
    lines = findings.overlapping_open_findings(store, "security", "entry two", path, location)
    assert ("Injection via /search" in "\n".join(lines)) is warned
    if warned:
        assert "at the same site" in lines[0]
        assert "record the other entry point as a ref" in lines[-1]


@pytest.mark.parametrize(
    "spelling",
    [
        "./src/auth.py",
        "src//auth.py",
        "src/../src/auth.py",
        "{repo}/src/auth.py",
        "linked.py",
    ],
)
def test_a_defect_site_is_the_file_its_path_leads_to(tmp_path, spelling):
    """Each spelling has the same fingerprint, so each names the same source."""
    repo, store = _repo_with_store(tmp_path, SOURCE)
    (repo / "linked.py").symlink_to("src/auth.py")
    location = spelling.format(repo=repo) + ":4"
    assert findings.location_fingerprint(repo, location) == findings.location_fingerprint(
        repo, "src/auth.py:4"
    )
    _at(store, "security", "src/auth.py", "src/auth.py:4-5", "Injection via /search")
    lines = findings.overlapping_open_findings(store, "security", "b", None, location)
    assert "Injection via /search" in "\n".join(lines)


@pytest.mark.parametrize(
    "path",
    ["../outside.py", "src/a\0b.py", "src/\ud800.py"],
    ids=["outside", "nul", "lone-surrogate"],
)
def test_a_site_outside_the_repository_or_in_no_file_keeps_its_path(tmp_path, path):
    repo, _ = _repo_with_store(tmp_path, SOURCE)
    assert findings.location_site(f"{path}:3-4", repo) == (path, 3, 4)


def test_both_overlaps_are_reported_together(tmp_path):
    _, store = _repo_with_store(tmp_path, SOURCE)
    _at(store, "dead-code", "src/auth.py", "src/auth.py:2", "Unused import")
    lines = findings.overlapping_open_findings(
        store, "security", "src/auth.py", None, "src/auth.py:2"
    )
    text = "\n".join(lines)
    assert "already has 1 open finding(s) from another auditor" in text
    assert "overlaps 1 open finding(s) at the same site" in text


def test_the_cli_reports_a_defect_site_overlap_on_stderr(tmp_path, capsys):
    _, store = _repo_with_store(tmp_path, SOURCE)
    _at(store, "security", "src/auth.py", "src/auth.py:2-3", "First entry")
    argv = ["new", "--root", str(store), "--auditor", "security", "--severity", "high"]
    argv += ["--category", "security", "--area", "second", "--location", "src/auth.py:3"]
    assert findings.main([*argv, "--body", BODY, "Second entry"]) == 0
    captured = capsys.readouterr()
    assert "at the same site" in captured.err and "First entry" in captured.err
    assert "at the same site" not in captured.out


# ── ledger durability: resolve deletes the open file on the strength of the
#    ledger write, so every way that write can silently not-happen is a test ───


def test_a_record_with_a_character_utf8_cannot_write_is_a_malformed_line(tmp_path, capsys):
    """`validate` passed it, and `list` and `show` ended in a traceback when they printed it."""
    ledger = findings.ledger_path(tmp_path)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    good, bad = ({**GOOD_REC, "id": f"security-aabbccd{n}", "body": "b"} for n in (1, 2))
    ledger.write_text(json.dumps(good) + "\n", encoding="utf-8")
    index = findings.build_index(tmp_path)
    held = "".join(json.dumps(r) + "\n" for r in (good, bad | {"title": "half \ud800"}))
    ledger.write_text(held, encoding="utf-8")
    assert [e for e in findings.validate_store(tmp_path) if "surrogates not allowed" in e]
    capsys.readouterr()
    assert findings.main(["list", "--root", str(tmp_path)]) == 0
    listed = capsys.readouterr()
    assert good["id"] in listed.out and bad["id"] not in listed.out
    assert "resolved.jsonl:2" in listed.err
    assert findings.main(["show", bad["id"], "--root", str(tmp_path)]) == 1
    assert findings.build_index(tmp_path) == index, "it is counted as resolved"
    assert ledger.read_text(encoding="utf-8") == held


def test_append_ledger_refuses_truncated_last_line(tmp_path):
    """A newline-less last line would merge two records into one unparseable line."""
    _new(tmp_path)
    ledger = findings.ledger_path(tmp_path)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text('{"id": "x"}', encoding="utf-8")  # no trailing newline
    with pytest.raises(findings.FindingError, match="truncated"):
        findings.append_ledger(tmp_path, {"id": "y"})


def test_append_ledger_creates_the_ledger_private(tmp_path):
    """0o600, because the ledger quotes evidence out of the audited repository.

    Pinned separately from the write_ledger temp-file check: that one covers the
    mkstemp path, so a mutation of this `os.open` mode passed the whole file
    green. Line coverage cannot catch it — the line runs either way.
    """
    findings.append_ledger(tmp_path, {"id": "y"})
    assert stat.S_IMODE(findings.ledger_path(tmp_path).stat().st_mode) == 0o600


@pytest.mark.parametrize("held", [None, "", '{"id": "x"}\n'], ids=["new", "emptied", "second"])
def test_append_ledger_commits_the_directory_entry(tmp_path, monkeypatch, held):
    """The create is a new NAME, and fsyncing the file does not commit a name.

    `resolve_finding` deletes the open finding as soon as this returns, calling
    the append "the commit point". On the first resolve in a store, a crash
    between the file fsync and the directory being committed would leave no
    ledger while the unlink stood — the finding gone from both halves, and
    unrecoverable, since the open file was deleted in the same critical section.

    It is every append's to commit. One that was taken back, or whose process died,
    leaves a file whose name nobody committed, and the next append only sees that
    the file is there.

    Asserted by recording what is fsynced rather than by inducing a crash: the
    property is which descriptors reach the disk barrier, and that is directly
    observable. `write_ledger` already does this for its rename; the two were
    asymmetric, not the ordering.

    Identity is `(st_dev, st_ino)` from `os.fstat`, not a path resolved through
    `/proc/self/fd/<fd>`: that directory is Linux-only, so on macOS the readlink
    raised, the descriptor fell back to its number, and the assertion below
    blamed `append_ledger` for a platform difference.
    """
    synced: list[tuple[int, int]] = []
    real_fsync = os.fsync

    def spy(fd):
        """Record which object each fsynced descriptor refers to, then sync it.

        Wraps rather than replaces: the durability being asserted has to still
        happen, or the test would pass against a build that syncs nothing.
        """
        st = os.fstat(fd)
        synced.append((st.st_dev, st.st_ino))
        return real_fsync(fd)

    def ident(path: Path) -> tuple[int, int]:
        """The same `(st_dev, st_ino)` identity for a path, to compare against."""
        st = path.stat()
        return (st.st_dev, st.st_ino)

    if held is not None:
        findings.ledger_path(tmp_path).write_text(held, encoding="utf-8")
    monkeypatch.setattr(os, "fsync", spy)

    findings.append_ledger(tmp_path, {"id": "y"})
    assert synced == [ident(findings.ledger_path(tmp_path)), ident(tmp_path)]


def test_write_ledger_survives_a_directory_that_cannot_be_opened(tmp_path, monkeypatch):
    """The rename already happened, so the write succeeded; opening is best-effort.

    Letting the open failure escape would raise out of a completed write, and
    the force re-resolve path would leave the ledger holding the record while
    the open finding it replaces still sat on disk.
    """
    real_open = findings.os.open

    def _open(path, flags, *a, **k):
        if Path(path).is_dir():
            raise OSError("cannot open directory")
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(findings.os, "open", _open)
    findings.write_ledger(tmp_path, [{"id": "a"}])
    assert findings.read_ledger(tmp_path) == [{"id": "a"}]


def test_write_ledger_survives_a_filesystem_without_directory_fsync(tmp_path, monkeypatch):
    """Not every filesystem commits a rename this way; a rewrite must not fail.

    The directory fsync makes the rename durable where it is supported. Where it
    is not, the write is still correct — losing it is not worth failing on.
    """
    real_fsync = findings.os.fsync

    def _fsync(fd):
        if stat.S_ISDIR(findings.os.fstat(fd).st_mode):
            raise OSError("directory fsync unsupported")
        return real_fsync(fd)

    monkeypatch.setattr(findings.os, "fsync", _fsync)
    findings.write_ledger(tmp_path, [{"id": "a"}])
    assert findings.read_ledger(tmp_path) == [{"id": "a"}]


def test_append_ledger_narrows_an_existing_permissive_ledger(tmp_path):
    """A mode argument binds only on creation, so an inherited 0o644 survived.

    A store created before the 0o600 rule, or one a umask widened, kept a
    world-readable ledger and every later append added evidence to it.
    """
    ledger = findings.ledger_path(tmp_path)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text('{"id": "x"}\n', encoding="utf-8")
    ledger.chmod(0o644)

    findings.append_ledger(tmp_path, {"id": "y"})

    assert stat.S_IMODE(ledger.stat().st_mode) == 0o600


def _disk_full(*_args) -> None:
    raise OSError(errno.ENOSPC, "No space left on device")


def _five_bytes_of(write):
    return lambda fd, data: write(fd, data[:5])


@pytest.mark.parametrize(
    ("call", "failing", "said"),
    [
        ("write", _five_bytes_of(os.write), "short write"),
        ("write", _disk_full, "No space left"),
        ("fsync", _disk_full, "No space left"),
    ],
    ids=["short-write", "no-write", "not-committed"],
)
@pytest.mark.parametrize("held", ["", '{"id": "x"}\n'], ids=["first", "second"])
def test_an_append_that_does_not_land_whole_is_taken_back(
    tmp_path, monkeypatch, call, failing, said, held
):
    """It raises, or resolve would delete a live finding. The half a record it left made
    every later append refuse the ledger, until somebody repaired the file by hand."""
    ledger = findings.ledger_path(tmp_path)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    if held:
        ledger.write_text(held, encoding="utf-8")
    with monkeypatch.context() as broken:
        broken.setattr(findings.os, call, failing)
        with pytest.raises((findings.FindingError, OSError), match=said):
            findings.append_ledger(tmp_path, {"id": "y"})
    assert ledger.read_text(encoding="utf-8") == held
    findings.append_ledger(tmp_path, {"id": "y"})
    assert ledger.read_text(encoding="utf-8") == held + '{"id": "y"}\n'


def test_an_append_that_cannot_be_taken_back_says_what_is_left(tmp_path, monkeypatch):
    monkeypatch.setattr(findings.os, "write", _five_bytes_of(os.write))
    monkeypatch.setattr(findings.os, "ftruncate", _disk_full)
    with pytest.raises(findings.FindingError, match=r"short write .*No space left.*repair") as e:
        findings.append_ledger(tmp_path, {"id": "y"})
    assert "short write" in str(e.value.__cause__)
    assert findings.ledger_path(tmp_path).read_text(encoding="utf-8") == '{"id"'


def test_resolve_leaves_no_orphan_when_ledger_append_refuses(tmp_path):
    """The open file must survive a refused append — that is the whole point."""
    path = _new(tmp_path)
    fid = findings.parse_frontmatter(path.read_text(encoding="utf-8"))[0]["id"]
    ledger = findings.ledger_path(tmp_path)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text('{"id": "x"}', encoding="utf-8")
    # match=: the append must be refused for the truncated last line, not for some
    # other FindingError that would leave the same open file in place.
    with pytest.raises(findings.FindingError, match="last line"):
        findings.resolve_finding(tmp_path, fid, "fixed", "done")
    assert path.exists(), "open finding deleted despite the ledger append failing"


# ── INDEX.md freshness: `mise run check` and CI both fail on a stale index ────


@pytest.mark.parametrize("mutation", ["new", "resolve"])
def test_cli_mutation_leaves_index_fresh(tmp_path, mutation):
    """Regenerating after a CLI mutation must be a no-op, or index-check goes red."""
    findings.main(
        [
            "new",
            "--root",
            str(tmp_path),
            "--auditor",
            "security",
            "--severity",
            "high",
            "--category",
            "security",
            "--area",
            "src/auth.py",
            "--body",
            BODY,
            "Token compared with ==",
        ]
    )
    if mutation == "resolve":
        fid = findings.finding_id("security", "src/auth.py", "Token compared with ==")
        findings.main(
            ["resolve", "--root", str(tmp_path), fid, "--status", "fixed", "--notes", "d"]
        )
    after_mutation = (tmp_path / "INDEX.md").read_text(encoding="utf-8")
    findings.write_index(tmp_path)
    assert (tmp_path / "INDEX.md").read_text(encoding="utf-8") == after_mutation


@pytest.mark.parametrize(
    "failure", [OSError(28, "No space left on device"), findings.FindingError("a linked INDEX.md")]
)
def test_cli_reports_a_stored_change_whose_index_fails(tmp_path, monkeypatch, capsys, failure):
    """The change is on the disk by then: a traceback hides it, and the caller repeats it."""

    def _fail(_root):
        """`write_index` on a store that cannot take the index."""
        raise failure

    store = tmp_path / "store"
    waived, fixed = _new(store).stem, _new(store, title="Second", area="src/b.py").stem
    _legacy_resolved(store, "audit", "N-001")
    v1 = tmp_path / "nitpicker-findings.md"
    v1.write_text(V1_DOC, encoding="utf-8")
    filed = findings.finding_id("security", "src/c.py", "Third")
    filing = ["--auditor", "security", "--severity", "high", "--category", "security"]
    monkeypatch.setattr(findings, "write_index", _fail)
    for command, reported in (
        (["new", *filing, "--area", "src/c.py", "--body", BODY, "Third"], f"{filed}.md"),
        (["resolve", fixed, "--status", "fixed", "--notes", "d"], "resolved.jsonl"),
        (["baseline"], "baselined 2 open finding(s)"),
        (["baseline", "--remove", waived], f"{waived} is no longer baselined"),
        (["baseline", "--clear"], "baseline cleared"),
        (["migrate", str(v1)], "total: "),
        (["migrate-resolved"], "migrated 1 resolved finding(s)"),
    ):
        assert findings.main([*command, "--root", str(store)]) == 1, command
        out, err = capsys.readouterr()
        assert reported in out, command
        assert str(failure) in err and f"findings.py index --root {store}" in err, command
    assert (store / "security" / "open" / f"{filed}.md").is_file()


_TOO_DEEP = "[" * 1_000 + "]" * 1_000
_NOT_JSON = pytest.mark.parametrize(
    "text", [_TOO_DEEP, "1" * 4301], ids=["too-deep", "a-number-too-long"]
)


@_NOT_JSON
@pytest.mark.usefixtures("json_on_a_small_stack")
def test_a_ledger_line_json_gives_up_on_is_reported_like_any_malformed_one(tmp_path, capsys, text):
    """`json` raises a RecursionError for the one and a plain ValueError for the other, and
    neither is a JSONDecodeError. One such line stopped every command that reads the ledger."""
    fid = _new(tmp_path).stem
    findings.resolve_finding(tmp_path, fid, "fixed", "done")
    with findings.ledger_path(tmp_path).open("a", encoding="utf-8") as f:
        f.write(text + "\n")
    assert any(":2: invalid JSON" in e for e in findings.validate_store(tmp_path))
    errors: list[str] = []
    assert [rec["id"] for rec in findings.read_ledger(tmp_path, errors)] == [fid]
    assert ":2: invalid JSON" in errors[0]
    assert findings.main(["list", "--root", str(tmp_path), "--status", "fixed"]) == 0
    assert fid in capsys.readouterr().out
    findings.write_index(tmp_path)
    assert "| security  | 0    | 1 " in (tmp_path / "INDEX.md").read_text(encoding="utf-8")


def test_a_ledger_that_is_not_utf8_is_reported_and_not_a_traceback(tmp_path, capsys):
    fid = _new(tmp_path).stem
    findings.ledger_path(tmp_path).write_bytes(b'"\xff"\n')
    assert findings.main(["list", "--root", str(tmp_path)]) == 0
    out, err = capsys.readouterr()
    assert fid in out and "cannot read" in err
    assert any("cannot read" in e for e in findings.validate_store(tmp_path))
    findings.write_index(tmp_path)
    assert "cannot read" in capsys.readouterr().err


@_NOT_JSON
@pytest.mark.usefixtures("json_on_a_small_stack")
def test_a_baseline_json_gives_up_on_is_reported(tmp_path, text):
    _new(tmp_path)
    findings.baseline_path(tmp_path).write_text(text, encoding="utf-8")
    errors: list[str] = []
    assert findings.read_baseline(tmp_path, errors) == set()
    assert "unreadable baseline" in errors[0]


def test_read_baseline_reports_corruption_instead_of_masking_it(tmp_path):
    """A damaged baseline must be distinguishable from an empty one."""
    _new(tmp_path)
    findings.baseline_path(tmp_path).write_text("{not json", encoding="utf-8")
    errors: list[str] = []
    assert findings.read_baseline(tmp_path, errors) == set()
    assert errors and "unreadable baseline" in errors[0]

    findings.baseline_path(tmp_path).write_text('{"accepted": []}', encoding="utf-8")
    errors = []
    assert findings.read_baseline(tmp_path, errors) == set()
    assert errors and "no 'ids' list" in errors[0]


def test_secrets_never_reach_the_written_finding(tmp_path):
    """The redaction convention is enforced at the writer, not by instruction."""
    token = "ghp_" + "A" * 30
    path = _new(
        tmp_path,
        title="Token leak",
        body=BODY.replace("Timing side-channel.", f"Found {token} for alice@example.com"),
    )
    written = path.read_text(encoding="utf-8")
    assert token not in written
    assert "ghp_***AAAA" in written
    assert "alice@example.com" not in written and "<email>" in written


def test_resolve_notes_are_redacted_before_the_append_only_ledger(tmp_path):
    path = _new(tmp_path)
    fid = findings.parse_frontmatter(path.read_text(encoding="utf-8"))[0]["id"]
    findings.resolve_finding(tmp_path, fid, "fixed", "rotated AKIAIOSFODNN7EXAMPLE")
    ledger = findings.ledger_path(tmp_path).read_text(encoding="utf-8")
    assert "AKIAIOSFODNN7EXAMPLE" not in ledger
    assert "AKIA***MPLE" in ledger


def test_redact_leaves_ordinary_prose_untouched():
    """A redactor that mangles normal evidence is worse than none."""
    prose = "`src/auth.py:42` uses `token == expected` — see RFC 6749 section 4.1."
    assert findings.redact(prose) == prose


def test_parse_frontmatter_ignores_indented_keys():
    """Indented lines are nested values; check-rules-anatomy's parser agrees."""
    fm, _ = findings.parse_frontmatter("---\n  indented: v\n---\nbody")
    assert fm == {}
    fm, _ = findings.parse_frontmatter("---\nname: v\n---\nbody")
    assert fm == {"name": "v"}


def test_resolve_redacts_a_body_new_finding_never_wrote(tmp_path):
    """redact() must cover copying, not just authoring.

    An open finding file can reach the store without passing new_finding — a
    hand-written file, a v1 migration. resolve then copies its body into the
    append-only ledger AND deletes the open file, so an unredacted copy is
    permanent and the redactable original is gone.
    """
    open_dir = tmp_path / "audit" / "open"
    open_dir.mkdir(parents=True)
    (open_dir / "audit-deadbeef.md").write_text(
        "---\nid: audit-deadbeef\nauditor: audit\nseverity: high\ncategory: security\n"
        "area: src/x.py\nstatus: open\nfound: 2026-07-08\n---\n\n"
        "# Hardcoded token\n\n## Problem\nInline.\n\n"
        '## Evidence\n`TOKEN = "AKIAIOSFODNN7EXAMPLE"`, owner <alice@example.com>\n\n'
        "## Impact\nLeak.\n\n## Fix\nUse env var.\n",
        encoding="utf-8",
    )
    findings.resolve_finding(tmp_path, "audit-deadbeef", "fixed", "moved to env")

    ledger = findings.ledger_path(tmp_path).read_text(encoding="utf-8")
    assert "AKIAIOSFODNN7EXAMPLE" not in ledger
    assert "AKIA***MPLE" in ledger
    assert "alice@example.com" not in ledger
    assert "<email>" in ledger
    assert not (open_dir / "audit-deadbeef.md").exists()  # the unredacted copy is gone


def test_migrate_v1_redacts_the_open_findings_it_writes(tmp_path):
    """A v1 document is untrusted text this tool did not author."""
    src = tmp_path / "security-findings.md"
    src.write_text(
        "Generated: 2026-07-08\n\n## Open findings\n\n### High\n\n"
        "#### [N-001] Hardcoded key\n"
        "Category: security\n"
        "Area: src/x.py\n"
        "Problem: Inline.\n"
        'Evidence: `KEY = "AKIAIOSFODNN7EXAMPLE"` owned by <bob@example.com>\n'
        "Impact: Leak.\n"
        "Fix: Env var.\n",
        encoding="utf-8",
    )
    store = tmp_path / "store"
    assert findings.migrate_v1(src, store) == 1
    written = (store / "security" / "open" / "N-001.md").read_text(encoding="utf-8")
    assert "AKIAIOSFODNN7EXAMPLE" not in written
    assert "AKIA***MPLE" in written
    assert "bob@example.com" not in written


def test_migrate_v1_redacts_the_resolved_records_it_appends(tmp_path):
    """_build_v1's resolved branch builds its ledger record directly and
    migrate_v1 appends it as-is, so it never passes _record_from_finding's
    redaction. The v1 `Notes:` field is untrusted text, and the ledger is
    append-only — an unredacted secret landing there is permanent.
    """
    src = tmp_path / "security-findings.md"
    src.write_text(
        "Generated: 2026-07-08\n\n## Fixed\n\n### Pass 1 — 2026-07-09\n\n"
        "#### [N-002] Rotated the leaked deploy key\n"
        "Fixed: 2026-07-09\n"
        "Notes: old key AKIAIOSFODNN7EXAMPLE revoked; owner <carol@example.com> notified\n",
        encoding="utf-8",
    )
    store = tmp_path / "store"
    assert findings.migrate_v1(src, store) == 1

    ledger = findings.ledger_path(store).read_text(encoding="utf-8")
    assert "AKIAIOSFODNN7EXAMPLE" not in ledger
    assert "AKIA***MPLE" in ledger
    assert "carol@example.com" not in ledger
    assert "<email>" in ledger


class TestRedactVendorCoverage:
    """The register for `_SECRET_RE`. Add a vendor here and in findings.py together.

    A credential shape the repo tells users to configure but cannot redact is a
    silent gap: the ledger is append-only, so a secret that reaches it is
    permanent, and the store's linguist-generated mark collapses these files in
    PR review — removing the human check that would otherwise catch it. Pinning
    one correctly-shaped token per vendor turns the next gap into a red test.
    """

    # (label, token) — shape-accurate, not real credentials.
    #
    # Fixtures that look like credentials trip the repo's own scanners, and the
    # right answer is to keep the scanners strict rather than allowlist this
    # file: the JWT is joined from its three segments so the contiguous
    # `eyJ…​.eyJ…​.` shape never appears in the source for gitleaks to match, and
    # TestRedactPrivateKeys assembles its PEM markers for detect-private-key for
    # the same reason. Anything added here must clear both.
    VENDORS: ClassVar[list[tuple[str, str]]] = [
        ("github classic", "ghp_" + "A" * 36),
        ("github fine-grained", "github_pat_" + "A" * 22 + "_" + "B" * 59),
        ("gitlab pat", "glpat-" + "A" * 20),
        ("gitlab runner modern", "glrt-" + "A" * 20),
        ("gitlab runner legacy", "GR1348941" + "A" * 20),
        ("bitbucket app password", "ATBB" + "A" * 28),
        # BITBUCKET_TOKEN holds an Atlassian API/scoped token, not an app
        # password — the ATBB prefix above never covered the variable the docs
        # actually tell users to set.
        ("atlassian api token", "ATATT" + "A" * 180),
        ("atlassian scoped token", "ATCTT" + "A" * 180),
        ("openai", "sk-" + "A" * 40),
        # security-20a7426d: `_` inside the body stopped the match at the first
        # underscore, leaving the rest of the key readable.
        ("anthropic", "sk-ant-api03-" + "A" * 20 + "_" + "B" * 40),
        ("openai project", "sk-proj-" + "A" * 12 + "_" + "B" * 30),
        ("gitlab deploy token", "gldt-" + "A" * 20),
        ("gitlab oauth application secret", "gloas-" + "A" * 20),
        ("gitlab ci build token", "glcbt-" + "A" * 20),
        ("gitlab pipeline trigger token", "glptt-" + "A" * 20),
        ("gitlab scim token", "glsoat-" + "A" * 20),
        ("gitlab feed token", "glft-" + "A" * 20),
        ("gitlab incoming mail token", "glimt-" + "A" * 20),
        ("gitlab agent token", "glagent-" + "A" * 20),
        ("aws key id", "AKIA" + "B" * 16),
        # security-61c840da: each of these passed through redact() unchanged.
        ("aws sts key id", "ASIA" + "B" * 16),
        ("stripe live secret", "sk_" + "live_" + "a" * 24),
        ("stripe test secret", "sk_" + "test_" + "a" * 24),
        ("stripe restricted", "rk_" + "live_" + "a" * 24),
        ("hugging face", "hf_" + "a" * 34),
        ("google api key", "AIza" + "A" * 35),
        ("npm token", "npm_" + "A" * 36),
        ("slack", "xoxb-1234567890-abcdefghij"),
        ("jwt", ".".join(["eyJ" + "h" * 18, "eyJ" + "z" * 18, "s" * 12])),
        # security-1df0778e: each of these passed through redact() unchanged. Every
        # one is assembled from parts so no contiguous vendor shape sits in this
        # file for a secret scanner to report.
        ("slack app token", "xapp-" + "1-" + "A" * 11 + "-" + "1" * 13 + "-" + "a" * 64),
        (
            "slack webhook",
            "hooks.slack.com/" + "services/" + "T" + "0" * 8 + "/B" + "0" * 8 + "/" + "x" * 24,
        ),
        (
            "slack workflow webhook",
            "hooks.slack.com/" + "workflows/" + "T" + "0" * 8 + "/" + "x" * 30,
        ),
        ("sendgrid", "SG" + "." + "A" * 22 + "." + "B" * 43),
        ("pypi", "pypi-" + "AgEIcHlwaS5vcmc" + "A" * 60),
        ("shopify access token", "shp" + "at_" + "a" * 32),
        ("shopify shared secret", "shp" + "ss_" + "a" * 32),
        ("digitalocean pat", "do" + "p_v1_" + "a" * 64),
        ("digitalocean oauth", "do" + "o_v1_" + "a" * 64),
        ("databricks", "dapi" + "a" * 32),
        ("linear", "lin_" + "api_" + "A" * 40),
        ("azure storage account key", "Account" + "Key=" + "A" * 86 + "=="),
        ("azure shared access key", "SharedAccess" + "Key=" + "A" * 43 + "="),
    ]

    @pytest.mark.parametrize("label, token", VENDORS, ids=[v[0] for v in VENDORS])
    def test_vendor_token_never_survives_redaction(self, label, token):
        assert token not in findings.redact(f"found in config: {token}"), label

    @pytest.mark.parametrize("label, token", VENDORS, ids=[v[0] for v in VENDORS])
    def test_vendor_token_is_masked_whole(self, label, token):
        """`token not in` passes when only a prefix is masked; the tail must go too."""
        assert findings.redact(token) == findings._mask(token), label

    @pytest.mark.parametrize("label, token", VENDORS, ids=[v[0] for v in VENDORS])
    def test_vendor_token_redacted_on_every_write_path(self, label, token, tmp_path):
        # Not just the function — the store writer that actually persists it.
        path = findings.new_finding(
            tmp_path,
            auditor="audit",
            severity="low",
            category="security",
            area="cfg.env",
            title="leaked",
            body=f"## Problem\n{token}\n\n## Evidence\ne\n\n## Impact\ni\n\n## Fix\nf\n",
        )
        assert token not in path.read_text(encoding="utf-8"), label

    def test_documented_env_vars_all_have_a_vendor_entry(self):
        """The repo must not document a credential it cannot redact.

        `cr.md` names the variables a user is told to set; every platform named
        there needs a shape in the register above.
        """
        covered = " ".join(label for label, _ in self.VENDORS)
        for platform in ("github", "gitlab", "bitbucket"):
            assert platform in covered, f"{platform} credentials are documented but unregistered"


class TestRedactPrivateKeys:
    """PEM markers are assembled at runtime, never written as literals.

    pre-commit's `detect private key` hook scans this file too, and a real-looking
    header in the source fails the commit — so the fixtures build the marker from
    parts. Verified by watching that hook fail on the literal form first.
    """

    _BODY = "MIIEpAIBAAKCAQEA" + "x" * 60
    _D = "-" * 5

    def _pem(self, kind: str, body: str = "", closed: bool = True) -> str:
        head = f"{self._D}BEGIN {kind} PRIVATE KEY{self._D}"
        return (
            f"{head}\n{body}\n{self._D}END {kind} PRIVATE KEY{self._D}"
            if closed
            else f"{head}\n{body}"
        )

    def test_whole_pem_block_is_removed_not_just_the_header(self):
        # Masking the header alone would leave the key material in the record
        # while reading as redacted — worse than no redaction.
        out = findings.redact(f"key was committed:\n{self._pem('RSA', self._BODY)}\n")
        assert self._BODY not in out
        assert "BEGIN RSA" not in out and "END RSA" not in out
        assert "[REDACTED PRIVATE KEY]" in out

    def test_truncated_pem_keeps_no_short_trailing_line(self):
        """A real PEM's last line is a short base64 remainder.

        The first fix required 16+ characters per run, so `CC==` survived and the
        output read as redacted while still carrying key material. A narrowly
        wrapped body would have survived in full.
        """
        body = "A" * 64 + "\n" + "B" * 64 + "\nCC=="
        out = findings.redact(self._pem("RSA", body, closed=False))
        assert "A" * 64 not in out
        assert "CC==" not in out

    def test_truncated_pem_stops_at_the_first_non_base64_line(self):
        # The line-shaped match is what keeps ordinary evidence out; without it a
        # lower length floor would swallow the prose after the key.
        text = self._pem("RSA", "A" * 64, closed=False) + "\nfound at src/app.py:42"
        out = findings.redact(text)
        assert "found at src/app.py:42" in out
        assert "A" * 64 not in out

    def test_truncated_pem_without_an_end_marker_takes_the_body_too(self):
        """Evidence is often clipped, and the clipped case is the dangerous one.

        Matching the header alone replaced it with the redaction marker and left
        the base64 body on the following line — output that reads as redacted
        while still carrying the key. Caught by this test, not by review.
        """
        out = findings.redact(self._pem("OPENSSH", self._BODY, closed=False))
        assert "BEGIN OPENSSH" not in out
        assert self._BODY not in out

    def _pgp(self, closed: bool = True) -> str:
        # Assembled from parts so pre-commit's detect-private-key, which matches
        # the whole header phrase, does not read the fixture as a committed key.
        kind = "PGP " + "PRIVATE KEY BLOCK"
        head = f"{self._D}BEGIN {kind}{self._D}"
        text = f"{head}\nVersion: GnuPG v2\n\n{self._BODY}\n=abcd"
        return f"{text}\n{self._D}END {kind}{self._D}" if closed else text

    def test_armoured_pgp_key_block_is_removed(self):
        """security-61c840da: `PRIVATE KEY-----` never matched `KEY BLOCK-----`."""
        out = findings.redact(f"leaked:\n{self._pgp()}\nafter")
        assert self._BODY not in out
        assert "BEGIN PGP" not in out and "END PGP" not in out
        assert out == "leaked:\n[REDACTED PRIVATE KEY]\nafter"

    def test_truncated_pgp_key_takes_its_armour_headers_and_body(self):
        # The blank line after the armour headers ended the base64 run, which
        # left the whole key body behind a header that read as redacted.
        out = findings.redact(self._pgp(closed=False) + "\nfound at src/app.py:42")
        assert self._BODY not in out and "=abcd" not in out
        assert out == "[REDACTED PRIVATE KEY]\nfound at src/app.py:42"

    @pytest.mark.parametrize(
        "sep",
        ["\n", "\r\n", "\\n"],
        ids=["lf", "crlf", "json-escaped"],
    )
    def test_truncated_key_is_consumed_whatever_the_line_separator(self, sep):
        """audit-48d24c30, security-6d599c06: the clipped branch only took `\\n`.

        CRLF evidence failed the `(?=\\n|$)` lookahead on the first body line, and
        a key inside a JSON string (every GCP service-account file) is separated by
        a literal backslash-n — both left the whole body under a marker that read
        as redacted. The separator is one mechanism, so all three spellings are
        pinned together, for a PEM and for an armoured PGP key.
        """
        body = sep.join(["A" * 64, "B" * 64, "CC=="])
        pem = self._pem("RSA", closed=False).replace("\n", sep) + sep + body
        pgp = self._pgp(closed=False).replace("\n", sep)
        for text in (pem, pgp):
            out = findings.redact(f'"private_key": "{text}{sep}found at src/app.py:42')
            assert "A" * 64 not in out and "CC==" not in out and self._BODY not in out
            assert "=abcd" not in out
            assert out.endswith(f"[REDACTED PRIVATE KEY]{sep}found at src/app.py:42")

    def test_repeated_unclosed_headers_redact_in_linear_time(self):
        """security-6bfd9bed: each END-less header scanned to the end of the text."""
        header = self._pem("RSA", closed=False).split("\n", 1)[0] + " x\n"
        start = time.monotonic()
        findings.redact(header * 10000)
        assert time.monotonic() - start < 1.0

    def test_a_closed_block_does_not_span_a_second_header(self):
        # The tempered body stops at the next BEGIN, so an unclosed header is
        # handled on its own and the closed block after it is still removed whole.
        text = f"{self._pem('RSA', closed=False)}see src/a.py:1\n{self._pem('EC', self._BODY)}"
        out = findings.redact(text)
        assert self._BODY not in out
        assert out.count("[REDACTED PRIVATE KEY]") == 2
        assert "see src/a.py:1" in out

    def test_pem_is_unreachable_from_the_word_boundary_pattern(self):
        """Why _PEM_RE exists at all: `_SECRET_RE` opens with `\\b`, which cannot
        match before a leading `-`, so a PEM block can never match inside it."""
        assert findings._SECRET_RE.search(self._pem("RSA", closed=False)) is None


def test_redact_leaves_a_bare_aws_secret_alone_by_design():
    """A 40-char unprefixed base64 blob is indistinguishable from a hash or diff
    noise, so it is deliberately not matched. Pinned so the omission stays a
    recorded decision rather than being 'fixed' into a false-positive machine."""
    blob = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    assert findings.redact(blob) == blob


def test_every_store_writer_redacts(tmp_path):
    """Guards the invariant rather than one call site.

    _record_from_finding is not the only funnel — _build_v1 writes both its open
    and resolved records directly. A new writer that skips redact() is the exact
    defect this pins, so assert the property end to end on both migrate paths
    and on resolve, not the presence of a call.
    """
    secret = "AKIAIOSFODNN7EXAMPLE"

    # resolve: body copied from an open file this tool did not author
    a = tmp_path / "a"
    (a / "audit" / "open").mkdir(parents=True)
    (a / "audit" / "open" / "audit-deadbeef.md").write_text(
        "---\nid: audit-deadbeef\nauditor: audit\nseverity: low\ncategory: security\n"
        f"area: x\nstatus: open\nfound: 2026-07-08\n---\n\n# T\n\n## Problem\n{secret}\n\n"
        "## Evidence\ne\n\n## Impact\ni\n\n## Fix\nf\n",
        encoding="utf-8",
    )
    findings.resolve_finding(a, "audit-deadbeef", "fixed", "n")

    # migrate-resolved: legacy resolved/*.md folded into the ledger
    b = tmp_path / "b"
    (b / "audit" / "resolved").mkdir(parents=True)
    (b / "audit" / "resolved" / "N-003.md").write_text(
        "---\nid: N-003\nauditor: audit\nstatus: fixed\nfound: 2026-07-08\n"
        f"resolved: 2026-07-09\n---\n\n# T\n\n## Resolution\n{secret}\n",
        encoding="utf-8",
    )
    findings.migrate_resolved(b)

    for root in (a, b):
        text = findings.ledger_path(root).read_text(encoding="utf-8")
        assert secret not in text, f"{root.name}: unredacted secret reached the ledger"
        assert "AKIA***MPLE" in text


def test_list_severity_rejects_out_of_vocab(tmp_path, capsys):
    """A typo must fail loudly, not filter everything out and exit 0.

    gather_findings filters on exact equality, so an unconstrained bad value can
    only match zero rows — and an empty list reads as a clean store to any gate
    that consumes the output.
    """
    with pytest.raises(SystemExit) as exc:
        findings.main(["list", "--root", str(tmp_path), "--severity", "hgih"])
    assert exc.value.code == 2
    assert "hgih" in capsys.readouterr().err
    # the correct spelling still works
    assert findings.main(["list", "--root", str(tmp_path), "--severity", "high"]) == 0


# --- validate_file / validate_ledger_record reject branches (tests-ecd0ec10) ---
#
# These are the integrity gate `mise run check` and CI run. Every reject branch gets
# a case that fails if the branch is deleted — the suite previously exercised
# only four of them.

GOOD_FM = {
    "id": "security-aabbccdd",
    "auditor": "security",
    "severity": "high",
    "category": "security",
    "area": "src/auth.py",
    "status": "open",
    "found": "2026-07-08",
}


def _render(fm: dict, title: str = "T", body: str = BODY) -> str:
    front = "\n".join(f"{k}: {v}" for k, v in fm.items())
    heading = f"# {title}\n\n" if title else ""
    return f"---\n{front}\n---\n\n{heading}{body}"


def _write_finding(root: Path, fm: dict, *, state: str = "open", title: str = "T") -> Path:
    path = root / fm.get("auditor", "security") / state / f"{fm.get('id', 'security-aabbccdd')}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_render(fm, title), encoding="utf-8")
    return path


def _drop(*keys: str) -> dict:
    return {k: v for k, v in GOOD_FM.items() if k not in keys}


def test_validate_file_accepts_the_baseline_fixture(tmp_path):
    """Guards the table below: every mutation must be the only reason it fails."""
    assert findings.validate_file(_write_finding(tmp_path, dict(GOOD_FM))) == []


@pytest.mark.parametrize(
    ("fm", "state", "title", "expected"),
    [
        (_drop("id"), "open", "T", "missing id"),
        ({**GOOD_FM, "id": "notahash"}, "open", "T", "malformed id"),
        (_drop("auditor"), "open", "T", "missing auditor"),
        (_drop("status"), "open", "T", "missing status"),
        (_drop("found"), "open", "T", "missing found"),
        ({**GOOD_FM, "status": "opne"}, "open", "T", "invalid status 'opne'"),
        ({**GOOD_FM, "category": "banana"}, "open", "T", "invalid category 'banana'"),
        ({**GOOD_FM, "status": "fixed"}, "open", "T", "file in open/ but status is 'fixed'"),
        ({**GOOD_FM, "status": "open"}, "resolved", "T", "file in resolved/ but status is 'open'"),
        (dict(GOOD_FM), "archive", "T", "file not under open/ or resolved/"),
        (_drop("severity"), "open", "T", "missing severity"),
        (_drop("category"), "open", "T", "missing category"),
        (_drop("area"), "open", "T", "missing area"),
        (
            {**_drop("severity", "category", "area"), "status": "fixed"},
            "resolved",
            "T",
            "resolved finding missing resolved date",
        ),
        (
            {**_drop("severity", "category", "area"), "status": "fixed", "resolved": "07/09/2026"},
            "resolved",
            "T",
            "invalid resolved date",
        ),
        (dict(GOOD_FM), "open", "", "missing '# <title>' heading"),
    ],
)
def test_validate_file_rejects_each_malformed_field(tmp_path, fm, state, title, expected):
    path = _write_finding(tmp_path, fm, state=state, title=title)
    assert any(expected in e for e in findings.validate_file(path)), findings.validate_file(path)


def test_validate_file_rejects_auditor_directory_mismatch(tmp_path):
    # The file lives under security/, but claims auditor: tests.
    path = tmp_path / "security" / "open" / "security-aabbccdd.md"
    path.parent.mkdir(parents=True)
    path.write_text(_render({**GOOD_FM, "auditor": "tests"}), encoding="utf-8")
    assert any("does not match directory" in e for e in findings.validate_file(path))


def test_validate_file_reports_unreadable_path(tmp_path):
    # A directory named like a finding: read_text raises IsADirectoryError (an OSError).
    d = tmp_path / "security" / "open" / "security-aabbccdd.md"
    d.mkdir(parents=True)
    errors = findings.validate_file(d)
    assert len(errors) == 1
    assert "cannot read" in errors[0]


def test_validate_file_reports_missing_frontmatter(tmp_path):
    path = tmp_path / "security" / "open" / "security-aabbccdd.md"
    path.parent.mkdir(parents=True)
    path.write_text("# T\n\nno frontmatter here\n", encoding="utf-8")
    assert findings.validate_file(path) == [f"{path}: missing frontmatter"]


GOOD_REC = {
    "id": "security-aabbccdd",
    "auditor": "security",
    "status": "fixed",
    "found": "2026-07-08",
    "resolved": "2026-07-09",
    "title": "T",
    "severity": "high",
    "category": "security",
}


def test_validate_ledger_record_accepts_the_baseline_fixture():
    assert findings.validate_ledger_record(dict(GOOD_REC), Path("resolved.jsonl"), 1) == []


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ({"id": ""}, "missing id"),
        ({"id": "notahash"}, "malformed id"),
        ({"status": "open"}, "resolved status must be fixed|invalid"),
        ({"auditor": ""}, "missing auditor"),
        ({"found": ""}, "missing found"),
        ({"resolved": ""}, "missing resolved"),
        ({"title": ""}, "missing title"),
        ({"found": "08-07-2026"}, "invalid found date"),
        ({"resolved": "yesterday"}, "invalid resolved date"),
        ({"severity": "enormous"}, "invalid severity"),
        ({"category": "banana"}, "invalid category"),
        ({"auditor": "Not An Auditor"}, "invalid auditor"),
        ({"extra": {"refs": "nowhere"}}, "malformed refs"),
        ({"extra": {"refs": '["nowhere"]'}}, "malformed refs"),
        ({"extra": {"verification": "certain"}}, "invalid verification 'certain'"),
        ({"extra": {"verification": "verified"}}, "no anchor is fingerprinted"),
        (
            {"extra": {"verification": "verified", "location": "src/auth.py:2"}},
            "no anchor is fingerprinted",
        ),
        ({"extra": {"refs": ["src/auth.py:2"]}}, "extra must map each key to a string"),
        ({"extra": ["src/auth.py:2"]}, "extra must map each key to a string"),
    ],
)
def test_validate_ledger_record_rejects_each_malformed_field(mutation, expected):
    rec = {**GOOD_REC, **mutation}
    errors = findings.validate_ledger_record(rec, Path("resolved.jsonl"), 7)
    assert any(expected in e for e in errors), errors
    assert all(e.startswith("resolved.jsonl:7: ") for e in errors)


@pytest.mark.parametrize(
    "extra",
    [
        None,
        {},
        {"cve": "CVE-2024-1234", "location": "src/auth.py:2", "location_sha": "gone"},
        {"verification": "unverified"},
        {"verification": "verified", "location": "a.py:2", "location_sha": "abcdef0123456789"},
        {"verification": "verified", "refs": '["a.py:2@abcdef0123456789", "b.py:3"]'},
    ],
)
def test_validate_ledger_record_accepts_what_a_resolved_finding_can_carry(extra):
    """The anchors are held to their form only. The source they name has moved on, which is
    what a fix does."""
    rec = {**GOOD_REC, "extra": extra}
    assert findings.validate_ledger_record(rec, Path("resolved.jsonl"), 7) == []


# --- store hygiene helpers and ledger-read guards (tests-47aa18b9) ---


def test_render_finding_rejects_a_quoted_frontmatter_value():
    """A pre-quoted value would not round-trip through parse_frontmatter, so the
    stored area would differ from the one that produced the content-hashed id."""
    with pytest.raises(findings.FindingError, match="must not be wrapped in quotes"):
        findings.render_finding({**GOOD_FM, "area": '"src/auth.py"'}, "T", BODY)


def test_read_ledger_reports_an_unreadable_ledger(tmp_path):
    findings.ledger_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    findings.ledger_path(tmp_path).mkdir()  # a directory where the file belongs
    errors: list[str] = []
    assert findings.read_ledger(tmp_path, errors) == []
    assert any("cannot read" in e for e in errors)


def test_read_ledger_skips_blanks_and_flags_non_object_lines(tmp_path):
    lp = findings.ledger_path(tmp_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text(f"\n  \n{json.dumps(GOOD_REC)}\n[1, 2]\n", encoding="utf-8")
    errors: list[str] = []
    recs = findings.read_ledger(tmp_path, errors)
    assert [r["id"] for r in recs] == [GOOD_REC["id"]]
    assert any("not a JSON object" in e for e in errors)


def test_resolved_records_tolerates_blank_bad_and_scalar_lines(tmp_path):
    lp = findings.ledger_path(tmp_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text(f"\nnot json\n42\n{json.dumps(GOOD_REC)}\n", encoding="utf-8")
    assert list(findings.resolved_records(tmp_path)) == [GOOD_REC["id"]]


def test_resolved_records_returns_empty_on_an_unreadable_ledger(tmp_path):
    lp = findings.ledger_path(tmp_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.mkdir()
    assert findings.resolved_records(tmp_path) == {}


def test_ledger_summary_skips_junk_lines(tmp_path):
    """INDEX.md is generated from this streaming read; a junk line must be skipped,
    not crash the regeneration `mise run check` depends on."""
    lp = findings.ledger_path(tmp_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text(f"\nnot json\n[1]\n{json.dumps(GOOD_REC)}\n", encoding="utf-8")
    assert findings._ledger_summary(tmp_path) == {GOOD_REC["id"]: ("security", "fixed")}


def test_ledger_reads_skip_records_with_no_id(tmp_path):
    """An id-less record cannot be keyed; both readers must drop it rather than
    index it under None and shadow a real finding."""
    lp = findings.ledger_path(tmp_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    idless = {k: v for k, v in GOOD_REC.items() if k != "id"}
    lp.write_text(f"{json.dumps(idless)}\n{json.dumps(GOOD_REC)}\n", encoding="utf-8")
    assert list(findings.resolved_records(tmp_path)) == [GOOD_REC["id"]]
    assert list(findings._ledger_summary(tmp_path)) == [GOOD_REC["id"]]


def test_validate_store_does_not_track_id_less_ledger_records_as_duplicates(tmp_path):
    lp = findings.ledger_path(tmp_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    idless = {k: v for k, v in GOOD_REC.items() if k != "id"}
    lp.write_text(f"{json.dumps(idless)}\n{json.dumps(idless)}\n", encoding="utf-8")
    errors = findings.validate_store(tmp_path)
    assert any("missing id" in e for e in errors)
    assert not any("duplicate ledger id" in e for e in errors)


@pytest.mark.parametrize("notes", ["", "   \n  "])
def test_resolve_with_blank_notes_appends_no_resolution_section(tmp_path, notes):
    """The ledger is append-only, so a blank `## Resolution` heading written by a
    regression here is permanent."""
    _new(tmp_path)
    fid = findings.finding_id("security", "src/auth.py", "Token compared with ==")
    findings.resolve_finding(tmp_path, fid, "fixed", notes, date="2026-07-09")
    body = findings.resolved_records(tmp_path)[fid]["body"]
    assert "## Resolution" not in body
    assert "## Problem" in body  # the original body survived intact


def test_force_reresolve_with_blank_notes_leaves_the_recorded_body_alone(tmp_path):
    _new(tmp_path)
    fid = findings.finding_id("security", "src/auth.py", "Token compared with ==")
    findings.resolve_finding(tmp_path, fid, "fixed", "first pass", date="2026-07-09")
    findings.resolve_finding(tmp_path, fid, "invalid", "", date="2026-07-10", force=True)
    rec = findings.resolved_records(tmp_path)[fid]
    assert rec["status"] == "invalid"
    assert rec["body"].count("## Resolution") == 1  # the original note, not a second empty one
    assert "first pass" in rec["body"]


def test_validate_accepts_a_resolved_file_with_a_well_formed_date(tmp_path):
    """The valid-date arm: previously only the missing and malformed dates were
    exercised, so a regression accepting nothing would still have passed."""
    fm = {**_drop("severity", "category", "area"), "status": "fixed", "resolved": "2026-07-09"}
    path = _write_finding(tmp_path, fm, state="resolved")
    assert findings.validate_file(path) == []


def test_migrate_v1_keeps_a_fenced_block_that_precedes_any_field(tmp_path):
    """A fence opening before the first `Field:` line has no open field to append
    to — the parser must not crash or mis-attribute it."""
    src = tmp_path / "nitpicker-findings.md"
    src.write_text(
        "# Nitpicker Findings\n"
        "Generated: 2026-04-24\n\n"
        "```text\n"
        "preamble fence, no finding is open yet\n"
        "```\n\n"
        "## Open Findings\n\n"
        "### Advisory\n\n"
        "#### [N-500] A finding\n"
        "Prose before any field line.\n"
        "Category: security\n"
        "Area: src/x.py\n"
        "Problem: p\n"
        "Evidence: e\n"
        "Impact: i\n"
        "Fix: f\n",
        encoding="utf-8",
    )
    root = tmp_path / "findings"
    assert findings.migrate_v1(src, root) == 1
    text = (root / "audit" / "open" / "N-500.md").read_text(encoding="utf-8")
    assert "preamble fence" not in text  # not attributed to the finding
    assert findings.validate_store(root) == []


def test_ledger_summary_returns_empty_on_an_unreadable_ledger(tmp_path, capsys):
    lp = findings.ledger_path(tmp_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.mkdir()
    assert findings._ledger_summary(tmp_path) == {}
    assert "cannot read" in capsys.readouterr().err


def test_pattern_covers_ignores_a_wildcard_only_pattern():
    # `**` collapses to an empty base — treating that as a match would report every
    # store as gitignored.
    assert findings._pattern_covers("**", "docs/audit/findings") is False
    assert findings._pattern_covers("docs/audit", "docs/audit/findings") is True
    assert findings._pattern_covers("docs/audit/findings/x.md", "docs/audit/findings") is False


def test_store_rel_falls_back_to_the_canonical_path_without_a_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(findings, "find_repo_root", lambda _p: None)
    assert findings._store_rel(tmp_path) == "docs/audit/findings"


def test_store_rel_falls_back_when_the_store_is_outside_the_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(findings, "find_repo_root", lambda _p: tmp_path / "elsewhere")
    assert findings._store_rel(tmp_path) == "docs/audit/findings"


def test_gitignore_scan_skips_comments_and_negations_and_survives_oserror(tmp_path):
    repo = tmp_path
    (repo / ".git").mkdir()
    store = repo / "docs" / "audit" / "findings"
    store.mkdir(parents=True)
    (repo / ".gitignore").write_text(
        "# a comment\n\n!docs/audit/findings\nunrelated/\n", encoding="utf-8"
    )
    assert findings.is_store_gitignored(store) is False

    (repo / ".gitignore").unlink()
    (repo / ".gitignore").mkdir()  # read_text now raises IsADirectoryError
    assert findings.is_store_gitignored(store) is False


def test_gitattributes_probe_and_writer_survive_an_unreadable_path(tmp_path):
    store = tmp_path / "docs" / "audit" / "findings"
    store.mkdir(parents=True)
    (store / ".gitattributes").mkdir()
    assert findings.store_gitattributes_present(store) is False

    (store / ".gitignore").mkdir()  # read_text raises inside ensure_store_gitattributes
    findings.ensure_store_gitattributes(store)  # must swallow the OSError, not crash


def test_new_finding_reports_a_collision_when_the_existing_file_is_unreadable(tmp_path):
    fid = findings.finding_id("security", "src/auth.py", "Token compared with ==")
    path = tmp_path / "security" / "open" / f"{fid}.md"
    path.mkdir(parents=True)  # a directory: exists() passes, read_text raises
    with pytest.raises(findings.FindingError, match="id collision"):
        _new(tmp_path)


def test_resolve_infers_the_auditor_from_the_directory(tmp_path):
    """A hand-written finding with no `auditor:` still resolves — the directory is
    the fallback, and the resulting ledger record must carry it."""
    path = tmp_path / "security" / "open" / "security-aabbccdd.md"
    path.parent.mkdir(parents=True)
    path.write_text(_render(_drop("auditor")), encoding="utf-8")
    findings.resolve_finding(tmp_path, "security-aabbccdd", "fixed", "done", date="2026-07-09")
    assert findings.resolved_records(tmp_path)["security-aabbccdd"]["auditor"] == "security"


def test_force_resolve_rewrites_the_ledger_when_the_id_is_open_and_recorded(tmp_path):
    """The both-halves state validate_store flags: force must rewrite the record in
    place rather than appending a second one."""
    path = _write_finding(tmp_path, dict(GOOD_FM))
    findings.append_ledger(tmp_path, {**GOOD_REC, "title": "stale"})
    findings.resolve_finding(
        tmp_path, GOOD_FM["id"], "invalid", "wrong call", date="2026-07-10", force=True
    )
    recs = [
        json.loads(ln)
        for ln in findings.ledger_path(tmp_path).read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert [r["id"] for r in recs] == [GOOD_FM["id"]]  # rewritten, not duplicated
    assert recs[0]["status"] == "invalid"
    assert not path.exists()


def test_show_falls_through_to_the_ledger_when_the_open_file_vanishes(tmp_path, monkeypatch):
    """A concurrent resolve can unlink the open file between the glob and the read."""
    open_file = _write_finding(tmp_path, dict(GOOD_FM))
    findings.append_ledger(tmp_path, GOOD_REC)
    real_read_text = Path.read_text

    def _vanished(self, *a, **k):
        if self == open_file:
            raise FileNotFoundError("resolved concurrently")
        return real_read_text(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", _vanished)
    shown = findings.show_finding(tmp_path, GOOD_FM["id"])
    assert "status: fixed" in shown


def test_validate_store_flags_a_legacy_resolved_tree_and_duplicate_ids(tmp_path):
    legacy = tmp_path / "audit" / "resolved" / "N-003.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(_render({**GOOD_FM, "id": "N-003"}), encoding="utf-8")
    _write_finding(tmp_path, dict(GOOD_FM))
    _write_finding(tmp_path, {**GOOD_FM, "auditor": "tests"})
    errors = findings.validate_store(tmp_path)
    assert any("legacy resolved file outside the ledger" in e for e in errors)
    assert any("duplicate id" in e for e in errors)


def test_validate_store_reports_an_unreadable_ledger(tmp_path):
    lp = findings.ledger_path(tmp_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.mkdir()
    assert any("cannot read" in e for e in findings.validate_store(tmp_path))


def test_validate_store_skips_blank_ledger_lines_and_flags_scalars(tmp_path):
    lp = findings.ledger_path(tmp_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lp.write_text(f'\n{json.dumps(GOOD_REC)}\n"a string"\n', encoding="utf-8")
    errors = findings.validate_store(tmp_path)
    assert any("not a JSON object" in e for e in errors)


def _legacy_resolved(root: Path, auditor: str, fid: str, **fm) -> Path:
    path = root / auditor / "resolved" / f"{fid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    front = {"id": fid, "status": "fixed", "found": "2026-07-08", "resolved": "2026-07-09", **fm}
    path.write_text(_render(front, title="T", body="## Resolution\nDone.\n"), encoding="utf-8")
    return path


def test_migrate_resolved_dry_run_reports_without_writing(tmp_path, capsys):
    path = _legacy_resolved(tmp_path, "audit", "N-001")
    appended, total = findings.migrate_resolved(tmp_path, dry_run=True)
    assert (appended, total) == (1, 1)
    out = capsys.readouterr().out
    assert "WOULD APPEND N-001" in out
    assert f"WOULD DELETE {path}" in out
    assert path.exists()
    assert not findings.ledger_path(tmp_path).exists()


def test_migrate_resolved_deletes_an_already_recorded_duplicate(tmp_path):
    _legacy_resolved(tmp_path, "audit", "N-001")
    findings.migrate_resolved(tmp_path)
    again = _legacy_resolved(tmp_path, "audit", "N-001")
    appended, total = findings.migrate_resolved(tmp_path)
    assert (appended, total) == (0, 1)  # nothing appended, the file still removed
    assert not again.exists()


def test_migrate_resolved_synthesises_a_date_when_none_is_recorded(tmp_path):
    path = tmp_path / "audit" / "resolved" / "N-002.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        _render({"id": "N-002", "auditor": "audit", "status": "fixed"}, body="## Resolution\nx\n"),
        encoding="utf-8",
    )
    findings.migrate_resolved(tmp_path)
    rec = findings.resolved_records(tmp_path)["N-002"]
    assert rec["resolved"] == "1970-01-01"
    assert rec["date_synthesised"] is True


def test_migrate_resolved_infers_the_auditor_and_rejects_a_bad_status(tmp_path):
    path = tmp_path / "audit" / "resolved" / "N-004.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        _render({"id": "N-004", "status": "fixed", "resolved": "2026-07-09"}, body="## R\nx\n"),
        encoding="utf-8",
    )
    findings.migrate_resolved(tmp_path)
    assert findings.resolved_records(tmp_path)["N-004"]["auditor"] == "audit"

    bad = tmp_path / "audit" / "resolved" / "N-005.md"
    bad.parent.mkdir(parents=True, exist_ok=True)  # migrate_resolved removed the tree
    bad.write_text(
        _render({"id": "N-005", "auditor": "audit", "status": "open"}, body="## R\nx\n"),
        encoding="utf-8",
    )
    with pytest.raises(findings.FindingError, match="unrecognised status"):
        findings.migrate_resolved(tmp_path)


def test_migrate_resolved_reports_an_unreadable_legacy_file(tmp_path):
    (tmp_path / "audit" / "resolved" / "N-006.md").mkdir(parents=True)
    with pytest.raises(findings.FindingError, match="cannot read"):
        findings.migrate_resolved(tmp_path)


def test_migrate_v1_dry_run_reports_without_writing(tmp_path, capsys):
    src = tmp_path / "nitpicker-findings.md"
    src.write_text(V1_DOC, encoding="utf-8")
    root = tmp_path / "findings"
    assert findings.migrate_v1(src, root, dry_run=True) == 3
    out = capsys.readouterr().out
    assert "WOULD WRITE" in out
    assert "WOULD APPEND" in out
    assert not root.exists() or list(root.glob("*/open/*.md")) == []


def test_migrate_v1_refuses_when_an_open_id_is_already_in_the_ledger(tmp_path):
    src = tmp_path / "nitpicker-findings.md"
    src.write_text(V1_DOC, encoding="utf-8")
    root = tmp_path / "findings"
    findings.migrate_v1(src, root)
    # Re-resolve the migrated open finding, then re-migrate: the id is now in the
    # ledger while the source still lists it as open.
    findings.resolve_finding(root, "N-090", "fixed", "done", date="2026-07-09")
    with pytest.raises(findings.FindingError, match="duplicate id N-090"):
        findings.migrate_v1(src, root)


def test_migrate_v1_refuses_when_a_resolved_id_is_open_on_disk(tmp_path):
    src = tmp_path / "nitpicker-findings.md"
    src.write_text(V1_DOC, encoding="utf-8")
    root = tmp_path / "findings"
    findings.migrate_v1(src, root)
    findings.ledger_path(root).unlink()  # drop the ledger, keep N-102 open on disk
    (root / "audit" / "open" / "N-102.md").write_text(
        _render(
            {
                "id": "N-102",
                "auditor": "audit",
                "status": "open",
                "severity": "low",
                "category": "security",
                "area": "x",
                "found": "2026-07-08",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(findings.FindingError, match="duplicate id N-102"):
        findings.migrate_v1(src, root)


def test_list_filters_resolved_records_by_status(tmp_path):
    findings.append_ledger(tmp_path, GOOD_REC)
    findings.append_ledger(tmp_path, {**GOOD_REC, "id": "security-11223344", "status": "invalid"})
    fixed = findings.gather_findings(tmp_path, status="fixed")
    assert [r["id"] for r in fixed] == [GOOD_REC["id"]]


# --- CLI: the only findings-store interface in Copilot, pi and CI ---


def test_cli_new_reports_a_duplicate_and_exits_one(tmp_path, capsys):
    _new(tmp_path)
    code = findings.main(
        [
            "new",
            "--root",
            str(tmp_path),
            "--auditor",
            "security",
            "--severity",
            "high",
            "--category",
            "security",
            "--area",
            "src/auth.py",
            "--body",
            BODY,
            "Token compared with ==",
        ]
    )
    assert code == 1
    assert "ERROR" in capsys.readouterr().err


def test_cli_resolve_reports_an_unknown_id_and_exits_one(tmp_path, capsys):
    code = findings.main(
        [
            "resolve",
            "--root",
            str(tmp_path),
            "security-deadbeef",
            "--status",
            "fixed",
            "--notes",
            "n",
        ]
    )
    assert code == 1
    assert "ERROR" in capsys.readouterr().err


def test_cli_show_prints_a_finding_and_reports_an_unknown_id(tmp_path, capsys):
    path = _new(tmp_path)
    assert findings.main(["show", "--root", str(tmp_path), path.stem]) == 0
    assert "# Token compared with ==" in capsys.readouterr().out

    assert findings.main(["show", "--root", str(tmp_path), "security-deadbeef"]) == 1
    assert "ERROR" in capsys.readouterr().err


def test_cli_validate_on_explicit_paths(tmp_path, capsys):
    good = _write_finding(tmp_path, dict(GOOD_FM))
    assert findings.main(["validate", "--root", str(tmp_path), str(good)]) == 0
    assert "OK  findings store consistent." in capsys.readouterr().out

    bad = _write_finding(tmp_path, {**GOOD_FM, "status": "opne"})
    assert findings.main(["validate", "--root", str(tmp_path), str(bad)]) == 1
    out = capsys.readouterr().out
    assert "ERROR" in out
    assert "error(s) in findings store." in out


def test_cli_validate_on_a_missing_root_is_not_a_failure(tmp_path, capsys):
    missing = tmp_path / "nope"
    assert findings.main(["validate", "--root", str(missing)]) == 0
    assert "nothing to check" in capsys.readouterr().out


def test_cli_validate_warns_about_review_hygiene(tmp_path, capsys):
    _write_finding(tmp_path, dict(GOOD_FM))
    assert findings.main(["validate", "--root", str(tmp_path)]) == 0
    assert "WARNING" in capsys.readouterr().out


def test_cli_baseline_clear(tmp_path, capsys):
    assert findings.main(["baseline", "--root", str(tmp_path), "--clear"]) == 0
    assert "no baseline to clear" in capsys.readouterr().out

    _new(tmp_path)
    findings.main(["baseline", "--root", str(tmp_path)])
    capsys.readouterr()
    assert findings.main(["baseline", "--root", str(tmp_path), "--clear"]) == 0
    assert "baseline cleared" in capsys.readouterr().out


def test_cli_baseline_clear_refuses_a_store_linked_outside_the_repo(tmp_path, capsys):
    """A committed store symlink must not turn --clear into a delete elsewhere."""
    repo, victim = tmp_path / "repo", tmp_path / "victim"
    (repo / ".git").mkdir(parents=True)
    victim.mkdir()
    (victim / findings.BASELINE_NAME).write_text('{"ids": []}\n', encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "findings").symlink_to(victim)
    assert findings.main(["baseline", "--root", str(repo / "docs" / "findings"), "--clear"]) == 1
    assert "ERROR" in capsys.readouterr().err
    assert (victim / findings.BASELINE_NAME).exists()


def test_cli_migrate_dry_run_then_real(tmp_path, capsys):
    src = tmp_path / "nitpicker-findings.md"
    src.write_text(V1_DOC, encoding="utf-8")
    root = tmp_path / "findings"

    assert findings.main(["migrate", "--root", str(root), "--dry-run", str(src)]) == 0
    out = capsys.readouterr().out
    assert "would migrate 3 finding(s)" in out
    assert "dry run: would migrate 3 finding(s) in total" in out

    assert findings.main(["migrate", "--root", str(root), str(src)]) == 0
    assert "total: 3" in capsys.readouterr().out
    assert (root / "INDEX.md").exists()


def test_cli_migrate_reports_a_bad_source_and_exits_one(tmp_path, capsys):
    root = tmp_path / "findings"
    assert findings.main(["migrate", "--root", str(root), str(tmp_path / "gone.md")]) == 1
    assert "ERROR" in capsys.readouterr().err


def test_cli_migrate_resolved_dry_run_then_real(tmp_path, capsys):
    _legacy_resolved(tmp_path, "audit", "N-001")

    assert findings.main(["migrate-resolved", "--root", str(tmp_path), "--dry-run"]) == 0
    assert "would migrate 1 finding(s), remove 1 file(s)" in capsys.readouterr().out

    assert findings.main(["migrate-resolved", "--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "migrated 1 resolved finding(s)" in out
    assert "(1 file(s) removed)" in out
    assert findings.resolved_records(tmp_path)["N-001"]["status"] == "fixed"


def test_cli_migrate_resolved_reports_a_conflict_and_exits_one(tmp_path, capsys):
    (tmp_path / "audit" / "resolved" / "N-006.md").mkdir(parents=True)
    assert findings.main(["migrate-resolved", "--root", str(tmp_path)]) == 1
    assert "ERROR" in capsys.readouterr().err


def test_module_runs_as_a_script(monkeypatch, capsys, tmp_path):
    """Covers the `if __name__ == '__main__'` body — the only wiring to main()."""
    monkeypatch.setattr(sys, "argv", ["findings.py", "validate", "--root", str(tmp_path / "nope")])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(_TOOL), run_name="__main__")
    assert exc.value.code == 0
    assert "nothing to check" in capsys.readouterr().out


# ── audit fix pass: store integrity ───────────────────────────────────────────


def _victim(tmp_path: Path, name: str = "victim.txt", text: str = "PRECIOUS\n") -> Path:
    """A file outside the store that no store operation may touch."""
    victim = tmp_path / "outside" / name
    victim.parent.mkdir(exist_ok=True)
    victim.write_text(text, encoding="utf-8")
    return victim


class TestStoreRefusesSymlinks:
    """security-3fbe26a3: the store lives inside the repository under audit.

    Every fixed name in it is therefore attacker-controlled, and `git clone`
    preserves symlinks — so a committed link must never carry a store read or
    write outside the store.
    """

    def test_a_symlinked_lock_file_is_not_truncated(self, tmp_path):
        store = tmp_path / "store"
        store.mkdir()
        victim = _victim(tmp_path)
        (store / ".lock").symlink_to(victim)
        with pytest.raises(findings.FindingError, match="symlink"):
            findings.write_index(store)
        assert victim.read_text(encoding="utf-8") == "PRECIOUS\n"

    def test_a_symlinked_ledger_is_neither_appended_nor_chmodded(self, tmp_path):
        store = tmp_path / "store"
        path = _new(store)
        victim = _victim(tmp_path)
        victim.chmod(0o644)
        findings.ledger_path(store).symlink_to(victim)
        with pytest.raises(findings.FindingError, match="symlink"):
            findings.resolve_finding(store, path.stem, "fixed", "done")
        assert victim.read_text(encoding="utf-8") == "PRECIOUS\n"
        assert stat.S_IMODE(victim.stat().st_mode) == 0o644
        assert path.exists(), "a refused resolve must not delete the open finding"

    def test_a_symlinked_ledger_is_not_read(self, tmp_path):
        store = tmp_path / "store"
        store.mkdir()
        victim = _victim(tmp_path, text='{"id": "audit-00000001", "title": "leak"}\n')
        findings.ledger_path(store).symlink_to(victim)
        errors: list[str] = []
        assert findings.read_ledger(store, errors) == []
        assert any("symlink" in e for e in errors)
        assert findings._ledger_summary(store) == {}
        assert any("symlink" in e for e in findings.validate_store(store))

    def test_a_symlinked_baseline_waives_nothing(self, tmp_path, capsys):
        store = tmp_path / "store"
        fid = _new(store).stem
        victim = _victim(tmp_path, text=json.dumps({"ids": [fid]}))
        findings.baseline_path(store).symlink_to(victim)
        errors: list[str] = []
        assert findings.read_baseline(store, errors) == set()
        assert len(errors) == 1 and "symlink" in errors[0]
        assert findings.main(["list", "--root", str(store)]) == 0
        out, err = capsys.readouterr()
        assert fid in out and "not shown" not in out
        assert "symlink" in err
        assert "· baselined" not in findings.build_index(store)

    @pytest.mark.parametrize("name", ["baseline.json", "INDEX.md", ".gitignore", ".gitattributes"])
    def test_no_command_reads_a_store_file_through_a_link(self, tmp_path, monkeypatch, name):
        """A committed link to a device that never ends would hang the read, or fill the memory."""
        store = tmp_path / "store"
        _new(store)
        (store / name).symlink_to(_victim(tmp_path))
        read = Path.read_text

        def _not_through_a_link(path, *args, **kwargs):
            """`Path.read_text`, but a read through a link fails the test instead."""
            assert not path.is_symlink(), f"read through the link {path}"
            return read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _not_through_a_link)
        for command in ("list", "validate", "index"):
            findings.main([command, "--root", str(store)])

    def test_a_symlinked_index_does_not_make_a_project_root_a_store(self, tmp_path):
        (tmp_path / "Makefile").write_text("", encoding="utf-8")
        victim = _victim(tmp_path, text=findings._INDEX_SIGNATURE)
        (tmp_path / "INDEX.md").symlink_to(victim)
        with pytest.raises(findings.FindingError, match="project root"):
            findings.write_index(tmp_path)

    def test_a_symlinked_index_does_not_hide_a_stored_change(self, tmp_path, capsys):
        store = tmp_path / "store"
        fid = _new(store).stem
        victim = _victim(tmp_path)
        before = victim.read_text(encoding="utf-8")
        (store / "INDEX.md").symlink_to(victim)
        assert findings.main(["baseline", "--root", str(store)]) == 1
        out, err = capsys.readouterr()
        assert "baselined 1 open finding(s)" in out
        assert "symlink" in err and "is stored" in err
        assert findings.read_baseline(store) == {fid}
        assert victim.read_text(encoding="utf-8") == before

    def test_a_symlinked_baseline_is_not_replaced(self, tmp_path, capsys):
        store = tmp_path / "store"
        _new(store)
        victim = _victim(tmp_path)
        before = victim.read_text(encoding="utf-8")
        findings.baseline_path(store).symlink_to(victim)
        assert findings.main(["baseline", "--root", str(store), "--force"]) == 1
        out, err = capsys.readouterr()
        assert not out and "symlink" in err
        assert victim.read_text(encoding="utf-8") == before

    def test_a_symlinked_gitignore_of_the_repository_is_not_read(self, tmp_path, monkeypatch):
        """Git does not follow one either, so without git the answer stays the same."""
        (tmp_path / ".git").mkdir()
        (tmp_path / ".gitignore").symlink_to(_victim(tmp_path, text="docs/audit/\n"))
        store = tmp_path / "docs" / "audit" / "findings"
        store.mkdir(parents=True)

        def _missing(*_a, **_k):
            """A machine without git."""
            raise FileNotFoundError("git")

        monkeypatch.setattr(findings.subprocess, "run", _missing)
        assert findings.is_store_gitignored(store) is False

    def test_a_symlinked_legacy_resolved_file_is_not_migrated(self, tmp_path):
        store = tmp_path / "store"
        path = _legacy_resolved(store, "audit", "N-001")
        victim = _victim(tmp_path, text=path.read_text(encoding="utf-8"))
        path.unlink()
        path.symlink_to(victim)
        with pytest.raises(findings.FindingError, match="symlink"):
            findings.migrate_resolved(store)
        assert path.is_symlink()
        assert not findings.ledger_path(store).exists()

    def test_a_symlinked_open_finding_is_not_taken_for_a_migrated_one(self, tmp_path):
        src = tmp_path / "nitpicker-findings.md"
        src.write_text(V1_DOC, encoding="utf-8")
        store = tmp_path / "store"
        findings.migrate_v1(src, store)
        path = store / "audit" / "open" / "N-090.md"
        victim = _victim(tmp_path, text=path.read_text(encoding="utf-8"))
        path.unlink()
        path.symlink_to(victim)
        with pytest.raises(findings.FindingError, match="symlink"):
            findings.migrate_v1(src, store)

    def test_a_symlinked_open_finding_is_not_read(self, tmp_path):
        store = tmp_path / "store"
        victim = _victim(tmp_path, text="PRIVATE KEY MATERIAL\n")
        entry = store / "security" / "open" / "security-0000000a.md"
        entry.parent.mkdir(parents=True)
        entry.symlink_to(victim)
        with pytest.raises(findings.FindingError, match="symlink"):
            findings.show_finding(store, entry.stem)
        errors: list[str] = []
        assert findings.iter_open(store, errors) == []
        assert any("symlink" in e for e in errors)
        with pytest.raises(findings.FindingError, match="symlink"):
            findings.resolve_finding(store, entry.stem, "fixed", "n")
        assert entry.is_symlink()

    def test_a_symlinked_directory_inside_the_store_is_not_followed(self, tmp_path):
        store = tmp_path / "store"
        store.mkdir()
        outside = tmp_path / "outside" / "open"
        outside.mkdir(parents=True)
        (outside / "security-0000000a.md").write_text("SECRET\n", encoding="utf-8")
        (store / "security").symlink_to(outside.parent)
        with pytest.raises(findings.FindingError, match="symlink"):
            findings.show_finding(store, "security-0000000a")
        assert findings.iter_open(store, []) == []

    def test_a_store_reached_through_a_symlinked_directory_is_refused(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        elsewhere = tmp_path / "elsewhere"
        # A `.git` at the link target must not end the walk before the link
        # itself is inspected, or linking `docs` at another repository escapes.
        (elsewhere / ".git").mkdir(parents=True)
        (repo / "docs").symlink_to(elsewhere)
        store = repo / "docs" / "audit" / "findings"
        with pytest.raises(findings.FindingError, match="symlink"):
            _new(store)
        assert not (elsewhere / "audit").exists()
        errors: list[str] = []
        assert findings.iter_open(store, errors) == []
        assert any("symlink" in e for e in errors)
        with pytest.raises(findings.FindingError, match="symlink"):
            findings.show_finding(store, "security-0000000a")

    def test_the_store_walk_stops_at_the_repository_root(self, tmp_path):
        """A symlink ABOVE the repository is the user's layout, not the audited tree's."""
        real = tmp_path / "real"
        (real / "repo" / ".git").mkdir(parents=True)
        (tmp_path / "link").symlink_to(real)
        store = tmp_path / "link" / "repo" / "docs" / "audit" / "findings"
        assert _new(store).exists()

    def test_symlinked_hygiene_files_are_not_written_through(self, tmp_path):
        store = tmp_path / "store"
        store.mkdir()
        gi_victim = _victim(tmp_path, "gi.txt")
        ga_victim = _victim(tmp_path, "ga.txt")
        (store / ".gitignore").symlink_to(gi_victim)
        (store / ".gitattributes").symlink_to(ga_victim)
        findings.ensure_store_gitattributes(store)
        assert gi_victim.read_text(encoding="utf-8") == "PRECIOUS\n"
        assert ga_victim.read_text(encoding="utf-8") == "PRECIOUS\n"

    def test_the_cli_reports_a_refused_store_instead_of_a_traceback(self, tmp_path, capsys):
        store = tmp_path / "store"
        store.mkdir()
        (store / ".lock").symlink_to(_victim(tmp_path))
        assert findings.main(["index", "--root", str(store)]) == 1
        assert "symlink" in capsys.readouterr().err


def test_store_lock_excludes_a_second_holder(tmp_path):
    """tests-fb5eb5f2: the lock's exclusion itself, not merely that it was entered.

    Probing with a SHARED non-blocking lock is what makes this catch both
    regressions: it is refused only while the holder has the lock EXCLUSIVELY,
    so a `LOCK_EX` weakened to `LOCK_SH`, or the flock removed, both let it in.
    """
    fcntl = pytest.importorskip("fcntl")
    with (
        findings.store_lock(tmp_path),
        (tmp_path / ".lock").open("rb") as other,
        pytest.raises(BlockingIOError),
    ):
        fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
    with (tmp_path / ".lock").open("rb") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(other, fcntl.LOCK_UN)


def test_store_lock_creates_the_lock_owner_only(tmp_path):
    """CodeQL py/overly-permissive-file: the lock was created 0o644, world-readable.

    The umask is pinned to 0o022 because a stricter one narrows 0o644 to 0o600
    and the test would pass against the permissive mode it exists to catch.
    """
    pytest.importorskip("fcntl")
    old = os.umask(0o022)
    try:
        with findings.store_lock(tmp_path):
            pass
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / ".lock").stat().st_mode) == 0o600


class TestAtomicStoreWrites:
    """reliability-ce1b17bb: every store writer goes through one mkstemp helper."""

    def test_a_failed_finding_write_leaves_no_temp_file(self, tmp_path):
        body = "## Problem\n\ud800\n\n## Evidence\ne\n\n## Impact\ni\n\n## Fix\nf\n"
        with pytest.raises(UnicodeEncodeError):
            _new(tmp_path, body=body)
        assert [p for p in tmp_path.rglob("*") if p.name.endswith(".tmp")] == []

    def test_a_planted_pid_temp_symlink_is_not_followed_by_any_writer(self, tmp_path):
        pid = os.getpid()
        root = tmp_path / "store"
        root.mkdir()
        victims = []

        def plant(target: Path) -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            victim = _victim(tmp_path, f"v{len(victims)}.txt")
            target.with_name(f"{target.name}.{pid}.tmp").symlink_to(victim)
            victims.append(victim)

        fid = findings.finding_id("security", "src/auth.py", "Token compared with ==")
        plant(root / "security" / "open" / f"{fid}.md")
        _new(root)
        plant(root / "INDEX.md")
        findings.write_index(root)
        plant(findings.baseline_path(root))
        findings.write_baseline(root, [fid], "2026-07-08")
        src = tmp_path / "nitpicker-findings.md"
        src.write_text(V1_DOC, encoding="utf-8")
        plant(root / "audit" / "open" / "N-090.md")
        findings.migrate_v1(src, root)
        for victim in victims:
            assert victim.read_text(encoding="utf-8") == "PRECIOUS\n", victim

    def test_a_symlinked_destination_is_refused(self, tmp_path):
        victim = _victim(tmp_path)
        (tmp_path / "INDEX.md").symlink_to(victim)
        with pytest.raises(findings.FindingError, match="symlink"):
            findings._atomic_write(tmp_path / "INDEX.md", "x")
        assert victim.read_text(encoding="utf-8") == "PRECIOUS\n"

    def test_the_data_is_fsynced_before_the_rename(self, tmp_path, monkeypatch):
        calls: list[str] = []
        real_fsync, real_replace = os.fsync, os.replace
        monkeypatch.setattr(
            findings.os, "fsync", lambda fd: calls.append("fsync") or real_fsync(fd)
        )
        monkeypatch.setattr(
            findings.os,
            "replace",
            lambda *a, **k: calls.append("replace") or real_replace(*a, **k),
        )
        findings._atomic_write(tmp_path / "f.md", "text\n")
        assert calls.index("fsync") < calls.index("replace")
        assert (tmp_path / "f.md").read_text(encoding="utf-8") == "text\n"

    def test_a_temp_name_that_is_taken_is_not_written_through(self, tmp_path, monkeypatch):
        victim = _victim(tmp_path)
        monkeypatch.setattr(findings.secrets, "token_hex", lambda _n: "0")
        (tmp_path / "0.tmp").symlink_to(victim)
        with pytest.raises(FileExistsError):
            findings._atomic_write(tmp_path / "f.md", "x")
        assert victim.read_text(encoding="utf-8") == "PRECIOUS\n"

    def test_a_name_as_long_as_the_filesystem_takes_can_be_written(self, tmp_path):
        """The temp file had the name of the file and more, which was then too long."""
        path = tmp_path / ("n" * os.pathconf(tmp_path, "PC_NAME_MAX"))
        findings._atomic_write(path, "text\n")
        assert path.read_text(encoding="utf-8") == "text\n"

    def test_a_folder_that_is_held_open_is_written_in_and_the_path_is_not(self, tmp_path):
        held, named = tmp_path / "held", tmp_path / "named"
        held.mkdir()
        named.mkdir()
        folder = os.open(held, os.O_RDONLY)
        try:
            findings._atomic_write(named / "f.json", "text\n", folder=folder)
            with pytest.raises(UnicodeEncodeError):
                findings._atomic_write(named / "f.json", "\ud800", folder=folder)
        finally:
            os.close(folder)
        assert [p.name for p in held.iterdir()] == ["f.json"]
        assert (held / "f.json").read_text(encoding="utf-8") == "text\n"
        assert [*named.iterdir()] == []


def test_validate_store_waits_for_a_writer_holding_the_store_lock(tmp_path):
    """concurrency-b0349752: validation must not interleave with a resolve's move.

    The resolve below appends the ledger record and unlinks the open file while
    holding the lock; a validation that ran in between reported both halves of
    that one move as corruption.
    """
    path = _new(tmp_path)
    result: list[list[str]] = []
    with findings.store_lock(tmp_path):
        worker = threading.Thread(target=lambda: result.append(findings.validate_store(tmp_path)))
        worker.start()
        worker.join(0.3)
        assert worker.is_alive(), "validate_store read the store while a writer held the lock"
        fm, title, body = findings.parse_finding(path.read_text(encoding="utf-8"))
        rec = findings._record_from_finding(fm, title, body, "fixed", "2026-07-09", path.stem)
        findings.append_ledger(tmp_path, rec)
        path.unlink()
    worker.join(10)
    assert result == [[]]


def test_validate_store_on_a_missing_root_creates_nothing(tmp_path):
    assert findings.validate_store(tmp_path / "nope") == []
    assert not (tmp_path / "nope").exists()


class TestMigrationsValidateBeforeWriting:
    """migrations-0078af5d: the ledger is append-only and migrate-resolved deletes
    its sources, so a record `validate` rejects must never be written."""

    def test_migrate_resolved_refuses_a_malformed_legacy_id(self, tmp_path):
        legacy = tmp_path / "security" / "resolved" / "sec_001.md"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(
            "---\nauditor: security\nstatus: fixed\nfound: 2026-07-08\n---\n\n# Old\n\nbody\n",
            encoding="utf-8",
        )
        with pytest.raises(findings.FindingError, match="malformed id 'sec_001'"):
            findings.migrate_resolved(tmp_path)
        assert legacy.exists()
        assert not findings.ledger_path(tmp_path).exists()

    def test_migrate_v1_takes_the_date_out_of_a_prose_fixed_field(self, tmp_path):
        src = tmp_path / "nitpicker-findings.md"
        src.write_text(
            V1_DOC.replace("Fixed: 2026-07-06", "Fixed: in commit abc1234 on 2026-07-05"),
            encoding="utf-8",
        )
        root = tmp_path / "findings"
        findings.migrate_v1(src, root)
        assert findings.resolved_records(root)["N-102"]["resolved"] == "2026-07-05"
        assert findings.validate_store(root) == []

    def test_migrate_v1_falls_back_when_fixed_holds_no_date(self, tmp_path):
        src = tmp_path / "nitpicker-findings.md"
        src.write_text(V1_DOC.replace("Fixed: 2026-07-06", "Fixed: in commit abc1234"), "utf-8")
        root = tmp_path / "findings"
        findings.migrate_v1(src, root)
        assert findings.resolved_records(root)["N-102"]["resolved"] == "2026-07-06"
        assert findings.validate_store(root) == []

    def test_migrate_v1_refuses_an_open_finding_validate_would_reject(self, tmp_path):
        src = tmp_path / "nitpicker-findings.md"
        src.write_text(V1_DOC.replace("Category: conventions", "Category: nonsense"), "utf-8")
        root = tmp_path / "findings"
        with pytest.raises(findings.FindingError, match="invalid category"):
            findings.migrate_v1(src, root)
        assert not (root / "audit" / "open" / "N-090.md").exists()
        assert not findings.ledger_path(root).exists()

    def test_migrate_v1_refuses_a_resolved_record_validate_would_reject(self, tmp_path):
        src = tmp_path / "nitpicker-findings.md"
        # A heading with no title yields a record the ledger validator rejects. (A
        # malformed id used to be the trigger; it now takes a content id instead.)
        src.write_text(V1_DOC.replace("[N-014] Suspected dead code", "[N-014]"), "utf-8")
        root = tmp_path / "findings"
        with pytest.raises(findings.FindingError, match="missing title"):
            findings.migrate_v1(src, root)
        assert not findings.ledger_path(root).exists()


def test_resolve_keeps_a_fenced_resolution_heading_quoted_in_evidence(tmp_path):
    """audit-85ca46a6: only a Resolution heading outside every fence is the tool's own."""
    body = (
        "## Problem\np\n\n## Evidence\n```markdown\n## Resolution\nquoted\n```\n\n"
        "## Impact\nimpact text\n\n## Fix\nfix text\n"
    )
    path = _new(tmp_path, body=body)
    findings.resolve_finding(tmp_path, path.stem, "fixed", "done")
    rec_body = findings.resolved_records(tmp_path)[path.stem]["body"]
    assert "impact text" in rec_body and "fix text" in rec_body
    assert rec_body.rstrip().endswith("## Resolution\ndone")


@pytest.mark.parametrize(
    "text",
    [
        "uses actions/checkout@v4.1.1",
        "lodash@4.17.21",
        "node_modules/.pnpm/lodash@4.17.21/node_modules",
        "pkg@1.2.3-beta.rc",
    ],
)
def test_redact_leaves_a_name_at_version_alone(text):
    """audit-348cfdf9: a version pin is not an email address."""
    assert findings.redact(text) == text


def test_redact_still_masks_an_email():
    assert findings.redact("mail alice.o@example.co.uk now") == "mail <email> now"


@pytest.mark.parametrize("sep", ["\r", "\x0b", "\x0c", "\x1c", "\x85", chr(0x2028), chr(0x2029)])
def test_new_rejects_every_line_separator_the_parser_splits_on(tmp_path, sep):
    """audit-fc9b0529: `parse_frontmatter` splits on every `str.splitlines` boundary."""
    with pytest.raises(findings.FindingError, match="single-line"):
        _new(tmp_path, area=f"src/x.py{sep}severity: critical", severity="low")
    with pytest.raises(findings.FindingError, match="single-line"):
        _new(tmp_path, title=f"t{sep}status: fixed")


def test_index_is_identical_for_a_relative_and_an_absolute_root(tmp_path, monkeypatch):
    """audit-5c6e99aa: the MCP server passes an absolute root, the CLI a relative one."""
    (tmp_path / ".git").mkdir()
    store = tmp_path / "docs" / "audit" / "findings"
    _new(store)
    monkeypatch.chdir(tmp_path)
    relative = findings.build_index(Path("docs/audit/findings"))
    absolute = findings.build_index(store)
    assert relative == absolute
    assert str(tmp_path) not in absolute
    assert "(docs/audit/findings/security/open/" in absolute


def test_index_escapes_markdown_in_titles_outside_code_spans(tmp_path):
    """A title is data: `__file__` rendered bold, and markdownlint --fix then
    rewrote the generated index to `**file**`. Code spans stay as written."""
    _new(tmp_path, title="paths from __file__ or *env* via <name> and [x](y) in `a_b*c`")
    out = findings.build_index(tmp_path)
    assert r"paths from \_\_file\_\_ or \*env\* via \<name> and \[x](y) in `a_b*c`" in out


_needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


@_needs_git
def test_gitignore_negation_that_reincludes_the_store_is_honoured(tmp_path):
    """audit-8afd787c: git decides what is ignored, negations included."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("docs/audit/*\n!docs/audit/findings/\n", encoding="utf-8")
    store = tmp_path / "docs" / "audit" / "findings"
    store.mkdir(parents=True)
    assert findings.is_store_gitignored(store) is False
    findings.ensure_store_gitattributes(store)
    assert (store / ".gitattributes").exists()


@_needs_git
def test_a_store_git_ignores_is_reported_ignored(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("docs/audit/\n", encoding="utf-8")
    store = tmp_path / "docs" / "audit" / "findings"
    store.mkdir(parents=True)
    assert findings.is_store_gitignored(store) is True


def test_gitignore_detection_falls_back_when_git_cannot_run(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("docs/audit/\n", encoding="utf-8")
    store = tmp_path / "docs" / "audit" / "findings"
    store.mkdir(parents=True)

    def _missing(*_a, **_k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(findings.subprocess, "run", _missing)
    assert findings.is_store_gitignored(store) is True


def test_gitignore_query_disables_the_audited_repos_command_config(tmp_path, monkeypatch):
    """security-02c0e5c1: the audited tree's .git/config must not pick a command.

    `--no-index` happens to skip the fsmonitor refresh today; the overrides make
    that a decision rather than a side effect of a flag chosen for another reason.
    """
    (tmp_path / ".git").mkdir()
    store = tmp_path / "docs" / "audit" / "findings"
    store.mkdir(parents=True)
    seen = []

    def _record(argv, **_k):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(findings.subprocess, "run", _record)
    findings.is_store_gitignored(store)
    argv = seen[0]
    sub = argv.index("check-ignore")
    overrides = [argv[i + 1] for i in range(sub) if argv[i] == "-c"]
    assert "core.fsmonitor=false" in overrides
    assert "core.hooksPath=/dev/null" in overrides


def test_migrate_v1_refuses_an_open_id_already_open_under_another_auditor(tmp_path):
    """audit-c29fa56c: legacy ids recur across v1 documents."""
    doc = (
        "# Findings\nGenerated: 2026-04-24\n\n## Open Findings\n\n### High\n\n"
        "#### [N-1] Something\nCategory: security\nArea: src/a.py\n"
        "Problem: p\nEvidence: e\nImpact: i\nFix: f\n"
    )
    first = tmp_path / "security-findings.md"
    second = tmp_path / "doc-auditor-findings.md"
    first.write_text(doc, encoding="utf-8")
    second.write_text(doc, encoding="utf-8")
    root = tmp_path / "findings"
    assert findings.migrate_v1(first, root) == 1
    with pytest.raises(findings.FindingError, match="duplicate id N-1"):
        findings.migrate_v1(second, root)
    assert not (root / "docs" / "open" / "N-1.md").exists()
    assert findings.validate_store(root) == []


def test_normalize_body_does_not_treat_an_issue_reference_as_a_heading():
    """audit-53e314fa: CommonMark needs `#`{1,6} then a space or end of line."""
    text = "Tracked in\n#123 upstream issue\nand more"
    assert findings._normalize_body(text) == text
    assert findings._normalize_body("a\n#\nb") == "a\n\n#\n\nb"


@pytest.mark.parametrize(
    "argv",
    [["show", "NOT_AN_ID!"], ["resolve", "NOT_AN_ID!", "--status", "fixed", "--notes", "n"]],
)
def test_cli_malformed_id_is_a_usage_error(tmp_path, capsys, argv):
    """contract-c3333311: 2 means the invocation was wrong, per the module docstring."""
    assert findings.main([*argv, "--root", str(tmp_path)]) == 2
    assert "malformed finding id" in capsys.readouterr().err


def test_module_docstring_lists_every_subcommand(capsys):
    """docs-b0920198: `--help` prints the docstring, which is how an agent finds a command."""
    with pytest.raises(SystemExit):
        findings.main(["--help"])
    choices = re.search(r"\{([a-z,-]+)\}", capsys.readouterr().out)
    assert choices
    listed = re.findall(r"^    ([a-z-]+)\s", findings.__doc__ or "", re.MULTILINE)
    assert sorted(choices.group(1).split(",")) == sorted(listed)


def test_parse_frontmatter_without_a_closing_fence_is_all_body():
    text = "---\nid: N-1\nno closing fence\n"
    assert findings.parse_frontmatter(text) == ({}, text)


def test_parse_frontmatter_unquotes_a_quoted_value():
    fm, body = findings.parse_frontmatter("---\nid: \"N-1\"\narea: 'a b'\n---\nbody\n")
    assert fm == {"id": "N-1", "area": "a b"}
    assert body == "body\n"


def test_validate_store_reports_a_symlinked_store_instead_of_locking_through_it(tmp_path):
    """security-3fbe26a3 via concurrency-b0349752: the lock would be created in the target."""
    real = tmp_path / "real"
    real.mkdir()
    store = tmp_path / "store"
    store.symlink_to(real)
    errors = findings.validate_store(store)
    assert len(errors) == 1 and "symlink" in errors[0]
    assert not (real / ".lock").exists()


def test_gather_findings_limit_truncates_and_clamps_negative_to_empty(tmp_path):
    _new(tmp_path)
    assert len(findings.gather_findings(tmp_path)) == 1
    assert findings.gather_findings(tmp_path, limit=0) == []
    assert findings.gather_findings(tmp_path, limit=-3) == []


# --- v1 documents written by agents, not to the 1.x spec ---
#
# The 1.x nitpicker skill never specified its document's field or id format, so
# agents wrote their own. This one is verbatim from a real repository: bullet
# fields (a bulleted `Generated:` too), a repeated field, id `N1`, and a notes
# section after the finding. `migrate` refused it outright.

AGENT_V1_DOC = """# Nitpicker Findings

- Generated: 2026-06-25
- Last validated: 2026-06-25
- Scope: all uncommitted changes (changed-files mode) on branch `chore/upgrades`

## Summary

- Total: 1 | Open: 1 | Fixed: 0 | Invalid: 0

Reviewed changes:

- Prettier YAML reformats: `codeql.yml`, `stale.yml`, `sync-labels.yml`, `.yarnrc.yml`
- `js-yaml` resolution added to `package.json`
- node_modules cache-key change in `pr.yml` and `publish.yml`
- New config files: `.coderabbit.yaml`, `.mega-linter.yml`

No correctness, security, reliability, maintainability, or convention defects were found.

## Open Findings

### Advisory

#### [N1] zizmor online-audit re-enable cannot be confirmed without a CI run

- Category: reliability
- Area: `.mega-linter.yml`
- Problem: Exposing `GITHUB_TOKEN` lets zizmor's online `impostor-commit` audit authenticate instead of returning HTTP 401.
- Evidence: `ACTION_ZIZMOR_UNSECURED_ENV_VARIABLES` is in the MegaLinter v9.5.0 schema and is the documented remedy.
- Evidence: Online audits run only inside MegaLinter's CI; local validation cannot exercise the token hand-off.
- Impact: Informational. If MegaLinter does not surface `GITHUB_TOKEN` to the zizmor step in CI, the 401 may persist.
- Fix: No action now. If CI still 401s, set `ACTION_ZIZMOR_ARGUMENTS: --no-online-audits` to skip only online audits.

## Verification notes (no findings)

- Prettier quote changes parse to identical YAML trees versus `HEAD` for all four files; no semantic change.
- `js-yaml` `^4.2.0` removes the vulnerable `4.1.1` (CVE-2026-53550); only `4.2.0` remains, with no `3.x` consumer.
- Cache key `hashFiles('.nvmrc', '**/yarn.lock')` references existing files; no `restore-keys`, so a Node bump misses cleanly.
- `.coderabbit.yaml` and `.mega-linter.yml` pass prettier and yamllint, and validate against their published JSON schemas.
- `zizmor --persona auditor .github/workflows/` reports no findings.

## Fixed

None.

## Invalid

None.
"""  # noqa: E501 — verbatim from a real repository; rewrapping would change it


def _migrate_agent_doc(tmp_path, doc=AGENT_V1_DOC, name="nitpicker-findings.md"):
    src = tmp_path / name
    src.write_text(doc, encoding="utf-8")
    root = tmp_path / "findings"
    return findings.migrate_v1(src, root), root


def test_migrate_v1_accepts_the_agent_written_document(tmp_path):
    n, root = _migrate_agent_doc(tmp_path)
    assert n == 1
    (path,) = root.glob("audit/open/*.md")
    assert findings.validate_file(path) == []
    text = path.read_text(encoding="utf-8")
    assert "category: reliability" in text
    assert "found: 2026-06-25" in text
    assert "`.mega-linter.yml`" in text


def test_migrate_v1_gives_a_nonconforming_id_a_content_id_and_keeps_the_old_one(tmp_path):
    """`N1` fits neither id pattern; the native content id replaces it, traceably."""
    _n, root = _migrate_agent_doc(tmp_path)
    (path,) = root.glob("audit/open/*.md")
    title = "zizmor online-audit re-enable cannot be confirmed without a CI run"
    assert path.stem == findings.finding_id("audit", "`.mega-linter.yml`", title)
    assert "`N1`" in path.read_text(encoding="utf-8")


def test_migrate_v1_keeps_a_repeated_bullet_field_in_its_own_section(tmp_path):
    """Read as prose, a repeated field landed in whichever field came before it —
    here Impact — with its `- Evidence:` label left in the text."""
    lines = AGENT_V1_DOC.splitlines()
    second = next(i for i, ln in enumerate(lines) if ln.startswith("- Evidence: Online audits"))
    moved = lines.pop(second)
    lines.insert(next(i for i, ln in enumerate(lines) if ln.startswith("- Impact:")) + 1, moved)
    _n, root = _migrate_agent_doc(tmp_path, "\n".join(lines) + "\n")
    (path,) = root.glob("audit/open/*.md")
    text = path.read_text(encoding="utf-8")
    evidence = text.split("## Evidence", 1)[1].split("## Impact", 1)[0]
    impact_text = text.split("## Impact", 1)[1].split("## Fix", 1)[0]
    assert "documented remedy" in evidence
    assert "local validation cannot exercise" in evidence
    assert "local validation cannot exercise" not in impact_text
    assert "- Evidence:" not in text


def test_migrate_v1_ends_a_bulleted_finding_at_the_next_section(tmp_path):
    """An unindented `##` cannot sit inside a list item, so after bullet fields it
    is structure: the notes section must not land in the finding's Fix."""
    _n, root = _migrate_agent_doc(tmp_path)
    (path,) = root.glob("audit/open/*.md")
    text = path.read_text(encoding="utf-8")
    assert "No action now" in text
    assert "Verification notes" not in text
    assert "Prettier quote changes" not in text


def test_migrate_v1_reports_a_skipped_section(tmp_path, capsys):
    _migrate_agent_doc(tmp_path)
    assert "verification notes (no findings)" in capsys.readouterr().err


def test_migrate_v1_refuses_an_unrecognized_section_that_holds_a_finding(tmp_path):
    """Skipping is for notes: a finding under an unknown heading must not vanish."""
    doc = (
        "# X Findings\nGenerated: 2026-04-24\n\n## Resolved\n\n#### [SEC-1] t\nCategory: security\n"
    )
    with pytest.raises(findings.FindingError, match="unrecognized v1 section"):
        _migrate_agent_doc(tmp_path, doc, "security-findings.md")


def test_migrate_v1_accepts_bold_labels(tmp_path):
    doc = AGENT_V1_DOC.replace("- Category: reliability", "- **Category:** reliability")
    _n, root = _migrate_agent_doc(tmp_path, doc)
    (path,) = root.glob("audit/open/*.md")
    assert "category: reliability" in path.read_text(encoding="utf-8")


def test_migrate_v1_gives_a_nonconforming_resolved_id_a_content_id(tmp_path):
    doc = AGENT_V1_DOC.replace(
        "## Fixed\n\nNone.",
        "## Fixed\n\n### Pass 1 — 2026-06-20\n\n"
        "#### [F2] an old one\n\n- Fixed: 2026-06-21\n- Notes: done",
    )
    _n, root = _migrate_agent_doc(tmp_path, doc)
    rid = findings.finding_id("audit", "", "an old one")
    rec = findings.resolved_records(root)[rid]
    assert rec["resolved"] == "2026-06-21"
    assert "`F2`" in rec["body"] and "done" in rec["body"]
    assert findings.validate_store(root) == []


PLAIN_TWO_SEVERITIES = """# Security Findings
Generated: 2026-04-24

## Open Findings

### High

#### [SEC-001] first
Category: security
Area: a.py
Problem: p
Evidence: e
Impact: i
Fix: f

### Low

#### [SEC-002] second
Category: security
Area: b.py
Problem: p
Evidence: e
Impact: i
Fix: f

## Fixed

### Pass 2 — 2026-05-01

#### [SEC-003] third
Fixed: yes
Notes: n3

### Pass 3 — 2026-06-01

#### [SEC-004] fourth
Fixed: yes
Notes: n4
"""


def test_migrate_v1_a_severity_heading_between_plain_findings_is_structure(tmp_path):
    """A plain-form finding used to swallow the next `### Low` into its Fix, and every
    later finding kept the earlier severity — in documents that follow the 1.x spec."""
    _n, root = _migrate_agent_doc(tmp_path, PLAIN_TWO_SEVERITIES, "security-findings.md")
    first = (root / "security" / "open" / "SEC-001.md").read_text(encoding="utf-8")
    second = (root / "security" / "open" / "SEC-002.md").read_text(encoding="utf-8")
    assert "severity: high" in first and "### Low" not in first
    assert "severity: low" in second


def test_migrate_v1_a_pass_heading_between_plain_resolved_findings_is_structure(tmp_path):
    _n, root = _migrate_agent_doc(tmp_path, PLAIN_TWO_SEVERITIES, "security-findings.md")
    records = findings.resolved_records(root)
    assert records["SEC-003"]["resolved"] == "2026-05-01"
    assert records["SEC-004"]["resolved"] == "2026-06-01"
    assert "Pass 3" not in records["SEC-003"]["body"]


_OPEN_HEAD = "# Security Findings\nGenerated: 2026-04-24\n\n## Open Findings\n\n### High\n\n"
_PLAIN_FINDING = (
    "#### [SEC-001] first\nCategory: security\nArea: a.py\n"
    "Problem: p\nEvidence: e\nImpact: i\nFix: f\n"
)


def test_migrate_v1_gives_an_id_outside_the_capture_a_content_id(tmp_path):
    """`[SEC_001]` used to fall outside the heading pattern, so the finding was
    dropped with nothing said; it now reaches the content-id fallback."""
    doc = _OPEN_HEAD + _PLAIN_FINDING.replace("SEC-001", "SEC_001")
    n, root = _migrate_agent_doc(tmp_path, doc, "security-findings.md")
    assert n == 1
    (path,) = root.glob("security/open/*.md")
    assert path.stem == findings.finding_id("security", "a.py", "first")
    assert "`SEC_001`" in path.read_text(encoding="utf-8")


def test_migrate_v1_refuses_a_finding_heading_it_cannot_read(tmp_path):
    """A `####` heading with no finding open is a finding the parser cannot read:
    refusing names it, where skipping it lost the finding."""
    doc = _OPEN_HEAD + "#### SEC-001 no brackets\nCategory: security\n"
    with pytest.raises(findings.FindingError, match="unreadable v1 finding heading"):
        _migrate_agent_doc(tmp_path, doc, "security-findings.md")


@pytest.mark.parametrize(
    "first",
    [
        # after the closing field: the heading is a skipped section
        _PLAIN_FINDING,
        # after an early field: the heading reads as that field's prose until a
        # finding follows, which shows it was a section after all
        "#### [SEC-001] first\nCategory: security\nArea: a.py\nProblem: p\n",
    ],
    ids=["after-fix", "mid-finding"],
)
def test_migrate_v1_refuses_a_finding_after_an_unknown_section_in_plain_form(tmp_path, first):
    """A finding after an unknown `##` would migrate under the section before it:
    `## Resolved` findings would reopen. That must refuse, not guess."""
    doc = (
        _OPEN_HEAD + first + "\n## Review notes\n\n" + _PLAIN_FINDING.replace("SEC-001", "SEC-002")
    )
    with pytest.raises(findings.FindingError, match="unrecognized v1 section 'review notes'"):
        _migrate_agent_doc(tmp_path, doc, "security-findings.md")


def test_migrate_v1_a_bulleted_repeat_of_a_plain_field_makes_the_finding_bulleted(tmp_path, capsys):
    """A list item ends at an unindented heading however the field first appeared,
    so a notes section after it is skipped, not read into the finding."""
    doc = (
        _OPEN_HEAD
        + _PLAIN_FINDING.replace("Impact: i", "- Evidence: e2\nImpact: i")
        + "\n## Review notes\n\n- a note\n"
    )
    _n, root = _migrate_agent_doc(tmp_path, doc, "security-findings.md")
    text = (root / "security" / "open" / "SEC-001.md").read_text(encoding="utf-8")
    assert "e2" in text
    assert "a note" not in text and "Review notes" not in text
    assert "review notes" in capsys.readouterr().err


def test_migrate_v1_skips_a_section_after_a_plain_findings_closing_field(tmp_path, capsys):
    """After `Fix:` an unknown `##` is a section, not more fix: the notes used to
    migrate as part of the Fix with nothing said."""
    doc = _OPEN_HEAD + _PLAIN_FINDING + "\n## Verification notes\n\n- a note\n"
    n, root = _migrate_agent_doc(tmp_path, doc, "security-findings.md")
    assert n == 1
    text = (root / "security" / "open" / "SEC-001.md").read_text(encoding="utf-8")
    assert "a note" not in text and "Verification notes" not in text
    assert "verification notes" in capsys.readouterr().err


def test_migrate_v1_refuses_an_unreadable_heading_inside_a_skipped_section(tmp_path):
    """The skipped-section notice used to say "holds no finding" over one it could
    not read."""
    doc = _OPEN_HEAD + "## Review notes\n\n#### SEC-009 no brackets\nCategory: security\n"
    with pytest.raises(findings.FindingError, match=r"'review notes'.*holds a finding"):
        _migrate_agent_doc(tmp_path, doc, "security-findings.md")


def test_migrate_v1_a_group_heading_ends_what_a_prose_heading_left_pending(tmp_path):
    """A prose `##` inside one finding said nothing about the next severity group:
    its finding used to be refused as if it sat under an unknown section."""
    first = _PLAIN_FINDING.replace("Evidence: e", "## a prose heading\nmore prose\nEvidence: e")
    doc = _OPEN_HEAD + first + "\n### Medium\n\n" + _PLAIN_FINDING.replace("SEC-001", "SEC-002")
    n, root = _migrate_agent_doc(tmp_path, doc, "security-findings.md")
    assert n == 2
    second = (root / "security" / "open" / "SEC-002.md").read_text(encoding="utf-8")
    assert "severity: medium" in second


def _v1_fixed(title: str) -> str:
    return f"""# Findings
Generated: 2026-04-24

## Fixed

### Pass 1 — 2026-07-06

#### [N-001] {title}
Fixed: 2026-07-06
Notes: done.
"""


def test_migrate_v1_refuses_a_resolved_legacy_id_already_recorded_differently(tmp_path):
    """migrations-84744122: a different finding sharing a resolved legacy id was
    skipped as an idempotent re-run, and the CLI reported success."""
    root = tmp_path / "findings"
    first = tmp_path / "security-findings.md"
    first.write_text(_v1_fixed("security title"), encoding="utf-8")
    second = tmp_path / "tests-findings.md"
    second.write_text(_v1_fixed("tests title"), encoding="utf-8")
    assert findings.migrate_v1(first, root) == 1
    before = findings.ledger_path(root).read_text(encoding="utf-8")
    with pytest.raises(findings.FindingError, match="already resolved with different content"):
        findings.migrate_v1(second, root)
    assert findings.ledger_path(root).read_text(encoding="utf-8") == before


def test_migrate_v1_refuses_a_resolved_legacy_id_recorded_under_another_auditor(tmp_path):
    # Same comparable content is still a different finding when the auditor differs.
    root = tmp_path / "findings"
    src = tmp_path / "security-findings.md"
    src.write_text(_v1_fixed("same title"), encoding="utf-8")
    assert findings.migrate_v1(src, root) == 1
    lp = findings.ledger_path(root)
    rec = json.loads(lp.read_text(encoding="utf-8"))
    rec["auditor"] = "tests"
    lp.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    with pytest.raises(findings.FindingError, match="already resolved with different content"):
        findings.migrate_v1(src, root)


def test_cli_migrate_exits_one_on_a_resolved_legacy_id_collision(tmp_path, capsys):
    root = tmp_path / "findings"
    a = tmp_path / "security-findings.md"
    a.write_text(_v1_fixed("security title"), encoding="utf-8")
    b = tmp_path / "tests-findings.md"
    b.write_text(_v1_fixed("tests title"), encoding="utf-8")
    assert findings.main(["migrate", "--root", str(root), str(a)]) == 0
    assert findings.main(["migrate", "--root", str(root), str(b)]) == 1
    assert "duplicate id N-001" in capsys.readouterr().err


class TestAnchorsRejectATrailingNewline:
    """audit-4a51ffd0: `$` matched before a final newline, so `re.match` accepted
    `security\\n` as an auditor key and `x-deadbeef\\n` as an id."""

    def test_auditor_with_a_trailing_newline_is_refused(self):
        with pytest.raises(findings.FindingError, match="invalid auditor"):
            findings._check_auditor("security\n")

    @pytest.mark.parametrize("fid", ["x-deadbeef\n", "N-001\n"])
    def test_id_with_a_trailing_newline_is_refused(self, fid):
        with pytest.raises(findings.FindingError, match="malformed finding id"):
            findings._check_id(fid)

    def test_date_with_a_trailing_newline_is_refused(self):
        with pytest.raises(findings.FindingError, match="invalid --date"):
            findings._check_date("2026-07-08\n")

    def test_new_finding_creates_no_newline_bearing_store_directory(self, tmp_path):
        with pytest.raises(findings.FindingError, match="invalid auditor"):
            _new(tmp_path, auditor="security\n")
        assert not (tmp_path / "security\n").exists()


class TestBlankTitleAndArea:
    """audit-d9cb8593: a blank title or area was written, and `validate` then
    failed the store."""

    @pytest.mark.parametrize("field", ["title", "area"])
    @pytest.mark.parametrize("value", ["", "   "])
    def test_new_finding_refuses_a_blank_field(self, tmp_path, field, value):
        with pytest.raises(findings.FindingError, match=f"{field} must not be blank"):
            _new(tmp_path, **{field: value})
        assert not list(tmp_path.rglob("*.md"))

    @pytest.mark.parametrize(
        "extra, message",
        [
            (["--area", "", "t"], "area must not be blank"),
            (["--area", "src/a.py", "   "], "title must not be blank"),
            (["--auditor", "Bad", "--area", "src/a.py", "t"], "invalid auditor"),
            (["--auditor", "security\n", "--area", "src/a.py", "t"], "invalid auditor"),
        ],
    )
    def test_cli_new_exits_two_on_a_bad_argument(self, tmp_path, capsys, extra, message):
        """audit-3652ec5c: a wrong invocation exits 2, not the runtime-error 1."""
        base = ["new", "--root", str(tmp_path), "--severity", "low", "--category", "docs"]
        if "--auditor" not in extra:
            base += ["--auditor", "security"]
        assert findings.main(base + extra) == 2
        assert message in capsys.readouterr().err
        assert not list(tmp_path.rglob("*.md"))


def test_cli_resolve_exits_two_on_a_malformed_date(tmp_path, capsys):
    """audit-3652ec5c: `--date 2026/01/01` exited 1, reading as a store failure."""
    path = _new(tmp_path)
    argv = ["resolve", "--root", str(tmp_path), path.stem, "--status", "fixed", "--notes", "n"]
    assert findings.main([*argv, "--date", "2026/01/01"]) == 2
    assert "invalid --date" in capsys.readouterr().err
    assert path.exists()
    assert findings.main([*argv, "--date", "2026-07-09"]) == 0
    assert findings.resolved_records(tmp_path)[path.stem]["resolved"] == "2026-07-09"


def test_resolve_finding_still_refuses_a_malformed_date_for_api_callers(tmp_path):
    path = _new(tmp_path)
    with pytest.raises(findings.FindingError, match="invalid --date"):
        findings.resolve_finding(tmp_path, path.stem, "fixed", "n", date="2026/01/01")


class TestImpossibleDates:
    """audit-e351bd48: dates were checked for shape only, so `2026-13-45` was
    accepted into the append-only ledger and `validate` reported it consistent."""

    @pytest.mark.parametrize("date", ["2026-13-45", "2026-02-30", "2026-00-10", "2026-04-31"])
    def test_resolve_refuses_an_impossible_date(self, tmp_path, date):
        path = _new(tmp_path)
        with pytest.raises(findings.FindingError, match="invalid --date"):
            findings.resolve_finding(tmp_path, path.stem, "fixed", "n", date=date)
        assert path.exists()
        assert findings.read_ledger(tmp_path) == []

    def test_cli_resolve_exits_two_on_an_impossible_date(self, tmp_path, capsys):
        path = _new(tmp_path)
        argv = ["resolve", "--root", str(tmp_path), path.stem, "--status", "fixed", "--notes", "n"]
        assert findings.main([*argv, "--date", "2026-13-45"]) == 2
        assert "invalid --date" in capsys.readouterr().err
        assert findings.read_ledger(tmp_path) == []

    def test_validate_flags_impossible_dates_in_files_and_ledger(self, tmp_path):
        path = _new(tmp_path)
        text = path.read_text(encoding="utf-8").replace("found: 2026-07-08", "found: 2026-02-30")
        path.write_text(text, encoding="utf-8")
        assert any("found date" in e for e in findings.validate_file(path))

        other = _new(tmp_path, title="Other finding")
        findings.resolve_finding(tmp_path, other.stem, "fixed", "done", date="2026-07-09")
        lp = findings.ledger_path(tmp_path)
        lp.write_text(
            lp.read_text(encoding="utf-8")
            .replace('"resolved": "2026-07-09"', '"resolved": "2026-13-45"')
            .replace('"found": "2026-07-08"', '"found": "2026-99-01"'),
            encoding="utf-8",
        )
        errors = findings.validate_store(tmp_path)
        assert any("resolved date '2026-13-45'" in e for e in errors)
        assert any("found date '2026-99-01'" in e for e in errors)

    def test_validate_flags_an_impossible_resolved_date_in_a_resolved_file(self, tmp_path):
        fm = {
            "id": "security-00000000",
            "auditor": "security",
            "severity": "low",
            "category": "security",
            "area": "a",
            "status": "fixed",
            "found": "2026-07-08",
            "resolved": "2026-13-45",
        }
        path = tmp_path / "f.md"
        path.write_text(findings.render_finding(fm, "T", "## Resolution\nx\n"), "utf-8")
        assert any("invalid resolved date" in e for e in findings.validate_file(path))

    def test_migrate_v1_skips_an_impossible_fixed_date(self, tmp_path):
        src = tmp_path / "nitpicker-findings.md"
        src.write_text(
            V1_DOC.replace("Fixed: 2026-07-06", "Fixed: 2026-13-45, then 2026-07-05"), "utf-8"
        )
        root = tmp_path / "findings"
        findings.migrate_v1(src, root)
        assert findings.resolved_records(root)["N-102"]["resolved"] == "2026-07-05"
        assert findings.validate_store(root) == []


class TestMultiLineTitleAndArea:
    """audit-8effe9aa: a multi-line title or area is a wrong invocation, and
    `new` exited 1 for it — the runtime-error code — while a blank one exits 2."""

    @pytest.mark.parametrize(
        "extra, message",
        [
            (["--area", "src/a.py", "a\nb"], "title must be single-line"),
            (["--area", "src/a.py\nx", "t"], "area must be single-line"),
            (["--area", "src/a.py", "a\rb"], "title must be single-line"),
            (["--area", "src/a.py" + chr(0x2028) + "x", "t"], "area must be single-line"),
        ],
        ids=["title-lf", "area-lf", "title-cr", "area-line-separator"],
    )
    def test_cli_new_exits_two_on_a_multi_line_field(self, tmp_path, capsys, extra, message):
        base = ["new", "--root", str(tmp_path), "--auditor", "security"]
        base += ["--severity", "low", "--category", "docs"]
        assert findings.main(base + extra) == 2
        assert message in capsys.readouterr().err
        assert not list(tmp_path.rglob("*.md"))

    @pytest.mark.parametrize("field", ["title", "area"])
    def test_new_finding_still_refuses_a_multi_line_field_for_api_callers(self, tmp_path, field):
        with pytest.raises(findings.FindingError, match="single-line"):
            _new(tmp_path, **{field: "a\nb"})
        assert not list(tmp_path.rglob("*.md"))


def test_cli_new_force_help_names_the_ledger_record_it_removes(capsys):
    """docs-318027e3: the help described the one ledger-removing route as an overwrite."""
    with pytest.raises(SystemExit):
        findings.main(["new", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "re-open a resolved one (removes its resolved.jsonl record)" in out


def test_redact_is_linear_on_a_long_run_without_an_at_sign():
    """security-6bfd9bed: `\\b` restarted the email scan at every boundary inside
    `a.a.a.…`; 16 KB took 1.4 s. 200 KB now has to finish well inside a second."""
    start = time.monotonic()
    assert findings.redact("a." * 100000) == "a." * 100000
    assert time.monotonic() - start < 1.0


def test_redact_is_linear_on_dotless_jwt_fragments():
    """An unbounded JWT header ran to the end of `eyJ…-eyJ…-` from every `eyJ`;
    256 KB took over 6 s. A real token is still masked."""
    body = "eyJaaaaaaaaaaaa-" * 16000
    start = time.monotonic()
    assert findings.redact(body) == body
    assert time.monotonic() - start < 1.0
    tok = ".".join(("eyJ" + "h" * 17, "eyJ" + "z" * 40, "d" * 43))
    assert tok not in findings.redact(f"x {tok} y")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("mail foo.bar@example.com.", "mail <email>."),
        ("checkout@v4.1.1", "checkout@v4.1.1"),
        ("a.b@example.org,c@example.net", "<email>,<email>"),
        ("ask bob@example.com...maybe", "ask <email>...maybe"),
        ("a@b..com", "a@b..com"),
        ("a@b.com.v2", "<email>.v2"),
        ("a@b.com-x", "<email>-x"),
        ("a@b@c.com", "a@<email>"),
        ("a@b.com@c@d.com", "<email>@<email>"),
    ],
)
def test_email_redaction_matches_the_same_addresses(text, expected):
    assert findings.redact(text) == expected


def test_email_redaction_holds_bounded_memory_on_a_long_domain():
    """A domain matched through a repeated group kept backtracking state per
    repetition: 117 MiB for this 1 MB one. It is redacted whole, at any length."""
    body = "x@" + "a" * 1_000_000 + ".com"
    tracemalloc.start()
    try:
        redacted = findings.redact(body)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert redacted == "<email>"
    assert peak < 16 * 1024 * 1024


class TestStoreLockDeadline:
    """reliability-244ecb0f: a blocking flock waited forever on a stuck holder."""

    def _hold(self, tmp_path):
        fcntl = pytest.importorskip("fcntl")
        tmp_path.mkdir(parents=True, exist_ok=True)
        holder = (tmp_path / ".lock").open("w")
        fcntl.flock(holder, fcntl.LOCK_EX)
        return holder

    def test_a_held_lock_raises_after_the_deadline_naming_the_lock(self, tmp_path, monkeypatch):
        monkeypatch.setattr(findings, "_LOCK_TIMEOUT", 0.2)
        holder = self._hold(tmp_path)
        try:
            start = time.monotonic()
            with (
                pytest.raises(findings.FindingError, match=r"locked by another process.*fuser"),
                findings.store_lock(tmp_path),
            ):
                pass  # pragma: no cover — the lock is never granted
            assert time.monotonic() - start < 5
        finally:
            holder.close()

    def test_a_lock_released_before_the_deadline_is_acquired(self, tmp_path, monkeypatch):
        monkeypatch.setattr(findings, "_LOCK_TIMEOUT", 10.0)
        holder = self._hold(tmp_path)
        release = threading.Timer(0.2, holder.close)
        release.start()
        entered = []
        try:
            with findings.store_lock(tmp_path):
                entered.append(True)
        finally:
            release.join()
        assert entered == [True]

    def test_cli_new_reports_a_held_lock_and_exits_one(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(findings, "_LOCK_TIMEOUT", 0.1)
        holder = self._hold(tmp_path)
        try:
            argv = ["new", "--root", str(tmp_path), "--auditor", "security"]
            argv += ["--severity", "low", "--category", "docs", "--area", "a", "t"]
            assert findings.main(argv) == 1
        finally:
            holder.close()
        assert "locked by another process" in capsys.readouterr().err


class TestDryRunPrintsOutsideTheLock:
    """reliability-244ecb0f: a dry run printed while holding the store lock, so a
    reader that stopped draining the pipe held every writer out."""

    def _probe(self, root, monkeypatch):
        fcntl = pytest.importorskip("fcntl")
        free: list[bool] = []

        def fake_print(*args, **kwargs):
            with (root / ".lock").open("rb") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    free.append(False)
                else:
                    fcntl.flock(other, fcntl.LOCK_UN)
                    free.append(True)

        monkeypatch.setattr(findings, "print", fake_print, raising=False)
        return free

    def test_migrate_resolved_plan(self, tmp_path, monkeypatch):
        _legacy_resolved(tmp_path, "audit", "N-001")
        free = self._probe(tmp_path, monkeypatch)
        assert findings.migrate_resolved(tmp_path, dry_run=True) == (1, 1)
        assert free == [True, True]

    def test_migrate_v1_plan(self, tmp_path, monkeypatch):
        src = tmp_path / "nitpicker-findings.md"
        src.write_text(V1_DOC, encoding="utf-8")
        root = tmp_path / "findings"
        free = self._probe(root, monkeypatch)
        assert findings.migrate_v1(src, root, dry_run=True) == 3
        assert free == [True, True, True]
