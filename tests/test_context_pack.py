"""Tests for skills/nitpicker/scripts/context_pack.py.

The property under test throughout is the one the module exists for: a pack
answers with coordinates and reasons, never with file bodies, and it says what
it left out. A test that only checked "returns something" would pass on a pack
that silently dropped the whole repository — the exact failure `omitted` exists
to make visible.
"""

import json
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "skills" / "nitpicker" / "scripts"))
import context_pack as cp


def _repo(tmp_path: Path, files: dict[str, str], commit: bool = True) -> Path:
    """A real git repository containing `files`, committed unless told otherwise.

    Real git rather than a stub: `_git`, `_tracked_files` and `_diff` all parse
    git's actual output, and a stub would pin this suite to the output shape
    assumed on the day it was written rather than the one git produces.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    for name, body in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=tmp_path, check=True)
    # Pin the two global settings that can break a fixture commit on a
    # contributor's machine and nowhere else: `commit.gpgsign=true` with no key
    # available fails `check=True` and takes most of this module with it, and a
    # global `core.hooksPath` would run that machine's hooks inside every
    # throwaway repository here.
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "core.hooksPath", "/dev/null"], cwd=tmp_path, check=True)
    if commit:
        subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path, check=True)
    return tmp_path


PY = '''\
"""Module docstring."""


def outer(x):
    """Doc."""
    return subprocess_call(x)


class Thing:
    def method(self):
        return 1
'''

JS = """\
export function alpha(a) {
  return a;
}

class Beta {
}
"""


# ── estimate / helpers ───────────────────────────────────────────────────────


def test_estimate_tokens_rounds_up_so_a_short_string_never_costs_zero():
    assert cp.estimate_tokens("") == 0
    assert cp.estimate_tokens("a") == 1
    assert cp.estimate_tokens("abcd") == 1
    assert cp.estimate_tokens("abcde") == 2


def test_language_falls_back_to_the_bare_suffix_rather_than_dropping_the_file():
    assert cp._language(Path("a.py")) == "python"
    assert cp._language(Path("a.PY")) == "python"
    assert cp._language(Path("a.zzz")) == "zzz"
    assert cp._language(Path("Makefile")) == "none"


def test_read_returns_none_for_a_binary_file_instead_of_raising(tmp_path):
    blob = tmp_path / "b.bin"
    blob.write_bytes(b"\xff\xfe\x00\x01")
    assert cp._read(blob, tmp_path) == (None, False)
    assert cp._read(tmp_path / "missing", tmp_path) == (None, False)
    undecodable = tmp_path / "u.txt"
    undecodable.write_bytes(b"\xff\xfe no nul here")
    assert cp._read(undecodable, tmp_path) == (None, False)


def test_read_refuses_an_oversize_file_by_stat_without_reading_it(tmp_path, monkeypatch):
    """perf-379e4ae8: a large asset was read whole before being discarded.

    The file is sparse, so the test costs no disk; `open` is made to fail, so
    a pass proves the refusal came from `stat` and not from a read.
    """
    big = tmp_path / "weights.bin"
    with big.open("wb") as handle:
        handle.truncate(cp.MAX_READ_BYTES + 1)

    def no_open(*_args, **_kwargs):
        raise AssertionError("an oversize file must not be opened")

    monkeypatch.setattr(cp.Path, "open", no_open)
    assert cp._read(big, tmp_path) == (None, True)


def test_read_at_exactly_the_cap_is_still_read(tmp_path):
    exact = tmp_path / "exact.txt"
    exact.write_bytes(b"a" * cp.MAX_READ_BYTES)
    text, oversize = cp._read(exact, tmp_path)
    assert oversize is False
    assert text is not None and len(text) == cp.MAX_READ_BYTES


def test_read_caps_the_read_itself_when_stat_understates(tmp_path, monkeypatch):
    """A pseudo-file or a file growing mid-read reports a size `stat` cannot be trusted on."""
    grown = tmp_path / "grown.txt"
    grown.write_text("x" * 100, encoding="utf-8")
    monkeypatch.setattr(cp, "MAX_READ_BYTES", 10)
    real_stat = cp.Path.stat

    def understated(self, *args, **kwargs):
        result = real_stat(self, *args, **kwargs)
        return os.stat_result((*result[:6], 0, *result[7:]))

    monkeypatch.setattr(cp.Path, "stat", understated)
    assert cp._read(grown, tmp_path) == (None, True)


def test_read_sniffs_a_nul_and_skips_the_binary(tmp_path):
    blob = tmp_path / "image.png"
    blob.write_bytes(b"PNG\x00" + b"a" * 20_000)
    assert cp._read(blob, tmp_path) == (None, False)


def test_read_keeps_text_modes_newline_translation(tmp_path):
    """The bytes are decoded by hand now; `read_text` used to translate CR and CRLF."""
    mixed = tmp_path / "m.txt"
    mixed.write_bytes(b"\xef\xbb\xbfa\r\nb\rc\n")
    assert cp._read(mixed, tmp_path) == ("a\nb\nc\n", False)


def test_symbols_and_evidence_count_an_oversize_file_on_its_own(tmp_path):
    """A file skipped for size must never read as absent, unreadable or unmatched."""
    root = _repo(tmp_path, {"a.py": "def target():\n    return 1\n"})
    with (root / "dump.sql").open("wb") as handle:
        handle.truncate(cp.MAX_READ_BYTES + 1)
    symbols = cp.build(root=root, goal="", mode="symbols")["omitted"]
    assert (symbols["files"], symbols["files_oversize"]) == (0, 1)
    assert symbols["max_read_bytes"] == cp.MAX_READ_BYTES
    evidence = cp.build(root=root, goal="target", mode="evidence")["omitted"]
    assert evidence["files_scanned"] == 2
    assert evidence["files_oversize"] == 1
    assert evidence["files_unreadable"] == 0
    assert evidence["files_unmatched"] == 0


def test_diff_still_emits_a_hunk_in_an_oversize_file_and_counts_it(tmp_path, monkeypatch):
    root = _repo(tmp_path, {"a.py": PY, "small.py": PY})
    (root / "a.py").write_text(PY.replace("return 1", "return 2"), encoding="utf-8")
    monkeypatch.setattr(cp, "MAX_READ_BYTES", 64)
    pack = cp.build(root=root, goal="", mode="diff")
    assert [(c["path"], c["symbol"]) for c in pack["candidates"]] == [("a.py", "")]
    assert pack["omitted"]["files_oversize"] == 1


def test_git_raises_pack_error_naming_the_failure_rather_than_returning_empty(tmp_path):
    with pytest.raises(cp.PackError, match="failed"):
        cp._git(tmp_path, "rev-parse", "--verify", "definitely-not-a-ref")


def test_git_reports_a_missing_binary_as_a_pack_error(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("no git here")

    monkeypatch.setattr(cp.subprocess, "run", boom)
    with pytest.raises(cp.PackError, match="git is not available"):
        cp._git(tmp_path, "status")


def test_tracked_files_falls_back_to_a_walk_outside_a_repository(tmp_path):
    (tmp_path / "keep.py").write_text("x = 1\n", encoding="utf-8")
    skipped = tmp_path / "node_modules"
    skipped.mkdir()
    (skipped / "dep.js").write_text("//\n", encoding="utf-8")
    found = {p.name for p in cp._tracked_files(tmp_path)}
    assert "keep.py" in found
    assert "dep.js" not in found


def test_a_git_failing_inside_a_repository_raises_instead_of_walking_ignore_blind(tmp_path, capsys):
    """errors-f3991c07: any git failure fell back to a walk that ignores `.gitignore`.

    A truncated index makes git exit 128. The pack then listed the gitignored
    `.env`, exited 0 and said nothing — the file universe changed silently.
    """
    root = _repo(tmp_path, {".gitignore": ".env\n", "a.py": PY})
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    index = root / ".git" / "index"
    index.write_bytes(index.read_bytes()[:20])

    with pytest.raises(cp.PackEnvironmentError, match="index"):
        cp._tracked_files(root)
    assert cp.main(["--root", str(root), "--mode", "inventory"]) == 1
    captured = capsys.readouterr()
    assert ".env" not in captured.out
    assert "git ls-files" in captured.err


def test_git_runs_with_the_audited_trees_command_hooks_disabled(tmp_path, monkeypatch):
    """security-02c0e5c1 and errors-f3991c07: the argv and locale `_git` runs under.

    The overrides are pinned on the argv because a hook that never fires in the
    probe below would also pass on a git too old to have that hook. `LC_ALL=C`
    is pinned here because `_tracked_files` matches git's English stderr, and no
    translated locale is installed on the machines this suite runs on.
    """
    seen: dict = {}

    def capture(argv, **kwargs):
        seen["argv"], seen["env"] = argv, kwargs["env"]
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(cp.subprocess, "run", capture)
    cp._git(tmp_path, "status")
    assert seen["argv"][:7] == [
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.quotePath=false",
    ]
    assert seen["argv"][-1] == "status"
    assert seen["env"]["LC_ALL"] == "C"


def test_walk_skips_a_directory_it_cannot_read(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    real = Path.iterdir

    def flaky(self):
        if self.name == "locked":
            raise OSError("denied")
        return real(self)

    (tmp_path / "locked").mkdir()
    monkeypatch.setattr(Path, "iterdir", flaky)
    assert {p.name for p in cp._walk(tmp_path)} == {"a.py"}
    unlistable: list[Path] = []
    assert {p.name for p in cp._walk(tmp_path, unlistable)} == {"a.py"}
    assert unlistable == [tmp_path / "locked"]


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root lists a mode-000 directory"
)
@pytest.mark.parametrize("mode", ["inventory", "symbols", "evidence"])
def test_an_unlistable_directory_is_reported_not_silently_dropped(tmp_path, mode):
    """errors-77dd5132: the non-git walk dropped a mode-000 subtree without a record.

    `omitted` and the notes both came back as if `secretdir` did not exist, so a
    lens outside git reported an unread subtree as covered and clean. Every mode
    rewrites `omitted`, so each is checked, and a nested directory proves the
    record is not limited to the root's direct children.
    """
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def method():\n    pass\n", encoding="utf-8")
    locked = [tmp_path / "secretdir", tmp_path / "src" / "deep"]
    for directory in locked:
        directory.mkdir()
        (directory / "b.py").write_text("def method():\n    pass\n", encoding="utf-8")
        directory.chmod(0)
    try:
        pack = cp.build(root=tmp_path, goal="method", mode=mode)
    finally:
        for directory in locked:
            directory.chmod(0o755)
    assert pack["omitted"]["dirs_unlistable"] == 2
    [note] = [n for n in pack["notes"] if n.startswith("dirs_unlistable")]
    assert "secretdir" in note and "src/deep" in note


def test_a_walk_that_lists_everything_adds_no_unlistable_record(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    pack = cp.build(root=tmp_path, goal="", mode="inventory")
    assert "dirs_unlistable" not in pack["omitted"]
    assert not [n for n in pack["notes"] if n.startswith("dirs_unlistable")]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX-only special file")
def test_walk_ignores_an_entry_that_is_neither_file_nor_directory(tmp_path):
    """A FIFO, not a dangling symlink: the symlink skip now runs first.

    Using a link here would exercise that skip instead and leave the
    neither-file-nor-directory fall-through untested — which is what happened,
    and coverage caught it.
    """
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    os.mkfifo(tmp_path / "pipe")
    assert {p.name for p in cp._walk(tmp_path)} == {"a.py"}


def test_walk_skips_a_dangling_symlink(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "dangling").symlink_to(tmp_path / "gone")
    assert {p.name for p in cp._walk(tmp_path)} == {"a.py"}


def test_walk_does_not_follow_a_self_referential_directory_symlink(tmp_path):
    """`is_dir()` follows a link, so `sub/link -> ..` re-enters its own ancestor.

    The walk would push that ancestor back on the stack forever. Nothing bounds
    it — no git runs on this path, so `GIT_TIMEOUT` does not apply — and
    `mcp_server` serves stdio single-threaded, so the hang would take every
    later tool call in the session with it.

    A timeout would make this test flaky and would still hang the suite on a
    regression; asserting the returned set is exact catches the same defect the
    moment the link is traversed even once.
    """
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.py").write_text("y = 2\n", encoding="utf-8")
    (sub / "loop").symlink_to(tmp_path, target_is_directory=True)
    assert {p.name for p in cp._walk(tmp_path)} == {"a.py", "b.py"}


@pytest.mark.parametrize("paths", [[], ["app.py"], ["loop.md"]], ids=["all", "beside", "loop"])
@pytest.mark.parametrize(
    ("mode", "changed_only", "expected"),
    [
        ("inventory", False, {"app.py"}),
        ("symbols", False, {"app.py"}),
        ("symbols", True, {"app.py"}),
        ("evidence", False, {"app.py"}),
        # The link is a change of its own, and git shows where it points.
        ("diff", False, {"app.py", "loop.md"}),
    ],
)
@pytest.mark.usefixtures("resolve_before_313")
def test_a_symlink_loop_does_not_stop_a_pack(tmp_path, mode, changed_only, expected, paths):
    """`Path.resolve` raises RuntimeError on a loop before Python 3.13, so one such
    link anywhere in a repository failed the pack for all of it."""
    root = _repo(tmp_path, {"app.py": "def pay():\n    return 1\n"})
    (root / "app.py").write_text("def pay():\n    return 2\n", encoding="utf-8")
    (root / "loop.md").symlink_to("loop.md")
    subprocess.run(["git", "add", "loop.md"], cwd=root, check=True)
    pack = cp.build(root=root, goal="pay", mode=mode, changed_only=changed_only, paths=paths)
    found = {row["path"] for row in (*pack["candidates"], *pack["files"])}
    assert found == (expected & set(paths) if paths else expected)


def test_scoped_refuses_a_path_escaping_the_root(tmp_path):
    with pytest.raises(cp.PackError, match="escapes the project root"):
        cp._scoped(tmp_path, [], ["../elsewhere"])


def test_scoped_without_paths_is_a_passthrough(tmp_path):
    files = [tmp_path / "a.py"]
    assert cp._scoped(tmp_path, files, []) == files


# ── symbols ──────────────────────────────────────────────────────────────────


def test_python_symbols_come_from_ast_with_real_end_lines(tmp_path):
    outline = cp.symbols_of(Path("m.py"), PY)
    names = {n for n, _, _ in outline}
    assert names == {"outer", "Thing", "method"}
    start, end = next((s, e) for n, s, e in outline if n == "outer")
    assert start == 4 and end == 6


def test_python_syntax_error_falls_back_to_the_regex_outline():
    broken = "def alpha(:\n    pass\n\ndef beta():\n    pass\n"
    assert [n for n, _, _ in cp.symbols_of(Path("m.py"), broken)] == ["alpha", "beta"]


def test_non_python_uses_the_declaration_regex():
    assert [n for n, _, _ in cp.symbols_of(Path("m.js"), JS)] == ["alpha", "Beta"]


@pytest.mark.parametrize(
    ("line", "name"),
    [
        ("export default async function alpha() {}", "alpha"),
        ("  public  static\tasync  function beta() {", "beta"),
        ("\tprivate static class Gamma {", "Gamma"),
        ("export\t default\u00a0class 'delta'", "delta"),
        ("export async  public fn epsilon()", "epsilon"),
    ],
)
def test_regex_outline_names_a_declaration_after_any_modifier_run(line, name):
    assert [n for n, _, _ in cp.symbols_of(Path("m.js"), line + "\n")] == [name]


def test_regex_outline_reads_a_long_whitespace_line_in_linear_time():
    """A `\\s` alternative beside the leading `\\s*` split a blank run many ways:
    16,000 spaces took 11 s."""
    start = time.monotonic()
    assert cp.symbols_of(Path("m.js"), " " * 200_000 + "\nfunction alpha() {}\n")[0][0] == "alpha"
    assert time.monotonic() - start < 1.0


def test_regex_outline_ends_a_symbol_at_the_next_declaration():
    outline = cp.symbols_of(Path("m.js"), JS)
    alpha = next(item for item in outline if item[0] == "alpha")
    assert alpha[1] == 1 and alpha[2] == 4


# audit-3837502b: a form feed on line 4 and a U+2028 inside a string on line 7.
# `str.splitlines()` breaks on both; git, editors, `wc -l` and `ast` do not.
SPLITTER_JS = (
    "function alpha() {\n"
    "  return 1;\n"
    "}\n"
    "\x0c\n"
    "\n"
    "function beta() {\n"
    "  return 'a\u2028b\x1ec\x85d';\n"
    "}\n"
    "function gamma() {\n"
    "  return needle;\n"
    "}\n"
)


def test_line_numbers_count_only_newlines_not_every_unicode_line_break(tmp_path):
    """audit-3837502b: every coordinate after a form feed or U+2028 drifted.

    `_regex_symbols` and `_file_candidates` numbered lines with
    `str.splitlines()`, so both the outline and the evidence range cited lines
    the caller then re-read as the wrong code — and a range could end past EOF.
    """
    total = SPLITTER_JS.count("\n")  # what `wc -l` and an editor report
    assert cp.symbols_of(Path("u.js"), SPLITTER_JS) == [
        ("alpha", 1, 5),
        ("beta", 6, 8),
        ("gamma", 9, total),
    ]
    window = "".join(f"filler {n}\x0c\n" for n in range(1, 20)) + "needle\n" + "tail\n" * 10
    root = _repo(tmp_path, {"u.js": SPLITTER_JS, "w.txt": window})
    pack = cp.build(root=root, goal="needle", mode="evidence")
    ranges = {c["path"]: (c["start"], c["end"], c["symbol"]) for c in pack["candidates"]}
    assert ranges == {"u.js": (9, 11, "gamma"), "w.txt": (12, 28, "")}


@pytest.mark.parametrize("breaker", ["\x0c", "\r", "\x1c", "\N{LINE SEPARATOR}"])
def test_diff_never_reads_a_hunk_header_out_of_a_content_line(tmp_path, breaker):
    """audit-3837502b, the same split in `_diff`: a line break inside a changed line.

    `raw.splitlines()` cut `+x = 1  # \\x0c@@ -1 +40,3 @@` in two, and the second
    half matched `_HUNK` as a real header — a phantom candidate at line 40. A
    lone `\\r` did the same through `text=True`'s newline translation.
    """
    root = _repo(tmp_path, {"a.py": "x = 0\n"})
    (root / "a.py").write_bytes(f"x = 1  # {breaker}@@ -1 +40,3 @@\n".encode())
    pack = cp.build(root=root, goal="", mode="diff")
    assert [(c["start"], c["end"]) for c in pack["candidates"]] == [(1, 1)]


def test_enclosing_prefers_the_innermost_declaration():
    outline = [("Thing", 9, 11), ("method", 10, 11)]
    assert cp._enclosing(outline, 10) == "method"
    assert cp._enclosing(outline, 9) == "Thing"
    assert cp._enclosing(outline, 99) == ""


def test_enclosing_is_innermost_regardless_of_outline_order():
    """Narrower wins even when the wider declaration is seen second.

    `symbols_of` happens to yield outer-before-inner, so ordering alone would
    give the right answer today and the wrong one the moment a provider yields
    a different order. The tie-break is on span, and this pins that.
    """
    assert cp._enclosing([("method", 10, 11), ("Thing", 9, 11)], 10) == "method"


# ── modes ────────────────────────────────────────────────────────────────────


def test_inventory_reports_every_file_and_no_source(tmp_path):
    root = _repo(tmp_path, {"a.py": PY, "b.js": JS})
    pack = cp.build(root=root, goal="", mode="inventory")
    rows = {row["path"]: row for row in pack["files"]}
    assert set(rows) == {"a.py", "b.js"}
    assert rows["a.py"]["language"] == "python"
    assert rows["a.py"]["lines"] > 1
    assert "source" not in rows["a.py"]
    assert json.dumps(pack).count("def outer") == 0


def test_inventory_notes_the_language_histogram(tmp_path):
    root = _repo(tmp_path, {"a.py": PY, "b.js": JS})
    pack = cp.build(root=root, goal="", mode="inventory")
    assert json.loads(pack["notes"][0].split("languages: ")[1]) == {"python": 1, "javascript": 1}


def test_inventory_skips_a_file_whose_stat_fails_and_counts_it(tmp_path, monkeypatch):
    """audit-331eefaf: a bare `continue` made the skip invisible.

    `omitted` is the mechanism that separates "this tree has no files" from
    "we could not read them", and an empty `{}` here reported the second as the
    first. Deleted-but-still-indexed paths reach this branch routinely, so it
    is not an edge case.
    """
    root = _repo(tmp_path, {"a.py": PY})
    real = Path.stat

    def flaky(self, **kw):
        if self.name == "a.py":
            raise OSError("gone")
        return real(self, **kw)

    monkeypatch.setattr(Path, "stat", flaky)
    pack = cp.build(root=root, goal="", mode="inventory")
    assert pack["files"] == []
    assert pack["omitted"]["files_unstatable"] == 1


def test_inventory_line_count_matches_the_file_exactly(tmp_path):
    """audit-9b0c282c: `count("\\n") + 1` was high by one for every normal file.

    Asserted as an equality against a known fixture. The previous test bounded
    it with `> 1`, which no off-by-one can fail — and the error was systematic
    rather than random, so it survived any averaging a caller did.
    """
    root = _repo(
        tmp_path, {"three.py": "a = 1\nb = 2\nc = 3\n", "noeol.py": "x = 1", "empty.py": ""}
    )
    rows = {f["path"]: f for f in cp.build(root=root, goal="", mode="inventory")["files"]}
    assert rows["three.py"]["lines"] == 3
    # audit-029db16b: a last line with no terminator is still a line; this
    # assertion was `== 0`, which reported a one-line file as empty.
    assert rows["noeol.py"]["lines"] == 1
    assert rows["empty.py"]["lines"] == 0


def test_line_count_returns_none_when_the_file_cannot_be_opened(tmp_path):
    """A directory entry that vanishes between listing and reading."""
    root = tmp_path.resolve()
    assert cp._line_count(root / "absent.py", root) is None


def test_symbols_returns_outlines_and_counts_unreadable_files(tmp_path):
    root = _repo(tmp_path, {"a.py": PY, "plain.txt": "no declarations here\n"})
    (root / "b.bin").write_bytes(b"\xff\xfe")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    pack = cp.build(root=root, goal="", mode="symbols")
    assert [row["path"] for row in pack["files"]] == ["a.py"]
    assert pack["omitted"]["files"] == 1
    assert {s["name"] for s in pack["files"][0]["symbols"]} == {"outer", "Thing", "method"}


def test_diff_returns_changed_hunks_with_the_enclosing_symbol(tmp_path):
    root = _repo(tmp_path, {"a.py": PY})
    (root / "a.py").write_text(PY.replace("return 1", "return 2"), encoding="utf-8")
    pack = cp.build(root=root, goal="", mode="diff")
    assert pack["candidates"]
    assert {c["symbol"] for c in pack["candidates"]} == {"method"}
    assert pack["notes"] == ["base: HEAD"]


def test_diff_marks_a_pure_deletion_and_never_emits_an_inverted_range(tmp_path):
    root = _repo(tmp_path, {"a.py": "one\ntwo\nthree\n"})
    (root / "a.py").write_text("one\nthree\n", encoding="utf-8")
    pack = cp.build(root=root, goal="", mode="diff")
    assert [list(c["reason"]) for c in pack["candidates"]] == [["deleted-lines"]]
    assert all(c["start"] <= c["end"] for c in pack["candidates"])


def test_diff_never_attributes_a_deleted_files_hunk_to_another_file(tmp_path):
    """audit-497790b7: `+++ /dev/null` left `current` on the previous entry.

    A deleted file's hunks were emitted as candidates on whichever file's
    `+++` header preceded them — on this repo's own tree, four deleted findings
    files all surfaced as `INDEX.md:1-1` — and the deletion itself produced no
    candidate at all. A reviewer sent to the cited range read an untouched
    line, so the pack's coordinates were worse than absent.
    """
    root = _repo(tmp_path, {"a_keep.py": PY, "b_gone.py": "def goner():\n    return 2\n"})
    (root / "b_gone.py").unlink()
    (root / "a_keep.py").write_text(PY.replace("return 1", "return 99"), encoding="utf-8")

    pack = cp.build(root=root, goal="", mode="diff")
    by_path: dict[str, list[dict]] = {}
    for candidate in pack["candidates"]:
        by_path.setdefault(candidate["path"], []).append(candidate)

    assert set(by_path) == {"a_keep.py", "b_gone.py"}
    assert [list(c["reason"]) for c in by_path["b_gone.py"]] == [["deleted-file"]]
    assert all("deleted" not in r for c in by_path["a_keep.py"] for r in c["reason"])


def test_diff_ignores_a_content_line_that_looks_like_a_file_header(tmp_path):
    """An added line reading `++ b/x` renders as `+++ b/x` in the diff.

    Same root cause as the deleted-file case: without an anchor on
    `diff --git`, repository *content* could name the file that subsequent
    hunks were attributed to. This repo's own docs quote diffs, so the shape is
    present rather than hypothetical.
    """
    root = _repo(tmp_path, {"doc.md": "intro\n"})
    (root / "doc.md").write_text("intro\n++ b/etc/passwd\n", encoding="utf-8")
    pack = cp.build(root=root, goal="", mode="diff")
    assert {c["path"] for c in pack["candidates"]} == {"doc.md"}


def test_a_header_shaped_content_line_does_not_drop_the_files_later_hunks(tmp_path):
    """audit-d308a1c1: the `diff --git` anchor reset state but accepted headers anywhere.

    The added line `++ b/foo` renders as `+++ b/foo` inside the hunk, which
    re-pointed `current` at a file outside the scope, so every later hunk of
    `doc.md` was dropped. Headers are now accepted only before the first `@@`.
    """
    body = [f"line {n}\n" for n in range(1, 11)]
    root = _repo(tmp_path, {"doc.md": "".join(body)})
    body[1] = "++ b/foo\n"
    body[7] = "changed 8\n"
    (root / "doc.md").write_text("".join(body), encoding="utf-8")
    pack = cp.build(root=root, goal="", mode="diff")
    assert [(c["path"], c["start"]) for c in pack["candidates"]] == [("doc.md", 2), ("doc.md", 8)]


def test_diff_parses_hunks_under_a_mnemonic_prefix_config(tmp_path):
    """A user with `diff.mnemonicPrefix` gets c/ and w/, not a/ and b/.

    A parser keyed to `+++ b/` returns zero hunks on their machine and reports a
    changed tree as unchanged — silently, which is why this is pinned.
    """
    root = _repo(tmp_path, {"a.py": PY})
    subprocess.run(["git", "config", "diff.mnemonicPrefix", "true"], cwd=root, check=True)
    (root / "a.py").write_text(PY.replace("return 1", "return 2"), encoding="utf-8")
    assert cp.build(root=root, goal="", mode="diff")["candidates"]


def test_diff_reaches_a_change_under_a_subdirectory_root(tmp_path):
    """audit-90ca5e17: `--name-only` printed top-level paths, joined onto a subdirectory root.

    `pkg/mod.py` became `pkg/pkg/mod.py`, matched nothing, and a monorepo
    package review read as having nothing to review.
    """
    root = _repo(tmp_path, {"pkg/mod.py": PY, "top.py": PY})
    (root / "pkg" / "mod.py").write_text(PY.replace("return 1", "return 2"), encoding="utf-8")
    (root / "top.py").write_text(PY.replace("return 1", "return 2"), encoding="utf-8")
    pkg = root / "pkg"
    assert {c["path"] for c in cp.build(root=pkg, goal="", mode="diff")["candidates"]} == {"mod.py"}
    evidence = cp.build(root=pkg, goal="method", mode="evidence", changed_only=True)
    assert {c["path"] for c in evidence["candidates"]} == {"mod.py"}


def test_diff_reaches_a_change_to_a_non_ascii_file_name(tmp_path):
    """audit-90ca5e17: `core.quotePath` printed the name as a quoted octal escape."""
    root = _repo(tmp_path, {"näme.py": PY})
    (root / "näme.py").write_text(PY.replace("return 1", "return 2"), encoding="utf-8")
    pack = cp.build(root=root, goal="", mode="diff")
    assert {c["path"] for c in pack["candidates"]} == {"näme.py"}
    assert {c["symbol"] for c in pack["candidates"]} == {"method"}


# The one name no UTF-8 decode accepts: Latin-1 `é`. A filesystem that stores
# names as UTF-16 or normalises them (APFS, NTFS) refuses it, which is a skip
# rather than a pass.
LATIN1_NAME = b"n\xe9.py"


def _latin1_repo(tmp_path: Path) -> tuple[Path, str]:
    """A repository holding one committed file whose name is not valid UTF-8."""
    root = _repo(tmp_path, {"plain.py": PY}, commit=False)
    try:
        # A surrogate-escaped str path re-encodes to the original bytes.
        (root / os.fsdecode(LATIN1_NAME)).write_bytes(PY.encode("utf-8"))
    except (OSError, UnicodeError):
        pytest.skip("this filesystem refuses a non-UTF-8 file name")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root, os.fsdecode(LATIN1_NAME)


@pytest.mark.parametrize("mode", ["inventory", "symbols", "evidence"])
def test_every_listing_mode_survives_a_non_utf8_file_name(tmp_path, mode):
    """audit-204c7123: `core.quotePath=false` makes git print the name's raw bytes.

    `_git` decoded stdout strictly, so one Latin-1 name raised UnicodeDecodeError
    out of `ls-files` and took every mode down with it. The name must also
    round-trip back to the file on disk — a decode that replaced the byte would
    list a path nothing can open.
    """
    root, name = _latin1_repo(tmp_path)
    pack = cp.build(root=root, goal="method", mode=mode)
    rows = pack["files"] if mode != "evidence" else pack["candidates"]
    assert name in {row["path"] for row in rows}
    if mode == "inventory":
        [row] = [r for r in pack["files"] if r["path"] == name]
        assert row["lines"] == PY.count("\n")
    json.dumps(pack)  # the MCP envelope must still serialise it


def test_diff_survives_a_non_utf8_file_name_and_non_utf8_content(tmp_path):
    """audit-204c7123: both halves of the diff output reached a strict decode.

    The changed file's own bytes arrive in the hunk body, so Latin-1 content
    crashed `--mode diff` even under an ASCII name.
    """
    root, name = _latin1_repo(tmp_path)
    changed = PY.replace("return 1", "return 'caf\xe9'").encode("latin-1")
    (root / name).write_bytes(changed)
    (root / "plain.py").write_bytes(changed)
    pack = cp.build(root=root, goal="", mode="diff")
    assert {c["path"] for c in pack["candidates"]} == {name, "plain.py"}
    assert cp.main(["--root", str(root), "--mode", "diff"]) == 0


def test_diff_reaches_a_staged_deletion(tmp_path):
    """audit-90ca5e17: `git rm` removes the path from `ls-files`, so the intersection lost it.

    Only an unstaged deletion — still in the index — reached `deleted-file`; a
    PR removing an auth check read as having nothing to review.
    """
    root = _repo(tmp_path, {"keep.py": PY, "old.py": "def goner():\n    return 2\n"})
    subprocess.run(["git", "rm", "-q", "old.py"], cwd=root, check=True)
    pack = cp.build(root=root, goal="", mode="diff")
    assert [(c["path"], list(c["reason"])) for c in pack["candidates"]] == [
        ("old.py", ["deleted-file"])
    ]


def test_the_audited_trees_git_config_runs_no_command(tmp_path):
    """security-02c0e5c1: git honoured the audited repository's own `.git/config`.

    A tree delivered with its `.git` directory (an archive, a shared directory)
    could name `core.fsmonitor`, `diff.external` or a textconv driver, and git
    ran it with the auditor's privileges during `ls-files` and both diffs.
    """
    root = _repo(tmp_path / "repo", {".gitattributes": "*.py diff=conv\n", "a.py": PY})
    marker = tmp_path / "ran"
    hook = tmp_path / "hook.sh"
    hook.write_text(f'#!/bin/sh\necho "$0" >> "{marker}"\ncat "$1" 2>/dev/null\n', "utf-8")
    hook.chmod(0o755)
    for key in ("core.fsmonitor", "diff.external", "diff.conv.textconv"):
        subprocess.run(["git", "config", key, str(hook)], cwd=root, check=True)
    (root / "a.py").write_text(PY.replace("return 1", "return 2"), encoding="utf-8")

    for mode in ("inventory", "diff"):
        cp.build(root=root, goal="", mode=mode)
    cp.build(root=root, goal="method", mode="evidence", changed_only=True)
    assert not marker.exists()


def test_diff_ignores_a_hunk_in_a_file_outside_the_requested_paths(tmp_path):
    root = _repo(tmp_path, {"a.py": PY, "sub/b.py": PY})
    (root / "a.py").write_text(PY + "\nextra = 1\n", encoding="utf-8")
    (root / "sub" / "b.py").write_text(PY + "\nextra = 1\n", encoding="utf-8")
    pack = cp.build(root=root, goal="", mode="diff", paths=["sub"])
    assert {c["path"] for c in pack["candidates"]} == {"sub/b.py"}


def test_evidence_returns_ranges_snapped_to_the_enclosing_symbol(tmp_path):
    root = _repo(tmp_path, {"a.py": PY})
    pack = cp.build(root=root, goal="subprocess_call", mode="evidence", budget_tokens=4000)
    assert pack["candidates"]
    top = pack["candidates"][0]
    assert top["symbol"] == "outer"
    assert top["start"] == 4 and top["end"] == 6
    assert list(top["reason"]) == ["subprocess_call"]


def test_evidence_snaps_to_a_later_symbol_not_the_first_in_the_outline(tmp_path):
    """The range walk must skip past earlier declarations, not stop at the first."""
    root = _repo(tmp_path, {"a.py": PY})
    pack = cp.build(root=root, goal="method", mode="evidence")
    top = next(c for c in pack["candidates"] if c["path"] == "a.py")
    assert top["symbol"] == "method"
    assert top["start"] == 10


def test_evidence_falls_back_to_a_window_when_no_symbol_encloses_the_line(tmp_path):
    root = _repo(tmp_path, {"top.py": "TARGET = 1\n"})
    pack = cp.build(root=root, goal="target", mode="evidence")
    assert pack["candidates"][0]["symbol"] == ""
    assert pack["candidates"][0]["start"] == 1


def test_evidence_merges_overlapping_matches_in_one_file(tmp_path):
    body = "def f():\n    alpha = 1\n    alpha = 2\n    alpha = 3\n"
    root = _repo(tmp_path, {"a.py": body})
    pack = cp.build(root=root, goal="alpha", mode="evidence")
    hits = [c for c in pack["candidates"] if c["path"] == "a.py"]
    assert len(hits) == 1
    assert hits[0]["score"] == 3.0


def test_evidence_stops_at_the_budget_and_says_how_many_it_left(tmp_path):
    filler = "\n".join(f"    padding_line_{n} = {n}" for n in range(30))
    files = {f"f{i}.py": f"def f{i}():\n{filler}\n    return TARGET\n" for i in range(20)}
    root = _repo(tmp_path, files)
    pack = cp.build(root=root, goal="target", mode="evidence", budget_tokens=256)
    assert pack["budget"]["estimated"] <= 256
    assert pack["omitted"]["candidates_over_budget"] > 0


def test_evidence_reports_scanned_unmatched_and_unreadable_counts(tmp_path):
    root = _repo(tmp_path, {"hit.py": "TARGET = 1\n", "miss.py": "other = 2\n"})
    (root / "b.bin").write_bytes(b"\xff\xfe")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    omitted = cp.build(root=root, goal="target", mode="evidence")["omitted"]
    assert omitted["files_scanned"] == 3
    assert omitted["files_unmatched"] == 1
    assert omitted["files_unreadable"] == 1
    assert omitted["terms"] == ["target"]


@pytest.mark.parametrize("name", ["f", "id", "find", "_x", "$", "$q", "f\u200d"])
def test_evidence_finds_a_symbol_whose_name_gives_no_search_term(tmp_path, name):
    """A command asks for the callers of a symbol by its name, whatever the name is.

    As part of a line such a name is nearly everywhere, so it has to be the whole word.
    """
    part = f"let y = x{name}x + {name}x + {name.upper()}9;\n"
    root = _repo(tmp_path, {"a.js": f"{name}(1);\n", "b.js": part})
    pack = cp.build(root=root, goal=f" {name} ", mode="evidence")
    assert [(c["path"], list(c["reason"])) for c in pack["candidates"]] == [("a.js", [name])]
    assert pack["omitted"]["terms"] == [name]


def test_evidence_tells_a_short_name_from_the_names_around_it(tmp_path):
    """A combining mark and a joiner go on with a name, an operator does not.

    Before 3.13 Python has U+200C and U+200D in no identifier, and JavaScript has them in one:
    only there does this fail when `_is_name` leaves them to Python.
    """
    others = "F(1);\n$f(2);\nf$(3);\nf2(4);\nf\u0301(5);\nf\u203f(6);\nf\u200c(7);\nf\u200d(8);\n"
    root = _repo(tmp_path, {"a.js": others, "b.jl": "h = f2 + f\u2218g\n"})
    pack = cp.build(root=root, goal="f", mode="evidence")
    assert [c["path"] for c in pack["candidates"]] == ["b.jl"]


def test_a_symbol_that_gives_a_term_is_searched_by_it(tmp_path):
    root = _repo(tmp_path, {"a.py": "fetchUser = 1\nfetchUsers = 2\n"})
    pack = cp.build(root=root, goal="fetchUser", mode="evidence")
    assert [list(c["reason"]) for c in pack["candidates"]] == [["fetchuser"]]


def test_evidence_rejects_a_goal_with_no_searchable_term(tmp_path):
    root = _repo(tmp_path, {"a.py": PY})
    with pytest.raises(cp.PackError, match="no searchable term"):
        cp.build(root=root, goal="the and for", mode="evidence")


# ── constructs: defect classes whose signature is punctuation ─────────────────
#
# `_WORD` needs three characters, so `as`, `!` and `==` carry no term a goal can
# match. The whole family was unreachable by evidence mode, and a lens driven by
# a pack over a large repository never received those lines and reported clean.

_TS_CAST = """export interface User {
  id: string;
}

export async function fetchUser(url: string): Promise<User> {
  const body = await fetchRaw(url);
  return body as User;
}
"""


def test_a_construct_reaches_a_defect_with_no_lexical_signature(tmp_path):
    """The case the finding was filed on: an unsound cast is two characters.

    Every term of a class-written goal ("unchecked cast assertion untyped
    boundary") appears nowhere in the file — the match has to come from the
    operator, or not at all.
    """
    root = _repo(tmp_path, {"api.ts": _TS_CAST})
    pack = cp.build(root=root, goal="unchecked cast assertion untyped boundary", mode="evidence")
    hits = [c for c in pack["candidates"] if "unsound-cast" in c["reason"]]
    assert hits, "the cast was not reached"
    assert any(c["start"] <= 7 <= c["end"] for c in hits)


def test_a_goal_that_names_no_construct_packs_what_it_always_did(tmp_path):
    """Constructs activate by being NAMED. Nothing turns on by itself.

    Without this the cast pattern would fire on every TypeScript file in every
    pack, and `loose-equality` alone would match most of a JavaScript one.
    """
    root = _repo(tmp_path, {"api.ts": _TS_CAST})
    pack = cp.build(root=root, goal="fetchUser promise interface", mode="evidence")
    assert not any("unsound-cast" in c["reason"] for c in pack["candidates"])


def test_a_construct_is_scoped_to_the_languages_it_means_something_in(tmp_path):
    """`as` is a cast in TypeScript and an import in Python.

    Hunting the TypeScript shape in a Python file is how a construct scan turns
    into noise that outranks the real evidence.
    """
    root = _repo(tmp_path, {"mod.py": "import json as j\n\nwith open('f') as fh:\n    pass\n"})
    pack = cp.build(root=root, goal="unchecked cast assertion", mode="evidence")
    assert not any("unsound-cast" in c["reason"] for c in pack["candidates"])


@pytest.mark.parametrize(
    "line,construct,matches",
    [
        # `as const` narrows rather than widens — the one spelling of this
        # operator that asserts nothing.
        ("const x = {a: 1} as const;", "unsound-cast", False),
        ("return body as User;", "unsound-cast", True),
        # a lowercase target is a variable, not a type
        ("const y = as_user;", "unsound-cast", False),
        ("const v = user!.name;", "non-null-assertion", True),
        ("if (!user) return;", "non-null-assertion", False),
        ("if (a != b) return;", "non-null-assertion", False),
        ("if (a == b) return;", "loose-equality", True),
        ("if (a === b) return;", "loose-equality", False),
        ("if (a !== b) return;", "loose-equality", False),
        ("if (a <= b) return;", "loose-equality", False),
        ("const f = () => x;", "loose-equality", False),
    ],
)
def test_construct_patterns_match_the_shape_and_not_its_neighbours(line, construct, matches):
    """Each near-miss here is a spelling the pattern must NOT claim.

    A construct scan earns its place only if it separates the defect from the
    punctuation next to it: `===` from `==`, a negation from an assertion, a
    narrowing `as const` from a widening cast.
    """
    _aliases, _languages, pattern = cp._CONSTRUCTS[construct]
    assert bool(pattern.search(line)) is matches


def test_active_constructs_needs_both_an_alias_and_the_language():
    """Two independent gates, so both are asserted separately."""
    assert cp._active_constructs({"cast"}, "typescript")
    assert not cp._active_constructs({"cast"}, "python")
    assert not cp._active_constructs({"unrelated"}, "typescript")


def test_changed_only_narrows_every_mode_not_just_diff(tmp_path):
    root = _repo(tmp_path, {"a.py": "TARGET = 1\n", "b.py": "TARGET = 2\n"})
    (root / "a.py").write_text("TARGET = 3\n", encoding="utf-8")
    pack = cp.build(root=root, goal="target", mode="evidence", changed_only=True)
    assert {c["path"] for c in pack["candidates"]} == {"a.py"}


# ── hostile input ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["diff", "evidence"])
def test_a_base_beginning_with_a_dash_is_refused_before_it_reaches_git(tmp_path, mode):
    """git reads any leading-dash argument as an option, and `git diff` can write files.

    A probe passing `--base=--output=<path>` made git create that file. `base`
    comes from wherever the caller got it — a branch name, a PR base ref, free
    text after the command — so this is reachable from untrusted input.
    """
    root = _repo(tmp_path, {"a.py": PY})
    sentinel = tmp_path / "pwned.txt"
    with pytest.raises(cp.PackError, match="must name a revision, not an option"):
        cp.build(root=root, goal="outer", mode=mode, base=f"--output={sentinel}")
    assert not sentinel.exists()


def test_an_empty_base_is_refused(tmp_path):
    root = _repo(tmp_path, {"a.py": PY})
    with pytest.raises(cp.PackError, match="must name a revision"):
        cp.build(root=root, goal="outer", mode="diff", base="")


def test_a_symlink_escaping_the_repo_is_not_read(tmp_path):
    """An audited tree may be hostile — `skill-safety` and `deps` exist for that.

    A tracked symlink to a file outside the repository would otherwise have its
    contents ranked, ranged and returned under an in-repo path, where a
    plausible-looking path draws no attention.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SUPERSECRET value\n", encoding="utf-8")
    root = _repo(tmp_path / "repo", {"real.py": "harmless = 1\n"})
    (root / "link.py").symlink_to(outside / "secret.txt")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)

    pack = cp.build(root=root, goal="supersecret", mode="evidence")
    assert pack["candidates"] == []
    assert "SUPERSECRET" not in json.dumps(pack)
    # It is skipped, not hidden: the count keeps the omission visible.
    assert pack["omitted"]["files_unreadable"] == 1


def test_a_symlink_escaping_the_repo_is_not_read_by_any_mode(tmp_path):
    """`_read` is the single choke point, so the guard must hold for every mode."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("def leaked():\n    pass\n", encoding="utf-8")
    root = _repo(tmp_path / "repo", {"real.py": "harmless = 1\n"})
    (root / "link.py").symlink_to(outside / "secret.txt")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)

    outlined = {f["path"] for f in cp.build(root=root, goal="", mode="symbols")["files"]}
    assert "link.py" not in outlined
    pack = cp.build(root=root, goal="", mode="inventory")
    rows = {f["path"]: f for f in pack["files"]}
    # Listed, never read. `None` rather than `0`: a refused read has to be
    # distinguishable from an empty file, or a caller cannot tell "we did not
    # look at this" from "there was nothing here".
    assert rows["link.py"]["lines"] is None
    assert pack["omitted"]["files_unreadable"] == 1
    assert "def leaked" not in json.dumps(pack)


def test_a_utf8_bom_does_not_erase_a_files_outline(tmp_path):
    """An empty outline is indistinguishable from a file with no declarations.

    A BOM left in place makes `ast.parse` raise and stops the regex fallback's
    `^\\s*` matching, so the file reported zero symbols and a lens would skip it
    believing it held nothing. BOMs are routine from Windows editors.
    """
    root = tmp_path / "repo"
    root.mkdir()
    (root / "bom.py").write_bytes(b"\xef\xbb\xbfdef alpha():\r\n    return TARGET\r\n")
    pack = cp.build(root=root, goal="", mode="symbols")
    assert [s["name"] for f in pack["files"] for s in f["symbols"]] == ["alpha"]


def test_a_repository_with_no_commits_still_answers_the_non_diff_modes(tmp_path):
    root = _repo(tmp_path, {"a.py": PY}, commit=False)
    for mode in ("inventory", "symbols", "evidence"):
        assert cp.build(root=root, goal="outer method", mode=mode) is not None
    with pytest.raises(cp.PackError, match="git diff"):
        cp.build(root=root, goal="outer", mode="diff")


def test_a_pathological_match_count_still_respects_the_budget(tmp_path):
    """One term on 20k lines must not blow the budget or the wall clock."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "big.py").write_text("TARGET = 1\n" * 20_000, encoding="utf-8")
    pack = cp.build(root=root, goal="target", mode="evidence", budget_tokens=2000)
    assert pack["budget"]["estimated"] <= 2000


# ── contract ─────────────────────────────────────────────────────────────────


def test_every_mode_carries_the_verification_reminder(tmp_path):
    root = _repo(tmp_path, {"a.py": PY})
    for mode in cp.MODES:
        pack = cp.build(root=root, goal="outer", mode=mode)
        assert "Re-read the original source" in pack["verification"]


def test_build_rejects_an_unknown_mode_naming_the_valid_set(tmp_path):
    with pytest.raises(cp.PackError, match="inventory, symbols, diff, evidence"):
        cp.build(root=tmp_path, goal="", mode="minify")


def test_build_rejects_a_budget_below_the_floor(tmp_path):
    with pytest.raises(cp.PackError, match="at least 256"):
        cp.build(root=tmp_path, goal="x", mode="evidence", budget_tokens=10)


def test_build_rejects_a_root_that_is_not_a_directory(tmp_path):
    target = tmp_path / "file"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(cp.PackError, match="not a directory"):
        cp.build(root=target, goal="", mode="inventory")


def test_self_test_passes_on_a_real_repository(tmp_path):
    root = _repo(tmp_path, {"a.py": PY})
    result = cp.self_test(root)
    assert result["passed"] is True
    assert {c["control"] for c in result["checks"]} == {
        "symbols-of-self",
        "evidence-returns-candidates",
        "inventory-lists-root",
    }


def test_self_test_fails_when_the_root_yields_nothing(tmp_path):
    """An empty pack must report as a broken retriever, never as a clean scan."""
    result = cp.self_test(_repo(tmp_path, {}, commit=False))
    assert result["passed"] is False
    assert [c["passed"] for c in result["checks"] if c["control"] == "inventory-lists-root"] == [
        False
    ]


# ── CLI ──────────────────────────────────────────────────────────────────────


def test_cli_prints_compact_json_and_exits_zero(tmp_path, capsys):
    root = _repo(tmp_path, {"a.py": PY})
    assert cp.main(["--root", str(root), "--mode", "inventory"]) == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1  # compact: one trailing newline, no indentation
    assert json.loads(out)["mode"] == "inventory"


def test_cli_self_test_exit_code_tracks_the_controls(tmp_path, capsys):
    passing = _repo(tmp_path / "ok", {"a.py": PY})
    assert cp.main(["--root", str(passing), "--self-test"]) == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True
    empty = _repo(tmp_path / "empty", {}, commit=False)
    assert cp.main(["--root", str(empty), "--self-test"]) == 1


def test_cli_usage_error_exits_two_and_explains_on_stderr(tmp_path, capsys):
    assert cp.main(["--root", str(tmp_path), "--mode", "evidence", "--goal", "the and"]) == 2
    assert "no searchable term" in capsys.readouterr().err


def test_git_timeout_is_an_environment_error_not_a_usage_error(tmp_path, monkeypatch):
    """reliability-4bcfa272: `_git` ran unbounded, so a hung git hung the caller.

    `mcp_server` is a single-threaded stdio loop, so one wedged git stalled
    every later tool call — and a call that never returns is never recorded as
    "errored" by the preflight rule either. The bound has to raise the
    *environment* class: nothing about the arguments was wrong, so an agent
    told to fix them retries forever.
    """

    def hang(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=cp.GIT_TIMEOUT)

    monkeypatch.setattr(cp.subprocess, "run", hang)
    with pytest.raises(cp.PackEnvironmentError, match="timed out"):
        cp._git(tmp_path, "status")


def test_a_broken_git_exits_one_while_a_bad_argument_exits_two(tmp_path, capsys, monkeypatch):
    """audit-02e25f35: both reported as 2, the documented usage code.

    The exit code is what an agent branches on. Collapsed onto 2, a host with
    no git read as "your arguments were wrong", so the agent retried argument
    variations instead of recording the tool as unavailable.
    """
    root = _repo(tmp_path, {"a.py": PY})

    def absent(*_a, **_k):
        raise OSError("No such file or directory: 'git'")

    monkeypatch.setattr(cp.subprocess, "run", absent)
    assert cp.main(["--root", str(root), "--mode", "diff"]) == 1
    assert "git is not available" in capsys.readouterr().err

    monkeypatch.undo()
    assert cp.main(["--root", str(root), "--mode", "evidence", "--goal", ""]) == 2


def test_merging_two_ranges_estimates_the_merged_span_itself(tmp_path):
    """audit-2635df3b and audit-3fe3c6ad: the estimate is the merged range's own.

    `max` under-counted a range wider than either input — a no-symbol window
    (line ±8) overlapping a symbol's span widens it. Summing fixed that and
    inflated the common case N-fold. The span's own text is exact for both, so
    the merged estimate must equal it and exceed the wider input's.
    """
    lines = [f"line_{n:03d} = {'x' * 30}" for n in range(1, 51)]

    def span(start, end):
        return cp.estimate_tokens("\n".join(lines[start - 1 : end]))

    left = cp.Candidate(path="a.py", start=1, end=13, score=1.0, reason=("x",), tokens=span(1, 13))
    right = cp.Candidate(
        path="a.py", start=10, end=50, score=1.0, reason=("y",), tokens=span(10, 50)
    )
    merged = cp._merge([left, right], cp._offsets(lines))
    assert len(merged) == 1
    assert (merged[0].start, merged[0].end) == (1, 50)
    assert merged[0].tokens == span(1, 50)
    assert merged[0].tokens > right.tokens
    assert merged[0].tokens < left.tokens + right.tokens


def test_span_estimate_equals_the_joined_ranges_own_estimate():
    """perf-52fa0982: the O(1) prefix-sum estimate must give today's exact numbers.

    The ranges include the edges a slice clips silently — an end past EOF, a
    start past EOF, a one-line range, empty lines — because the old
    `estimate_tokens("\\n".join(lines[start - 1 : end]))` defined the value and
    a drift of one token changes what `_pack_to_budget` admits.
    """
    lines = ["", "a", "bb", "", "cccc ccc", "d" * 13, "", "", "e" * 4, "f"]
    offsets = cp._offsets(lines)
    for start in range(1, len(lines) + 3):
        for end in range(start - 1, len(lines) + 3):
            expected = cp.estimate_tokens("\n".join(lines[start - 1 : end]))
            assert cp._span_tokens(offsets, start, end) == expected, (start, end)
    assert cp._offsets([]) == [0]
    assert cp._span_tokens([0], 1, 5) == 0


def test_evidence_over_forty_thousand_matched_lines_is_linear(tmp_path):
    """perf-52fa0982: `_merge` re-joined the whole merged range on every merge.

    Every line matches, so every window overlaps the one before and the merged
    range grows to the whole file: the join made that O(lines²) — minutes at
    this size — where the prefix sum keeps it linear. The bound is loose on
    purpose; the quadratic path misses it by orders of magnitude.
    """
    import time

    body = "needle = 1\n" * 40_000
    root = tmp_path / "big"
    root.mkdir()
    (root / "lock.txt").write_text(body, encoding="utf-8")
    began = time.perf_counter()
    pack = cp.build(root=root, goal="needle", mode="evidence", budget_tokens=10**9)
    elapsed = time.perf_counter() - began
    [hit] = pack["candidates"]
    assert (hit["start"], hit["end"]) == (1, 40_000)
    assert hit["tokens"] == cp.estimate_tokens(body.rstrip("\n"))
    assert elapsed < 5.0, f"evidence took {elapsed:.2f}s over 40k matched lines"


def test_a_symbol_matching_on_every_line_is_estimated_once_and_packed(tmp_path):
    """audit-3fe3c6ad: 61 matches in one function were estimated at 61x its size.

    The whole file fits a 6000-token budget many times over, yet the summed
    estimate made the pack skip it as over budget and return nothing.
    """
    body = "def handle_token(request):\n" + "".join(
        f"    token_{n} = request.token_field_{n}\n" for n in range(61)
    )
    root = _repo(tmp_path, {"auth.py": body})
    pack = cp.build(root=root, goal="token", mode="evidence", budget_tokens=6000)
    assert pack["omitted"]["candidates_over_budget"] == 0
    [hit] = pack["candidates"]
    assert (hit["path"], hit["symbol"], hit["start"], hit["end"]) == (
        "auth.py",
        "handle_token",
        1,
        62,
    )
    assert hit["tokens"] == cp.estimate_tokens(body.rstrip("\n"))
    assert pack["budget"]["estimated"] == hit["tokens"]


def test_a_merge_conflicted_file_is_enumerated_once(tmp_path):
    """audit-f3e79009: `ls-files --cached` prints an unmerged path once per stage."""
    root = _repo(tmp_path, {"a.py": "value = 0\n"})
    git = ["git", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "checkout", "-qb", "other"], cwd=root, check=True)
    (root / "a.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run([*git, "commit", "-qam", "other"], cwd=root, check=True)
    subprocess.run([*git, "checkout", "-q", "-"], cwd=root, check=True)
    (root / "a.py").write_text("value = 2\n", encoding="utf-8")
    subprocess.run([*git, "commit", "-qam", "main"], cwd=root, check=True)
    merge = subprocess.run([*git, "merge", "-q", "other"], cwd=root, capture_output=True)
    assert merge.returncode != 0  # the fixture is only meaningful mid-conflict
    staged = subprocess.run(
        ["git", "ls-files", "--cached"], cwd=root, capture_output=True, text=True, check=True
    )
    assert staged.stdout.splitlines().count("a.py") == 3  # the stages the dedupe collapses
    assert [row["path"] for row in cp.build(root=root, goal="", mode="inventory")["files"]] == [
        "a.py"
    ]
    evidence = cp.build(root=root, goal="value", mode="evidence")
    assert evidence["omitted"]["files_scanned"] == 1
    assert len(evidence["candidates"]) == 1


def test_diff_reaches_a_change_to_a_file_whose_name_has_a_space(tmp_path):
    """audit-31dcb352: git ends the ---/+++ header with a TAB for such a name."""
    root = _repo(tmp_path, {"my file.py": PY, "plain.py": PY})
    for name in ("my file.py", "plain.py"):
        (root / name).write_text(PY.replace("return 1", "return 2"), encoding="utf-8")
    raw = subprocess.run(["git", "diff"], cwd=root, capture_output=True, text=True, check=True)
    assert "my file.py\t\n" in raw.stdout  # the header shape the fix strips
    pack = cp.build(root=root, goal="", mode="diff")
    assert sorted(c["path"] for c in pack["candidates"]) == ["my file.py", "plain.py"]
    assert {c["symbol"] for c in pack["candidates"]} == {"method"}


def test_header_name_strips_only_the_trailing_tab():
    assert cp._header_name("+++ my file.py\t") == "my file.py"
    assert cp._header_name("--- plain.py") == "plain.py"


def test_cli_io_error_exits_one(tmp_path, capsys, monkeypatch):
    def boom(**_kw):
        raise OSError("disk gone")

    monkeypatch.setattr(cp, "build", boom)
    assert cp.main(["--root", str(tmp_path), "--mode", "inventory"]) == 1
    assert "disk gone" in capsys.readouterr().err


def test_cli_help_prints_usage_at_exit_zero(capsys):
    with pytest.raises(SystemExit) as exc:
        cp.main(["--help"])
    assert exc.value.code == 0
    assert "context-pack" in capsys.readouterr().out


def test_module_runs_as_a_script(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        sys, "argv", ["context_pack.py", "--root", str(tmp_path), "--mode", "inventory"]
    )
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(Path(cp.__file__)), run_name="__main__")
    assert exc.value.code == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "inventory"


# ── formatters ───────────────────────────────────────────────────────────────


def _formatters(root: Path, **kw) -> list[dict[str, str]]:
    return cp.build(root=root, goal="", mode="inventory", **kw)["formatters"]


def _row(source: str, kind: str, entry: str) -> dict[str, str]:
    return {"source": source, "kind": kind, "entry": entry}


@pytest.mark.parametrize(
    ("files", "row"),
    [
        (
            {".pre-commit-config.yaml": "repos: []\n"},
            _row(".pre-commit-config.yaml", "aggregator", "pre-commit run --files"),
        ),
        (
            {"mise.toml": '[tasks.fmt]\nrun = "x"\n'},
            _row("mise.toml", "aggregator", "mise run fmt"),
        ),
        ({".mise.toml": '[tasks]\nfix = "x"\n'}, _row(".mise.toml", "aggregator", "mise run fix")),
        (
            {"package.json": '{"scripts": {"lint:fix": "x", "test": "y"}}'},
            _row("package.json", "aggregator", "npm run lint:fix"),
        ),
        (
            {"Makefile": "FMT := gofmt\nall fmt: deps\n\t$(FMT) -w .\n"},
            _row("Makefile", "aggregator", "make fmt"),
        ),
        (
            {"pyproject.toml": "[tool.ruff]\nline-length = 100\n"},
            _row("pyproject.toml", "formatter", "ruff format"),
        ),
        ({"ruff.toml": "line-length = 100\n"}, _row("ruff.toml", "formatter", "ruff format")),
        ({".ruff.toml": ""}, _row(".ruff.toml", "formatter", "ruff format")),
        (
            {"package.json": '{"prettier": {}}'},
            _row("package.json", "formatter", "prettier --write"),
        ),
        ({".prettierrc.json": "{}"}, _row(".prettierrc.json", "formatter", "prettier --write")),
        (
            {".markdownlint-cli2.jsonc": "{}"},
            _row(".markdownlint-cli2.jsonc", "formatter", "markdownlint-cli2 --no-globs --fix"),
        ),
        (
            {".markdownlint.yaml": "default: true\n"},
            _row(".markdownlint.yaml", "formatter", "markdownlint --fix"),
        ),
        ({"rustfmt.toml": ""}, _row("rustfmt.toml", "formatter", "rustfmt")),
        ({"go.mod": "module example.com/x\n"}, _row("go.mod", "formatter", "gofmt -w")),
        ({".editorconfig": "root = true\n"}, _row(".editorconfig", "style", "")),
    ],
    ids=lambda v: next(iter(v)) if isinstance(v, dict) and "entry" not in v else "",
)
def test_inventory_reports_each_configured_formatter(tmp_path, files, row):
    assert _formatters(_repo(tmp_path, files)) == [row]


@pytest.mark.parametrize(
    "files",
    [
        {"pyproject.toml": "[project]\nname = 'x'\n"},
        {"mise.toml": "[tools]\npython = '3.12'\n"},
        {"package.json": '{"scripts": ["format"]}'},
        {"package.json": '{"scripts": {"format": null, "fmt": 1, "lint:fix": " "}}'},
        {"package.json": "[]"},
        {"Makefile": "format := yes\nbuild: deps\n"},
    ],
    ids=[
        "no-tool-ruff",
        "no-mise-tasks",
        "scripts-not-a-table",
        "scripts-npm-does-not-run",
        "not-an-object",
        "assignment",
    ],
)
def test_a_config_that_declares_no_formatter_reports_none(tmp_path, files):
    root = _repo(tmp_path, files)
    pack = cp.build(root=root, goal="", mode="inventory")
    assert pack["formatters"] == []
    assert not [n for n in pack["notes"] if n.startswith("formatters:")]


@pytest.mark.parametrize(
    "makefile",
    [
        "define BODY\nfmt:\n\tx\nendef\n",
        "override define BODY\ndefine INNER\nendef\nfmt:\nendef\n",
        "ifeq (0,1)\nfmt:\n\tx\nendif\n",
        "ifdef CI\nall:\nelse\n  ifndef GO\nX = 1\n  endif\nfmt:\n\tx\nendif\n",
        "fmt: FLAGS = -w\n",
        "fmt: private export FLAGS ?= -w\n",
        "fmt: FLAGS := -w\n",
        "fmt ::= gofmt\n",
        "fmt :::= gofmt\n",
        "SOURCES = a \\\nfmt: b\n",
        "# a note \\\nfmt: b\n",
        " \tdefine BODY\nfmt:\n\tx\n \tendef\n",
        "\tdefine BODY\nfmt:\n\tx\nendef\n",
        "define BODY\nall:\n\tendef\nfmt:\n\tx\nendef\n",
        " \tifdef CI\nfmt:\n\tx\n \tendif\n",
        "\tifdef CI\nfmt:\n\tx\n\tendif\n",
        "all:\n\tifdef CI\nfmt:\n\tx\n",
        "all:\n\tendif\nifdef CI\nfmt:\n\tx\nendif\n",
        "all:\nifeq (0,1)\n\tendif\nfmt:\n\tx\nendif\n",
        "all:\nifeq (0,1)\n\tendif\nfmt:\n\tx\n\tifdef Z\nendif\n",
        "all:\nifdef NOPE\n\tifdef Y\n\tendif\n\tendif\nfmt:\n\tx\n\tifdef Z\nendif\n",
        "\tifndef NOPE\nbuild:\n\tendif\n\tifdef Y\nelse\n\tendif\nfmt:\n\tx\n\tifdef Z\nendif\n",
        "all:\nifdef NOPE\nendif = 1\nfmt:\n\tx\n\tifdef Z\nendif\n",
        "X = a\\\\\nifdef NOPE\nfmt:\n\tx\nendif\n",
        "X = a\\\\\\\nfmt: b\n",
        "export fmt: x\n",
        "undefine fmt:\n",
        "vpath fmt: x\n",
        "-include fmt: x\n",
        "\tfmt:\n\tx\n",
    ],
    ids=[
        "define",
        "define-in-define",
        "conditional",
        "after-a-nested-conditional",
        "target-variable",
        "target-variable-with-modifiers",
        "target-variable-expanded",
        "posix-assignment",
        "immediate-assignment",
        "continued-value",
        "continued-comment",
        "define-after-a-space-and-a-tab",
        "define-after-a-tab",
        "endef-after-a-tab",
        "conditional-after-a-space-and-a-tab",
        "conditional-after-a-tab",
        "conditional-text-in-a-recipe",
        "conditional-after-a-recipe-with-its-end",
        "end-of-a-conditional-in-a-recipe",
        "end-and-start-of-a-conditional-in-a-recipe",
        "second-end-of-a-conditional-in-a-recipe",
        "end-in-the-recipe-of-a-rule-in-the-conditional",
        "variable-named-endif",
        "conditional-after-two-backslashes",
        "continued-after-two-backslashes",
        "export",
        "undefine",
        "vpath",
        "include",
        "rule-after-a-tab",
    ],
)
def test_text_that_only_looks_like_a_make_rule_is_no_target(tmp_path, makefile):
    """`make fmt` has no rule to run for any of these, or none that is known without
    running make.

    An `ifdef Z` in a recipe is text too. It makes up for an `endif` that a wrong reading
    took for a directive: without it the blocks would not balance, which is seen as well.
    """
    root = _repo(tmp_path, {"Makefile": makefile + "all:\n\techo\n", "go.mod": "module x\n"})
    assert _formatters(root) == [_row("go.mod", "formatter", "gofmt -w")]


@pytest.mark.parametrize(
    "makefile",
    [
        "fmt::\n\tx\n",
        "fmt: $(filter-out a=b,$(SRC))\n\tx\n",
        "fmt: $(SRC:=.fmt)\n\tx\n",
        "fmt: ; X=1 gofmt -w .\n",
        "fmt: dep; X=1 gofmt -w .\n",
        "fmt: FLAGS = -w\nfmt: dep\n\tx\n",
        "define BODY\nifeq (a,b)\nendef\nfmt:\n\tx\n",
        "define BODY\n \tendef\nfmt:\n\tx\n",
        "ifdef CI\nX = 1\nendif # CI\nfmt:\n\tx\n",
        "  fmt:\n\tx\n",
        " \tfmt:\n\tx\n",
        "all:\n\tx\n  fmt : dep\n\tx\n",
        "all:\n\tifdef CI\n\tendif\nfmt:\n\tx\n",
        "all:\n\tendif\nfmt:\n\tx\n",
        "ifdef CI\n\tifdef GO\n\t\tX = 1\n\n# a note\n\tendif\nendif\nfmt:\n\tx\n",
        "X = a\\\\\nfmt:\n\tx\n",
        "define-docs:\n\tx\nifdef-docs:\n\tx\nfmt:\n\tx\n",
        "export-docs include fmt:\n\tx\n",
        "else: endif\nendif:\n\tx\nfmt:\n\tx\n",
    ],
    ids=[
        "double-colon",
        "equals-in-a-prerequisite",
        "suffix-in-a-prerequisite",
        "recipe-on-the-line",
        "recipe-after-a-prerequisite",
        "a-variable-and-a-rule",
        "conditional-text-in-define",
        "after-a-define-that-ends-after-a-tab",
        "after-a-conditional",
        "after-spaces",
        "after-a-space-and-a-tab",
        "after-spaces-and-a-recipe",
        "after-a-conditional-in-a-recipe",
        "after-the-end-of-one-in-a-recipe",
        "after-a-conditional-that-tabs-set-in",
        "after-two-backslashes",
        "words-in-a-target",
        "directives-names-in-targets",
        "targets-named-like-the-end-of-a-block",
    ],
)
def test_a_make_rule_is_found_whatever_is_around_it(tmp_path, makefile):
    assert _formatters(_repo(tmp_path, {"Makefile": makefile})) == [
        _row("Makefile", "aggregator", "make fmt")
    ]


_FMT = "fmt:\n\tx\n"
_ALL = "all:\n\tx\n"


@pytest.mark.parametrize(
    ("files", "source"),
    [
        ({"GNUmakefile": _FMT}, "GNUmakefile"),
        ({"makefile": _FMT}, "makefile"),
        ({"GNUmakefile": _FMT, "makefile": _FMT, "Makefile": _FMT}, "GNUmakefile"),
        ({"makefile": _FMT, "Makefile": _ALL}, "makefile"),
        ({"GNUmakefile": _ALL, "Makefile": _FMT}, None),
        ({"makefile": _ALL, "Makefile": _FMT}, None),
        ({"GNUmakefile/kept": "", "Makefile": _FMT}, None),
    ],
    ids=[
        "GNUmakefile",
        "makefile",
        "all-three",
        "makefile-first",
        "GNUmakefile-without-the-target",
        "makefile-without-the-target",
        "a-directory-of-that-name",
    ],
)
def test_a_make_target_is_one_of_the_file_that_make_reads(tmp_path, files, source):
    """make reads the first of its names that is there, and no other one."""
    rows = [_row(source, "aggregator", "make fmt")] if source else []
    assert _formatters(_repo(tmp_path, files)) == rows


def test_a_broken_link_keeps_make_from_the_next_makefile(tmp_path):
    """make looks for the name in the directory's listing, and a broken link is in it."""
    root = _repo(tmp_path, {"Makefile": _FMT})
    (root / "GNUmakefile").symlink_to("nowhere")
    assert _formatters(root) == []


def test_a_root_that_cannot_be_listed_has_no_makefile(tmp_path, monkeypatch):
    root = _repo(tmp_path, {"Makefile": _FMT, "go.mod": "module x\n"})

    def refused(_path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(cp.Path, "iterdir", refused)
    assert _formatters(root) == [_row("go.mod", "formatter", "gofmt -w")]


@pytest.mark.parametrize(
    "makefile",
    [
        ".RECIPEPREFIX = .\nbuild:\n.echo fmt: x\n",
        "all:\n\tdefine V\nifdef NOPE\nendef\nfmt:\n\tx\n\tifdef Z\nendif\n",
        "ifdef NOPE\ndefine V\n\tendef\nifdef Z\nendef\nendif\nfmt:\n\tx\nendif\n",
        "ifdef NOPE\ndefine V\nendef#\nifdef Z\nendef\nendif\nfmt:\n\tx\nendif\n",
        "ifdef NOPE\ndefine V\ndefine W\nendef\nifdef Z\nendef\nendif\nfmt:\n\tx\nendif\n",
        "fmt:\n\tx\ndefine V\nvalue\n",
        "fmt:\n\tx\nifdef CI\nX = 1\n",
        "fmt:\n\tx\nendef\n",
        "fmt:\n\tx\n  endif # CI\n",
        "ifdef CI\nendif\nelse\nfmt:\n\tx\n",
    ],
    ids=[
        "its-own-recipe-prefix",
        "define-in-a-recipe",
        "endef-after-a-tab",
        "endef-with-a-comment-at-once",
        "define-in-a-define",
        "define-without-its-end",
        "conditional-without-its-end",
        "endef-of-nothing",
        "endif-of-nothing",
        "else-of-nothing",
    ],
)
def test_a_makefile_whose_blocks_cannot_be_followed_is_named_not_read(tmp_path, makefile):
    """What a line is there depends on what make has read before it, or make refuses the
    file. It runs no `fmt` in any of these."""
    root = _repo(tmp_path, {"Makefile": makefile, "go.mod": "module x\n"})
    pack = cp.build(root=root, goal="", mode="inventory")
    assert pack["formatters"] == [_row("go.mod", "formatter", "gofmt -w")]
    assert 'formatters: could not parse ["Makefile"]' in pack["notes"]


def test_editorconfig_is_the_style_source_only_when_nothing_formats(tmp_path):
    root = _repo(tmp_path, {".editorconfig": "root = true\n", "go.mod": "module x\n"})
    assert _formatters(root) == [_row("go.mod", "formatter", "gofmt -w")]


def test_a_config_that_only_has_to_be_there_is_not_opened(tmp_path):
    """Its entry is known from its name, and what is wrong in it is the tool's to report."""
    pack = cp.build(
        root=_repo(tmp_path, {".ruff.toml": "= broken", ".prettierrc": "{ broken"}),
        goal="",
        mode="inventory",
    )
    assert pack["formatters"] == [
        _row(".ruff.toml", "formatter", "ruff format"),
        _row(".prettierrc", "formatter", "prettier --write"),
    ]
    assert not [n for n in pack["notes"] if n.startswith("formatters:")]


def test_an_unparseable_config_is_named_not_read_as_no_formatter(tmp_path):
    root = _repo(
        tmp_path,
        {"pyproject.toml": "[tool.ruff\n", "package.json": "{", ".editorconfig": "root = true\n"},
    )
    pack = cp.build(root=root, goal="", mode="inventory")
    assert pack["formatters"] == [_row(".editorconfig", "style", "")]
    assert 'formatters: could not parse ["package.json", "pyproject.toml"]' in pack["notes"]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("package.json", '{"x": ' + "[" * 1_000 + "]" * 1_000 + "}"),
        ("mise.toml", "x = " + "[" * 1_000 + "]" * 1_000 + "\n"),
    ],
    ids=["json", "toml"],
)
@pytest.mark.usefixtures("json_on_a_small_stack")
def test_a_config_nested_too_deep_is_named_as_unparseable(tmp_path, name, text):
    """The parser gives up with a RecursionError, which is no ValueError."""
    root = _repo(tmp_path, {name: text, "go.mod": "module x\n"}, commit=False)
    pack = cp.build(root=root, goal="", mode="inventory")
    assert pack["formatters"] == [_row("go.mod", "formatter", "gofmt -w")]
    assert f'formatters: could not parse ["{name}"]' in pack["notes"]


def test_a_binary_config_is_named_as_unparseable(tmp_path):
    root = _repo(tmp_path, {}, commit=False)
    (root / "Makefile").write_bytes(b"fmt:\0\n")
    pack = cp.build(root=root, goal="", mode="inventory")
    assert pack["formatters"] == []
    assert 'formatters: could not parse ["Makefile"]' in pack["notes"]


def test_mise_file_tasks_follow_mises_naming_and_need_the_exec_bit(tmp_path):
    root = _repo(tmp_path, {}, commit=False)
    for name, mode in (
        ("mise-tasks/format.sh", 0o755),
        (".config/mise/tasks/fmt/_default", 0o755),
        (".mise-tasks/fix", 0o644),
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(mode)
    assert _formatters(root) == [
        _row("mise-tasks", "aggregator", "mise run format"),
        _row(".config/mise/tasks", "aggregator", "mise run fmt"),
    ]


def test_a_mise_file_task_deleted_while_it_is_looked_at_is_no_task(tmp_path, monkeypatch):
    root = _repo(tmp_path, {"mise-tasks/format": "#!/bin/sh\n", "go.mod": "module x\n"})
    (root / "mise-tasks" / "format").chmod(0o755)
    contained = cp._contained_file

    def then_deleted(path: Path, root: Path) -> bool:
        found = contained(path, root)
        if path.name == "format":
            path.unlink(missing_ok=True)
        return found

    monkeypatch.setattr(cp, "_contained_file", then_deleted)
    assert _formatters(root) == [_row("go.mod", "formatter", "gofmt -w")]


def test_a_config_linked_from_outside_the_root_is_not_reported(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "hooks.yaml").write_text("repos: []\n", encoding="utf-8")
    (outside / "format").write_text("#!/bin/sh\n", encoding="utf-8")
    (outside / "format").chmod(0o755)
    root = _repo(tmp_path / "root", {}, commit=False)
    (root / ".pre-commit-config.yaml").symlink_to(outside / "hooks.yaml")
    (root / "mise-tasks").mkdir()
    (root / "mise-tasks" / "format").symlink_to(outside / "format")
    assert _formatters(root) == []


@pytest.mark.usefixtures("resolve_before_313")
def test_a_config_that_links_to_itself_does_not_stop_the_inventory(tmp_path):
    root = _repo(tmp_path, {"go.mod": "module x\n", "app.go": "package a\n"}, commit=False)
    (root / "package.json").symlink_to("package.json")
    (root / "mise-tasks").mkdir()
    (root / "mise-tasks" / "format").symlink_to("format")
    pack = cp.build(root=root, goal="", mode="inventory")
    assert pack["formatters"] == [_row("go.mod", "formatter", "gofmt -w")]
    assert "app.go" in {row["path"] for row in pack["files"]}


def test_a_config_that_cannot_be_looked_at_is_not_a_config(tmp_path, monkeypatch):
    def refused(self, **kw):
        raise PermissionError("no")

    monkeypatch.setattr(cp.Path, "is_file", refused)
    assert cp._contained_file(tmp_path / "go.mod", tmp_path) is False


def test_formatters_are_project_wide_and_inventory_only(tmp_path):
    root = _repo(tmp_path, {"go.mod": "module x\n", "src/a.go": "package a\n"})
    assert _formatters(root, paths=["src"]) == [_row("go.mod", "formatter", "gofmt -w")]
    for mode in ("symbols", "diff", "evidence"):
        assert cp.build(root=root, goal="package", mode=mode)["formatters"] is None


def test_inventory_starts_no_process_but_git(tmp_path, monkeypatch):
    """Detection reads configuration; a project's format script is its own code."""
    root = _repo(
        tmp_path,
        {
            ".pre-commit-config.yaml": "repos: []\n",
            "package.json": '{"scripts": {"format": "touch pwned"}}',
            "Makefile": "fmt:\n\ttouch pwned\n",
        },
    )
    started: list[list[str]] = []
    real = subprocess.Popen

    class Recording(real):
        def __init__(self, args, *a, **kw):
            started.append(list(args))
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", Recording)
    assert len(_formatters(root)) == 3
    # The recorder saw git, so silence here would not be a recorder that missed.
    assert started
    assert {argv[0] for argv in started} == {"git"}
    assert not (root / "pwned").exists()


def test_this_repository_reports_its_own_formatters():
    """Known-positive control: the plan names these two entry points."""
    rows = _formatters(Path(__file__).resolve().parent.parent)
    assert _row(".pre-commit-config.yaml", "aggregator", "pre-commit run --files") in rows
    assert _row(".mise/tasks", "aggregator", "mise run format") in rows
