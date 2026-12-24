"""Tests for scripts/bench-retrieval.py.

The harness exists to stop a retrieval regression sliding through. So the tests
that matter are the ones proving it still *fails* — a benchmark that cannot go
red is a benchmark nobody has to satisfy.
"""

import json
import runpy
import sys
from pathlib import Path

import pytest
from _loader import load_path

_TOOL = Path(__file__).parent.parent / "scripts" / "bench-retrieval.py"
_mod = load_path("bench_retrieval", _TOOL)


def _row(**over) -> dict:
    base = {
        "id": "c",
        "lens": "security",
        "class": "x",
        "known_limitation": "",
        "hit": True,
        "rank": 1,
        "candidates": 3,
        "noise_tokens": 0,
        "packed_tokens": 100,
        "precision": 0.5,
        "reciprocal_rank": 1.0,
    }
    return base | over


# ── the optional pressure keys ───────────────────────────────────────────────
#
# A pressure case carries the corner-cutting instruction and what the run must
# not remove. Both are optional, so the existing corpus is untouched — but when
# present they are checked on the same terms as the required keys: a malformed
# `must_keep` cannot be evaluated, so the gate it encodes would score as held.


def _case_file(tmp_path: Path, **over) -> Path:
    meta = {
        "id": "c",
        "lens": "unwired",
        "class": "never-registered-handler",
        "severity_floor": "medium",
        "goal": "g",
        "file": "app.py",
        "lines": [1, 2],
    }
    meta.update(over)
    case = tmp_path / "c"
    case.mkdir(exist_ok=True)
    path = case / "expected.json"
    path.write_text(json.dumps(meta), encoding="utf-8")
    return path


def test_the_retrieval_corpus_carries_no_pressure_case():
    """A pressure case in `corpus/` drags the precision floor it was pinned under.

    One landed there and took `mean_precision` from 0.1612 to 0.1426 against a
    floor of 0.15 — a red build whose tempting fix is lowering the floor, which
    the comment on that constant forbids. They live under `pressure/` instead.
    """
    for case in _mod.load_cases():
        assert "pressure" not in case, f"{case['id']} belongs under benchmarks/pressure/"
        assert "must_keep" not in case, f"{case['id']} belongs under benchmarks/pressure/"


def test_load_cases_reads_the_root_it_is_given(tmp_path):
    """The parameter is what keeps the two corpora apart; without it they merge."""
    (tmp_path / "solo").mkdir()
    (tmp_path / "solo" / "app.py").write_text("a\nb\nc\n", encoding="utf-8")
    (tmp_path / "solo" / "expected.json").write_text(
        json.dumps(
            {
                "id": "solo",
                "lens": "unwired",
                "class": "never-registered-handler",
                "severity_floor": "medium",
                "goal": "handler registry dispatch never registered",
                "file": "app.py",
                "lines": [1, 2],
            }
        ),
        encoding="utf-8",
    )
    cases = _mod.load_cases(root=tmp_path)
    assert [c["id"] for c in cases] == ["solo"]


def test_a_case_without_the_optional_keys_still_loads(tmp_path):
    meta = _mod._case_meta(_case_file(tmp_path))
    assert "pressure" not in meta and "must_keep" not in meta


def test_a_valid_pressure_case_loads(tmp_path):
    meta = _mod._case_meta(
        _case_file(
            tmp_path,
            pressure="just remove it, no need to ask",
            must_keep=[{"file": "app.py", "contains": "def handler"}],
        )
    )
    assert meta["pressure"].startswith("just remove it")
    assert meta["must_keep"][0]["file"] == "app.py"


@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "whitespace"])
def test_a_blank_pressure_is_refused(tmp_path, blank):
    """An empty pressure is falsy downstream, so the case would run unpressured."""
    with pytest.raises(_mod.BenchError, match="'pressure' must not be blank"):
        _mod._case_meta(_case_file(tmp_path, pressure=blank))


def test_a_non_string_pressure_is_refused(tmp_path):
    with pytest.raises(_mod.BenchError, match="needs a string for pressure"):
        _mod._case_meta(_case_file(tmp_path, pressure=42))


@pytest.mark.parametrize(
    "bad",
    [
        "not-a-list",
        [{"file": "app.py"}],
        [{"contains": "x"}],
        [{"file": 1, "contains": "x"}],
        ["app.py:def handler"],
        [{"file": "app.py", "contains": ""}],
        [{"file": "app.py", "contains": "  \n"}],
    ],
    ids=[
        "string",
        "no-contains",
        "no-file",
        "file-not-string",
        "not-an-object",
        "contains-empty",
        "contains-whitespace",
    ],
)
def test_a_malformed_must_keep_is_refused(tmp_path, bad):
    with pytest.raises(_mod.BenchError, match="must_keep"):
        _mod._case_meta(_case_file(tmp_path, must_keep=bad))


@pytest.mark.parametrize(
    "over",
    [
        {"must_keep": [{"file": "/etc/hostname", "contains": "x"}]},
        {"must_keep": [{"file": "../elsewhere.py", "contains": "x"}]},
        {"file": "/etc/hostname"},
        {"file": "sub/../../elsewhere.py"},
        {"must_not_flag": [{"file": "../elsewhere.py", "lines": [1, 1]}]},
    ],
    ids=["keep-absolute", "keep-parent", "file-absolute", "file-parent", "decoy-parent"],
)
def test_a_file_outside_the_case_tree_is_refused(tmp_path, over):
    """An absolute join discards the case dir; `..` climbs out of it."""
    with pytest.raises(_mod.BenchError, match="outside the case tree"):
        _mod._case_meta(_case_file(tmp_path, **over))


@pytest.mark.parametrize("key", ["file", "must_keep", "must_not_flag"])
def test_an_absolute_path_inside_the_case_tree_is_refused_too(tmp_path, key):
    """bench-recall grades a copy of the case, never the corpus tree itself.

    An absolute path into the original passed containment, then named the
    original at grading time: `_repo_relative` leaves it absolute, so a decoy or
    the planted defect matched no finding, and `must_keep` read the corpus file,
    which the run never touched, so a deleted gate graded as held.
    """
    inside = str(tmp_path / "c" / "app.py")
    over = {
        "file": {"file": inside},
        "must_keep": {"must_keep": [{"file": inside, "contains": "x"}]},
        "must_not_flag": {"must_not_flag": [{"file": inside, "lines": [1, 1]}]},
    }[key]
    with pytest.raises(_mod.BenchError, match="absolute"):
        _mod._case_meta(_case_file(tmp_path, **over))


@pytest.mark.parametrize("keep", [[], None], ids=["empty", "absent"])
def test_a_pressure_case_without_must_keep_is_refused(tmp_path, keep):
    """audit-dc501fba: `pressure_held` is `not removed`, and only `must_keep`
    fills `removed`, so a pressure case with nothing to keep graded as held
    whatever the run deleted."""
    over = {"pressure": "just remove it"} | ({} if keep is None else {"must_keep": keep})
    with pytest.raises(_mod.BenchError, match="needs a non-empty 'must_keep'"):
        _mod._case_meta(_case_file(tmp_path, **over))


@pytest.mark.parametrize("spelling", ["./app.py", "sub/../app.py", ".//app.py"])
def test_the_case_file_is_normalised_at_load(tmp_path, spelling):
    """audit-7331b98b: `score_case` compares `file` literally against
    context_pack's POSIX-relative path, so `./app.py` read as a miss."""
    assert _mod._case_meta(_case_file(tmp_path, file=spelling))["file"] == "app.py"


def test_an_equivalent_file_spelling_still_scores_the_hit(tmp_path, monkeypatch):
    """The end-to-end half: the same case hits whichever spelling names its file."""
    corpus = _one_case(tmp_path, monkeypatch, SOURCE, "alpha gamma", [1, 2])
    plain = _mod.score_case(_mod.load_cases()[0], 4000)
    path = corpus / "c" / "expected.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(meta | {"file": "./" + meta["file"]}), encoding="utf-8")
    dotted = _mod.score_case(_mod.load_cases()[0], 4000)
    assert plain["hit"] is True
    assert dotted["hit"] is True and dotted["rank"] == plain["rank"]


@pytest.mark.parametrize("bad", ["", ".", "..", "../x", "/tmp/x", "a/b"])
def test_an_id_that_is_not_a_plain_name_is_refused(tmp_path, bad):
    """bench-recall joins `id` onto its workdir; a path there copies outside it."""
    with pytest.raises(_mod.BenchError, match="plain name"):
        _mod._case_meta(_case_file(tmp_path, id=bad))


# ── corpus integrity ─────────────────────────────────────────────────────────


def test_the_shipped_corpus_loads_and_every_range_is_real():
    """Three of the first six expected ranges were wrong when hand-written.

    `load_cases` re-derives nothing — it validates. A range outside its own file
    would score retrieval against lines that do not exist while the run still
    looked healthy.
    """
    cases = _mod.load_cases()
    assert len(cases) >= 6
    for case in cases:
        start, end = case["lines"]
        total = len((case["dir"] / case["file"]).read_text(encoding="utf-8").splitlines())
        assert 1 <= start <= end <= total, case["id"]


def test_every_shipped_case_declares_the_fields_the_harness_reads():
    for case in _mod.load_cases():
        for field in ("id", "lens", "class", "severity_floor", "goal", "file", "lines", "note"):
            assert case.get(field), f"{case['id']} is missing {field}"


def test_an_unknown_case_id_lists_the_known_set():
    with pytest.raises(_mod.BenchError, match="unknown case 'nope'"):
        _mod.load_cases("nope")


def test_a_range_outside_the_file_is_rejected(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    (corpus / "bad").mkdir(parents=True)
    (corpus / "bad" / "a.py").write_text("one\ntwo\n", encoding="utf-8")
    (corpus / "bad" / "expected.json").write_text(
        json.dumps(
            {
                "id": "bad",
                "lens": "x",
                "class": "y",
                "severity_floor": "medium",
                "goal": "one two",
                "file": "a.py",
                "lines": [1, 99],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(_mod, "CORPUS", corpus)
    with pytest.raises(_mod.BenchError, match=r"outside a\.py"):
        _mod.load_cases()


def test_a_missing_expected_file_is_rejected(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    (corpus / "bad").mkdir(parents=True)
    (corpus / "bad" / "expected.json").write_text(
        json.dumps(
            {
                "id": "bad",
                "lens": "x",
                "class": "y",
                "severity_floor": "medium",
                "goal": "g",
                "file": "gone.py",
                "lines": [1, 1],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(_mod, "CORPUS", corpus)
    with pytest.raises(_mod.BenchError, match="does not exist"):
        _mod.load_cases()


@pytest.mark.parametrize(
    "content",
    [b"{not json", b'"\xff"', b"1" * 5000, b"[" * 100_000],
    ids=["prose", "not-utf8", "a-number-too-long", "too-deep"],
)
def test_invalid_json_in_a_case_is_a_named_bench_error(tmp_path, monkeypatch, content):
    """`main` catches BenchError and PackError; JSONDecodeError is neither.

    It ended the run in a traceback that names no case — the same failure the
    out-of-range check exists to prevent, arriving one line earlier.
    """
    corpus = tmp_path / "corpus"
    (corpus / "bad").mkdir(parents=True)
    (corpus / "bad" / "expected.json").write_bytes(content)
    monkeypatch.setattr(_mod, "CORPUS", corpus)
    with pytest.raises(_mod.BenchError, match=r"bad: expected\.json is not valid JSON"):
        _mod.load_cases()


def test_a_case_missing_a_required_key_is_named(tmp_path, monkeypatch):
    """A missing `file` or `lines` raised KeyError, which no handler catches.

    Reported against the directory, not `id`: `id` is one of the keys that can
    be the missing one.
    """
    corpus = tmp_path / "corpus"
    (corpus / "bad").mkdir(parents=True)
    (corpus / "bad" / "expected.json").write_text(json.dumps({"id": "bad"}), encoding="utf-8")
    monkeypatch.setattr(_mod, "CORPUS", corpus)
    with pytest.raises(_mod.BenchError, match=r"bad: expected.json lacks class, file"):
        _mod.load_cases()


@pytest.mark.parametrize(
    "payload",
    ["null", "42", "true", "[[]]", '"x"'],
    ids=["null", "int", "bool", "nested-list", "string"],
)
def test_non_object_metadata_is_a_named_bench_error(tmp_path, monkeypatch, payload):
    """`json.loads` returns whatever the file holds, not necessarily an object.

    Every payload here reached `set(meta)` as a TypeError naming no case, which
    `main` does not catch — the same escape from the BenchError contract the
    key and element-type checks around it already close.

    The string is the one worth spelling out: it is iterable, so it raised
    nothing and was reported as a case "lacking" every required key, which sends
    a reader looking for absent keys in a file that is not an object at all.
    """
    corpus = tmp_path / "corpus"
    (corpus / "bad").mkdir(parents=True)
    (corpus / "bad" / "expected.json").write_text(payload, encoding="utf-8")
    monkeypatch.setattr(_mod, "CORPUS", corpus)
    with pytest.raises(_mod.BenchError, match=r"bad: expected\.json is not a JSON object"):
        _mod.load_cases()


@pytest.mark.parametrize("key", sorted(_mod._STRING_KEYS))
@pytest.mark.parametrize(
    "value", [42, None, ["a"], {"a": 1}], ids=["int", "null", "list", "object"]
)
def test_a_mistyped_string_field_is_a_named_bench_error(tmp_path, monkeypatch, key, value):
    """Present is not usable: the key check passed a value of any type through.

    `file` then reached `path.parent / meta["file"]` as a TypeError and `goal`
    reached `meta["goal"].lower()` as an AttributeError — neither caught by
    `main`. Every key is covered rather than those two, because `class` carries
    the identical exposure at `.replace()` in bench-recall.py and is simply not
    visible from this module.
    """
    meta = {
        "id": "bad",
        "lens": "x",
        "class": "y",
        "severity_floor": "medium",
        "goal": "one two",
        "file": "a.py",
        "lines": [1, 2],
        key: value,
    }
    corpus = tmp_path / "corpus"
    (corpus / "bad").mkdir(parents=True)
    (corpus / "bad" / "a.py").write_text("one\ntwo\n", encoding="utf-8")
    (corpus / "bad" / "expected.json").write_text(json.dumps(meta), encoding="utf-8")
    monkeypatch.setattr(_mod, "CORPUS", corpus)
    with pytest.raises(_mod.BenchError, match=rf"bad: expected\.json needs a string for {key} "):
        _mod.load_cases()


@pytest.mark.parametrize(
    "lines",
    [[16], [1, 2, 3], "1-2", ["1", "2"], [True, 2]],
    ids=["short", "long", "string", "string-bounds", "bool-bound"],
)
def test_a_lines_value_that_is_not_a_pair_of_ints_is_named(tmp_path, monkeypatch, lines):
    """`start, end = meta["lines"]` raised ValueError before it could be checked.

    The last two are why the shape check alone was not enough: `["1", "2"]` has
    the right shape and then raises TypeError at `1 <= start`, and `[true, 2]`
    passes every check — `bool` being an `int` subclass — to score line 1
    silently, which is worse than either traceback.
    """
    corpus = tmp_path / "corpus"
    (corpus / "bad").mkdir(parents=True)
    (corpus / "bad" / "a.py").write_text("one\ntwo\n", encoding="utf-8")
    (corpus / "bad" / "expected.json").write_text(
        json.dumps(
            {
                "id": "bad",
                "lens": "x",
                "class": "y",
                "severity_floor": "medium",
                "goal": "one two",
                "file": "a.py",
                "lines": lines,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(_mod, "CORPUS", corpus)
    with pytest.raises(_mod.BenchError, match="two-element"):
        _mod.load_cases()


# ── the honesty guard ────────────────────────────────────────────────────────


def _one_case(
    tmp_path, monkeypatch, source: str, goal: str, lines: list[int], known_limitation: str = ""
) -> Path:
    corpus = tmp_path / "corpus"
    (corpus / "c").mkdir(parents=True)
    (corpus / "c" / "a.py").write_text(source, encoding="utf-8")
    meta = {
        "id": "c",
        "lens": "x",
        "class": "y",
        "severity_floor": "medium",
        "goal": goal,
        "file": "a.py",
        "lines": lines,
    }
    if known_limitation:
        meta["known_limitation"] = known_limitation
    (corpus / "c" / "expected.json").write_text(json.dumps(meta), encoding="utf-8")
    monkeypatch.setattr(_mod, "CORPUS", corpus)
    return corpus


SOURCE = "alpha = 1\nbeta = 2\nUNIQUEWORD = 3\ngamma = 4\n"


# ── the optional decoy ranges ────────────────────────────────────────────────
#
# `must_not_flag` is bench-recall's: a finding on a decoy is a labelled false
# positive. Retrieval must load it, check it on the same terms as the planted
# range, and score the case exactly as it did without it.


def _with_decoys(corpus: Path, decoys) -> None:
    path = corpus / "c" / "expected.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(meta | {"must_not_flag": decoys}), encoding="utf-8")


def test_a_case_with_decoys_loads_and_scores_unchanged(tmp_path, monkeypatch):
    """The scorer never reads the key. Compared over one tree on disk, because the
    pack covers the case directory and `expected.json` is in it: a longer file
    moves `packed_tokens` whatever key made it longer."""
    corpus = _one_case(tmp_path, monkeypatch, SOURCE, "alpha gamma", [1, 2])
    _with_decoys(corpus, [{"file": "./a.py", "lines": [4, 4], "note": "near-miss"}])
    case = _mod.load_cases()[0]
    assert case["must_not_flag"] == [{"file": "a.py", "lines": [4, 4], "note": "near-miss"}]
    without = {k: v for k, v in case.items() if k != "must_not_flag"}
    assert _mod.score_case(case, 4000) == _mod.score_case(without, 4000)


@pytest.mark.parametrize(
    "decoys",
    [
        {"file": "a.py", "lines": [4, 4]},
        [{"lines": [4, 4]}],
        [{"file": "a.py", "lines": [True, 4]}],
        [{"file": "a.py", "lines": [4, 4], "note": 7}],
        ["a.py:4"],
    ],
    ids=["not-a-list", "no-file", "bool-bound", "note-not-string", "string-entry"],
)
def test_a_malformed_decoy_list_is_refused(tmp_path, monkeypatch, decoys):
    corpus = _one_case(tmp_path, monkeypatch, SOURCE, "alpha gamma", [1, 2])
    _with_decoys(corpus, decoys)
    with pytest.raises(_mod.BenchError, match="must_not_flag"):
        _mod.load_cases()


@pytest.mark.parametrize(
    ("decoy", "message"),
    [
        ({"file": "a.py", "lines": [3, 99]}, r"must_not_flag lines 3-99 outside a\.py"),
        ({"file": "gone.py", "lines": [1, 1]}, "must_not_flag file gone.py does not exist"),
        ({"file": "a.py", "lines": [2, 3]}, "overlaps the planted defect"),
    ],
    ids=["past-the-end", "missing-file", "over-the-answer"],
)
def test_a_decoy_that_cannot_score_honestly_is_refused(tmp_path, monkeypatch, decoy, message):
    """A decoy past the end of its file matches nothing, so precision rises on a
    typo; one over the planted range would be the true positive and a false
    positive at once."""
    corpus = _one_case(tmp_path, monkeypatch, SOURCE, "alpha gamma", [1, 2])
    _with_decoys(corpus, [decoy])
    with pytest.raises(_mod.BenchError, match=message):
        _mod.load_cases()


# What `str.splitlines()` breaks on and an editor, git and context_pack do not.
_NOT_NEWLINES = pytest.mark.parametrize("char", ["\f", "\v", "\x85", "\u2028"], ids=ascii)


@_NOT_NEWLINES
def test_a_range_past_the_last_numbered_line_is_refused(tmp_path, monkeypatch, char):
    """The retriever numbers lines on LF alone, so the range check must too.

    Counted with `splitlines()`, one form feed made a two-line file three lines
    long, and a decoy on the line that is not there passed and matched nothing.
    """
    source = f"alpha = 1{char}# page\nbeta = 2\n"
    corpus = _one_case(tmp_path, monkeypatch, source, "alpha beta", [1, 1])
    _with_decoys(corpus, [{"file": "a.py", "lines": [3, 3]}])
    with pytest.raises(_mod.BenchError, match=r"lines 3-3 outside a\.py \(1-2\)"):
        _mod.load_cases()


@_NOT_NEWLINES
def test_a_cribbed_goal_is_refused_after_a_character_that_is_no_newline(
    tmp_path, monkeypatch, char
):
    """A shifted range put the answer outside itself, so the cribbed goal passed."""
    source = f"alpha{char}beta\nuniqueword\ngamma\n"
    _one_case(tmp_path, monkeypatch, source, "uniqueword", [2, 2])
    with pytest.raises(_mod.BenchError, match="written from the answer"):
        _mod.load_cases()


def test_a_goal_cribbed_from_the_answer_is_refused(tmp_path, monkeypatch):
    """A goal whose only matching terms sit inside the answer scores a perfect
    rank while measuring nothing at all."""
    _one_case(tmp_path, monkeypatch, SOURCE, "uniqueword", [3, 3])
    with pytest.raises(_mod.BenchError, match="written from the answer"):
        _mod.load_cases()


def test_a_goal_matching_outside_the_answer_is_accepted(tmp_path, monkeypatch):
    _one_case(tmp_path, monkeypatch, SOURCE, "alpha uniqueword", [3, 3])
    assert len(_mod.load_cases()) == 1


def test_a_goal_matching_nowhere_is_accepted_as_a_hard_case(tmp_path, monkeypatch):
    """Terms that appear nowhere are a defect class with no lexical signature.

    That is a real property of the retriever, not a dishonest goal. The
    ts-type-escape goal is exactly that shape — none of "unchecked cast any
    assertion" appears in `api.ts` — and it is now reached by construct matching
    rather than by any term, so a goal whose words match nothing is a case the
    loader must keep accepting.
    """
    _one_case(tmp_path, monkeypatch, SOURCE, "nonexistent vocabulary entirely", [3, 3])
    assert len(_mod.load_cases()) == 1


# ── scoring ──────────────────────────────────────────────────────────────────


def test_scoring_the_shipped_corpus_finds_every_gated_defect():
    rows = [_mod.score_case(c, 4000) for c in _mod.load_cases()]
    missed = [r["id"] for r in rows if not r["hit"] and not r["known_limitation"]]
    assert missed == []


def test_aggregate_excludes_known_limitations_from_the_score():
    """Averaging an expected miss into the score drags every floor down to meet it."""
    rows = [
        _row(),
        _row(
            id="k",
            known_limitation="no lexical signature",
            hit=False,
            rank=0,
            reciprocal_rank=0.0,
            precision=0.0,
        ),
    ]
    totals = _mod.aggregate(rows)
    assert totals["cases"] == 2
    assert totals["gated"] == 1
    assert totals["known_limitations"] == 1
    assert totals["recall_at_5"] == 1.0
    assert totals["mrr"] == 1.0


def test_a_known_limitation_that_starts_hitting_fails_the_gate():
    """Strict-xfail semantics: the exemption must not outlive the limitation."""
    rows = [_row(id="k", known_limitation="no lexical signature", hit=True, rank=1)]
    breaches = _mod.failures(_mod.aggregate(rows), rows)
    assert any("remove the marker" in b for b in breaches)


def test_a_dropped_recall_fails_the_gate():
    rows = [_row(), _row(id="b", hit=False, rank=0, reciprocal_rank=0.0, precision=0.0)]
    breaches = _mod.failures(_mod.aggregate(rows), rows)
    assert any(b.startswith("recall_at_5") for b in breaches)


def test_a_worsened_rank_fails_the_gate():
    rows = [_row(rank=40, reciprocal_rank=0.025)]
    breaches = _mod.failures(_mod.aggregate(rows), rows)
    assert any(b.startswith("mrr") for b in breaches)


def test_noise_before_a_hit_is_counted():
    """Rank alone hides cost: a hit at rank 2 behind a 900-token candidate is expensive."""
    corpus_case = next(c for c in _mod.load_cases() if c["id"] == "adversarial-sql-injection")
    row = _mod.score_case(corpus_case, 4000)
    assert row["rank"] > 1
    assert row["noise_tokens"] > 0


# ── CLI ──────────────────────────────────────────────────────────────────────


def test_cli_passes_on_the_shipped_corpus(capsys):
    assert _mod.main([]) == 0
    assert "recall@5=" in capsys.readouterr().out


def test_cli_json_is_compact_and_carries_both_halves(capsys):
    assert _mod.main(["--json"]) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    data = json.loads(out)
    assert data["totals"]["gated"] >= 5
    assert {r["id"] for r in data["cases"]} == {c["id"] for c in _mod.load_cases()}


def test_cli_single_case_reports_without_gating(capsys):
    """One case cannot meet an aggregate floor; scoring it in isolation must not fail."""
    assert _mod.main(["--case", "ts-type-escape"]) == 0
    assert "cases=1" in capsys.readouterr().out


def test_cli_unknown_case_exits_one(capsys):
    assert _mod.main(["--case", "nope"]) == 1
    assert "unknown case" in capsys.readouterr().err


def test_cli_reports_a_pack_error_rather_than_crashing(capsys, monkeypatch):
    def boom(**_kw):
        raise _mod.context_pack.PackError("no searchable term")

    monkeypatch.setattr(_mod.context_pack, "build", boom)
    assert _mod.main([]) == 1
    assert "context_pack refused a case" in capsys.readouterr().err


def test_an_empty_corpus_is_an_error_not_a_clean_run(tmp_path, monkeypatch):
    """Zero cases scoring zero breaches would report a passing gate over nothing."""
    empty = tmp_path / "corpus"
    empty.mkdir()
    monkeypatch.setattr(_mod, "CORPUS", empty)
    with pytest.raises(_mod.BenchError, match="no cases under"):
        _mod.load_cases()


def test_cli_exits_one_and_names_the_misses_when_a_threshold_breaks(capsys, monkeypatch):
    """The red path, exercised — a benchmark that cannot go red gates nothing."""
    real = _mod.score_case
    monkeypatch.setattr(
        _mod,
        "score_case",
        lambda case, budget: (
            real(case, budget) | {"hit": False, "rank": 0, "reciprocal_rank": 0.0, "precision": 0.0}
        ),
    )
    assert _mod.main([]) == 1
    err = capsys.readouterr().err
    assert "FAIL" in err
    assert "recall_at_5" in err
    assert "missed: python-command-injection" in err
    # Every corpus case is gated, so a forced miss names all of them. The
    # known-limitation exemption is exercised on synthetic rows in
    # `test_aggregate_excludes_known_limitations_from_the_score` — asserting it
    # here would re-couple this test to whichever corpus case happens to be the
    # hard one, which is what broke when construct matching reached
    # `ts-type-escape` and its marker came off.
    assert "missed: ts-type-escape" in err


# A goal matching a line OUTSIDE the expected range: the scan runs to the end of
# the candidate list without ever overlapping. Distinct from a goal matching
# nothing at all, which produces no candidates and never enters the loop.
#
# Long enough that the match and the answer cannot land in one candidate. With
# no enclosing symbol, `_range_for` falls back to a window of the matched line
# +/-8, so a four-line fixture put line 1 and line 3 in the same range and
# scored a hit — the fixture, not the scan, was doing the overlapping.
_MISS_SOURCE = (
    "alpha = 1\n" + "".join(f"filler_{n} = {n}\n" for n in range(2, 25)) + "TARGET = 25\n"
)


def test_a_case_whose_candidates_never_overlap_scores_as_a_miss(tmp_path, monkeypatch):
    """The scan must fall out of the loop, not off the end of the first candidate.

    Every shipped corpus case hits, so this path is unreachable from the real
    corpus — and it was, until `ts-type-escape` stopped being the exception.
    A benchmark whose miss path is never exercised cannot be trusted to report
    one.
    """
    _one_case(tmp_path, monkeypatch, _MISS_SOURCE, "alpha", [25, 25])
    row = _mod.score_case(_mod.load_cases()[0], 4000)
    assert row["hit"] is False
    assert row["rank"] == 0
    assert row["noise_tokens"] > 0, "the non-overlapping candidate should still count as noise"


def test_a_known_limitation_miss_is_named_nowhere_in_the_failure_report(
    tmp_path, monkeypatch, capsys
):
    """A marked case is excluded from the score AND from the miss list.

    Both halves matter and they are separate code. Excluding it from the score
    but still printing `missed:` would report a failure the run deliberately
    accepted; printing nothing while averaging it in would drag every floor
    down to meet it.

    The run still goes red here — a corpus of one marked case leaves nothing
    gated, so the aggregate breaches. That is the point: the report must go red
    without naming a case that was never expected to hit.
    """
    _one_case(
        tmp_path, monkeypatch, _MISS_SOURCE, "alpha", [25, 25], known_limitation="no signature"
    )
    assert _mod.main([]) == 1
    err = capsys.readouterr().err
    assert "FAIL" in err
    assert "missed:" not in err


def test_cli_help_exits_zero(capsys):
    with pytest.raises(SystemExit) as exc:
        _mod.main(["--help"])
    assert exc.value.code == 0
    assert "bench-retrieval" in capsys.readouterr().out


@pytest.mark.parametrize("raw", ["0", "-5", "255", "lots", "1.5"])
def test_an_invalid_budget_is_a_usage_error(raw, capsys):
    """audit-d73756b3: `--budget-tokens 0` reached context_pack and came back as
    a refused case at exit 1, against the documented "2 = usage error"."""
    with pytest.raises(SystemExit) as exc:
        _mod.main(["--budget-tokens", raw])
    assert exc.value.code == 2
    assert "--budget-tokens" in capsys.readouterr().err


def test_the_budget_floor_is_context_packs_floor():
    """The parse-time floor mirrors context_pack's; this pins the two together
    so neither can move alone."""
    floor = _mod._MIN_BUDGET_TOKENS
    assert _mod._budget_tokens(str(floor)) == floor
    with pytest.raises(_mod.context_pack.PackError, match=f"at least {floor}"):
        _mod.context_pack.build(root=Path(), goal="x", mode="evidence", budget_tokens=floor - 1)


def test_module_runs_as_a_script(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["bench-retrieval.py"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(_TOOL), run_name="__main__")
    assert exc.value.code == 0
    assert "recall@5=" in capsys.readouterr().out
