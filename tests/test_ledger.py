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
    return ledger.append(runs, run, {"kind": "verdict", "cid": cid, **over})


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


@pytest.mark.parametrize(
    ("held", "said"),
    [
        (b"[" * 1_000 + b"]" * 1_000, "line 1 is not JSON"),
        (b"\xff\n", "is not UTF-8 text"),
    ],
    ids=["nested-too-deep", "undecodable"],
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


@pytest.mark.parametrize("line", ['["a list"]', '{"kind": "rumour"}'])
def test_a_line_that_is_not_an_entry_stops_the_read(tmp_path, line):
    _, runs = _repo(tmp_path)
    runs.mkdir(parents=True)
    (runs / "r1.jsonl").write_text(line + "\n", encoding="utf-8")
    with pytest.raises(ledger.LedgerError, match="line 1 is not a ledger entry"):
        ledger.query(runs, "r1")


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


# ── building an entry ────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (["not", "an", "object"], "must be a JSON object"),
        ({"kind": "rumour"}, "kind must be one of intent, candidate, verdict"),
        ({"kind": "intent", "location": "src/app.py:1"}, "missing scope"),
        (
            {"kind": "intent", "location": "src/app.py:1", "scope": "x", "tier": "V1"},
            "unknown tier",
        ),
        (
            {"kind": "intent", "location": "src/app.py:1", "scope": "  "},
            "scope must be a non-empty",
        ),
        ({"kind": "intent", "location": "the CI pipeline", "scope": "x"}, "path:LINE"),
        ({"kind": "verdict", "cid": "c", "status": "maybe"}, "status must be one of"),
        (
            {"kind": "verdict", "cid": "c", "status": "verified", "evidence": "a.py:1"},
            "evidence must",
        ),
        ({"kind": "verdict", "cid": "c", "status": "verified", "evidence": [1]}, "evidence must"),
        ({"kind": "verdict", "cid": "c", "status": "verified", "steps": ["pass"]}, "steps must"),
        (
            {"kind": "verdict", "cid": "c", "status": "verified", "steps": {"7": "pass"}},
            "steps keys",
        ),
        ({"kind": "verdict", "cid": "c", "status": "verified", "steps": {"1": 1}}, "step 1 must"),
        (
            {"kind": "verdict", "cid": "c", "status": "verified", "steps": {"4": "infeasible: "}},
            "step 4",
        ),
        (
            {"kind": "verdict", "cid": "c", "status": "verified", "steps": {"2": "ok"}},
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
    assert first["cid"] == ledger.candidate_id("security", "src/app.py:4-4", "sql-injection")
    assert _candidate(runs, location="src/app.py:4-4")["cid"] == first["cid"]
    assert _candidate(runs, **{"class": "ssrf"})["cid"] != first["cid"]
    assert _candidate(runs, lens="errors")["cid"] != first["cid"]


def test_candidate_id_refuses_a_location_with_no_line():
    with pytest.raises(ledger.LedgerError, match="path:LINE"):
        ledger.candidate_id("security", "src/app.py", "sql-injection")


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
        _verdict(runs, cid, run="r2", status="unverified")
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


# ── query and summary ────────────────────────────────────────────────────────
def test_query_filters_by_kind_status_and_overlapping_range(tmp_path):
    _, runs = _repo(tmp_path)
    ledger.append(runs, "r1", {"kind": "intent", "location": "src/app.py:1-2", "scope": "auth"})
    cid = _candidate(runs)["cid"]
    _verdict(runs, cid, status="verified", evidence=["src/app.py:4"])
    assert [e["kind"] for e in ledger.query(runs, "r1")] == ["intent", "candidate", "verdict"]
    assert [e["kind"] for e in ledger.query(runs, "r1", kind="intent")] == ["intent"]
    assert [e["kind"] for e in ledger.query(runs, "r1", status="verified")] == ["verdict"]
    assert ledger.query(runs, "r1", status="refuted") == []
    near = ledger.query(runs, "r1", overlapping="src/app.py:2-3")
    assert [e["kind"] for e in near] == ["intent"]
    assert ledger.query(runs, "r1", overlapping="src/other.py:4") == []
    with pytest.raises(ledger.LedgerError, match="overlapping must be"):
        ledger.query(runs, "r1", overlapping="src/app.py")


def test_query_reports_whether_each_recorded_read_still_holds(tmp_path):
    repo, runs = _repo(tmp_path)
    ledger.append(runs, "r1", {"kind": "intent", "location": "src/app.py:1", "scope": "auth"})
    cid = _candidate(runs)["cid"]
    _verdict(runs, cid, status="unverified", evidence=["src/gone.py:1"])
    states = [e["anchor_state"] for e in ledger.query(runs, "r1", repo=repo)]
    assert states == ["unchanged", "unchanged", "unfingerprinted"]
    (repo / "src" / "app.py").write_text(SOURCE.replace("run(q)", "run(clean(q))"), "utf-8")
    states = [e["anchor_state"] for e in ledger.query(runs, "r1", repo=repo)]
    assert states == ["unchanged", "changed", "unfingerprinted"]


def test_query_refuses_an_entry_whose_anchor_was_corrupted(tmp_path):
    _, runs = _repo(tmp_path)
    runs.mkdir(parents=True)
    (runs / "r1.jsonl").write_text('{"kind": "intent", "location": "nowhere"}\n', "utf-8")
    with pytest.raises(ledger.LedgerError, match="malformed anchor"):
        ledger.query(runs, "r1")


def test_summary_counts_the_latest_verdict_and_lists_open_hypotheses(tmp_path):
    _, runs = _repo(tmp_path)
    ledger.append(runs, "r1", {"kind": "intent", "location": "src/app.py:1", "scope": "auth"})
    judged = _candidate(runs, tier="V2")["cid"]
    _verdict(runs, judged, status="unverified")
    _verdict(runs, judged, status="verified", evidence=["src/app.py:4"])
    open_cid = _candidate(runs, lens="errors", tier="V1", location="src/app.py:3")["cid"]
    with (runs / "r1.jsonl").open("a", encoding="utf-8") as f:
        f.write('{"kind": "candidate", "cid": "hand", "tier": "V9"}\n')
    report = ledger.summary(runs, "r1")
    assert report["entries"] == 6
    assert report["by_kind"] == {"intent": 1, "candidate": 3, "verdict": 2}
    assert report["by_tier"] == {"V1": 1, "V2": 1, "V3": 0}
    assert report["by_status"] == {"verified": 1, "refuted": 0, "unverified": 0}
    hypotheses = {h["cid"]: h for h in report["open_hypotheses"]}
    assert set(hypotheses) == {open_cid, "hand"}
    assert hypotheses[open_cid]["lens"] == "errors"
    assert hypotheses[open_cid]["tier"] == "V1"
    assert hypotheses["hand"]["tier"] is None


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
    verdict = {"kind": "verdict", "cid": cid, "status": "unverified"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(verdict)))
    assert _cli(capsys, "append", "r1", "--root", str(runs), "--entry", "-")[0] == 0
    code, out, _ = _cli(capsys, "query", "r1", "--root", str(runs), "--kind", "verdict")
    assert code == 0
    assert [e["status"] for e in json.loads(out)] == ["unverified"]
    code, out, _ = _cli(
        capsys, "query", "r1", "--root", str(runs), "--status", "unverified", "--overlapping", "x:1"
    )
    assert (code, json.loads(out)) == (0, [])
    code, out, _ = _cli(capsys, "summary", "r1", "--root", str(runs))
    assert code == 0
    assert json.loads(out)["by_status"]["unverified"] == 1


@pytest.mark.usefixtures("json_on_a_small_stack")
def test_an_entry_nested_too_deep_is_a_usage_error(tmp_path, capsys):
    _, runs = _repo(tmp_path)
    deep = "[" * 1_000 + "]" * 1_000
    code, out, err = _cli(capsys, "append", "r1", "--root", str(runs), "--entry", deep)
    assert (code, out) == (2, "")
    assert "--entry must be a JSON object" in err


def test_the_cli_exit_codes(tmp_path, capsys):
    _, runs = _repo(tmp_path)
    code, out, err = _cli(capsys, "append", "r1", "--root", str(runs), "--entry", "{oops")
    assert (code, out) == (2, "")
    assert "--entry must be a JSON object" in err
    refused = json.dumps({"kind": "verdict", "cid": "c", "status": "unverified"})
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


def test_the_module_runs_as_a_script(tmp_path, capsys, monkeypatch):
    _, runs = _repo(tmp_path)
    monkeypatch.setattr(sys, "argv", ["ledger.py", "summary", "r1", "--root", str(runs)])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(_TOOL), run_name="__main__")
    assert exc.value.code == 1
    assert "no run ledger" in capsys.readouterr().err
