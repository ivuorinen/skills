"""Tests for skills/nitpicker/scripts/ledger.py.

Each check the ledger makes is a refusal, so each test pairs the refused entry
with the nearest one that is accepted: a check that refuses everything would
otherwise pass every refusal test.
"""

import io
import json
import os
import runpy
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
from _loader import load_path

_TOOL = Path(__file__).resolve().parent.parent / "skills" / "nitpicker" / "scripts" / "ledger.py"
ledger = load_path("ledger", _TOOL)

SOURCE = "def handler(q):\n    if not allowed(q):\n        return None\n    run(q)\n"


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    """A repository with one source file, and its runs directory."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text(SOURCE, encoding="utf-8")
    return tmp_path, tmp_path / "docs" / "audit" / "runs"


def _candidate(runs: Path, run: str = "r1", **over) -> dict:
    entry = {
        "kind": "candidate",
        "lens": "security",
        "location": "src/app.py:4",
        "class": "sql-injection",
        "est_severity": "high",
        "tier": "V3",
    } | over
    return ledger.append(runs, run, entry)


def _verdict(runs: Path, cid: str, run: str = "r1", **over) -> dict:
    """A verdict at the tier its candidate has now, unless `over` names another."""
    now = {} if "tier" in over else {"tier": ledger._tiers(ledger.read(runs, run))[cid]}
    return ledger.append(runs, run, {"kind": "verdict", "cid": cid} | now | over)


def _found(runs: Path, **filters) -> list[dict]:
    return ledger.query(runs, "r1", **filters)["entries"]


def _planted(runs: Path, *lines: dict | str) -> Path:
    """A ledger nobody appended to: the lines as they are given."""
    runs.mkdir(parents=True, exist_ok=True)
    text = [line if isinstance(line, str) else json.dumps(line) for line in lines]
    (runs / "r1.jsonl").write_text("\n".join(text) + "\n", encoding="utf-8")
    return runs / "r1.jsonl"


# ── run ids, paths and storage ───────────────────────────────────────────────
@pytest.mark.parametrize("run_id", ["../x", "a/b", "A", "-a", "", "a" * 65, "a.b", "a b"])
def test_a_run_id_that_could_leave_the_directory_is_refused(tmp_path, run_id):
    _, runs = _repo(tmp_path)
    with pytest.raises(ledger.LedgerError, match="run id must match"):
        _candidate(runs, run_id)
    assert not runs.exists()


def test_the_longest_run_id_the_pattern_allows_is_accepted(tmp_path):
    _, runs = _repo(tmp_path)
    _candidate(runs, "a" * 64)
    assert (runs / f"{'a' * 64}.jsonl").is_file()


def test_a_symlinked_ledger_file_is_refused_and_its_target_untouched(tmp_path):
    _, runs = _repo(tmp_path)
    runs.mkdir(parents=True)
    outside = tmp_path.parent / f"{tmp_path.name}-outside.jsonl"
    outside.write_text("", encoding="utf-8")
    (runs / "r1.jsonl").symlink_to(outside)
    with pytest.raises(ledger.findings.FindingError, match="symlink"):
        _candidate(runs)
    with pytest.raises(ledger.findings.FindingError, match="symlink"):
        ledger.read(runs, "r1")
    assert outside.read_text(encoding="utf-8") == ""


def test_a_run_that_is_not_there_names_nothing_behind_a_link(tmp_path):
    """The error for a missing run lists the runs there are, and it listed the names in the
    directory that a committed link pointed at."""
    _, runs = _repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private-name.jsonl").write_text("", encoding="utf-8")
    runs.parent.mkdir(parents=True)
    runs.symlink_to(outside)
    for use in (ledger.read, ledger.summary, ledger.query):
        with pytest.raises(ledger.findings.FindingError, match="symlink") as raised:
            use(runs, "absent")
        assert "private-name" not in str(raised.value)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX-only special file")
def test_a_pipe_in_place_of_a_ledger_is_refused_and_not_waited_on(tmp_path):
    """To open one for reading waits for a writer, for good where none comes."""
    _, runs = _repo(tmp_path)
    runs.mkdir(parents=True)
    os.mkfifo(runs / "r1.jsonl")
    for use in (_candidate, lambda r: ledger.read(r, "r1"), lambda r: ledger.summary(r, "r1")):
        with pytest.raises(ledger.LedgerError, match=r"r1\.jsonl is not a regular file"):
            use(runs)


def test_a_ledger_is_read_up_to_its_limit_only(tmp_path):
    _, runs = _repo(tmp_path)
    _candidate(runs)
    path = runs / "r1.jsonl"
    line = path.read_bytes()
    path.write_bytes(line.rstrip(b"\n").ljust(ledger._MAX_BYTES - 1) + b"\n")
    assert len(ledger.read(runs, "r1")) == 1
    os.truncate(path, 1 << 40)
    with pytest.raises(ledger.LedgerError, match=r"is larger than \d+ bytes; start another run"):
        ledger.read(runs, "r1")


def test_an_entry_that_would_end_the_reading_of_its_ledger_is_refused(tmp_path, monkeypatch):
    """It was stored, and from then on nobody could read what the run held before it."""
    _, runs = _repo(tmp_path)
    path = runs / "r1.jsonl"
    cid = _candidate(runs)["cid"]
    first = path.stat().st_size
    _verdict(runs, cid, status="unverified")
    held = path.read_bytes()
    monkeypatch.setattr(ledger, "_MAX_BYTES", len(held) + first)
    _candidate(runs)  # exactly the room that is left
    full = path.read_bytes()
    assert len(full) == ledger._MAX_BYTES
    for more in (lambda: _candidate(runs), lambda: _verdict(runs, cid, status="unverified")):
        with pytest.raises(ledger.LedgerError, match=r"r1\.jsonl has no room .*start another run"):
            more()
    assert path.read_bytes() == full
    assert ledger.summary(runs, "r1")["entries"] == 3
    with pytest.raises(ledger.LedgerError, match="has no room"):
        ledger.append(
            runs, "r2", {"kind": "intent", "location": "src/app.py:1", "scope": "x" * len(full)}
        )
    assert ledger.runs(runs) == ["r1"]


@pytest.mark.parametrize(
    ("held", "said"),
    [
        (b"[" * 1_000 + b"]" * 1_000, "line 1 is not JSON"),
        (b"1" * 4301, "line 1 is not JSON"),
        (b"\xff\n", "is not UTF-8 text"),
        (b"\xff", "is not UTF-8 text"),
        (b"not a ledger", "line 1 is not JSON"),
        (b'{"kind": "int\n', "line 1 is not JSON"),
    ],
    ids=[
        "nested-too-deep",
        "a-number-too-long",
        "undecodable",
        "undecodable-and-not-ended",
        "another-text-not-ended",
        "half-an-entry-that-is-ended",
    ],
)
@pytest.mark.usefixtures("json_on_a_small_stack")
def test_a_ledger_that_cannot_be_parsed_is_an_error_and_is_left_alone(tmp_path, held, said):
    _, runs = _repo(tmp_path)
    runs.mkdir(parents=True)
    (runs / "r1.jsonl").write_bytes(held)
    for use in (_candidate, lambda r: ledger.read(r, "r1")):
        with pytest.raises(ledger.LedgerError, match=said):
            use(runs)
    assert (runs / "r1.jsonl").read_bytes() == held


def test_a_symlinked_runs_directory_is_refused(tmp_path):
    _, runs = _repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    runs.parent.mkdir(parents=True)
    runs.symlink_to(elsewhere)
    with pytest.raises(ledger.findings.FindingError, match="symlink"):
        _candidate(runs)
    assert list(elsewhere.iterdir()) == []


def test_the_directory_is_marked_generated_and_its_lock_ignored(tmp_path):
    _, runs = _repo(tmp_path)
    _candidate(runs)
    assert "** linguist-generated=true" in (runs / ".gitattributes").read_text(encoding="utf-8")
    assert ".lock" in (runs / ".gitignore").read_text(encoding="utf-8").splitlines()


def test_a_gitignore_that_is_not_utf8_does_not_fail_an_append_that_is_stored(tmp_path):
    """An error says that nothing was stored, and its sender would send the entry again."""
    _, runs = _repo(tmp_path)
    runs.mkdir(parents=True)
    (runs / ".gitignore").write_bytes(b"caf\xe9\n")
    stored = _candidate(runs)
    assert [e["cid"] for e in _found(runs)] == [stored["cid"]]
    assert (runs / ".gitignore").read_bytes() == b"caf\xe9\n"


def test_two_processes_appending_at_once_leave_every_line_whole(tmp_path):
    _, runs = _repo(tmp_path)
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(_TOOL.parent)!r})\n"
        "import ledger\n"
        "for n in range(25):\n"
        "    ledger.append(sys.argv[1] and __import__('pathlib').Path(sys.argv[1]), 'r1', {\n"
        "        'kind': 'intent', 'location': 'src/app.py:1',\n"
        "        'scope': sys.argv[2] + str(n) + 'x' * 5000})\n"
    )
    procs = [
        subprocess.Popen([sys.executable, "-I", "-c", script, str(runs), name])
        for name in ("first", "second")
    ]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    lines = (runs / "r1.jsonl").read_text(encoding="utf-8").split("\n")
    assert lines[-1] == ""
    entries = [json.loads(line) for line in lines[:-1]]
    assert len(entries) == 50
    assert {e["scope"][:-5000] for e in entries} == {
        f"{who}{n}" for who in ("first", "second") for n in range(25)
    }


def test_a_line_that_is_not_json_stops_the_read_naming_the_line(tmp_path):
    _, runs = _repo(tmp_path)
    _candidate(runs)
    with (runs / "r1.jsonl").open("a", encoding="utf-8") as f:
        f.write("\n{oops\n")
    with pytest.raises(ledger.LedgerError, match="line 3 is not JSON"):
        ledger.read(runs, "r1")


_NOT_ASCII = {
    "kind": "intent",
    "location": "src/app.py:1",
    "scope": "p\u00e4\u00e4sy \u2028 \U0001f512",
}


@pytest.mark.parametrize("left", [1, 2, 0.3, 0.5, 0.7, -3, -2])
def test_what_an_interrupted_append_left_is_no_entry_and_the_next_append_removes_it(tmp_path, left):
    """An append answers once its line and the newline after it are on disk. A line that
    stops short was never answered for, and it ended every use of the run."""
    _, runs = _repo(tmp_path)
    _candidate(runs)
    path = runs / "r1.jsonl"
    one = path.read_bytes()
    ledger.append(runs, "r1", _NOT_ASCII)
    both = path.read_bytes()
    line = both[len(one) :]
    size = left if isinstance(left, int) else int(len(line) * left)
    path.write_bytes(both + line[:size])
    assert [e["kind"] for e in ledger.read(runs, "r1")] == ["candidate", "intent"]
    assert ledger.summary(runs, "r1")["entries"] == 2
    assert path.read_bytes() == both + line[:size], "a read changes nothing"
    ledger.append(runs, "r1", _NOT_ASCII)
    assert path.read_bytes() == both + line


def test_a_cut_inside_a_character_is_a_cut_like_any_other(tmp_path):
    _, runs = _repo(tmp_path)
    ledger.append(runs, "r1", _NOT_ASCII)
    path = runs / "r1.jsonl"
    line = path.read_bytes()
    inside = line.index("\u00e4".encode()) + 1
    path.write_bytes(line[:inside])
    assert ledger.read(runs, "r1") == []
    ledger.append(runs, "r1", _NOT_ASCII)
    assert path.read_bytes() == line


def test_a_whole_entry_that_only_lacks_its_newline_is_kept(tmp_path):
    """An editor that strips the last newline has taken no entry away."""
    _, runs = _repo(tmp_path)
    _candidate(runs)
    path = runs / "r1.jsonl"
    line = path.read_bytes()
    path.write_bytes(line.rstrip(b"\n"))
    assert len(ledger.read(runs, "r1")) == 1
    assert path.read_bytes() == line.rstrip(b"\n")
    _candidate(runs)
    assert path.read_bytes() == line * 2


def test_the_room_in_a_ledger_is_counted_from_where_its_last_entry_ends(tmp_path, monkeypatch):
    _, runs = _repo(tmp_path)
    _candidate(runs)
    path = runs / "r1.jsonl"
    line = path.read_bytes()
    monkeypatch.setattr(ledger, "_MAX_BYTES", 2 * len(line) - 1)
    for held in (line, line.rstrip(b"\n"), line + line[:20]):
        path.write_bytes(held)
        with pytest.raises(ledger.LedgerError, match="has no room"):
            _candidate(runs)
        assert path.read_bytes() == held
    monkeypatch.setattr(ledger, "_MAX_BYTES", 2 * len(line))
    for held in (line, line.rstrip(b"\n"), line + line[:20]):
        path.write_bytes(held)
        _candidate(runs)
        assert path.read_bytes() == line * 2


_STORED = {
    "kind": "candidate",
    "cid": "c1",
    "lens": "security",
    "location": "src/app.py:4@abcdef0123456789",
    "class": "sql-injection",
    "est_severity": "high",
    "tier": "V3",
}
_JUDGED = {
    "kind": "verdict",
    "cid": "c1",
    "status": "unverified",
    "tier": "V3",
    "steps": {},
    "evidence": [],
}


@pytest.mark.parametrize(
    ("line", "said"),
    [
        ([], "must be a JSON object"),
        ({"kind": "rumour"}, "kind must be one of"),
        ({"kind": "verdict", "evidence": 1}, "missing cid, status, tier"),
        (_JUDGED | {"evidence": 1}, "evidence must be a list"),
        (_JUDGED | {"evidence": ["nowhere"]}, "is not path:START-END"),
        (_JUDGED | {"steps": {"9": "pass"}}, "steps keys are"),
        (_JUDGED | {"cid": "orphan"}, "no candidate orphan in this run"),
        (_JUDGED | {"tier": "V1"}, "is at V3, and this verdict judges it at V1"),
        ({k: v for k, v in _JUDGED.items() if k != "tier"}, "missing tier"),
        (_JUDGED | {"status": "verified"}, "'verified' needs an evidence anchor"),
        (_JUDGED | {"status": "refuted"}, "V3 refutation needs its contradicting anchor"),
        (_STORED | {"tier": "V9"}, "tier must be one of"),
        (_STORED | {"tier": "V1"}, "a tier only rises"),
        (_STORED | {"cid": ""}, "cid must be a non-empty string"),
        ({k: v for k, v in _STORED.items() if k != "cid"}, "cid must be a non-empty string"),
    ],
    ids=[
        "a-list",
        "no-such-kind",
        "half-a-verdict",
        "evidence-that-is-no-list",
        "evidence-that-is-no-anchor",
        "no-such-step",
        "verdict-on-no-candidate",
        "verdict-at-another-tier",
        "verdict-at-no-tier",
        "verified-on-nothing",
        "refuted-on-nothing",
        "no-such-tier",
        "a-tier-that-falls",
        "an-empty-cid",
        "no-cid",
    ],
)
def test_a_stored_line_append_would_refuse_stops_every_read(tmp_path, line, said):
    """A verdict on no candidate was counted as verified, and evidence of the wrong type
    ended `query` in a TypeError."""
    _, runs = _repo(tmp_path)
    path = _planted(runs, _STORED, line)
    held = path.read_bytes()
    for use in (_candidate, lambda r: ledger.query(r, "r1"), lambda r: ledger.summary(r, "r1")):
        with pytest.raises(ledger.LedgerError, match="line 2 is not a ledger entry") as raised:
            use(runs)
        assert said in str(raised.value)
    assert path.read_bytes() == held


def test_a_run_that_append_wrote_reads_back_as_it_was_stored(tmp_path):
    """Control for the refusals above, over each kind and every optional key."""
    _, runs = _repo(tmp_path)
    stored = [
        ledger.append(runs, "r1", {"kind": "intent", "location": "src/gone.py:1", "scope": "auth"}),
        _candidate(runs, tier="V1"),
        _candidate(runs),
    ]
    stored.append(
        _verdict(
            runs,
            stored[1]["cid"],
            status="refuted",
            steps={"4": "infeasible: no test host"},
            evidence=["src/app.py:2-3", "src/gone.py:1"],
            finding_id="security-1",
            reason="the guard holds",
        )
    )
    assert ledger.read(runs, "r1") == stored


@pytest.mark.parametrize(
    "over", [{"scope": "a \ud800"}, {"scope": "\udfff"}, {"location": "\ud800:1"}]
)
def test_a_stored_character_utf8_cannot_write_is_refused_naming_the_line(tmp_path, capsys, over):
    """JSON can name half of a pair. It was read, and to print it ended in a traceback."""
    _, runs = _repo(tmp_path)
    path = _planted(
        runs, _STORED, {"kind": "intent", "location": "src/app.py:1", "scope": "x"} | over
    )
    held = path.read_bytes()
    for command in ("query", "summary"):
        code, out, err = _cli(capsys, command, "r1", "--root", str(runs))
        assert (code, out) == (1, "") and "line 2 " in err and "surrogates not allowed" in err
    with pytest.raises(ledger.LedgerError, match="line 2 "):
        _candidate(runs)
    assert path.read_bytes() == held


def test_text_an_older_copy_stored_unmasked_is_masked_when_it_is_read(tmp_path):
    _, runs = _repo(tmp_path)
    secret = "AKIA" + "IOSFODNN7EXAMPLE"
    _planted(runs, {"kind": "intent", "location": "src/app.py:1", "scope": f"saw {secret}"})
    assert secret not in json.dumps(ledger.query(runs, "r1"))


def test_an_anchor_stored_unmasked_is_masked_and_licenses_no_reuse(tmp_path):
    """A new one is masked before its file is looked for, so neither finds that file."""
    repo, runs = _repo(tmp_path)
    secret = "AKIA" + "IOSFODNN7EXAMPLE"
    (repo / "src" / f"{secret}.py").write_text(SOURCE, encoding="utf-8")
    sha = ledger.findings.location_fingerprint(repo, f"src/{secret}.py:4")
    anchor = f"src/{secret}.py:4@{sha}"
    _planted(runs, _STORED | {"location": anchor}, _JUDGED | {"evidence": [anchor]})

    held, verdict = ledger.query(runs, "r1")["entries"]
    masked = f"src/AKIA***MPLE.py:4@{sha}"
    assert (held["location"], verdict["evidence"]) == (masked, [masked])
    assert (held["anchor_state"], verdict["anchor_state"]) == ("missing", "missing")


@pytest.mark.parametrize(
    "over",
    [{"tier": "KEY"}, {"KEY": 1}, {"evidence": ["KEY.py"]}, {"steps": {"1": "KEY"}}],
    ids=["choice", "field", "anchor", "step"],
)
def test_a_line_that_is_no_entry_is_named_without_the_credential_in_it(tmp_path, over):
    _, runs = _repo(tmp_path)
    secret = "AKIA" + "IOSFODNN7EXAMPLE"
    _planted(runs, _STORED, json.dumps(_JUDGED | over).replace("KEY", secret))
    with pytest.raises(ledger.LedgerError, match="line 2 is not a ledger entry") as raised:
        ledger.query(runs, "r1")
    assert secret not in str(raised.value) and "AKIA***MPLE" in str(raised.value)


def _id(path: Path) -> tuple[int, int]:
    """What `os.fstat` says of a descriptor of `path`, too."""
    st = path.stat()
    return st.st_dev, st.st_ino


@pytest.mark.parametrize("refused", [False, True], ids=["all", "one refused"])
def test_every_append_commits_the_directories_down_to_its_ledger(tmp_path, monkeypatch, refused):
    """The first one creates them, and a name is on disk only once its directory is. As with
    the ledger's own name, a later append cannot see that an earlier one never got to it.

    Not every filesystem can commit a directory. The line is on disk by then, so the append
    stands, and the other directories are still committed.
    """
    repo, runs = _repo(tmp_path)
    synced: set[tuple[int, int]] = set()
    real_fsync = os.fsync

    def spy(fd):
        st = os.fstat(fd)
        if refused and runs.is_dir() and (st.st_dev, st.st_ino) == _id(runs):
            raise OSError("directory fsync unsupported")
        synced.add((st.st_dev, st.st_ino))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    for held in (1, 2):
        synced.clear()
        _candidate(runs)
        folders = [runs, runs.parent, runs.parent.parent, repo, repo.parent]
        assert [_id(f) in synced for f in folders] == [not refused, True, True, True, False]
        assert len(_found(runs)) == held


def test_reading_a_run_with_no_ledger_names_the_runs_that_exist(tmp_path):
    _, runs = _repo(tmp_path)
    assert ledger.runs(runs) == []
    with pytest.raises(ledger.LedgerError, match="runs here: none"):
        ledger.summary(runs, "r1")
    _candidate(runs, "audit-one")
    (runs / "Not-A-Run.jsonl").write_text("", encoding="utf-8")
    assert ledger.runs(runs) == ["audit-one"]
    with pytest.raises(ledger.LedgerError, match="runs here: audit-one"):
        ledger.summary(runs, "r1")


def test_anchors_resolve_against_the_repository_holding_the_runs_dir(tmp_path):
    """No `repo` argument: the CLI's path, where only the runs directory is known."""
    _, runs = _repo(tmp_path)
    stored = _candidate(runs)
    assert stored["location"].startswith("src/app.py:4@")


def test_anchors_are_read_in_the_project_that_holds_the_runs(tmp_path, monkeypatch, capsys):
    """A project inside a larger repository, with a file of the same name in both. One
    coordinate has one `cid`, so it has to name one file from whichever side it comes."""
    repo, _ = _repo(tmp_path)
    project = repo / "packages" / "api"
    (project / "src").mkdir(parents=True)
    (project / "src" / "app.py").write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
    sha = ledger.findings.location_fingerprint(project, "src/app.py:4")
    assert sha != ledger.findings.location_fingerprint(repo, "src/app.py:4")

    stored = _candidate(project / "docs" / "audit" / "runs")
    assert stored["location"] == f"src/app.py:4@{sha}"
    monkeypatch.chdir(project)
    entry = json.dumps(
        {k: v for k, v in stored.items() if k != "cid"} | {"location": "src/app.py:4"}
    )
    code, out, _ = _cli(capsys, "append", "r1", "--entry", entry)
    assert (code, json.loads(out)) == (0, {"run_id": "r1"} | stored)
    (again,) = _found(ledger.DEFAULT_ROOT, overlapping="src/app.py:4")[1:]
    assert again["anchor_state"] == "unchanged"

    outside = _candidate(ledger.DEFAULT_ROOT, location="../../src/app.py:4")
    assert outside["location"] == "../../src/app.py:4"


# ── building an entry ────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (["not", "an", "object"], "must be a JSON object"),
        ({"kind": "rumour"}, "kind must be one of intent, candidate, verdict"),
        ({"kind": "intent", "location": "src/app.py:1"}, "^an intent entry needs .*missing scope"),
        (
            {"kind": "intent", "location": "src/app.py:1", "scope": "x", "tier": "V1"},
            "unknown tier",
        ),
        (
            {"kind": "intent", "location": "src/app.py:1", "scope": "  "},
            "scope must be a non-empty",
        ),
        ({"kind": "intent", "location": "the CI pipeline", "scope": "x"}, "path:LINE"),
        ({"kind": "verdict", "cid": "c", "status": "maybe", "tier": "V1"}, "status must be one of"),
        ({"kind": "verdict", "cid": "c", "status": "verified"}, "missing tier"),
        (
            {"kind": "verdict", "cid": "c", "status": "verified", "tier": "V4"},
            "tier must be one of",
        ),
        (
            {
                "kind": "verdict",
                "cid": "c",
                "status": "verified",
                "tier": "V1",
                "evidence": "a.py:1",
            },
            "evidence must",
        ),
        (
            {"kind": "verdict", "cid": "c", "status": "verified", "tier": "V1", "evidence": [1]},
            "evidence must",
        ),
        (
            {"kind": "verdict", "cid": "c", "status": "verified", "tier": "V1", "steps": ["pass"]},
            "steps must",
        ),
        (
            {
                "kind": "verdict",
                "cid": "c",
                "status": "verified",
                "tier": "V1",
                "steps": {"7": "pass"},
            },
            "steps keys",
        ),
        (
            {"kind": "verdict", "cid": "c", "status": "verified", "tier": "V1", "steps": {"1": 1}},
            "step 1 must",
        ),
        (
            {
                "kind": "verdict",
                "cid": "c",
                "status": "verified",
                "tier": "V1",
                "steps": {"4": "infeasible: "},
            },
            "step 4",
        ),
        (
            {
                "kind": "verdict",
                "cid": "c",
                "status": "verified",
                "tier": "V1",
                "steps": {"2": "ok"},
            },
            "step 2 must",
        ),
    ],
    ids=[
        "not-an-object",
        "unknown-kind",
        "missing-key",
        "unknown-key",
        "blank-text",
        "not-a-coordinate",
        "unknown-status",
        "verdict-with-no-tier",
        "verdict-with-an-unknown-tier",
        "evidence-a-string",
        "evidence-not-strings",
        "steps-not-an-object",
        "step-out-of-range",
        "step-not-a-string",
        "infeasible-without-reason",
        "step-out-of-vocab",
    ],
)
def test_a_malformed_entry_is_refused_naming_what_is_wrong(tmp_path, entry, message):
    _, runs = _repo(tmp_path)
    with pytest.raises(ledger.findings.FindingError, match=message):
        ledger.append(runs, "r1", entry)
    assert not (runs / "r1.jsonl").exists()


def test_a_candidate_cid_is_derived_by_the_tool_and_never_taken_from_the_caller(tmp_path):
    _, runs = _repo(tmp_path)
    with pytest.raises(ledger.LedgerError, match="cid is derived by the tool"):
        _candidate(runs, cid="mine")
    first = _candidate(runs)
    assert first["cid"] == ledger.candidate_id(
        "security", "src/app.py:4-4", "sql-injection", tmp_path
    )
    assert _candidate(runs, location="src/app.py:4-4")["cid"] == first["cid"]
    assert _candidate(runs, **{"class": "ssrf"})["cid"] != first["cid"]
    assert _candidate(runs, lens="errors")["cid"] != first["cid"]


@pytest.mark.parametrize("path", ["./src/app.py", "src/../src/app.py", "{repo}/src/app.py"])
def test_every_spelling_of_one_file_is_one_candidate(tmp_path, path):
    repo, runs = _repo(tmp_path)
    cid = _candidate(runs)["cid"]
    location = path.format(repo=repo) + ":4"
    assert _candidate(runs, location=location)["cid"] == cid
    assert len(_found(runs, overlapping=location)) == 2
    assert len(_found(runs, overlapping="src/app.py:4")) == 2


def test_candidate_id_refuses_a_location_with_no_line(tmp_path):
    with pytest.raises(ledger.LedgerError, match="path:LINE"):
        ledger.candidate_id("security", "src/app.py", "sql-injection", tmp_path)


def test_every_text_field_is_redacted(tmp_path):
    _, runs = _repo(tmp_path)
    secret = "AKIAIOSFODNN7EXAMPLE"
    ledger.append(
        runs, "r1", {"kind": "intent", "location": "src/app.py:1", "scope": f"key {secret}"}
    )
    cid = _candidate(runs, lens=f"security {secret}")["cid"]
    _verdict(
        runs,
        cid,
        status="unverified",
        steps={"4": f"infeasible: needs {secret}"},
        reason=f"saw {secret}",
        finding_id=f"security-{secret}",
    )
    text = (runs / "r1.jsonl").read_text(encoding="utf-8")
    assert secret not in text
    assert text.count("AKIA***MPLE") == 5


# ── the checks ───────────────────────────────────────────────────────────────
def test_a_tier_only_rises(tmp_path):
    _, runs = _repo(tmp_path)
    cid = _candidate(runs, tier="V2")["cid"]
    with pytest.raises(ledger.LedgerError, match="already V2, and a tier only rises"):
        _candidate(runs, tier="V1")
    _candidate(runs, tier="V2")
    _candidate(runs, tier="V3")
    with pytest.raises(ledger.LedgerError, match="already V3"):
        _candidate(runs, tier="V2")
    assert ledger.summary(runs, "r1")["by_tier"] == {"V1": 0, "V2": 0, "V3": 1}
    assert cid == _candidate(runs, tier="V3")["cid"]


def test_a_verdict_needs_its_candidate_in_the_same_run(tmp_path):
    _, runs = _repo(tmp_path)
    cid = _candidate(runs, "r1")["cid"]
    with pytest.raises(ledger.LedgerError, match="no candidate"):
        _verdict(runs, cid, run="r2", status="unverified", tier="V3")
    _verdict(runs, cid, status="unverified")


def test_verified_needs_an_evidence_anchor_the_tool_could_fingerprint(tmp_path):
    _, runs = _repo(tmp_path)
    cid = _candidate(runs, tier="V2")["cid"]
    with pytest.raises(ledger.LedgerError, match="'verified' needs an evidence anchor"):
        _verdict(runs, cid, status="verified")
    with pytest.raises(ledger.LedgerError, match="'verified' needs an evidence anchor"):
        _verdict(runs, cid, status="verified", evidence=["src/gone.py:1", "src/app.py:99"])
    stored = _verdict(runs, cid, status="verified", evidence=["src/gone.py:1", "src/app.py:4"])
    assert stored["evidence"][0] == "src/gone.py:1"
    assert stored["evidence"][1].startswith("src/app.py:4@")


@pytest.mark.parametrize("step4", [None, "fail", "n/a"])
def test_a_v3_refutation_without_step_4_attempted_is_refused(tmp_path, step4):
    _, runs = _repo(tmp_path)
    cid = _candidate(runs)["cid"]
    steps = {} if step4 is None else {"4": step4}
    with pytest.raises(ledger.LedgerError, match="step 4 recorded as 'pass' or 'infeasible"):
        _verdict(runs, cid, status="refuted", steps=steps, evidence=["src/app.py:2"])


@pytest.mark.parametrize("step4", ["pass", "infeasible: needs a production token"])
def test_a_v3_refutation_with_its_anchor_and_step_4_is_accepted(tmp_path, step4):
    _, runs = _repo(tmp_path)
    cid = _candidate(runs)["cid"]
    _verdict(runs, cid, status="refuted", steps={"4": step4}, evidence=["src/app.py:2"])
    assert ledger.summary(runs, "r1")["v3_refutations"] == [cid]


def test_a_v3_refutation_needs_a_fingerprinted_contradicting_anchor(tmp_path):
    _, runs = _repo(tmp_path)
    cid = _candidate(runs)["cid"]
    with pytest.raises(ledger.LedgerError, match="contradicting anchor"):
        _verdict(runs, cid, status="refuted", steps={"4": "pass"}, evidence=["src/gone.py:2"])


def test_below_v3_a_refutation_needs_neither_step_4_nor_an_anchor(tmp_path):
    """Control for the two refusals above: they are V3's, not every refutation's."""
    _, runs = _repo(tmp_path)
    cid = _candidate(runs, tier="V2")["cid"]
    _verdict(runs, cid, status="refuted", reason="the guard on line 2 holds")
    assert ledger.summary(runs, "r1")["v3_refutations"] == []


def test_the_tier_a_refutation_is_judged_at_is_the_candidates_highest(tmp_path):
    _, runs = _repo(tmp_path)
    cid = _candidate(runs, tier="V1")["cid"]
    _candidate(runs, tier="V3")
    with pytest.raises(ledger.LedgerError, match="step 4"):
        _verdict(runs, cid, status="refuted", evidence=["src/app.py:2"])


@pytest.mark.parametrize(("now", "judged"), [("V3", "V1"), ("V2", "V1"), ("V1", "V2")])
@pytest.mark.parametrize("status", ["refuted", "unverified", "verified"])
def test_a_verdict_is_refused_where_its_candidate_is_at_another_tier(tmp_path, now, judged, status):
    """One lens judged a candidate at V1 while another raised it, and the late V1 verdict
    closed it at the new tier, which nobody had judged it at."""
    _, runs = _repo(tmp_path)
    cid = _candidate(runs, tier="V1")["cid"]
    _candidate(runs, tier=now)
    given = {"status": status, "steps": {"4": "pass"}, "evidence": ["src/app.py:2"]}
    held = (runs / "r1.jsonl").read_bytes()
    with pytest.raises(ledger.LedgerError, match=f"is at {now}, and this verdict judges it at"):
        _verdict(runs, cid, tier=judged, **given)
    assert (runs / "r1.jsonl").read_bytes() == held
    assert [h["cid"] for h in ledger.summary(runs, "r1")["open_hypotheses"]] == [cid]
    assert _verdict(runs, cid, tier=now, **given)["tier"] == now
    assert ledger.summary(runs, "r1")["open_hypotheses"] == []


@pytest.mark.parametrize("status", ["refuted", "unverified", "verified"])
def test_a_verdict_counts_for_the_tier_it_was_given_at(tmp_path, status):
    """A V2 refutation needs neither anchor nor step 4. Once its candidate rose to V3 the
    summary named it a V3 refutation, and no longer an open hypothesis."""
    _, runs = _repo(tmp_path)
    cid = _candidate(runs, tier="V2")["cid"]
    evidence = ["src/app.py:4"] if status == "verified" else []
    _verdict(runs, cid, status=status, evidence=evidence)
    _candidate(runs, tier="V2")
    judged = ledger.summary(runs, "r1")
    assert judged["by_status"][status] == 1 and judged["open_hypotheses"] == []
    _candidate(runs, tier="V3")
    risen = ledger.summary(runs, "r1")
    assert sum(risen["by_status"].values()) == 0
    assert risen["v3_refutations"] == []
    assert [(h["cid"], h["tier"]) for h in risen["open_hypotheses"]] == [(cid, "V3")]
    assert [e["status"] for e in _found(runs, kind="verdict")] == [status]
    _verdict(runs, cid, status="refuted", steps={"4": "pass"}, evidence=["src/app.py:2"])
    assert ledger.summary(runs, "r1")["v3_refutations"] == [cid]


def test_a_verdict_sent_again_does_not_undo_the_one_that_replaced_it(tmp_path):
    """Its sender missed the answer and does not know that somebody judged it since."""
    repo, runs = _repo(tmp_path)
    cid = _candidate(runs)["cid"]
    refuted = {"status": "refuted", "steps": {"4": "pass"}, "evidence": ["src/app.py:2"]}
    _verdict(runs, cid, **refuted)
    _candidate(runs)
    _verdict(runs, _candidate(runs, location="src/app.py:3")["cid"], status="unverified")
    _verdict(runs, cid, **refuted)
    assert ledger.summary(runs, "r1")["by_status"]["refuted"] == 1
    _verdict(runs, cid, status="verified", evidence=["src/app.py:4"])
    with pytest.raises(ledger.LedgerError, match="a later one has replaced it"):
        _verdict(runs, cid, **refuted)
    # The fingerprint is the tool's: another one does not say that its sender read again.
    (repo / "src" / "app.py").write_text(SOURCE.replace("allowed(q)", "ok(q)"), "utf-8")
    with pytest.raises(ledger.LedgerError, match="a later one has replaced it"):
        _verdict(runs, cid, **refuted)
    assert ledger.summary(runs, "r1")["by_status"]["verified"] == 1
    _verdict(runs, cid, **refuted, reason="the later one read the guard as optional")
    assert ledger.summary(runs, "r1")["by_status"]["refuted"] == 1


def test_a_verdict_sent_again_takes_no_fingerprint_of_what_nobody_has_read(tmp_path):
    """`unchanged` spares a reader the source. Of a line that changed after the verdict, only
    a sender who has read it again can have the ledger say that."""
    repo, runs = _repo(tmp_path)
    source = repo / "src" / "app.py"
    cid = _candidate(runs)["cid"]
    judged = {"status": "verified", "evidence": ["src/app.py:4"]}

    def states() -> list[str]:
        return [e["anchor_state"] for e in _found(runs, kind="verdict")]

    _verdict(runs, cid, **judged)
    source.write_text(SOURCE + "\n\ndef other():\n    pass\n", encoding="utf-8")
    _verdict(runs, cid, **judged)
    assert states() == ["unchanged", "unchanged"]

    source.write_text(SOURCE.replace("run(q)", "run(clean(q))"), encoding="utf-8")
    with pytest.raises(ledger.LedgerError, match="its source has changed since"):
        _verdict(runs, cid, **judged)
    assert states() == ["changed", "changed"]
    for _ in range(2):  # this one can be sent again as well
        _verdict(runs, cid, **judged, reason="read again: clean() only trims")
    assert states() == ["changed", "changed", "unchanged", "unchanged"]


def test_a_verdict_is_linked_to_its_finding_only_while_it_stands(tmp_path):
    """The finding is filed between the two appends, and it took the source as it was then.

    Its id says nothing new of the candidate, so it is no way around what is asked of a
    verdict sent again.
    """
    repo, runs = _repo(tmp_path)
    cid = _candidate(runs)["cid"]
    judged = {"status": "verified", "evidence": ["src/app.py:4"]}
    first = _verdict(runs, cid, **judged)
    linked = _verdict(runs, cid, **judged, finding_id="security-1")
    assert linked["evidence"] == first["evidence"]

    source = repo / "src" / "app.py"
    source.write_text(SOURCE.replace("run(q)", "run(clean(q))"), encoding="utf-8")
    with pytest.raises(ledger.LedgerError, match="its source has changed since"):
        _verdict(runs, cid, **judged, finding_id="security-2")
    source.write_text(SOURCE, encoding="utf-8")
    _verdict(runs, cid, status="unverified")
    with pytest.raises(ledger.LedgerError, match="a later one has replaced it"):
        _verdict(runs, cid, **judged, finding_id="security-1")
    assert ledger.summary(runs, "r1")["by_status"]["unverified"] == 1


# ── a verdict that brings its candidate, and the filing on it ───────────────
def _judged(runs: Path, run: str = "r1", **over) -> dict:
    """A verdict sent with its candidate's own fields in place of a `cid`."""
    entry = {
        "kind": "verdict",
        "lens": "security",
        "location": "src/app.py:4",
        "class": "sql-injection",
        "est_severity": "high",
        "tier": "V3",
        "status": "refuted",
        "steps": {"4": "pass"},
        "evidence": ["src/app.py:2"],
    }
    return ledger.append(runs, run, {k: v for k, v in (entry | over).items() if v is not None})


def test_a_step_that_does_not_apply_may_say_why(tmp_path):
    """Its reason is kept, and stands for step 4 of a V3 refutation no more than `n/a` does."""
    _, runs = _repo(tmp_path)
    steps = {"0": "n/a: no document states an intent", "4": "pass"}
    assert _judged(runs, steps=steps)["steps"] == steps
    with pytest.raises(ledger.LedgerError, match="step 0 must be pass, fail, n/a"):
        _judged(runs, steps={"0": "n/a: ", "4": "pass"})
    with pytest.raises(ledger.LedgerError, match="step 4 recorded as"):
        _judged(runs, steps={"4": "n/a: nothing to run"})


def test_a_verdict_can_bring_its_candidate_along(tmp_path):
    """Two appends that wait for each other cost a round trip each, and every round trip
    sends the whole context again."""
    repo, runs = _repo(tmp_path)
    stored = _judged(runs)
    assert stored["cid"] == ledger.candidate_id("security", "src/app.py:4", "sql-injection", repo)
    candidate, verdict = ledger.read(runs, "r1")
    assert (candidate["kind"], candidate["cid"], candidate["tier"]) == (
        "candidate",
        stored["cid"],
        "V3",
    )
    assert verdict == stored
    assert ledger.summary(runs, "r1")["v3_refutations"] == [stored["cid"]]


def test_a_candidate_that_comes_along_is_recorded_once_per_tier(tmp_path):
    _, runs = _repo(tmp_path)
    _judged(runs, tier="V1")
    _judged(runs, tier="V1", reason="read again")
    _judged(runs, tier="V3")
    kinds = [(e["kind"], e["tier"]) for e in ledger.read(runs, "r1")]
    assert kinds == [
        ("candidate", "V1"),
        ("verdict", "V1"),
        ("verdict", "V1"),
        ("candidate", "V3"),
        ("verdict", "V3"),
    ]


@pytest.mark.parametrize(
    ("over", "said"),
    [
        ({"steps": None}, "step 4"),
        ({"tier": "V2"}, "is already V3"),
        ({"class": None}, "a candidate entry needs .*missing class"),
        ({"tier": None}, "missing tier"),
        ({"status": None}, "a verdict entry needs .*missing status"),
        ({"cid": "0123456789abcdef"}, "unknown class, est_severity, lens, location"),
    ],
)
def test_a_refused_verdict_leaves_no_candidate_behind(tmp_path, over, said):
    _, runs = _repo(tmp_path)
    _candidate(runs)
    held = (runs / "r1.jsonl").read_bytes()
    with pytest.raises(ledger.LedgerError, match=said):
        _judged(runs, **over)
    assert (runs / "r1.jsonl").read_bytes() == held


def test_room_is_asked_for_a_candidate_and_its_verdict_together(tmp_path, monkeypatch):
    _, runs = _repo(tmp_path)
    _judged(runs, run="size")
    first, both = (len(b"".join(lines)) for lines in (_lines(runs)[:1], _lines(runs)))
    monkeypatch.setattr(ledger, "_MAX_BYTES", first + (both - first) // 2)
    with pytest.raises(ledger.LedgerError, match="no room for this entry"):
        _judged(runs)
    assert not (runs / "r1.jsonl").exists()
    monkeypatch.setattr(ledger, "_MAX_BYTES", both)
    _judged(runs)


def _lines(runs: Path, run: str = "size") -> list[bytes]:
    return (runs / f"{run}.jsonl").read_bytes().splitlines(keepends=True)


def test_a_new_run_id_is_valid_and_tells_two_of_one_minute_apart(tmp_path, monkeypatch):
    class Clock:
        """Stands still, so that only the random part differs."""

        @staticmethod
        def now(tz):
            return datetime(2026, 12, 27, 9, 5, 30, tzinfo=tz)

    parts = iter(["00ff00ff", "a1b2c3d4"])
    monkeypatch.setattr(ledger, "datetime", Clock)
    monkeypatch.setattr(ledger.secrets, "token_hex", lambda size: next(parts)[: 2 * size])
    ids = [ledger.new_run_id(), ledger.new_run_id()]
    assert ids == ["run-20261227-0905-00ff00ff", "run-20261227-0905-a1b2c3d4"]
    assert all(ledger.ledger_file(tmp_path, run_id) for run_id in ids)


def test_cited_is_the_text_that_was_fingerprinted(tmp_path):
    """The reader compares it with what they judged, instead of reading the source again."""
    repo, runs = _repo(tmp_path)
    refs = _judged(runs, evidence=["src/app.py:2-3", "src/gone.py:1"])["evidence"]
    assert ledger.cited(repo, refs) == {
        "src/app.py:2-3": "    if not allowed(q):\n        return None"
    }
    (repo / "src" / "app.py").write_text(SOURCE.replace("allowed(q)", "ok(q)"), "utf-8")
    assert ledger.cited(repo, refs) == {"src/app.py:2-3": "changed since: read it again"}
    (repo / "src" / "blank.py").write_text("\n", "utf-8")
    blank = ledger.findings.anchor_refs(repo, ["src/blank.py:1"])
    assert ledger.cited(repo, blank) == {"src/blank.py:1": ""}
    (repo / "src" / "blank.py").unlink()
    assert ledger.cited(repo, blank) == {"src/blank.py:1": "changed since: read it again"}


def test_cited_masks_a_credential_and_names_a_long_range_only(tmp_path):
    repo, _ = _repo(tmp_path)
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    (repo / "src" / "long.py").write_text(f"k = '{key}'\n" + "x = 1\n" * 99, "utf-8")
    refs = ledger.findings.anchor_refs(repo, ["src/long.py:1", "src/long.py:1-100"])
    shown = ledger.cited(repo, refs)
    assert key not in shown["src/long.py:1"]
    assert shown["src/long.py:1-100"] == "100 lines: read them again"


def test_cited_withholds_a_part_of_what_is_masked_as_a_whole(tmp_path):
    """The lines within a private key do not say what they are; those around them do."""
    repo, _ = _repo(tmp_path)
    edge, body = "-" * 5, "QUJD" * 16
    begin, end = (f"{edge}{word} {'PRIVATE'} KEY{edge}" for word in ("BEGIN", "END"))
    key = f"{begin}\n{body}\n{body}\n{end}\n"
    (repo / "src" / "key.py").write_text(f'KEY = """\n{key}"""\nx = 1\n', "utf-8")
    specs = ["src/key.py:3-4", "src/key.py:1-6", "src/key.py:7"]
    assert ledger.cited(repo, ledger.findings.anchor_refs(repo, specs)) == {
        specs[0]: "part of a credential: not shown",
        specs[1]: 'KEY = """\n[REDACTED PRIVATE KEY]\n"""',
        specs[2]: "x = 1",
    }


def test_cited_is_bounded_in_bytes_as_well(tmp_path):
    """A minified file is one line, whatever its size, and a harness cuts a long answer.
    The limit is on the whole answer, counted as it is sent, where a control character is
    six bytes; what fits after a range that does not is still shown."""
    repo, _ = _repo(tmp_path)
    limit = ledger._CITED_BYTES
    lines = ["x" * limit, "\x01" * (limit // 6 + 1), "a" * (limit // 2), "b" * (limit // 2), "c"]
    (repo / "src" / "min.js").write_text("\n".join(lines), "utf-8")
    specs = [f"src/min.js:{n}" for n in range(1, 6)]
    shown = ledger.cited(repo, ledger.findings.anchor_refs(repo, specs))
    assert shown == {
        specs[0]: f"{limit + 2} bytes: read them again",
        specs[1]: f"{(limit // 6 + 1) * 6 + 2} bytes: read them again",
        specs[2]: lines[2],
        specs[3]: f"{limit // 2 + 2} bytes: read them again",
        specs[4]: "c",
    }
    assert len(json.dumps(shown)) <= limit


def test_cited_counts_the_ranges_that_find_no_room_at_all(tmp_path):
    """A verdict can name any number of ranges, and each has its coordinate in the answer,
    with a notice where it is not shown."""
    repo, _ = _repo(tmp_path)
    limit = ledger._CITED_BYTES
    (repo / "src" / "many.py").write_text("x = 1\n" * 1000, "utf-8")
    refs = ledger.findings.anchor_refs(repo, [f"src/many.py:{n}" for n in range(1, 1001)])
    for text, said in (("x = 1\n", "x = 1"), ("y = 2\n", "changed since: read it again")):
        (repo / "src" / "many.py").write_text(text * 1000, "utf-8")
        shown = ledger.cited(repo, refs)
        assert limit - 100 < len(json.dumps(shown)) <= limit
        left_out = shown.pop("more")
        assert set(shown.values()) == {said}
        assert left_out == f"{1000 - len(shown)} more ranges: read them again"


def test_cited_reads_nothing_once_the_answer_is_full(tmp_path, monkeypatch):
    """Each range is a read of its whole file, and it was only counted by then."""
    repo, _ = _repo(tmp_path)
    (repo / "src" / "many.py").write_text("x = 1\n" * 1000, "utf-8")
    refs = ledger.findings.anchor_refs(repo, [f"src/many.py:{n}" for n in range(1, 1001)])
    read, look = [], ledger.findings.location_in_file

    def counted(repo, spec):
        read.append(spec)
        return look(repo, spec)

    monkeypatch.setattr(ledger.findings, "location_in_file", counted)
    shown = ledger.cited(repo, refs)
    assert len(read) == len(shown), "those shown, and the one that found no room"


def _filing(**over) -> dict:
    return {
        "auditor": "security",
        "severity": "high",
        "category": "security",
        "area": "src/app.py",
        "title": "Query runs unchecked input",
        "location": "src/app.py:4",
        "refs": ["src/app.py:2"],
        "verification": "verified",
    } | over


def _file(repo: Path, runs: Path, **over) -> tuple[Path, dict, str]:
    judged = {"cls": "sql-injection", "tier": "V3", "steps": {"4": "pass"}}
    return ledger.file_finding(runs, "r1", repo / "docs/audit/findings", judged, _filing(**over))


def _frontmatter(path: Path) -> dict:
    return ledger.findings.parse_finding(path.read_text(encoding="utf-8"))[0]


def test_filing_records_what_is_to_be_filed_and_then_that_it_was(tmp_path):
    """The id is of the text as it is stored, so the ledger has it before there is a file."""
    repo, runs = _repo(tmp_path)
    path, stored, refused = _file(repo, runs, title=" Query runs unchecked input ")
    assert refused == ""
    candidate, verdict, link = ledger.read(runs, "r1")
    assert (candidate["est_severity"], candidate["lens"]) == ("high", "security")
    assert "finding_id" not in verdict
    filing = verdict.pop("filing")
    assert filing == path.stem
    assert link == stored == verdict | {"finding_id": path.stem}
    fm = _frontmatter(path)
    assert fm["verification"] == "verified"
    assert [fm["location_sha"]] == [link["evidence"][0].rpartition("@")[2]]


def test_nothing_is_filed_on_a_verdict_the_ledger_refuses(tmp_path):
    repo, runs = _repo(tmp_path)
    with pytest.raises(ledger.LedgerError, match="'verified' needs an evidence anchor"):
        _file(repo, runs, location="src/gone.py:4", refs=[])
    assert not (repo / "docs/audit/findings").exists()
    assert not (runs / "r1.jsonl").exists()


@pytest.mark.parametrize("resolved", [False, True])
def test_a_finding_whose_source_changes_once_filed_is_not_labelled(tmp_path, monkeypatch, resolved):
    """The label comes last. One that somebody has resolved by then stays as they left it."""
    repo, runs = _repo(tmp_path)
    store = repo / "docs/audit/findings"
    file = ledger.findings.new_finding

    def then_change(*args, **kwargs):
        path = file(*args, **kwargs)
        (repo / "src/app.py").write_text(SOURCE.replace("run(q)", "run(ok(q))"), "utf-8")
        if resolved:
            ledger.findings.resolve_finding(store, path.stem, "fixed", "ok() binds it")
        return path

    monkeypatch.setattr(ledger.findings, "new_finding", then_change)
    path, _, refused = _file(repo, runs)
    assert ("is not what was filed" if resolved else "its source has changed since") in refused
    assert path.exists() is not resolved
    if not resolved:
        assert _frontmatter(path)["verification"] == "unverified"


def _full(*_args, **_kwargs):
    raise OSError(28, "No space left on device")


def test_a_filing_that_stops_before_its_label_leaves_no_verified_finding(tmp_path, monkeypatch):
    """A disk that is full fails every write from then on, so a label that has to be taken
    back is not: the finding is verified only by the last write of all."""
    repo, runs = _repo(tmp_path)
    file = ledger.findings.new_finding

    def then_fill_up(*args, **kwargs):
        path = file(*args, **kwargs)
        monkeypatch.setattr(ledger.findings, "_atomic_write", _full)
        return path

    monkeypatch.setattr(ledger.findings, "new_finding", then_fill_up)
    path, stored, refused = _file(repo, runs)
    assert "No space left on device" in refused
    assert _frontmatter(path)["verification"] == "unverified"
    assert _unsettled(runs) == [(stored["cid"], "verified", path.stem)]


def _begun(repo: Path, runs: Path, **over) -> tuple[str, str]:
    """A filing whose file could not be written: its candidate, and the id it was to have."""
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(ledger.findings, "new_finding", _full)
        with pytest.raises(ledger.LedgerError, match=r"and nothing is filed: .*No space left"):
            _file(repo, runs, **over)
    (row,) = ledger.summary(runs, "r1")["unsettled"]
    assert row["finding_id"] is None
    (filing,) = row["filing"]
    return row["cid"], filing


@pytest.mark.parametrize("status", ["verified", "unverified"])
def test_a_filing_that_stops_before_its_file_is_named_in_the_summary(tmp_path, status):
    """An unverified verdict can be meant for the ledger alone. One with a filing is not: its
    owner was to get a check to run."""
    repo, runs = _repo(tmp_path)
    cid, filing = _begun(repo, runs, verification=status)
    path, stored, refused = _file(repo, runs, verification=status)
    assert (stored["cid"], path.stem, refused) == (cid, filing, "")
    assert _unsettled(runs) == []


@pytest.mark.parametrize("status", ["verified", "unverified"])
def test_a_filing_that_stopped_is_not_completed_by_another_finding(tmp_path, status):
    """It has the same title, which does not make it the same claim: somebody has to read it
    before a verdict names it."""
    repo, runs = _repo(tmp_path)
    cid, filing = _begun(repo, runs, verification=status)
    store = repo / "docs/audit/findings"
    theirs = _filing(body="Another claim.", verification=status)
    path = ledger.findings.new_finding(store, **theirs)
    assert path.stem == filing
    assert _unsettled(runs) == [(cid, status, None)]
    with pytest.raises(ledger.LedgerError, match="already exists"):
        _file(repo, runs, verification=status)
    assert _unsettled(runs) == [(cid, status, None)]
    held = ledger.read(runs, "r1")[-1]
    read = {k: held[k] for k in ("kind", "cid", "status", "tier", "steps")}
    ledger.append(runs, "r1", read | {"evidence": ["src/app.py:4"], "finding_id": path.stem})
    assert _unsettled(runs) == []


def _unlinked(repo: Path, runs: Path, **over) -> tuple[Path, dict]:
    """A filing that stopped after its file: the finding, and the verdict without its id."""
    file = ledger.findings.new_finding
    with pytest.MonkeyPatch.context() as patched:

        def then_fill_up(*args, **kwargs):
            path = file(*args, **kwargs)
            patched.setattr(ledger.findings, "append_jsonl", _full)
            return path

        patched.setattr(ledger.findings, "new_finding", then_fill_up)
        path, stored, refused = _file(repo, runs, **over)
    assert "No space left on device" in refused
    assert _frontmatter(path)["verification"] == "unverified"
    return path, stored


def test_a_refuted_candidate_whose_filing_stopped_after_its_file(tmp_path):
    """The finding is open, and only the filing says which one it is."""
    repo, runs = _repo(tmp_path)
    path, stored = _unlinked(repo, runs)
    again = {k: stored[k] for k in ("kind", "cid", "tier", "steps")}
    ledger.append(runs, "r1", again | {"status": "refuted", "evidence": ["src/app.py:1"]})
    assert _unsettled(runs) == [(stored["cid"], "refuted", None)]
    ledger.findings.resolve_finding(repo / "docs/audit/findings", path.stem, "invalid", "held")
    assert _unsettled(runs) == []


def test_a_filing_that_stopped_is_still_named_after_another_of_its_candidate(tmp_path):
    """Whoever took the run up gave the finding another title. The first one is open, and
    nothing else says so."""
    repo, runs = _repo(tmp_path)
    first, stored = _unlinked(repo, runs)
    second, _, refused = _file(repo, runs, title="The query is not bound")
    assert refused == ""
    (row,) = ledger.summary(runs, "r1")["unsettled"]
    assert row == {
        "cid": stored["cid"],
        "status": "verified",
        "finding_id": second.stem,
        "filing": [first.stem],
    }
    ledger.findings.resolve_finding(repo / "docs/audit/findings", first.stem, "invalid", "twice")
    assert _unsettled(runs) == []


def test_every_filing_that_stopped_is_named_once(tmp_path):
    repo, runs = _repo(tmp_path)
    first, stored = _unlinked(repo, runs)
    second, _ = _unlinked(repo, runs, title="The query is not bound")
    with pytest.raises(ledger.LedgerError, match="already exists"):
        _file(repo, runs)
    (row,) = ledger.summary(runs, "r1")["unsettled"]
    assert (row["cid"], row["filing"]) == (stored["cid"], [first.stem, second.stem])


def test_a_filing_of_which_nothing_came_is_done_with_the_next_one(tmp_path):
    """There is no finding to look for, and the candidate has its own by now."""
    repo, runs = _repo(tmp_path)
    _begun(repo, runs)
    _file(repo, runs, title="The query is not bound")
    assert _unsettled(runs) == []


@pytest.mark.parametrize("status", ["verified", "unverified"])
@pytest.mark.parametrize("resolved", [False, True])
def test_an_earlier_finding_does_not_stand_in_for_a_new_filing(tmp_path, resolved, status):
    """The candidate has a finding with this id already. What was to be filed now can be
    another claim, and whoever missed the refusal has only the summary."""
    repo, runs = _repo(tmp_path)
    path, stored, _ = _file(repo, runs)
    if resolved:
        store = repo / "docs/audit/findings"
        ledger.findings.resolve_finding(store, path.stem, "fixed", "bound")
    assert _unsettled(runs) == []
    with pytest.raises(ledger.LedgerError, match="already exists"):
        _file(repo, runs, verification=status, refs=["src/app.py:1"])
    (row,) = ledger.summary(runs, "r1")["unsettled"]
    assert (row["cid"], row["status"], row["filing"]) == (stored["cid"], status, [path.stem])


def test_a_ref_that_becomes_readable_as_the_finding_is_filed(tmp_path, monkeypatch):
    """The finding then has a fingerprint that the verdict has not, and would be taken for
    unchanged on source that nobody judged."""
    repo, runs = _repo(tmp_path)
    file = ledger.findings.new_finding

    def appears_before(*args, **kwargs):
        (repo / "src/late.py").write_text("x = 1\n", "utf-8")
        return file(*args, **kwargs)

    monkeypatch.setattr(ledger.findings, "new_finding", appears_before)
    path, _, refused = _file(repo, runs, refs=["src/late.py:1"])
    assert "its source has changed since" in refused
    assert _frontmatter(path)["verification"] == "unverified"


@pytest.mark.parametrize("status", ["verified", "unverified"])
@pytest.mark.parametrize("over", [{"body": "Another claim."}, {"location": "src/app.py:2"}])
def test_a_finding_that_was_replaced_before_its_link_is_not_linked(
    tmp_path, monkeypatch, over, status
):
    """It is at the same path, since its id is, but the verdict was on what this call filed.
    Whoever misses the refusal has only the summary, which takes a link for granted."""
    repo, runs = _repo(tmp_path)
    file = ledger.findings.new_finding
    theirs = _filing(**over, verification=status)

    def then_replaced(store, **kwargs):
        file(store, **kwargs)
        return file(store, **theirs, force=True)

    monkeypatch.setattr(ledger.findings, "new_finding", then_replaced)
    path, stored, refused = _file(repo, runs, verification=status)
    assert f"finding {path.stem} is not what was filed" in refused
    assert "finding_id" not in stored
    assert _frontmatter(path)["verification"] == status
    (row,) = ledger.summary(runs, "r1")["unsettled"]
    assert (row["cid"], row["finding_id"], row["filing"]) == (stored["cid"], None, [path.stem])


def test_a_finding_that_was_replaced_after_its_link_is_not_labelled(tmp_path, monkeypatch):
    repo, runs = _repo(tmp_path)
    verify = ledger.findings.verify
    theirs = _filing(body="Another claim.", verification="unverified")

    def replaced_before(store, path, filed):
        ledger.findings.new_finding(store, **theirs, force=True)
        verify(store, path, filed)

    monkeypatch.setattr(ledger.findings, "verify", replaced_before)
    path, stored, refused = _file(repo, runs)
    assert f"finding {path.stem} is not what was filed" in refused
    assert _frontmatter(path)["verification"] == "unverified"
    assert _unsettled(runs) == [(stored["cid"], "verified", path.stem)]


def test_a_filing_that_is_refused_says_that_its_verdict_is_recorded(tmp_path):
    """It is an error, since nothing is filed, and the verdict is in the run all the same."""
    repo, runs = _repo(tmp_path)
    _, stored, _ = _file(repo, runs)
    with pytest.raises(ledger.LedgerError) as refused:
        _file(repo, runs)
    said = str(refused.value)
    assert f"the verdict is recorded (cid {stored['cid']}), and nothing is filed" in said
    assert "already exists" in said


@pytest.mark.parametrize("since", ["refuted", "raised"])
def test_a_finding_whose_verdict_no_longer_stands_is_not_labelled(tmp_path, monkeypatch, since):
    """Its text is as it was filed, so only the ledger knows. The label is written while no
    other append can come between it and that check."""
    repo, runs = _repo(tmp_path)
    append = ledger.append

    def judged_again_after(root, run_id, entry, *during):
        stored = append(root, run_id, entry, *during)
        if "finding_id" in entry and since == "refuted":
            again = {k: stored[k] for k in ("kind", "cid", "tier", "steps")}
            append(root, run_id, again | {"status": "refuted", "evidence": ["src/app.py:1"]})
        elif "finding_id" in entry:
            own = {k: entry[k] for k in ("lens", "location", "class", "est_severity")}
            append(root, run_id, {"kind": "candidate", "tier": "V3"} | own)
        return stored

    monkeypatch.setattr(ledger, "append", judged_again_after)
    judged = {"cls": "sql-injection", "tier": "V3" if since == "refuted" else "V2"}
    store = repo / "docs/audit/findings"
    path, stored, refused = ledger.file_finding(
        runs, "r1", store, judged | {"steps": {"4": "pass"}}, _filing()
    )
    assert f"the verdict on candidate {stored['cid']} no longer stands" in refused
    assert _frontmatter(path)["verification"] == "unverified"


@pytest.mark.parametrize("now", [SOURCE.replace("allowed(q)", "ok(q)"), None])
def test_a_finding_whose_source_changes_as_it_is_filed_is_not_labelled(tmp_path, monkeypatch, now):
    """The last append took the fingerprints, and the label comes after it."""
    repo, runs = _repo(tmp_path)
    source, link = repo / "src/app.py", ledger.findings.append_jsonl

    def edited_after(root, path, entry):
        link(root, path, entry)
        if "finding_id" in entry:
            source.unlink() if now is None else source.write_text(now, "utf-8")

    monkeypatch.setattr(ledger.findings, "append_jsonl", edited_after)
    path, stored, refused = _file(repo, runs, location="src/app.py:2-3")
    state = "missing" if now is None else "changed"
    assert f"the source of the verdict on candidate {stored['cid']} is {state}" in refused
    assert _frontmatter(path)["verification"] == "unverified"


def test_a_ref_that_has_no_fingerprint_does_not_keep_the_label_away(tmp_path):
    """Nothing says that it changed, and the verdict rests on the ref that has one."""
    repo, runs = _repo(tmp_path)
    path, stored, refused = _file(repo, runs, refs=["src/gone.py:1"])
    assert stored["evidence"][-1] == "src/gone.py:1"
    assert refused == ""
    assert _frontmatter(path)["verification"] == "verified"


def test_an_unverified_filing_is_recorded_as_one(tmp_path):
    repo, runs = _repo(tmp_path)
    path, stored, refused = _file(repo, runs, verification="unverified")
    assert (stored["status"], refused) == ("unverified", "")
    assert _frontmatter(path)["verification"] == "unverified"


def test_summary_names_a_verdict_whose_source_has_moved_on(tmp_path):
    """So one call answers what a query over every verdict was needed for."""
    repo, runs = _repo(tmp_path)
    gone = _judged(runs)["cid"]
    kept = _judged(runs, location="src/app.py:1", evidence=["src/app.py:1"])["cid"]
    _judged(runs, location="src/app.py:3", status="unverified", evidence=[], steps={})
    assert ledger.summary(runs, "r1")["stale"] == []
    (repo / "src/app.py").write_text(SOURCE.replace("allowed(q)", "ok(q)"), "utf-8")
    assert ledger.summary(runs, "r1")["stale"] == [
        {"cid": gone, "status": "refuted", "anchor_state": "changed"}
    ]
    (repo / "src/app.py").unlink()
    assert ledger.summary(runs, "r1")["stale"] == [
        {"cid": gone, "status": "refuted", "anchor_state": "missing"},
        {"cid": kept, "status": "refuted", "anchor_state": "missing"},
    ]


def _unsettled(runs: Path) -> list[tuple]:
    listed = ledger.summary(runs, "r1")["unsettled"]
    return [(e["cid"], e["status"], e["finding_id"]) for e in listed]


def test_summary_names_a_verified_candidate_whose_filing_is_not_complete(tmp_path):
    """The ledger says verified and the finding does not, or there is none. Whoever got the
    answer knows; a run that is taken up has only the ledger to learn it from."""
    repo, runs = _repo(tmp_path)
    store = repo / "docs/audit/findings"
    _file(repo, runs)
    _judged(runs, location="src/app.py:1", evidence=["src/app.py:1"])
    _judged(runs, location="src/app.py:1-2", status="unverified", evidence=[], steps={})
    _file(repo, runs, title="Open", location="src/app.py:3", verification="unverified")
    assert _unsettled(runs) == []
    on = {"location": "src/app.py:2", "evidence": ["src/app.py:2"], "status": "verified"}
    stored = _judged(runs, **on)
    assert _unsettled(runs) == [(stored["cid"], "verified", None)]
    second = _filing(title="Second", location="src/app.py:2")
    path = ledger.findings.new_finding(store, **second | {"verification": "unverified"})
    link = {k: stored[k] for k in ("kind", "cid", "status", "tier", "steps")}
    ledger.append(runs, "r1", link | {"evidence": ["src/app.py:2"], "finding_id": path.stem})
    assert _unsettled(runs) == [(stored["cid"], "verified", path.stem)], "it reads unverified"
    ledger.findings.new_finding(store, **second, force=True)
    assert _unsettled(runs) == []


@pytest.mark.parametrize("status", ["refuted", "unverified"])
def test_summary_names_a_finding_that_says_more_than_the_verdict_after_it(tmp_path, status):
    """A run that is stopped between the two, or that skips the step, leaves it so."""
    repo, runs = _repo(tmp_path)
    store = repo / "docs/audit/findings"
    path, stored, _ = _file(repo, runs)
    again = {k: stored[k] for k in ("kind", "cid", "tier", "steps", "finding_id")}
    ledger.append(runs, "r1", again | {"status": status, "evidence": ["src/app.py:1"]})
    assert _unsettled(runs) == [(stored["cid"], status, path.stem)]
    path.write_text(path.read_text("utf-8").replace(": verified", ": unverified"), "utf-8")
    still_open = [(stored["cid"], status, path.stem)] if status == "refuted" else []
    assert _unsettled(runs) == still_open
    ledger.findings.resolve_finding(store, path.stem, "invalid", "the guard holds")
    assert _unsettled(runs) == []


@pytest.mark.parametrize(
    ("status", "label"),
    [("refuted", "unverified"), ("verified", "unverified"), ("unverified", "verified")],
)
def test_summary_names_an_earlier_finding_that_does_not_say_what_the_verdict_does(
    tmp_path, status, label
):
    """The last verdict names another finding of the candidate, and that one is in order."""
    repo, runs = _repo(tmp_path)
    store = repo / "docs/audit/findings"
    first, stored, _ = _file(repo, runs)
    second, _, _ = _file(repo, runs, title="The query is not bound")
    assert _unsettled(runs) == []
    again = {k: stored[k] for k in ("kind", "cid", "tier", "steps")}
    again |= {"status": status, "evidence": ["src/app.py:1"], "finding_id": second.stem}
    ledger.append(runs, "r1", again)
    ledger.findings.new_finding(store, **_filing(verification=label), force=True)
    if status == "refuted":
        ledger.findings.resolve_finding(store, second.stem, "invalid", "the guard holds")
    else:
        held = _filing(title="The query is not bound", verification=status)
        ledger.findings.new_finding(store, **held, force=True)
    (row,) = ledger.summary(runs, "r1")["unsettled"]
    assert row == {
        "cid": stored["cid"],
        "status": status,
        "finding_id": second.stem,
        "earlier": [first.stem],
    }
    ledger.findings.resolve_finding(store, first.stem, "invalid", "the guard holds")
    assert _unsettled(runs) == []


def test_summary_names_a_verified_candidate_whose_finding_is_gone(tmp_path):
    """Neither open nor resolved: somebody removed the file, or the id was never filed."""
    repo, runs = _repo(tmp_path)
    path, stored, _ = _file(repo, runs)
    path.unlink()
    assert _unsettled(runs) == [(stored["cid"], "verified", path.stem)]
    again = {k: stored[k] for k in ("kind", "cid", "tier", "steps", "finding_id")}
    ledger.append(runs, "r1", again | {"status": "refuted", "evidence": ["src/app.py:1"]})
    assert _unsettled(runs) == [], "nothing claims what was refuted"


@pytest.mark.parametrize("status", ["verified", "refuted"])
def test_a_file_that_a_resolution_left_behind_is_no_open_finding(tmp_path, status):
    """The record says what became of it, whatever the file still reads."""
    repo, runs = _repo(tmp_path)
    path, stored, _ = _file(repo, runs)
    left = path.read_text("utf-8").replace(": verified", ": unverified")
    ledger.findings.resolve_finding(repo / "docs/audit/findings", path.stem, "fixed", "bound")
    path.write_text(left, "utf-8")
    again = {k: stored[k] for k in ("kind", "cid", "tier", "steps", "finding_id")}
    evidence = {"status": status, "evidence": ["src/app.py:1"], "reason": "read again"}
    ledger.append(runs, "r1", again | evidence)
    assert _unsettled(runs) == []


def test_a_finding_that_was_resolved_is_no_open_filing(tmp_path, monkeypatch):
    """The label is the last write, so a filing can stop with its link already there."""
    repo, runs = _repo(tmp_path)

    def stop(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ledger.findings, "verify", stop)
    path, stored, _ = _file(repo, runs)
    assert stored["finding_id"] == path.stem
    assert _unsettled(runs) == [(stored["cid"], "verified", path.stem)]
    ledger.findings.resolve_finding(repo / "docs/audit/findings", path.stem, "fixed", "bound")
    assert _unsettled(runs) == []


# ── query and summary ────────────────────────────────────────────────────────
def test_query_filters_by_kind_status_and_overlapping_range(tmp_path):
    _, runs = _repo(tmp_path)
    ledger.append(runs, "r1", {"kind": "intent", "location": "src/app.py:1-2", "scope": "auth"})
    cid = _candidate(runs)["cid"]
    _verdict(runs, cid, status="verified", evidence=["src/app.py:4"])
    assert [e["kind"] for e in _found(runs)] == ["intent", "candidate", "verdict"]
    assert [e["kind"] for e in _found(runs, kind="intent")] == ["intent"]
    assert [e["kind"] for e in _found(runs, status="verified")] == ["verdict"]
    assert _found(runs, status="refuted") == []
    near = _found(runs, overlapping="src/app.py:2-3")
    assert [e["kind"] for e in near] == ["intent"]
    assert _found(runs, overlapping="src/other.py:4") == []
    with pytest.raises(ledger.LedgerError, match="overlapping must be"):
        ledger.query(runs, "r1", overlapping="src/app.py")


def test_query_reports_whether_each_recorded_read_still_holds(tmp_path):
    repo, runs = _repo(tmp_path)
    ledger.append(runs, "r1", {"kind": "intent", "location": "src/app.py:1", "scope": "auth"})
    cid = _candidate(runs)["cid"]
    _verdict(runs, cid, status="unverified", evidence=["src/gone.py:1"])
    states = [e["anchor_state"] for e in _found(runs)]
    assert states == ["unchanged", "unchanged", "unfingerprinted"]
    (repo / "src" / "app.py").write_text(SOURCE.replace("run(q)", "run(clean(q))"), "utf-8")
    states = [e["anchor_state"] for e in _found(runs)]
    assert states == ["unchanged", "changed", "unfingerprinted"]


def test_a_read_of_one_range_does_not_license_reuse_of_another(tmp_path):
    """The range asked for was never read, and the one beside it said `unchanged`."""
    _, runs = _repo(tmp_path)
    cid = _candidate(runs)["cid"]
    _verdict(runs, cid, status="unverified", evidence=["src/app.py:2", "src/gone.py:7"])
    (entry,) = _found(runs, overlapping="src/gone.py:7")
    assert entry["anchor_state"] == "unfingerprinted"


def test_query_gives_a_part_and_says_where_the_next_one_begins(tmp_path):
    _, runs = _repo(tmp_path)
    intent = {"kind": "intent", "location": "src/app.py:1"}
    for n in range(ledger.PAGE + 1):
        ledger.append(runs, "r1", intent | {"scope": str(n)})
    _candidate(runs)
    part = ledger.query(runs, "r1", kind="intent")
    assert (part["matched"], part["next_offset"]) == (ledger.PAGE + 1, ledger.PAGE)
    assert [e["scope"] for e in part["entries"]] == [str(n) for n in range(ledger.PAGE)]
    rest = ledger.query(runs, "r1", kind="intent", offset=ledger.PAGE)
    assert (rest["matched"], rest["next_offset"]) == (ledger.PAGE + 1, None)
    assert [e["scope"] for e in rest["entries"]] == [str(ledger.PAGE)]
    every = ledger.query(runs, "r1", kind="intent", limit=ledger.PAGE + 1)
    assert len(every["entries"]) == ledger.PAGE + 1 and every["next_offset"] is None
    assert ledger.query(runs, "r1", offset=900)["entries"] == []
    for wrong in ({"offset": -1}, {"limit": 0}):
        with pytest.raises(
            ledger.LedgerError, match="offset must be 0 or more and limit 1 or more"
        ):
            ledger.query(runs, "r1", **wrong)


def test_summary_counts_the_latest_verdict_and_lists_open_hypotheses(tmp_path):
    _, runs = _repo(tmp_path)
    ledger.append(runs, "r1", {"kind": "intent", "location": "src/app.py:1", "scope": "auth"})
    judged = _candidate(runs, tier="V2")["cid"]
    _verdict(runs, judged, status="unverified")
    _verdict(runs, judged, status="verified", evidence=["src/app.py:4"])
    open_cid = _candidate(runs, lens="errors", tier="V1", location="src/app.py:3")["cid"]
    report = ledger.summary(runs, "r1")
    assert report["entries"] == 5
    assert report["by_kind"] == {"intent": 1, "candidate": 2, "verdict": 2}
    assert report["by_tier"] == {"V1": 1, "V2": 1, "V3": 0}
    assert report["by_status"] == {"verified": 1, "refuted": 0, "unverified": 0}
    (hypothesis,) = report["open_hypotheses"]
    assert hypothesis["cid"] == open_cid
    assert (hypothesis["lens"], hypothesis["class"]) == ("errors", "sql-injection")
    assert hypothesis["location"].startswith("src/app.py:3@")
    assert hypothesis["tier"] == "V1"


# ── CLI ──────────────────────────────────────────────────────────────────────
def _cli(capsys, *argv: str) -> tuple[int, str, str]:
    code = ledger.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_help_prints_usage_and_exits_zero(capsys):
    with pytest.raises(SystemExit) as exc:
        ledger.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "Entry kinds:" in out and "Exit codes" in out


def test_the_cli_appends_queries_and_summarises(tmp_path, capsys, monkeypatch):
    _, runs = _repo(tmp_path)
    entry = {
        "kind": "candidate",
        "lens": "security",
        "location": "src/app.py:4",
        "class": "sql-injection",
        "est_severity": "high",
        "tier": "V2",
    }
    code, out, _ = _cli(capsys, "append", "r1", "--root", str(runs), "--entry", json.dumps(entry))
    assert code == 0
    cid = json.loads(out)["cid"]
    verdict = {"kind": "verdict", "cid": cid, "status": "unverified", "tier": "V2"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(verdict)))
    assert _cli(capsys, "append", "r1", "--root", str(runs), "--entry", "-")[0] == 0
    code, out, _ = _cli(capsys, "query", "r1", "--root", str(runs), "--kind", "verdict")
    assert code == 0
    assert [e["status"] for e in json.loads(out)["entries"]] == ["unverified"]
    code, out, _ = _cli(
        capsys, "query", "r1", "--root", str(runs), "--status", "unverified", "--overlapping", "x:1"
    )
    assert (code, json.loads(out)) == (0, {"matched": 0, "next_offset": None, "entries": []})
    code, out, _ = _cli(capsys, "query", "r1", "--root", str(runs), "--limit", "1", "--offset", "1")
    part = json.loads(out)
    assert (code, part["matched"], part["next_offset"]) == (0, 2, None)
    assert [e["kind"] for e in part["entries"]] == ["verdict"]
    assert _cli(capsys, "query", "r1", "--root", str(runs), "--limit", "0")[0] == 1
    code, out, _ = _cli(capsys, "summary", "r1", "--root", str(runs))
    assert code == 0
    assert json.loads(out)["by_status"]["unverified"] == 1


def test_the_cli_makes_the_id_of_a_new_run(tmp_path, capsys, monkeypatch):
    """The command that made one was refused wherever its caller may run the tools only."""
    _, runs = _repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    entry = json.dumps({"kind": "intent", "location": "src/app.py:1", "scope": "auth"})
    assert ledger.main(["append", "new", "--entry", entry]) == 0
    run_id = json.loads(capsys.readouterr().out)["run_id"]
    assert ledger.main(["append", run_id, "--entry", entry]) == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == run_id
    assert ledger.runs(runs) == [run_id]
    assert ledger.main(["summary", "new"]) == 1
    assert "no run ledger 'new'" in capsys.readouterr().err


def test_the_cli_answers_with_the_source_that_it_fingerprinted(tmp_path, capsys):
    """A refutation is never filed, so no later read of its range would show that the source
    had changed between the judgement and the append."""
    repo, runs = _repo(tmp_path)
    entry = {
        "kind": "verdict",
        "lens": "security",
        "location": "src/app.py:4",
        "class": "sql-injection",
        "est_severity": "high",
        "tier": "V3",
        "status": "refuted",
        "steps": {"4": "pass"},
        "evidence": ["src/app.py:2"],
    }
    (repo / "src/app.py").write_text(SOURCE.replace("not allowed(q)", "False"), "utf-8")
    code, out, _ = _cli(capsys, "append", "r1", "--entry", json.dumps(entry), "--root", str(runs))
    assert (code, json.loads(out)["cited"]) == (0, {"src/app.py:2": "    if False:"})
    bare = json.dumps({"kind": "intent", "location": "src/app.py:1", "scope": "auth"})
    assert "cited" not in json.loads(
        _cli(capsys, "append", "r1", "--entry", bare, "--root", str(runs))[1]
    )


@pytest.mark.parametrize(
    "text",
    ["[" * 1_000 + "]" * 1_000, "1" * 4301],
    ids=["nested-too-deep", "a-number-too-long"],
)
@pytest.mark.usefixtures("json_on_a_small_stack")
def test_an_entry_json_gives_up_on_is_a_usage_error(tmp_path, capsys, text):
    _, runs = _repo(tmp_path)
    code, out, err = _cli(capsys, "append", "r1", "--root", str(runs), "--entry", text)
    assert (code, out) == (2, "")
    assert "--entry must be a JSON object" in err


def test_the_cli_exit_codes(tmp_path, capsys):
    _, runs = _repo(tmp_path)
    code, out, err = _cli(capsys, "append", "r1", "--root", str(runs), "--entry", "{oops")
    assert (code, out) == (2, "")
    assert "--entry must be a JSON object" in err
    refused = json.dumps({"kind": "verdict", "cid": "c", "status": "unverified", "tier": "V1"})
    code, out, err = _cli(capsys, "append", "r1", "--root", str(runs), "--entry", refused)
    assert (code, out) == (1, "")
    assert "no candidate c" in err
    code, _, err = _cli(capsys, "summary", "../x", "--root", str(runs))
    assert code == 1 and "run id must match" in err
    a_file = tmp_path / "a-file"
    a_file.write_text("", encoding="utf-8")
    intent = json.dumps({"kind": "intent", "location": "src/app.py:1", "scope": "x"})
    code, _, err = _cli(capsys, "append", "r1", "--root", str(a_file), "--entry", intent)
    assert code == 1 and err.startswith("Error: ")


@pytest.mark.parametrize(
    "over",
    [{"location": "src/\ud800.py:1"}, {"scope": "a \ud800"}],
    ids=["in-a-path", "in-a-text"],
)
def test_a_character_utf8_cannot_store_is_refused_and_stores_nothing(tmp_path, capsys, over):
    _, runs = _repo(tmp_path)
    entry = json.dumps({"kind": "intent", "location": "src/app.py:1", "scope": "x"} | over)
    code, out, err = _cli(capsys, "append", "r1", "--root", str(runs), "--entry", entry)
    assert (code, out) == (1, "") and "surrogates not allowed" in err
    assert ledger.runs(runs) == []


def test_a_name_no_file_can_have_is_an_anchor_without_a_fingerprint(tmp_path):
    _, runs = _repo(tmp_path)
    assert _candidate(runs, location="src/a\0b.py:1")["location"] == "src/a\0b.py:1"


def test_the_module_runs_as_a_script(tmp_path, capsys, monkeypatch):
    _, runs = _repo(tmp_path)
    monkeypatch.setattr(sys, "argv", ["ledger.py", "summary", "r1", "--root", str(runs)])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(_TOOL), run_name="__main__")
    assert exc.value.code == 1
    assert "no run ledger" in capsys.readouterr().err
