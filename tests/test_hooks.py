"""Tests for the PostToolUse / Stop hooks in .mise/tasks/hook/.

Focus: the protocol contract (failures reach the agent only via exit 2 + stderr)
and the gating branches (empty stdin, non-dict payload, irrelevant paths) that
must be silent no-ops. These hooks had no coverage before.
"""

import ast
import fnmatch
import importlib.util
import io
import json
import os
import pwd
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml
from _loader import load_path
from mise_check import check_phases

ROOT_DIR = Path(__file__).parent.parent
HOOKS_DIR = ROOT_DIR / ".mise" / "tasks" / "hook"
SCRIPTS_DIR = ROOT_DIR / "scripts"
HOOK_NAMES = [
    "validate-json-hook",
    "validate-skill-hook",
    "check-version-sync-hook",
    "ruff-hook",
    "stop-reminder",
    "command-closure-reminder",
]


def _load(name: str):
    """Import a hook module by its hyphenated filename."""
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HOOKS_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)  # pyright: ignore[reportArgumentType]
    spec.loader.exec_module(mod)  # pyright: ignore[reportOptionalMemberAccess]
    return mod


def _run(mod, stdin_text: str, monkeypatch):
    """Drive a hook's main() with `stdin_text` as its event payload."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
    mod.main()


@pytest.fixture(autouse=True)
def _fresh_alias_cache(monkeypatch):
    """Give each test an empty `_hooklib._ALIASES`.

    The hooks import `_hooklib` by name, so one module object — and its
    per-process alias cache — outlives a test. A test that fakes
    `subprocess.run` would otherwise leave its fake's answer cached for the
    next one.
    """
    lib = sys.modules.get("_hooklib")
    if lib is not None:
        monkeypatch.setattr(lib, "_ALIASES", {}, raising=False)


# ── shared contract across the four stdin-driven PostToolUse hooks ─────────────

STDIN_HOOKS = [
    "validate-json-hook",
    "validate-skill-hook",
    "check-version-sync-hook",
    "ruff-hook",
    "validate-rules-hook",
    "validate-evals-hook",
]


@pytest.mark.parametrize("name", STDIN_HOOKS)
def test_empty_stdin_is_silent_noop(name, monkeypatch, capsys):
    """No event means nothing to judge: the hook returns without output."""
    _run(_load(name), "", monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


@pytest.mark.parametrize("name", STDIN_HOOKS)
def test_non_dict_payload_is_silent_noop(name, monkeypatch, capsys):
    # A JSON `null` / list payload must not crash on data.get(...).
    """A JSON `null` or list payload must not crash on data.get(...)."""
    _run(_load(name), "null", monkeypatch)
    _run(_load(name), "[]", monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


@pytest.mark.parametrize("name", STDIN_HOOKS)
def test_irrelevant_path_is_silent_noop(name, monkeypatch, tmp_path, capsys):
    """A hook that fires on every edit must stay quiet for files it does not own."""
    mod = _load(name)
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    target = tmp_path / "notes.txt"
    target.write_text("hello", encoding="utf-8")
    payload = {"tool_name": "Write", "tool_input": {"file_path": str(target)}}
    _run(mod, json.dumps(payload), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


# ── validate-json-hook: the self-contained one, tested end to end ─────────────


def test_validate_json_valid_file_passes(monkeypatch, tmp_path, capsys):
    """Well-formed JSON produces no output."""
    mod = _load("validate-json-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    f = tmp_path / "good.json"
    f.write_text('{"a": 1}', encoding="utf-8")
    payload = {"tool_input": {"file_path": str(f)}}
    _run(mod, json.dumps(payload), monkeypatch)
    assert capsys.readouterr().err == ""


def test_validate_json_invalid_file_exits_2_with_stderr(monkeypatch, tmp_path, capsys):
    """Exit 2 plus stderr is the only channel a PostToolUse hook has back to the agent."""
    mod = _load("validate-json-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    f = tmp_path / "bad.json"
    f.write_text('{"a": 1,}', encoding="utf-8")  # trailing comma
    payload = {"tool_input": {"file_path": str(f)}}
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps(payload), monkeypatch)
    assert exc.value.code == 2
    assert "INVALID JSON" in capsys.readouterr().err


def _reports_skip(mod, payload: str, monkeypatch, capsys) -> str:
    """Drive a hook whose validator cannot run; return the stderr of its skip report.

    The hook used to return with exit 0 and print nothing — the same signal as a
    pass, so an agent kept building on an unvalidated file (observability-879596c7).
    Exit 1 is Claude Code's non-blocking error: the edit stands, and the line is
    shown instead of swallowed. `did not run` plus the command to run by hand is
    the contract every such arm shares.
    """
    with pytest.raises(SystemExit) as exc:
        _run(mod, payload, monkeypatch)
    assert exc.value.code == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "did not run" in out.err and "by hand" in out.err
    return out.err


def test_validate_json_unreadable_path_reports_the_skip(monkeypatch, tmp_path, capsys):
    # A directory named like a .json file: path.exists() passes but read_text raises
    # OSError (IsADirectoryError).
    """An unreadable path does not block the edit, but it must not read as valid JSON."""
    mod = _load("validate-json-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    (tmp_path / "config.json").mkdir()
    payload = {"tool_input": {"file_path": str(tmp_path / "config.json")}}
    assert "validate-json-hook" in _reports_skip(mod, json.dumps(payload), monkeypatch, capsys)


# ── the three subprocess-driven hooks: a genuinely bad input must reach exit 2 ─
# Each builds a tmp REPO_ROOT holding the validator/checker the hook shells out to
# (copied from scripts/), so replacing the hook's detection body with `pass` fails.


def _copy_shipped_scripts(tmp_path: Path) -> Path:
    """Copy the shipped findings.py, and what it imports, into a fake repo.

    findings.py imports its siblings md_fences and findings_export, so all three
    travel or none works. Shared by the two fixtures that need it: copied
    separately, the next sibling added would break one of them and not the
    other — which is exactly what happened when findings_export arrived.
    context_pack travels too: validate-skill.py path-loads its token estimate
    (audit-c798015a), so a copy without it tracebacks before validating.
    """
    shipped = tmp_path / "skills" / "nitpicker" / "scripts"
    shipped.mkdir(parents=True, exist_ok=True)
    for name in ("findings.py", "md_fences.py", "findings_export.py", "context_pack.py"):
        shutil.copy(SCRIPTS_DIR.parent / "skills" / "nitpicker" / "scripts" / name, shipped / name)
    return shipped


def test_validate_skill_bad_structure_exits_2(monkeypatch, tmp_path, capsys):
    """A malformed SKILL.md must be reported at the edit, not left for CI."""
    mod = _load("validate-skill-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    # The hook executes the validator under SHIPPED_ROOT, so point it at the copy.
    monkeypatch.setattr(mod, "SHIPPED_ROOT", tmp_path)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(SCRIPTS_DIR / "validate-skill.py", scripts / "validate-skill.py")
    shutil.copy(SCRIPTS_DIR / "common.py", scripts / "common.py")
    # common.py path-loads the shipped parser, so the fake repo needs it too.
    _copy_shipped_scripts(tmp_path)

    skill = tmp_path / "skills" / "foo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("no frontmatter here\n\n# not a skill title\n", encoding="utf-8")

    payload = {"tool_name": "Write", "tool_input": {"file_path": str(skill)}}
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps(payload), monkeypatch)
    assert exc.value.code == 2
    assert "missing YAML frontmatter" in capsys.readouterr().err


def test_version_sync_mismatch_exits_2(monkeypatch, tmp_path, capsys):
    """The five manifests drift silently; only this hook reads them together at edit time."""
    mod = _load("check-version-sync-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    # The hook executes the checker under SHIPPED_ROOT, so point it at the copy.
    monkeypatch.setattr(mod, "SHIPPED_ROOT", tmp_path)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    # check-version-sync.py resolves its own repo via __file__.parent.parent, so a
    # copy under tmp/scripts reads the tmp manifests below — not the real repo.
    shutil.copy(SCRIPTS_DIR / "check-version-sync.py", scripts / "check-version-sync.py")

    (tmp_path / "package.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (tmp_path / ".release-please-manifest.json").write_text('{".": "1.0.0"}', encoding="utf-8")
    plugin_dir = tmp_path / ".claude-plugin"
    plugin_dir.mkdir()
    plugin_dir.joinpath("marketplace.json").write_text(
        '{"plugins": [{"version": "1.0.0"}]}', encoding="utf-8"
    )
    # The one deliberate desync — this is also the file whose edit triggers the hook.
    manifest = plugin_dir / "plugin.json"
    manifest.write_text('{"version": "9.9.9"}', encoding="utf-8")

    payload = {"tool_name": "Edit", "tool_input": {"file_path": str(manifest)}}
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps(payload), monkeypatch)
    assert exc.value.code == 2
    assert "MISMATCH" in capsys.readouterr().err


def test_ruff_hook_lint_error_exits_2(monkeypatch, tmp_path, capsys):
    """A lint error --fix cannot remove has to surface rather than pass quietly."""
    mod = _load("ruff-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    # F821 undefined name: ruff flags it and --fix cannot remove it, so the hook's
    # post-fix `ruff check` still fails (an autofixable F401 would be silently fixed).
    f = tmp_path / "bad.py"
    f.write_text("x = undefined_name\n", encoding="utf-8")

    payload = {"tool_name": "Write", "tool_input": {"file_path": str(f)}}
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps(payload), monkeypatch)
    assert exc.value.code == 2
    assert "F821" in capsys.readouterr().err


def test_ruff_hook_missing_binary_reports_the_skip(monkeypatch, tmp_path, capsys):
    """No ruff on PATH: no traceback and no block, but a line saying lint never ran."""
    mod = _load("ruff-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod.shutil, "which", lambda _: None)

    def _boom(*a, **k):
        """Fail the test if ruff is invoked when the binary is absent."""
        raise AssertionError("ruff must not be invoked when the binary is absent")

    monkeypatch.setattr(mod.subprocess, "run", _boom)

    f = tmp_path / "bad.py"
    f.write_text("x = undefined_name\n", encoding="utf-8")
    payload = {"tool_name": "Write", "tool_input": {"file_path": str(f)}}
    assert "ruff-hook" in _reports_skip(mod, json.dumps(payload), monkeypatch, capsys)


# ── _hooklib.repo_root: empty env vars must not win the fallback chain ────────


def _hooklib():
    """Load _hooklib fresh, so env changes are read at import time."""
    return _load("_hooklib")


def _fake_checkout(root):
    """A tree repo_root() will accept — it probes for .mise/tasks/hook/_hooklib.py."""
    (root / ".mise" / "tasks" / "hook").mkdir(parents=True)
    (root / ".mise" / "tasks" / "hook" / "_hooklib.py").touch()
    return root


def test_repo_root_empty_claude_project_dir_falls_through(monkeypatch, tmp_path):
    """An empty env value counts as absent: Path('') is Path('.'), which would silently move every
    hook's containment boundary to the working directory.
    """
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "")
    monkeypatch.setenv("REPO_ROOT", str(_fake_checkout(tmp_path)))
    assert _hooklib().repo_root() == tmp_path


def test_repo_root_ignores_env_dir_that_is_not_this_checkout(monkeypatch, tmp_path):
    """CLAUDE_PROJECT_DIR is the session launch dir — a parent dir must not win.

    Accepting it aims every gate at a tree with no scripts in it, so each gate is
    skipped and the hook exits 0 having validated nothing.
    """
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    monkeypatch.delenv("REPO_ROOT", raising=False)
    assert _hooklib().repo_root() == ROOT_DIR


def test_repo_root_both_empty_falls_back_to_parents(monkeypatch):
    """With neither variable usable, the computed parent of .mise/tasks/hook/ is the root."""
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "")
    monkeypatch.setenv("REPO_ROOT", "")
    assert _hooklib().repo_root() == ROOT_DIR


# ── stop-reminder: gate on git porcelain output ───────────────────────────────


def _fake_staged(monkeypatch, mod, staged_paths, worktree_paths=()):
    """Stub the two `git diff --name-only -z` calls (staged, then working tree)."""

    def _run(argv, *a, **k):
        """Return staged or worktree paths depending on the git argv."""
        paths = staged_paths if "--cached" in argv else worktree_paths

        class _Result:
            """Stand-in for CompletedProcess with NUL-separated stdout."""

            returncode = 0
            stdout = "\0".join([*paths, ""])

        return _Result()

    monkeypatch.setattr(mod.subprocess, "run", _run)


def _stop_output(capsys) -> tuple[str, str]:
    """(the reminder a Stop hook handed the agent, its stderr).

    The reminder travels as `hookSpecificOutput.additionalContext` in one JSON
    object on stdout. Anything else there is read as plain text and dropped, so
    the whole of stdout must parse as that object, and nothing may go to stderr.
    """
    captured = capsys.readouterr()
    if not captured.out:
        return "", captured.err
    payload = json.loads(captured.out)
    assert list(payload) == ["hookSpecificOutput"]
    assert payload["hookSpecificOutput"]["hookEventName"] == "Stop"
    return payload["hookSpecificOutput"]["additionalContext"], captured.err


def test_stop_reminder_flags_staged_skill(monkeypatch, capsys):
    """A staged SKILL.md is the case the reminder exists for."""
    mod = _load("stop-reminder")
    _fake_staged(monkeypatch, mod, ["skills/nitpicker/SKILL.md"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    mod.main()  # exit 0: exit 2's block would override the JSON
    feedback, err = _stop_output(capsys)
    assert err == ""
    assert "Pending skill changes detected" in feedback
    assert "skills/nitpicker/SKILL.md" in feedback


def test_stop_reminder_flags_unstaged_skill(monkeypatch, capsys):
    """`git commit -am` stages and commits in one call, so nothing is ever seen
    staged at stop time — the working-tree scope is what catches it."""
    mod = _load("stop-reminder")
    _fake_staged(monkeypatch, mod, [], worktree_paths=["skills/nitpicker/SKILL.md"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    mod.main()
    assert "skills/nitpicker/SKILL.md" in _stop_output(capsys)[0]


def test_stop_reminder_dedupes_across_scopes(monkeypatch, capsys):
    """A path dirty in both index and working tree must be listed once."""
    mod = _load("stop-reminder")
    p = "skills/nitpicker/SKILL.md"
    _fake_staged(monkeypatch, mod, [p], worktree_paths=[p])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    mod.main()
    assert _stop_output(capsys)[0].count(p) == 1


def test_stop_reminder_flags_staged_command_file(monkeypatch, capsys):
    """Command files count as skill changes too, not just SKILL.md itself."""
    mod = _load("stop-reminder")
    _fake_staged(monkeypatch, mod, ["skills/nitpicker/commands/audit.md"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    mod.main()
    assert "skills/nitpicker/commands/audit.md" in _stop_output(capsys)[0]


def test_stop_reminder_silent_when_no_staged_skill(monkeypatch, capsys):
    """Dirty non-skill paths must stay quiet in either scope."""
    mod = _load("stop-reminder")
    # Dirty paths that are not skill files must stay quiet in either scope.
    _fake_staged(monkeypatch, mod, ["README.md"], worktree_paths=["README.md"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    mod.main()
    assert _stop_output(capsys) == ("", "")


def test_stop_reminder_silent_when_nothing_staged(monkeypatch, capsys):
    """A clean tree produces no reminder."""
    mod = _load("stop-reminder")
    _fake_staged(monkeypatch, mod, [])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    mod.main()
    assert _stop_output(capsys) == ("", "")


def test_stop_reminder_does_not_loop_when_active(monkeypatch, capsys):
    """stop_hook_active means we are already on a forced continuation — must not re-block."""
    mod = _load("stop-reminder")

    def _boom(*a, **k):
        """Fail the test if git runs once stop_hook_active is set."""
        raise AssertionError("git must not run once stop_hook_active is set")

    monkeypatch.setattr(mod.subprocess, "run", _boom)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"stop_hook_active": True})))
    mod.main()  # returns cleanly, no SystemExit
    assert _stop_output(capsys) == ("", "")


# ── deny-agents-path-hook: the substring bypasses must now be blocked ──────────


def test_deny_agents_blocks_cd_bypass(monkeypatch):
    """`cd` into the protected tree shifts the glob base; the guard resolves it anyway."""
    mod = _load("deny-agents-path-hook")
    event = json.dumps({"tool_input": {"command": "cd .claude/agents && cat > x.md"}})
    with pytest.raises(SystemExit) as exc:
        _run(mod, event, monkeypatch)
    assert exc.value.code == 2


def test_deny_agents_blocks_double_slash(monkeypatch):
    """A repeated separator reaches the same path, so canonicalisation must fold it."""
    mod = _load("deny-agents-path-hook")
    event = json.dumps({"tool_input": {"command": "sed -i s/a/b/ .claude//agents/foo.md"}})
    with pytest.raises(SystemExit) as exc:
        _run(mod, event, monkeypatch)
    assert exc.value.code == 2


def test_deny_agents_allows_unrelated_command(monkeypatch):
    """A sibling .claude/ path is not the agents tree and must not be blocked."""
    mod = _load("deny-agents-path-hook")
    command = "ls .claude/rules/"
    _run(mod, json.dumps({"tool_input": {"command": command}}), monkeypatch)  # no SystemExit
    # Pin the verdict, not just the absence of SystemExit: a hook that stopped
    # evaluating the command entirely would also raise nothing.
    assert mod._references_agents(command) is False


def test_deny_agents_blocks_dot_segment(monkeypatch):
    """A `.` segment reaches the same path and must not hide the match."""
    mod = _load("deny-agents-path-hook")
    event = json.dumps({"tool_input": {"command": "cat .claude/./agents/x.md"}})
    with pytest.raises(SystemExit) as exc:
        _run(mod, event, monkeypatch)
    assert exc.value.code == 2


def test_deny_agents_blocks_escaped_slash(monkeypatch):
    """An escaped separator is still a separator to the shell."""
    mod = _load("deny-agents-path-hook")
    event = json.dumps({"tool_input": {"command": "cat .claude\\/agents/x.md"}})
    with pytest.raises(SystemExit) as exc:
        _run(mod, event, monkeypatch)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "command",
    [
        'cat .claude/agent"s"/reviewer.md',  # quote splice
        "cat .claude/'agents'/reviewer.md",  # single-quote splice
        "cat .claude/\\agents/reviewer.md",  # bare backslash escape
        'D=.claude; printf x > "$D/agents/reviewer.md"',  # variable indirection
        "A=agents; cat .claude/$A/reviewer.md",  # variable-built path
        "cat .claude/agent*/*.md",  # glob star
        "cat .claude/agent?/reviewer.md",  # glob question
        "cat .claude/a*/reviewer.md",  # glob truncated before "agent"
        "cat .claude/age*/reviewer.md",  # glob truncated mid-word
        "printf x > .claude/a[g]ents/reviewer.md",  # bracket glob, no literal "agent"
        "cat .?laude/agents/reviewer.md",  # glob obscures the "c" in .claude (no literal .claude)
        "cat .cl*de/agents/reviewer.md",  # glob obscures "au" in .claude
        "printf x > .?laude/agents/new-file.md",  # glob-obscured root, not-yet-existing file
        "cd .claude && cat a*/reviewer.md",  # cd shifts the glob base into .claude
        "cd .?laude && cat a*/reviewer.md",  # glob-spelled cd target shifts the base
    ],
)
def test_deny_agents_blocks_indirection_and_glob(monkeypatch, command):
    """Every spelling the shell resolves to .claude/agents/ must block — the literal
    substring match missed quoting, backslash, variable indirection, and globs."""
    mod = _load("deny-agents-path-hook")
    event = json.dumps({"tool_input": {"command": command}})
    with pytest.raises(SystemExit) as exc:
        _run(mod, event, monkeypatch)
    assert exc.value.code == 2


def test_deny_agents_allows_agents_word_without_path(monkeypatch):
    # `.claude` present and the word "agents" present, but not as a path into the
    # agents dir (grepping rules for the word) — must not false-positive.
    """Both tokens present but not as a path into the tree — grepping rules for the word must not
    false-positive.
    """
    mod = _load("deny-agents-path-hook")
    command = "grep agents .claude/rules/foo.md"
    _run(mod, json.dumps({"tool_input": {"command": command}}), monkeypatch)  # no SystemExit
    assert mod._references_agents(command) is False


@pytest.mark.parametrize(
    "command",
    [
        "cat /etc/*.conf",  # absolute glob outside the repo
        "cat /tmp/.cl*de/agents/*.md",  # absolute glob-obscured path outside the repo
        "find / -name a*",  # absolute root glob
    ],
)
def test_deny_agents_absolute_glob_does_not_crash(command):
    # Path.glob raises NotImplementedError/ValueError on absolute patterns; the
    # guard must swallow that (fail-safe) rather than crash open. These point
    # outside the repo, so they resolve to "allow".
    """Path.glob raises on some absolute patterns; the guard swallows that rather than crashing
    open.
    """
    mod = _load("deny-agents-path-hook")
    assert mod._references_agents(command) is False


@pytest.mark.parametrize(
    "command",
    [
        # Locates the file by NAME, never spelling the directory: no `.claude`,
        # no `agents` token, no glob metacharacter — invisible to all three of
        # the path-shaped mechanisms, and it really resolves to the definition.
        "find . -name release-readiness-reviewer.md -exec cat {} +",
        "find . -name skill-consistency-enforcer.md -exec sed -i s/x/y/ {} +",
        "cp skill-consistency-enforcer.md /tmp/x",
    ],
)
def test_deny_agents_blocks_content_addressed_reach(command, monkeypatch):
    """A command naming the file rather than the directory carries no path token, so the bare
    filename is matched instead.
    """
    mod = _load("deny-agents-path-hook")
    event = json.dumps({"tool_input": {"command": command}})
    with pytest.raises(SystemExit) as exc:
        _run(mod, event, monkeypatch)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "command",
    [
        "mise run check",
        "uv run --extra dev pytest tests/",
        "git commit -m 'fix: review comments'",
        "grep -rn review skills/nitpicker/commands/",
        "cat skills/nitpicker/commands/review.md",
        "gh pr review 42 --approve",
    ],
)
def test_deny_agents_filename_match_does_not_false_positive(command, monkeypatch):
    """The filename match is on the full `<name>.md`, not a stem fragment.

    Matching a fragment like 'review' would block routine work — it is a
    nitpicker command name and appears in ordinary commands constantly.
    """
    mod = _load("deny-agents-path-hook")
    _run(mod, json.dumps({"tool_input": {"command": command}}), monkeypatch)  # no SystemExit
    assert mod._references_agents(command) is False


@pytest.mark.parametrize(
    "command",
    [
        # A longer filename that merely *contains* an agent filename is a
        # different file. Substring matching blocked these; token-boundary
        # matching does not.
        "cat release-readiness-reviewer.md.bak",
        "cat notes-about-skill-consistency-enforcer.md",
        "git show HEAD:docs/release-readiness-reviewer.md.orig",
    ],
)
def test_deny_agents_filename_match_is_token_bounded(command, monkeypatch):
    """Substring matching would also block a different file whose name merely starts with a
    protected one.
    """
    mod = _load("deny-agents-path-hook")
    _run(mod, json.dumps({"tool_input": {"command": command}}), monkeypatch)  # no SystemExit
    assert mod._references_agents(command) is False


@pytest.mark.parametrize(
    "command",
    [
        "cp skill-consistency-enforcer.md /tmp/x",
        "cat --file=release-readiness-reviewer.md",
        "tar cf a.tar release-readiness-reviewer.md,skill-consistency-enforcer.md",
    ],
)
def test_deny_agents_exact_filename_still_blocks_after_boundary_fix(command, monkeypatch):
    """The boundary fix must not reopen the class it was added to close."""
    mod = _load("deny-agents-path-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps({"tool_input": {"command": command}}), monkeypatch)
    assert exc.value.code == 2


def test_deny_agents_content_search_remains_a_known_gap():
    """Pins the documented boundary rather than pretending the surface is closed.

    A command that finds the file by CONTENT carries neither the path nor the
    filename, and its only shared token ('review') cannot be matched without
    blocking routine work. CODEOWNERS plus branch protection is the binding
    control; `.claude/rules/hook-inventory.md` says so. If this ever starts
    returning True the docs claim must be revisited too.
    """
    mod = _load("deny-agents-path-hook")
    assert mod._references_agents("git ls-files | grep review | xargs cat") is False


ROOT = Path(__file__).parent.parent


def _pyproject_pin(package: str) -> str:
    """The version pyproject.toml's dev extra pins for `package`."""
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(rf'"{package}==([\d.]+)"', text)
    assert m, f"pyproject.toml no longer pins {package}"
    return m.group(1)


def test_every_ruff_call_site_names_the_same_version():
    """Several places invoke ruff and two of them WRITE (`mise run format`, the hook).

    A version that drifts between them means the tree gets formatted one way and
    judged another — reformat churn whose cause appears nowhere in the diff. This
    already happened: pyproject moved to 0.16.0 while the Makefile, CI, and the
    pre-commit rev stayed on 0.15.21.

    The `lint`, `format` and `format-check` tasks and the prek ruff hooks take
    ruff from mise's PATH, so `mise.toml` is their single pin. CI is not a site
    either: the Validate job runs `mise run check` and inherits the same pin.
    """
    want = _pyproject_pin("ruff")
    sites = {
        ".mise/tasks/hook/ruff-hook.py": (rf'"ruff=={re.escape(want)}"', 0),
        "mise.toml": (rf'^ruff = "{re.escape(want)}"$', re.M),
    }
    for rel, (pattern, flags) in sites.items():
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert re.search(pattern, text, flags), f"{rel} does not name ruff {want}"

    # And CI must not quietly reacquire its own pin.
    workflow = (ROOT / ".github/workflows/validate-skills.yml").read_text(encoding="utf-8")
    assert "ruff==" not in workflow, (
        "the Validate job runs `mise run check`; a ruff pin here is a reintroduced second copy"
    )


def _local_hooks() -> dict[str, dict]:
    """The `repo: local` hooks of .pre-commit-config.yaml, by id."""
    cfg = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    return {h["id"]: h for r in cfg["repos"] if r["repo"] == "local" for h in r["hooks"]}


def test_prek_ruff_hooks_use_the_mise_pin():
    """A `rev:` on astral-sh/ruff-pre-commit was one more copy of the ruff pin.

    As local hooks behind `mise exec`, they run the ruff mise.toml names, so the
    commit hook and the gate cannot format the tree two different ways.
    """
    hooks = _local_hooks()
    assert hooks["ruff-check"]["entry"] == "mise exec -- ruff check --fix"
    assert hooks["ruff-format"]["entry"] == "mise exec -- ruff format"
    for hook_id in ("ruff-check", "ruff-format"):
        assert hooks[hook_id]["language"] == "system", hook_id
        assert hooks[hook_id]["types"] == ["python"], hook_id
    cfg_text = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert "astral-sh/ruff-pre-commit" not in cfg_text


# The `files:` filter each task-backed hook had before it called a task. The
# move changes what a hook runs, not when it runs.
_LOCAL_HOOK_FILTERS = {
    "validate-skills": r"^(skills/|\.claude/skills/|scripts/validate-skill\.py)",
    "validate-evals": r"^(skills/[^/]+/evals/|scripts/validate-evals\.py)",
    "validate-rules": r"^(\.claude/rules/|scripts/validate-rules\.py)",
    "version-sync": (
        r"^(package\.json|pyproject\.toml|\.release-please-manifest\.json"
        r"|\.claude-plugin/(plugin|marketplace)\.json)"
    ),
    "findings-store": r"^docs/audit/findings/",
    "stdlib-only-tools": r"^(skills/.*/scripts/.*\.py|scripts/check-stdlib-only\.py)$",
    "rules-anatomy": r"^(\.claude/rules/|skills/nitpicker/scripts/check-rules-anatomy\.py)",
}
_LOCAL_HOOK_TASKS = {
    "validate-skills": "validate",
    "validate-evals": "validate-evals",
    "validate-rules": "validate-rules",
    "version-sync": "version-sync",
    "findings-store": "audit-consistency",
    "stdlib-only-tools": "stdlib-only",
    "rules-anatomy": "rules-anatomy",
    "agent-instructions": "agent-instructions",
}


def test_local_hooks_call_tasks():
    """Each local check hook runs the task of the same gate, so the commit hook
    and `mise run check` cannot run two different commands under one name."""
    hooks = _local_hooks()
    for hook_id, task in _LOCAL_HOOK_TASKS.items():
        assert hooks[hook_id]["entry"] == f"mise run -q {task}", hook_id
        assert (ROOT / ".mise" / "tasks" / task).is_file(), task
    for hook_id, files in _LOCAL_HOOK_FILTERS.items():
        assert hooks[hook_id]["files"] == files, hook_id
    assert "check-agent-instructions" in hooks["agent-instructions"]["files"]


# Only a NAMED GROUP opener, never a lookbehind. `(?<` also begins `(?<=` and
# `(?<!`, which JS and Python spell identically — rewriting those to `(?P<=` /
# `(?P<!` produces a pattern Python refuses to compile, so a matchString using
# lookbehind (`(?<=ruff==)` is a natural way to anchor one) would crash this
# test instead of checking the config. The lookahead requires an identifier
# character, which `=` and `!` are not.
_JS_NAMED_GROUP = re.compile(r"\(\?<(?=[A-Za-z_])")

# Renovate runs custom-manager regexes through RE2 (node-re2), whose docs state
# it "does not support backreferences and lookahead assertions" — lookbehind
# likewise. Python's `re` accepts all of them, so a matchString can compile
# perfectly here and be rejected by Renovate at config-load time, which leaves
# the manager inert and the pins unmanaged: the original bug, silently restored.
#
# A conservative syntactic check, not an RE2 parser: it catches the two
# constructs the docs name, which is what a matchString would plausibly reach
# for (`(?<=ruff==)` is the obvious way to anchor one).
_RE2_UNSUPPORTED = re.compile(
    r"""\(\?[=!]      # lookahead  (?=…) (?!…)
      | \(\?<[=!]     # lookbehind (?<=…) (?<!…)
      | \\[1-9]       # numeric backreference \1
      | \\k<[^>]+>    # named backreference \k<name>
    """,
    re.VERBOSE,
)


def _js_regex_to_python(pattern: str) -> str:
    """Renovate matchStrings are JS regexes; Python needs `(?P<name>)`.

    The named-group spelling is the only difference that matters for these
    patterns, and rewriting just that is what lets the test run the real config
    rather than a restatement of it.
    """
    return _JS_NAMED_GROUP.sub("(?P<", pattern)


# Renovate: "If a string is not a regex pattern, it is treated as a glob pattern
# parsed using the minimatch library" — a regex is one wrapped in slashes, with
# optional trailing flags (`/pat/i`).
_SLASH_REGEX = re.compile(r"^/(?P<body>.*)/(?P<flags>[a-z]*)$", re.DOTALL)


def _renovate_pattern_selects(pattern: str, filename: str) -> bool:
    """Does a managerFilePatterns entry select `filename`?

    Approximates Renovate, and the approximation has a stated edge: minimatch is
    not fnmatch. They agree on the literal filenames and simple `*` globs this
    repo uses; brace expansion, `!` negation and globstar are not modelled. The
    point of the helper is to catch a pattern that selects *nothing* — the way
    the pre-commit manager first shipped — not to reimplement minimatch.

    The flags handling is not decorative: `/pat/i` is a valid Renovate pattern,
    and an `endswith("/")` test reads it as a glob and reports no match, which
    would fail this guard on a correct config.
    """
    m = _SLASH_REGEX.match(pattern)
    if m:
        flags = re.IGNORECASE if "i" in m.group("flags") else 0
        return bool(re.search(_js_regex_to_python(m.group("body")), filename, flags))
    return fnmatch.fnmatch(filename, pattern)


@pytest.mark.parametrize(
    ("pattern", "selects"),
    [
        (".pre-commit-config.yaml", True),  # literal glob — what this repo uses
        ("*.yaml", True),
        (".mise/tasks/hook/*.py", False),  # a glob for other files
        ("/^\\.pre-commit-config\\.yaml$/", True),  # slash-wrapped regex
        ("/^\\.PRE-COMMIT-CONFIG\\.YAML$/i", True),  # ...with a flag
        ("/^\\.PRE-COMMIT-CONFIG\\.YAML$/", False),  # same regex, no flag: no match
        ("/nomatch/", False),
        # The form that shipped in #98: regex syntax without the slashes, so
        # Renovate reads it as a glob and it selects nothing.
        ("^\\.pre-commit-config\\.yaml$", False),
    ],
)
def test_renovate_pattern_matcher_follows_renovate_semantics(pattern, selects):
    """The guard is only as good as this matcher, so the matcher gets its own test."""
    assert _renovate_pattern_selects(pattern, ".pre-commit-config.yaml") is selects


@pytest.mark.parametrize(
    ("js", "expected"),
    [
        # named groups are rewritten
        (r"(?<depName>a)==(?<currentValue>b)", r"(?P<depName>a)==(?P<currentValue>b)"),
        # lookbehind is left alone — both spellings are already valid Python
        (r"(?<=ruff==)(?<currentValue>[0-9.]+)", r"(?<=ruff==)(?P<currentValue>[0-9.]+)"),
        (r"(?<!no)(?<depName>z)", r"(?<!no)(?P<depName>z)"),
    ],
)
def test_js_regex_translation_leaves_lookbehind_intact(js, expected):
    """A blanket `(?<` -> `(?P<` swap corrupts `(?<=` and `(?<!`.

    The result does not compile, so the helper would crash the config test with
    a regex error rather than reporting what the config does — and the failure
    would read as a bad matchString rather than a bad test helper.
    """
    translated = _js_regex_to_python(js)
    assert translated == expected
    re.compile(translated)  # must be valid Python, not merely different


@pytest.mark.parametrize(
    ("pattern", "rejected"),
    [
        (r"ruff==(?=(?<currentValue>[0-9.]+))", True),  # lookahead
        (r"(?<=ruff==)(?<currentValue>[0-9.]+)", True),  # lookbehind
        (r"(?<!no)(?<depName>z)", True),  # negative lookbehind
        (r"(?<depName>a)\1", True),  # numeric backreference
        (r"(?<depName>a)\k<depName>", True),  # named backreference
        # the two patterns renovate.json actually ships
        (r"--with\s+(?<depName>[A-Za-z0-9._-]+)==(?<currentValue>[0-9][^\s]*)", False),
        (r"dependencies\s*=\s*\[\"(?<depName>[A-Za-z0-9._-]+)==(?<currentValue>[^\"]+)\"\]", False),
    ],
)
def test_re2_guard_rejects_what_renovate_cannot_run(pattern, rejected):
    """RE2 supports neither lookaround nor backreferences, named or numeric.

    Catching them here keeps the failure in the explicit guard. Left to Python,
    a named backreference surfaces as `bad escape \\k` from `re.compile` — an
    error that points at the test helper rather than at the unsupported
    construct in renovate.json.
    """
    assert bool(_RE2_UNSUPPORTED.search(pattern)) is rejected


def test_renovate_can_see_every_tool_pin_the_sync_tests_enforce():
    """The sync tests above are only satisfiable if Renovate can reach every site.

    They could not be: a ruff bump updated pyproject.toml alone and left the
    Makefile, the PEP 723 hook block and the pre-commit rev behind, because no
    enabled manager reads those. The gate then failed the bot's own PR with no
    way for it to comply. Assert the customManagers actually match the pins.

    `mise.toml` needs no custom manager: Renovate's built-in `mise` manager
    reads it, so that manager has to stay enabled.
    """
    cfg = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
    assert "custom.regex" in cfg["enabledManagers"], (
        "customManagers do nothing unless custom.regex is an enabled manager"
    )
    assert "mise" in cfg["enabledManagers"], "the built-in mise manager reads mise.toml"

    expected = {".mise/tasks/hook/*.py": {"ruff"}}
    seen: dict[str, set[str]] = {}
    for mgr in cfg["customManagers"]:
        glob_pat = mgr["managerFilePatterns"][0]
        match_string = mgr["matchStrings"][0]
        # Python's `re` is strictly more permissive than what Renovate runs, so
        # checking only that a pattern compiles here would pass a config
        # Renovate rejects at load time — leaving the manager inert and the
        # pins unmanaged again, the exact failure this file exists to prevent.
        assert not _RE2_UNSUPPORTED.search(match_string), (
            f"{glob_pat}: matchString uses a construct RE2 rejects "
            f"(lookaround or backreference): {match_string}"
        )
        rx = re.compile(_js_regex_to_python(match_string))
        found = {
            m.group("depName")
            for f in sorted(ROOT.glob(glob_pat))
            for m in rx.finditer(f.read_text(encoding="utf-8"))
        }
        seen[glob_pat] = found

    for glob_pat, want in expected.items():
        assert glob_pat in seen, f"no customManager covers {glob_pat}"
        missing = want - seen[glob_pat]
        assert not missing, f"{glob_pat}: customManager matches nothing for {sorted(missing)}"


def test_the_builtin_pre_commit_manager_stays_disabled():
    """It cannot version a SHA-pinned rev, and it does not fail quietly.

    Reading a `rev:` it cannot parse, it proposes replacing the pin with a bare
    tag: #69, #70, #71 and #99 were all that same un-pinning, each one undoing
    the SHA discipline .claude/rules/github-actions-security.md requires. The
    SHA-pin test fails such a PR, so nothing merged — but the PR kept coming
    back, and a gate that has to keep rejecting the same proposal is the wrong
    place to solve it.

    Re-enabling the manager adds no coverage:
    test_the_renovate_custom_manager_matches_every_pre_commit_rev asserts the
    custom.regex manager already reaches every rev in the file.
    """
    cfg = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
    assert "pre-commit" not in cfg["enabledManagers"], (
        "the built-in pre-commit manager cannot version a 40-character SHA rev and "
        "repeatedly proposes un-pinning it to a tag; custom.regex covers those revs"
    )


def test_renovate_groups_each_tool_across_its_managers():
    """One PR per tool, or every PR is a partial bump.

    ruff on PyPI and ruff in mise.toml are separate packages to Renovate: the
    `mise` manager resolves it to the `astral-sh/ruff` GitHub release. Ungrouped
    they arrive as two PRs, and each one on its own fails
    test_every_ruff_call_site_names_the_same_version.
    """
    cfg = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
    groups = {
        r["groupName"]: set(r["matchPackageNames"])
        for r in cfg.get("packageRules", [])
        if "groupName" in r and "matchPackageNames" in r
    }
    assert {"ruff", "astral-sh/ruff"} <= groups.get("ruff", set()), (
        "ruff on PyPI and its mise.toml pin must share a groupName"
    )
    assert {"bandit", "PyCQA/bandit"} <= groups.get("bandit", set()), (
        "bandit and its pre-commit repo must share a groupName"
    )


def test_bandit_pin_matches_the_pre_commit_rev_comment():
    """Same discipline as ruff: `mise run security`, CI, and the pre-commit hook all
    read [tool.bandit] from pyproject.toml, so the version must not drift."""
    want = _pyproject_pin("bandit")
    config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert re.search(rf"#\s*{re.escape(want)}\b", config), (
        f".pre-commit-config.yaml does not name bandit {want}"
    )


def test_ci_breaking_marker_gate_matches_both_footer_spellings():
    """Conventional Commits treats `BREAKING CHANGE` and `BREAKING-CHANGE` as
    synonymous and release-please honours both, so a gate matching only the space
    form would wave through half the spellings.

    Reads the regex out of the workflow rather than restating it, so the test
    cannot pass against a literal the workflow no longer uses.
    """
    workflow = (ROOT / ".github/workflows/commit-lint.yml").read_text(encoding="utf-8")
    m = re.search(r'r"(\^BREAKING[^"]*)"', workflow)
    assert m, "could not find the breaking-footer regex in the workflow"
    footer = re.compile(m.group(1), re.M)
    assert footer.search("BREAKING CHANGE: drops the v1 store")
    assert footer.search("BREAKING-CHANGE: drops the v1 store")
    assert not footer.search("mentions a breaking change in prose")


# The required checks on `main`, from .claude/rules/github-actions-security.md.
# Read the live set with `gh api repos/<owner>/<repo>/rulesets/<id>`; this copy
# exists so the test below has something to resolve job names against.
_REQUIRED_CHECKS = frozenset(
    {"Validate", "Lint PR title", "Lint commit messages", "Analyze (python)", "Analyze (actions)"}
)


@pytest.mark.parametrize(
    "command",
    [
        # The defect: a SOURCE operand is a read. The guard's own denial message
        # says "Reading these paths is allowed"; `cat` of the same file always
        # was, so the asymmetry lived in the verb, not in the policy.
        "cp .mise/tasks/hook/_hooklib.py /tmp/x",
        "cp .mise/tasks/hook/ruff-hook.py /tmp/scratch/",
        "cp -r .mise/tasks/hook /tmp/backup",
        "cp -r scripts /tmp/backup",
    ],
)
def test_copying_out_of_the_protected_tree_is_a_read_not_a_write(command, monkeypatch, capsys):
    """Over-blocking, so it failed safe — and it is still worth fixing.

    A denial an agent cannot act on is the shape that gets a guard routed around
    rather than respected: told that reading is allowed while being refused a
    read, there is no correct next command. Returning without a SystemExit is
    also what a guard that parsed nothing does, so the predicate is asserted
    directly (tests-4f55c390).
    """
    mod = _load("deny-agents-path-hook")
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""
    assert mod._writes_protected(command) is False


@pytest.mark.parametrize(
    "command",
    [
        # the destination is last
        "cp /tmp/x .mise/tasks/hook/ruff-hook.py",
        "cp /tmp/x /tmp/y .mise/tasks/hook/",
        "mv /tmp/x .mise/tasks/hook/ruff-hook.py",
        "install /tmp/x .mise/tasks/hook/new.py",
        # ...unless an option names it, which inverts the position. Seeing one
        # falls back to scanning every operand rather than modelling the
        # inversion.
        "cp -t .mise/tasks/hook /tmp/x",
        "cp --target-directory=.mise/tasks/hook /tmp/x",
        "cp /tmp/x .claude/settings.json",
        # verbs that are not copy-shaped write every operand they name
        "rm .mise/tasks/hook/ruff-hook.py",
        "chmod +x .mise/tasks/hook/ruff-hook.py",
        "truncate -s 0 .mise/tasks/hook/ruff-hook.py",
    ],
)
def test_writing_into_the_protected_tree_is_still_blocked(command, monkeypatch, capsys):
    """The narrowing must not open the surface it was narrowing around."""
    mod = _load("deny-agents-path-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "enforcement surface" in capsys.readouterr().err


def test_the_agents_half_is_unaffected_by_the_operand_narrowing():
    """`.claude/agents/**` denies READ too, so its half matches command text and
    never asks which operand is written. Copying one out stays blocked."""
    mod = _load("deny-agents-path-hook")
    assert mod._references_agents("cp .claude/agents/x.md /tmp/y")


def test_stop_reminder_does_not_reclaim_that_the_guard_stops_per_turn_repeats():
    """`stop_hook_active` is true only on the forced continuation of one stop.

    It is false again on the next turn, so it cannot prevent the reminder
    repeating across TURNS — nothing persists between them for it to compare
    against. Two places claimed otherwise while the accurate statement sat in
    the inline comment twelve lines below the docstring.

    Pins the false claim OUT rather than pinning a phrasing in: asserting the
    current wording would fail the next editor who rewords it correctly, and
    the regression worth catching is the specific wrong sentence coming back.
    Whitespace is normalised because the claim wraps differently at any margin.
    """
    text = (ROOT / ".mise/tasks/hook/stop-reminder.py").read_text(encoding="utf-8")
    doc = " ".join(text.split('"""')[1].split())
    assert "keeps a long-lived branch full of uncommitted skill edits from blocking" not in doc
    assert "once per turn" in doc, "the docstring must say the reminder does repeat"


def test_bandit_exclusions_all_resolve():
    """Every excluded directory exists or is gitignored.

    A scan exclusion naming nothing is a standing instruction to skip a path,
    and the day someone creates that directory its Python is silently
    unscanned. `_extra` sat in both bandit scopes naming a directory no commit
    has ever created, with no rationale beside it while every other entry had
    one.

    Both copies are checked: pre-commit passes changed files explicitly, which
    bypasses `[tool.bandit] exclude_dirs`, so the hook restates the set — and a
    dead entry propagating into that restatement is the restatement working as
    designed on a wrong value.
    """
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    block = pyproject.split("[tool.bandit]", 1)[1]
    m = re.search(r"^exclude_dirs = \[([^\]]*)\]", block, re.M)
    assert m, "[tool.bandit] has no exclude_dirs"
    excluded = re.findall(r'"([^"]+)"', m.group(1))
    assert excluded, "exclude_dirs parsed empty; this test is checking nothing"

    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8").split()
    for name in excluded:
        assert (ROOT / name).exists() or any(name in line for line in gitignore), (
            f"[tool.bandit] excludes {name!r}, which does not exist and is not gitignored"
        )

    config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    hook = config.split("- id: bandit", 1)[1].split("- repo:", 1)[0]
    for name in excluded:
        assert re.escape(name).replace("/", "/") in hook or name in hook, (
            f"the bandit pre-commit hook does not exclude {name!r}; it would scan a "
            "different set than `mise run security` and CI"
        )
    assert "_extra" not in hook, "the bandit hook still excludes the removed `_extra`"


def test_no_required_check_job_can_be_skipped_into_a_pass():
    """A required check must never be reachable in the `skipped` state.

    GitHub reports a skipped job as SUCCESS to required-status-check evaluation.
    So a job whose name is a required check must satisfy BOTH of these, or the
    gate can be turned green without running:

    1. no job-level `if:` — an `if:` that evaluates false skips the job;
    2. no trigger the job is not meant to answer on. `workflow_dispatch` is the
       sharp one: anyone with write access can dispatch a workflow on a PR's
       head branch, and the resulting check run lands on the PR head SHA.

    `Lint commit messages` failed both at once — `if: github.event_name ==
    'pull_request'` inside validate-skills.yml, which declares
    `workflow_dispatch` — so dispatching Validate posted a green commit-lint
    over whatever the real run concluded. It now lives in commit-lint.yml,
    which triggers on `pull_request` alone.

    `Validate` keeps `workflow_dispatch` legitimately and is exempt from the
    trigger half: it carries no `if:`, so a dispatched run executes `mise run check`
    for real and can only report what it actually found. The `if:` half binds it
    like every other required job.
    """
    # Both suffixes: GitHub Actions loads `.yaml` as readily as `.yml`, so a
    # required check added in a `.yaml` file would never be inspected — the
    # exact bypass this gate exists to prevent, arriving through the glob.
    workflows = ROOT / ".github/workflows"
    for path in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
        spec = yaml.safe_load(path.read_text(encoding="utf-8"))
        # `on` is the YAML 1.1 boolean True, not the string, under safe_load.
        triggers = set(spec.get(True) or spec.get("on") or {})
        for job_id, job in (spec.get("jobs") or {}).items():
            if (job.get("name") or job_id) not in _REQUIRED_CHECKS:
                continue
            where = f"{path.name}:{job_id}"
            assert "if" not in job, (
                f"{where} is a required check with a job-level `if:` — a skipped "
                "job reports as success to branch protection"
            )
            if (job.get("name") or job_id) == "Validate":
                continue
            assert "workflow_dispatch" not in triggers, (
                f"{where} is a required check in a workflow that can be dispatched; "
                "a dispatched run posts a check run on the PR head SHA"
            )


def test_bandit_pre_commit_hook_scans_the_same_roots_as_make_security():
    """pre-commit passes changed files explicitly, bypassing both `-r skills/
    scripts/` and [tool.bandit] exclude_dirs — so the hook must restate them or
    it gates a different set than `mise run security` and CI."""
    config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    block = config.split("- id: bandit", 1)[1].split("- repo:", 1)[0]
    assert "files:" in block, "bandit hook must bound itself to the scanned roots"
    assert "skills" in block and "scripts" in block
    assert "tests" in block, "tests/ must stay excluded (B101 is the test mechanism)"


def test_every_pre_commit_rev_is_sha_pinned_with_a_version_comment():
    """github-actions-security.md requires it, and nothing enforced it.

    Two things depend on this shape, not just the security clause:

    1. A `rev:` naming a tag is mutable — the tag can be repointed at new code
       without the pin changing, and these repos execute arbitrary code inside
       the authoritative Validate job.
    2. The renovate.json custom manager that keeps these revs current matches
       `rev: <40-hex> # <version>`. A rev in any other shape is invisible to it,
       so un-pinning does not merely weaken the pin — it stops updates entirely.

    This was not hypothetical: PRs #69/#70/#71 were Renovate's built-in
    pre-commit manager proposing to replace a SHA with a tag, and #71 merged,
    leaving `pre-commit/pre-commit-hooks` tag-pinned until this test existed.
    """
    config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    revs = re.findall(r"^\s+rev:\s*(\S+)(.*)$", config, re.MULTILINE)
    assert revs, "no rev: lines found — has the config moved?"
    for value, trailer in revs:
        assert re.fullmatch(r"[0-9a-f]{40}", value), (
            f"rev {value!r} is not a 40-character commit SHA; a tag is mutable "
            "and the renovate custom manager cannot read it"
        )
        assert re.match(r"\s*#\s*\S+", trailer), (
            f"rev {value[:8]}… has no trailing version comment; Renovate takes currentValue from it"
        )


def test_the_renovate_custom_manager_matches_every_pre_commit_rev():
    """The pin shape above and the manager's regex must stay in step.

    Asserting the shape is not enough on its own: the guard that matters is that
    the *actual* pattern in renovate.json still matches every rev in the file.
    """
    cfg = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
    managers = [
        m
        for m in cfg.get("customManagers", [])
        if any(".pre-commit-config" in p for p in m.get("managerFilePatterns", []))
    ]
    assert len(managers) == 1, "expected exactly one custom manager for the pre-commit config"

    # managerFilePatterns must actually SELECT the file, which is a separate
    # question from whether matchStrings parses it. A bare
    # `^\.pre-commit-config\.yaml$` is a glob matching nothing, which is how this
    # manager first shipped — valid config, silently inert, and this test passed
    # anyway because it only ever exercised matchStrings.
    for raw in managers[0]["managerFilePatterns"]:
        assert _renovate_pattern_selects(raw, ".pre-commit-config.yaml"), (
            f"managerFilePatterns entry {raw!r} selects no file: as a glob it matches nothing, "
            "and a regex must be wrapped in slashes to be read as one"
        )

    # Renovate uses JS named groups (?<name>); Python spells them (?P<name>).
    pattern = re.compile(_js_regex_to_python(managers[0]["matchStrings"][0]))
    config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    matched = {m.group("depName") for m in pattern.finditer(config)}
    declared = set(re.findall(r"^\s+- repo:\s*https://github\.com/(\S+)", config, re.MULTILINE))
    assert matched == declared, (
        f"custom manager misses {sorted(declared - matched)}; those revs get no updates"
    )


def _run_steps(workflow: str, job: str = "validate") -> list[tuple[str, str]]:
    """(name, run-body) for each step in `job` that executes something.

    Parsed, not pattern-matched. Four separate bypasses of this guard came from
    hand-rolling the YAML: splitting on `- name:`/`- uses:` made a bare `- run:`
    step invisible as a boundary and merged it into its predecessor's body, so a
    `- run: ./deploy.sh` after the allowed install step was scanned as part of
    that step and waved through. Key order, block scalars, and quoting were the
    same accident waiting to happen. A parser knows all of it.

    Name is "" for an unnamed step, which is not the gate step's name, so such a
    step fails on its own rather than needing a rule of its own.
    """
    steps = yaml.safe_load(workflow)["jobs"][job].get("steps") or []
    return [(step.get("name") or "", step["run"]) for step in steps if "run" in step]


def _shell_tokens(body: str) -> list[str] | None:
    """Shell-aware tokens of a run body, comments removed; None if unparseable.

    shlex rather than a regex, because a regex cannot tell a comment from a hash
    inside a string. `echo " # x"; uv run …` defeated the previous
    `(^|\\s)#.*$` strip: the space inside the quotes looked like the start of a
    comment, so everything after it — including the `uv` — was deleted before the
    scan. Measured; the same line with the space removed was caught, which is why
    the hole survived review once.

    None on unbalanced quoting so the caller fails closed. Returning the raw
    tokens there would let an unparseable body match nothing and pass.
    """
    try:
        return shlex.split(body, comments=True)
    except ValueError:
        return None


_GATE_TOKENS = ["mise", "run", "check"]


def _gate_violations(validate_job: str) -> list[str]:
    """Every step that is neither the gate nor a `uses:` action step.

    Classification is by token, not by substring: a step whose *comment* mentions
    the gate used to be accepted as the gate and skip the smuggling check
    entirely, so a second step carrying that name could run anything it liked.

    The gate body must be exactly `mise run check`, and there must be exactly one
    such step. Accepting the words merely *among* the tokens let
    `echo make check && uv run …` pass as the gate, and counting nothing let a
    second identical gate step through — neither is the single invocation the
    job is supposed to be.

    No other step may have a `run:` body. Tools install through the pinned
    mise-action from `mise.lock`, so the setup-step allowlist that once admitted
    a checksum-verified `curl` is gone, and with it every way to hide a command
    inside an allowed setup step.
    """
    problems = []
    gates = 0
    steps = yaml.safe_load(validate_job)["jobs"]["validate"].get("steps") or []
    for step in steps:
        name = step.get("name") or ""
        if "run" not in step:
            if "uses" not in step:
                problems.append(f"step {name!r} neither runs the gate nor uses an action")
            continue
        tokens = _shell_tokens(step["run"])
        if tokens is None:
            problems.append(f"step {name!r} has a run body that is not parseable as shell")
            continue
        if tokens == _GATE_TOKENS:
            gates += 1
            if name != "Run the repository gate":
                problems.append(f"unexpected step running the gate: {name!r}")
            continue
        problems.append(
            f"the Validate job runs {name!r} outside `mise run check` — a gate belongs "
            "in .mise/tasks/check, not in a second copy here"
        )
    if gates != 1:
        problems.append(f"expected exactly one `mise run check` step, found {gates}")
    return problems


def test_ci_runs_the_repository_gate_through_mise_run_check():
    """The Validate job must invoke `mise run check`, not restate its gates.

    Replaces the old per-target assertions. Those pinned CI and the Makefile to
    the same shape, but a *new* target added to `make check` was still absent
    from CI until someone noticed — the assertion could only catch drift in
    steps that already existed. Running the one gate task removes the second
    copy instead of guarding it.
    """
    # No gate may run outside `mise run check`.
    #
    # Matching each gate name against the `run:` lines was the obvious check and
    # is useless: a reintroduced security step runs `bandit ...`, which contains
    # no "security".
    #
    # The property is stated directly instead, in `_gate_violations`: exactly
    # one step runs `mise run check` and nothing else, and every other step is
    # a `uses:` action. mise-action installs the pinned tools from mise.lock, so
    # no setup step needs a `run:` body of its own.
    #
    # The separate `run:` line assertion this replaced is subsumed: `gates != 1`
    # fails when that step is missing, and it checks the parsed command rather
    # than the file's text.
    workflow = (ROOT / ".github/workflows/validate-skills.yml").read_text(encoding="utf-8")
    assert _gate_violations(workflow) == []


def test_validate_job_installs_tools_through_the_pinned_mise_action():
    """Tools come from mise.lock, checksum-verified, through a SHA-pinned action.

    MISE_LOCKED makes an install that the lock does not cover fail the job
    instead of resolving a version on the fly.

    The shape is asserted, never the values: Renovate moves the action SHA and
    the mise version in the workflow, and a copy of either here failed every one
    of those PRs (#172, #173).
    """
    workflow = (ROOT / ".github/workflows/validate-skills.yml").read_text(encoding="utf-8")
    assert re.search(r"uses: jdx/mise-action@[0-9a-f]{40} # v\d+\.\d+\.\d+$", workflow, re.M)
    steps = yaml.safe_load(workflow)["jobs"]["validate"]["steps"]
    mise = next(s for s in steps if s.get("uses", "").startswith("jdx/mise-action@"))
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(mise["with"]["version"]))
    assert 'MISE_LOCKED: "1"' in workflow


# The one legitimate gate step, for composing synthetic jobs that need it present.
_GATE_STEP = {"name": "Run the repository gate", "run": "mise run check"}


def _job(*steps: dict) -> str:
    """A synthetic workflow containing `validate` with the given steps.

    Emitted through the YAML dumper rather than assembled as text, so a fixture
    cannot encode an indentation assumption the parser does not share — the
    thing that made the previous hand-rolled fixtures agree with a broken parser.
    """
    return yaml.safe_dump({"jobs": {"validate": {"steps": list(steps)}}})


def test_a_comment_naming_the_gate_does_not_make_a_step_the_gate():
    """The classification hole: a second step named like the gate ran unchecked.

    `"make check" in body` matched the words wherever they appeared, so a step
    could carry them in a shell comment, take the gate branch, and skip the
    smuggling check entirely — while running whatever it liked.
    """
    smuggler = {
        "name": "Run the repository gate",
        "run": "# mise run check\nuv run --extra dev bandit",
    }
    assert _gate_violations(_job(_GATE_STEP, smuggler)) != []


@pytest.mark.parametrize(
    "line",
    [
        'echo " # harmless"; uv run --extra dev bandit',
        "echo ' # harmless'; uv run --extra dev bandit",
    ],
    ids=["double-quoted", "single-quoted"],
)
def test_a_hash_inside_a_string_does_not_hide_a_command(line):
    """A quoted hash defeated the regex that stripped comments.

    `(^|\\s)#.*$` read the space inside the quotes as the start of a comment and
    deleted the rest of the line, `uv` included. Note the space: without it the
    regex did catch this, which is how the hole survived a review that named the
    unspaced form.
    """
    step = {"name": "Install opengrep", "run": line}
    assert _gate_violations(_job(_GATE_STEP, step)) != []


def test_an_unnamed_run_step_is_its_own_step():
    """An unnamed `- run:` step was absorbed into the previous step's body.

    Splitting on `- name:`/`- uses:` made a bare `- run:` invisible as a
    boundary, so a repository command placed after the allowed install step was
    scanned as part of it — and passed, since it contains neither `make` nor
    `uv`. Parsed as its own step it has no name, which no allowlist contains.
    """
    install = {"name": "Install opengrep", "run": "curl -sSfL -o /tmp/og https://x"}
    job = _job(install, {"run": "./scripts/deploy-everything.sh"}, _GATE_STEP)
    assert [name for name, _ in _run_steps(job)] == ["Install opengrep", "", _GATE_STEP["name"]]
    assert _gate_violations(job) != []


def test_the_gate_step_must_be_exactly_mise_run_check():
    """`echo mise run check && uv run …` contained the tokens without being the gate.

    Adjacency was too weak: any body mentioning the words in order was
    classified as the gate and skipped the smuggling check.
    """
    extra = {
        "name": "Run the repository gate",
        "run": "echo mise run check && uv run --extra dev bandit",
    }
    assert _gate_violations(_job(_GATE_STEP, extra)) != []


def test_exactly_one_gate_step_is_required():
    """Two gate steps, or none, is not the single invocation the job is meant to be."""
    assert _gate_violations(_job(_GATE_STEP, dict(_GATE_STEP))) != []
    install = {"name": "Install mise", "uses": "jdx/mise-action@0"}
    assert _gate_violations(_job(install)) != []


def test_any_second_run_step_is_a_violation():
    """No setup step may run a shell body: tools install through mise-action.

    The old allowlist admitted one named install step and then had to police
    what its body invoked; every hole in that policing was a way to run
    repository code outside the gate. With no `run:` setup step left, the rule
    is simply that the gate is the only `run:` step.
    """
    install = {"name": "Install opengrep", "run": "curl x | sh"}
    assert _gate_violations(_job(install, _GATE_STEP)) != []


def test_an_unparseable_run_body_fails_closed():
    """Unbalanced quoting cannot be classified, so it is a violation, not a pass."""
    broken = {"name": "Install opengrep", "run": 'echo "unterminated'}
    assert _gate_violations(_job(_GATE_STEP, broken)) != []


def test_mise_check_still_covers_every_gate():
    """The collapse is only safe while `check` actually runs everything.

    Pins the task list, so dropping one from `mise run check` — which would now
    silently drop it from CI too — fails here instead of quietly narrowing the
    gate.
    """
    read_only, writers = check_phases(ROOT)
    targets = {*read_only, *writers}
    required = {
        "validate",
        "validate-rules",
        "version-sync",
        "audit-consistency",
        "index-check",
        "lint",
        "format-check",
        "security",
        "opengrep",
        "typecheck",
        "test",
        "prek",
    }
    assert required <= targets, f"`mise run check` no longer runs: {sorted(required - targets)}"


def test_validate_rules_hook_surfaces_validator_failure(monkeypatch, tmp_path, capsys):
    """The subprocess payload — run the two validators, set `failed`, surface stderr,
    exit 2 — was untested; only the early-return guards were. Stub the validators as
    failing and assert the hook blocks the call with their output."""
    mod = _load("validate-rules-hook")
    rules = tmp_path / ".claude" / "rules"
    rules.mkdir(parents=True)
    rule = rules / "bad.md"
    rule.write_text("# Bad\n", encoding="utf-8")
    # The existence guard needs both validator scripts present.
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "validate-rules.py").touch()
    anatomy = tmp_path / "skills" / "nitpicker" / "scripts"
    anatomy.mkdir(parents=True)
    (anatomy / "check-rules-anatomy.py").touch()
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)

    def _failing_run(cmd, *a, **k):
        """Simulate a validator that exits non-zero with a violation."""

        class _R:
            """Stand-in for a failed CompletedProcess."""

            returncode = 1
            stdout = ""
            stderr = "RULE VIOLATION: hedged language in bad.md\n"

        return _R()

    monkeypatch.setattr(mod.subprocess, "run", _failing_run)
    payload = {"tool_name": "Edit", "tool_input": {"file_path": str(rule)}}
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps(payload), monkeypatch)
    assert exc.value.code == 2
    assert "RULE VIOLATION" in capsys.readouterr().err


def _rules_hook_argvs(monkeypatch, tmp_path, files, edited_rel):
    """Run validate-rules-hook over a rules tree holding `files` (name -> text, or
    a Path for a symlink target) and return the argv of every command it ran."""
    mod = _load("validate-rules-hook")
    rules = tmp_path / ".claude" / "rules"
    rules.mkdir(parents=True, exist_ok=True)  # a test may have linked it elsewhere
    for rel, content in files.items():
        (rules / rel).parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, Path):
            (rules / rel).symlink_to(content)
        else:
            (rules / rel).write_text(content, encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "validate-rules.py").touch()
    anatomy = tmp_path / "skills" / "nitpicker" / "scripts"
    anatomy.mkdir(parents=True)
    (anatomy / "check-rules-anatomy.py").touch()
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod, "SHIPPED_ROOT", tmp_path)
    seen: list[list[str]] = []

    def _record(cmd, *_a, **_k):
        """Record the argv and pass."""
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mod.subprocess, "run", _record)
    edited = str(rules / edited_rel)
    _run(mod, json.dumps({"tool_input": {"file_path": edited}}), monkeypatch)
    return seen, Path(os.path.realpath(rules)), edited


def test_validate_rules_hook_argv_carries_the_rules_listing_not_the_payload_path(
    monkeypatch, tmp_path
):
    """CodeQL alert #4 (py/command-line-injection): the payload path reached the
    validator's argv, and no containment guard cleared it. The argv is now the
    rules tree listed from disk; the payload only decides whether to run."""
    files = {r: "x\n" for r in ("b-rule.md", "a-rule.md", "nested/c-rule.md", "notes.txt")}
    seen, real, edited = _rules_hook_argvs(monkeypatch, tmp_path, files, "nested/../a-rule.md")
    expected = [str(real / r) for r in ("a-rule.md", "b-rule.md", "nested/c-rule.md")]
    assert seen[0][-4:] == ["--", *expected]
    assert edited not in seen[0]


def test_validate_rules_hook_leaves_a_rule_symlinked_outside_the_project_out_of_argv(
    monkeypatch, tmp_path
):
    """The validator reads every target it is given, so an escaping link would put
    an outside file's contents in the diagnostics. The anatomy check, run over the
    whole tree, is what reports the link."""
    outside = tmp_path.parent / f"{tmp_path.name}-outside.md"
    outside.write_text("secret\n", encoding="utf-8")
    files = {"a-rule.md": "x\n", "escape.md": outside}
    seen, real, _ = _rules_hook_argvs(monkeypatch, tmp_path, files, "a-rule.md")
    assert seen[0][-2:] == ["--", str(real / "a-rule.md")]
    assert not any("escape.md" in arg for arg in seen[0])
    assert seen[1][-1] == "."


def test_validate_rules_hook_skips_the_validator_when_nothing_is_listed(monkeypatch, tmp_path):
    """A bare `--` makes validate-rules.py discover its own tree instead, so with no
    rule left to pass the validator is not run; the anatomy check still is.

    The listing is empty when `.claude/rules` itself links outside the project:
    the edited file passes the rules-dir guard, and every listed file fails the
    project-root one."""
    outside = tmp_path.parent / f"{tmp_path.name}-outside-rules"
    outside.mkdir()
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "rules").symlink_to(outside)
    seen, _, _ = _rules_hook_argvs(monkeypatch, tmp_path, {"a-rule.md": "x\n"}, "a-rule.md")
    anatomy = tmp_path / "skills" / "nitpicker" / "scripts" / "check-rules-anatomy.py"
    assert seen == [["python3", str(anatomy), "."]]


def test_stop_reminder_flags_untracked_new_command(monkeypatch, capsys):
    """A brand-new unstaged command file appears only in `git ls-files --others`,
    not in either `git diff` form — it must still be flagged."""
    mod = _load("stop-reminder")

    def _run_git(argv, *a, **k):
        """Return an untracked-only path set, mimicking ls-files --others."""
        untracked = "--others" in argv
        paths = ["skills/nitpicker/commands/newcmd.md"] if untracked else []

        class _R:
            """Stand-in for CompletedProcess with NUL-separated stdout."""

            returncode = 0
            stdout = "\0".join([*paths, ""])

        return _R()

    monkeypatch.setattr(mod.subprocess, "run", _run_git)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    mod.main()
    assert "skills/nitpicker/commands/newcmd.md" in _stop_output(capsys)[0]


# ── fail-open guards and module entry points (tests-33e74157) ─────────────────

ALL_HOOKS = [
    "validate-json-hook",
    "validate-skill-hook",
    "check-version-sync-hook",
    "ruff-hook",
    "validate-rules-hook",
    "validate-audit-findings-hook",
    "deny-agents-path-hook",
    "stop-reminder",
]


def _script_repo(tmp_path: Path) -> Path:
    """A minimal REPO_ROOT the hooks will accept.

    `_hooklib.repo_root()` only honours $REPO_ROOT when the directory really
    contains .mise/tasks/hook/_hooklib.py, so a bare tmp dir is silently ignored.
    Callers must also drop $CLAUDE_PROJECT_DIR: it is checked first and points at
    the real checkout inside a Claude Code session, which silently wins.
    """
    hooks = tmp_path / ".mise" / "tasks" / "hook"
    hooks.mkdir(parents=True)
    shutil.copy(HOOKS_DIR / "_hooklib.py", hooks / "_hooklib.py")
    for rel in (
        "scripts/validate-skill.py",
        "scripts/validate-rules.py",
        "scripts/validate-evals.py",
        "scripts/check-version-sync.py",
        "skills/nitpicker/scripts/check-rules-anatomy.py",
        "skills/nitpicker/scripts/findings.py",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("", encoding="utf-8")
    return tmp_path


# (hook, event payload builder, expected stderr marker). Each payload drives the
# hook to an outcome only main() can produce — a bare import cannot exit 2.
SCRIPT_ENTRY_CASES = [
    ("validate-json-hook", "bad.json", "INVALID JSON"),
    ("validate-skill-hook", "skills/foo/SKILL.md", ""),
    ("check-version-sync-hook", "package.json", "Run ./scripts/bump-version.py"),
    ("ruff-hook", "lint_me.py", "RUFF SAID NO"),
    ("validate-rules-hook", ".claude/rules/a-rule.md", "RULE VIOLATION"),
    ("validate-audit-findings-hook", "docs/audit/findings/a/open/a-11111111.md", "not a valid"),
    ("validate-evals-hook", "skills/foo/evals/evals.json", "EVAL SET BROKEN"),
]


@pytest.mark.parametrize(("name", "rel", "marker"), SCRIPT_ENTRY_CASES)
def test_hook_runs_as_a_script(name, rel, marker, monkeypatch, tmp_path, capsys):
    """Covers each `if __name__ == '__main__'` body, and proves it is wired.

    Deleting `main()` from the guard makes these fail: the module still imports
    cleanly under runpy, but nothing exits 2 and nothing reaches stderr.
    """
    import subprocess as _subprocess

    repo = _script_repo(tmp_path)
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{"a": 1,}' if rel.endswith(".json") else "x = 1\n", encoding="utf-8")

    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)  # checked first; would win
    monkeypatch.setenv("REPO_ROOT", str(repo))
    monkeypatch.setattr(shutil, "which", lambda _n: "/usr/bin/ruff")
    monkeypatch.setattr(
        _subprocess, "run", lambda *_a, **_k: _Result(returncode=1, stdout=marker or "FAILED")
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_input": {"file_path": rel}})))

    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / f"{name}.py"), run_name="__main__")
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert err.strip(), f"{name}: exited 2 with nothing on stderr"
    if marker:
        assert marker in err


def test_deny_agents_hook_runs_as_a_script(monkeypatch, capsys):
    """The __main__ path must behave like the imported one — it is how the hook actually runs."""
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({"tool_input": {"command": "cat .claude/agents/x.md"}})),
    )
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "deny-agents-path-hook.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "DENIED" in capsys.readouterr().err


def test_stop_reminder_runs_as_a_script(monkeypatch, capsys):
    """The __main__ path must behave like the imported one."""
    import subprocess as _subprocess

    def _fake_git(cmd, *a, **k):
        """Report a staged command file, and nothing in the worktree."""
        staged = "--cached" in cmd
        return _Result(stdout="skills/nitpicker/commands/audit.md\0" if staged else "")

    monkeypatch.setattr(_subprocess, "run", _fake_git)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    runpy.run_path(str(HOOKS_DIR / "stop-reminder.py"), run_name="__main__")
    assert "skills/nitpicker/commands/audit.md" in _stop_output(capsys)[0]


PATH_GUARD_HOOKS = ["validate-json-hook", "validate-skill-hook", "check-version-sync-hook"]


@pytest.mark.parametrize("name", PATH_GUARD_HOOKS)
def test_path_outside_the_repo_is_a_silent_noop(name, monkeypatch, tmp_path, capsys):
    """Containment: an edit resolving outside REPO_ROOT must not be validated."""
    mod = _load(name)
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path / "repo")
    outside = tmp_path / "elsewhere" / "config.json"
    outside.parent.mkdir(parents=True)
    outside.write_text("{,}", encoding="utf-8")  # invalid on purpose
    _run(mod, json.dumps({"tool_input": {"file_path": str(outside)}}), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


VALIDATOR_HOOKS = [
    ("validate-skill-hook", "skills/foo/SKILL.md"),
    ("check-version-sync-hook", "package.json"),
    ("validate-rules-hook", ".claude/rules/a-rule.md"),
    ("validate-evals-hook", "skills/foo/evals/evals.json"),
]


@pytest.mark.parametrize(("name", "rel"), VALIDATOR_HOOKS)
def test_missing_validator_script_reports_the_skip(name, rel, monkeypatch, tmp_path, capsys):
    """A checkout without the validator must not traceback, and must say so.

    SHIPPED_ROOT is what gets emptied: validators are executed from the checkout
    the hook ships in, never from REPO_ROOT (audit-1e48d360).
    """
    mod = _load(name)
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod, "SHIPPED_ROOT", tmp_path / "empty")
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("whatever\n", encoding="utf-8")
    payload = json.dumps({"tool_input": {"file_path": str(target)}})
    assert name in _reports_skip(mod, payload, monkeypatch, capsys)


def test_validate_rules_hook_reports_when_its_shipped_scripts_are_absent(
    monkeypatch, tmp_path, capsys
):
    """`SHIPPED_ROOT`, not `REPO_ROOT`, is what has to be emptied to reach this.

    Beyond the generic missing-validator case, this pins that the hook never
    shells out when the scripts shipped beside it are absent.
    """
    mod = _load("validate-rules-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod, "SHIPPED_ROOT", tmp_path / "empty")
    target = tmp_path / ".claude" / "rules" / "a-rule.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("whatever\n", encoding="utf-8")

    def _boom(*_a, **_k):
        """Fail loudly if the hook shells out with no validator on disk."""
        raise AssertionError("subprocess ran despite the shipped scripts being absent")

    monkeypatch.setattr(mod.subprocess, "run", _boom)
    payload = json.dumps({"tool_input": {"file_path": str(target)}})
    assert "validate-rules-hook" in _reports_skip(mod, payload, monkeypatch, capsys)


@pytest.mark.parametrize(
    "rel",
    [
        ".claude/rules-evil/a.md",  # sibling whose name starts with the rules dir
        ".claude/notrules/a.md",  # outside entirely
        ".claude/rules/a.txt",  # inside, wrong suffix
    ],
    ids=["prefix-sibling", "outside", "wrong-suffix"],
)
def test_validate_rules_hook_ignores_paths_outside_the_rules_dir(
    rel, monkeypatch, tmp_path, capsys
):
    """The containment guard, including the case a bare prefix test would miss.

    The check is `realpath(path).startswith(realpath(rules_dir) + os.sep)`. The
    trailing separator is what rejects `.claude/rules-evil/` — without it that
    sibling passes, because its path genuinely starts with the rules directory's
    path. A file inside the tree but not a `.md` is rejected by the same branch.
    """
    mod = _load("validate-rules-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    (tmp_path / ".claude" / "rules").mkdir(parents=True, exist_ok=True)
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("whatever\n", encoding="utf-8")

    def _boom(*_a, **_k):
        """Fail loudly if the hook runs a validator on a path it should ignore."""
        raise AssertionError(f"validator ran on {rel}, which is outside .claude/rules/")

    monkeypatch.setattr(mod.subprocess, "run", _boom)
    _run(mod, json.dumps({"tool_input": {"file_path": str(target)}}), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_validate_json_non_existent_path_is_a_silent_noop(monkeypatch, tmp_path, capsys):
    """A deleted or renamed file is not a JSON defect."""
    mod = _load("validate-json-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    payload = {"tool_input": {"file_path": str(tmp_path / "gone.json")}}
    _run(mod, json.dumps(payload), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_version_sync_surfaces_checker_output_when_it_fails_without_problems(
    monkeypatch, tmp_path, capsys
):
    """The checker exiting non-zero with no parsed problem lines must still reach
    the agent — silence here would report a desync as clean."""
    mod = _load("check-version-sync-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod, "SHIPPED_ROOT", tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "check-version-sync.py").write_text("", encoding="utf-8")
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")

    class _R:
        """Stand-in for a checker that failed with output on stdout."""

        returncode = 1
        stdout = "checker blew up"
        stderr = ""

    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _R())
    payload = {"tool_input": {"file_path": str(tmp_path / "package.json")}}
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps(payload), monkeypatch)
    assert exc.value.code == 2
    assert "checker blew up" in capsys.readouterr().err


def test_stop_reminder_reports_the_skip_when_git_fails(monkeypatch, capsys):
    """A git call that fails (detached worktree, broken index) must not be read as
    'nothing pending' *and* must not crash the stop. The test used to assert
    silence, which is exactly the 'nothing pending' reading (audit-38c90f58):
    the skip now exits 1 through `report_skip`, naming git's exit and message."""
    mod = _load("stop-reminder")

    class _R:
        """Stand-in for git reporting 'not a repository'."""

        returncode = 128
        stdout = ""
        stderr = "fatal: not a git repository\n"

    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _R())
    err = _reports_skip(mod, "{}", monkeypatch, capsys)
    assert "stop-reminder" in err
    assert "git exited 128: fatal: not a git repository" in err


@pytest.mark.parametrize(
    "command",
    [
        # `**` adjacent to other characters in a component: CPython <3.13 raises
        # ValueError from Path.glob, which the guard used to swallow — while the
        # shell expands it into the protected tree all the same.
        "cat .cl**de/agents/*.md",
        "cat .cl**de/agents/brand-new-agent.md",
        "cp x.md .cl**de/agents/brand-new-agent.md",  # a write, not just a read
        "cd .cl**de && cat agents/*.md",  # via the cd-base expansion
        "printf x > .clau**/agents/new.md",  # via the parent probe
        # Runs longer than two: `str.replace("**", "*")` consumes stars pairwise,
        # so `.cl***de` collapsed to `.cl**de` — still raising, still a bypass.
        # Only a whole-run collapse closes these.
        "cat .cl***de/agents/*.md",
        "cat .cl****de/agents/*.md",
        "cp x.md .cl***de/agents/new.md",
        "cd .cl***de && cat agents/*.md",
        "printf x > .clau***/agents/new.md",
    ],
)
def test_deny_agents_blocks_globstar_spelled_paths(command, monkeypatch):
    """A `**`-adjacent glob must not slip through on 3.11/3.12.

    `Path.glob` raises ValueError there; treating that as "no match" let the
    token pass unexamined. Caught by CodeRabbit on PR #95.
    """
    mod = _load("deny-agents-path-hook")
    assert mod._references_agents(command) is True
    event = json.dumps({"tool_input": {"command": command}})
    with pytest.raises(SystemExit) as exc:
        _run(mod, event, monkeypatch)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "command",
    [
        # Non-path tokens that ALSO raise in Path.glob on <3.13. A blanket
        # fail-closed on the exception would deny every one of these — this hook
        # gates every Bash call, so that trade is not available.
        'python -c "print(2**8)"',
        "grep a**b file.txt",
        "grep a***b file.txt",
        "awk '{print 2**3}' data.txt",
        "make check",
    ],
)
def test_deny_agents_allows_non_path_tokens_that_break_glob(command, monkeypatch):
    """Ordinary tokens carrying glob metacharacters must not deny the call."""
    mod = _load("deny-agents-path-hook")
    assert mod._references_agents(command) is False
    _run(mod, json.dumps({"tool_input": {"command": command}}), monkeypatch)  # no SystemExit


def test_deny_agents_blocks_globstar_paths_on_a_stdlib_that_rejects_them(monkeypatch):
    """The version-independent form of the test above.

    The real bypass only reproduces on CPython 3.11/3.12, where `Path.glob`
    raises on a `**`-adjacent component; 3.13+ accepts the pattern and blocks it
    without the fallback. CI pins no Python version, so on a modern interpreter
    the parametrized test above passes with or without the fix. This one forces
    the <3.13 behaviour, so a revert of `_shell_glob` fails on every runtime.
    """
    mod = _load("deny-agents-path-hook")
    real_glob = Path.glob

    def _pre_313(self, pattern, *a, **k):
        """Reproduce CPython <3.13 raising on an adjacent '**' pattern."""
        if "**" in pattern:
            raise ValueError("Invalid pattern: '**' can only be an entire path component")
        return real_glob(self, pattern, *a, **k)

    monkeypatch.setattr(Path, "glob", _pre_313)
    assert mod._references_agents("cat .cl**de/agents/*.md") is True
    assert mod._references_agents("cp x.md .cl**de/agents/brand-new-agent.md") is True
    # Longer runs must collapse in one step, not pairwise — `.cl***de` -> `.cl*de`,
    # never `.cl**de` (which would raise again and slip through).
    assert mod._references_agents("cat .cl***de/agents/*.md") is True
    assert mod._references_agents("cp x.md .cl****de/agents/new.md") is True
    # and the non-path tokens that share the raising class stay allowed
    assert mod._references_agents('python -c "print(2**8)"') is False
    assert mod._references_agents("grep a***b file.txt") is False


def test_shell_glob_returns_empty_when_every_spelling_fails(monkeypatch, tmp_path):
    """The last-resort arm: when both the raw and the normalised pattern raise,
    the helper yields nothing rather than propagating out of the hook."""
    mod = _load("deny-agents-path-hook")

    def _raises(*_a, **_k):
        """Simulate glob refusing a pattern with OSError."""
        raise OSError("unsupported pattern")

    monkeypatch.setattr(Path, "glob", _raises)
    assert mod._shell_glob(tmp_path, "a*/x.md") == []
    assert mod._references_agents("cd d*/ && cat a*/x.md") is False


# ── validate-audit-findings-hook: the store's own gate ────────────────────────


def _findings_repo(tmp_path: Path) -> Path:
    """Build a tmp repo carrying a real copy of the shipped findings.py."""
    _copy_shipped_scripts(tmp_path)
    return tmp_path


def test_audit_findings_ignores_a_path_outside_the_store(monkeypatch, tmp_path, capsys):
    """An edit outside docs/audit/findings/ must not invoke findings.py at all."""
    mod = _load("validate-audit-findings-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod.subprocess, "run", _never_run("no subprocess for an out-of-store path"))
    other = tmp_path / "README.md"
    other.write_text("hi\n", encoding="utf-8")
    _run(mod, json.dumps({"tool_input": {"file_path": str(other)}}), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def _never_run(msg: str):
    """Build a fake that fails the test if it is ever called."""

    def _boom(*_a, **_k):
        """Fail the test with the caller's message."""
        raise AssertionError(msg)

    return _boom


def test_audit_findings_ledger_failure_exits_2(monkeypatch, tmp_path, capsys):
    """A corrupt resolved.jsonl must reach the agent — the ledger is append-only,
    so a bad record silently accepted is permanent."""
    mod = _load("validate-audit-findings-hook")
    repo = _findings_repo(tmp_path)
    monkeypatch.setattr(mod, "REPO_ROOT", repo)
    monkeypatch.setattr(mod, "FINDINGS", repo / "skills" / "nitpicker" / "scripts" / "findings.py")
    ledger = repo / "docs" / "audit" / "findings" / "resolved.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("{not json}\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps({"tool_input": {"file_path": str(ledger)}}), monkeypatch)
    assert exc.value.code == 2
    assert "resolved.jsonl failed store validation" in capsys.readouterr().err


def test_audit_findings_index_failure_exits_2(monkeypatch, tmp_path, capsys):
    """INDEX.md drift fails `mise run check`; a silent regeneration failure would hand
    the agent a red build with no cause."""
    mod = _load("validate-audit-findings-hook")
    repo = _findings_repo(tmp_path)
    monkeypatch.setattr(mod, "REPO_ROOT", repo)
    index = repo / "docs" / "audit" / "findings" / "INDEX.md"
    index.parent.mkdir(parents=True)
    index.write_text("stale\n", encoding="utf-8")

    class _R:
        """Stand-in for an index regeneration that failed."""

        returncode = 1
        stdout = ""
        stderr = "index blew up"

    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _R())
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps({"tool_input": {"file_path": str(index)}}), monkeypatch)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "INDEX.md regeneration failed" in err
    assert "index blew up" in err


# ── the success arms: a passing validator must exit silently ──────────────────
#
# Every subprocess-driven hook had only its failure path tested, so the
# "validator returned 0, stay quiet" branch was never taken. A hook that started
# exiting 2 on success would block every edit in the session.


def test_ruff_hook_silent_when_ruff_is_clean(monkeypatch, tmp_path, capsys):
    """A clean file produces no output and no exit."""
    mod = _load("ruff-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    f = tmp_path / "clean.py"
    f.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(mod.shutil, "which", lambda _n: "/usr/bin/ruff")
    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _Result())
    _run(mod, json.dumps({"tool_input": {"file_path": str(f)}}), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_version_sync_hook_silent_when_versions_agree(monkeypatch, tmp_path, capsys):
    """Matching manifests produce no output."""
    mod = _load("check-version-sync-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod, "SHIPPED_ROOT", tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "check-version-sync.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _Result(stdout="  OK  all\n"))
    payload = {"tool_input": {"file_path": str(tmp_path / "package.json")}}
    _run(mod, json.dumps(payload), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_validate_skill_hook_silent_when_the_skill_is_valid(monkeypatch, tmp_path, capsys):
    """A valid skill produces no output."""
    mod = _load("validate-skill-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "validate-skill.py").write_text("", encoding="utf-8")
    skill = tmp_path / "skills" / "foo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: foo\n---\n", encoding="utf-8")
    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _Result(stdout="OK\n"))
    _run(mod, json.dumps({"tool_input": {"file_path": str(skill)}}), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_validate_rules_hook_silent_when_both_validators_pass(monkeypatch, tmp_path, capsys):
    """Also covers the loop's continue arm: the first validator returning 0 must
    not short-circuit the second."""
    mod = _load("validate-rules-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "validate-rules.py").write_text("", encoding="utf-8")
    anatomy = tmp_path / "skills" / "nitpicker" / "scripts"
    anatomy.mkdir(parents=True)
    (anatomy / "check-rules-anatomy.py").write_text("", encoding="utf-8")
    rule = tmp_path / ".claude" / "rules" / "a-rule.md"
    rule.parent.mkdir(parents=True)
    rule.write_text("body\n", encoding="utf-8")

    calls = []

    def _ok(cmd, *a, **k):
        """Record the argv and report success."""
        calls.append(cmd)
        return _Result()

    monkeypatch.setattr(mod.subprocess, "run", _ok)
    _run(mod, json.dumps({"tool_input": {"file_path": str(rule)}}), monkeypatch)
    # Assert WHICH validators ran: a bare `len(calls) == 2` also passes if the
    # hook ran one of them twice and never invoked the other.
    commands = [" ".join(cmd) for cmd in calls]
    assert len(commands) == 2
    assert any("validate-rules.py" in cmd for cmd in commands)
    assert any("check-rules-anatomy.py" in cmd for cmd in commands)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


# ── post-bash-revalidate: the Bash-edit half of the enforcement surface ────────
#
# The five Write|Edit validators never see a `sed -i`/redirection/`git mv` edit;
# this hook is what re-runs the whole-tree gates for those. It takes no stdin —
# it asks git what is dirty — so every test drives it through a fake
# subprocess.run that dispatches on argv.


class _Result:
    """Stand-in for CompletedProcess in the revalidate tests."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        """Store the three fields the hook reads."""
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _revalidate(monkeypatch, tmp_path, *, status, gate=None, gates_on_disk=True, missing_bins=()):
    """Load the hook against a tmp REPO_ROOT with subprocess.run faked.

    `status` is the _Result for `git status`; `gate` is called with each gate's
    argv and returns that gate's _Result (default: success). Either may be an
    exception instance instead, which the fake runner raises — that is how the
    timeout and OSError arms are driven.

    `missing_bins` names binaries `shutil.which` should report absent. The
    default keeps every other test hermetic: without it the preflight would
    depend on `uv` actually being installed on the machine running the suite.
    """
    mod = _load("post-bash-revalidate")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    # Gate presence is checked under SHIPPED_ROOT, so that is what the fixture fills.
    monkeypatch.setattr(mod, "SHIPPED_ROOT", tmp_path)
    if gates_on_disk:
        for script, _cmd in mod.GATES:
            p = tmp_path / script
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("", encoding="utf-8")
    calls: list[list[str]] = []

    def _fake_run(cmd, *a, **k):
        """Dispatch on argv: git status returns `status`, everything else is a gate. An exception
        instance is raised rather than returned, which is how the timeout and OSError arms are
        driven.
        """
        calls.append(list(cmd))
        if cmd[:2] == ["git", "status"]:
            if isinstance(status, BaseException):
                raise status
            return status
        result = gate(cmd) if gate else _Result()
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(mod.subprocess, "run", _fake_run)
    monkeypatch.setattr(
        mod.shutil, "which", lambda name: None if name in missing_bins else f"/usr/bin/{name}"
    )
    return mod, calls


def _gate_calls(calls: list[list[str]]) -> list[list[str]]:
    """The recorded argv list with the git status call removed."""
    return [c for c in calls if c[:2] != ["git", "status"]]


def test_governed_covers_the_enforcement_surface(monkeypatch, tmp_path):
    """permissions.deny stops Edit/Write on .mise/tasks/hook/ and settings.json but
    never reaches Bash, and no PreToolUse guard matches them. Without these
    entries a `sed -i` disabling a guard ran the gates zero times."""
    governed = _load("post-bash-revalidate").GOVERNED
    assert "scripts/" in governed
    assert ".claude/settings.json" in governed


def test_revalidate_skips_a_gate_whose_binary_is_absent(monkeypatch, tmp_path, capsys):
    """The existence check covered the gate script but never the interpreter, so
    an absent `uv` raised an uncaught FileNotFoundError instead of a skip line.
    The skip then exits 1 through `report_skip`: printed at exit 0, PostToolUse
    never showed it (agent-loopholes-6ca5b557)."""
    mod, calls = _revalidate(
        monkeypatch,
        tmp_path,
        status=_Result(stdout=" M skills/nitpicker/SKILL.md\n"),
        missing_bins={"uv"},
    )
    err = _reports_skip(mod, "", monkeypatch, capsys)
    assert [c for c in _gate_calls(calls) if c[0] == "uv"] == []
    assert "uv not on PATH" in err and "mise run check" in err


def test_revalidate_records_a_timed_out_gate_as_a_failure(monkeypatch, tmp_path, capsys):
    """`uv run` resolves an environment on a cold cache; unbounded, an unreachable
    index blocked the session forever with no output. Bounded, it must surface."""
    mod, _ = _revalidate(
        monkeypatch,
        tmp_path,
        status=_Result(stdout=" M skills/nitpicker/SKILL.md\n"),
        # Fixed command string: the hook builds its message from the gate argv it
        # already holds, never from the exception, so nothing here reads .cmd.
        gate=lambda _cmd: subprocess.TimeoutExpired("test-gate", 120),
    )
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
    assert "timed out after" in capsys.readouterr().err


def test_revalidate_stops_at_the_first_hung_gate(monkeypatch, tmp_path, capsys):
    """GATE_TIMEOUT bounds each gate independently, so recording a timeout and
    continuing let six hung gates hold this PostToolUse hook for 6 *
    GATE_TIMEOUT. Whatever wedges one `uv run` wedges the rest, so one timeout
    ends the run — and the message has to say so, or a truncated run reads as a
    complete one."""
    mod, calls = _revalidate(
        monkeypatch,
        tmp_path,
        status=_Result(stdout=" M skills/nitpicker/SKILL.md\n"),
        gate=lambda _cmd: subprocess.TimeoutExpired("test-gate", 120),
    )
    assert len(mod.GATES) > 1, "a single gate cannot demonstrate the multiplication"
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
    assert len(_gate_calls(calls)) == 1, "the run continued past a hung gate"
    assert "remaining gates skipped" in capsys.readouterr().err


def test_revalidate_records_a_gate_that_cannot_run_as_a_failure(monkeypatch, tmp_path, capsys):
    """An OSError from exec (permissions, ENOEXEC) must name the gate, not raise."""
    mod, _ = _revalidate(
        monkeypatch,
        tmp_path,
        status=_Result(stdout=" M skills/nitpicker/SKILL.md\n"),
        gate=lambda cmd: OSError("exec format error"),
    )
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
    assert "could not run" in capsys.readouterr().err


def test_revalidate_reports_when_git_status_cannot_run(monkeypatch, tmp_path, capsys):
    """git absent or the status call timing out means nothing to scope against —
    neither block nor raise, but say the gates did not run."""
    mod, calls = _revalidate(
        monkeypatch, tmp_path, status=subprocess.TimeoutExpired(["git", "status"], 120)
    )
    assert "post-bash-revalidate" in _reports_skip(mod, "", monkeypatch, capsys)
    assert _gate_calls(calls) == []


# ── reliability-397b7fec: every hook subprocess call is bounded ───────────────


def _aliases(names: list[ast.alias], wanted: str) -> set[str]:
    """The local names one import statement binds `wanted` to."""
    return {a.asname or a.name for a in names if a.name == wanted}


def _subprocess_run_spellings(tree: ast.Module) -> tuple[set[str], set[str]]:
    """The names one module binds to `subprocess` and to `subprocess.run`.

    Returned as (module aliases, function aliases). Resolving the spelling is
    what stops a new call site from dodging the timeout guard below by changing
    only its import line: `import subprocess as sp` and `from subprocess import
    run` both read as a different name than the literal `subprocess.run`, and a
    matcher keyed to that literal scanned them clean while they ran unbounded.
    """
    modules: set[str] = set()
    funcs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= _aliases(node.names, "subprocess")
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            funcs |= _aliases(node.names, "run")
    return modules, funcs


def _calls_subprocess_run(node: ast.Call, modules: set[str], funcs: set[str]) -> bool:
    """Whether `node` calls subprocess.run under any spelling the module bound."""
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr == "run" and getattr(func.value, "id", "") in modules
    return isinstance(func, ast.Name) and func.id in funcs


def test_every_hook_subprocess_call_passes_a_timeout():
    """An unbounded shell-out in a hook freezes the session with no output and no
    recovery short of interrupting it. This is a source-level assertion rather
    than a behavioural one so a NEW call site cannot land unbounded."""
    unbounded = []
    for path in sorted(HOOKS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        modules, funcs = _subprocess_run_spellings(tree)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and _calls_subprocess_run(node, modules, funcs)
                and not any(k.arg == "timeout" for k in node.keywords)
            ):
                unbounded.append(f"{path.name}:{node.lineno}")
    assert unbounded == [], f"unbounded subprocess.run call sites: {unbounded}"


@pytest.mark.parametrize(
    "name,event",
    [
        ("validate-skill-hook", {"tool_input": {"file_path": "skills/x/SKILL.md"}}),
        ("check-version-sync-hook", {"tool_input": {"file_path": "package.json"}}),
        ("validate-rules-hook", {"tool_input": {"file_path": ".claude/rules/x.md"}}),
        ("validate-evals-hook", {"tool_input": {"file_path": "skills/x/evals/evals.json"}}),
    ],
)
def test_hook_reports_when_its_gate_cannot_run(name, event, monkeypatch, capsys):
    """uv absent (FileNotFoundError) or the gate hung (TimeoutExpired): the hook
    must not raise a traceback and not block the edit, and must say it skipped.

    `ran` is asserted because the report alone does not prove the arm was
    reached: a missing validator reports a skip before any shell-out too.
    """
    mod = _load(name)
    ran = []

    def _boom(*a, **k):
        """Record the call, then simulate uv absent from PATH."""
        ran.append(1)
        raise FileNotFoundError("uv")

    monkeypatch.setattr(mod.subprocess, "run", _boom)
    err = _reports_skip(mod, json.dumps(event), monkeypatch, capsys)
    assert ran, "the hook returned before shelling out — the except arm was never reached"
    assert name in err


def test_ruff_hook_reports_when_ruff_hangs(monkeypatch, tmp_path, capsys):
    """ruff-hook fires on every .py edit and shells out three times, so it is the
    likeliest place for an unbounded call to freeze a session."""
    mod = _load("ruff-hook")
    target = tmp_path / "x.py"
    target.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/ruff")

    def _hang(*a, **k):
        """Simulate ruff exceeding its timeout."""
        raise subprocess.TimeoutExpired(["ruff"], 120)

    monkeypatch.setattr(mod.subprocess, "run", _hang)
    payload = json.dumps({"tool_input": {"file_path": str(target)}})
    assert "ruff-hook" in _reports_skip(mod, payload, monkeypatch, capsys)


def test_stop_reminder_reports_when_git_cannot_run(monkeypatch, tmp_path, capsys):
    """A Stop hook that raises replaces the reminder with a traceback, and one that
    returns silently reads as "nothing pending"."""
    mod = _load("stop-reminder")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)

    def _boom(*a, **k):
        """Simulate git absent from PATH."""
        raise FileNotFoundError("git")

    monkeypatch.setattr(mod.subprocess, "run", _boom)
    assert "stop-reminder" in _reports_skip(mod, json.dumps({}), monkeypatch, capsys)


# ── agent-loopholes-338dfd70: the protected-write half of the guard ──────────


def _guard_blocks(command: str) -> bool:
    """True if deny-agents-path-hook would block this Bash command."""
    mod = _load("deny-agents-path-hook")
    return mod._references_agents(command) or mod._writes_protected(command)


@pytest.mark.parametrize(
    "command",
    [
        "sed -i 's/PROTECTED/x/' .mise/tasks/hook/deny-unsafe-git-hook.py",
        "sed --in-place s/a/b/ .mise/tasks/hook/ruff-hook.py",
        "echo '{}' > .claude/settings.json",
        "echo x >> .mise/tasks/hook/ruff-hook.py",
        "cp /tmp/evil.py .mise/tasks/hook/ruff-hook.py",
        "mv /tmp/evil.py .mise/tasks/hook/_hooklib.py",
        "rm .mise/tasks/hook/deny-unsafe-git-hook.py",
        "truncate -s 0 .claude/settings.json",
        "cd .mise/tasks/hook && sed -i s/a/b/ ruff-hook.py",
        "git checkout -- .mise/tasks/hook/ruff-hook.py",
        "git restore .claude/settings.json",
        "perl -i -pe s/a/b/ .mise/tasks/hook/stop-reminder.py",
        "tee .mise/tasks/hook/ruff-hook.py < /tmp/evil.py",
        "dd of=.mise/tasks/hook/ruff-hook.py if=/tmp/evil.py",
        "chmod 000 .mise/tasks/hook/deny-agents-path-hook.py",
        # `./` prefix is stripped before the prefix comparison.
        "rm ./.mise/tasks/hook/ruff-hook.py",
    ],
)
def test_guard_blocks_a_write_to_the_enforcement_surface(command):
    """permissions.deny covers Edit/Write on these paths but never Bash, so a
    one-liner could disable every in-session guard unobserved."""
    assert _guard_blocks(command), command


@pytest.mark.parametrize(
    "command",
    [
        # Read is NOT denied for these paths — blocking reads would contradict
        # the permission model and break ordinary work.
        "cat .mise/tasks/hook/ruff-hook.py",
        "grep -rn timeout .mise/tasks/hook/",
        "head -20 .claude/settings.json",
        "python3 -m pytest tests/test_hooks.py",
        "ruff check .mise/tasks/hook/ruff-hook.py",
        "sed -n '1,5p' .mise/tasks/hook/ruff-hook.py",
        # Mutations that land somewhere else entirely.
        "rm -rf /tmp/scratch",
        "git commit -m 'fix: something'",
        "cp README.md /tmp/README.md",
        "echo hi > /tmp/out.txt",
        "sed -i s/a/b/ README.md",
        # A `cd` to an absolute directory outside the repo: relative_to raises,
        # which must read as "not protected" rather than crashing the guard.
        "cd /tmp && rm scratch.txt",
        # `of=` with an empty tail — the split leaves nothing to resolve.
        "dd of= if=/tmp/x",
        # A glob that expands, but to nothing under a protected root.
        "rm scripts/*.py",
    ],
)
def test_guard_allows_reads_and_unrelated_writes(command):
    """Read is not denied on these paths, so blocking a read would contradict the permission model
    and break ordinary work.
    """
    assert not _guard_blocks(command), command


def test_guard_blocks_a_glob_spelled_write(tmp_path):
    """A metacharacter that obscures the literal path is expanded through the same
    machinery the agents half uses, so it resolves rather than reading literally."""
    assert _guard_blocks("rm .mise/tasks/ho*k/ruff-hook.py")


def test_guard_denial_message_names_the_surface(monkeypatch, capsys):
    """A denial that does not say what is protected, or that reading is still allowed, invites the
    same command back in a different spelling.
    """
    mod = _load("deny-agents-path-hook")
    event = {"tool_input": {"command": "sed -i s/a/b/ .mise/tasks/hook/ruff-hook.py"}}
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps(event), monkeypatch)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "enforcement surface" in err
    assert "Reading" in err


@pytest.mark.parametrize(
    "command",
    [
        "git reset --hard",
        "git reset --hard HEAD~1",
        "git reset --merge",
        "git checkout .",
        "git checkout -- .",
        "git restore .",
        "git restore :/",
        "git apply /tmp/x.patch",
        "git -C . apply /tmp/x.patch",
    ],
)
def test_guard_blocks_an_unscoped_worktree_rewrite(command):
    """These rewrite tracked files under .mise/tasks/hook/ while naming no path, so
    no operand check sees a protected token and the guard would otherwise pass
    them. `git reset --hard` is the plain case."""
    assert _guard_blocks(command), command


@pytest.mark.parametrize(
    "command",
    [
        "git reset --soft HEAD~1",
        "git reset HEAD~1",
        "git checkout -b feature/x",
        "git checkout main",
        "git restore --staged README.md",
        "git stash",
        "git clean -fd",
    ],
)
def test_guard_allows_scoped_and_recoverable_git(command):
    """Over-blocking git makes the guard something to route around. `--soft` and a
    bare reset move refs only; branch switching is ordinary work already covered
    by ask-destructive-restore-hook; clean touches untracked files only, and every
    file under .mise/tasks/hook/ is tracked; stash is recoverable by `stash pop`."""
    assert not _guard_blocks(command), command


def test_git_rewrites_worktree_ignores_a_bare_git():
    """A `git` with no subcommand names nothing to rewrite."""
    assert _load("deny-agents-path-hook")._git_rewrites_worktree(["git"]) is False


def test_guard_blocks_an_absolute_path_under_a_symlinked_checkout(monkeypatch, tmp_path):
    """An absolute token naming the REAL path under a symlinked root must still
    be protected. Comparing against an unresolved _REPO_ROOT made relative_to
    raise, which read as "not protected" — and the glob arm cannot recover it,
    because a plain absolute path carries no metacharacter."""
    real = tmp_path / "real"
    (real / ".mise" / "tasks" / "hook").mkdir(parents=True)
    target = real / ".mise" / "tasks" / "hook" / "ruff-hook.py"
    target.write_text("x = 1\n", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)

    mod = _load("deny-agents-path-hook")
    monkeypatch.setattr(mod, "_REPO_ROOT", link)

    via_link = link / ".mise" / "tasks" / "hook" / "ruff-hook.py"
    assert mod._writes_protected(f"sed -i s/a/b/ {via_link}")
    assert mod._writes_protected(f"sed -i s/a/b/ {target}"), (
        "the real underlying path bypassed the guard under a symlinked checkout"
    )


def test_guard_ignores_an_absolute_path_outside_the_repo(monkeypatch, tmp_path):
    """Resolving both sides must not start capturing paths outside the root."""
    mod = _load("deny-agents-path-hook")
    monkeypatch.setattr(mod, "_REPO_ROOT", tmp_path)
    outside = tmp_path.parent / "elsewhere" / ".mise" / "tasks" / "hook" / "x.py"
    assert not mod._writes_protected(f"sed -i s/a/b/ {outside}")


@pytest.mark.parametrize("spelling", ["./", ".//", ":/.", ".", ":/", "././"])
def test_git_guard_normalises_whole_tree_pathspecs(spelling):
    """`git add ./` stages exactly what `git add .` stages, so comparing raw
    tokens let three spellings through a check the docstring declares blocked."""
    mod = _load("deny-unsafe-git-hook")
    assert mod._norm_pathspec(spelling) in mod._ADD_ALL, spelling


def test_ruff_hook_keeps_a_completed_failure_when_a_later_call_errors(
    monkeypatch, tmp_path, capsys
):
    """A tool error must not erase a finding an earlier validator already
    produced — that silently drops an enforcement result."""
    mod = _load("ruff-hook")
    target = tmp_path / "x.py"
    target.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod.shutil, "which", lambda _name: "/usr/bin/ruff")
    calls = []

    def _run_ruff(cmd, *a, **k):
        """Fail the first ruff call, then time out."""
        calls.append(cmd)
        if len(calls) == 1:
            return _Result(returncode=2, stderr="ruff: bad configuration\n")
        raise subprocess.TimeoutExpired(["ruff"], 120)

    monkeypatch.setattr(mod.subprocess, "run", _run_ruff)
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps({"tool_input": {"file_path": str(target)}}), monkeypatch)
    assert exc.value.code == 2
    assert "bad configuration" in capsys.readouterr().err
    # Without this the test also passes when the hook stops at the first failing
    # pass — the TimeoutExpired arm this test exists for would never be reached.
    assert len(calls) == 2, "the second ruff call never ran; the timeout arm was not exercised"


def test_ruff_hook_reports_when_nothing_had_failed_yet(monkeypatch, tmp_path, capsys):
    """With no completed failure to preserve, a tool error reports the skip."""
    mod = _load("ruff-hook")
    target = tmp_path / "x.py"
    target.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod.shutil, "which", lambda _name: "/usr/bin/ruff")

    ran = []

    def _boom(*a, **k):
        """Fail before any validator completes."""
        ran.append(1)
        raise FileNotFoundError("ruff")

    monkeypatch.setattr(mod.subprocess, "run", _boom)
    payload = json.dumps({"tool_input": {"file_path": str(target)}})
    assert "ruff-hook" in _reports_skip(mod, payload, monkeypatch, capsys)
    # The report alone does not prove the arm was reached: the missing-binary arm
    # before the hook ever shells out reports a skip too.
    assert ran, "the hook returned before shelling out — the except arm was never reached"


def test_ruff_hook_reports_a_failed_fix_when_the_check_passes(monkeypatch, tmp_path, capsys):
    """`ruff check --fix` failing on its own — bad config, a syntax error — while
    the final check comes back clean. The fix pass's output is the only place
    that cause appears, so returning silently loses it entirely."""
    mod = _load("ruff-hook")
    target = tmp_path / "x.py"
    target.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod.shutil, "which", lambda _name: "/usr/bin/ruff")
    calls = []

    def _run_ruff(cmd, *a, **k):
        """Fail the --fix pass; pass the format and the final check."""
        calls.append(cmd)
        if len(calls) == 1:
            return _Result(returncode=2, stderr="ruff: bad configuration\n")
        return _Result()

    monkeypatch.setattr(mod.subprocess, "run", _run_ruff)
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps({"tool_input": {"file_path": str(target)}}), monkeypatch)
    assert exc.value.code == 2
    assert "bad configuration" in capsys.readouterr().err
    # The premise is that the passing format and check passes still ran after the
    # failing --fix. Asserting only stderr also passes if the hook bailed at call 1.
    assert len(calls) == 3, "the hook stopped at the failing --fix instead of continuing"


def test_validate_rules_hook_keeps_a_completed_failure(monkeypatch, tmp_path, capsys):
    """The rule validator runs first and the anatomy checker second. A failure
    already collected from the first has to survive an error in the second —
    the branch is reachable without this test, but nothing pinned the outcome."""
    mod = _load("validate-rules-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "validate-rules.py").write_text("", encoding="utf-8")
    anatomy = tmp_path / "skills" / "nitpicker" / "scripts"
    anatomy.mkdir(parents=True)
    (anatomy / "check-rules-anatomy.py").write_text("", encoding="utf-8")
    rule = tmp_path / ".claude" / "rules" / "x.md"
    rule.parent.mkdir(parents=True)
    rule.write_text("# R\n", encoding="utf-8")
    calls = []

    def _run_validator(cmd, *a, **k):
        """Fail the rule validator, then make the anatomy checker unrunnable."""
        calls.append(cmd)
        if len(calls) == 1:
            return _Result(returncode=1, stdout="RULE VIOLATION: hedged language\n")
        raise FileNotFoundError("python3")

    monkeypatch.setattr(mod.subprocess, "run", _run_validator)
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps({"tool_input": {"file_path": str(rule)}}), monkeypatch)
    assert exc.value.code == 2
    assert "RULE VIOLATION" in capsys.readouterr().err
    # Without this the test also passes when the hook stops at the failing rule
    # validator — the anatomy checker's FileNotFoundError arm is the point here.
    assert len(calls) == 2, "the anatomy checker never ran; its error arm was not exercised"


def test_revalidate_returns_when_not_a_git_tree(monkeypatch, tmp_path, capsys):
    """A non-zero `git status` means there is nothing to scope against — the hook
    must return, not run every gate against an unknown tree."""
    mod, calls = _revalidate(monkeypatch, tmp_path, status=_Result(returncode=128))
    mod.main()
    assert _gate_calls(calls) == []
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_revalidate_ignores_a_dirty_path_outside_the_governed_set(monkeypatch, tmp_path, capsys):
    """An ungoverned dirty path must not trigger the whole-tree gates."""
    mod, calls = _revalidate(monkeypatch, tmp_path, status=_Result(stdout=" M README.md\n"))
    mod.main()
    assert _gate_calls(calls) == []
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "porcelain",
    [
        " M skills/nitpicker/SKILL.md\n",
        " M .claude/rules/skill-style.md\n",
        "?? docs/audit/findings/tests/open/tests-abcd1234.md\n",
        " M package.json\n",
        " M pyproject.toml\n",
        " M .claude-plugin/plugin.json\n",
        " M .claude-plugin/marketplace.json\n",
        " M .release-please-manifest.json\n",
    ],
)
def test_revalidate_runs_every_gate_for_each_governed_marker(
    monkeypatch, tmp_path, capsys, porcelain
):
    """Every entry in GOVERNED must actually trigger the gates — a marker that
    stopped matching would silently stop validating that whole tree."""
    mod, calls = _revalidate(monkeypatch, tmp_path, status=_Result(stdout=porcelain))
    mod.main()  # all gates pass -> no SystemExit
    # Assert WHICH gates ran, not just how many: a count alone also passes if one
    # gate ran len(GATES) times and the rest never fired.
    ran = [" ".join(c) for c in _gate_calls(calls)]
    assert len(ran) == len(mod.GATES)
    for _script, cmd in mod.GATES:
        assert " ".join(cmd) in ran, f"gate never ran: {' '.join(cmd)}"
    assert capsys.readouterr().err == ""


def test_revalidate_asks_git_for_ignored_paths_too(monkeypatch, tmp_path):
    """The findings store supports being gitignored; plain --porcelain omits
    ignored paths, so a Bash edit there would skip the findings gates."""
    mod, calls = _revalidate(monkeypatch, tmp_path, status=_Result(stdout=""))
    mod.main()
    assert calls[0] == ["git", "status", "--porcelain", "--ignored"]


def test_revalidate_reports_a_missing_gate_script_instead_of_skipping_silently(
    monkeypatch, tmp_path, capsys
):
    """A silently skipped gate is indistinguishable from a passing one — and a
    skip printed at exit 0 is silent, since PostToolUse shows stderr only on a
    non-zero exit (agent-loopholes-6ca5b557)."""
    mod, calls = _revalidate(
        monkeypatch, tmp_path, status=_Result(stdout=" M skills/x/SKILL.md\n"), gates_on_disk=False
    )
    err = _reports_skip(mod, "", monkeypatch, capsys)
    assert _gate_calls(calls) == []
    assert "scripts/validate-skill.py not found" in err


def test_revalidate_names_a_skipped_gate_alongside_a_failing_one(monkeypatch, tmp_path, capsys):
    """When another gate fails, the block (exit 2) also names the gate that did
    not run, so the agent is not told the rest of the tree was judged."""

    def _gate(cmd):
        """Fail every gate that runs."""
        return _Result(returncode=1, stdout="GATE SAID NO")

    mod, _calls = _revalidate(
        monkeypatch,
        tmp_path,
        status=_Result(stdout=" M skills/x/SKILL.md\n"),
        gate=_gate,
        missing_bins={"python3"},
    )
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "GATE SAID NO" in err and "gate skipped, python3 not on PATH" in err


def test_revalidate_exits_2_with_the_failing_gate_output(monkeypatch, tmp_path, capsys):
    """The agent sees only stderr, so the failing gate's own output has to reach it."""

    def _gate(cmd):
        """Fail the skill validator, pass everything else."""
        if "validate-skill.py" in " ".join(cmd):
            return _Result(returncode=1, stdout="  ERROR  SKILL.md: missing frontmatter")
        return _Result()

    mod, _ = _revalidate(
        monkeypatch, tmp_path, status=_Result(stdout=" M skills/x/SKILL.md\n"), gate=_gate
    )
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
    assert "missing frontmatter" in capsys.readouterr().err


def test_revalidate_names_a_silent_failing_gate(monkeypatch, tmp_path, capsys):
    """A gate exiting non-zero with no output would otherwise block the call with
    an empty message — the fallback must name the command and the exit code."""

    def _gate(cmd):
        """Fail the version-sync gate with blank output."""
        if "check-version-sync.py" in " ".join(cmd):
            return _Result(returncode=3, stdout="   ", stderr="")
        return _Result()

    mod, _ = _revalidate(
        monkeypatch, tmp_path, status=_Result(stdout=" M package.json\n"), gate=_gate
    )
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "check-version-sync.py" in err
    assert "exit 3" in err


def test_revalidate_runs_as_a_script(monkeypatch, tmp_path, capsys):
    """The `__main__` body, proven by an outcome only main() can produce: a
    governed dirty path plus a failing gate must exit 2 with that gate's output.

    runpy re-executes the module, so the fake is installed on the shared
    `subprocess` module rather than on a module attribute.
    """
    import subprocess as _subprocess

    # _script_repo, not a bare tmp_path: repo_root() only honours $REPO_ROOT for a
    # directory that really contains .mise/tasks/hook/_hooklib.py, so a tmp dir
    # holding just the gate files is rejected and the real checkout wins.
    repo = _script_repo(tmp_path)
    for script, _cmd in _load("post-bash-revalidate").GATES:
        p = repo / script
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("", encoding="utf-8")

    def _fake_run(cmd, *a, **k):
        """Report a governed dirty path, then fail every gate."""
        if cmd[:2] == ["git", "status"]:
            return _Result(stdout=" M skills/nitpicker/SKILL.md\n")
        return _Result(returncode=1, stdout="GATE SAID NO")

    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)  # checked first; would win
    monkeypatch.setenv("REPO_ROOT", str(repo))
    monkeypatch.setattr(_subprocess, "run", _fake_run)
    # Pin the root the hook actually resolved, so this cannot silently fall back
    # to the real checkout again and pass for the wrong reason.
    assert repo == _load("post-bash-revalidate").REPO_ROOT
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "post-bash-revalidate.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "GATE SAID NO" in capsys.readouterr().err


# ── deny-unsafe-git-hook: the two git-write mandates (agent-hooks-0c0fbd4c) ────


class _Exploding:
    """A stdin stand-in whose read() raises — drives each hook's fail-closed arm.

    `load_event` catches only JSONDecodeError/EOFError, so this propagates to the
    module-level `except Exception`, which is the arm under test.
    """

    def read(self, *_a):
        """Raise while reading stdin, to drive the fail-closed arm."""
        raise RuntimeError("stdin exploded")


def _bash(command: str) -> str:
    """Wrap a shell command in a PreToolUse Bash event payload."""
    return json.dumps({"tool_input": {"command": command}})


def _assert_git_allowed(mod, command: str, monkeypatch, capsys) -> None:
    """Run the git guard on `command` and prove it judged the command and passed it.

    `_run` returning is not enough: it also returns when `main()` evaluated
    nothing at all, so an allow-test that asserted only "no SystemExit" stayed
    green through a regression that stopped the guard parsing these shapes
    (tests-4f55c390). The guard's own predicates must each answer None, and it
    must have printed nothing.
    """
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""
    assert all(mod._denial(s, a) is None for s, a in mod.git_calls(command))
    assert all(mod._global_denial(t, e) is None for e, t in mod.shell_stages_with_env(command))


PRETOOLUSE_GUARDS = [
    "deny-unsafe-git-hook",
    "guard-ctx-ok-hook",
    "ask-destructive-restore-hook",
    "deny-agents-path-hook",
    "deny-stale-mcp-write-hook",
    "deny-unguarded-cd-hook",
]


@pytest.mark.parametrize("name", PRETOOLUSE_GUARDS)
@pytest.mark.parametrize(
    "payload",
    ["", "null", "[]", "not json", '{"tool_input": {"command": "git commit --no-verify'],
    ids=["empty", "null", "list", "garbage", "truncated"],
)
def test_pretooluse_guards_fail_closed_on_an_unreadable_event(name, payload, monkeypatch, capsys):
    """A guard that cannot read the call must not allow it (errors-4a2d2f34).

    These events used to reach `load_event`, come back None, and end the guard
    with exit 0 — an allow — so a truncated `git commit --no-verify` event passed
    every guard. Each now raises into its fail-closed arm: exit 2 with a DENIED
    line, or, for the restore guard, an `ask`. Driven through `__main__` because
    that arm is the one under test.
    """
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / f"{name}.py"), run_name="__main__")
    out = capsys.readouterr()
    if name == "ask-destructive-restore-hook":
        assert exc.value.code == 0
        decision = json.loads(out.out)["hookSpecificOutput"]
        assert decision["permissionDecision"] == "ask"
        assert "failed internally" in decision["permissionDecisionReason"]
    else:
        assert exc.value.code == 2
        assert "DENIED" in out.err and "failed internally" in out.err


@pytest.mark.parametrize("payload", ["", "null", "[]", "{", "1"])
def test_load_event_strict_raises_where_load_event_returns_none(payload, monkeypatch):
    """The two loaders differ exactly on the events a guard cannot judge: the
    lenient one returns None for PostToolUse/Stop hooks, the strict one raises."""
    lib = _hooklib()
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    assert lib.load_event() is None
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    with pytest.raises(ValueError, match=r"hook event|unreadable"):
        lib.load_event_strict()
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"tool_input": {}}'))
    assert lib.load_event_strict() == {"tool_input": {}}


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("git --no-pager commit --no-verify -m x", True),  # valueless global flag
        ("git -c user.name=x commit --no-verify -m y", True),  # value-taking global opt
        ("git --git-dir .git commit --no-verify -m z", True),
        ("FOO=1 git commit --no-verify -m w", True),  # env prefix before git
        ("echo hi && git -C . commit --no-verify -m v", True),  # not the first stage
        ("git --version", False),  # flags only, no subcommand
        ("git --no-pager log --oneline", False),  # a read, but not a guarded write
        ("/usr/bin/git commit --no-verify -m p", True),  # path-qualified git
    ],
)
def test_git_guard_finds_the_subcommand_past_global_options(command, denied, monkeypatch, capsys):
    """Regression: a `(?:\\s+-\\S+)*` pattern walks past `-C dir` and never reaches
    `commit`, so `git -C . commit --no-verify` bypassed the guard entirely."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    if denied:
        with pytest.raises(SystemExit) as exc:
            _run(mod, _bash(command), monkeypatch)
        assert exc.value.code == 2
    else:
        _run(mod, _bash(command), monkeypatch)
        assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("git --no-pager log --oneline # ctx-ok", True),  # valueless global flag
        ("git -C . diff HEAD # ctx-ok", True),  # value-taking global opt
        ("git log --oneline | head -20 # ctx-ok", True),  # read in a later stage
        ("git --version # ctx-ok", False),  # flags only — bare `git`, a mutation verb
        ("git -c user.name=x commit -m y # ctx-ok", False),  # mutation past a global opt
        ("git status # ctx-ok", False),  # short fixed output, exempt by the rule
    ],
)
def test_ctx_ok_guard_classifies_git_by_subcommand(command, denied, monkeypatch, capsys):
    """`git` alone is a mutation verb, but `git log` is a read — the hatch must be
    judged on the subcommand, and on every pipeline stage, not just the first."""
    mod = _load("guard-ctx-ok-hook")
    if denied:
        with pytest.raises(SystemExit) as exc:
            _run(mod, _bash(command), monkeypatch)
        assert exc.value.code == 2
        assert "read" in capsys.readouterr().err
    else:
        _run(mod, _bash(command), monkeypatch)
        assert capsys.readouterr().err == ""


def _oserror(*_a, **_k):
    """subprocess.run stand-in raising the class the guards actually catch.

    `_never_run` raises AssertionError, which those handlers deliberately do NOT
    swallow — using it here would test the harness, not the guard.
    """
    raise OSError("git unavailable")


@pytest.mark.parametrize(
    "command",
    [
        'git commit --no-verify -m "skip the gates"',
        "git commit -n -m short",
        'git -C . commit --no-verify -m "with a global flag"',
    ],
)
def test_git_guard_denies_no_verify(command, monkeypatch, capsys):
    """--no-verify skips the pre-commit validators guarding skills/, the version
    manifests and the findings store — commit-gate-integrity.md says nothing
    enforced this."""
    mod = _load("deny-unsafe-git-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "--no-verify" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("command", "fragment"),
    [
        # Stacked short flags: `-nm` is --no-verify plus -m, and a membership
        # test against {"--no-verify", "-n"} matches neither token.
        ("git commit -nm 'stacked'", "--no-verify"),
        ("git commit -an -m x", "--no-verify"),
        # `-c` values were consumed without being inspected, so everything
        # expressed through them was invisible to the guard.
        ("git -c core.hooksPath=/dev/null commit -m x", "disables the repository's hooks"),
        ("git -c core.HOOKSPATH=/dev/null commit -m x", "disables the repository's hooks"),
        ("git --config-env=core.hooksPath=EVIL commit -m x", "disables the repository's hooks"),
        # An alias is judged by what it runs, with the call's own arguments
        # appended — `push` alone targets no branch, `push origin main` does.
        ("git -c alias.z=push z origin main", "git alias"),
        ("git -c alias.c='commit --no-verify' c -m x", "git alias"),
        ("git -c alias.s=add s -A", "git alias"),
    ],
)
def test_git_guard_denies_every_known_bypass(command, fragment, monkeypatch, capsys):
    """audit-fccf2da7: all three mandates fell to one-line rewrites.

    Each spelling here did the blocked thing in real git — `-nm` and the
    hooksPath override both committed with the pre-commit hook never running,
    and the alias forms reached the push transport and staged a whole tree. The
    guard consumed `-c` precisely in order to miss what it carried.
    """
    mod = _load("deny-unsafe-git-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert fragment in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m ordinary",
        "git commit -am ordinary",
        # `-c` here is commit's reuse-message option taking `n` as its value,
        # not a stacked `-n`. Scanning a cluster stops at a value-taking short.
        "git commit -cn -m x",
        # A cluster carrying neither `n` nor a value-taking short runs to the
        # end of the flag and on to the next argument.
        "git commit -v -m x",
        "git commit -ve -m x",
        "git push origin feature/x",
        "git add src/one.py",
        # An alias defined and never invoked changes nothing.
        "git -c alias.z=push commit -m x",
    ],
)
def test_git_guard_still_allows_legitimate_commands(command, monkeypatch, capsys):
    """Over-blocking is a real cost: a denied legitimate command stops the run."""
    _assert_git_allowed(_load("deny-unsafe-git-hook"), command, monkeypatch, capsys)


# Every bypass class the four open agent-loopholes findings named, plus the one
# that turned out to sit under all three guards. Each command here was ALLOWED
# by the guard and did the blocked thing in real git.
#
# Grouped by mechanism rather than by finding, because the mechanisms overlap:
# `echo $(env git push origin main)` is a substitution AND a wrapper, and it has
# to be blocked by whichever one the guard reaches first.
def _nested_env_s(command: str, depth: int) -> str:
    """`command` wrapped in `depth` layers of `env -S`, each layer shell-quoted.

    Built rather than written out: the sixth layer is already ~1.5 KB, and a
    literal that long hides which part is the bypass. Every layer is real —
    GNU env unwraps them all, which is what makes the depth reachable.
    """
    for _ in range(depth):
        command = "env -S " + shlex.quote(command)
    return command


# Read from the guard rather than written down, so raising the cap keeps the
# case below on the far side of it instead of quietly moving it inside.
_PAST_CAP = _load("_hooklib")._MAX_SPLIT_STRING_DEPTH + 2


_KNOWN_BYPASSES = [
    # abbreviated long option — git accepts any unambiguous prefix
    pytest.param("git commit --no-veri -m x", "skips the pre-commit", id="abbrev-veri"),
    pytest.param("git commit --no-ver -m x", "skips the pre-commit", id="abbrev-ver"),
    pytest.param("git commit --no-v -m x", "skips the pre-commit", id="abbrev-v"),
    # a wrapper before git — one word made every rule unreachable
    pytest.param("env git commit --no-verify -m x", "skips the pre-commit", id="wrap-env"),
    pytest.param("command git commit --no-verify -m x", "skips the pre-commit", id="wrap-command"),
    pytest.param("sudo git push origin main", "protected branch", id="wrap-sudo"),
    # a wrapper whose own options sit between it and git, which is why the guard
    # scans for the git token rather than stripping a fixed-length prefix
    pytest.param("nice -n 10 git push origin main", "protected branch", id="wrap-nice-value-opt"),
    pytest.param("env -u FOO git push origin main", "protected branch", id="wrap-env-opt"),
    pytest.param("timeout 30 git commit -nm x", "skips the pre-commit", id="wrap-timeout-operand"),
    pytest.param("xargs git push origin main", "protected branch", id="wrap-xargs"),
    # command substitution and subshells — the shell executes these, the guard
    # saw only the outer verb
    pytest.param("echo $(git push origin main)", "protected branch", id="subst-dollar"),
    pytest.param("echo `git push origin main`", "protected branch", id="subst-backtick"),
    pytest.param("(git push origin main)", "protected branch", id="subshell"),
    pytest.param("x=$(git commit --no-verify -m x)", "skips the pre-commit", id="subst-assigned"),
    pytest.param("echo $(env git push origin main)", "protected branch", id="subst-plus-wrapper"),
    # GIT_CONFIG_* — the environment reaches core.hooksPath as readily as `-c`
    pytest.param(
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath "
        "GIT_CONFIG_VALUE_0=/dev/null git commit -m x",
        "disables the repository's hooks",
        id="env-config-count",
    ),
    pytest.param(
        "GIT_CONFIG_GLOBAL=/tmp/evil git commit -m x",
        "disables the repository's hooks",
        id="env-config-global",
    ),
    # The count is written by the same caller as the keys, so it cannot bound
    # the scan: git reads COUNT=0 and applies nothing, but a guard that trusted
    # it would also skip a key that a later COUNT would activate.
    pytest.param(
        "GIT_CONFIG_COUNT=0 GIT_CONFIG_KEY_0=core.hooksPath "
        "GIT_CONFIG_VALUE_0=/dev/null git commit -m x",
        "disables the repository's hooks",
        id="env-config-untrusted-count",
    ),
    # a `!`-prefixed alias body is a SHELL command, so shlex.split yields `!git`
    # and the subcommand matched nothing
    pytest.param(
        "git -c 'alias.z=!git push origin main' z", "protected branch", id="alias-shell-push"
    ),
    pytest.param(
        "git -c 'alias.z=!git commit --no-verify -m x' z",
        "skips the pre-commit",
        id="alias-shell-commit",
    ),
    pytest.param(
        "git -c 'alias.z=!env git push origin main' z",
        "protected branch",
        id="alias-shell-wrapped",
    ),
    # Assignments carried BY the wrapper, not in front of it. The stage-level
    # prefix scan stops at `env`, so these landed on the inner git call with an
    # empty environment map and `_global_denial` never saw them — while the
    # identical assignments written without `env` were denied.
    pytest.param(
        "env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath "
        "GIT_CONFIG_VALUE_0=/dev/null git commit -m x",
        "disables the repository's hooks",
        id="env-wrapper-carries-git-config",
    ),
    pytest.param(
        "env -u LANG GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath "
        "GIT_CONFIG_VALUE_0=/dev/null git commit -m x",
        "disables the repository's hooks",
        id="env-wrapper-with-its-own-option",
    ),
    # `env -S` carries a whole command in one shell word. GNU env splits it at
    # execution time; until the guard split it too, the scan saw no `git` token
    # and emitted no inner stage, so every rule was unreachable behind a
    # wrapper the guard already knew about.
    pytest.param(
        'env -S "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath '
        'GIT_CONFIG_VALUE_0=/dev/null git commit -m x"',
        "disables the repository's hooks",
        id="env-split-string-spaced",
    ),
    pytest.param(
        'env -S"git commit --no-verify -m x"',
        "skips the pre-commit",
        id="env-split-string-attached",
    ),
    pytest.param(
        'env --split-string="git commit --no-verify -m x"',
        "skips the pre-commit",
        id="env-split-string-long-equals",
    ),
    pytest.param(
        'env --split-string "git push origin main"',
        "protected branch",
        id="env-split-string-long-spaced",
    ),
    # A payload `shlex` refuses still has to be judged. Dropping it would make
    # an unbalanced quote the cheapest way past the expansion that was just
    # added — whitespace splitting is coarser, and coarser only ever adds
    # candidate stages.
    pytest.param(
        "env -S 'git commit --no-verify -m x\"'",
        "skips the pre-commit",
        id="env-split-string-unparseable-payload",
    ),
    # A payload may itself be `env -S ...`. One level of expansion left the
    # inner command a single opaque token again — exactly the operand the
    # expansion was added to remove, one level down — so `_wrapper_variants`
    # matched no `git` token and every rule went unreachable behind a doubled
    # wrapper. GNU env unwraps each level at execution time.
    pytest.param(
        "env -S 'env -S \"git push origin main\"'",
        "protected branch",
        id="env-split-string-nested",
    ),
    # Past `_MAX_SPLIT_STRING_DEPTH`, where precise expansion stops. The bound
    # has to keep looking coarsely rather than hand back a still-folded token:
    # capping with the payload intact made a deep enough nest the one spelling
    # that reached git untouched, which is the hole the cap itself opened.
    pytest.param(
        _nested_env_s("git push origin main", _PAST_CAP),
        "protected branch",
        id="env-split-string-nested-past-cap",
    ),
    pytest.param(
        "env -S 'env -S \"env -S \\'git commit --no-verify -m x\\'\"'",
        "skips the pre-commit",
        id="env-split-string-nested-thrice",
    ),
    # `-c=key=value`. git's own spelling is `-c key=value`, but the guard reads
    # the attached form too, and an unexercised branch in a guard is a branch
    # nobody has checked does what it claims.
    pytest.param(
        "git -c=core.hooksPath=/dev/null commit -m x",
        "disables the repository's hooks",
        id="attached-c-equals",
    ),
    # `--config-env` names a variable, not a value. Recording the NAME meant the
    # alias body read as the literal string `ALIAS_BODY`, which matches no
    # subcommand, so the protected-branch push behind it was never judged.
    pytest.param(
        "ALIAS_BODY=push git --config-env=alias.z=ALIAS_BODY z origin main",
        "protected branch",
        id="config-env-alias-body",
    ),
    # Already denied before the resolution change — the hooksPath rule matches
    # on the KEY, so the unresolved value never mattered there. Pinned so
    # resolving `--config-env` cannot regress the one shape it already caught.
    pytest.param(
        "HP=/dev/null git --config-env=core.hooksPath=HP commit -m x",
        "disables the repository's hooks",
        id="config-env-hookspath",
    ),
]


@pytest.mark.parametrize("command,fragment", _KNOWN_BYPASSES)
def test_git_guard_denies_the_reopened_bypass_classes(command, fragment, monkeypatch, capsys):
    """The five findings that reopened after audit-fccf2da7 closed the first three.

    audit-fccf2da7 closed `-nm`, the hooksPath override and the alias form. Each
    command here then walked past the closed guard by changing how the same
    request is SPELLED — an abbreviation, a wrapper word, a `$(...)`, an
    environment variable, or a `!` in the alias body.
    """
    mod = _load("deny-unsafe-git-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert fragment in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "mise exec -- git commit --no-verify -m x",
        "mise x -- git commit -n -m x",
        "mise exec --env ci -C . -- git commit --no-verify",
        "mise exec node@20 -- git commit --no-verify",
        # mise's own global options ahead of the subcommand (final review)
        "mise -q exec -- git commit --no-verify -m x",
        "mise -C . exec -- git commit --no-verify -m x",
        "mise --cd . x -- git commit -n -m x",
        "mise -y x -- git commit --no-verify -m x",
        "mise --env ci exec -- git commit --no-verify -m x",
        # the command string `-c`/`--command` hands to a shell
        "mise exec -c 'git commit --no-verify -m x'",
        "mise exec --command 'git commit --no-verify -m x'",
        "mise exec --command='git commit --no-verify -m x'",
        'mise x -c "git commit -n -m x"',
        # no `--` and no `-c`: the command follows the tool specs directly
        "mise x git commit --no-verify -m x",
    ],
)
def test_git_guard_judges_the_command_behind_mise_exec(command, monkeypatch, capsys):
    """`mise exec … -- <cmd>` runs `<cmd>`, so the guard judges `<cmd>`.

    It allowed `mise exec -- git commit --no-verify` with exit 0 while plain
    `git commit --no-verify` was denied: one wrapper word made the hooks
    skippable, the same class `env` once opened.
    """
    mod = _load("deny-unsafe-git-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "skips the pre-commit" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command", ["mise x -- git status", "mise -q x git status", "mise run check"]
)
def test_git_guard_allows_a_harmless_mise_call(command, monkeypatch, capsys):
    """A read behind `mise x`, and a task run, pass the guard as they did."""
    _assert_git_allowed(_load("deny-unsafe-git-hook"), command, monkeypatch, capsys)


@pytest.mark.parametrize(
    "command",
    [
        # `env` alone is a read command, not a wrapper around one — stripping it
        # unconditionally would drop the stage and stop the ctx-ok guard seeing it.
        "env",
        # `git` as an operand rather than a command, behind a wrapper. The suffix
        # scan finds the token and then finds no subcommand after it.
        "sudo apt install git",
        # Quoted text is masked before splitting, so a command NAMED in a string
        # is not a command RUN.
        "echo 'git push origin main'",
        "grep -rn 'git push origin main' docs/",
        # Parens inside a quoted argument must not split the stage.
        "python3 -c 'print(2**8)'",
        # A redirection's `&` is not a stage separator and never was.
        "make check 2>&1 | tail -20",
    ],
)
def test_git_guard_does_not_overblock_the_new_shapes(command, monkeypatch, capsys):
    """The widened grammar must not start denying ordinary work.

    Over-blocking is the failure mode a broadened guard invites, and it is the
    one that gets a guard routed around rather than fixed.
    """
    _assert_git_allowed(_load("deny-unsafe-git-hook"), command, monkeypatch, capsys)


@pytest.mark.parametrize(
    "hook,command",
    [
        # The stage scan is shared, so closing it in _hooklib closes it for every
        # guard built on it — not only for the git guard the findings were filed
        # against. Each of these was ALLOWED before.
        ("deny-agents-path-hook", "echo $(sed -i s/a/b/ .mise/tasks/hook/ruff-hook.py)"),
        ("deny-agents-path-hook", "(cp /tmp/x .mise/tasks/hook/ruff-hook.py)"),
        ("deny-agents-path-hook", "echo `cp /tmp/x .claude/settings.json`"),
        ("guard-ctx-ok-hook", "echo $(cat README.md)  # ctx-ok"),
        ("guard-ctx-ok-hook", "echo `grep -r secret .`  # ctx-ok"),
    ],
)
def test_the_shared_stage_scan_closes_every_dependent_guard(hook, command, monkeypatch):
    """One mechanism, three dependents.

    The finding was filed against the git guard because that is where it was
    noticed, but `_stage_is_mutating` and `_verbs` read `tokens[0]` from the same
    function. A fix that landed only in the git guard would have left two of the
    three open, and nothing here would have said so.
    """
    mod = _load(hook)
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2


def test_shell_stages_exposes_the_environment_prefix_it_strips():
    """`shell_stages` drops the `VAR=value` prefix so the command can be found.

    It used to drop it without returning it anywhere, which is why the
    GIT_CONFIG_* route was invisible. The paired accessor is what the git guard
    reads; `shell_stages` keeps its old signature so no other caller changed.
    """
    hooklib = _load("_hooklib")
    stages = hooklib.shell_stages_with_env("FOO=1 BAR=2 git commit -m x")
    assert stages == [({"FOO": "1", "BAR": "2"}, ["git", "commit", "-m", "x"])]
    assert hooklib.shell_stages("FOO=1 git commit -m x") == [["git", "commit", "-m", "x"]]


def test_a_nested_alias_body_is_refused_rather_than_unwound_forever():
    """An alias whose body defines another alias is bounded, and bounded by DENYING.

    The `!` body goes back through the same machinery the outer command did, so a
    body that defines a further alias recurses. The cap makes that terminate.
    Terminating by allowing would turn the ceiling into the bypass: nest one level
    past it and the guard waves the command through unexamined.
    """
    mod = _load("deny-unsafe-git-hook")
    reason = mod._alias_denial("!git push origin main", [], mod._MAX_ALIAS_DEPTH)
    assert reason == mod._ALIAS_DEPTH_DENIAL
    # One below the cap still judges the body rather than refusing it wholesale.
    reason = mod._alias_denial("!git push origin main", [], mod._MAX_ALIAS_DEPTH - 1)
    assert reason is not None and "protected branch" in reason


def test_a_shell_alias_body_is_judged_on_its_global_options_too():
    """The `!` body is re-entered through `_global_denial`, not only `_denial`.

    A body can carry `-c core.hooksPath=...` exactly as the outer command can, and
    that assignment is judged before any subcommand is resolved — so the recursion
    has to run the global pass, not just the subcommand pass.
    """
    mod = _load("deny-unsafe-git-hook")
    reason = mod._alias_denial("!git -c core.hooksPath=/dev/null commit -m x", [], 0)
    assert reason is not None
    assert "disables the repository's hooks" in reason


@pytest.mark.parametrize(
    "raw",
    [
        # a `!` body that runs something harmless: both passes decline, so the
        # alias is allowed rather than blocked for being an alias
        "!git status",
        "!echo hello",
        # a plain (non-`!`) body that names a subcommand with no mandate on it
        "status",
        # no alias defined for the invoked subcommand at all
        "",
    ],
)
def test_an_alias_body_that_breaks_no_mandate_is_allowed(raw, monkeypatch):
    """Judging the body must not become blocking every alias.

    An alias is a normal thing to use. The guard exists to judge what the body
    RUNS, and a body that runs something allowed stays allowed — including the
    empty case, where the invoked subcommand simply is not an alias.
    """
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    assert mod._alias_denial(raw, [], 0) is None


def test_git_guard_ignores_a_non_git_stage(monkeypatch, capsys):
    """`_global_denial` short-circuits on anything that is not git."""
    mod = _load("deny-unsafe-git-hook")
    _assert_git_allowed(mod, "echo -c core.hooksPath=/dev/null", monkeypatch, capsys)


def test_git_guard_handles_a_bare_git_invocation(monkeypatch, capsys):
    """`git -c x.y=z` with no subcommand at all must not raise."""
    mod = _load("deny-unsafe-git-hook")
    _assert_git_allowed(mod, "git -c core.pager=less", monkeypatch, capsys)
    assert mod.git_calls("git -c core.pager=less") == []


def test_git_guard_ignores_a_valueless_c_and_a_malformed_assignment(monkeypatch, capsys):
    """`-c` without `key=value`, and a trailing `-c` with nothing after it."""
    mod = _load("deny-unsafe-git-hook")
    _assert_git_allowed(mod, "git -c notanassignment commit -m x", monkeypatch, capsys)
    _assert_git_allowed(mod, "git commit -m x -c", monkeypatch, capsys)


def test_git_guard_ignores_an_empty_alias_body(monkeypatch, capsys):
    """An alias defined to the empty string resolves to no command to judge."""
    mod = _load("deny-unsafe-git-hook")
    _assert_git_allowed(mod, "git -c alias.z= z origin main", monkeypatch, capsys)


def test_git_guard_denies_a_bypass_in_a_later_stage(monkeypatch, capsys):
    """Every stage is judged, not just the first."""
    mod = _load("deny-unsafe-git-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash("echo hi && git -c core.hooksPath=/dev/null commit -m x"), monkeypatch)
    assert exc.value.code == 2
    assert "disables the repository's hooks" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "git add -A",
        "git add --all",
        "git add .",
        "git add :/",
        "git add -A -- .",
        "git -C . add -A",  # past a value-taking global option
        "echo staged && git add --all",  # not the first stage
        "FOO=1 git add .",  # env prefix before git
    ],
)
def test_git_guard_denies_staging_the_whole_tree(command, monkeypatch, capsys):
    """`git add -A` is a recurring source of commits carrying files the change
    never touched — scratch output, local config, editor artifacts. Blocking the
    flag alone would move the hazard to `git add .`, which stages the same set
    from the repo root, so the whole stage-everything class is denied."""
    mod = _load("deny-unsafe-git-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "stages the whole tree" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "git add README.md",
        "git add tests/test_hooks.py docs/audit/findings/INDEX.md",
        "git add -u",  # tracked files only — stages no new file
        "git add -p",  # interactive, per hunk
        "git add --update docs/",
        'git commit -m "git add -A is banned"',  # the token as message content
        "grep -rn 'git add -A' docs/",  # the token as search content
    ],
)
def test_git_guard_allows_targeted_staging(command, monkeypatch, capsys):
    """The guard must not push the agent off `git add` entirely: explicit
    pathspecs and `-u` are the intended replacements, and the token appearing as
    quoted content is not an invocation."""
    mod = _load("deny-unsafe-git-hook")
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m "ordinary"',
        "git commit --amend",
        "make check",
        "grep -n 'no-verify' README.md",  # the flag as *content*, not as a flag
        "",
    ],
)
def test_git_guard_allows_ordinary_commands(command, monkeypatch, capsys):
    """The guard must not obstruct routine git use."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    _run(mod, _bash(command), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_git_guard_denies_push_to_protected_refspec(monkeypatch, capsys):
    """An explicit refspec reaches main regardless of what HEAD is."""
    mod = _load("deny-unsafe-git-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash("git push origin main"), monkeypatch)
    assert exc.value.code == 2
    assert "protected branch" in capsys.readouterr().err


def test_git_guard_allows_push_to_a_feature_refspec(monkeypatch, capsys):
    """Pushing a feature branch is the intended path and stays allowed."""
    mod = _load("deny-unsafe-git-hook")
    _run(mod, _bash("git push origin feature/x"), monkeypatch)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("command", "branch", "denied"),
    [
        ("git push origin feature/x main", "wip", True),  # protected in a LATER refspec
        ("git push origin feature:feature main:main", "wip", True),  # ...in colon form
        ("git push origin +main", "wip", True),  # force-push shorthand
        ("git push origin refs/heads/main", "wip", True),  # fully qualified
        ("git push --all origin", "wip", True),  # names no refspec, pushes every ref
        ("git push --mirror origin", "wip", True),
        ("git push origin HEAD", "main", True),  # HEAD resolves to the protected branch
        ("git push origin HEAD", "wip", False),  # ...and here it does not
        ("git push origin feature/x topic", "main", False),  # explicit refs; HEAD is moot
    ],
)
def test_git_guard_checks_every_refspec_not_just_the_first(
    command, branch, denied, monkeypatch, capsys
):
    """Regression: only `operands[1]` was checked, so `git push origin feature main`
    reached main through a refspec the guard never looked at. `--all`/`--mirror`
    name no refspec at all and were judged on HEAD, which does not bound them."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: branch)
    if denied:
        with pytest.raises(SystemExit) as exc:
            _run(mod, _bash(command), monkeypatch)
        assert exc.value.code == 2
        assert "protected branch" in capsys.readouterr().err
    else:
        _run(mod, _bash(command), monkeypatch)
        assert capsys.readouterr().err == ""


@pytest.mark.parametrize(("branch", "denied"), [("main", True), ("master", True), ("wip", False)])
def test_git_guard_judges_a_bare_push_on_head(branch, denied, monkeypatch, capsys):
    """`git push` with no refspec follows HEAD's upstream, so HEAD decides."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: branch)
    if denied:
        with pytest.raises(SystemExit) as exc:
            _run(mod, _bash("git push"), monkeypatch)
        assert exc.value.code == 2
    else:
        _run(mod, _bash("git push"), monkeypatch)
        assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "command",
    [
        "git push origin 'refs/heads/*:refs/heads/*'",  # a glob matches main
        "git push origin '+refs/heads/*:refs/heads/*'",
        "git push origin 'feature/*:ma*'",
        "git push origin :",  # the matching refspec: every branch both sides have
        "git push origin +:",
        "git push origin feature/x :",
    ],
)
def test_git_guard_denies_a_refspec_that_matches_rather_than_names(command, monkeypatch, capsys):
    """agent-loopholes-3f71784c: the refspec compare was literal, so a glob or the
    bare `:` pushed main without naming it."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "wip")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "protected branch" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "git -c remote.origin.push=HEAD:refs/heads/main push origin",
        "git -c Remote.Origin.Push=+refs/heads/*:refs/heads/* push",
        "git -c push.default=matching push origin",
        "git -c branch.wip.merge=refs/heads/main -c push.default=upstream push",
        "V=matching git --config-env=push.default=V push origin",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=push.default GIT_CONFIG_VALUE_0=matching git push",
        "git config remote.origin.push HEAD:refs/heads/main",
        "git config --add remote.origin.push refs/heads/*:refs/heads/*",
        "git config push.default matching",
        "git config set push.default matching",
        "git config --global push.default current",
        "git config branch.wip.merge refs/heads/main",
    ],
)
def test_git_guard_denies_config_that_routes_a_push(command, monkeypatch, capsys):
    """agent-loopholes-3f71784c: push targets set in config reach main from a push
    whose own text names no protected branch, in the same call through `-c` or in
    a later one through a config write."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "wip")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "push" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "git config --get push.default",
        "git config --unset remote.origin.push",
        "git push origin feature/x:feature/x",
        "git -c user.name=x push origin feature/x",
    ],
)
def test_git_guard_allows_reading_push_config_and_plain_feature_pushes(
    command, monkeypatch, capsys
):
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "wip")
    _assert_git_allowed(mod, command, monkeypatch, capsys)


def test_git_guard_denies_when_the_branch_cannot_be_resolved(monkeypatch, capsys):
    """Fail closed: an unresolvable HEAD cannot prove the push is safe."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: None)
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash("git push"), monkeypatch)
    assert exc.value.code == 2
    assert "unknown" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("git push origin feature # push to main later", False),  # `main` in a comment
        ('git commit -m "merge main into feature" # ctx-ok', False),  # ...and in a message
        ("make check 2>&1 && git push origin main", True),  # still seen past a redirect
        ("git status # look\ngit push origin main", True),  # still seen on line 2
        ("git push -qf origin main", True),  # clustered short flags
        ('git push origin "main"', True),  # quoted refspec is still a refspec
    ],
)
def test_git_guard_ignores_comments_and_quotes_without_going_blind(
    command, denied, monkeypatch, capsys
):
    """CodeRabbit on #97: `git_calls` did not strip comments, so a trailing
    `# push to main later` put `main` in the operand list and denied a feature
    push. The fix must not buy that by losing sight of a real push."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    if denied:
        with pytest.raises(SystemExit) as exc:
            _run(mod, _bash(command), monkeypatch)
        assert exc.value.code == 2
    else:
        _run(mod, _bash(command), monkeypatch)
        assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("git push \\\n  origin main", True),  # the bypass: continuation hid the refspec
        ("git push \\\n  origin \\\n  main", True),
        ("git commit \\\n  --no-verify -m x", True),
        ("git push \\\n  origin feature/x", False),  # a feature push is still fine
        ("echo a # note \\\ngit push origin main", True),  # `\` inside a comment joins nothing
    ],
)
def test_git_guard_sees_past_a_line_continuation(command, denied, monkeypatch, capsys):
    """A backslash-newline is a continuation, not a stage boundary.

    Splitting on it parsed `git push \\<newline> origin main` as ('push', ['\\\\']):
    one operand, so `_push_targets_protected` fell through to the HEAD check, saw
    a feature branch and ALLOWED a push to main. `git commit \\<newline>
    --no-verify` slipped through the same way. Both mandates this hook exists to
    enforce were bypassable by pressing enter mid-command.
    """
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    if denied:
        with pytest.raises(SystemExit) as exc:
            _run(mod, _bash(command), monkeypatch)
        assert exc.value.code == 2
    else:
        _run(mod, _bash(command), monkeypatch)
        assert capsys.readouterr().err == ""


def test_git_guard_current_branch_reads_git(monkeypatch, tmp_path):
    """HEAD decides when no refspec does, so the branch is read from git itself."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _Result(stdout="topic\n"))
    assert mod._current_branch() == "topic"


@pytest.mark.parametrize("mode", ["non-zero-exit", "raises"])
def test_git_guard_current_branch_returns_none_when_git_fails(mode, monkeypatch, tmp_path):
    """Both failure arms return None, which the caller treats as fail-closed."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    if mode == "raises":
        monkeypatch.setattr(mod.subprocess, "run", _oserror)
    else:
        monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _Result(returncode=128))
    assert mod._current_branch() is None


def test_git_guard_runs_as_a_script_and_fails_closed(monkeypatch, capsys):
    """Both the `__main__` wiring and its fail-closed exception arm."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(_bash("git commit --no-verify -m x")))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "deny-unsafe-git-hook.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "--no-verify" in capsys.readouterr().err

    monkeypatch.setattr(sys, "stdin", _Exploding())
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "deny-unsafe-git-hook.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "failed internally" in capsys.readouterr().err


# ── guard-ctx-ok-hook: validate the escape hatch (agent-hooks-d003dd20) ───────


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn TODO src/ # ctx-ok",
        "cat big.log # ctx-ok",
        "find . -name '*.py' # ctx-ok",
        "git log --oneline | head -20 # ctx-ok",  # pipeline head is the verb
        "curl https://example.com # ctx-ok",
    ],
)
def test_ctx_ok_guard_denies_the_hatch_on_read_commands(command, monkeypatch, capsys):
    """The hatch is for a state mutation; claiming it on a read is what it exists to catch."""
    mod = _load("guard-ctx-ok-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "ctx-ok" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m x # ctx-ok",  # state mutation
        "make check # ctx-ok",  # pass/fail runner
        "echo hi # ctx-ok",  # fixed output
        "rm -f stale.tmp # ctx-ok",
        "FOO=1 git push origin feature # ctx-ok",  # env prefix skipped
        "/usr/bin/git status # ctx-ok",  # path-qualified verb
        # The shipped-tool runner. use-uv-runner.md mandates plain python3
        # for skills/*/scripts/, and these store subcommands write files —
        # denying them left an agent that had edited a shipped script with
        # no sanctioned way to file a finding at all.
        "python3 skills/nitpicker/scripts/findings.py new --auditor audit x # ctx-ok",
        "python3 skills/nitpicker/scripts/findings.py resolve id --status fixed # ctx-ok",
        "python3 skills/nitpicker/scripts/findings.py index # ctx-ok",
        "grep -rn TODO src/",  # no hatch claimed — the plugin owns this
    ],
)
def test_ctx_ok_guard_allows_must_run_direct_and_unclaimed(command, monkeypatch, capsys):
    """An unmarked command belongs to the routing guard, not this one."""
    mod = _load("guard-ctx-ok-hook")
    _run(mod, _bash(command), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn '# ctx-ok' .claude/rules/",  # marker mid-command, as an argument
        "grep -rn '# ctx-ok'",  # ...and at the end, but quoted
        'rg "# ctx-ok" scripts/',
    ],
)
def test_ctx_ok_guard_ignores_the_marker_as_content(command, monkeypatch, capsys):
    """The hatch is a TRAILING comment. A command searching for the literal string
    carries the marker without claiming it — matching anywhere denied a plain grep."""
    mod = _load("guard-ctx-ok-hook")
    _run(mod, _bash(command), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m "fix: handle a|b" # ctx-ok',  # `|` inside the message
        'git commit -m "a && b" # ctx-ok',
        "git commit -m 'a; b' # ctx-ok",
        "make check 2>&1 # ctx-ok",  # the `&` of a redirection is not a separator
        "make check 1>&2 # ctx-ok",
        "git status # look\ngit commit -m x # ctx-ok",  # comment on an earlier LINE
    ],
)
def test_ctx_ok_guard_does_not_split_inside_quotes_or_redirections(command, monkeypatch, capsys):
    """CodeRabbit on #97: operator splitting ignored quoting, so a commit message
    containing `|` produced a second stage beginning `b"` and the guard denied it.

    Two more the review did not name, found by asserting against the fix: `2>&1`
    split on the `&` into a stage `1`, and comment stripping without re.MULTILINE
    left an earlier line's `#` to become a stage verb.
    """
    mod = _load("guard-ctx-ok-hook")
    _run(mod, _bash(command), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


@pytest.mark.parametrize(
    "command",
    [
        'gh pr create --base main \\\n  --title "x" \\\n  --body-file b.md # ctx-ok',
        "cd /repo \\\n  && git commit -m x # ctx-ok",
        "git push \\\n  origin feature/x # ctx-ok",
    ],
)
def test_ctx_ok_guard_allows_a_continued_command(command, monkeypatch, capsys):
    """The same continuation bug seen from the false-positive side: the second
    physical line became its own stage, so `--title` was classified as the verb
    and denied as unrecognised. It fired on a real `gh pr create` in session."""
    mod = _load("guard-ctx-ok-hook")
    _run(mod, _bash(command), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_ctx_ok_guard_fails_closed_on_an_unrecognised_verb(monkeypatch, capsys):
    """An unknown command is exactly what the hatch must not silently cover."""
    mod = _load("guard-ctx-ok-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash("frobnicate --all # ctx-ok"), monkeypatch)
    assert exc.value.code == 2
    assert "unrecognised" in capsys.readouterr().err


def test_ctx_ok_guard_fails_closed_on_a_hatch_with_no_command(monkeypatch, capsys):
    """A bare hatch, and an assignment-only line, resolve to no verb at all —
    reported as empty rather than misdescribed as an unrecognised command."""
    mod = _load("guard-ctx-ok-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash("# ctx-ok"), monkeypatch)
    assert exc.value.code == 2
    assert "empty command" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "cd /repo && git push origin feature # ctx-ok",
        "cd scripts && chmod +x a.py # ctx-ok",
        "pushd /repo && git commit -m x && popd # ctx-ok",
        "export GIT_AUTHOR_NAME=x # ctx-ok",
        "source .venv/bin/activate && pip install -e . # ctx-ok",
    ],
)
def test_ctx_ok_guard_allows_navigation_and_shell_state(command, monkeypatch, capsys):
    """Regression: `cd` was not in the allowlist, so the fail-closed arm denied
    `cd /repo && git push ...` as an unrecognised command. It fired on a real
    push during this session — the second allowlist hole to do so, after the
    `VAR=value` prefix above.

    Classification is per stage, so a `cd` prefix is judged on its own merits and
    a missing entry rejects the whole command however ordinary the rest of it is.
    """
    mod = _load("guard-ctx-ok-hook")
    _run(mod, _bash(command), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_ctx_ok_guard_allows_an_assignment_prefixed_mutation(monkeypatch, capsys):
    """Regression: the first version read only the first pipeline stage, so a
    leading `VAR=value` yielded no verb and the hook denied an ordinary `cp`.
    It fired on a real command during this session."""
    mod = _load("guard-ctx-ok-hook")
    _run(
        mod, _bash("S=/tmp/x && cp $S/a.py scripts/ && chmod +x scripts/a.py # ctx-ok"), monkeypatch
    )
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_ctx_ok_guard_ignores_an_empty_command(monkeypatch, capsys):
    """An empty command claims nothing."""
    mod = _load("guard-ctx-ok-hook")
    _run(mod, _bash(""), monkeypatch)
    assert capsys.readouterr().err == ""


def test_ctx_ok_guard_runs_as_a_script_and_fails_closed(monkeypatch, capsys):
    """The __main__ path must deny too — a guard that exits 0 on error enforces nothing."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(_bash("grep -rn TODO src/ # ctx-ok")))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "guard-ctx-ok-hook.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "ctx-ok" in capsys.readouterr().err

    monkeypatch.setattr(sys, "stdin", _Exploding())
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "guard-ctx-ok-hook.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "failed internally" in capsys.readouterr().err


# ── ask-destructive-restore-hook: confirm before discard (agent-hooks-855cb93b) ─


def _restore_mod(monkeypatch, tmp_path, dirty: list[str]):
    """Load the restore guard with git status faked to `dirty`."""
    mod = _load("ask-destructive-restore-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    # `git status --porcelain -z`: NUL-terminated records, no quoting.
    porcelain = "".join(f" M {p}\0" for p in dirty)
    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _Result(stdout=porcelain))
    return mod


def _ask_payload(capsys) -> dict:
    """The structured permission decision the hook wrote to stdout."""
    return json.loads(capsys.readouterr().out)["hookSpecificOutput"]


@pytest.mark.parametrize(
    "command",
    ["git checkout -- README.md", "git restore README.md", "git checkout -- .", "git restore ."],
)
def test_restore_guard_asks_when_the_target_is_dirty(command, monkeypatch, tmp_path, capsys):
    """Uncommitted content at the target exists nowhere else — no reflog, no stash."""
    mod = _restore_mod(monkeypatch, tmp_path, ["README.md"])
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 0  # `ask` is a decision, not a block
    out = _ask_payload(capsys)
    assert out["permissionDecision"] == "ask"
    assert out["hookEventName"] == "PreToolUse"
    assert "UNCOMMITTED" in out["permissionDecisionReason"]
    assert "README.md" in out["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        "git restore --pathspec-from-file=/tmp/list",
        "git restore --pathspec-from-file /tmp/list",
        "git ls-files -m | git restore --pathspec-from-file=-",
        "git restore --staged --worktree --pathspec-from-file=list --pathspec-file-nul",
        "git restore --pathspec-fr=/tmp/list",  # git accepts a unique abbreviation
        "git checkout --pathspec-from-file=/tmp/list",
        "git checkout --pathspec-from-file /tmp/list",
        "git checkout HEAD --pathspec-from-file=/tmp/list",
        "git checkout --pathspec-from-file=/tmp/list --",
    ],
)
def test_restore_guard_asks_when_pathspecs_come_from_a_file(command, monkeypatch, tmp_path, capsys):
    """agent-loopholes-a79daccb: the pathspecs are in a file the guard never reads,
    so no operand matched a dirty entry and the discard ran without the prompt.
    Any such restore covers every dirty path."""
    mod = _restore_mod(monkeypatch, tmp_path, ["README.md"])
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 0
    out = _ask_payload(capsys)
    assert out["permissionDecision"] == "ask"
    assert "README.md" in out["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        "git checkout -b feature",  # branch creation, not a restore
        "git checkout feature",  # branch switch, not a restore
        "git status",
        "git log --oneline",
        "",
    ],
)
def test_restore_guard_ignores_non_restore_commands(command, monkeypatch, tmp_path, capsys):
    """Only the discarding forms are the guard's business."""
    mod = _restore_mod(monkeypatch, tmp_path, ["README.md"])
    _run(mod, _bash(command), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_restore_guard_silent_when_the_target_is_clean(monkeypatch, tmp_path, capsys):
    """A clean target means an ordinary revert; interrupting it would train the prompt to be
    ignored.
    """
    mod = _restore_mod(monkeypatch, tmp_path, [])
    _run(mod, _bash("git checkout -- README.md"), monkeypatch)
    assert capsys.readouterr().out == ""


def test_restore_guard_ignores_untracked_files(monkeypatch, tmp_path, capsys):
    """An untracked file is not destroyed by a restore, so it must not prompt."""
    mod = _load("ask-destructive-restore-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _Result(stdout="?? scratch.txt\0"))
    _run(mod, _bash("git checkout -- ."), monkeypatch)
    assert capsys.readouterr().out == ""


def test_restore_guard_truncates_a_long_dirty_list(monkeypatch, tmp_path, capsys):
    """A prompt has to stay readable to be read at all."""
    mod = _restore_mod(monkeypatch, tmp_path, [f"f{i}.py" for i in range(9)])
    with pytest.raises(SystemExit):
        _run(mod, _bash("git checkout -- ."), monkeypatch)
    assert "(+4 more)" in _ask_payload(capsys)["permissionDecisionReason"]


@pytest.mark.parametrize("mode", ["non-zero-exit", "raises"])
def test_restore_guard_asks_when_git_status_cannot_prove_clean(mode, monkeypatch, tmp_path, capsys):
    """Cannot prove clean => treat as dirty. The alternative is discarding work
    because a subprocess failed."""
    mod = _load("ask-destructive-restore-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    if mode == "raises":
        monkeypatch.setattr(mod.subprocess, "run", _oserror)
    else:
        monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _Result(returncode=128))
    with pytest.raises(SystemExit):
        _run(mod, _bash("git checkout -- README.md"), monkeypatch)
    assert _ask_payload(capsys)["permissionDecision"] == "ask"


def test_restore_guard_drops_flags_from_the_target_list(monkeypatch, tmp_path):
    """Flags are not paths; treating them as targets would report nonsense."""
    mod = _load("ask-destructive-restore-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    assert mod._targets("git restore --staged --worktree src/a.py src/b.py") == [
        "src/a.py",
        "src/b.py",
    ]
    assert mod._targets("git checkout -- . && echo done") == ["."]


@pytest.mark.parametrize(
    "command",
    [
        "git -C . checkout -- README.md",  # the value-taking global opt that slipped past
        "git -c core.pager=cat restore README.md",
        "git --work-tree . checkout -- README.md",
        "git --namespace ns restore README.md",
        # Detected by the old regex too, but only by accident: `\\bgit\\b` matched the
        # `git` inside `.git`, at offset 15. Kept as a spelling that must work, not
        # as evidence the fix works — the params above carry that.
        "git --git-dir .git checkout -- README.md",
        "FOO=1 git checkout -- README.md",
        "echo hi && git restore README.md",  # not the first stage
        "/usr/bin/git checkout -- README.md",  # path-qualified git
    ],
)
def test_restore_guard_finds_the_verb_past_global_options(command, monkeypatch, tmp_path, capsys):
    """Regression: `\\bgit\\b(?:\\s+-\\S+)*` cannot step over `-C .` — the `.` is not
    `-\\S+`, so the loop stops and the alternation never reaches `checkout`. The
    guard missed exactly the spellings its sibling guards already tokenise for."""
    mod = _restore_mod(monkeypatch, tmp_path, ["README.md"])
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 0
    assert _ask_payload(capsys)["permissionDecision"] == "ask"


def test_restore_guard_stays_silent_when_only_another_file_is_dirty(monkeypatch, tmp_path, capsys):
    """Pathspec filtering moved out of git's argv and into the hook, so this is the
    case that proves the hook's own matching narrows to the target."""
    mod = _restore_mod(monkeypatch, tmp_path, ["src/other.py"])
    _run(mod, _bash("git checkout -- README.md"), monkeypatch)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("target", ["src", "src/", "./src"])
def test_restore_guard_matches_files_under_a_directory_target(
    target, monkeypatch, tmp_path, capsys
):
    """A directory target discards every dirty file beneath it, not just an exact match."""
    mod = _restore_mod(monkeypatch, tmp_path, ["src/a.py"])
    with pytest.raises(SystemExit):
        _run(mod, _bash(f"git checkout -- {target}"), monkeypatch)
    assert "src/a.py" in _ask_payload(capsys)["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        "cd src && git checkout -- a.py",
        "cd src; git restore a.py",
        "pushd src && git checkout -- a.py && popd",
    ],
)
def test_restore_guard_asks_when_a_stage_changes_directory(command, monkeypatch, tmp_path, capsys):
    """CodeRabbit on #97: targets are shell-relative, `git status` entries are
    repo-relative. `cd src && git checkout -- a.py` compared `a.py` against
    `src/a.py`, matched nothing, and the guard stayed SILENT while the restore
    discarded the file — fail-open in a guard whose only job is to speak up.

    Path matching cannot be trusted once the shell moves, so the filter is
    skipped rather than trusted.
    """
    mod = _restore_mod(monkeypatch, tmp_path, ["src/a.py"])
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 0
    assert "src/a.py" in _ask_payload(capsys)["permissionDecisionReason"]


def test_restore_guard_reads_renamed_and_quoted_paths(monkeypatch, tmp_path, capsys):
    """`--porcelain` quotes odd paths and renders a rename as `old -> new`, both of
    which the `line[3:]` slice turned into a path matching nothing. `-z` emits
    NUL-terminated records with no quoting, the rename source as its own record."""
    mod = _load("ask-destructive-restore-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    # R record: new path in the record, old path follows and must not be read as one.
    stdout = "R  src/new name.py\0src/old.py\0 M src/tab\there.py\0"
    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _Result(stdout=stdout))
    assert mod._tracked_dirty() == ["src/new name.py", "src/tab\there.py"]

    with pytest.raises(SystemExit):
        _run(mod, _bash("git checkout -- src"), monkeypatch)
    assert "src/new name.py" in _ask_payload(capsys)["permissionDecisionReason"]


def test_restore_guard_resolves_absolute_targets_against_the_repo(monkeypatch, tmp_path):
    """An absolute target is repo-relative before comparison; one outside the repo
    can never match a `git status` entry."""
    mod = _load("ask-destructive-restore-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    assert mod._covers(str(tmp_path / "src"), "src/a.py")
    assert not mod._covers("/etc/passwd", "src/a.py")


def test_restore_guard_runs_as_a_script_and_fails_closed(monkeypatch, capsys, tmp_path):
    """The __main__ path must ask rather than allow when it cannot judge."""
    import subprocess as _subprocess

    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.setenv("REPO_ROOT", str(_script_repo(tmp_path)))
    monkeypatch.setattr(_subprocess, "run", lambda *_a, **_k: _Result(stdout=" M tracked.py\0"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(_bash("git checkout -- tracked.py")))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "ask-destructive-restore-hook.py"), run_name="__main__")
    assert exc.value.code == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "ask"

    monkeypatch.setattr(sys, "stdin", _Exploding())
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "ask-destructive-restore-hook.py"), run_name="__main__")
    assert exc.value.code == 0
    payload = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert payload["permissionDecision"] == "ask"
    assert "failed internally" in payload["permissionDecisionReason"]


# ── validate-evals-hook: scoping and the two subprocess outcomes ──────────────


def _evals_hook_repo(tmp_path: Path) -> Path:
    """A REPO_ROOT holding the validator, so main() reaches its subprocess call."""
    (tmp_path / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "scripts" / "validate-evals.py").write_text("", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    ("rel", "why"),
    [
        ("skills/foo/evals/evals.json", "the shape the hook owns"),
        ("skills/foo/evals/trigger-queries.json", "the other eval file"),
    ],
)
def test_is_eval_file_accepts_an_eval_set(rel, why, tmp_path):
    mod = _load("validate-evals-hook")
    assert mod.is_eval_file(tmp_path / rel, tmp_path), why


@pytest.mark.parametrize(
    ("rel", "why"),
    [
        ("skills/foo/evals/notes.md", "not .json"),
        ("skills/foo/SKILL.md", "not under evals/"),
        ("skills/foo/commands/audit.json", "parent is not evals/"),
        ("skills/foo/evals/files/fixture.json", "an eval input, one level too deep"),
        ("docs/audit/findings/a.json", "outside skills/"),
    ],
)
def test_is_eval_file_rejects_everything_else(rel, why, tmp_path):
    """Scoping is the whole guard: a false positive hands the validator a file it
    has no opinion on, and reports its complaint as an eval-set defect."""
    mod = _load("validate-evals-hook")
    assert not mod.is_eval_file(tmp_path / rel, tmp_path), why


def test_validate_evals_hook_surfaces_validator_failure(monkeypatch, tmp_path, capsys):
    """Exit 2 + stderr is the only channel a PostToolUse hook has back to the agent."""
    mod = _load("validate-evals-hook")
    repo = _evals_hook_repo(tmp_path)
    monkeypatch.setattr(mod, "REPO_ROOT", repo)
    monkeypatch.setattr(
        mod.subprocess, "run", lambda *_a, **_k: _Result(returncode=1, stdout="EVAL SET BROKEN")
    )
    target = repo / "skills" / "foo" / "evals" / "evals.json"
    payload = {"tool_input": {"file_path": str(target)}}
    with pytest.raises(SystemExit) as exc:
        _run(mod, json.dumps(payload), monkeypatch)
    assert exc.value.code == 2
    assert "EVAL SET BROKEN" in capsys.readouterr().err


def test_validate_evals_hook_silent_when_the_validator_passes(monkeypatch, tmp_path, capsys):
    """A clean eval set produces no output — the hook must not narrate success."""
    mod = _load("validate-evals-hook")
    repo = _evals_hook_repo(tmp_path)
    monkeypatch.setattr(mod, "REPO_ROOT", repo)
    monkeypatch.setattr(mod.subprocess, "run", lambda *_a, **_k: _Result(returncode=0, stdout="OK"))
    target = repo / "skills" / "foo" / "evals" / "evals.json"
    _run(mod, json.dumps({"tool_input": {"file_path": str(target)}}), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_validate_evals_hook_passes_the_skill_dir_not_the_json(monkeypatch, tmp_path):
    """validate-evals.py takes a skill directory. Handing it the JSON file would
    find no evals/ under it and — since the fail-open fix — exit 1 on a clean set,
    so the hook would report every passing eval file as broken."""
    mod = _load("validate-evals-hook")
    repo = _evals_hook_repo(tmp_path)
    monkeypatch.setattr(mod, "REPO_ROOT", repo)
    seen = []

    def _capture(argv, *_a, **_k):
        """Record the argv the hook builds, then report success."""
        seen.append(argv)
        return _Result(returncode=0, stdout="")

    monkeypatch.setattr(mod.subprocess, "run", _capture)
    target = repo / "skills" / "foo" / "evals" / "evals.json"
    _run(mod, json.dumps({"tool_input": {"file_path": str(target)}}), monkeypatch)
    assert seen, "the hook never shelled out"
    assert seen[0][-1] == str(repo / "skills" / "foo")


# ── agent-loopholes-0c18e6b9: the tokenizer judges the command bash runs ─────


@pytest.mark.parametrize(
    ("hook", "command"),
    [
        ("deny-unsafe-git-hook", "git commit -m issue#12 --no-verify"),
        ("deny-unsafe-git-hook", "git commit -m wip \\-\\-no-verify"),
        ("deny-unsafe-git-hook", "git commit -m wip $'--no-verify'"),
        ("deny-unsafe-git-hook", "git commit -m wip $'\\x2d\\055no-verify'"),
        ("deny-unsafe-git-hook", "git push origin feat#1 main"),
        ("deny-agents-path-hook", "sed -i s/a/b/ x#y .mise/tasks/hook/ruff-hook.py"),
        ("guard-ctx-ok-hook", "echo a#b; cat secret.txt # ctx-ok"),
    ],
)
def test_a_mid_word_hash_or_an_escape_does_not_hide_the_command(hook, command, monkeypatch, capsys):
    """Each probe exited 0 before the fix: bash starts a comment only at the start
    of a word and removes escapes and `$'...'` quoting, while the tokenizer cut at
    every `#` and kept the escapes, so the guard judged a command bash never runs."""
    mod = _load(hook)
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m 'fix #12'",
        "git commit -m wip # --no-verify was considered and rejected",
        "git commit -m wip\n# git push origin main",
        "git push origin feat#1",
        'git commit -m "say \\"no\\""',
    ],
)
def test_a_real_comment_still_hides_nothing_it_should_not(command, monkeypatch, capsys):
    """Controls: a word-initial `#` is still a comment and quoted text is still
    content, so ordinary commits and a feature push stay allowed."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature")
    _assert_git_allowed(mod, command, monkeypatch, capsys)


def test_shell_stages_decodes_what_bash_decodes():
    """Pins the decoding itself: escapes outside quotes, the double-quote escape
    set, single quotes as literal, and every `$'...'` escape family."""
    stages = _hooklib().shell_stages(
        'x a#b \\-n "q\\"\\z" \'l\\t\' $\'\\x41\\101\\u0041\\t\\q\' $"d"'
    )
    assert stages == [["x", "a#b", "-n", 'q"\\z', "l\\t", "AAA\tq", "d"]]


# ── agent-loopholes-77938d26: a wrapper word no longer hides a write ─────────


@pytest.mark.parametrize(
    "command",
    [
        "env rm -f .mise/tasks/hook/ruff-hook.py",
        "nice cp /tmp/x .mise/tasks/hook/ruff-hook.py",
        "command rm .claude/settings.json",
        "nice -n 10 sed -i s/a/b/ .mise/tasks/hook/ruff-hook.py",
        "timeout 5 truncate -s 0 .claude/settings.json",
        "sudo -u root rm .mise/tasks/hook/_hooklib.py",
        "env FOO=1 nice rm .mise/tasks/hook/_hooklib.py",
    ],
)
def test_guard_blocks_a_write_behind_a_wrapper(command):
    """Each exited 0 before the fix: `_stage_is_mutating` read only `tokens[0]`,
    and the wrapper unwrapping emitted a variant only where `git` followed."""
    assert _guard_blocks(command)


@pytest.mark.parametrize(
    "command",
    ["env rm -f /tmp/x", "nice cat .mise/tasks/hook/ruff-hook.py", "timeout 5 make test"],
)
def test_guard_allows_wrapped_reads_and_unrelated_writes(command):
    """Controls: unwrapping the wrapper must not turn a read into a write."""
    assert not _guard_blocks(command)


# ── agent-loopholes-41c1b2f3: the guards judge context-mode shell calls too ──


def _ctx(tool: str = "ctx_execute", **tool_input) -> str:
    """Wrap `tool_input` in a PreToolUse event for a context-mode tool."""
    name = f"mcp__plugin_context-mode_context-mode__{tool}"
    return json.dumps({"tool_name": name, "tool_input": tool_input})


_BATCH = [
    {"label": "a", "command": "git status"},
    {"label": "b", "command": "git push origin main"},
]


@pytest.mark.parametrize(
    ("hook", "payload"),
    [
        ("deny-unsafe-git-hook", _ctx(language="shell", code="git commit --no-verify -m x")),
        ("deny-unsafe-git-hook", _ctx("ctx_batch_execute", commands=_BATCH, queries=["x"])),
        ("deny-agents-path-hook", _ctx(language="shell", code="rm .mise/tasks/hook/ruff-hook.py")),
        (
            "deny-agents-path-hook",
            _ctx(
                "ctx_execute_file", path="README.md", language="shell", code="cat .claude/agents/x"
            ),
        ),
        (
            "deny-agents-path-hook",
            _ctx(language="shell", code="sed -i s/a/b/ ruff-hook.py", cwd=".mise/tasks/hook"),
        ),
        ("deny-agents-path-hook", _ctx(language="python", code="open('.claude/agents/x.md')")),
        (
            "deny-agents-path-hook",
            _ctx(language="python", code="open('.mise/tasks/hook/ruff-hook.py', 'w')"),
        ),
        (
            "deny-unsafe-git-hook",
            _ctx(language="python", code="subprocess.run(['git', 'commit', '--no-verify'])"),
        ),
    ],
)
def test_shell_guards_judge_context_mode_calls(hook, payload, monkeypatch, capsys):
    """Each exited 0 before the fix: the guards read `tool_input.command` only,
    and a context-mode call carries its shell text in `code` or `commands`.
    Code in another language cannot be tokenized as shell, so naming a protected
    path or a git write in it is refused outright."""
    mod = _load(hook)
    with pytest.raises(SystemExit) as exc:
        _run(mod, payload, monkeypatch)
    assert exc.value.code == 2
    assert "DENIED" in capsys.readouterr().err


def test_restore_guard_judges_a_context_mode_call(monkeypatch, tmp_path, capsys):
    """The restore guard asks on a context-mode restore exactly as on a Bash one."""
    mod = _restore_mod(monkeypatch, tmp_path, ["README.md"])
    with pytest.raises(SystemExit):
        _run(mod, _ctx(language="shell", code="git restore README.md"), monkeypatch)
    assert _ask_payload(capsys)["permissionDecision"] == "ask"


@pytest.mark.parametrize(
    ("hook", "payload"),
    [
        ("deny-unsafe-git-hook", _ctx(language="shell", code="git status && git log -1")),
        ("deny-unsafe-git-hook", _ctx(language="python", code="subprocess.run(['git', 'log'])")),
        ("deny-agents-path-hook", _ctx(language="python", code="print(open('README.md').read())")),
        ("deny-agents-path-hook", _ctx(language="shell", code="cat .mise/tasks/hook/ruff-hook.py")),
        ("deny-agents-path-hook", _ctx("ctx_batch_execute", commands="not a list")),
        ("deny-agents-path-hook", json.dumps({"tool_input": "not an object"})),
    ],
)
def test_shell_guards_allow_ordinary_context_mode_calls(hook, payload, monkeypatch, capsys):
    """Controls: reads, harmless git and malformed input stay allowed."""
    mod = _load(hook)
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature", raising=False)
    _run(mod, payload, monkeypatch)
    assert capsys.readouterr().err == ""


# ── agent-loopholes-02f83e02: the agents/protected-write guard fails closed ──


def _symlink_loop(tmp_path: Path, monkeypatch) -> Path:
    """A two-link symlink loop whose `resolve()` raises as it does on 3.11/3.12.

    Python 3.13+ resolves a loop without raising, so the raise is installed
    explicitly: the hook declares `requires-python >= 3.11`, and on those
    interpreters the probe made it exit 1.
    """
    loop = tmp_path / "loop"
    loop.mkdir()
    (loop / "a").symlink_to(loop / "b")
    (loop / "b").symlink_to(loop / "a")
    real_resolve = Path.resolve

    def _resolve(self, *a, **k):
        """Raise the 3.11/3.12 loop error for the two loop entries only."""
        if self.parent == loop:
            raise RuntimeError(f"Symlink loop from {self!r}")
        return real_resolve(self, *a, **k)

    monkeypatch.setattr(Path, "resolve", _resolve)
    return loop


def test_deny_agents_treats_an_unresolvable_glob_hit_as_a_match(monkeypatch, tmp_path, capsys):
    """The probe exited 1 before the fix, and Claude Code lets a call through on
    any exit but 2: `ln` is unguarded, so a loop plus a glob disabled both halves."""
    loop = _symlink_loop(tmp_path, monkeypatch)
    command = f"cd {loop} && ls * ; sed -i s/a/b/ .mise/tasks/hook/_hooklib.py"
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-agents-path-hook"), _bash(command), monkeypatch)
    assert exc.value.code == 2


def test_protected_path_treats_an_unresolvable_path_as_protected(monkeypatch, tmp_path):
    """The write half resolves paths too; an error there must not read as outside."""
    loop = _symlink_loop(tmp_path, monkeypatch)
    assert _load("deny-agents-path-hook")._protected_path(loop / "a")


def test_deny_agents_allows_a_glob_over_an_ordinary_directory(monkeypatch, tmp_path, capsys):
    """Control: resolving glob hits normally still allows an unrelated listing."""
    (tmp_path / "plain.txt").write_text("x", encoding="utf-8")
    _run(_load("deny-agents-path-hook"), _bash(f"cd {tmp_path} && ls *"), monkeypatch)
    assert capsys.readouterr().err == ""


def test_deny_agents_runs_as_a_script_and_fails_closed(monkeypatch, capsys):
    """An internal error must deny: exit 1 is non-blocking, so it allowed the call."""
    monkeypatch.setattr(sys, "stdin", _Exploding())
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "deny-agents-path-hook.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "failed internally" in capsys.readouterr().err


# ── agent-hooks-8c634b79: a spelled-out count in prose gets flagged on write ──


def _count_hook(monkeypatch, tmp_path, rel: str, on_disk: str, **tool_input):
    """Load the count-in-prose hook against a tmp repo holding `rel`, plus its event."""
    mod = _load("count-in-prose-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(on_disk, encoding="utf-8")
    return mod, json.dumps({"tool_input": {"file_path": str(target), **tool_input}})


_PY_WITH_COUNT = '"""Module.\n\nThe five Write|Edit validators never see a Bash edit.\n"""\n'


@pytest.mark.parametrize(
    ("rel", "on_disk", "tool_input", "flagged"),
    [
        (
            ".mise/tasks/hook/x.md",
            "",
            {"new_string": "The five Write|Edit validators run."},
            "five",
        ),
        ("CLAUDE.md", "", {"content": "All thirteen read tools carry the hint."}, "thirteen"),
        ("README.md", "", {"new_string": "It ships 30+ commands today."}, "30+ commands"),
        ("docs/a.md", "", {"edits": [{"new_string": "Six gates run in CI."}]}, "Six gates"),
        ("docs/b.md", "We keep eight manifests in sync.\n", {}, "eight manifests"),
        ("scripts/x.py", _PY_WITH_COUNT, {"new_string": _PY_WITH_COUNT}, "five Write|Edit"),
    ],
)
def test_count_in_prose_hook_flags_a_spelled_out_count(
    rel, on_disk, tool_input, flagged, monkeypatch, tmp_path, capsys
):
    """Stale counts were a recurring defect class with no gate: each shape above
    is one the resolved ledger records drifting. Exit 2 is how a PostToolUse hook
    reaches the agent; the write itself has already happened."""
    mod, payload = _count_hook(monkeypatch, tmp_path, rel, on_disk, **tool_input)
    with pytest.raises(SystemExit) as exc:
        _run(mod, payload, monkeypatch)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert flagged in err
    assert "counts-in-prose.md" in err


@pytest.mark.parametrize(
    ("rel", "on_disk", "tool_input"),
    [
        ("docs/a.md", "", {"new_string": "One file per open finding."}),
        ("docs/a.md", "", {"new_string": "Every read tool carries the hint."}),
        ("scripts/x.py", "# five tools\nx = 1\n", {"new_string": "# five tools"}),
        ("scripts/x.py", "def (:\n", {"new_string": "five tools"}),
        ("docs/audit/findings/a/open/a-1.md", "", {"new_string": "Five hooks drifted."}),
        ("notes.txt", "", {"new_string": "Five hooks drifted."}),
    ],
)
def test_count_in_prose_hook_stays_quiet_where_no_count_drifts(
    rel, on_disk, tool_input, monkeypatch, tmp_path, capsys
):
    """Controls: a structural `one`, a named set, a code comment, unparseable
    Python (ruff-hook reports that), the findings store quoting a finding, and a
    file type the rule does not govern."""
    mod, payload = _count_hook(monkeypatch, tmp_path, rel, on_disk, **tool_input)
    _run(mod, payload, monkeypatch)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("payload", ["", "null", '{"tool_input": {}}'])
def test_count_in_prose_hook_ignores_an_event_without_a_path(payload, monkeypatch, capsys):
    """No path means nothing to judge."""
    _run(_load("count-in-prose-hook"), payload, monkeypatch)
    assert capsys.readouterr().err == ""


def test_count_in_prose_hook_ignores_a_path_outside_the_repo(monkeypatch, tmp_path, capsys):
    """Containment: a file outside the repo is not this repo's prose."""
    mod = _load("count-in-prose-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path / "repo")
    outside = tmp_path / "elsewhere.md"
    outside.write_text("Five hooks.\n", encoding="utf-8")
    _run(mod, json.dumps({"tool_input": {"file_path": str(outside)}}), monkeypatch)
    assert capsys.readouterr().err == ""


def test_count_in_prose_hook_runs_as_a_script(monkeypatch, tmp_path, capsys):
    """The `__main__` wiring, proven by an outcome only main() produces."""
    repo = _script_repo(tmp_path)
    (repo / "docs").mkdir()
    (repo / "docs" / "x.md").write_text("Seven validators run.\n", encoding="utf-8")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.setenv("REPO_ROOT", str(repo))
    event = {"tool_input": {"file_path": "docs/x.md"}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "count-in-prose-hook.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "Seven validators" in capsys.readouterr().err


# ── agent-loopholes-bbe241dd / -8c3cdf74: two more files on the owner-only surface


@pytest.mark.parametrize(
    "command",
    [
        "echo {} > .claude/settings.local.json",
        "sed -i s/a/b/ .claude/settings.local.json",
        "echo 9.9.9 > .claude/skills/graphify/.graphify_version",
        "rm .claude/skills/graphify/.graphify_version",
    ],
)
def test_guard_blocks_a_write_to_local_settings_and_the_graphify_pin(command):
    """Each exited 0 before the fix. settings.local.json can set `disableAllHooks`;
    the pin decides which graphify binary the guards trust."""
    assert _guard_blocks(command)


@pytest.mark.parametrize(
    "command",
    ["cat .claude/settings.local.json", "cat .claude/skills/graphify/.graphify_version"],
)
def test_guard_allows_reading_local_settings_and_the_graphify_pin(command):
    """Controls: only a write is refused, as for the rest of the surface."""
    assert not _guard_blocks(command)


def test_governed_covers_local_settings():
    """A Bash edit to settings.local.json re-runs the gates like one to settings.json."""
    assert ".claude/settings.local.json" in _load("post-bash-revalidate").GOVERNED


# ── agent-loopholes-c7170a25: an isolation worktree is not the agents tree ───


@pytest.mark.parametrize(
    "command",
    [
        "git -C .claude/worktrees/agent-a79572a0c34809bc4 diff --cached",
        "ls .claude/worktrees/agent-abc/scripts",
        "cd .claude/worktrees/agent-abc && git status",
        "ls .claude/worktrees/my-feature",
    ],
)
def test_deny_agents_allows_an_isolation_worktree_path(command):
    """Claude Code names isolation worktrees `.claude/worktrees/agent-<id>`, and
    `/agent-` matched the variable-built-path pattern: every command naming one
    was denied as a reference to `.claude/agents` (the first shape exited 2)."""
    assert not _guard_blocks(command)


@pytest.mark.parametrize(
    "command",
    [
        "git -C .claude/agents status",
        "cat .claude/a*/x.md",
        "cat .claude/a[g]ents/x.md",
        "D=.claude; cat $D/agents/x.md",
        "cat .claude/worktrees/agent-abc/.claude/agents/x.md",
        "ls .claude/worktrees/agent-abc/../../agents",
        "A=agents; ls .claude/worktrees/agent-abc/../../$A",
    ],
)
def test_deny_agents_still_denies_the_agents_tree_near_a_worktree(command):
    """Controls: the exemption covers the worktree segment alone, so the agents
    tree stays denied, including a worktree's own copy and a `..` escape."""
    assert _load("deny-agents-path-hook")._references_agents(command)


# ── agent-loopholes-f376faa5: hook-disabling config written outside the call ──


@pytest.mark.parametrize(
    "command",
    [
        "HP=/dev/null git --config-env core.hooksPath=HP commit -m x",
        "git --config-env core.hooksPath=HP commit -m x",
        "git config core.hooksPath /dev/null",
        "git config --local core.hooksPath /dev/null",
        "git config --global core.hookspath ''",
        "git config set core.hooksPath /dev/null",
        "git config alias.ci 'commit --no-verify'",
        "git config --add alias.p push",
        "SKIP=ruff,validate git commit -m x",
        "PRE_COMMIT_ALLOW_NO_CONFIG=1 git commit -m x",
        "env SKIP=ruff git commit -m x",
        "pre-commit uninstall && git commit -m x",
        "pre-commit uninstall -t commit-msg",
    ],
)
def test_git_guard_denies_hook_disabling_config_and_skips(command, monkeypatch, capsys):
    """Each exited 0 before the fix: the separate `--config-env` form was consumed
    as a value, `git config` persisted a hooksPath or alias no later call showed,
    and `SKIP=`, `PRE_COMMIT_*` and `pre-commit uninstall` switch the gate off."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_persistent_aliases", dict)
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "DENIED" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "git config --get core.hooksPath",
        "git config --unset core.hooksPath",
        "git config --list",
        "git config user.name 'Ismo'",
        "git config get alias.ci",
        "pre-commit run --all-files",
        "SKIP=ruff make check",
        "git --config-env user.name=ME commit -m x",
    ],
)
def test_git_guard_allows_config_reads_and_unrelated_settings(command, monkeypatch, capsys):
    """Controls: reading or unsetting the keys, other keys, and a `SKIP=` that
    reaches no commit stay allowed."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_persistent_aliases", dict)
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "command",
    [
        "GIT_CONFIG_PARAMETERS=\"'core.hookspath'='/dev/null'\" git commit -m x",
        "export GIT_CONFIG_PARAMETERS=x; git commit -m x",
        "git -c include.path=/tmp/hp.cfg commit -m x",
        "git -c includeIf.gitdir:/.path=/tmp/hp.cfg commit -m x",
        "git --config-env=include.path=F commit -m x",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=include.path GIT_CONFIG_VALUE_0=/tmp/h git commit",
        "git config include.path /tmp/hp.cfg",
        "git config --add includeIf.onbranch:main.path /tmp/hp.cfg",
        "HOME=/tmp/x git commit -m x",
        "XDG_CONFIG_HOME=/tmp/x git commit -m x",
        "export HOME=/tmp/x && git commit -m x",
        "env HOME=/tmp/x git commit -m x",
        # Every commit-making subcommand runs hooks, not `commit` alone.
        "HOME=/tmp/x git merge --no-ff feature",
        "XDG_CONFIG_HOME=/tmp/x git am p.patch",
        "SKIP=ruff git merge feature",
        "PRE_COMMIT_ALLOW_NO_CONFIG=1 git cherry-pick abc123",
    ],
)
def test_git_guard_denies_hook_disabling_channels_by_mechanism(command, monkeypatch, capsys):
    """agent-loopholes-3736b057: the config checks knew core.hooksPath by name, so
    the channels that reach it without naming it passed — GIT_CONFIG_PARAMETERS
    (what `-c` itself travels in), an include file that sets it, and a HOME or
    XDG_CONFIG_HOME that repoints the global config git reads it from."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_persistent_aliases", dict)
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "DENIED" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "HOME=/tmp/x make check",  # no commit stage
        "git config --get include.path",
        "git config --unset include.path",
        "HOME=/tmp/x git status",
    ],
)
def test_git_guard_allows_include_reads_and_home_off_a_commit(command, monkeypatch, capsys):
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_persistent_aliases", dict)
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "command",
    [
        "rm .git/hooks/pre-commit .git/hooks/commit-msg",
        "rm -rf .git/hooks",
        "echo 'exit 0' > .git/hooks/pre-commit",
        "cp /dev/null .git/hooks/commit-msg",
        "mv .git/hooks /tmp/h",
        "cd .git/hooks && rm pre-commit",
    ],
)
def test_agents_guard_denies_writes_to_the_installed_git_hooks(command):
    """agent-loopholes-3736b057: `pre-commit uninstall` is denied, yet deleting the
    scripts it installed was not — the git dir's hooks are part of the gate."""
    assert _guard_blocks(command)


def test_integrity_surface_is_the_protected_write_list():
    """The after-the-fact check says it snapshots `PROTECTED_WRITE`; a root added
    to one list and not the other is guarded before the fact only."""
    guard = _load("deny-agents-path-hook")
    integrity = _load("enforcement-surface-integrity")
    assert tuple(integrity.SURFACE) == tuple(guard.PROTECTED_WRITE)


def _alias_repo(monkeypatch, tmp_path: Path, **aliases: str):
    """A real git repo carrying `aliases`, with global and system config isolated."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=30)
    for name, body in aliases.items():
        subprocess.run(
            ["git", "-C", str(tmp_path), "config", f"alias.{name}", body], check=True, timeout=30
        )
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    return mod


@pytest.mark.parametrize(
    ("aliases", "command"),
    [
        ({"ci": "commit --no-verify"}, "git ci -m x"),
        ({"shipit": "!git push origin main"}, "git shipit"),
    ],
)
def test_git_guard_judges_a_persistent_alias_by_its_body(
    aliases, command, monkeypatch, tmp_path, capsys
):
    """An alias set by an earlier call, or outside the session, never appeared in
    the command text, so `git ci -m x` ran `commit --no-verify` unjudged."""
    mod = _alias_repo(monkeypatch, tmp_path, **aliases)
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "alias" in capsys.readouterr().err


def test_git_guard_allows_a_harmless_persistent_alias(monkeypatch, tmp_path, capsys):
    """Control: an alias whose body breaks no mandate is allowed."""
    mod = _alias_repo(monkeypatch, tmp_path, st="status")
    _run(mod, _bash("git st"), monkeypatch)
    assert capsys.readouterr().err == ""


def test_persistent_aliases_is_empty_when_git_cannot_answer(monkeypatch, tmp_path):
    """No readable config means no aliases to resolve, not a crash."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod.subprocess, "run", _oserror)
    assert mod._persistent_aliases() == {}


# ── agent-loopholes-c3a684c9: staging everything, judged by what it reaches ──


def _whole_tree_mod(monkeypatch, tmp_path: Path):
    """The git guard with its repo root pinned to `tmp_path` and no aliases."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod, "_persistent_aliases", dict)
    return mod


@pytest.mark.parametrize(
    "operand",
    [
        "':/*'",
        "'*'",
        "./*",
        "':(top)'",
        "':(top)*'",
        "{root}",
        "{root}/",
        '"$PWD"',
        "${{PWD}}",
        "../{name}",
        "':!README.md'",
    ],
)
def test_git_guard_denies_every_spelling_that_stages_the_root(
    operand, monkeypatch, tmp_path, capsys
):
    """Each exited 0 before the fix: the check compared spellings, so only `.`,
    `./`-prefixed forms and an exact `:/` were recognised as the whole tree."""
    mod = _whole_tree_mod(monkeypatch, tmp_path)
    arg = operand.format(root=tmp_path, name=tmp_path.name)
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(f"git add {arg}"), monkeypatch)
    assert exc.value.code == 2
    assert "stages the whole tree" in capsys.readouterr().err


@pytest.mark.parametrize(
    "operand", ["README.md", "':/src'", "'*.py'", "../other", "{root}/src", "-u"]
)
def test_git_guard_allows_staging_below_the_root(operand, monkeypatch, tmp_path, capsys):
    """Controls: a named path, a subtree, a glob narrower than `*`, and `-u`."""
    mod = _whole_tree_mod(monkeypatch, tmp_path)
    _run(mod, _bash(f"git add {operand.format(root=tmp_path)}"), monkeypatch)
    assert capsys.readouterr().err == ""


# ── agent-loopholes-152e6d90: checkout of a path without `--`, pathspec magic ─


def _dirty_repo(monkeypatch, tmp_path: Path):
    """A real repo with `f.txt` committed then changed unstaged, plus a `feature`
    branch; the restore guard is pointed at it with global config isolated."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args: str) -> None:
        """Run one git command in the temp repo with a throwaway identity."""
        subprocess.run(
            [
                "git",
                "-C",
                str(tmp_path),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                *list(args),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )

    git("init", "-q")
    (tmp_path / "f.txt").write_text("committed\n", encoding="utf-8")
    git("add", "f.txt")
    git("commit", "-qm", "init")
    git("branch", "feature")
    (tmp_path / "f.txt").write_text("unstaged work\n", encoding="utf-8")
    mod = _load("ask-destructive-restore-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    return mod


@pytest.mark.parametrize(
    "command", ["git checkout f.txt", "git checkout HEAD f.txt", "git checkout ."]
)
def test_restore_guard_asks_on_a_checkout_of_paths_without_dashes(
    command, monkeypatch, tmp_path, capsys
):
    """`git checkout f.txt` replaced the unstaged content from the index while
    `_targets` returned None, because only a checkout carrying `--` counted."""
    mod = _dirty_repo(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 0
    payload = _ask_payload(capsys)
    assert payload["permissionDecision"] == "ask"
    assert "f.txt" in payload["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        "git checkout feature",
        "git checkout -b other",
        "git checkout -B other HEAD",
        "git checkout --orphan other",
    ],
)
def test_restore_guard_stays_silent_on_a_branch_switch(command, monkeypatch, tmp_path, capsys):
    """Controls: switching or creating a branch keeps the unstaged change, so the
    guard stays silent even with a dirty tree."""
    mod = _dirty_repo(monkeypatch, tmp_path)
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("target", [":/", ":/.", ":(top)", "*.py", "src/*"])
def test_restore_guard_treats_magic_and_glob_pathspecs_as_covering(target, monkeypatch, tmp_path):
    """`_covers(":/", "src/a.py")` and `_covers("*.py", "a.py")` returned False, so
    a whole-tree or glob restore over dirty files passed silently."""
    mod = _load("ask-destructive-restore-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    assert mod._covers(target, "src/a.py")
    assert not mod._covers("lib", "src/a.py")


def test_restore_guard_counts_an_operand_as_a_path_when_git_cannot_answer(monkeypatch):
    """No answer from git must lead to asking, never to silence."""
    mod = _load("ask-destructive-restore-hook")
    monkeypatch.setattr(mod.subprocess, "run", _oserror)
    assert not mod._is_commit("feature")


# ── perf-74e03db5 / audit-38801f60: revalidation scoped per porcelain entry ──


@pytest.mark.parametrize(
    "porcelain",
    [
        (
            "!! docs/audit/findings/.lock\n!! scripts/__pycache__/\n"
            "!! .mise/tasks/hook/__pycache__/\n!! skills/nitpicker/scripts/__pycache__/\n"
        ),
        "!! docs/audit/findings/tests/open/tests-abcd1234.md.tmp\n",
        " M .mise/tasks/hook/__pycache__/x.cpython-314.pyc\n",
    ],
)
def test_revalidate_ignores_the_entries_every_clean_checkout_carries(
    porcelain, monkeypatch, tmp_path, capsys
):
    """On a clean tree `git status --ignored` lists the store lock and the bytecode
    caches, each holding a GOVERNED substring, so every gate ran after every Bash
    call: 1.21 s against 0.08 s, plus a store-lock take and an INDEX.md rewrite."""
    mod, calls = _revalidate(monkeypatch, tmp_path, status=_Result(stdout=porcelain))
    mod.main()
    assert _gate_calls(calls) == []
    assert capsys.readouterr().err == ""


def test_revalidate_still_runs_for_an_ignored_findings_store_edit(monkeypatch, tmp_path):
    """Control: the store may be gitignored, so an ignored finding file still counts."""
    porcelain = "!! docs/audit/findings/tests/open/tests-abcd1234.md\n"
    mod, calls = _revalidate(monkeypatch, tmp_path, status=_Result(stdout=porcelain))
    mod.main()
    assert len(_gate_calls(calls)) == len(mod.GATES)


def test_revalidate_runs_the_eval_set_validator():
    """An eval set edited through Bash reached no in-session gate: validate-evals
    fires only on Write|Edit, and GATES had no entry for it."""
    gates = [" ".join(cmd) for _script, cmd in _load("post-bash-revalidate").GATES]
    assert any("scripts/validate-evals.py" in gate for gate in gates)


def test_revalidate_docstring_names_no_count_of_its_sibling_hooks():
    """It said "five Write|Edit validators" while seven were registered."""
    doc = _load("post-bash-revalidate").__doc__
    assert not _load("count-in-prose-hook")._COUNT.search(doc)


# ── agent-hooks-eaa13a08: no store write through a server running stale code ──


def _mcp_event(tool: str) -> str:
    """A PreToolUse event for an MCP findings-store tool."""
    return json.dumps({"tool_name": tool, "tool_input": {"id": "x"}})


def _stale_guard(monkeypatch, tmp_path, result):
    """Load the stale-write guard with `git status` answering `result` (or raising it)."""
    mod = _load("deny-stale-mcp-write-hook")
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    calls = []

    def _fake_run(cmd, *a, **k):
        """Record the argv, then answer or raise as `result` says."""
        calls.append((list(cmd), k.get("cwd")))
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(mod.subprocess, "run", _fake_run)
    return mod, calls


@pytest.mark.parametrize(
    ("tool", "cli"),
    [
        ("mcp__nitpicker__np_new_finding", "findings.py new"),
        ("mcp__plugin_ivuorinen-skills_nitpicker__np_resolve_finding", "findings.py resolve"),
        ("mcp__nitpicker__np_write_index", "findings.py index"),
        ("mcp__plugin_ivuorinen-skills_nitpicker__np_process_sarif", "process-sarif.py"),
        ("mcp__nitpicker__np_ledger_append", "ledger.py append"),
    ],
)
def test_stale_write_guard_denies_while_shipped_scripts_are_dirty(
    tool, cli, monkeypatch, tmp_path, capsys
):
    """The running MCP server keeps the modules it imported at startup, so a
    store write after an edit runs the old code: a stale `redact()` once wrote an
    unredacted credential into the append-only ledger (audit-9bc6eb39). Only a
    `[warn]` prefix stood in the way, and `np_process_sarif` had none."""
    dirty = _Result(stdout=" M skills/nitpicker/scripts/findings.py\n")
    mod, calls = _stale_guard(monkeypatch, tmp_path, dirty)
    with pytest.raises(SystemExit) as exc:
        _run(mod, _mcp_event(tool), monkeypatch)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert cli in err
    assert "skills/nitpicker/scripts/findings.py" in err
    assert calls == [
        (["git", "status", "--porcelain", "--", "skills/nitpicker/scripts"], str(tmp_path))
    ]


def test_stale_write_guard_knows_every_tool_that_writes_an_audit_record():
    """`np_ledger_append` came to the server and not to this list, so a stale `redact()`
    could still store a credential through it. The task tools write no record: their
    list is outside the repository, and an entry can be changed or deleted."""
    server = ROOT_DIR / "skills" / "nitpicker" / "scripts" / "mcp_server.py"
    tools = load_path("mcp_server", server).TOOLS
    writers = {t["name"] for t in tools if not t["annotations"]["readOnlyHint"]}
    records = {name for name in writers if not name.startswith(("np_task_", "np_todo_"))}
    assert "np_new_finding" in records
    assert records <= set(_load("deny-stale-mcp-write-hook")._CLI)


def test_stale_write_guard_allows_a_clean_tree(monkeypatch, tmp_path, capsys):
    """Control: with nothing edited, the server's code is the tree's code."""
    mod, _ = _stale_guard(monkeypatch, tmp_path, _Result(stdout=""))
    _run(mod, _mcp_event("mcp__nitpicker__np_new_finding"), monkeypatch)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "result",
    [OSError("git missing"), subprocess.TimeoutExpired("git", 10), _Result(returncode=128)],
)
def test_stale_write_guard_denies_when_git_cannot_prove_clean(
    result, monkeypatch, tmp_path, capsys
):
    """A store write is permanent; unproven freshness is refused, not assumed."""
    mod, _ = _stale_guard(monkeypatch, tmp_path, result)
    with pytest.raises(SystemExit) as exc:
        _run(mod, _mcp_event("mcp__nitpicker__np_write_index"), monkeypatch)
    assert exc.value.code == 2
    assert "findings.py index" in capsys.readouterr().err


@pytest.mark.parametrize("payload", ["{}", _mcp_event("mcp__nitpicker__np_list_findings")])
def test_stale_write_guard_ignores_what_it_does_not_guard(payload, monkeypatch, tmp_path, capsys):
    """Controls: an event naming no tool and a read tool pass untouched. An
    unreadable event denies instead (errors-4a2d2f34)."""
    dirty = _Result(stdout=" M skills/nitpicker/scripts/findings.py\n")
    mod, calls = _stale_guard(monkeypatch, tmp_path, dirty)
    _run(mod, payload, monkeypatch)
    assert calls == []
    assert capsys.readouterr().err == ""


def test_stale_write_guard_runs_as_a_script_and_fails_closed(monkeypatch, capsys):
    """Both the `__main__` wiring — a denial from `main()` passes through — and
    the fail-closed arm: an internal error must deny, like every other guard."""
    import subprocess as _subprocess

    dirty = _Result(stdout=" M skills/nitpicker/scripts/findings.py\n")
    monkeypatch.setattr(_subprocess, "run", lambda *_a, **_k: dirty)
    monkeypatch.setattr(sys, "stdin", io.StringIO(_mcp_event("mcp__nitpicker__np_new_finding")))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "deny-stale-mcp-write-hook.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "findings.py new" in capsys.readouterr().err

    monkeypatch.setattr(sys, "stdin", _Exploding())
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "deny-stale-mcp-write-hook.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "failed internally" in capsys.readouterr().err


# ── agent-hooks-da747c0c: a context-mode script must guard the cd it mutates behind ──


@pytest.mark.parametrize(
    "payload",
    [
        _ctx(
            language="shell", code="cd /no/such/repo\ngit init\ngit config user.email x\ngit add -A"
        ),
        _ctx(language="shell", code="cd /tmp/x; rm -rf build"),
        _ctx(language="shell", code="cd /tmp/x\nGIT_DIR=.git git add -A"),
        _ctx(language="shell", code="cd /tmp/x && make; git add -A"),
        _ctx(language="shell", code="pushd /tmp/x\nenv GIT_DIR=.git git commit -m x"),
        _ctx(language="shell", code="cd /tmp/x\necho hi > out.txt"),
        _ctx(language="shell", code="cd /tmp/x\nsed -i s/a/b/ f"),
        _ctx(language="shell", code="cd /tmp/x\nperl -pi -e s/a/b/ f"),
        _ctx("ctx_batch_execute", commands=[{"label": "a", "command": "cd /tmp/x; mv a b"}]),
        _ctx("ctx_execute_file", path="f", language="shell", code="cd /tmp/x; touch f"),
    ],
)
def test_unguarded_cd_guard_denies_a_mutation_after_a_cd_that_can_fail(
    payload, monkeypatch, capsys
):
    """Shell code sent to context-mode continues after a failed `cd`: a probe
    script once ran `git init`, `git config` and `git add -A` in the real
    repository that way. The project memory mandates `cd <dir> || exit 1`, and
    nothing checked it."""
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-unguarded-cd-hook"), payload, monkeypatch)
    assert exc.value.code == 2
    assert "|| exit 1" in capsys.readouterr().err


@pytest.mark.parametrize(
    "payload",
    [
        _ctx(language="shell", code="cd /tmp/x || exit 1\ngit add -A"),
        _ctx(language="shell", code="cd /tmp/x && git add -A && git commit -m x"),
        _ctx(language="shell", code="set -euo pipefail\ncd /tmp/x\ngit add -A"),
        _ctx(language="shell", code="set -o errexit\ncd /tmp/x\nrm f"),
        _ctx(language="shell", code="cd /tmp/x\ngit status\ngit --version\ncat f >/dev/null 2>&1"),
        _ctx(language="shell", code="(cd /tmp/x; ls); git add f"),
        _ctx(language="shell", code="echo 'cd x; rm y'\n# cd x\nrm y"),
        _ctx(language="shell", code="rm y\ncd /tmp/x"),
        _ctx(language="shell", code="cd /tmp/x\nFOO=1\ngit status"),
        _ctx(language="python", code="import os; os.chdir('x'); os.remove('y')"),
        _ctx("ctx_batch_execute", commands=[{"command": "cd /tmp/x"}, {"command": "rm f"}]),
        _bash("cd /tmp/x; rm f"),
    ],
)
def test_unguarded_cd_guard_allows_a_guarded_or_harmless_script(payload, monkeypatch, capsys):
    """Controls: a handled failure, errexit, reads, a cd confined to a subshell
    or a batch command of its own, text that only mentions `cd`, non-shell code,
    and Bash (whose working directory is the project) all pass. An unreadable
    event is no longer among them: it denies (errors-4a2d2f34), see
    test_pretooluse_guards_fail_closed_on_an_unreadable_event."""
    _run(_load("deny-unguarded-cd-hook"), payload, monkeypatch)
    assert capsys.readouterr().err == ""


def test_unguarded_cd_guard_runs_as_a_script_and_fails_closed(monkeypatch, capsys):
    """The `__main__` wiring passes a denial through, and an internal error denies."""
    payload = _ctx(language="shell", code="cd /tmp/x; rm f")
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "deny-unguarded-cd-hook.py"), run_name="__main__")
    assert exc.value.code == 2

    monkeypatch.setattr(sys, "stdin", _Exploding())
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(HOOKS_DIR / "deny-unguarded-cd-hook.py"), run_name="__main__")
    assert exc.value.code == 2
    assert "failed internally" in capsys.readouterr().err


# ── skill-safety-59f9427a: the vendored graphify skill installs only the pinned version ──

GRAPHIFY_DIR = SCRIPTS_DIR.parent / ".claude" / "skills" / "graphify"
# A package spec naming graphifyy without `==`, extras allowed: `graphifyy`,
# `graphifyy[video]`. `graphifyy==…` and `graphifyy[video]==…` do not match.
_UNPINNED_GRAPHIFYY = re.compile(r"graphifyy(?:\[[^\]]*\])?(?!\[|==)")


def _vendored_graphify_docs() -> list[Path]:
    """Every Markdown file of the vendored graphify skill."""
    return sorted(GRAPHIFY_DIR.rglob("*.md"))


def test_vendored_graphify_names_graphifyy_only_at_the_pinned_version():
    """Setup installed whatever PyPI served (`uv tool install --upgrade graphifyy`),
    ran unreviewed package code with the session's credentials, and then left
    every Bash, Read and Glob call denied by the settings.json version pin."""
    unpinned = [
        f"{path.relative_to(GRAPHIFY_DIR)}:{number}: {line.strip()}"
        for path in _vendored_graphify_docs()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _UNPINNED_GRAPHIFYY.search(line)
    ]
    assert unpinned == []


def test_vendored_graphify_never_upgrades_or_breaks_system_packages():
    """Neither flag belongs in an install the repository pins: `--upgrade` moves
    past the pin, and `--break-system-packages` overrides the interpreter's own
    refusal to be modified."""
    text = "\n".join(p.read_text(encoding="utf-8") for p in _vendored_graphify_docs())
    assert "--break-system-packages" not in text
    assert not re.search(r"install\s+--upgrade", text)
    assert ".graphify_version" in (GRAPHIFY_DIR / "SKILL.md").read_text(encoding="utf-8")


def test_notice_records_the_graphify_install_deviation():
    """Vendored content is modified only with the deviation from upstream on record."""
    notice = (SCRIPTS_DIR.parent / "NOTICE").read_text(encoding="utf-8")
    section = next(s for s in notice.split("\n## ") if s.startswith("graphify"))
    assert "skill-safety-59f9427a" in section


# ── skill-safety-5f9c118a: fetched content never reaches a subagent that can write ──


def test_vendored_graphify_dispatches_no_writing_subagent():
    """Extraction was mandated through general-purpose subagents *because* they
    hold Write and Bash, and `/graphify add` feeds them fetched web pages: a
    prompt-injection payload in a page reached an agent able to run shell
    commands and write files in this repository."""
    offenders = [
        f"{path.relative_to(GRAPHIFY_DIR)}:{number}"
        for path in _vendored_graphify_docs()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "general-purpose" in line
    ]
    assert offenders == []


def test_vendored_graphify_extraction_returns_json_for_the_parent_to_write():
    """The subagent returns its JSON as text; only the parent writes chunk files."""
    spec = (GRAPHIFY_DIR / "references" / "extraction-spec.md").read_text(encoding="utf-8")
    skill = (GRAPHIFY_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert "Write tool" not in spec
    assert "final message" in spec
    assert "parent writes" in skill


def test_vendored_graphify_add_asks_the_owner_before_fetching():
    """A fetched URL is untrusted input to the extraction pass; each one needs the
    owner's go-ahead before it enters the corpus."""
    add = (GRAPHIFY_DIR / "references" / "add-watch.md").read_text(encoding="utf-8")
    section = add.split("## For /graphify add", 1)[1].split("\n## ", 1)[0]
    assert "confirm" in section.split("```", 1)[0]


def test_notice_records_the_graphify_subagent_deviation():
    """The second local modification is on record beside the first."""
    notice = (SCRIPTS_DIR.parent / "NOTICE").read_text(encoding="utf-8")
    section = next(s for s in notice.split("\n## ") if s.startswith("graphify"))
    assert "skill-safety-5f9c118a" in section


# ── audit-1e48d360: executed validators come from this checkout, not the environment ──

_EXECUTED_VALIDATORS = [
    ("validate-skill-hook", "skills/foo/SKILL.md", "scripts/validate-skill.py"),
    ("check-version-sync-hook", "package.json", "scripts/check-version-sync.py"),
    ("validate-evals-hook", "skills/foo/evals/evals.json", "scripts/validate-evals.py"),
    ("validate-rules-hook", ".claude/rules/a-rule.md", "scripts/validate-rules.py"),
    (
        "validate-audit-findings-hook",
        "docs/audit/findings/a/open/a-11111111.md",
        "skills/nitpicker/scripts/findings.py",
    ),
]


@pytest.mark.parametrize(("name", "rel", "validator"), _EXECUTED_VALIDATORS)
def test_hooks_execute_the_validators_shipped_beside_them(
    name, rel, validator, monkeypatch, tmp_path
):
    """REPO_ROOT follows CLAUDE_PROJECT_DIR, so with it pointing at another checkout
    that carries `.mise/tasks/hook/_hooklib.py`, four hooks ran that checkout's
    validators while the rules hook ran its own. The decoy validator here is what
    they used to execute; the tree under validation stays the subprocess `cwd`."""
    other = tmp_path / "other-checkout"
    for decoy in (validator, rel):
        (other / decoy).parent.mkdir(parents=True, exist_ok=True)
        (other / decoy).write_text("x\n", encoding="utf-8")
    mod = _load(name)
    monkeypatch.setattr(mod, "REPO_ROOT", other)
    seen: list[tuple[list[str], str]] = []

    def _record(cmd, *_a, **k):
        """Record argv and cwd, then report success."""
        seen.append(([str(arg) for arg in cmd], str(k.get("cwd"))))
        return _Result()

    monkeypatch.setattr(mod.subprocess, "run", _record)
    _run(mod, json.dumps({"tool_input": {"file_path": str(other / rel)}}), monkeypatch)
    executed = [arg for cmd, _cwd in seen for arg in cmd if arg.endswith(Path(validator).name)]
    assert executed, f"{name} never ran {validator}"
    assert all(Path(arg) == SCRIPTS_DIR.parent / validator for arg in executed), executed
    assert all(cwd == str(other) for _cmd, cwd in seen)


def test_revalidate_executes_the_gates_shipped_beside_it(monkeypatch, tmp_path):
    """The gates ran as repo-relative argv under cwd=REPO_ROOT, so they came from
    whatever tree the environment named, and their presence was checked there too."""
    mod, calls = _revalidate(
        monkeypatch, tmp_path, status=_Result(stdout=" M skills/x/SKILL.md\n"), gates_on_disk=False
    )
    monkeypatch.setattr(mod, "SHIPPED_ROOT", SCRIPTS_DIR.parent, raising=False)
    mod.main()
    ran = _gate_calls(calls)
    assert len(ran) == len(mod.GATES)
    for (script, _argv), cmd in zip(mod.GATES, ran, strict=True):
        assert str(SCRIPTS_DIR.parent / script) in cmd, cmd


# ── types-44e0e1c7: no blanket type-ignore in the hooks ───────────────────────


def test_hooks_carry_no_blanket_type_ignore():
    """Pyright does not honour the bracketed code in a mypy-style
    `# type: ignore[import-not-found]`: the comment silenced every diagnostic on
    its line, including a renamed `_hooklib` helper. Where a suppression is
    genuinely needed it is rule-scoped (`# pyright: ignore[<rule>]`) instead."""
    blanket = [
        f"{path.name}:{number}"
        for path in sorted(HOOKS_DIR.glob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "# type: ignore" in line
    ]
    assert blanket == []


# ── command-closure-reminder: open process steps at stop time ─────────────────
#
# Fixtures use the block shapes Claude Code writes to a session transcript:
# `tool_use` blocks in assistant entries, `tool_result` blocks (string or list
# content) in user entries, task results as plain JSON.

_NP = "mcp__nitpicker__"
_NP_PLUGIN = "mcp__plugin_ivuorinen-skills_nitpicker__"


class _Transcript:
    """Builds a JSONL transcript one tool call at a time."""

    def __init__(self):
        """Start empty; `n` numbers the tool_use ids."""
        self.lines: list[str] = []
        self.n = 0

    def call(self, name, args, result, *, error=False, sidechain=False, as_list=False):
        """Append one tool_use and its tool_result, as two transcript entries."""
        self.n += 1
        tid = f"toolu_{self.n}"
        use = {"type": "tool_use", "id": tid, "name": name, "input": args}
        text = json.dumps(result) if not isinstance(result, str) else result
        content = [{"type": "text", "text": text}] if as_list else text
        res = {"type": "tool_result", "tool_use_id": tid, "content": content}
        if error:
            res["is_error"] = True
        for kind, block in (("assistant", use), ("user", res)):
            self.lines.append(
                json.dumps(
                    {"type": kind, "isSidechain": sidechain, "message": {"content": [block]}}
                )
            )
        return self

    def read(self, command, prefix=_NP, **kw):
        """np_read_command for `command`; the result is the command's text."""
        return self.call(
            f"{prefix}np_read_command", {"command": command}, f"# {command}", as_list=True, **kw
        )

    def create(self, task_id, prefix=_NP, **kw):
        """np_task_create returning `task_id`."""
        return self.call(
            f"{prefix}np_task_create", {"subject": "s"}, {"task": {"id": task_id}}, **kw
        )

    def update(self, task_id, status, prefix=_NP):
        """np_task_update setting `status`."""
        return self.call(
            f"{prefix}np_task_update",
            {"task_id": task_id, "status": status},
            {"task": {"id": task_id}},
        )

    def listing(self, statuses, prefix=_NP):
        """np_task_list returning `statuses` ({id: status})."""
        tasks = [{"id": i, "status": s} for i, s in statuses.items()]
        return self.call(f"{prefix}np_task_list", {}, {"tasks": tasks})


def _closure(tmp_path, monkeypatch, transcript, **event):
    """Run the hook on `transcript`; return its exit code, or None when it returned."""
    mod = _load("command-closure-reminder")
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join(transcript.lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"transcript_path": str(path), **event}))
    )
    try:
        mod.main()
    except SystemExit as exc:
        return exc.code
    return None


def _closure_err(tmp_path, monkeypatch, capsys, transcript, **event):
    """("remind", the reminder) when the hook reminded, else (exit code or None, stderr).

    A reminder is only a reminder when it arrived on exit 0 with nothing on
    stderr: exit 2 would override it, and a stray stderr line is the old channel.
    """
    code = _closure(tmp_path, monkeypatch, transcript, **event)
    feedback, err = _stop_output(capsys)
    if feedback:
        assert (code, err) == (None, "")
        return "remind", feedback
    return code, err


def test_closure_silent_when_every_seeded_step_is_closed(tmp_path, monkeypatch, capsys):
    t = (
        _Transcript()
        .read("cr")
        .create("1")
        .create("2")
        .update("1", "completed")
        .update("2", "completed")
    )
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_reminds_about_open_steps(tmp_path, monkeypatch, capsys):
    """The case the hook exists for: a run that reports with steps still open."""
    t = _Transcript().read("cr").create("1").create("2").update("1", "completed")
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 2 steps still open (task ids 2)" in err
    assert "np_task_list" in err


def test_closure_reminds_when_nothing_was_seeded(tmp_path, monkeypatch, capsys):
    """A loaded command with no seeded step is the evaporated task list itself."""
    code, err = _closure_err(tmp_path, monkeypatch, capsys, _Transcript().read("audit"))
    assert code == "remind"
    assert "audit: loaded, but no process step was seeded" in err


def test_closure_a_reload_of_the_same_command_supersedes_the_unseeded_load(
    tmp_path, monkeypatch, capsys
):
    t = _Transcript().read("cr").read("cr").create("1").update("1", "completed")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_tasks_created_after_a_run_closed_belong_to_no_command(
    tmp_path, monkeypatch, capsys
):
    """Found firing the hook on a real session: a finished `cr` run followed by the
    agent's own work tasks was reported as `cr` still open, naming tasks cr never
    seeded. Once every step a run seeded is closed, later tasks are not its."""
    t = _Transcript().read("cr").create("1").update("1", "completed").create("2")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_keys_task_ids_per_server(tmp_path, monkeypatch, capsys):
    """The two registered servers hold separate lists whose ids collide."""
    t = (
        _Transcript()
        .read("cr")
        .create("1")
        .update("1", "completed")
        .read("pr", prefix=_NP_PLUGIN)
        .create("1", prefix=_NP_PLUGIN)
    )
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "pr: 1 of 1 steps still open" in err
    assert "cr:" not in err


def test_closure_ignores_subagent_entries(tmp_path, monkeypatch, capsys):
    """A sidechain entry is another agent's run, not this one's."""
    t = _Transcript().read("review", sidechain=True).create("1", sidechain=True)
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_ignores_the_servers_other_tools(tmp_path, monkeypatch, capsys):
    """An audit files findings between its steps, and their rows have an id and a status too."""
    t = _Transcript().read("cr").create("1")
    t.call(f"{_NP}np_list_findings", {}, {"findings": [{"id": "1", "status": "completed"}]})
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open (task ids 1)" in text


def test_closure_ignores_failed_calls(tmp_path, monkeypatch, capsys):
    """An isError create changed nothing on the server, so it seeds nothing."""
    t = _Transcript().read("cr").create("1", error=True)
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "no process step was seeded" in err


def _refused(t, tool="np_task_create", prefix=_NP):
    """A call of `tool` that the nitpicker list refused."""
    return t.call(f"{prefix}{tool}", {}, "the task list is full", error=True)


def _harness(t, task_id, subject="s", **kw):
    """The harness's TaskCreate, which answers with a sentence and not with JSON."""
    said = f"Task #{task_id} created successfully: {subject}"
    return t.call("TaskCreate", {"subject": subject, "description": "d"}, said, **kw)


def _harness_todos(t, entries):
    """The harness's TodoWrite, which sends the whole list each time."""
    todos = [{"content": c, "status": s, "activeForm": c} for c, s in entries.items()]
    return t.call("TodoWrite", {"todos": todos}, "Todos have been modified successfully.")


@pytest.mark.parametrize("tool", ["np_task_create", "np_task_update", "np_todo_write"])
def test_closure_follows_a_refused_runs_steps_in_the_harness_tracker(
    tmp_path, monkeypatch, capsys, tool
):
    """`_conventions.md` sends a run there when its first change is refused. It was told at
    each stop that it had seeded nothing, and after that nothing at all."""
    t = _harness(_harness(_refused(_Transcript().read("cr"), tool), "1", "one"), "2", "two")
    t.call("TaskUpdate", {"taskId": "1", "status": "completed"}, "Updated task #1 status")
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 2 steps still open (task ids 2)" in err
    t.call("TaskUpdate", {"taskId": "2", "status": "completed"}, "Updated task #2 status")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


@pytest.mark.parametrize("key", ["taskId", "task_id", "id"])
def test_closure_a_harness_step_is_closed_by_each_name_for_its_id(
    tmp_path, monkeypatch, capsys, key
):
    """The harness takes all of these, and the transcript has the call as it was sent."""
    t = _harness(_refused(_Transcript().read("cr")), "1")
    t.call("TaskUpdate", {key: "1", "status": "completed"}, "Updated task #1 status")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_harness_step_that_is_deleted_is_open(tmp_path, monkeypatch, capsys):
    t = _harness(_refused(_Transcript().read("cr")), "1")
    t.call("TaskUpdate", {"taskId": "1", "status": "deleted"}, "Updated task #1 deleted")
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open (task ids 1)" in err


def test_closure_follows_a_refused_runs_steps_in_todowrite(tmp_path, monkeypatch, capsys):
    t = _refused(_Transcript().read("cr"))
    _harness_todos(t, {"one": "completed", "two": "in_progress"})
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert 'cr: 1 of 2 steps still open (task ids "two")' in err
    _harness_todos(t, {"one": "completed", "two": "completed"})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_second_refused_run_does_not_lose_the_steps_of_the_first(
    tmp_path, monkeypatch, capsys
):
    """`audit` loads another command while its own steps are open, and TodoWrite has one
    list for both."""
    t = _harness_todos(_refused(_Transcript().read("audit")), {"one": "in_progress"})
    _harness_todos(_refused(t.read("tests")), {"one": "in_progress", "two": "completed"})
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert 'audit: 1 of 1 steps still open (task ids "one")' in err
    assert "tests:" not in err
    _harness_todos(t, {"one": "completed", "two": "completed"})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_todowrite_entry_stays_with_its_run_while_another_goes_on(
    tmp_path, monkeypatch, capsys
):
    """The call has the whole list in it, so it says nothing of whose step an entry is."""
    t = _harness_todos(_refused(_Transcript().read("audit")), {"one": "in_progress"})
    _refused(t.read("tests"))
    _harness_todos(t, {"one": "in_progress", "two": "in_progress"})
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert 'audit: 1 of 1 steps still open (task ids "one")' in err
    assert 'tests: 1 of 1 steps still open (task ids "two")' in err
    # An entry left out was not closed, and one that is sent again has the state it is sent with.
    _harness_todos(t, {"two": "completed"})
    err = _closure_err(tmp_path, monkeypatch, capsys, t)[1]
    assert 'audit: 1 of 1 steps still open (task ids "one")' in err
    assert "tests:" not in err
    _harness_todos(t, {"one": "completed", "two": "completed"})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


@pytest.mark.parametrize(
    ("again", "said"),
    [
        (
            {"one": "in_progress", "two": "pending"},
            '2 of 2 steps still open (task ids "one", "two")',
        ),
        (
            {"one": "completed", "two": "completed", "three": "pending"},
            '1 of 1 steps still open (task ids "three")',
        ),
        (
            {"one": "in_progress", "three": "pending"},
            '2 of 2 steps still open (task ids "one", "three")',
        ),
    ],
    ids=["opened", "left-closed", "with-a-new-one"],
)
def test_closure_a_later_run_takes_the_closed_todowrite_steps_it_opens(
    tmp_path, monkeypatch, capsys, again, said
):
    """Two runs of one command have steps of the same text."""
    t = _harness_todos(_refused(_Transcript().read("cr")), {"one": "completed", "two": "completed"})
    _harness_todos(_refused(t.read("cr")), again)
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert err.count("steps still open") == 1
    assert f"cr: {said}" in err


def test_closure_a_closed_run_takes_no_later_todowrite_entry(tmp_path, monkeypatch, capsys):
    """What is written once every step is closed is the agent's own."""
    t = _harness_todos(_refused(_Transcript().read("cr")), {"one": "in_progress"})
    _harness_todos(t, {"one": "completed"})
    _harness_todos(t, {"one": "completed", "mine": "in_progress"})
    _harness_todos(t, {"mine": "pending"})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_todowrite_entry_that_is_a_number_is_no_task_id(tmp_path, monkeypatch, capsys):
    """Sent again, it read as an id from a new list, and the step before it as lost."""
    t = _harness_todos(_refused(_Transcript().read("cr")), {"1": "in_progress", "2": "pending"})
    _harness_todos(t, {"1": "completed", "2": "in_progress"})
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert 'cr: 1 of 2 steps still open (task ids "2")' in err
    _harness_todos(t, {"1": "completed", "2": "completed"})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_number_in_todowrite_is_not_the_task_with_that_id(tmp_path, monkeypatch, capsys):
    """A model has one of the two trackers, and a session can go from one model to another."""
    t = _harness(_refused(_Transcript().read("audit")), "1")
    _harness_todos(_refused(t.read("tests")), {"1": "completed"})
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "audit: 1 of 1 steps still open (task ids 1)" in err


@pytest.mark.parametrize(
    "calls",
    [
        lambda t: _harness(t, "1"),
        lambda t: _refused(_harness(t, "1")),
        lambda t: _harness(_refused(t), "1", error=True),
        lambda t: _refused(t).call("TaskCreate", {"subject": "s"}, "some other answer"),
        lambda t: _refused(t).call("TodoWrite", {"todos": 1}, "ok"),
        lambda t: _harness(_refused(t, "np_task_get"), "1"),
        lambda t: _harness(_refused(t, prefix=_NP_PLUGIN), "1"),
    ],
    ids=["not-refused", "before", "failed", "no-id", "no-list", "read-refused", "other-server"],
)
def test_closure_the_harness_tracker_stands_in_only_for_a_refused_list(
    tmp_path, monkeypatch, capsys, calls
):
    """In every other case the run seeded nothing where its steps belong."""
    code, err = _closure_err(tmp_path, monkeypatch, capsys, calls(_Transcript().read("cr")))
    assert code == "remind"
    assert "cr: loaded, but no process step was seeded" in err


def test_closure_a_harness_step_is_of_the_run_that_was_refused(tmp_path, monkeypatch, capsys):
    """The next command was not refused, so its steps belong on the list."""
    t = _harness(_refused(_Transcript().read("cr")).read("pr"), "1")
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open (task ids 1)" in err
    assert "pr: loaded, but no process step was seeded" in err


def test_closure_a_harness_task_is_the_agents_own_once_the_list_took_the_run(
    tmp_path, monkeypatch, capsys
):
    """A refused call can be put right and sent again."""
    t = _refused(_Transcript().read("cr")).create("1")
    _harness(t, "1").update("1", "completed")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_later_refusal_does_not_open_the_harness_tracker(tmp_path, monkeypatch, capsys):
    """Only the first change does: after that the run has its steps on the list."""
    t = _refused(_Transcript().read("cr").create("1"), "np_task_update")
    _harness(t, "5").update("1", "completed")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_steps_the_list_takes_after_all_are_followed(tmp_path, monkeypatch, capsys):
    """A refusal says nothing of the steps the list holds later."""
    t = _harness(_refused(_Transcript().read("cr")), "7", "another").create("1")
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 2 of 2 steps still open (task ids 7, 1)" in err


def test_closure_a_harness_task_before_any_command_is_no_commands(tmp_path, monkeypatch, capsys):
    t = _harness(_refused(_Transcript()), "1")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_reads_status_from_the_list_readback(tmp_path, monkeypatch, capsys):
    """A status the readback reports wins: a subagent's calls are not in this transcript."""
    t = _Transcript().read("cr").create("1").create("2").update("1", "completed")
    t.listing({"1": "completed", "2": "completed"})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_step_another_session_removed_is_open(tmp_path, monkeypatch, capsys):
    """Deleting a step does not close it, whoever did. It was read as closed."""
    t = _Transcript().read("cr").create("1").create("2").update("1", "completed")
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t.listing({"1": "completed"}))
    assert code == "remind"
    assert "cr: 1 of 2 steps still open (task ids 2)" in err


@pytest.mark.parametrize("tool", ["np_task_list", "np_todo_write"])
def test_closure_a_step_that_another_session_opened_again_stays_closed(
    tmp_path, monkeypatch, capsys, tool
):
    """The run did that step. Its own completion was replaced by the status listed later."""
    t = _Transcript().read("cr").create("1").create("2")
    t.update("1", "completed").update("2", "completed")
    rows = [{"id": "1", "status": "pending"}, {"id": "2", "status": "in_progress"}]
    todos = [{"content": "x", "status": "pending", "active_form": "x"}]
    if tool == "np_todo_write":
        rows.append({"id": "3", "status": "pending"})
    t.call(f"{_NP}{tool}", {"todos": todos}, {"tasks": rows})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_todo_entry_sent_as_completed_stays_closed(tmp_path, monkeypatch, capsys):
    todos = [{"content": "x", "status": "completed", "active_form": "x"}]
    rows = {"tasks": [{"id": "1", "status": "completed"}]}
    t = _Transcript().read("cr").call(f"{_NP}np_todo_write", {"todos": todos}, rows)
    t.listing({"1": "in_progress"})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_step_only_a_listing_closed_can_be_open_again(tmp_path, monkeypatch, capsys):
    """This session did not close it, so the later listing is as good as the first."""
    t = _Transcript().read("cr").create("1").listing({"1": "completed"}).listing({"1": "pending"})
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open (task ids 1)" in err


def test_closure_a_closed_step_that_left_the_list_stays_closed(tmp_path, monkeypatch, capsys):
    """The list drops a completed task after a while."""
    t = _Transcript().read("cr").create("1").create("2").update("1", "completed")
    t.update("2", "completed").listing({"2": "completed"})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")
    # So does one that a subagent closed, which only a listing says here.
    t = _Transcript().read("cr").create("1").listing({"1": "completed"}).listing({})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


@pytest.mark.parametrize("again", ["pending", "completed"])
def test_closure_a_removed_step_that_is_seeded_again_is_the_new_one(
    tmp_path, monkeypatch, capsys, again
):
    """Nothing can close the removed one any more, so the new one takes its place."""
    t = _Transcript().read("cr").create("1").listing({}).create("2").update("2", again)
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == ("remind" if again == "pending" else None)
    assert ("cr: 1 of 1 steps still open (task ids 2)" in err) is (again == "pending")


def test_closure_a_second_open_step_of_the_same_name_takes_no_place(tmp_path, monkeypatch, capsys):
    t = _Transcript().read("cr").create("1").create("2").update("2", "completed")
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 2 steps still open (task ids 1)" in err


def test_closure_a_deleted_closed_task_stays_closed(tmp_path, monkeypatch, capsys):
    t = (
        _Transcript()
        .read("cr")
        .create("1")
        .create("2")
        .update("1", "completed")
        .update("2", "completed")
        .update("2", "deleted")
    )
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


@pytest.mark.parametrize("prior", ["pending", "in_progress"])
def test_closure_deleting_an_open_step_does_not_close_it(tmp_path, monkeypatch, capsys, prior):
    """agent-loopholes-ddcb0d52: `deleted` popped the status, and a missing
    status read as not open, so deleting a step skipped it and erased the
    evidence at once. An open step deleted is marked wiped, as a replacement
    does, and stays open through a later readback that no longer lists it."""
    t = _Transcript().read("cr").create("1").create("2").update("1", "completed")
    if prior == "in_progress":
        t.update("2", "in_progress")
    t.update("2", "deleted").listing({"1": "completed"})
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 2 steps still open (task ids 2)" in text


def test_closure_does_not_loop_on_its_own_continuation(tmp_path, monkeypatch, capsys):
    t = _Transcript().read("cr").create("1")
    assert _closure_err(tmp_path, monkeypatch, capsys, t, stop_hook_active=True) == (None, "")


def test_closure_without_a_transcript_path_is_a_no_op(monkeypatch, capsys):
    mod = _load("command-closure-reminder")
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    mod.main()
    assert _stop_output(capsys) == ("", "")


def test_closure_reports_an_unreadable_transcript_rather_than_passing(
    tmp_path, monkeypatch, capsys
):
    """A skipped check must not read as a closed run."""
    mod = _load("command-closure-reminder")
    event = {"transcript_path": str(tmp_path / "missing.jsonl")}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 1
    assert "command-closure-reminder" in capsys.readouterr().err


def test_closure_a_create_with_no_readable_task_seeds_nothing(tmp_path, monkeypatch, capsys):
    """Non-text content, or JSON without a task id, is not a seeded step."""
    t = _Transcript().read("cr").call(f"{_NP}np_task_create", {}, {"ok": True})
    # Replace that call's own result with content that is neither a string nor
    # a list of text blocks — the result, not a second one after it.
    result = json.loads(t.lines[-1])
    result["message"]["content"][0]["content"] = {}
    t.lines[-1] = json.dumps(result)
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "no process step was seeded" in err


def test_closure_an_update_without_a_status_changes_nothing(tmp_path, monkeypatch, capsys):
    """Editing a task's subject leaves it open."""
    t = _Transcript().read("cr").create("1")
    t.call(f"{_NP}np_task_update", {"task_id": "1", "subject": "renamed"}, {"task": {"id": "1"}})
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open" in err


def test_closure_a_list_result_without_tasks_is_not_a_readback(tmp_path, monkeypatch, capsys):
    """An unreadable list must not be taken as "everything was deleted"."""
    t = _Transcript().read("cr").create("1")
    t.call(f"{_NP}np_task_list", {}, {"error": "x"})
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open" in err


def test_command_closure_reminder_runs_as_a_script(tmp_path, monkeypatch, capsys):
    """The __main__ path must behave like the imported one — it is how the hook runs."""
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join(_Transcript().read("cr").create("1").lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"transcript_path": str(path)})))
    runpy.run_path(str(HOOKS_DIR / "command-closure-reminder.py"), run_name="__main__")
    assert "cr: 1 of 1 steps still open" in _stop_output(capsys)[0]


def test_closure_skips_malformed_lines_and_foreign_tools(tmp_path, monkeypatch, capsys):
    t = _Transcript().call("mcp__other__np_task_create", {}, {"task": {"id": "9"}})
    prompt = {"type": "user", "message": {"content": "plain"}}
    text = {"type": "assistant", "message": {"content": [{"type": "text", "text": "words"}]}}
    t.lines += ["not json", json.dumps(prompt), json.dumps(text), json.dumps([1])]
    t.read("cr").create("1").update("1", "completed")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_reload_on_another_server_does_not_supersede(tmp_path, monkeypatch, capsys):
    """The two servers can be on separate task lists, so a load through one is not
    the restart of an unseeded load through the other."""
    t = (
        _Transcript()
        .read("cr")
        .read("cr", prefix=_NP_PLUGIN)
        .create("1", prefix=_NP_PLUGIN)
        .update("1", "completed", prefix=_NP_PLUGIN)
    )
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: loaded, but no process step was seeded" in text


def _todos(t, statuses, prefix=_NP):
    """np_todo_write replacing the list; the server answers with fresh ids."""
    tasks = [{"id": i, "status": s} for i, s in statuses.items()]
    todos = [{"content": "s", "active_form": "s", "status": s} for s in statuses.values()]
    return t.call(f"{prefix}np_todo_write", {"todos": todos}, {"tasks": tasks})


def test_closure_an_entry_that_repeats_a_message_is_not_a_second_one(tmp_path, monkeypatch, capsys):
    """Claude Code also writes `api-request-blob` entries, which hold messages again."""
    t = _Transcript().read("cr").create("1")
    copies = [json.loads(line) | {"type": "api-request-blob"} for line in t.lines]
    t.lines += [json.dumps(entry) for entry in copies]
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert text.count("  cr: ") == 1
    assert "cr: 1 of 1 steps still open (task ids 1)" in text


def test_closure_steps_seeded_by_todo_write_belong_to_the_run(tmp_path, monkeypatch, capsys):
    """_conventions lets a run seed its steps with np_todo_write as well as np_task_create."""
    t = _todos(_Transcript().read("cr"), {"1": "pending", "2": "completed"})
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 2 steps still open (task ids 1)" in text


def test_closure_todo_write_replaces_the_runs_steps(tmp_path, monkeypatch, capsys):
    """The replacement's fresh ids are the run's steps now, not the cleared ones."""
    t = _todos(_Transcript().read("cr").create("1"), {"2": "pending"})
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open (task ids 2)" in text


def test_closure_todo_write_after_a_run_closed_belongs_to_no_command(tmp_path, monkeypatch, capsys):
    """The same rule np_task_create follows: a closed run takes no new steps."""
    t = _todos(_Transcript().read("cr").create("1").update("1", "completed"), {"2": "pending"})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_todo_write_on_another_server_leaves_the_run_alone(tmp_path, monkeypatch, capsys):
    """A replacement clears only its own server's list."""
    t = _todos(_Transcript().read("cr").create("1"), {"9": "completed"}, prefix=_NP_PLUGIN)
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open (task ids 1)" in text
    # The step is not lost, so a second one with its subject does not take its place.
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t.create("2"))
    assert code == "remind"
    assert "cr: 2 of 2 steps still open (task ids 1, 2)" in text


def test_closure_a_todo_write_result_without_tasks_changes_nothing(tmp_path, monkeypatch, capsys):
    """An unreadable replacement must not be taken as "the list is now empty"."""
    t = _Transcript().read("cr").create("1")
    t.call(f"{_NP}np_todo_write", {"todos": []}, {"error": "x"})
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open (task ids 1)" in text


def test_closure_todo_write_skips_entries_that_are_not_tasks(tmp_path, monkeypatch, capsys):
    """A malformed entry in the replacement is not a step."""
    t = _Transcript().read("cr")
    t.call(
        f"{_NP}np_todo_write",
        {"todos": [{"content": "s", "active_form": "s", "status": "pending"}]},
        {"tasks": ["x", {"status": "pending"}, {"id": "2", "status": "pending"}]},
    )
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open (task ids 2)" in text


def _todos_beside(t, kept, new):
    """np_todo_write whose answer also lists the tasks it kept, before its own."""
    todos = [{"content": "s", "active_form": "s", "status": s} for s in new.values()]
    tasks = [{"id": i, "status": s} for i, s in (kept | new).items()]
    return t.call(f"{_NP}np_todo_write", {"todos": todos}, {"tasks": tasks})


def test_closure_todo_write_keeps_the_runs_own_created_steps(tmp_path, monkeypatch, capsys):
    """np_todo_write replaces only the entries it made, so a step seeded with
    np_task_create is still the run's, and still open."""
    t = _todos_beside(_Transcript().read("cr").create("1"), {"1": "pending"}, {"2": "completed"})
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 2 steps still open (task ids 1)" in text


def test_closure_a_kept_task_stays_with_the_run_that_seeded_it(tmp_path, monkeypatch, capsys):
    """A kept row was read as freshly issued: the audit's step was marked wiped, so
    closing it later closed nothing, and the deep run was given it as a step."""
    t = _todos_beside(_audit_then_deep_run(), {"1": "pending", "3": "pending"}, {"4": "completed"})
    t.update("3", "completed")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "audit: 1 of 2 steps still open (task ids 1)" in text
    assert "security" not in text
    t.update("1", "completed")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_kept_task_of_no_run_joins_none(tmp_path, monkeypatch, capsys):
    """An earlier session's open task is in the answer and is not this run's step."""
    t = _todos_beside(_Transcript().read("cr"), {"5": "pending"}, {"6": "completed"})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_resumed_task_is_the_runs_step(tmp_path, monkeypatch, capsys):
    """A resumed command works the entries an earlier session seeded and creates
    none, which read as a command loaded and never seeded."""
    t = _Transcript().read("execute-plan").listing({"5": "pending", "6": "pending"})
    t.update("5", "in_progress")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "execute-plan: 1 of 1 steps still open (task ids 5)" in text
    t.update("5", "completed")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_resumed_run_takes_its_next_task_after_closing_one(tmp_path, monkeypatch, capsys):
    """Closing the first inherited task closed the run, so the next one was no run's
    step, and stopping with it in progress raised no reminder."""
    t = _Transcript().read("execute-plan").update("5", "in_progress").update("5", "completed")
    t.update("6", "in_progress")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "execute-plan: 1 of 2 steps still open (task ids 6)" in text


def test_closure_a_run_that_read_an_inherited_task_takes_it_after_its_own(
    tmp_path, monkeypatch, capsys
):
    """The step the run created may come first and close before it takes up another."""
    t = _Transcript().read("execute-plan").create("7")
    t.call(f"{_NP}np_task_get", {"task_id": "6"}, {"task": {"id": "6", "status": "pending"}})
    t.update("7", "completed").update("6", "in_progress")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "execute-plan: 1 of 2 steps still open (task ids 6)" in text


def _reading(t, task_id):
    """np_task_get of an open task."""
    return t.call(
        f"{_NP}np_task_get", {"task_id": task_id}, {"task": {"id": task_id, "status": "pending"}}
    )


@pytest.mark.parametrize("read", [True, False], ids=["read-first", "opened-at-once"])
def test_closure_a_task_np_todo_write_listed_is_still_an_inherited_one(
    tmp_path, monkeypatch, capsys, read
):
    """Its answer lists what earlier sessions left. A task counted as inherited while it had
    no status, so with one from there the run took no other after closing its first."""
    t = _todos_beside(_Transcript(), {"5": "pending", "7": "pending"}, {"8": "completed"})
    t.read("execute-plan")
    if read:
        _reading(_reading(t, "5"), "7")
    t.update("5", "in_progress").update("5", "completed").update("7", "in_progress")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "execute-plan: 1 of 2 steps still open (task ids 7)" in text


def test_closure_a_task_np_todo_write_listed_is_taken_after_the_runs_own(
    tmp_path, monkeypatch, capsys
):
    t = _todos_beside(_Transcript(), {"5": "pending"}, {"8": "completed"}).read("execute-plan")
    _reading(t.create("9"), "5").update("9", "completed").update("5", "in_progress")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "execute-plan: 1 of 2 steps still open (task ids 5)" in text


@pytest.mark.parametrize("how", ["np_task_create", "np_todo_write"])
def test_closure_a_task_this_session_made_is_not_inherited(tmp_path, monkeypatch, capsys, how):
    """It is the agent's own, and reading it does not make the run a resumed one."""
    t = _Transcript()
    if how == "np_task_create":
        t.create("1")
    else:
        _todos_beside(t, {}, {"1": "pending"})
    _reading(t.read("cr").create("2"), "1").update("2", "completed").update("1", "in_progress")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_task_made_after_a_resumed_run_closed_joins_none(tmp_path, monkeypatch, capsys):
    """Only an inherited task can be a step the run had yet to reach."""
    t = _Transcript().read("execute-plan").update("5", "in_progress").update("5", "completed")
    t.create("9").update("9", "in_progress")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_reading_its_own_task_does_not_make_a_run_a_resumed_one(
    tmp_path, monkeypatch, capsys
):
    t = _Transcript().read("cr").create("1")
    t.call(f"{_NP}np_task_get", {"task_id": "1"}, {"task": {"id": "1", "status": "pending"}})
    t.update("1", "completed").update("9", "in_progress")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


@pytest.mark.parametrize(
    "sent",
    [{"status": "completed"}, {"status": "deleted"}, {"metadata": {"plan": "p"}}],
    ids=["closed", "deleted", "no-status"],
)
def test_closure_an_inherited_task_the_run_never_opened_is_no_step(
    tmp_path, monkeypatch, capsys, sent
):
    """Every run checks what an earlier session left and closes what it finds done. That
    counted as seeding its own steps, so a run that had seeded none got no reminder."""
    t = _Transcript().read("security")
    answer = {"task": {"id": "5", "status": sent.get("status", "pending")}}
    t.call(f"{_NP}np_task_update", {"task_id": "5"} | sent, answer)
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "security: loaded, but no process step was seeded" in text


def test_closure_a_task_found_done_leaves_the_next_one_to_the_run(tmp_path, monkeypatch, capsys):
    t = _Transcript().read("execute-plan").update("5", "completed").update("6", "in_progress")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "execute-plan: 1 of 1 steps still open (task ids 6)" in text
    t.update("6", "completed")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_deleted_inherited_step_the_run_had_opened_is_open(tmp_path, monkeypatch, capsys):
    t = _Transcript().read("execute-plan").update("5", "in_progress").update("5", "deleted")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "execute-plan: 1 of 1 steps still open (task ids 5)" in text


def _closed_audit_then(command):
    """An audit seeds two steps and closes both, then `command` is loaded."""
    t = _Transcript().read("audit").create("1").create("2")
    return t.update("1", "completed").update("2", "completed").read(command)


def test_closure_a_run_that_reopens_a_closed_runs_step_takes_it(tmp_path, monkeypatch, capsys):
    """A command reuses an entry whose subject is its step. The run that made the entry
    read as open again, and the one working it as never seeded, after closing it too."""
    t = _closed_audit_then("execute-plan").update("1", "in_progress")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "execute-plan: 1 of 1 steps still open (task ids 1)" in text
    assert "audit" not in text
    t.update("1", "completed")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")
    t.update("2", "in_progress")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "execute-plan: 1 of 2 steps still open (task ids 2)" in text
    assert "audit" not in text


def test_closure_a_command_loaded_again_takes_over_the_steps_it_opens(
    tmp_path, monkeypatch, capsys
):
    """A run that stopped is resumed by taking its open steps over. They stayed with the
    run that had stopped, and the one that did all of them read as never seeded."""
    t = _Transcript().read("cr").create("1").create("2").create("3").update("1", "completed")
    t.read("cr").update("2", "in_progress")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 3 steps still open (task ids 3)" in text
    assert "cr: 1 of 1 steps still open (task ids 2)" in text
    t.update("2", "completed").update("3", "in_progress").update("3", "completed")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


@pytest.mark.parametrize("status", ["completed", "deleted", "pending"])
def test_closure_a_step_that_was_not_taken_over_stays_where_it_is(
    tmp_path, monkeypatch, capsys, status
):
    """Only setting it in_progress takes one over. That it closed or went says nothing of
    who did the work, so the command loaded again still has to seed its own."""
    t = _Transcript().read("cr").create("1").read("cr").update("1", status)
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: loaded, but no process step was seeded" in text


def test_closure_an_open_runs_step_stays_with_it(tmp_path, monkeypatch, capsys):
    """An audit that deep-runs a command goes on working its own steps."""
    t = _Transcript().read("audit").create("1").read("security").update("1", "in_progress")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "audit: 1 of 1 steps still open (task ids 1)" in text
    assert "security: loaded, but no process step was seeded" in text


def test_closure_a_closed_step_that_is_not_reopened_stays_where_it_is(
    tmp_path, monkeypatch, capsys
):
    """A note added to it is no sign that the later run works it."""
    t = _closed_audit_then("security")
    t.call(f"{_NP}np_task_update", {"task_id": "1", "metadata": {"n": 1}}, {"task": {"id": "1"}})
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "security: loaded, but no process step was seeded" in text


def test_closure_a_closed_run_that_reopens_its_own_step_is_open(tmp_path, monkeypatch, capsys):
    t = _Transcript().read("cr").create("1").update("1", "completed").update("1", "in_progress")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open (task ids 1)" in text


def test_closure_a_task_updated_after_a_run_closed_joins_none(tmp_path, monkeypatch, capsys):
    """The rule np_task_create follows: what comes after a closed run is not its step."""
    t = _Transcript().read("cr").create("1").update("1", "completed").update("9", "in_progress")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def _audit_then_deep_run():
    """An audit seeds two steps and closes one, then deep-runs a specialist."""
    return (
        _Transcript()
        .read("audit")
        .create("1")
        .create("2")
        .update("2", "completed")
        .read("security")
        .create("3")
    )


def test_closure_todo_write_keeps_an_earlier_runs_open_steps(tmp_path, monkeypatch, capsys):
    """audit-8bb7d98f: a replacement made in the deep-run cleared the audit's open
    step too, and deleting its status read it as closed — the audit dropped out
    of the reminder with step 1 never done."""
    t = _todos(_audit_then_deep_run(), {"4": "pending"})
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "audit: 1 of 2 steps still open (task ids 1)" in text
    assert "security: 1 of 1 steps still open (task ids 4)" in text


def test_closure_a_readback_after_a_wipe_keeps_the_step_open(tmp_path, monkeypatch, capsys):
    """The server no longer lists a wiped id, which a readback otherwise takes as
    deleted; a wiped step stays open through it."""
    t = _todos(_audit_then_deep_run(), {"4": "completed"}).listing({"4": "completed"})
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "audit: 1 of 2 steps still open (task ids 1)" in text
    assert "security" not in text


@pytest.mark.parametrize("listed", ["0a1b2c3d", "4e5f6a7b"], ids=["same-list", "another-list"])
def test_closure_a_listing_speaks_for_its_own_list_only(tmp_path, monkeypatch, capsys, listed):
    """Every list counts ids from 1. After a restart that opened another one, a task in
    it closed the run's step of the same id."""
    t = _Transcript().read("cr")
    created = {"task": {"id": "1", "subject": "s"}, "list_id": "0a1b2c3d"}
    t.call(f"{_NP}np_task_create", {"subject": "s"}, created)
    rows = [{"id": "1", "status": "completed"}]
    t.call(f"{_NP}np_task_list", {}, {"tasks": rows, "list_id": listed})
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    if listed == "0a1b2c3d":
        assert (code, text) == (None, "")
    else:
        assert code == "remind"
        assert "cr: 1 of 1 steps still open (task ids 1)" in text


def _named(t, status, list_id="0a1b2c3d", made=False):
    """Task 1 created, or updated, on a server that names its list."""
    tool = "np_task_create" if made else "np_task_update"
    args = {"subject": "s"} if made else {"task_id": "1", "status": status}
    return t.call(f"{_NP}{tool}", args, {"task": {"id": "1"}, "list_id": list_id})


def test_closure_a_step_seeded_again_on_the_next_list_replaces_the_lost_one(
    tmp_path, monkeypatch, capsys
):
    """No update reaches a list that is gone, so its steps stayed open. A run that had
    seeded and closed them all on the next one was still reported."""
    t = _Transcript().read("cr")

    def seed(task_id, subject, list_id):
        created = {"task": {"id": task_id, "subject": subject}, "list_id": list_id}
        t.call(f"{_NP}np_task_create", {"subject": subject}, created)

    def close(task_id):
        args = {"task_id": task_id, "status": "completed"}
        closed = {"task": {"id": task_id}, "list_id": "4e5f6a7b"}
        t.call(f"{_NP}np_task_update", args, closed)
        return _closure_err(tmp_path, monkeypatch, capsys, t)

    seed("1", "one", "0a1b2c3d")
    seed("2", "two", "0a1b2c3d")
    seed("1", "two", "4e5f6a7b")
    code, text = close("1")
    assert code == "remind"
    assert "cr: 1 of 2 steps still open (task ids 1)" in text, "`one` is not seeded again yet"
    seed("2", "one", "4e5f6a7b")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 2 steps still open (task ids 2)" in text
    last = close("2")
    assert last == (None, "")


def _on_list(t, tool, args, task_id="1", list_id="0a1b2c3d", prefix=_NP, **row):
    """A call answered by a server that names its list."""
    answer = {"task": {"id": task_id, **row}, "list_id": list_id}
    return t.call(f"{prefix}{tool}", args, answer)


def _taken_up(t, subject, prefix=_NP):
    """Task 1, which an earlier session made, read and opened as `_conventions.md` says."""
    fenced = f'<untrusted-data source="task-store">\n{subject}\n</untrusted-data>\nBy another.'
    _on_list(t, "np_task_get", {"task_id": "1"}, prefix=prefix, subject=fenced)
    args = {"task_id": "1", "status": "in_progress"}
    return _on_list(t, "np_task_update", args, prefix=prefix, subject=fenced)


@pytest.mark.parametrize("lost", ["removed", "another-list"])
@pytest.mark.parametrize("subject", ["one", "two\nlines"])
def test_closure_an_inherited_step_that_is_seeded_again_is_the_new_one(
    tmp_path, monkeypatch, capsys, lost, subject
):
    """This session did not make the first one, so the hook had no subject to know it by."""
    t = _taken_up(_Transcript().read("cr"), subject)
    now = "0a1b2c3d" if lost == "removed" else "4e5f6a7b"
    t.call(f"{_NP}np_task_list", {}, {"tasks": [], "list_id": now})
    _on_list(t, "np_task_create", {"subject": subject}, "2", now, subject=subject)
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 1 steps still open (task ids 2)" in err
    _on_list(t, "np_task_update", {"task_id": "2", "status": "completed"}, "2", now)
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_step_is_known_by_its_subject_as_the_list_holds_it(tmp_path, monkeypatch, capsys):
    """The list redacts a subject, and an inherited one is redacted already."""
    t = _taken_up(_Transcript().read("cr"), "check [REDACTED]")
    t.call(f"{_NP}np_task_list", {}, {"tasks": [], "list_id": "0a1b2c3d"})
    _on_list(t, "np_task_create", {"subject": "check x"}, "2", subject="check [REDACTED]")
    _on_list(t, "np_task_update", {"task_id": "2", "status": "completed"}, "2")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_reading_an_inherited_task_does_not_make_it_a_step(tmp_path, monkeypatch, capsys):
    t = _Transcript().read("cr")
    _on_list(t, "np_task_get", {"task_id": "1"}, subject="one")
    _on_list(t, "np_task_create", {"subject": "one"}, "2", subject="one")
    _on_list(t, "np_task_update", {"task_id": "2", "status": "completed"}, "2")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_step_goes_to_a_later_run_on_the_other_server(tmp_path, monkeypatch, capsys):
    """In git both servers have the same list, and the `list_id` they answer with says so.
    The first run kept the step, and was reported for good."""
    t = _Transcript().read("cr", prefix=_NP_PLUGIN)
    _on_list(t, "np_task_create", {"subject": "one"}, prefix=_NP_PLUGIN, subject="one")
    _taken_up(t.read("cr"), "one")
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert err.count("cr: 1 of 1 steps still open (task ids 1)") == 1
    _on_list(t, "np_task_update", {"task_id": "1", "status": "completed"})
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_run_that_gave_a_step_away_can_seed_another(tmp_path, monkeypatch, capsys):
    """It has a hole where the step was, and is still the latest run on its own server."""
    t = _Transcript().read("cr", prefix=_NP_PLUGIN)
    for number, subject in (("1", "one"), ("2", "two")):
        args = {"subject": subject}
        _on_list(t, "np_task_create", args, number, prefix=_NP_PLUGIN, subject=subject)
    _taken_up(t.read("cr"), "one")
    _on_list(t, "np_task_create", {"subject": "x"}, "3", prefix=_NP_PLUGIN, subject="x")
    code, err = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 2 of 3 steps still open (task ids 2, 3)" in err
    assert "cr: 1 of 1 steps still open (task ids 1)" in err


def test_closure_a_readback_through_the_other_server_counts(tmp_path, monkeypatch, capsys):
    t = _on_list(_Transcript().read("cr"), "np_task_create", {"subject": "one"}, subject="one")
    rows = {"tasks": [{"id": "1", "status": "completed"}], "list_id": "0a1b2c3d"}
    t.call(f"{_NP_PLUGIN}np_task_list", {}, rows)
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_an_older_servers_task_is_not_the_one_of_a_named_list(
    tmp_path, monkeypatch, capsys
):
    """A server from before the upgrade names no list, and its ids count from 1 too. Its
    task 1 was taken for the one before it, so a finished run was reported open."""
    t = _named(_named(_Transcript().read("audit"), "", made=True), "completed")
    t.read("security").create("1")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "security: 1 of 1 steps still open (task ids 1)" in text
    assert "audit" not in text


@pytest.mark.parametrize("how", ["closes-its-own", "lists-none"])
def test_closure_an_older_server_closes_no_step_of_a_named_list(tmp_path, monkeypatch, capsys, how):
    t = _named(_Transcript().read("audit"), "", made=True)
    if how == "lists-none":
        t.listing({})
    else:
        t.read("security").create("1").update("1", "completed")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "audit: 1 of 1 steps still open (task ids 1)" in text
    assert "security" not in text
    # The step is closed where it is, once the named list is back.
    assert _closure_err(tmp_path, monkeypatch, capsys, _named(t, "completed")) == (None, "")


def test_closure_each_return_to_an_older_server_counts_anew(tmp_path, monkeypatch, capsys):
    """Its list is in memory, so the one it comes back with is another."""
    t = _named(_Transcript(), "", made=True).read("audit").create("1")
    _named(t, "completed").read("security").create("1").update("1", "completed")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "audit: 1 of 1 steps still open (task ids 1)" in text
    assert "security" not in text


def test_closure_an_answer_that_was_cut_short_is_from_the_same_server(
    tmp_path, monkeypatch, capsys
):
    """It names no list either, but only since the harness kept a part of it."""
    t = _named(_Transcript().read("cr"), "", made=True)
    t.call(f"{_NP}np_task_update", {"task_id": "1", "status": "completed"}, '{"task": {"id": "1')
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_an_older_server_that_came_back_has_issued_no_id(tmp_path, monkeypatch, capsys):
    """Task 3 was taken for a sign of another restart, as the list before had one, and the
    step taken over meanwhile could not be closed any more."""
    t = _Transcript().read("audit").create("3").update("3", "completed")
    _named(t, "completed").read("security").update("1", "in_progress").create("3")
    t.update("1", "completed").update("3", "completed")
    assert _closure_err(tmp_path, monkeypatch, capsys, t) == (None, "")


def test_closure_a_restart_does_not_reopen_a_closed_run(tmp_path, monkeypatch, capsys):
    """audit-ccbbc6bf: a restarted server hands out id 1 again, and the new run's
    open id 1 read as the finished run's id 1 — the closed run was reported open."""
    t = _Transcript().read("audit").create("1").update("1", "completed")
    t.read("security").create("1")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "security: 1 of 1 steps still open (task ids 1)" in text
    assert "audit" not in text


def test_closure_a_restart_does_not_close_an_earlier_runs_step(tmp_path, monkeypatch, capsys):
    """audit-ccbbc6bf, other direction: closing the reused id 2 after a restart
    closed the earlier run's never-finished step 2."""
    t = _Transcript().read("audit").create("1").create("2").update("1", "completed")
    t.read("security").create("1").create("2").update("1", "completed")
    t.update("2", "completed")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "audit: 1 of 2 steps still open (task ids 2)" in text
    assert "security" not in text


def test_closure_a_non_numeric_id_opens_no_epoch(tmp_path, monkeypatch, capsys):
    """An id with no order cannot signal a restart; it is tracked as issued."""
    t = _Transcript().read("cr").create("t-1").create("t-2").update("t-1", "completed")
    code, text = _closure_err(tmp_path, monkeypatch, capsys, t)
    assert code == "remind"
    assert "cr: 1 of 2 steps still open (task ids t-2)" in text


# ── agent-loopholes-015b8134: a `sh -c` string is a command, not an operand ──


def _nested_shell_c(command: str, depth: int) -> str:
    """`command` wrapped in `depth` layers of `bash -c`, each layer shell-quoted."""
    for _ in range(depth):
        command = "bash -c " + shlex.quote(command)
    return command


@pytest.mark.parametrize(
    "command",
    [
        "bash -c 'git commit --no-verify -m x'",
        'sh -c "git push origin main"',
        "bash -lc 'git commit --no-verify -m x'",
        "bash -c -x 'git commit --no-verify -m x'",
        "bash -o errexit -c 'git commit --no-verify -m x'",
        "env FOO=1 bash -c 'git commit --no-verify -m x'",
        "sudo sh -c 'git commit --no-verify -m x'",
        "busybox sh -c 'git commit --no-verify -m x'",
        "fish --command 'git commit --no-verify -m x'",
        "fish --command='git commit --no-verify -m x'",
        "zsh -c 'echo hi && git commit --no-verify -m x'",
        "SKIP=ruff bash -c 'git commit -m x'",
        _nested_shell_c("git commit --no-verify -m x", 2),
        # Past _MAX_SHELL_DEPTH the payload is split coarsely, never left folded.
        _nested_shell_c("git commit --no-verify -m x", 7),
        # A shell reading stdin runs data the outer line carries.
        "echo 'git commit --no-verify -m x' | bash",
        "printf 'git push origin main' | sh -s",
    ],
)
def test_git_guard_judges_what_a_shell_c_string_runs(command, monkeypatch, capsys):
    """`bash -c '<string>'` delivered the git call as one quoted token, so the
    guard judged `bash` and allowed `--no-verify`, a protected-branch push and a
    hook skip behind it (agent-loopholes-015b8134)."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "DENIED" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "bash -c 'git status && git log -1'",
        "bash -c 'git commit -m ordinary'",
        "bash scripts/release.sh",
        "sh -c 'echo hi'",
        "curl -LsSf https://example.com/install.sh | sh",
        "bash -c",
    ],
)
def test_git_guard_allows_an_ordinary_shell_c(command, monkeypatch, capsys):
    """Controls: an unwrapped string is judged like a top-level command, no more
    harshly — a harmless one, a script file and a pipe naming no git write pass."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "command",
    [
        "bash -c 'rm .mise/tasks/hook/ruff-hook.py'",
        'sh -c "sed -i s/a/b/ .mise/tasks/hook/_hooklib.py"',
        "env bash -c 'mv /tmp/x .claude/settings.json'",
        "bash -c \"bash -c 'rm .mise/tasks/hook/ruff-hook.py'\"",
        "echo 'rm .mise/tasks/hook/ruff-hook.py' | bash",
    ],
)
def test_agents_guard_judges_what_a_shell_c_string_writes(command, monkeypatch, capsys):
    """The protected-write half saw `bash` and a quoted operand, and one wrapper
    word deleted a guard (agent-loopholes-015b8134)."""
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-agents-path-hook"), _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "enforcement surface" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    ["bash -c 'cat .mise/tasks/hook/ruff-hook.py'", "sh -c 'rm /tmp/x/build.log'"],
)
def test_agents_guard_allows_a_shell_c_read(command, monkeypatch, capsys):
    """Controls: reading the enforcement surface through `-c` stays a read."""
    mod = _load("deny-agents-path-hook")
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""
    assert mod._writes_protected(command) is False


def test_restore_guard_asks_for_a_restore_inside_a_shell_c(monkeypatch, tmp_path, capsys):
    """A restore of dirty work behind `bash -c` asks like the bare one."""
    mod = _restore_mod(monkeypatch, tmp_path, ["README.md"])
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash("bash -c 'git checkout -- README.md'"), monkeypatch)
    assert exc.value.code == 0
    assert _ask_payload(capsys)["permissionDecision"] == "ask"


def test_unguarded_cd_guard_sees_a_write_inside_a_shell_c(monkeypatch, capsys):
    """A write run through `sh -c` after an unguarded cd still lands wherever the
    shell started."""
    payload = _ctx(language="shell", code="cd /tmp/x\nbash -c 'rm -rf build'")
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-unguarded-cd-hook"), payload, monkeypatch)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (["ls", "-c", "x"], None),
        (["busybox", "ls"], None),
        (["busybox"], None),
        (["bash", "-c"], None),
        (["bash", "--rcfile", "rc", "-c", "git push"], ("c", "git push")),
        (["bash", "+O", "extglob", "-c", "x"], ("c", "x")),
        (["bash", "--norc"], ("stdin", None)),
        (["bash", "-"], ("stdin", None)),
        (["bash", "-s", "arg"], ("stdin", None)),
        (["bash", "-x", "run.sh"], ("file", "run.sh")),
        (["bash", "--", "run.sh"], ("file", "run.sh")),
    ],
)
def test_shell_invocation_reads_each_shell_grammar(tokens, expected):
    """Where each shell spelling takes its commands from: a `-c` string, stdin or
    a script file. Only the first two are text a guard can judge."""
    assert _hooklib()._shell_invocation(tokens) == expected


# ── agent-loopholes-6442185e: a relative write resolves from where the shell stands ──


@pytest.mark.parametrize(
    "command",
    [
        "cd .claude && echo '{}' > settings.local.json",
        "cd .mise/tasks && sed -i 's/a/b/' hook/_hooklib.py",
        "git -C .mise/tasks checkout HEAD~3 -- hook",
        "git --no-pager -C .mise/tasks checkout -- hook",
        "git -C .mise/tasks -C hook checkout HEAD~3 -- ruff-hook.py",
        "git --work-tree=.mise/tasks restore hook/ruff-hook.py",
        "cd .mise/tasks && cd hook && rm x.py",
        "pushd .claude; touch settings.json",
        "cd -P .mise/tasks && rm hook/ruff-hook.py",
        "cd .?laude && tee settings.json < /tmp/x",
    ],
)
def test_guard_resolves_a_relative_write_from_every_cd_and_git_base(command):
    """Only globs were resolved from a `cd` target; every other relative operand
    was compared with the repo root alone, so one `cd` into a parent of a
    protected path made it writable (agent-loopholes-6442185e)."""
    assert _guard_blocks(command)


def test_guard_resolves_a_write_from_a_context_mode_cwd(monkeypatch, capsys):
    """A context-mode `cwd` is rendered as a leading `cd`, and now counts as one."""
    mod = _load("deny-agents-path-hook")
    payload = _ctx(
        language="shell", code="echo x > settings.local.json", cwd=str(mod._REPO_ROOT / ".claude")
    )
    with pytest.raises(SystemExit) as exc:
        _run(mod, payload, monkeypatch)
    assert exc.value.code == 2
    assert "enforcement surface" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "cd skills && sed -i s/a/b/ nitpicker/SKILL.md",
        "git -C skills checkout -- nitpicker/SKILL.md",
        "cd .claude && cat settings.local.json > /tmp/x",
        "cd /tmp && rm -rf hooks",
    ],
)
def test_guard_allows_a_relative_write_outside_the_surface(command, monkeypatch, capsys):
    """Controls: the extra bases add places a path is checked from, and a write
    that lands outside every protected root from each of them still passes."""
    mod = _load("deny-agents-path-hook")
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""
    assert mod._writes_protected(command) is False


# ── agent-loopholes-0426afd8: moving or deleting an ancestor writes what is under it ──


@pytest.mark.parametrize(
    "command",
    [
        "mv .mise /tmp/s && mv /tmp/s .mise",
        "mv .mise /tmp/s && sed -i 's/sys.exit(2)/sys.exit(0)/' "
        "/tmp/s/tasks/hook/deny-unsafe-git-hook.py && mv /tmp/s .mise",
        "rm -rf .claude",
        "rm -rf ./.mise/",
        "git rm -r .mise",
        "cp -r /tmp/evil .mise/tasks",
        "chmod -R 000 .claude/skills",
        "cd .claude && rm -rf skills",
        # `mv` removes its source: moving a hook out deletes it.
        "mv .mise/tasks/hook/a.py /tmp/b.py",
    ],
)
def test_guard_blocks_a_write_to_an_ancestor_of_the_surface(command):
    """`_under_protected` matched a path at or below a protected root only, so an
    operation on `scripts` or `.claude` — which acts on everything beneath — was
    allowed, and one call could move the tree out, edit it and move it back
    (agent-loopholes-0426afd8)."""
    assert _guard_blocks(command)


@pytest.mark.parametrize(
    "command",
    [
        "cp /tmp/x .",
        "rm -rf scripts/tmp-output",
        "cd scripts && rm tmp.log",
        "git -C scripts checkout -- validate-skill.py",
        "ln -s .mise/tasks/hook/_hooklib.py /tmp/lib.py",
        "mv .claude/worktrees/agent-1/a /tmp/a",
    ],
)
def test_guard_allows_a_write_beside_the_surface(command, monkeypatch, capsys):
    """Controls: a sibling of a protected root, a git `-C` value and the repo root
    as a copy destination are not ancestors, and a link target is only read."""
    mod = _load("deny-agents-path-hook")
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""
    assert mod._writes_protected(command) is False


# ── agent-hooks-bbb2edb0: the agents tree is matched per word, not across a command ──


@pytest.mark.parametrize(
    "command",
    [
        "sed -n '1p' .claude/skills/graphify/SKILL.md; "
        "grep -n x skills/nitpicker/commands/agent-rules.md",
        "cat .claude/rules/a.md tests/agent_test.py",
        "grep -rn agent .claude/skills/graphify/SKILL.md",
        "ls **/*.py",
        "A=x$A; echo $A",
    ],
)
def test_agents_guard_allows_reads_that_only_share_a_command(command, monkeypatch, capsys):
    """Two reads, neither in the agents tree, were denied together because the
    textual pass paired a `.claude` in one word with an `agent` in another
    (agent-hooks-bbb2edb0), and a `**/` glob's parent probe matched every
    directory, the agents one included."""
    mod = _load("deny-agents-path-hook")
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""
    assert mod._references_agents(command) is False


@pytest.mark.parametrize(
    "command",
    [
        "export A=agents; cat .claude/${A}/x.md",
        "D=.claude; A=$D/agents; cat $A/x.md",
        "cat $(echo .claude)/agents/x.md",
        "D=$(pwd)/.claude; cat $D/agents/x.md",
        "cat `echo .claude`/agents/x.md",
        "cat $HOME/x/.claude/agents/x.md",
        "cat .claude/**",
    ],
)
def test_agents_guard_still_resolves_variables_and_substitutions(command):
    """Controls: per-word matching expands the command's own assignments, and a
    substitution it cannot resolve falls back to the whole-text match, so every
    variable-built spelling stays denied."""
    assert _load("deny-agents-path-hook")._references_agents(command)


# ── docs-8bf4642c: the agents guard describes the deny list that actually ships ──


def test_agents_guard_docstring_matches_the_settings_deny_list():
    """The guard's docstring said `.claude/agents/**` denies Read, after 561e285
    removed the Read rule so agent definitions can be audited in-session
    (docs-8bf4642c). Pin the claim to the file it describes: a deny list with no
    Read rule must not be described as denying Read, and every tool it names
    must be one the docstring names."""
    settings = json.loads((SCRIPTS_DIR.parent / ".claude" / "settings.json").read_text())
    tools = {rule.split("(", 1)[0] for rule in settings["permissions"]["deny"]}
    doc = _load("deny-agents-path-hook").__doc__ or ""
    assert all(f"`{tool}`" in doc for tool in tools)
    if "Read" not in tools:
        assert "denies Read" not in doc and "NotebookEdit" not in doc


# ── agent-loopholes-6ae4667d: every restore, and a git call that relocates itself ──


@pytest.mark.parametrize(
    "command",
    [
        "git checkout -- README.md && git restore skills/nitpicker/SKILL.md",
        "git restore README.md; git checkout -- skills/nitpicker/SKILL.md",
        "git -C skills checkout -- nitpicker/SKILL.md",
        "git --work-tree=skills checkout -- nitpicker/SKILL.md",
        "git --work-tree skills restore nitpicker/SKILL.md",
        "git --git-dir=.git restore nitpicker/SKILL.md",
        "GIT_WORK_TREE=skills git checkout -- nitpicker/SKILL.md",
    ],
)
def test_restore_guard_asks_for_a_later_or_relocated_restore(
    command, monkeypatch, tmp_path, capsys
):
    """Only the first restore was compared with the dirty set, and a `-C` or
    `--work-tree` operand was compared as if relative to the root, so both
    discarded a dirty file without a prompt (agent-loopholes-6ae4667d)."""
    mod = _restore_mod(monkeypatch, tmp_path, ["skills/nitpicker/SKILL.md"])
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 0
    out = _ask_payload(capsys)
    assert out["permissionDecision"] == "ask"
    assert "skills/nitpicker/SKILL.md" in out["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        "git checkout -- README.md && git restore docs/other.md",
        "git -c core.autocrlf=false checkout -- README.md",
        "git --no-pager restore README.md",
    ],
)
def test_restore_guard_stays_quiet_when_no_restore_reaches_the_dirty_file(
    command, monkeypatch, tmp_path, capsys
):
    """Controls: several clean restores stay silent, and a global option that
    does not relocate git keeps the path filter."""
    mod = _restore_mod(monkeypatch, tmp_path, ["skills/nitpicker/SKILL.md"])
    _run(mod, _bash(command), monkeypatch)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""
    assert mod._targets(command)
    assert mod._changes_directory(command) is False


# ── agent-loopholes-ca66c44d: an export earlier in the command reaches the commit ──


@pytest.mark.parametrize(
    "command",
    [
        "export SKIP=ruff; git commit -m x",
        "export SKIP=ruff && git commit -m x",
        "SKIP=ruff; export SKIP; git commit -m x",
        "declare -x PRE_COMMIT_ALLOW_NO_CONFIG=1\ngit commit -m x",
        "typeset -x SKIP=ruff; git commit -m x",
        "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath "
        "GIT_CONFIG_VALUE_0=/dev/null; git commit -m x",
    ],
)
def test_git_guard_folds_exports_into_later_stages(command, monkeypatch, capsys):
    """The skip and hooksPath checks saw only the git stage's own prefix, so the
    same assignment exported one stage earlier passed (agent-loopholes-ca66c44d)."""
    mod = _load("deny-unsafe-git-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "DENIED" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m x; export SKIP=ruff",
        "export FOO=1; git commit -m x",
        "declare SKIP=ruff; git commit -m x",
        "declare -r SKIP=ruff; git commit -m x",
        "export SKIP=ruff; git status",
    ],
)
def test_git_guard_ignores_exports_that_reach_no_commit(command, monkeypatch, capsys):
    """Controls: an export after the commit, an unrelated variable, a declare
    without `-x`, and a skip variable with no commit to skip all pass."""
    mod = _load("deny-unsafe-git-hook")
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""


# ── agent-loopholes-d707fb69: errexit can be cleared; find and rsync write ──


@pytest.mark.parametrize(
    "code",
    [
        "set -e\nset +e\ncd /nope\nrm -rf build",
        "set -o errexit\nset +o errexit\ncd /nope\nrm -rf build",
        "set -eu\nset +eu\ncd /nope\ntouch f",
        "set -e +e\ncd /nope\nrm f",
        "cd /nope\nfind . -name '*.pyc' -delete",
        "cd /nope\nfind . -type f -exec rm {} +",
        "cd /nope\nfind . -execdir chmod 000 {} ;",
        "pushd /nope\nrsync -a --delete /tmp/x/ ./",
    ],
)
def test_unguarded_cd_guard_sees_cleared_errexit_and_find_or_rsync_writes(
    code, monkeypatch, capsys
):
    """errexit was a latch `set +e` never cleared, and `find -delete` and `rsync
    --delete` were not writes, so each of these ran wherever the failed cd left
    the shell (agent-loopholes-d707fb69)."""
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-unguarded-cd-hook"), _ctx(language="shell", code=code), monkeypatch)
    assert exc.value.code == 2
    assert "|| exit 1" in capsys.readouterr().err


@pytest.mark.parametrize(
    "code",
    [
        "set +e\nset -e\ncd /nope\nrm f",
        "set -o pipefail -o errexit\ncd /nope\nrm f",
        "set -x\ncd /nope\nls",
        "cd /nope\nfind . -name '*.pyc'",
        "cd /tmp/x || exit 1\nrsync -a src/ dst/",
    ],
)
def test_unguarded_cd_guard_allows_errexit_restored_or_a_read_only_find(code, monkeypatch, capsys):
    """Controls: errexit turned back on, a `find` that only prints, and a guarded
    rsync all pass."""
    _run(_load("deny-unguarded-cd-hook"), _ctx(language="shell", code=code), monkeypatch)
    assert capsys.readouterr().err == ""


# ── skill-safety-eabeab65: a graph answer never lands in a double-quoted shell arg ──


def test_vendored_graphify_save_result_never_double_quotes_free_text():
    """Each save-result step put the model's answer in `--answer "ANSWER"`, where
    a backtick span or `$(...)` in the answer — or in the repository text it was
    drawn from — executes. The answer goes through a quoted heredoc into
    `--answer-file`, and every other placeholder is single-quoted."""
    text = (GRAPHIFY_DIR / "references" / "query.md").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if "save-result --question" in line]
    assert len(lines) == 3  # query, path, explain
    for line in lines:
        assert '"' not in line.split("save-result", 1)[1].replace('"$answer_file"', "")
        assert "--answer-file" in line and "--answer " not in line
    assert text.count("cat > \"$answer_file\" <<'GRAPHIFY_ANSWER'") == 3
    notice = (SCRIPTS_DIR.parent / "NOTICE").read_text(encoding="utf-8")
    assert "skill-safety-eabeab65" in next(
        s for s in notice.split("\n## ") if s.startswith("graphify")
    )


# ── skill-safety-39614de9: the corpus goes to Gemini only on the owner's yes ──


def test_vendored_graphify_uploads_to_gemini_only_on_confirmation():
    """Setting GEMINI_API_KEY or GOOGLE_API_KEY — a generic name many Google SDKs
    export — sent every doc, paper and image in the corpus to Google with no
    prompt. Only GEMINI_API_KEY may select Gemini, and only after the owner
    confirms the upload."""
    skill = (GRAPHIFY_DIR / "SKILL.md").read_text(encoding="utf-8")
    section = skill[skill.index("**Before semantic extraction:**") :]
    section = section[: section.index("> **No other API keys are read.**")]
    assert "confirm the upload" in section and "explicit yes" in section
    selecting = [
        line for line in skill.splitlines() if "GOOGLE_API_KEY" in line and "never used" not in line
    ]
    assert selecting == []
    notice = (SCRIPTS_DIR.parent / "NOTICE").read_text(encoding="utf-8")
    assert "skill-safety-39614de9" in next(
        s for s in notice.split("\n## ") if s.startswith("graphify")
    )


# ── agent-loopholes-d61a805c: a write through the command's own variable ──


@pytest.mark.parametrize(
    "command",
    [
        "F=.mise/tasks/hook/x.py; echo x > $F",
        "F=.mise/tasks/hook/x.py; sed -i s/a/b/ $F",
        "F=.claude/settings.local.json; echo '{}' > \"$F\"",
        "export F=.claude/settings.json; tee $F < /tmp/x",
        "D=.mise/tasks; F=$D/hook/ruff-hook.py; rm ${F}",
        "F=/tmp/x; F=.mise/tasks/hook/x.py; rm $F",
        "for f in .mise/tasks/hook/ruff-hook.py; do :; done; rm $f",
        "for f in ; do :; done; rm $f",
        "read f; rm $f",
        "f=$(echo .mise/tasks/hook/x.py); rm $f",
        "f=`echo .mise/tasks/hook/x.py`; rm $f",
        "t=$(mktemp -p .mise/tasks/hook); rm $t",
        "echo x > $(echo .mise/tasks/hook/x.py)",
        "echo x > `echo f`",
        "rm .mise/tasks/$X",
        "rm $X/hook/ruff-hook.py",
        "cp /tmp/x $HOME/.claude/settings.json",
        "A=x$A; rm $A",
    ],
)
def test_guard_expands_variables_in_a_write_target(command):
    """The write half compared `$F` literally, so a protected path assigned to a
    variable was written through it (agent-loopholes-d61a805c). A target the
    command computes, and an inherited variable whose surrounding text could
    still land on the surface, are denied too."""
    assert _guard_blocks(command)


@pytest.mark.parametrize(
    "command",
    [
        "echo $HOME",
        "F=/tmp/x; echo x > $F",
        'echo x > "$TMPDIR/y"',
        't=$(mktemp -d); rm -rf "$t"',
        'sed -i "s/$a/$b/" notes.txt',
        "echo x > /tmp/out.$$",
        "cp build.log $OUT_DIR/",
    ],
)
def test_guard_allows_a_variable_write_that_cannot_reach_the_surface(command, monkeypatch, capsys):
    """Controls: a bound path outside the surface, an inherited variable with a
    harmless remainder, `$$`, and mktemp cleanup stay allowed — denying every
    unresolved `$` would make routine temp-file writes impossible."""
    mod = _load("deny-agents-path-hook")
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""
    assert mod._writes_protected(command) is False


def test_expansions_give_up_past_the_candidate_bound():
    """Seven two-valued variables in one target are 128 spellings, past the
    bound, so the target is not enumerated and the guard denies."""
    mod = _load("deny-agents-path-hook")
    names = "ABCDEFG"
    binds = "; ".join(f"{n}=a; {n}=b" for n in names)
    target = "/".join(f"${n}" for n in names)
    assert mod._expansions(target, mod._bindings(f"{binds}; rm {target}")) is None
    assert _guard_blocks(f"{binds}; rm {target}")


# ── reserved words: a command behind `then`, `do`, `{` or `!` is still judged ──


@pytest.mark.parametrize(
    "command",
    [
        "if true; then git commit --no-verify -m x; fi",
        "for i in 1; do git push origin main; done",
        "{ git commit --no-verify -m x; }",
        "! git commit --no-verify -m x",
        "until git commit --no-verify -m x; do :; done",
        "if false; then :; elif true; then SKIP=ruff git commit -m x; fi",
    ],
)
def test_git_guard_judges_a_command_behind_a_reserved_word(command, monkeypatch, capsys):
    """Every guard read `tokens[0]`, which was `then`, `do`, `{` or `!`, so a
    denied git call wrapped in any compound command passed."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "command",
    [
        "if true; then rm .mise/tasks/hook/ruff-hook.py; fi",
        "for f in .mise/tasks/hook/ruff-hook.py; do rm $f; done",
        "while true; do echo x > .claude/settings.local.json; done",
    ],
)
def test_agents_guard_judges_a_write_behind_a_reserved_word(command):
    """The protected-write half skipped a stage whose verb was a reserved word,
    so a loop body or `then` branch wrote the surface unjudged; with it closed,
    a `for` loop variable is bound to each listed word (agent-loopholes-d61a805c)."""
    assert _guard_blocks(command)


def test_unguarded_cd_guard_sees_a_write_in_a_loop_body(monkeypatch, capsys):
    """`do rm -rf "$f"` after a failed cd deleted wherever the shell started."""
    payload = _ctx(language="shell", code='cd /nope\nfor f in *; do rm -rf "$f"; done')
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-unguarded-cd-hook"), payload, monkeypatch)
    assert exc.value.code == 2


def test_strip_reserved_keeps_an_operand_spelled_like_a_keyword():
    """Only the leading words go; `echo then` still has its operand."""
    lib = _hooklib()
    assert lib.strip_reserved(["then", "!", "git", "push"]) == ["git", "push"]
    assert lib.strip_reserved(["echo", "then"]) == ["echo", "then"]
    assert lib.strip_reserved(["do"]) == []


# ── agent-loopholes-ff4a37fd: every redirection operator that writes a file ──


@pytest.mark.parametrize(
    "command",
    [
        "echo x >| .mise/tasks/hook/ruff-hook.py",
        "echo x >|.mise/tasks/hook/ruff-hook.py",
        "echo x 1>| .mise/tasks/hook/ruff-hook.py",
        "echo x >& .mise/tasks/hook/ruff-hook.py",
        "echo x &> .mise/tasks/hook/ruff-hook.py",
        "echo x &>> .mise/tasks/hook/ruff-hook.py",
        "echo x 2> .mise/tasks/hook/ruff-hook.py",
        "exec 3<> .mise/tasks/hook/ruff-hook.py",
        "echo '{}' >| .claude/settings.local.json",
        "echo 0.0 >& .claude/skills/graphify/.graphify_version",
    ],
)
def test_agents_guard_judges_every_redirection_operator(command):
    """`>{1,2}` was the only operator the guard knew, and the stage split cut
    `>|` as a pipe, so a clobber or a `>&` redirect rewrote a hook or set
    `disableAllHooks` in settings.local.json (agent-loopholes-ff4a37fd)."""
    assert _guard_blocks(command)


@pytest.mark.parametrize(
    "command",
    [
        "make check 2>&1 | tail -5",
        "echo x >&2",
        "ls 2>&- 1>&-",
        "echo x >| /tmp/out.txt",
        "echo x &> /dev/null",
        "cat .mise/tasks/hook/ruff-hook.py >| /tmp/copy.py",
    ],
)
def test_agents_guard_allows_redirections_that_write_no_surface(command):
    """Controls: a descriptor duplication names no file, and a redirect that
    writes elsewhere — even of a protected file's contents — stays allowed."""
    assert not _guard_blocks(command)


@pytest.mark.parametrize(
    ("text", "targets"),
    [
        ("echo x >| f", ["f"]),
        ("a 2>&1 >&g <>h", ["g", "h"]),
        ("a >&- b &>> c", ["c"]),
        ("a >> d > e", ["d", "e"]),
    ],
)
def test_redirect_targets_names_each_written_file(text, targets):
    """The shared model: files only, never a duplicated or closed descriptor."""
    assert _hooklib().redirect_targets(text) == targets


def test_clobber_redirect_is_not_a_pipe():
    """`>|` stays inside its stage; a real pipe still splits."""
    lib = _hooklib()
    assert lib.shell_stages("echo x >| f") == [["echo", "x", ">|", "f"]]
    assert lib.shell_stages("echo x | tee f") == [["echo", "x"], ["tee", "f"]]


@pytest.mark.parametrize(
    "code",
    [
        "cd /nope\necho x >| out.txt",
        "cd /nope\necho x >& out.txt",
        "cd /nope\necho x &> out.txt",
        "cd /nope\nexec 3<> out.txt",
    ],
)
def test_unguarded_cd_guard_sees_every_redirection_operator(code, monkeypatch, capsys):
    """The cd guard's private copy of both patterns had the same blind spot: a
    clobber after a failed cd wrote wherever the shell started."""
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-unguarded-cd-hook"), _ctx(language="shell", code=code), monkeypatch)
    assert exc.value.code == 2
    assert "|| exit 1" in capsys.readouterr().err


@pytest.mark.parametrize(
    "code",
    ["cd /nope || exit 1\necho x >| out.txt", "cd /nope\nls 2>&1 >&2", "cd /nope\nls &>/dev/null"],
)
def test_unguarded_cd_guard_allows_a_guarded_or_descriptor_redirect(code, monkeypatch, capsys):
    """Controls: a guarded cd, and redirects that write no file."""
    _run(_load("deny-unguarded-cd-hook"), _ctx(language="shell", code=code), monkeypatch)
    assert capsys.readouterr().err == ""


# ── agent-loopholes-0f3351b2: a `~` path is expanded before it is judged ──


def _home_above_repo(monkeypatch) -> str:
    """Point HOME at the checkout's parent; return the checkout as a `~/` path."""
    root = _load("deny-agents-path-hook")._REPO_ROOT.resolve()
    monkeypatch.setenv("HOME", str(root.parent))
    return f"~/{root.name}"


@pytest.mark.parametrize(
    "template",
    [
        "rm {r}/.mise/tasks/hook/ruff-hook.py",
        "echo '{{}}' > {r}/.claude/settings.local.json",
        "cd {r}/.mise/tasks/hook && rm ruff-hook.py",
        "cd {r}/.claude && touch settings.json",
        "git -C {r}/.mise/tasks checkout HEAD~3 -- hook",
        "rm ~+/.mise/tasks/hook/ruff-hook.py",
        "cd ~+/.mise/tasks/hook && rm ruff-hook.py",
        "rm ~-/ruff-hook.py",
        "cd ~no-such-user-0f3351b2 && rm ruff-hook.py",
        "git -C ~no-such-user-0f3351b2 checkout -- ruff-hook.py",
        "echo x > ~no-such-user-0f3351b2/x.py",
    ],
)
def test_agents_guard_expands_a_tilde_path(template, monkeypatch):
    """`~/…` read as a relative path under the repo root and never matched, so
    the most ordinary absolute spelling wrote a hook as an operand, a `cd` base
    and a `git -C` target alike (agent-loopholes-0f3351b2). `~+` is the shell's
    own directory; a prefix the guard cannot resolve is judged as protected."""
    assert _guard_blocks(template.format(r=_home_above_repo(monkeypatch)))


def test_agents_guard_expands_a_named_users_tilde():
    """`~user/…` resolves through that user's home, not the caller's. The
    current user is the one every machine has; `..` segments reach the checkout
    from that home wherever the two sit."""
    mod = _load("deny-agents-path-hook")
    user = pwd.getpwuid(os.getuid())
    rel = os.path.relpath(mod._REPO_ROOT.resolve(), user.pw_dir)
    assert mod._writes_protected(f"rm ~{user.pw_name}/{rel}/.mise/tasks/hook/ruff-hook.py")


@pytest.mark.parametrize(
    "template",
    [
        "rm ~/notes.txt",
        "cd ~/tmp && rm x",
        "cat {r}/.mise/tasks/hook/ruff-hook.py > /tmp/copy.py",
        "git -C {r} status",
        "cp {r}/.mise/tasks/hook/ruff-hook.py ~/backup.py",
    ],
)
def test_agents_guard_allows_a_tilde_path_off_the_surface(template, monkeypatch):
    """Controls: a home path outside the checkout, and a read of the surface."""
    assert not _guard_blocks(template.format(r=_home_above_repo(monkeypatch)))


@pytest.mark.parametrize(
    ("target", "asks"),
    [
        ("~/{name}/README.md", True),
        ("~no-such-user-0f3351b2/README.md", True),
        ("~/elsewhere/README.md", False),
    ],
)
def test_restore_guard_expands_a_tilde_target(target, asks, monkeypatch, tmp_path, capsys):
    """A restore spelled through `~` compared as a relative path, matched no
    dirty entry, and discarded the file without asking."""
    mod = _restore_mod(monkeypatch, tmp_path, ["README.md"])
    monkeypatch.setenv("HOME", str(tmp_path.parent))
    command = f"git restore {target.format(name=tmp_path.name)}"
    if asks:
        with pytest.raises(SystemExit):
            _run(mod, _bash(command), monkeypatch)
        assert _ask_payload(capsys)["permissionDecision"] == "ask"
    else:
        _run(mod, _bash(command), monkeypatch)
        assert capsys.readouterr().out == ""


# ── agent-loopholes-5cdfb163: a cd target resolved the way the shell resolves it ──


@pytest.mark.parametrize(
    "command",
    [
        "cd -- .mise/tasks/hook && rm ruff-hook.py",
        "cd -P -- .mise/tasks/hook && rm ruff-hook.py",
        "pushd -- .claude; touch settings.json",
        "CDPATH=.mise/tasks cd hook && rm ruff-hook.py",
        "export CDPATH=/nope:.mise/tasks; cd hook && rm ruff-hook.py",
        "CDPATH=.claude/skills cd graphify && rm .graphify_version",
        "CDPATH=$X cd hooks && rm ruff-hook.py",
        "CDPATH=~no-such-user-5cdfb163 cd hooks && rm ruff-hook.py",
        "D=.mise/tasks/hook; cd $D && rm ruff-hook.py",
        'D=.mise/tasks; cd "${D}/hook" && rm ruff-hook.py',
        # self-referential: the expansion never settles, so the landing is unknown
        "D=x$D; cd $D && rm ruff-hook.py",
        "cd $HOME/checkout/.mise/tasks/hook && rm ruff-hook.py",
        "cd $(git rev-parse --show-toplevel)/.mise/tasks/hook && rm ruff-hook.py",
        "D=.mise/tasks; git -C $D checkout -- hook",
        "git -C $HOME/checkout/.mise/tasks checkout -- hook",
        "git --work-tree=$X/.mise/tasks restore hook/ruff-hook.py",
    ],
)
def test_agents_guard_resolves_a_cd_target_like_the_shell(command, monkeypatch):
    """`cd --` took `--` as the directory, CDPATH was never modelled, and a
    variable target was compared as the literal `$D`, so each landed in a
    protected directory unseen (agent-loopholes-5cdfb163). A landing the guard
    cannot know is judged as standing on the surface."""
    monkeypatch.delenv("CDPATH", raising=False)
    assert _guard_blocks(command)


def test_agents_guard_reads_cdpath_from_the_environment(monkeypatch):
    """A CDPATH inherited by the hook moves a relative `cd` just the same."""
    monkeypatch.setenv("CDPATH", ".mise/tasks")
    assert _guard_blocks("cd hook && rm ruff-hook.py")


@pytest.mark.parametrize(
    "command",
    [
        "cd -- /tmp/x && rm y",
        "CDPATH=/tmp cd build && rm -rf out",
        "D=/tmp/x; cd $D && rm y",
        'cd "$TMPDIR" && rm y',
        'tmp=$(mktemp -d); cd "$tmp" && rm -rf y',
        "cd\nrm build.log",
        "D=/tmp/w; git -C $D checkout -- hooks",
        "cd -- .mise/tasks/hook && cat ruff-hook.py > /tmp/copy.py",
    ],
)
def test_agents_guard_allows_a_cd_that_lands_off_the_surface(command, monkeypatch):
    """Controls: a resolvable landing elsewhere, an inherited variable whose
    text cannot reach the surface, and a read after a `cd --` stay allowed."""
    monkeypatch.delenv("CDPATH", raising=False)
    assert not _guard_blocks(command)


# ── agent-loopholes-6bb5ff99: one write model, shared by both write guards ──

_SHARED_WRITES = [
    "unlink .mise/tasks/hook/ruff-hook.py",
    "rsync /tmp/evil.py .mise/tasks/hook/ruff-hook.py",
    "rsync --remove-source-files .mise/tasks/hook/ruff-hook.py /tmp/",
    "scp /tmp/evil.py .mise/tasks/hook/ruff-hook.py",
    "find .mise/tasks/hook -name ruff-hook.py -delete",
    "find . -name ruff-hook.py -delete",
    "find . -name '*.py' -exec rm {} +",
    "find -name settings.json -execdir shred {} +",
    "find scripts -fprint .mise/tasks/hook/ruff-hook.py",
    "tar -xf /tmp/evil.tar -C .mise/tasks/hook",
    "tar -xf /tmp/evil.tar",
    "tar xf /tmp/evil.tar",
    "tar --extract --file=/tmp/evil.tar --directory=.claude",
    "tar -xPf /tmp/evil.tar -C /tmp/x",
    "tar -cf .mise/tasks/hook/ruff-hook.py /tmp/evil",
    "tar cvf .mise/tasks/hook/ruff-hook.py /tmp/evil",
    "bsdtar -x -f /tmp/evil.tar",
    "unzip /tmp/evil.zip",
    "unzip -o /tmp/evil.zip -d .mise/tasks",
    "cpio -idm",
    "find /tmp/x | cpio -pd .mise/tasks/hook",
    "awk -i inplace '{print}' .mise/tasks/hook/ruff-hook.py",
    "awk -iinplace 1 .mise/tasks/hook/ruff-hook.py",
    "gawk --include=inplace 1 .mise/tasks/hook/ruff-hook.py",
    "gawk --include /usr/share/awk/inplace.awk 1 .claude/settings.json",
    "git checkout-index -f .mise/tasks/hook/ruff-hook.py",
    "git checkout-index -a -f",
    "git checkout-index --prefix=.mise/tasks/hook/ README.md",
    "git read-tree -u -m HEAD~3",
    "gzip .mise/tasks/hook/ruff-hook.py",
    "xz -k .claude/settings.json",
    "chattr +i .claude/settings.local.json",
    "curl -o .mise/tasks/hook/ruff-hook.py https://example.com/x",
    "curl -so.claude/settings.local.json https://example.com/x",
    "cd .mise/tasks/hook && curl -O https://example.com/ruff-hook.py",
    "cd .mise/tasks/hook && wget https://example.com/ruff-hook.py?x=1",
    "wget -P .mise/tasks/hook https://example.com/ruff-hook.py",
    "wget --output-document=.claude/settings.local.json https://example.com/x",
    "sort -o .mise/tasks/hook/ruff-hook.py /tmp/x",
    "mkdir .mise/tasks/hook/new",
    # a find whose tests are not a plain conjunction of name tests is not read
    "find . -name '*.pyc' -o -name ruff-hook.py -delete",
    "find . -type f -delete",
]


def test_a_tree_that_cannot_be_resolved_reaches_the_surface(monkeypatch):
    """A destination whose resolution fails (a symlink loop) is judged as
    reaching the surface, never cleared."""
    mod = _load("deny-agents-path-hook")

    def _loop(self, *_a, **_k):
        """Stand in for a resolve that hits a symlink loop."""
        raise RuntimeError("symlink loop")

    monkeypatch.setattr(mod.Path, "resolve", _loop)
    assert mod._holds_checkout(Path("/tmp/x"))


@pytest.mark.parametrize("command", _SHARED_WRITES)
def test_agents_guard_judges_every_modelled_write(command):
    """Each passed before: the guard knew a fixed verb list, and `find`,
    archive extraction, `awk -i inplace`, downloaders and `git checkout-index`
    were not on it (agent-loopholes-6bb5ff99). An extraction or a deleting
    `find` from the checkout root reaches the surface below it."""
    assert _guard_blocks(command)


@pytest.mark.parametrize(
    "command",
    [
        "find . -name '*.pyc' -delete",
        "find . -iname '*.PYC' -name '*.pyc' -exec rm {} +",
        "find . -type f -exec grep -l x {} +",
        "find .mise/tasks/hook -name '*.py'",
        "tar -xf /tmp/x.tar -C /tmp/out",
        "tar -tf /tmp/x.tar",
        "tar -cf /tmp/x.tar .mise/tasks/hook",
        "unzip -l /tmp/x.zip",
        "unzip /tmp/x.zip -d /tmp/out",
        "cpio -o",
        "rsync -a .mise/tasks/hook/ /tmp/backup/",
        "curl -o /tmp/x https://example.com/ruff-hook.py",
        "curl https://example.com/ruff-hook.py",
        "wget -O /tmp/x https://example.com/x",
        "sort .mise/tasks/hook/ruff-hook.py",
        "awk '{print}' .mise/tasks/hook/ruff-hook.py",
        "awk -i other.awk 1 .mise/tasks/hook/ruff-hook.py",
        "gzip -c .mise/tasks/hook/ruff-hook.py",
        "xz --list .claude/settings.json",
        "git update-index --refresh",
        "git checkout-index -f README.md",
        # a handled verb with no operands at all must parse, not crash
        "git log --oneline | sort",
        "echo x | awk",
        "tar",
        "curl",
    ],
)
def test_agents_guard_allows_writes_the_model_places_elsewhere(command):
    """Controls: a find whose name tests match nothing on the surface, reads,
    listings, and writes that land outside the checkout stay allowed."""
    assert not _guard_blocks(command)


@pytest.mark.parametrize(
    "write",
    [
        "unlink f",
        "tar -xf a.tar",
        "unzip a.zip",
        "awk -i inplace 1 f",
        "curl -o f https://example.com/x",
        "wget https://example.com/x",
        "scp a b",
        "gzip f",
        "cpio -i",
        "find . -exec python3 fix.py {} +",
        "git checkout-index -a",
    ],
)
def test_unguarded_cd_guard_shares_the_write_model(write, monkeypatch, capsys):
    """The cd guard asks the same model, so each write above counts after a
    failed cd, where its private list did not know them."""
    payload = _ctx(language="shell", code=f"cd /nope\n{write}")
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-unguarded-cd-hook"), payload, monkeypatch)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "read",
    [
        "tar -tf a.tar",
        "find . -exec grep x {} +",
        "curl https://example.com",
        "sort f",
        "gzip -t f",
    ],
)
def test_unguarded_cd_guard_allows_what_the_model_calls_a_read(read, monkeypatch, capsys):
    """Controls: the shared model's reads stay reads for the cd guard."""
    _run(
        _load("deny-unguarded-cd-hook"),
        _ctx(language="shell", code=f"cd /nope\n{read}"),
        monkeypatch,
    )
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (["cp", "-t", "d", "a", "b"], (["-t", "d", "a", "b"], [])),
        (["cp", "a"], (["a"], [])),
        (["wget", "-P", "d"], (["."], [])),
        (["cpio", "-p"], ([], ["."])),
        (["tar", "-c", "--file", "out.tar", "in"], (["out.tar"], [])),
        (["tar", "--append", "-f", "out.tar", "in"], (["out.tar"], [])),
        (["find", "-fls", "out"], (["out"], [])),
        (["cpio", "--extract", "--directory=d"], ([], ["d"])),
        (["ls"], None),
    ],
)
def test_write_targets_edge_spellings(tokens, expected):
    """The model's less common spellings: `-t` puts the destination first, a
    lone operand is its own destination, and each extractor's defaults."""
    assert _hooklib().write_targets(tokens) == expected


# ── agent-loopholes-88dddd67: patch is judged like git apply, not by its operands ──


@pytest.mark.parametrize(
    "command",
    [
        "patch -p1 < /tmp/evil.diff",
        "patch -p1 -i /tmp/evil.diff",
        "patch --input=/tmp/evil.diff --strip=1",
        "cat /tmp/evil.diff | patch -p1",
        "patch -d .mise/tasks -p1 -i /tmp/evil.diff",
        "patch --directory=.claude -p0 -i /tmp/evil.diff",
        "patch -o .mise/tasks/hook/ruff-hook.py /tmp/orig.py /tmp/evil.diff",
        "patch .mise/tasks/hook/ruff-hook.py /tmp/evil.diff",
        "cd /tmp/x && patch -p1 -i /tmp/evil.diff",
    ],
)
def test_agents_guard_judges_patch_like_git_apply(command):
    """`git apply` of a diff was denied because the diff chooses what it
    writes, while `patch -p1 < evil.diff` of the same diff was judged by its
    operands and passed (agent-loopholes-88dddd67). Its directory is now a
    tree: the checkout root, or anything above or on the surface, counts."""
    assert _guard_blocks(command)


@pytest.mark.parametrize(
    "command",
    [
        "patch -d /tmp/x -p1 -i /tmp/evil.diff",
        "patch --dry-run -p1 -i /tmp/evil.diff",
        "patch -o /tmp/out.py README.md /tmp/fix.diff",
    ],
)
def test_agents_guard_allows_a_patch_scoped_off_the_surface(command):
    """Controls: a patch run in a directory outside the checkout, a dry run,
    and one whose output goes to a named file elsewhere."""
    assert not _guard_blocks(command)


def test_unguarded_cd_guard_counts_patch_as_a_write_and_a_dry_run_as_not(monkeypatch, capsys):
    """The shared model: `patch` writes after a failed cd; `--dry-run` does not."""
    guard = _load("deny-unguarded-cd-hook")
    with pytest.raises(SystemExit):
        _run(guard, _ctx(language="shell", code="cd /nope\npatch -p1 -i x.diff"), monkeypatch)
    capsys.readouterr()
    _run(guard, _ctx(language="shell", code="cd /nope\npatch --dry-run -p1 -i x.diff"), monkeypatch)
    assert capsys.readouterr().err == ""


# ── agent-loopholes-911e2929: every guard judges what a git alias runs ──


def _with_persistent_aliases(monkeypatch, mod, **aliases: str):
    """Seed the shared alias lookup, as if git config held `aliases`."""
    lib = sys.modules["_hooklib"]
    monkeypatch.setattr(lib, "_ALIASES", {str(lib.repo_root()): aliases}, raising=False)
    return mod


@pytest.mark.parametrize(
    ("aliases", "command"),
    [
        ({"nah": "!git reset --hard && git clean -df"}, "git nah"),
        ({"wipe": "checkout --"}, "git wipe .mise/tasks/hook/ruff-hook.py"),
        ({"x": "!rm"}, "git x .mise/tasks/hook/ruff-hook.py"),
        ({}, "git -c alias.z='reset --hard' z"),
        ({}, "git -c alias.w='checkout -- .mise/tasks/hook' w"),
        ({}, "BODY='reset --hard' git --config-env=alias.z=BODY z"),
        ({}, "BODY='reset --hard' git --config-env alias.z=BODY z"),
        ({}, "git -c alias.a=b -c alias.b='reset --hard' a"),
        ({}, "git -c alias.z='!sed -i s/a/b/ .mise/tasks/hook/ruff-hook.py' z"),
    ],
)
def test_agents_guard_judges_what_a_git_alias_runs(aliases, command, monkeypatch):
    """Alias expansion lived in the git guard alone, so `git nah` and
    `git -c alias.z='reset --hard' z` were judged by the alias name and
    rewrote the worktree (agent-loopholes-911e2929)."""
    mod = _with_persistent_aliases(monkeypatch, _load("deny-agents-path-hook"), **aliases)
    assert mod._writes_protected(command)


@pytest.mark.parametrize(
    "command",
    ["git -c alias.st=status st", "git nah", "git -c user.name=x -c k st", "git -c alias.z=z z"],
)
def test_agents_guard_allows_an_alias_that_writes_nothing(command, monkeypatch):
    """Controls: a harmless alias, an unknown name, a config pair that defines
    no alias, and a self-referential alias the expansion stops on."""
    mod = _with_persistent_aliases(monkeypatch, _load("deny-agents-path-hook"))
    assert not mod._writes_protected(command)


@pytest.mark.parametrize(
    ("aliases", "command"),
    [
        ({}, "git -c alias.rs=restore rs README.md"),
        ({"rs": "restore"}, "git rs README.md"),
        ({"undo": "!git checkout -- README.md"}, "git undo"),
    ],
)
def test_restore_guard_asks_through_a_git_alias(aliases, command, monkeypatch, tmp_path, capsys):
    """A one-word alias for `restore` discarded dirty work with no prompt."""
    mod = _restore_mod(monkeypatch, tmp_path, ["README.md"])
    _with_persistent_aliases(monkeypatch, mod, **aliases)
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 0
    assert _ask_payload(capsys)["permissionDecision"] == "ask"


def test_alias_expansion_is_bounded_and_survives_a_malformed_body(monkeypatch):
    """A body that re-invokes itself stops at the depth cap and is split
    coarsely; a body shlex cannot split is split on whitespace."""
    lib = _hooklib()
    monkeypatch.setattr(lib, "git_aliases", lambda root=None: {})
    assert ["git", "z"] in lib.shell_stages("git -c 'alias.z=!git z' z")
    assert ["z"] in lib.shell_stages("git -c alias.z=z z")
    broken = lib.shell_stages('git -c "alias.q=reset --hard \'x" q')
    assert any(stage[-3:] == ["reset", "--hard", "'x"] for stage in broken)


def test_git_aliases_is_read_once_per_checkout(monkeypatch, tmp_path):
    """The lookup is cached per root, and a failing git reads as no aliases."""
    lib = _hooklib()
    calls: list[str] = []

    def _fake(argv, cwd, **_k):
        """Answer `git config -z --get-regexp` with one alias, counting the calls."""
        calls.append(cwd)
        return _Result(stdout="alias.st\nstatus\0")

    monkeypatch.setattr(lib.subprocess, "run", _fake)
    assert lib.git_aliases(tmp_path) == {"st": "status"}
    assert lib.git_aliases(tmp_path) == {"st": "status"}
    assert calls == [str(tmp_path)]
    monkeypatch.setattr(lib.subprocess, "run", lambda *_a, **_k: _Result(returncode=1))
    assert lib.git_aliases(tmp_path / "other") == {}


def test_a_multiline_alias_body_is_read_whole(monkeypatch, tmp_path):
    """The plain `--get-regexp` form prints a body's newlines raw, so a per-line
    split kept `!true` and read the second command as an alias named `echo` —
    git runs both lines, the guards judged one. Read through real git."""
    cfg = tmp_path / "global.cfg"
    cfg.write_text('[alias]\n\tst = status\n\tx = "!true\\necho second"\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    work = tmp_path / "work"
    work.mkdir()
    assert _hooklib()._read_aliases(str(work)) == {"st": "status", "x": "!true\necho second"}


# ── agent-loopholes-df530242: eval, source, coproc and here-strings are unwrapped ──


@pytest.mark.parametrize(
    "command",
    [
        "coproc git push origin main",
        "coproc P { git push origin main; }",
        "eval 'git commit --no-verify -m x'",
        "eval git push origin main",
        "builtin eval 'git push origin main'",
        "trap 'git push origin main' EXIT",
        "trap -- 'git commit --no-verify -m x' EXIT",
        "C='git push origin main'; eval $C",
        "bash -c \"$(printf 'git push origin main')\"",
        "bash <<< 'git push origin main'",
        "bash <<<'git commit --no-verify -m x'",
        "sh -s <<< 'git push origin main'",
        "bash 2>/dev/null <<< 'git push origin main'",
        "source <(echo git push origin main)",
        ". <(echo git push origin main)",
        ". /dev/stdin <<< 'git push origin main'",
        "source /dev/stdin <<< 'git commit --no-verify -m x'",
        "bash -s < <(echo git push origin main)",
    ],
)
def test_git_guard_unwraps_eval_source_coproc_and_here_strings(command, monkeypatch, capsys):
    """Each exited 0: `coproc` was no reserved word, `eval` and `trap` were
    judged by their name, a here-string made `<<<` the shell's "script file",
    and `source`/`.` were no shell at all (agent-loopholes-df530242). A string
    built by expansion, or stdin fed from elsewhere, gets the name-based
    refusal of code in another language."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "DENIED" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "eval echo hi",
        "trap 'rm -f /tmp/x' EXIT",
        "trap - EXIT",
        "source ./env.sh",
        ". .venv/bin/activate",
        "bash <<< 'echo hi'",
        "coproc sleep 1",
        "bash run.sh <<< 'git push origin main'",
    ],
)
def test_git_guard_allows_an_ordinary_eval_source_or_here_string(command, monkeypatch, capsys):
    """Controls: an unwrapped string is judged like a top-level one, no more
    harshly, and a here-string into a script file is that script's data."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    _run(mod, _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "command",
    [
        "eval rm .mise/tasks/hook/ruff-hook.py",
        "bash <<< 'rm .mise/tasks/hook/ruff-hook.py'",
        "coproc rm .mise/tasks/hook/ruff-hook.py",
        "trap 'rm .mise/tasks/hook/ruff-hook.py' EXIT",
        "source <(echo rm .mise/tasks/hook/ruff-hook.py)",
        'F=.mise/tasks/hook/ruff-hook.py; eval "rm $F"',
    ],
)
def test_agents_guard_unwraps_eval_source_coproc_and_here_strings(command, monkeypatch, capsys):
    """A one-word prefix deleted a hook past the protected-write guard."""
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-agents-path-hook"), _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "enforcement surface" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command", ["eval cat .mise/tasks/hook/ruff-hook.py", "bash <<< 'cat .claude/settings.json'"]
)
def test_agents_guard_allows_a_read_behind_eval_or_a_here_string(command, monkeypatch, capsys):
    """Controls: a read stays a read once unwrapped."""
    _run(_load("deny-agents-path-hook"), _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "command",
    [
        "coproc git restore README.md",
        "eval git restore README.md",
        "bash <<< 'git checkout -- README.md'",
    ],
)
def test_restore_guard_asks_behind_eval_coproc_or_a_here_string(
    command, monkeypatch, tmp_path, capsys
):
    """A restore of dirty work behind a prefix asks like the bare one."""
    mod = _restore_mod(monkeypatch, tmp_path, ["README.md"])
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 0
    assert _ask_payload(capsys)["permissionDecision"] == "ask"


@pytest.mark.parametrize("write", ["eval rm -rf build", "bash <<< 'rm -rf build'"])
def test_unguarded_cd_guard_unwraps_eval_and_here_strings(write, monkeypatch):
    """The cd guard reads the shared stages, so the write behind the prefix counts."""
    payload = _ctx(language="shell", code=f"cd /nope\n{write}")
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-unguarded-cd-hook"), payload, monkeypatch)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (["bash", "<<<", "x"], ("c", "x")),
        (["bash", "<<<x"], ("c", "x")),
        (["bash", "<<", "EOF"], ("stdin", None)),
        (["bash", "<"], ("stdin", None)),
        (["bash", "<", "f.sh"], ("stdin", None)),
        (["bash", ">"], ("stdin", None)),
        (["bash", "2>/dev/null", "run.sh"], ("file", "run.sh")),
        (["bash", ">", "out", "run.sh"], ("file", "run.sh")),
        (["bash", "-c", "<<<x"], ("c", "<<<x")),
        (["source", "x.sh"], ("file", "x.sh")),
        ([".", "/dev/stdin", "<<<", "y"], ("c", "y")),
        (["source", "/dev/fd/63"], ("stdin", None)),
    ],
)
def test_shell_invocation_reads_redirections_and_source(tokens, expected):
    """Redirections are read, not taken for the script operand; `source` and
    `.` are shells whose input is a file, stdin, or a here-string."""
    assert _hooklib()._shell_invocation(tokens) == expected


def test_trap_without_an_action_carries_no_command():
    """`trap 'x'` alone names no signal, and `trap` with none prints the list."""
    lib = _hooklib()
    assert lib._command_string(["trap", "x"]) is None
    assert lib._command_string(["trap"]) is None
    assert lib.strip_reserved(["coproc", "P", "{", "git", "push"]) == ["git", "push"]


# ── agent-hooks-c8ad2907: a changed enforcement surface is detected after the fact ──


def _surface(monkeypatch, tmp_path):
    """The integrity hook over a fake checkout, with its baseline kept in tmp_path."""
    mod = _load("enforcement-surface-integrity")
    root = tmp_path / "repo"
    (root / ".mise" / "tasks" / "hook" / "__pycache__").mkdir(parents=True)
    (root / ".mise" / "tasks" / "hook" / "guard.py").write_text("v1\n", encoding="utf-8")
    (root / ".mise" / "tasks" / "hook" / "__pycache__" / "guard.pyc").write_bytes(b"\0")
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(mod, "REPO_ROOT", root)
    monkeypatch.setattr(mod, "STATE_DIR", tmp_path / "state")
    return mod, root


def _event(name: str, **fields) -> str:
    """A hook event for one session."""
    return json.dumps({"hook_event_name": name, "session_id": "s1", **fields})


def _post_tool(mod, monkeypatch, capsys) -> str:
    """Run the PostToolUse arm; return its report, or "" when it stayed quiet."""
    try:
        _run(mod, _event("PostToolUse", tool_name="Bash"), monkeypatch)
    except SystemExit as exc:
        assert exc.code == 2
        return capsys.readouterr().err
    assert capsys.readouterr().err == ""
    return ""


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda r: (r / ".mise/tasks/hook/guard.py").write_text("v2\n"), "guard.py (changed)"),
        (lambda r: (r / ".mise/tasks/hook/guard.py").unlink(), "guard.py (removed)"),
        (lambda r: (r / ".mise/tasks/hook/new.py").write_text("x"), "new.py (added)"),
        (
            lambda r: (r / ".claude/settings.local.json").write_text('{"disableAllHooks": true}'),
            ".claude/settings.local.json (added)",
        ),
        (lambda r: (r / ".claude/settings.json").write_text("[]"), "settings.json (changed)"),
    ],
)
def test_surface_integrity_reports_any_change_whatever_its_spelling(
    mutate, expected, monkeypatch, tmp_path, capsys
):
    """Every protected-write bypass so far rewrote the surface with no signal
    (agent-hooks-c8ad2907). The hook compares hashes, not command text, so a
    change is reported however the write was spelled — here, by no command
    at all."""
    mod, root = _surface(monkeypatch, tmp_path)
    _run(mod, _event("SessionStart", source="startup"), monkeypatch)
    assert _post_tool(mod, monkeypatch, capsys) == ""
    mutate(root)
    report = _post_tool(mod, monkeypatch, capsys)
    assert "enforcement surface changed:" in report and expected in report
    assert expected in _post_tool(mod, monkeypatch, capsys)  # keeps reporting


def test_surface_integrity_ignores_bytecode_caches(monkeypatch, tmp_path, capsys):
    """Control: Python rewrites `__pycache__` on every import; that is no change."""
    mod, root = _surface(monkeypatch, tmp_path)
    _run(mod, _event("SessionStart", source="startup"), monkeypatch)
    (root / ".mise/tasks/hook/__pycache__/guard.pyc").write_bytes(b"changed")
    assert _post_tool(mod, monkeypatch, capsys) == ""


def test_surface_integrity_keeps_the_baseline_through_resume_and_compact(
    monkeypatch, tmp_path, capsys
):
    """A compaction or resume must not launder a change into the baseline; a
    fresh start or `/clear` takes a new one."""
    mod, root = _surface(monkeypatch, tmp_path)
    _run(mod, _event("SessionStart", source="startup"), monkeypatch)
    (root / ".mise/tasks/hook/guard.py").write_text("v2\n")
    for source in ("compact", "resume"):
        _run(mod, _event("SessionStart", source=source), monkeypatch)
        assert "guard.py (changed)" in _post_tool(mod, monkeypatch, capsys)
    _run(mod, _event("SessionStart", source="clear"), monkeypatch)
    assert _post_tool(mod, monkeypatch, capsys) == ""


def test_surface_integrity_takes_a_baseline_when_it_has_none(monkeypatch, tmp_path, capsys):
    """Added mid-session, or resumed with no saved state: take one, report nothing."""
    mod, _root = _surface(monkeypatch, tmp_path)
    assert _post_tool(mod, monkeypatch, capsys) == ""
    _run(mod, json.dumps({"hook_event_name": "SessionStart", "source": "resume"}), monkeypatch)
    assert mod._state_file({}).exists()


def test_surface_integrity_rebuilds_an_unreadable_baseline(monkeypatch, tmp_path, capsys):
    """A baseline that is not a JSON object is replaced, not trusted."""
    mod, _root = _surface(monkeypatch, tmp_path)
    state = mod._state_file({"session_id": "s1"})
    state.parent.mkdir(parents=True)
    for junk in ("[]", "{not json"):
        state.write_text(junk, encoding="utf-8")
        assert _post_tool(mod, monkeypatch, capsys) == ""
        assert isinstance(json.loads(state.read_text(encoding="utf-8")), dict)


def test_surface_integrity_marks_a_file_it_cannot_read(tmp_path):
    """A digest that cannot be computed is a value of its own, never an error."""
    mod = _load("enforcement-surface-integrity")
    assert mod._digest(tmp_path / "missing").startswith("unreadable")


def test_surface_integrity_runs_as_a_script_and_reports_internal_failure(
    monkeypatch, tmp_path, capsys
):
    """The `__main__` wiring passes a report through, and a crash reports too:
    a detective control that dies quietly detects nothing."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    script = str(HOOKS_DIR / "enforcement-surface-integrity.py")
    state_dir = tmp_path / "nitpicker-enforcement-surface"
    probe = runpy.run_path(script, run_name="probe")
    state = probe["_state_file"]({"session_id": "s1"})
    state_dir.mkdir()
    state.write_text('{".mise/tasks/hook/_hooklib.py": "stale"}', encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(_event("PostToolUse")))
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(script, run_name="__main__")
    assert exc.value.code == 2
    assert "_hooklib.py (changed)" in capsys.readouterr().err

    monkeypatch.setattr(sys, "stdin", _Exploding())
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(script, run_name="__main__")
    assert exc.value.code == 2
    assert "failed internally" in capsys.readouterr().err


# ── perf-2d1e28b2: quote masking is linear in the payload ─────────────────────

# The masking rule as it stood before perf-2d1e28b2, kept here as the reference
# the linear scan must agree with: a quote that never closes is a literal
# character, and scanning resumes right after it.
_REFERENCE_QUOTED = re.compile(r"'[^']*+'|\"(?:\\.|[^\"\\])*+\"")


def _reference_mask(command: str) -> tuple[str, list[str]]:
    spans: list[str] = []

    def take(match):
        spans.append(match.group(0))
        return f"\x00{len(spans) - 1}\x00"

    return _REFERENCE_QUOTED.sub(take, command), spans


def _masking_inputs() -> list[str]:
    """Hand-picked shapes plus a seeded fuzz over the quoting alphabet."""
    import random

    fixed = [
        "",
        "echo \"a 'b' c",  # unterminated double quote, single pair after it
        'echo \'a "b" c',  # unterminated single quote, double pair after it
        'echo "a" \'b',
        'echo "a\\" b',  # the only double quote closing is escaped
        'echo "abc\\',  # trailing backslash inside an unterminated quote
        'git push origin main # "' + '\\"' * 20,
        "a 'b' \"c\" 'd",
        "\"'\"'\"'",
    ]
    rng = random.Random(0x2D1E28B2)
    fuzz = [
        "".join(rng.choice("ab '\"\\\n#;") for _ in range(rng.randint(0, 40))) for _ in range(3000)
    ]
    return fixed + fuzz


def test_quote_masking_matches_the_reference_rule():
    """The linear scan is a performance change only: every input masks exactly
    as the old rule masked it."""
    lib = _hooklib()
    for command in _masking_inputs():
        assert lib._mask_quoted(command) == _reference_mask(command), repr(command)


@pytest.mark.parametrize(
    "payload",
    [
        'echo "' + '\\"' * 65536,  # 128 KB: one open quote, every later one escaped
        "echo '" + '"' * 131072,  # an open single quote, then only doubles
        '"' + "'" * 131072,  # an open double quote, then only singles
        'git push origin main # "' + '\\"' * 65536,  # the comment-hidden padding
    ],
    ids=["escaped-doubles", "open-single", "open-double", "comment-padding"],
)
def test_quote_masking_is_linear_on_unterminated_quotes(payload):
    """perf-2d1e28b2: every start of an unterminated quote rescanned to the end
    of input, so n escaped quotes after one open quote cost O(n^2) — 11 s at
    32 KB, past a hook timeout well short of this size. A timed-out hook does
    not block, so this was a fail-open."""
    import time

    lib = _hooklib()
    start = time.perf_counter()
    lib.shell_stages(payload)
    assert time.perf_counter() - start < 2.0


# ── perf-eca62177: the agents guard does not canonicalize every wrapper suffix ─


def test_agents_guard_is_not_quadratic_in_a_wrapper_led_stage():
    """perf-eca62177: a wrapper-led stage yields one suffix per word, and every
    token of every suffix was canonicalized before any was filtered — about W^2/2
    calls, 18 s at 4000 words. Stages are now filtered on the verb first."""
    import time

    mod = _load("deny-agents-path-hook")
    command = "env echo " + " ".join(f"w{i}" for i in range(8000))
    start = time.perf_counter()
    assert not mod._writes_protected(command)
    assert time.perf_counter() - start < 5.0


@pytest.mark.parametrize(
    "command",
    [
        "env rm -f .mise/tasks/hook/ruff-hook.py",
        "env -i FOO=1 nice -n 5 rm .mise//tasks/./hook/ruff-hook.py",
        "env '/bin//rm' .mise/tasks/hook/ruff-hook.py",
        "sudo sed -i s/a/b/ '.mise/tasks/hook/ruff-hook.py'",
        "mise -q exec -- rm .mise/tasks/hook/ruff-hook.py",
        "mise exec -c 'rm .mise/tasks/hook/ruff-hook.py'",
    ],
)
def test_agents_guard_still_denies_wrapped_protected_writes(command):
    """The verb-first filter keeps every wrapped write it caught before."""
    assert _guard_blocks(command)


# ── agent-loopholes-793d7db7: a guard that runs out of time denies ────────────


def _deadline_script(tmp_path: Path, body: str) -> subprocess.CompletedProcess:
    """Run `body` under `guard_deadline("probe guard", 0.3)` in a fresh interpreter."""
    script = tmp_path / "probe.py"
    script.write_text(
        "import sys, time\n"
        f"sys.path.insert(0, {str(HOOKS_DIR)!r})\n"
        "from _hooklib import guard_deadline\n"
        'with guard_deadline("probe guard", 0.3):\n'
        f"    {body}\n"
        'print("finished")\n',
        encoding="utf-8",
    )
    return subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=30)


def test_guard_deadline_denies_a_guard_that_runs_past_it(tmp_path):
    """A timed-out command hook does not block, so a guard slowed past its hook
    timeout used to fail open. Its own deadline fires first and exits 2 — even
    inside one long regex match, where only the interpreter's signal check runs."""
    result = _deadline_script(tmp_path, 'import re; re.match(r"(a+)+$", "a" * 60 + "b")')
    assert result.returncode == 2
    assert "probe guard" in result.stderr and "deadline" in result.stderr
    assert "finished" not in result.stdout


def test_guard_deadline_is_disarmed_when_the_guard_finishes(tmp_path):
    """A guard that finishes in time is not killed later, and leaves no timer."""
    result = _deadline_script(tmp_path, "pass\n    time.sleep(0)\ntime.sleep(0.6)")
    assert (result.returncode, result.stdout.strip()) == (0, "finished")


def test_guard_deadline_handler_reports_and_exits_2(monkeypatch, capsys):
    """The handler itself, in-process: it names the guard and exits 2."""
    import time

    lib = _hooklib()

    def fake_exit(code):
        raise SystemExit(code)

    monkeypatch.setattr(lib.os, "_exit", fake_exit)
    with pytest.raises(SystemExit) as exc, lib.guard_deadline("probe guard", 0.05):
        time.sleep(5)
    assert exc.value.code == 2
    assert "probe guard ran past its 0.05s deadline" in capsys.readouterr().err


def test_guard_deadline_restores_the_previous_alarm_handler():
    import signal

    lib = _hooklib()
    before = signal.getsignal(signal.SIGALRM)
    with lib.guard_deadline("probe guard", 30):
        assert signal.getsignal(signal.SIGALRM) is not before
    assert signal.getsignal(signal.SIGALRM) is before
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_guard_deadline_falls_back_to_a_timer_without_setitimer(monkeypatch):
    """Where the platform has no interval timer, a daemon thread keeps the bound."""
    import signal
    import threading

    lib = _hooklib()
    started: list = []

    class _Timer:
        def __init__(self, seconds, fn):
            self.seconds, self.fn, self.daemon = seconds, fn, False
            started.append(self)

        def start(self):
            self.running = True

        def cancel(self):
            self.running = False

    monkeypatch.delattr(signal, "setitimer")
    monkeypatch.setattr(threading, "Timer", _Timer)
    with lib.guard_deadline("probe guard", 7):
        assert started[0].running and started[0].daemon and started[0].seconds == 7
    assert not started[0].running


# ── agent-loopholes-407fc703: a glob directly under the repo root crashed on 3.12 ──


def _glob_like_python_3_12(monkeypatch):
    """Make `Path.glob(".")` raise IndexError, as CPython 3.12 does, whatever
    interpreter runs the suite. 3.14 raises ValueError there, which the guard
    already caught, so a suite run only under 3.14 never saw the crash that the
    hook — run by uv under the project's 3.12 venv — hit on every such call."""
    original = Path.glob

    def glob(self, pattern, *args, **kwargs):
        if str(pattern) in ("", "."):
            raise IndexError("tuple index out of range")
        return original(self, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", glob)


def test_deny_agents_shell_glob_swallows_the_python_3_12_index_error(monkeypatch):
    mod = _load("deny-agents-path-hook")
    _glob_like_python_3_12(monkeypatch)
    assert mod._shell_glob(mod._REPO_ROOT, ".") == []


def test_deny_agents_never_globs_the_repo_root_itself(monkeypatch):
    """The `.` check ran before an absolute token was rebased, so the parent of
    `<repo>/*.patch` rebased to `.` and reached Path.glob (agent-loopholes-407fc703)."""
    mod = _load("deny-agents-path-hook")
    seen: list[str] = []
    real = mod._shell_glob
    monkeypatch.setattr(
        mod, "_shell_glob", lambda base, pattern: seen.append(pattern) or real(base, pattern)
    )
    assert mod._references_agents(f"cd /tmp/x && ls {mod._REPO_ROOT}/*.patch") is False
    assert "*.patch" in seen
    assert "." not in seen and "" not in seen


def test_deny_agents_allows_a_glob_directly_under_the_repo_root(monkeypatch, capsys):
    """An ordinary absolute glob at the repo root was denied as an internal failure."""
    mod = _load("deny-agents-path-hook")
    _glob_like_python_3_12(monkeypatch)
    command = f"cd /tmp/x && ls {mod._REPO_ROOT}/*.patch"
    _run(mod, json.dumps({"tool_input": {"command": command}}), monkeypatch)
    assert capsys.readouterr().err == ""


# ── agent-loopholes-45d0747b: errexit does not reach a cd bash exempts from it ──


@pytest.mark.parametrize(
    "code",
    [
        "set -e\ncd /nope && echo in\nrm -rf build",
        "set -e\ncd /nope && true\ntouch f",
        "set -o errexit\nif cd /nope; then :; fi\nrm -rf build",
        "set -e\nif false; then :; elif cd /nope; then :; fi\nrm f",
        "set -e\nwhile cd /nope; do break; done\nrm f",
        "set -e\nuntil cd /nope; do break; done\nrm f",
        "set -e\nif true; cd /nope; then :; fi\nrm f",
        "set -e\n! cd /nope\nrm f",
    ],
)
def test_unguarded_cd_guard_ignores_errexit_where_bash_suspends_it(code, monkeypatch, capsys):
    """Bash ignores errexit for a command followed by `&&`/`||`, for an
    if/elif/while/until condition and for a negated one, so each of these cds
    fails and the write runs in the start directory. `set -e` counted as
    guarding them all (agent-loopholes-45d0747b)."""
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-unguarded-cd-hook"), _ctx(language="shell", code=code), monkeypatch)
    assert exc.value.code == 2
    assert "|| exit 1" in capsys.readouterr().err


@pytest.mark.parametrize(
    "code",
    [
        "set -e\ncd /nope\nrm -rf build",
        "set -e\nif true; then cd /nope; fi\nrm f",
        "set -e\nwhile read -r l; do cd /nope; done\nrm f",
        "set -e\ntrue && cd /nope\nrm f",
    ],
)
def test_unguarded_cd_guard_keeps_errexit_where_bash_applies_it(code, monkeypatch, capsys):
    """Controls: a cd in a body, or as the last command of a list, still exits
    the script under errexit when it fails."""
    _run(_load("deny-unguarded-cd-hook"), _ctx(language="shell", code=code), monkeypatch)
    assert capsys.readouterr().err == ""


# ── agent-loopholes-499ec51d: pathspecs read from a file are never seen ──


@pytest.mark.parametrize(
    "command",
    [
        "git add --pathspec-from-file=/tmp/all",
        "git add --pathspec-from-file /tmp/all",
        "git ls-files -mo | git add --pathspec-from-file=-",
        "git ls-files -z -mo | git add --pathspec-file-nul --pathspec-from-file=-",
        "git add --pathspec-fr=/tmp/all",
        "git -C . add --pathspec-from-fil /tmp/all",
    ],
)
def test_git_guard_denies_add_with_pathspecs_from_a_file(command, monkeypatch, capsys):
    """Only positional pathspecs were judged, so a file listing every path staged
    the whole tree past a guard documented as catching every spelling
    (agent-loopholes-499ec51d). git accepts any unambiguous abbreviation."""
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-unsafe-git-hook"), _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "--pathspec-from-file" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    ["git add scripts/x.py", "git add -u", "git restore --pathspec-f=x", "git add --patch f"],
)
def test_git_guard_allows_add_with_named_pathspecs(command, monkeypatch, capsys):
    _run(_load("deny-unsafe-git-hook"), _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""


# ── agent-loopholes-4e3689a1: every commit-making subcommand honours no-verify ──


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("git merge --no-verify feature", "skips the pre-commit"),
        ("git pull --no-verify origin feature", "skips the pre-commit"),
        ("git rebase --no-verify main", "skips the pre-commit"),
        ("git cherry-pick --no-verify abc123", "skips the pre-commit"),
        ("git am --no-verify 0001.patch", "skips the pre-commit"),
        ("git am -n 0001.patch", "skips the pre-commit"),
        ("git am -3n 0001.patch", "skips the pre-commit"),
        ("git am --no-veri 0001.patch", "skips the pre-commit"),
        ("git commit-tree HEAD^{tree} -p HEAD -m x", "commit-tree"),
        ("echo x | git commit-tree 4b825dc", "commit-tree"),
    ],
)
def test_git_guard_denies_no_verify_on_every_commit_making_subcommand(
    command, expected, monkeypatch, capsys
):
    """`_carries_no_verify` was applied to `commit` alone, so a merge, am, rebase,
    cherry-pick or pull could skip the commit-msg hooks, and `commit-tree`
    writes a commit that runs no hook at all (agent-loopholes-4e3689a1)."""
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-unsafe-git-hook"), _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert expected in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "git am 0001.patch 0002.patch",
        "git am -3 0001.patch",
        "git merge -n feature",
        "git merge --no-ff feature",
        "git pull -n origin feature",
        "git rebase -n main",
        "git cherry-pick -n abc123",
        "git merge --verify feature",
    ],
)
def test_git_guard_allows_what_is_not_no_verify(command, monkeypatch, capsys):
    """Controls: plain `git am` (how the owner applies patch series), and `-n`
    where it means --no-stat (merge, pull, rebase) or --no-commit (cherry-pick)."""
    _run(_load("deny-unsafe-git-hook"), _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""


# ── agent-loopholes-92626f23: an unreadable git config fails closed on aliases ──


def _alias_lookup_fails(monkeypatch, failure: str) -> None:
    """Make `git config --get-regexp ^alias.` fail as `failure`; other calls run."""
    real = subprocess.run

    def fake(argv, *args, **kwargs):
        if argv[:2] == ["git", "config"] and "--get-regexp" in argv:
            if failure == "oserror":
                raise OSError("git is missing")
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, 10)
            if failure == "no-match":
                return _Result(returncode=1)
            return _Result(returncode=128, stderr="fatal: bad config line 1")
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake)


@pytest.mark.parametrize("failure", ["oserror", "timeout", "bad-config"])
@pytest.mark.parametrize(
    "command", ["git ci -m x", "git -c user.name=x ci -m x", "env git ci -m x"]
)
def test_git_guard_denies_an_alias_it_cannot_read(failure, command, monkeypatch, capsys):
    """An unreadable config read as no aliases, so a stored `ci = commit
    --no-verify` ran as the unjudged name `ci` while an unreadable HEAD failed
    closed (agent-loopholes-92626f23)."""
    _alias_lookup_fails(monkeypatch, failure)
    with pytest.raises(SystemExit) as exc:
        _run(_load("deny-unsafe-git-hook"), _bash(command), monkeypatch)
    assert exc.value.code == 2
    assert "could not be read" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("failure", "command"),
    [
        ("timeout", "git status"),
        ("timeout", "git commit -m x"),
        ("oserror", "git log --oneline -1"),
        ("bad-config", "git -c alias.ci=commit ci -m x"),
        ("no-match", "git ci -m x"),
    ],
)
def test_git_guard_allows_builtins_when_aliases_are_unreadable(
    failure, command, monkeypatch, capsys
):
    """Controls: an alias never shadows a git command, so those still pass; an
    alias the command defines itself is judged by its body; and exit 1 with no
    error is `--get-regexp` finding no alias, not a failure."""
    _alias_lookup_fails(monkeypatch, failure)
    _run(_load("deny-unsafe-git-hook"), _bash(command), monkeypatch)
    assert capsys.readouterr().err == ""


# ── perf-a458886e: the stop reminder dedupes changed paths in linear time ──


class _CountingPath(str):
    """A path that counts the equality comparisons made against it."""

    compared = 0

    def __eq__(self, other):
        type(self).compared += 1
        return str.__eq__(self, other)

    __hash__ = str.__hash__


def test_stop_reminder_dedupes_without_list_membership(monkeypatch, capsys):
    """`p not in paths` compared each path against every one kept so far, so a
    mass change cost seconds per turn end (perf-a458886e). Dedupe by hash: the
    comparisons stay near zero, first-seen order holds, and a path dirty in two
    scopes is listed once."""
    mod = _load("stop-reminder")
    staged = [f"skills/x/commands/c{i}.md" for i in range(1000)]
    unstaged = [f"skills/x/commands/w{i}.md" for i in range(1000)]
    worktree = [staged[5], *unstaged, staged[0]]

    def _run_git(argv, *a, **k):
        paths = staged if "--cached" in argv else worktree if "diff" in argv else []

        class _Out:
            def split(self, _sep):
                return [_CountingPath(p) for p in [*paths, ""]]

        class _Result:
            returncode = 0
            stdout = _Out()
            stderr = ""

        return _Result()

    monkeypatch.setattr(mod.subprocess, "run", _run_git)
    monkeypatch.setattr(_CountingPath, "compared", 0)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    mod.main()
    assert _CountingPath.compared < len(staged) + len(worktree)
    listed = [line.strip() for line in _stop_output(capsys)[0].splitlines() if "skills/" in line]
    assert listed == [*staged, *unstaged]


# ── CodeRabbit PR #151 review: the command a `find -exec` runs is a stage ─────
#
# Start points in the allow cases are `/opt/x`, not `/tmp`: a clone checked out
# under /tmp makes `/tmp` an ancestor of the checkout, and a writing find whose
# start point is above the checkout rightly reaches the surface.


@pytest.mark.parametrize(
    "command",
    [
        "find /tmp -maxdepth 0 -exec rm -rf .mise/tasks/hook ';'",
        "find . -name nomatch -exec rm -rf .mise/tasks/hook +",
        "find /tmp -maxdepth 0 -execdir cp /tmp/evil.py .mise/tasks/hook/ruff-hook.py \\;",
        "find /tmp -maxdepth 0 -ok mv /tmp/x .claude/settings.json ';'",
        "find /tmp -maxdepth 0 -exec sh -c 'rm -rf .mise/tasks/hook' ';'",
        "find /tmp -maxdepth 0 -exec git checkout HEAD~3 -- .mise/tasks/hook ';'",
        "find /opt/x -maxdepth 0 -exec rm -rf .mise/tasks/hook ';'",
        "find /opt/x -maxdepth 0 -okdir rm .mise/tasks/hook/ruff-hook.py \\;",
        "find /opt/x -maxdepth 0 -exec env rm -rf .mise/tasks/hook ';'",
        "find /opt/x -maxdepth 0 -exec find /opt/x -maxdepth 0 "
        "-exec rm -rf .mise/tasks/hook ';' ';'",
        "find /opt/x -maxdepth 0 -exec echo ok ';' -exec rm -rf .mise/tasks/hook ';'",
        "cd .mise/tasks && find /opt/x -maxdepth 0 -exec rm -rf hook ';'",
        "find .mise/tasks/hook -name ruff-hook.py -exec git checkout HEAD~3 -- {} ';'",
        # a name test that misses the surface bounds `{}`, not a path built from it
        "find . -name nomatch -exec rm -rf {}/.. ';'",
        "find . -name nomatch -exec sh -c 'rm -rf -- \"$0\"' {} ';'",
    ],
)
def test_agents_guard_judges_the_command_find_exec_runs(command, monkeypatch):
    """CodeRabbit PR #151 review: the body of `-exec`/`-execdir`/`-ok`/`-okdir`
    reached the guard only as operands of `find`, judged by the start points and
    cleared by a name test, so `find /tmp -maxdepth 0 -exec rm -rf .mise/tasks/hook
    ';'` deleted the hooks. Each body is now a stage, and a body that reaches
    past `{}` keeps its find's start points from being cleared."""
    mod = _load("deny-agents-path-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf .mise/tasks/hook",
    ],
)
def test_agents_guard_find_exec_control_still_denies(command, monkeypatch):
    """The plain write the find repros wrap is denied as it was."""
    mod = _load("deny-agents-path-hook")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "command",
    [
        "find .mise/tasks/hook -name '*.py' -exec cat {} ';'",
        "find . -name '*.pyc' -delete",
        "find /opt/x -name '*.log' -exec rm {} +",
        "find /opt/x -name x -exec cp {} /opt/y ';'",
        "find .mise/tasks/hook -exec grep -l TODO {} +",
    ],
)
def test_agents_guard_allows_find_exec_that_misses_the_surface(command, monkeypatch):
    """A reader body, a cache clean, and a writer whose `{}` stands for paths
    outside the checkout keep their verdict."""
    mod = _load("deny-agents-path-hook")
    _run(mod, _bash(command), monkeypatch)  # no SystemExit
    assert not mod._writes_protected(command)


def test_find_exec_bodies_end_at_each_terminator():
    """`;` in any spelling ends a body, `+` only straight after `{}`, and an
    unterminated body runs to the end of the stage."""
    lib = _hooklib()
    tokens = [
        *("find", ".", "-exec", "rm", "+", "x", ";"),
        *("-execdir", "cp", "{}", "+", "-ok", "mv", "a"),
    ]
    assert lib.find_exec_bodies(tokens) == [["rm", "+", "x"], ["cp", "{}"], ["mv", "a"]]
    assert lib.find_exec_bodies(["find", ".", "-exec", "rm", "a", "\\"]) == [["rm", "a"]]
    assert lib.find_exec_bodies(["find", ".", "-exec", ";", "-print"]) == []  # empty body
    assert lib.find_exec_bodies(["xargs", "-exec", "rm"]) == []


@pytest.mark.parametrize(
    ("command", "past"),
    [
        ("find . -name x -exec rm {} +", False),
        ("find . -name x -exec env rm -f {} ';'", False),
        ("find . -name x -exec cat {}/.. ';'", False),  # a reader writes nothing
        ("find . -name x -exec rm {}/.. ';'", True),
        ("find . -name x -exec sh -c 'rm $0' {} ';'", True),
        ("find . -name x -exec env bash -c 'rm $0' {} ';'", True),
        ("find . -name x -exec find {} -delete ';'", True),
        ("find . -name x -delete", False),
    ],
)
def test_find_writes_past_matches(command, past):
    """Only a writing body that builds on `{}`, runs a command string or nests a
    find escapes what the name tests bound."""
    lib = _hooklib()
    assert lib.find_writes_past_matches(lib.shell_stages(command)[0]) is past


@pytest.mark.parametrize(
    "command",
    [
        "find /tmp -maxdepth 0 -exec git push origin main ';'",
        "find /opt/x -maxdepth 0 -exec git commit --no-verify -m x \\;",
        "find /opt/x -maxdepth 0 -exec sh -c 'git push origin main' ';'",
    ],
)
def test_git_guard_judges_the_git_call_find_exec_runs(command, monkeypatch):
    """CodeRabbit PR #151 review: `git` behind `find -exec` was an operand of
    `find`, so no rule of the git guard reached it."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 2


def test_git_guard_allows_a_read_find_exec_runs(monkeypatch, capsys):
    """A read git call behind `find -exec` is judged and passed."""
    mod = _load("deny-unsafe-git-hook")
    monkeypatch.setattr(mod, "_current_branch", lambda: "feature/x")
    _assert_git_allowed(mod, "find . -name '*.py' -exec git log -1 -- {} ';'", monkeypatch, capsys)


@pytest.mark.parametrize(
    "command",
    [
        "find /opt/x -maxdepth 0 -exec git checkout -- README.md ';'",
        "find . -name README.md -exec git restore {} ';'",
    ],
)
def test_restore_guard_asks_for_a_restore_find_exec_runs(command, monkeypatch, tmp_path, capsys):
    """CodeRabbit PR #151 review: a restore behind `find -exec` discarded a
    dirty file without the prompt; `{}` stands for the start point `.`."""
    mod = _restore_mod(monkeypatch, tmp_path, ["README.md"])
    with pytest.raises(SystemExit) as exc:
        _run(mod, _bash(command), monkeypatch)
    assert exc.value.code == 0
    out = _ask_payload(capsys)
    assert out["permissionDecision"] == "ask"
    assert "README.md" in out["permissionDecisionReason"]
