"""Tests for skills/nitpicker/scripts/check-agent-instructions.py."""

import json
import runpy
import sys
from pathlib import Path

import pytest
from _loader import load_path

_TOOL = (
    Path(__file__).parent.parent
    / "skills"
    / "nitpicker"
    / "scripts"
    / "check-agent-instructions.py"
)
_mod = load_path("check_agent_instructions", _TOOL)


def _workspace(root: Path, claude: str = "", agents: str = "", rules: dict | None = None) -> Path:
    """Build an agent workspace: root files plus an optional rules directory."""
    if claude:
        (root / "CLAUDE.md").write_text(claude, encoding="utf-8")
    if agents:
        (root / "AGENTS.md").write_text(agents, encoding="utf-8")
    for name, body in (rules or {}).items():
        d = root / ".claude" / "rules"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(body, encoding="utf-8")
    return root


class TestInstructionCounting:
    """What counts as a directive, and what is markup or sample text around one."""

    def test_counts_list_items_and_imperatives_only(self, tmp_path):
        """Prose that mentions a rule is not a rule.

        The verb set is closed rather than "any sentence" because an open one
        counts narration, and the budget then measures prose volume instead of
        instruction load.
        """
        text = (
            "# Title\n\n"
            "- A bullet counts.\n"
            "1. A numbered item counts.\n"
            "Never do this — an imperative counts.\n"
            "This sentence merely describes the rule and does not count.\n"
        )
        assert _mod._count_instructions(text) == 3

    def test_fenced_code_tables_and_quotes_are_not_instructions(self, tmp_path):
        """A code sample is full of lines that look imperative and are not.

        Counting them would make any file with examples read as over budget,
        which is backwards: examples are what stop a rule needing more prose.
        """
        text = (
            "# T\n\n"
            "```bash\n- not a bullet\nNever run this\n```\n"
            "| col | col |\n"
            "> quoted line\n"
            "- one real bullet\n"
        )
        assert _mod._count_instructions(text) == 1

    def test_a_directive_in_a_table_row_or_a_quote_is_counted(self, tmp_path):
        """Markup is not a loophole: an agent reads a quoted or tabulated rule too.

        Excluding every table and blockquote line made the budget evadable by
        reformatting — 200 directives moved into a table counted zero and passed
        a gate the same 200 bullets blocked. Only the *first* cell is judged, and
        only against the imperative verbs, so a reference table like the one in
        counts-in-prose.md still counts nothing.
        """
        text = (
            "# T\n\n"
            "| Rule | Why |\n"
            "| --- | --- |\n"
            "| Always run the tests. | reason |\n"
            "| Never skip the gate. | reason |\n"
            "> Use the shipped CLI.\n"
        )
        assert _mod._count_instructions(text) == 3

    def test_a_table_header_is_not_counted_as_its_own_directive(self, tmp_path):
        """The header names the columns; the delimiter row proves it was a header."""
        text = "# T\n\n| Use | When |\n| --- | --- |\n| Run the gate. | before a commit |\n"
        assert _mod._count_instructions(text) == 1

    def test_unclosed_fence_swallows_the_rest(self, tmp_path):
        """An unterminated fence must not silently re-enable counting.

        check-rules-anatomy.py flags the unterminated fence itself; here the
        safe reading is to count nothing after it rather than count a code
        sample as instructions.
        """
        text = "# T\n\n- counted\n```\n- inside an unclosed fence\nNever counted\n"
        assert _mod._count_instructions(text) == 1


class TestSymlinkConfinement:
    """A rules directory that links outside the project is not ours to read.

    check-rules-anatomy.py refuses the same shape under `contain`; these two
    analyzers scan the same directories and must answer the same way, or the
    hardened one is bypassed by calling the other.
    """

    def _escaping_workspace(self, tmp_path) -> tuple[Path, Path]:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "leaked.md").write_text("# Leaked\n\n- Never read me.\n", encoding="utf-8")
        proj = tmp_path / "proj"
        (proj / ".claude").mkdir(parents=True)
        (proj / "CLAUDE.md").write_text("# C\n\n- One real rule.\n", encoding="utf-8")
        (proj / ".claude" / "rules").symlink_to(outside, target_is_directory=True)
        return proj, outside

    def test_contained_run_reports_the_escape_and_does_not_read_it(self, tmp_path, monkeypatch):
        """Absence from the report is not proof the file was left unread.

        The disclosure this guards is the read itself, so the read is what the
        test watches: a report could omit the content while the scan had already
        pulled it into memory.
        """
        proj, outside = self._escaping_workspace(tmp_path)
        read: list[Path] = []
        real = _mod.Path.read_text
        monkeypatch.setattr(
            _mod.Path,
            "read_text",
            lambda self, *a, **k: (read.append(self), real(self, *a, **k))[1],
        )

        report, _ = _mod.check(proj, contain=proj.resolve())

        assert (outside / "leaked.md").resolve() not in [p.resolve() for p in read]
        escapes = [f for f in report["findings"] if f["code"] == "symlink_escapes_root"]
        # The link is named; the files behind it are neither read nor enumerated.
        assert [f["file"] for f in escapes] == [".claude/rules"]
        assert "leaked.md" not in json.dumps(report)

    def test_an_uncontained_run_still_follows_a_shared_rules_symlink(self, tmp_path):
        proj, _ = self._escaping_workspace(tmp_path)
        report, _ = _mod.check(proj)
        assert any("leaked.md" in f["file"] for f in report["files"])

    def test_no_boundary_means_nothing_escapes(self, tmp_path):
        assert _mod._escaping([tmp_path / "a.md"], None) == []

    def test_a_path_that_cannot_be_resolved_counts_as_escaping(self, tmp_path, monkeypatch):
        """An unreadable link is one this check cannot vouch for, so it is refused.

        Admitting it would make the boundary depend on the filesystem answering.
        """
        monkeypatch.setattr(
            _mod.Path, "resolve", lambda self: (_ for _ in ()).throw(OSError("nope"))
        )
        target = tmp_path / "a.md"
        assert _mod._escaping([target], tmp_path) == [target]

    def test_the_label_names_the_file_when_no_ancestor_is_a_link(self, tmp_path):
        """Reached only when the boundary is narrower than the project root.

        The label exists to name the link that carried a path out; with no link
        in the path there is nothing to name but the file itself.
        """
        assert _mod._escape_label(tmp_path / "a" / "b.md", tmp_path) == "a/b.md"


class TestLoadedFiles:
    """Which files enter the set, and that each enters it once."""

    def test_finds_root_files_and_rules_without_duplicates(self, tmp_path):
        """Order is not guaranteed across harnesses, so the set is compared sorted."""
        _workspace(tmp_path, claude="# C\n", agents="# A\n", rules={"a.md": "# R\n"})
        names = [p.name for p in _mod.loaded_files(tmp_path)]
        assert sorted(names) == ["AGENTS.md", "CLAUDE.md", "a.md"]

    def test_absent_files_are_skipped(self, tmp_path):
        """A pattern that matches nothing contributes nothing — absence is not an error here."""
        _workspace(tmp_path, claude="# C\n")
        assert [p.name for p in _mod.loaded_files(tmp_path)] == ["CLAUDE.md"]

    def test_one_file_matched_by_two_patterns_is_counted_once(self, tmp_path, monkeypatch):
        """No shipped pattern pair overlaps today, so this pins the contract
        rather than a current behaviour: the next entry added to _HARNESSES must
        not be able to double a file's instructions into the shared budget.
        """
        monkeypatch.setattr(_mod, "_HARNESSES", {"A": ("R.md", "*.md"), "B": ("R.md",)})
        (tmp_path / "R.md").write_text("# R\n\n- Never do the bad thing.\n", encoding="utf-8")

        assert [p.name for p in _mod.loaded_files(tmp_path)] == ["R.md"]
        assert _mod.check(tmp_path)[0]["total_instructions"] == 1


class TestHarnessCoverage:
    """This tool audits somebody else's repo, so it may not assume their agent.

    A file set hardcoded to Claude Code answered "not an agent workspace" for
    every one of the harnesses below — telling a user their agent config was not
    agent config, which is the one answer that is never useful.
    """

    @pytest.mark.parametrize(
        ("harness", "rel"),
        [
            ("Claude Code", "CLAUDE.md"),
            ("Claude Code", ".claude/rules/a.md"),
            ("Cursor", ".cursorrules"),
            ("Cursor", ".cursor/rules/main.mdc"),
            ("GitHub Copilot", ".github/copilot-instructions.md"),
            ("GitHub Copilot", ".github/instructions/py.instructions.md"),
            ("Gemini CLI", "GEMINI.md"),
            ("Windsurf", ".windsurfrules"),
            ("Cline", ".clinerules"),
            ("Zed", ".rules"),
            ("Aider", "CONVENTIONS.md"),
            ("Continue", ".continuerules"),
            ("cross-agent", "AGENTS.md"),
        ],
    )
    def test_each_harness_is_audited_from_its_own_file(self, tmp_path, harness, rel):
        """One file from one harness is enough to make a workspace.

        None of these may fall through to "not an agent workspace", which is
        the answer every non-Claude harness used to get.
        """
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("# R\n\n- Never do the bad thing.\n", encoding="utf-8")

        report, _ = _mod.check(tmp_path)
        assert report["harnesses"] == [harness]
        assert report["total_instructions"] == 1

    def test_a_repo_serving_several_agents_counts_one_shared_budget(self, tmp_path):
        """Files for different agents still compete for one window, so the
        budget is the union rather than a per-harness tally."""
        for rel in ("CLAUDE.md", "AGENTS.md", ".cursorrules"):
            (tmp_path / rel).write_text("# R\n\n- Never do the bad thing.\n", encoding="utf-8")

        report, _ = _mod.check(tmp_path)
        assert report["harnesses"] == ["Claude Code", "Cursor", "cross-agent"]
        assert report["total_instructions"] == 3

    def test_a_directory_named_like_an_instruction_file_is_not_one(self, tmp_path):
        """`.rules/` as a directory is not Zed's `.rules` file. Globbing without
        the is_file() test would hand a directory to read_text()."""
        (tmp_path / ".rules").mkdir()
        (tmp_path / "CLAUDE.md").write_text("# C\n", encoding="utf-8")

        assert _mod.check(tmp_path)[0]["harnesses"] == ["Claude Code"]


class TestDuplicateGrading:
    """A duplicate is graded by whether one session ever holds both copies."""

    def test_two_files_of_one_harness_contradict_each_other(self, tmp_path):
        """Both files load in the same session, so the duplicate is a genuine second source."""
        line = "- Never commit a credential to this repository, ever.\n"
        _workspace(tmp_path, claude="# C\n\n" + line, rules={"a.md": "# R\n\n" + line})

        f = next(
            x for x in _mod.check(tmp_path)[0]["findings"] if x["code"] == "cross_file_duplicate"
        )
        assert f["severity"] == "Medium"
        assert "single session" in f["detail"]

    def test_a_mirror_for_another_agent_is_drift_not_contradiction(self, tmp_path):
        """.github/copilot-instructions.md exists *because* Copilot does not read
        CLAUDE.md. Calling that one window holding two competing rules states
        something false about a duplication that is deliberate."""
        line = "- Never commit a credential to this repository, ever.\n"
        (tmp_path / "CLAUDE.md").write_text("# C\n\n" + line, encoding="utf-8")
        copilot = tmp_path / ".github" / "copilot-instructions.md"
        copilot.parent.mkdir(parents=True)
        copilot.write_text("# C\n\n" + line, encoding="utf-8")

        f = next(
            x for x in _mod.check(tmp_path)[0]["findings"] if x["code"] == "cross_file_duplicate"
        )
        assert f["severity"] == "Low"
        assert "no session holds both" in f["detail"]

    def test_agents_md_co_loads_with_every_harness(self, tmp_path):
        """The exception in the other direction: near enough every agent reads
        AGENTS.md, so a duplicate against it is a real same-session conflict."""
        line = "- Never commit a credential to this repository, ever.\n"
        (tmp_path / "AGENTS.md").write_text("# A\n\n" + line, encoding="utf-8")
        (tmp_path / ".cursorrules").write_text("# C\n\n" + line, encoding="utf-8")

        f = next(
            x for x in _mod.check(tmp_path)[0]["findings"] if x["code"] == "cross_file_duplicate"
        )
        assert f["severity"] == "Medium"

    def test_a_third_copy_is_graded_against_every_prior_owner(self, tmp_path):
        """audit-9cc56f15: `.cursorrules` and `x.mdc` share a Cursor session, but the
        third copy was graded against CLAUDE.md alone and came out Low."""
        line = "- Never commit a credential to this repository, ever.\n"
        (tmp_path / "CLAUDE.md").write_text("# C\n\n" + line, encoding="utf-8")
        (tmp_path / ".cursorrules").write_text("# C\n\n" + line, encoding="utf-8")
        mdc = tmp_path / ".cursor" / "rules" / "x.mdc"
        mdc.parent.mkdir(parents=True)
        mdc.write_text("# X\n\n" + line, encoding="utf-8")

        f = next(
            x
            for x in _mod.check(tmp_path)[0]["findings"]
            if x["code"] == "cross_file_duplicate" and x["file"] == ".cursor/rules/x.mdc"
        )
        assert f["severity"] == "Medium"
        assert ".cursorrules" in f["detail"]


class TestNestedRuleDirectories:
    """audit-9efa98a4: a one-level glob took a subdirectory out of the budget."""

    def test_a_rule_in_a_subdirectory_counts_against_the_budget(self, tmp_path):
        _workspace(tmp_path, claude="# C\n")
        nested = tmp_path / ".claude" / "rules" / "sub" / "n.md"
        nested.parent.mkdir(parents=True)
        nested.write_text("".join(f"- Always rule {i}.\n" for i in range(200)), encoding="utf-8")

        report, blocking = _mod.check(tmp_path)
        assert ".claude/rules/sub/n.md" in {f["file"] for f in report["files"]}
        assert blocking is True

    def test_other_harness_rule_directories_recurse_too(self, tmp_path):
        mdc = tmp_path / ".cursor" / "rules" / "team" / "x.mdc"
        mdc.parent.mkdir(parents=True)
        mdc.write_text("- Always x.\n", encoding="utf-8")
        assert _mod.detect(tmp_path) == {"Cursor": [mdc]}


class TestPathScopedFilesLeaveTheBudget:
    """A `paths:`-scoped rule loads only when a matching file is read, so it
    spends no always-loaded budget. Counting it also made the tool's own
    remediation — move what is situational into a path-scoped rule file —
    unable to lower the number it was printed against."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("# R\n\n- Never x.\n", False),
            ("---\nname: r\n---\n\n# R\n", False),
            ("---\npaths:\n  - 'src/**'\n---\n\n# R\n", True),
            ('---\npaths: ["src/**"]\n---\n\n# R\n', True),
            ("---\npaths:\n---\n\n# R\n", False),
            ("---\npaths: []\n---\n\n# R\n", False),
            # A commented list is still a list. `\s*` stops at the `#`, so the
            # file read as unscoped and was counted against a budget it is
            # exempt from — a false budget failure, not a missed one.
            ("---\npaths:\n  # only TypeScript\n  - 'src/**'\n---\n\n# R\n", True),
            ("---\npaths:\n\n  # note\n  - 'src/**'\n---\n\n# R\n", True),
            ("---\npaths:\n  # nothing yet\n---\n\n# R\n", False),
            ("---\npaths:\nname: x\n---\n\n# R\n", False),
        ],
    )
    def test_detects_a_non_empty_paths_declaration(self, text, expected):
        """Only a list with at least one item scopes anything; an empty `paths:` scopes nothing and
        must not exempt the file.
        """
        assert _mod.is_path_scoped(text) is expected

    def test_a_scoped_rule_is_excluded_from_the_total_and_reported_separately(self, tmp_path):
        """The exclusion has to be visible, or a reader cannot tell a small budget from a narrow
        scan.
        """
        _workspace(
            tmp_path,
            claude="# C\n\n- Never do the always thing.\n",
            rules={"scoped.md": "---\npaths:\n  - 'src/**'\n---\n\n- Never do the scoped thing.\n"},
        )
        report, _ = _mod.check(tmp_path)

        assert report["total_instructions"] == 1
        assert report["path_scoped_instructions"] == 1
        scoped = next(f for f in report["files"] if f["file"].endswith("scoped.md"))
        assert scoped["path_scoped"] is True

    def test_frontmatter_list_items_are_not_counted_as_directives(self, tmp_path):
        """`paths:` entries are list items, so counting them scored a rule file
        for the very scoping that exempts it — and any frontmatter list inflates
        the budget it is measured against."""
        _workspace(
            tmp_path,
            claude="---\ntags:\n  - one\n  - two\n  - three\n---\n\n- Never do the thing.\n",
        )
        assert _mod.check(tmp_path)[0]["total_instructions"] == 1

    def test_unterminated_frontmatter_scans_the_whole_file(self, tmp_path):
        """An opening `---` with no close is malformed, not a licence to skip
        the file — treating the whole body as frontmatter would exempt it from
        every check at once."""
        _workspace(tmp_path, claude="---\nname: broken\n\n- Never do the thing.\n")
        assert _mod.check(tmp_path)[0]["total_instructions"] == 1

    def test_a_scoped_file_is_still_scanned_for_other_defects(self, tmp_path):
        """Leaving the budget is not leaving the audit: the file still loads
        when its paths match, so a duplicate in it still contradicts."""
        line = "- Never commit a credential to this repository, ever.\n"
        _workspace(
            tmp_path,
            claude="# C\n\n" + line,
            rules={"scoped.md": "---\npaths:\n  - 'src/**'\n---\n\n" + line},
        )
        codes = [f["code"] for f in _mod.check(tmp_path)[0]["findings"]]
        assert "cross_file_duplicate" in codes


class TestCommandFileStaysInSync:
    """`agent-rules.md` tells an agent which files to find by hand; this tool
    finds them by pattern. When the two disagree, the manual steps skip a file
    the tool still reports on, and the run reads as complete."""

    _DOC = Path(__file__).parent.parent / "skills" / "nitpicker" / "commands" / "agent-rules.md"

    def test_every_root_file_the_tool_knows_is_named_in_the_harness_table(self):
        """The command tells an agent which files to find by hand; drift here means the manual steps
        skip a file the tool still scores.
        """
        doc = self._DOC.read_text(encoding="utf-8")
        missing = [p for p in sorted(_mod._ROOT_FILES) if f"`{p}`" not in doc]
        assert not missing, f"Harness scope table omits root instruction files: {missing}"

    def test_every_rules_directory_glob_is_named_in_the_harness_table(self):
        """Same contract as the root files, for the directory half of the table."""
        doc = self._DOC.read_text(encoding="utf-8")
        dirs = {
            p.split("/*")[0] + "/" for pats in _mod._HARNESSES.values() for p in pats if "*" in p
        }
        missing = [d for d in sorted(dirs) if f"`{d}`" not in doc]
        assert not missing, f"Harness scope table omits rules directories: {missing}"


class TestImports:
    """`@path.md` imports are pulled in as though pasted at that point, and a
    target that does not resolve is skipped in silence — the author sees the rule
    referenced in their own file and never learns it was never loaded."""

    def _codes(self, tmp_path):
        """The import-related finding codes for a workspace, in report order."""
        return [f["code"] for f in _mod.check(tmp_path)[0]["findings"] if "import" in f["code"]]

    def test_a_missing_target_blocks(self, tmp_path):
        """A rule that silently never loads is not a warning, so this is the one import defect that
        fails the gate.
        """
        (tmp_path / "CLAUDE.md").write_text(
            "# C\n\nSee @docs/missing.md for the rest.\n", encoding="utf-8"
        )
        report, blocking = _mod.check(tmp_path)

        f = next(x for x in report["findings"] if x["code"] == "dangling_import")
        assert f["severity"] == "High"
        assert blocking is True, "a rule that silently never loads is not a warning"

    @pytest.mark.usefixtures("resolve_before_313")
    def test_an_import_of_a_symlink_loop_is_a_missing_target(self, tmp_path):
        """`Path.resolve` raises RuntimeError on a loop before Python 3.13, so the
        whole check failed and no other file was judged."""
        (tmp_path / "loop.md").symlink_to("loop.md")
        (tmp_path / "CLAUDE.md").write_text("# C\n\n@loop.md\n", encoding="utf-8")

        assert self._codes(tmp_path) == ["dangling_import"]

    def test_a_resolving_import_is_not_a_finding(self, tmp_path):
        """An import that resolves is ordinary composition and must stay silent."""
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "extra.md").write_text(
            "# E\n\n- Always run tests.\n", encoding="utf-8"
        )
        (tmp_path / "CLAUDE.md").write_text("# C\n\n@docs/extra.md\n", encoding="utf-8")

        assert self._codes(tmp_path) == []

    def test_an_import_inside_an_imported_file_is_followed(self, tmp_path):
        """The defect one level down is the same defect, and the file holding it
        is not in the always-loaded set — nothing else would ever read it."""
        (tmp_path / "a.md").write_text("# A\n\n@missing.md\n", encoding="utf-8")
        (tmp_path / "CLAUDE.md").write_text("# C\n\n@a.md\n", encoding="utf-8")

        f = next(x for x in _mod.check(tmp_path)[0]["findings"] if x["code"] == "dangling_import")
        assert f["file"] == "a.md"

    def test_a_cycle_is_reported_once_at_the_closing_edge(self, tmp_path):
        """Reported at the edge that closes the loop, so one cycle yields one finding rather than
        one
        per file on it.
        """
        (tmp_path / "CLAUDE.md").write_text("# C\n\n@a.md\n", encoding="utf-8")
        (tmp_path / "a.md").write_text("# A\n\n@b.md\n", encoding="utf-8")
        (tmp_path / "b.md").write_text("# B\n\n@a.md\n", encoding="utf-8")

        assert self._codes(tmp_path) == ["circular_import"]

    def test_one_cycle_named_twice_is_reported_once(self, tmp_path):
        """Repeating the same import on two lines is one cycle, not two. Keyed on
        the line instead of the edge, a file that references its partner several
        times would report the same loop once per mention."""
        (tmp_path / "CLAUDE.md").write_text("# C\n\n@a.md\n", encoding="utf-8")
        (tmp_path / "a.md").write_text("# A\n\n@b.md\n", encoding="utf-8")
        (tmp_path / "b.md").write_text("# B\n\n@a.md\n\nand again @a.md\n", encoding="utf-8")

        assert self._codes(tmp_path) == ["circular_import"]

    def test_a_diamond_is_not_a_cycle(self, tmp_path):
        """Two files importing one third is ordinary sharing. Reporting it would
        make the check unusable on any repo that factors its rules out."""
        (tmp_path / "shared.md").write_text("# S\n\n- Never skip the gate.\n", encoding="utf-8")
        for name in ("a.md", "b.md"):
            (tmp_path / name).write_text(f"# {name}\n\n@shared.md\n", encoding="utf-8")
        (tmp_path / "CLAUDE.md").write_text("# C\n\n@a.md\n\n@b.md\n", encoding="utf-8")

        assert self._codes(tmp_path) == []

    def _chain(self, tmp_path, length):
        """CLAUDE.md -> l1 -> ... -> l<length>, each importing the next."""
        (tmp_path / "CLAUDE.md").write_text("# C\n\n@l1.md\n", encoding="utf-8")
        for i in range(1, length):
            (tmp_path / f"l{i}.md").write_text(f"# L{i}\n\n@l{i + 1}.md\n", encoding="utf-8")
        (tmp_path / f"l{length}.md").write_text("# L\n\n- Never do it.\n", encoding="utf-8")

    def test_a_chain_past_the_harness_limit_is_reported(self, tmp_path):
        """The sixth file is not reported as skipped by the harness — it simply
        never arrives, the same silence as a dangling target one hop further."""
        self._chain(tmp_path, 6)

        f = next(x for x in _mod.check(tmp_path)[0]["findings"] if x["code"] == "import_too_deep")
        assert f["file"] == "l6.md"
        assert "CLAUDE.md → l1.md" in f["detail"], "the chain must name how it got there"

    def test_a_chain_at_the_limit_is_not_reported(self, tmp_path):
        """The boundary itself still loads; only the hop past it is lost."""
        self._chain(tmp_path, 5)
        assert "import_too_deep" not in self._codes(tmp_path)

    def test_depth_does_not_double_report_a_shared_deep_file(self, tmp_path):
        """Two chains reaching the same too-deep file are one problem with that
        file, not two."""
        self._chain(tmp_path, 6)
        (tmp_path / "CLAUDE.md").write_text("# C\n\n@l1.md\n\n@alt.md\n", encoding="utf-8")
        (tmp_path / "alt.md").write_text("# A\n\n@l2.md\n", encoding="utf-8")

        assert self._codes(tmp_path).count("import_too_deep") == 1

    def test_a_cycle_is_not_also_reported_as_too_deep(self, tmp_path):
        """Walking a cycle would recurse until the depth limit tripped, turning
        one circular_import into a depth finding as well."""
        (tmp_path / "CLAUDE.md").write_text("# C\n\n@a.md\n", encoding="utf-8")
        (tmp_path / "a.md").write_text("# A\n\n@b.md\n", encoding="utf-8")
        (tmp_path / "b.md").write_text("# B\n\n@a.md\n", encoding="utf-8")

        assert self._codes(tmp_path) == ["circular_import"]

    def test_a_home_relative_import_is_left_alone(self, tmp_path):
        """`@~/rules.md` points outside the repository at whichever machine runs
        the agent, so its absence here says nothing about whether it resolves
        there — reporting it would be a guess dressed as a finding."""
        (tmp_path / "CLAUDE.md").write_text("# C\n\n@~/personal/rules.md\n", encoding="utf-8")
        assert self._codes(tmp_path) == []

    def test_rel_to_elides_a_path_outside_the_root_rather_than_leaking_it(self, tmp_path):
        """The guard behind the import walk must not re-open the disclosure.

        Nothing reaches this branch through `check()` any more — escaping imports
        are refused before they are followed — but a symlinked instruction file
        could still resolve outside, and the fallback used to return `str(path)`,
        putting the server's absolute path and the account name in it into a
        finding. Exercised directly because the reachable paths no longer cover it.
        """
        assert _mod._rel_to(Path("/etc/hostname.md"), tmp_path) == "<outside project root>"
        inside = tmp_path / "a" / "b.md"
        assert _mod._rel_to(inside, tmp_path) == "a/b.md"

    @pytest.mark.parametrize(
        "spelling",
        ["@../outside/shared.md", "@/etc/hostname.md"],
        ids=["dot-dot", "absolute"],
    )
    def test_an_import_outside_the_project_is_reported_and_not_followed(self, tmp_path, spelling):
        """An escaping import is named, never opened.

        This replaces a test that asserted the opposite — that the outside file
        was followed and the finding carried its absolute path. That behaviour
        was the defect: the walk reads each imported file to follow its own
        imports, so an unconfined resolve made this an arbitrary-`.md` reader
        driven by repository content, and `_rel_to` then put the server's real
        filesystem path into the report. Through `np_check_agent_instructions`
        both crossed the confinement the MCP server documents.

        Parametrised over both spellings because `..` and an absolute path reach
        the same `resolve()` by different routes, and a containment check that
        only normalises relative paths would pass one and fail the other.
        """
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "shared.md").write_text("# S\n\n@nope.md\n", encoding="utf-8")
        root = tmp_path / "repo"
        root.mkdir()
        (root / "CLAUDE.md").write_text(f"# C\n\n{spelling}\n", encoding="utf-8")

        report = _mod.check(root)[0]
        codes = [x["code"] for x in report["findings"]]
        assert "escaping_import" in codes
        # The outside file carries its own dangling `@nope.md`. Following it would
        # surface that as a second finding, so its absence proves it was not read.
        assert "dangling_import" not in codes
        assert str(outside) not in json.dumps(report)

    @pytest.mark.parametrize(
        "line",
        [
            "- Contact me@example.com about it.",
            "- Ask @ivuorinen for the token.",
            "- Install @types/node and @scope/pkg first.",
            "- The import syntax is `@some-rule.md` here.",
        ],
    )
    def test_an_at_sign_that_is_not_an_import_is_ignored(self, tmp_path, line):
        """Requiring the `.md` suffix, and stripping code spans, is what keeps
        this off ordinary prose — every line here carries an `@`."""
        (tmp_path / "CLAUDE.md").write_text(f"# C\n\n{line}\n", encoding="utf-8")
        assert self._codes(tmp_path) == []

    def test_a_fenced_import_is_a_code_sample(self, tmp_path):
        """Documentation showing the syntax must not read as a live import."""
        (tmp_path / "CLAUDE.md").write_text("# C\n\n```bash\n@fenced.md\n```\n", encoding="utf-8")
        assert self._codes(tmp_path) == []


class TestBudget:
    """The whole-set total against the warn band and the hard limit."""

    def test_over_the_limit_blocks(self, tmp_path):
        """The budget is the one finding here graded High, because it is the one
        with a hard number behind it rather than a judgement."""
        body = "# C\n\n" + "".join(f"- Rule {i}.\n" for i in range(160))
        _workspace(tmp_path, claude=body)
        report, blocking = _mod.check(tmp_path)

        assert blocking is True
        f = next(x for x in report["findings"] if x["code"] == "instruction_budget")
        assert f["severity"] == "High"
        assert report["total_instructions"] == 160

    def test_warn_band_reports_without_blocking(self, tmp_path):
        """The warn band exists to be visible without failing a build."""
        body = "# C\n\n" + "".join(f"- Rule {i}.\n" for i in range(120))
        _workspace(tmp_path, claude=body)
        report, blocking = _mod.check(tmp_path)

        assert blocking is False
        f = next(x for x in report["findings"] if x["code"] == "instruction_budget")
        assert f["severity"] == "Low"

    def test_under_the_warn_band_is_silent(self, tmp_path):
        """A config inside budget produces no budget finding at all — silence is the signal."""
        _workspace(tmp_path, claude="# C\n\n- One rule.\n")
        report, _ = _mod.check(tmp_path)
        assert not [x for x in report["findings"] if x["code"] == "instruction_budget"]


class TestPositionRisk:
    """A critical rule buried mid-file, where a reader skims past it."""

    def test_catches_a_plain_bullet_rule_mid_file(self, tmp_path):
        """AGENTS.md states every rule as a plain bullet.

        An earlier cut required a heading or a bolded lead-in, which made that
        file structurally exempt from the check written for it — position is
        about where a rule sits, and decoration is only how a file spells it.
        """
        filler = ["Filler line of ordinary prose."] * 30
        body = "\n".join(["# A", "", *filler, "- Never read the agents directory.", *filler])
        _workspace(tmp_path, agents=body + "\n")
        report, _ = _mod.check(tmp_path)

        hits = [x for x in report["findings"] if x["code"] == "position_risk"]
        assert len(hits) == 1
        assert "Never read the agents directory" in hits[0]["detail"]

    def test_ignores_short_files_and_the_edges(self, tmp_path):
        """Depth means nothing in a short file, and any file's top and bottom survive a skim."""
        _workspace(tmp_path, agents="# A\n\n- Never do it.\n\nBody.\n")
        report, _ = _mod.check(tmp_path)
        assert not [x for x in report["findings"] if x["code"] == "position_risk"]

        filler = ["Filler."] * 60
        _workspace(tmp_path, agents="\n".join(["- Never do it.", "", *filler]) + "\n")
        report, _ = _mod.check(tmp_path)
        assert not [x for x in report["findings"] if x["code"] == "position_risk"], (
            "a rule at the very top is not buried"
        )

    def test_rules_directory_is_left_to_the_other_tool(self, tmp_path):
        """Two tools scoring one file under different definitions would disagree,
        and the author would have no way to tell which answer was the contract."""
        filler = ["Filler line of ordinary prose."] * 30
        body = "\n".join(["# R", "", *filler, "- Never do the thing.", *filler]) + "\n"
        _workspace(tmp_path, claude="# C\n", rules={"long.md": body})
        report, _ = _mod.check(tmp_path)

        assert not [x for x in report["findings"] if x["code"] == "position_risk"]

    def test_prose_mentioning_a_directive_is_not_a_rule_statement(self, tmp_path):
        """The line must open with the directive; matching anywhere scores ordinary prose."""
        assert _mod._is_rule_statement("- Never do it.")
        assert _mod._is_rule_statement("## Never do it")
        assert _mod._is_rule_statement("- **Never** do it.")
        assert not _mod._is_rule_statement("The rule says you should never do it.")


class TestCrossFileDuplicate:
    """One directive stated in two files, and the grading that depends on whether both load
    together.
    """

    def test_same_line_in_two_files_is_reported(self, tmp_path):
        """The second file to state a line owns the finding; the first is the source."""
        dup = "Never hand-edit the ledger because it is append-only and permanent.\n"
        _workspace(tmp_path, claude="# C\n\n" + dup, agents="# A\n\n" + dup)
        report, _ = _mod.check(tmp_path)

        hits = [x for x in report["findings"] if x["code"] == "cross_file_duplicate"]
        assert len(hits) == 1
        assert hits[0]["severity"] == "Medium"
        assert "CLAUDE.md" in hits[0]["detail"]

    def test_repeat_within_one_file_is_not_this_checks_business(self, tmp_path):
        """check-rules-anatomy.py owns the within-file case as `duplicate_line`."""
        dup = "Never hand-edit the ledger because it is append-only and permanent.\n"
        _workspace(tmp_path, claude="# C\n\n" + dup + dup)
        report, _ = _mod.check(tmp_path)
        assert not [x for x in report["findings"] if x["code"] == "cross_file_duplicate"]

    def test_short_lines_do_not_count(self, tmp_path):
        """A short line repeats by coincidence — a heading, a fence, a bare path — so the length
        floor
        keeps those out.
        """
        _workspace(tmp_path, claude="# C\n\nBe brief.\n", agents="# A\n\nBe brief.\n")
        report, _ = _mod.check(tmp_path)
        assert not [x for x in report["findings"] if x["code"] == "cross_file_duplicate"]


class TestCli:
    """The command-line contract: exit codes, JSON on stdout, diagnostics on stderr."""

    def test_help_prints_usage_before_resolving_a_path(self, capsys, monkeypatch):
        """--help must answer even where the positional would fail to resolve."""
        monkeypatch.setattr(sys, "argv", ["check-agent-instructions.py", "--help"])
        _mod.main()
        assert "check-agent-instructions.py" in capsys.readouterr().out

    def test_too_many_arguments_is_a_usage_error(self, capsys, monkeypatch):
        """Usage errors exit 2, distinct from a runtime failure, so a caller can tell them apart."""
        monkeypatch.setattr(sys, "argv", ["x", "a", "b"])
        with pytest.raises(SystemExit) as exc:
            _mod.main()
        assert exc.value.code == 2
        assert "Usage:" in capsys.readouterr().err

    def test_an_unknown_flag_is_a_usage_error(self, tmp_path, capsys, monkeypatch):
        """contract-c3333311: `--bogus` resolved as a root and exited 1, the blocking code."""
        _workspace(tmp_path, claude="# C\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "argv", ["x", "--bogus"])
        with pytest.raises(SystemExit) as exc:
            _mod.main()
        assert exc.value.code == 2
        assert "Usage:" in capsys.readouterr().err

    def test_a_root_with_no_agent_files_fails_loudly(self, tmp_path, capsys, monkeypatch):
        """Returning an empty clean report would present "nothing to check" as
        "nothing wrong" — the defect family this repo keeps finding."""
        monkeypatch.setattr(sys, "argv", ["x", str(tmp_path)])
        with pytest.raises(SystemExit) as exc:
            _mod.main()
        assert exc.value.code == 1
        assert "no agent instruction file for any known harness" in capsys.readouterr().err

    def test_unreadable_file_exits_one_rather_than_tracebacking(
        self, tmp_path, capsys, monkeypatch
    ):
        """A traceback replaces a diagnosable message with a stack, and this runs inside a hook."""
        _workspace(tmp_path, claude="# C\n")
        monkeypatch.setattr(sys, "argv", ["x", str(tmp_path)])

        def _boom(self, *a, **k):
            """Simulate a file that exists at scan time and cannot be read at use."""
            raise OSError("denied")

        monkeypatch.setattr(Path, "read_text", _boom)
        with pytest.raises(SystemExit) as exc:
            _mod.main()
        assert exc.value.code == 1
        assert "cannot read" in capsys.readouterr().err

    def test_clean_workspace_exits_zero_with_json(self, tmp_path, capsys, monkeypatch):
        """Structured data on stdout is the contract an agent reads."""
        _workspace(tmp_path, claude="# C\n\n- One rule.\n")
        monkeypatch.setattr(sys, "argv", ["x", str(tmp_path)])
        with pytest.raises(SystemExit) as exc:
            _mod.main()
        assert exc.value.code == 0
        assert json.loads(capsys.readouterr().out)["total_instructions"] == 1

    def test_blocking_workspace_exits_one(self, tmp_path, capsys, monkeypatch):
        """Exit 1 is what fails CI on a blocking finding."""
        _workspace(tmp_path, claude="# C\n\n" + "".join(f"- Rule {i}.\n" for i in range(160)))
        monkeypatch.setattr(sys, "argv", ["x", str(tmp_path)])
        with pytest.raises(SystemExit) as exc:
            _mod.main()
        assert exc.value.code == 1
        assert json.loads(capsys.readouterr().out)["summary"]["blocking"] is True

    def test_runs_as_a_script(self, tmp_path, capsys, monkeypatch):
        """`python3 check-agent-instructions.py` is the documented invocation."""
        _workspace(tmp_path, claude="# C\n\n- One rule.\n")
        monkeypatch.setattr(sys, "argv", ["check-agent-instructions.py", str(tmp_path)])
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(_TOOL), run_name="__main__")
        assert exc.value.code == 0
        assert "total_instructions" in capsys.readouterr().out


def _bullets(n: int, word: str = "Rule") -> str:
    """`n` distinct directive bullets, so no two lines read as duplicates."""
    return "".join(f"- Always follow {word} number {i}.\n" for i in range(n))


_ANATOMY = Path(_TOOL).parent / "check-rules-anatomy.py"
_anatomy = load_path("check_rules_anatomy_for_agreement", _ANATOMY)


class TestOneFrontmatterParser:
    """arch-da222f46: path-scoping is decided by check-rules-anatomy's parser."""

    # Each input the two parsers used to disagree on, with the verdict both
    # must now give: scoped when `paths` holds at least one non-empty glob.
    _CASES = (
        ('---\npaths:\n  - "src/**"\n--- \nbody\n', True),  # trailing space on the fence
        ('---\npaths: [""]\n---\nbody\n', False),  # a quoted empty glob scopes nothing
        ("---\npaths: []\n---\nbody\n", False),
        ('---\npaths:\n  - "src/**"\n---', True),  # closing fence at end of file
        ("---\npaths: src/**\n---\nbody\n", False),  # a scalar is paths_not_list
        ("---\npaths:\n  - src/**\nno closing fence\n", False),  # malformed
    )

    @pytest.mark.parametrize(("text", "scoped"), _CASES)
    def test_is_path_scoped_agrees_with_the_anatomy_parser(self, text, scoped):
        fm, _ = _anatomy._parse_frontmatter(text)
        paths = (fm or {}).get("paths")
        anatomy_scoped = isinstance(paths, list) and any(p.strip() for p in paths)
        assert anatomy_scoped is scoped
        assert _mod.is_path_scoped(text) is scoped

    def test_the_private_parser_is_gone(self):
        """A second parser is the defect, so its return is the regression."""
        for name in ("_FRONTMATTER_RE", "_declares_paths", "_frontmatter_value"):
            assert not hasattr(_mod, name), name

    def test_a_trailing_space_fence_rule_leaves_the_budget(self, tmp_path):
        _workspace(
            tmp_path,
            claude="# C\n",
            rules={"s.md": '---\npaths:\n  - "src/**"\n--- \n' + _bullets(200)},
        )
        report, blocking = _mod.check(tmp_path)
        assert report["total_instructions"] == 0
        assert report["path_scoped_instructions"] == 200
        assert blocking is False

    def test_frontmatter_lines_are_not_counted_when_the_fence_has_a_trailing_space(self, tmp_path):
        """The body offset comes from the same parser, so `paths:` items are metadata."""
        text = '---\npaths:\n  - "a/**"\n  - "b/**"\n--- \n- Never do X.\n'
        assert _mod._count_instructions(text) == 1


class TestSymlinkedFilesCountOnce:
    """audit-e2afb050: one file reached under two names loads once."""

    def test_claude_md_symlinked_to_agents_md_is_charged_once(self, tmp_path):
        """The repro: 80 directives, doubled to 160 and blocking."""
        _workspace(tmp_path, agents="# A\n\n" + _bullets(80))
        (tmp_path / "CLAUDE.md").symlink_to("AGENTS.md")
        report, blocking = _mod.check(tmp_path)
        assert report["total_instructions"] == 80
        assert blocking is False
        assert not [f for f in report["findings"] if f["code"] == "instruction_budget"]
        rows = {r["file"]: r for r in report["files"]}
        assert rows["CLAUDE.md"]["instructions"] == 80
        assert rows["AGENTS.md"] == {
            "file": "AGENTS.md",
            "instructions": 0,
            "path_scoped": False,
            "alias_of": "CLAUDE.md",
        }
        assert not [f for f in report["findings"] if f["code"] == "cross_file_duplicate"]

    def test_a_rule_symlinked_to_a_root_file_is_charged_once(self, tmp_path):
        """A different shape of the same mechanism: a rules-directory alias."""
        _workspace(tmp_path, claude="# C\n\n" + _bullets(90))
        rules = tmp_path / ".claude" / "rules"
        rules.mkdir(parents=True)
        (rules / "mirror.md").symlink_to("../../CLAUDE.md")
        report, _ = _mod.check(tmp_path)
        assert report["total_instructions"] == 90
        assert [p.name for p in _mod.loaded_files(tmp_path)] == ["CLAUDE.md"]

    def test_agents_md_imported_by_claude_md_is_charged_once(self, tmp_path):
        """`@AGENTS.md` in CLAUDE.md, the layout Claude Code needs to read AGENTS.md."""
        _workspace(tmp_path, claude="# C\n\n@AGENTS.md\n", agents="# A\n\n" + _bullets(80))
        report, _ = _mod.check(tmp_path)
        assert report["total_instructions"] == 80
        assert [r["file"] for r in report["files"]].count("AGENTS.md") == 1

    def test_an_import_of_a_symlinked_root_files_target_is_charged_once(self, tmp_path):
        """The import walk resolves targets; the set it compares against must too."""
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "x.md").write_text(_bullets(70), encoding="utf-8")
        (tmp_path / "CLAUDE.md").symlink_to("docs/x.md")
        _workspace(tmp_path, agents="# A\n\n@docs/x.md\n")
        report, _ = _mod.check(tmp_path)
        assert report["total_instructions"] == 70


class TestAlwaysLoadedFiles:
    """audit-13eb0777: one public answer to "what does a turn carry"."""

    def test_an_import_only_claude_md_lists_the_imported_file(self, tmp_path):
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "big.md").write_text(_bullets(400), encoding="utf-8")
        _workspace(tmp_path, claude="@docs/big.md\n")
        listed = [
            (p.relative_to(tmp_path.resolve()).as_posix(), i and i.name)
            for p, i in _mod.always_loaded_files(tmp_path)
        ]
        assert listed == [("CLAUDE.md", None), ("docs/big.md", "CLAUDE.md")]

    def test_it_is_the_set_check_charges(self, tmp_path):
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "big.md").write_text(_bullets(4), encoding="utf-8")
        _workspace(
            tmp_path,
            claude="@docs/big.md\n",
            agents="# A\n",
            rules={"a.md": "- x\n", "s.md": '---\npaths: ["q/**"]\n---\n- y\n'},
        )
        (tmp_path / ".claude" / "CLAUDE.md").symlink_to("../AGENTS.md")
        report, _ = _mod.check(tmp_path)
        charged = {
            r["file"] for r in report["files"] if not r["path_scoped"] and "alias_of" not in r
        }
        listed = {
            p.relative_to(tmp_path.resolve()).as_posix()
            for p, _ in _mod.always_loaded_files(tmp_path)
        }
        # `.claude/CLAUDE.md` is detected before AGENTS.md, so it keeps the spelling.
        expected = {"CLAUDE.md", ".claude/CLAUDE.md", ".claude/rules/a.md", "docs/big.md"}
        assert listed == charged == expected

    def test_harnesses_narrows_the_set(self, tmp_path):
        _workspace(tmp_path, claude="# C\n")
        (tmp_path / ".cursorrules").write_text("- c\n", encoding="utf-8")
        names = [p.name for p, _ in _mod.always_loaded_files(tmp_path, ("Claude Code",))]
        assert names == ["CLAUDE.md"]


class TestOtherHarnessScoping:
    """audit-72ab6817: each harness's own conditional-loading key leaves the budget."""

    def test_copilot_apply_to_scopes_an_instructions_file(self, tmp_path):
        """A narrow `applyTo:` attaches the file only to matching files."""
        (tmp_path / ".github" / "instructions").mkdir(parents=True)
        (tmp_path / ".github" / "copilot-instructions.md").write_text(
            "- One always rule.\n", encoding="utf-8"
        )
        (tmp_path / ".github" / "instructions" / "ts.instructions.md").write_text(
            '---\napplyTo: "src/app.ts"\n---\n\n' + _bullets(160), encoding="utf-8"
        )
        report, blocking = _mod.check(tmp_path)
        assert report["total_instructions"] == 1
        assert report["path_scoped_instructions"] == 160
        assert blocking is False

    def test_cursor_always_apply_false_scopes_an_mdc_rule(self, tmp_path):
        """`alwaysApply: false` is Cursor's spelling of a conditional rule."""
        (tmp_path / ".cursor" / "rules").mkdir(parents=True)
        (tmp_path / ".cursorrules").write_text("- One always rule.\n", encoding="utf-8")
        (tmp_path / ".cursor" / "rules" / "py.mdc").write_text(
            "---\nglobs: src/app.py\nalwaysApply: false\n---\n\n" + _bullets(160),
            encoding="utf-8",
        )
        report, blocking = _mod.check(tmp_path)
        assert report["total_instructions"] == 1
        assert blocking is False

    def test_a_file_any_spelling_loads_unconditionally_is_charged(self, tmp_path):
        """AGENTS.md linked to a scoped Cursor rule loads every turn under its own name.

        Cursor is detected first, so judging only the kept spelling read the file
        as scoped and dropped 160 always-loaded directives from the budget.
        """
        (tmp_path / ".cursor" / "rules").mkdir(parents=True)
        (tmp_path / ".cursor" / "rules" / "py.mdc").write_text(
            "---\nglobs: src/app.py\nalwaysApply: false\n---\n\n" + _bullets(160),
            encoding="utf-8",
        )
        (tmp_path / "AGENTS.md").symlink_to(".cursor/rules/py.mdc")
        report, blocking = _mod.check(tmp_path)
        assert report["total_instructions"] == 160
        assert blocking is True
        always = {p.name for p, _ in _mod.always_loaded_files(tmp_path)}
        assert always == {"py.mdc"}

    def test_windsurf_trigger_other_than_always_on_scopes_a_rule(self, tmp_path):
        """A `trigger: glob` rule loads only for matching files."""
        (tmp_path / ".windsurf" / "rules").mkdir(parents=True)
        (tmp_path / ".windsurfrules").write_text("- One always rule.\n", encoding="utf-8")
        (tmp_path / ".windsurf" / "rules" / "py.md").write_text(
            "---\ntrigger: glob\nglobs: src/*.py\n---\n\n" + _bullets(160), encoding="utf-8"
        )
        report, blocking = _mod.check(tmp_path)
        assert report["total_instructions"] == 1
        assert blocking is False

    @pytest.mark.parametrize(
        ("rel", "frontmatter", "expected"),
        [
            (".github/instructions/a.instructions.md", 'applyTo: "src/**"', True),
            (".github/instructions/a.instructions.md", 'applyTo: "**"', False),
            (".github/instructions/a.instructions.md", "applyTo: '**/*'", False),
            (".github/instructions/a.instructions.md", 'applyTo: "src/**, **"', False),
            (".github/instructions/a.instructions.md", "applyTo:", False),
            (".github/instructions/a.instructions.md", "description: x", False),
            (".cursor/rules/a.mdc", "alwaysApply: false", True),
            (".cursor/rules/a.mdc", "alwaysApply: true", False),
            (".cursor/rules/a.mdc", "globs: src/*.py", False),
            (".windsurf/rules/a.md", "trigger: model_decision", True),
            (".windsurf/rules/a.md", "trigger: always_on", False),
            (".windsurf/rules/a.md", "description: x", False),
            # A key read under the wrong harness's path scopes nothing.
            (".claude/rules/a.md", "alwaysApply: false", False),
            ("AGENTS.md", 'applyTo: "src/**"', False),
        ],
    )
    def test_each_key_is_judged_under_its_own_harness_only(self, rel, frontmatter, expected):
        """Keyed on the pattern the file matched, not on the key alone."""
        text = f"---\n{frontmatter}\n---\n\n- R\n"
        assert _mod.is_path_scoped(text, rel) is expected

    def test_a_file_without_frontmatter_is_never_scoped(self):
        """No frontmatter, no condition: the file loads every turn."""
        assert _mod.is_path_scoped("- R\n", ".cursor/rules/a.mdc") is False


class TestImportedFilesCountAgainstTheBudget:
    """audit-312999e8: an `@import` target loads at launch, so its directives count."""

    def test_151_directives_behind_one_import_block(self, tmp_path):
        """The evasion the finding reproduced: move the bullets behind an import."""
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "rules.md").write_text("# R\n\n" + _bullets(151), encoding="utf-8")
        _workspace(tmp_path, claude="# Project\n\n@docs/rules.md\n")
        report, blocking = _mod.check(tmp_path)
        assert report["total_instructions"] == 151
        assert blocking is True
        row = next(f for f in report["files"] if f["file"] == "docs/rules.md")
        assert row == {
            "file": "docs/rules.md",
            "instructions": 151,
            "path_scoped": False,
            "imported_by": "CLAUDE.md",
        }
        budget = next(f for f in report["findings"] if f["code"] == "instruction_budget")
        assert "across 2 always-loaded files" in budget["detail"]
        # audit-5d9a53b7: the summary counted the scanned roots only, so it
        # read 1 beside a `files` array of 2.
        assert report["summary"]["files"] == len(report["files"]) == 2

    def test_a_target_imported_twice_is_counted_once(self, tmp_path):
        """A diamond is ordinary sharing; the file loads once."""
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "a.md").write_text("@shared.md\n", encoding="utf-8")
        (tmp_path / "docs" / "shared.md").write_text(_bullets(3), encoding="utf-8")
        _workspace(tmp_path, claude="@docs/a.md\n@docs/shared.md\n")
        report, _ = _mod.check(tmp_path)
        assert report["total_instructions"] == 3
        assert [f["file"] for f in report["files"]].count("docs/shared.md") == 1

    def test_importing_a_scanned_file_does_not_count_it_twice(self, tmp_path):
        """A root file imported from another root is already in the set as itself."""
        _workspace(tmp_path, claude="@AGENTS.md\n", agents=_bullets(4))
        report, _ = _mod.check(tmp_path)
        assert report["total_instructions"] == 4

    def test_a_path_scoped_target_is_not_charged_or_followed(self, tmp_path):
        """What a scoped file imports loads only when it does."""
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "scoped.md").write_text(
            "---\npaths:\n  - 'src/**'\n---\n\n@deep.md\n" + _bullets(5), encoding="utf-8"
        )
        (tmp_path / "docs" / "deep.md").write_text(_bullets(7), encoding="utf-8")
        _workspace(tmp_path, claude="@docs/scoped.md\n")
        report, _ = _mod.check(tmp_path)
        assert report["total_instructions"] == 0

    def test_imports_of_a_scoped_root_are_not_charged(self, tmp_path):
        """A path-scoped rule file is not a root the always-loaded walk starts from."""
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "t.md").write_text(_bullets(9), encoding="utf-8")
        _workspace(
            tmp_path,
            claude="# C\n",
            rules={"s.md": "---\npaths:\n  - 'src/**'\n---\n\n@../../docs/t.md\n"},
        )
        report, _ = _mod.check(tmp_path)
        assert report["total_instructions"] == 0

    def test_a_target_past_the_hop_limit_is_not_charged(self, tmp_path):
        """The sixth hop never arrives, so its directives are not in the session."""
        (tmp_path / "d").mkdir()
        for i in range(1, 7):
            nxt = f"@f{i + 1}.md\n" if i < 6 else ""
            (tmp_path / "d" / f"f{i}.md").write_text(nxt + f"- Always hop {i}.\n", encoding="utf-8")
        _workspace(tmp_path, claude="@d/f1.md\n")
        report, _ = _mod.check(tmp_path)
        assert report["total_instructions"] == 5
        assert "d/f6.md" not in {f["file"] for f in report["files"]}


class TestRootFileLength:
    """agent-hooks-9b47171a: a root instruction file's length is gated mechanically."""

    @staticmethod
    def _length(tmp_path, lines: int) -> tuple[list[dict], bool]:
        """The `root_file_length` findings for a CLAUDE.md of `lines` lines, and blocking."""
        _workspace(tmp_path, claude="".join(f"line {i}\n" for i in range(lines)))
        report, blocking = _mod.check(tmp_path)
        return [f for f in report["findings"] if f["code"] == "root_file_length"], blocking

    def test_401_lines_is_blocking_high(self, tmp_path):
        """Past 400 lines the gate blocks, as the agent-rules audit grades it High."""
        found, blocking = self._length(tmp_path, 401)
        assert [f["severity"] for f in found] == ["High"]
        assert found[0]["file"] == "CLAUDE.md"
        assert "401 lines (limit 400)" in found[0]["detail"]
        assert blocking is True

    def test_399_lines_is_medium_and_does_not_block(self, tmp_path):
        """Just under the limit warns without failing the commit."""
        found, blocking = self._length(tmp_path, 399)
        assert [f["severity"] for f in found] == ["Medium"]
        assert blocking is False

    def test_201_lines_is_medium(self, tmp_path):
        """The warn band opens one line past 200."""
        found, _ = self._length(tmp_path, 201)
        assert [f["severity"] for f in found] == ["Medium"]
        assert "warn above 200, limit 400" in found[0]["detail"]

    def test_200_lines_is_clean(self, tmp_path):
        """At the warn threshold itself nothing is reported."""
        found, _ = self._length(tmp_path, 200)
        assert found == []

    def test_a_rules_directory_file_is_not_a_root_file(self, tmp_path):
        """A rule file's length is check-rules-anatomy.py's unit, not this gate's."""
        _workspace(
            tmp_path,
            claude="# C\n",
            rules={"long.md": "".join(f"line {i}\n" for i in range(450))},
        )
        report, _ = _mod.check(tmp_path)
        assert not [f for f in report["findings"] if f["code"] == "root_file_length"]
