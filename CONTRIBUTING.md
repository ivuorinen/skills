# Contributing

This repo ships **nitpicker**, a hostile audit toolkit, as one skill plus a
Claude Code plugin. Everything below is enforced by tooling in the repo — none
of it is aspirational.

## Setup

```bash
mise install           # the tools mise.toml pins: node, uv, ruff, pyright, prek, opengrep
uv sync --extra dev    # the dev environment the `uv run --extra dev` tasks use
prek install           # installs both hook types .pre-commit-config.yaml declares
```

`.pre-commit-config.yaml` sets `default_install_hook_types: [pre-commit,
commit-msg]`, so one `prek install` wires the file validators and the
commit-message check. Its local hooks run mise tasks, so committing needs `mise`
on `PATH`. On a clone without the hooks, nothing local runs until CI rejects the
push.

## Before every commit

```bash
mise run check
```

```bash
mise tasks    # every task, with what each one does
```

`mise tasks` lists every task from the description in its own file, so there is
no second list to drift. `.mise/tasks/check` gives the gate: the read-only gates
run in parallel, then the tree-writing ones (`index-check`, `prek`) one at a
time, and every failure is reported in one run. `mise tasks` also lists tasks
`check` never runs. A table transcribed into this file has no gate at all — the
one that used to sit here was missing `ring-deps` and `bench`, both of which
`check` runs. The Claude Code hooks under `.mise/tasks/hook/` are tasks too, but
hidden ones, since Claude Code runs them rather than a person: `mise tasks
--hidden` lists them.

`index-check` and `prek` are the slow ones. The CI `Validate` job is the
authoritative gate — a green `mise run check` locally is the fast path to it,
not a substitute.

## Two script classes

Never mix the runners (`.claude/rules/use-uv-runner.md`):

- **Shipped skill tools** — anything under `skills/*/scripts/`. Standard library
  only, run with plain `python3 <script>`, no `# /// script` block. These
  execute on consumer machines where `uv` cannot be assumed to exist. An entry
  point (a module with a top-level `if __name__ == "__main__":` guard) starts
  with `#!/usr/bin/env python3` and is executable; a library module (no guard)
  carries neither the shebang nor the exec bit. `scripts/check-stdlib-only.py`
  (pre-commit + CI) fails the build on a third-party import or a shebang that
  does not match the module's role, and the pre-commit hooks
  `check-executables-have-shebangs` and `check-shebang-scripts-are-executable`
  keep the exec bit and the shebang together.
- **Internal dev tooling** — `scripts/`, `.mise/tasks/hook/`, `tests/`. Run with
  `uv run --quiet <script>`; new files start with `#!/usr/bin/env -S uv run
  --quiet` and carry a `# /// script` inline metadata block.

## Testing

```bash
mise run test    # the whole pytest suite under tests/
```

`pyproject.toml` runs pytest with coverage on by default (`addopts`) and sets
`fail_under = 100`, so a run over part of the suite reports its tests passing
and then exits 1 on the coverage total. Pass `--no-cov` for a scoped run:

```bash
uv run --extra dev pytest tests/test_md_fences.py -q --no-cov
```

Run `mise run test` without `--no-cov` before pushing; CI holds the 100% gate.

## Code style

```bash
mise run lint      # ruff check over scripts/, tests/ and skills/
mise run format    # ruff format over the same trees
```

The pre-commit hooks run `ruff-check` and `ruff-format` on every commit, so a
formatting change the hook makes leaves the commit to be retried with the
rewritten file staged.

## License

The repository is MIT-licensed (`LICENSE`). A contribution is accepted under
that license. Third-party material and its terms are recorded in `NOTICE`.

## Commit messages

Conventional Commits; release-please derives the version bump:

| Prefix                                | Effect                           |
| ------------------------------------- | -------------------------------- |
| `feat:`                               | Minor bump — new command/feature |
| `fix:`                                | Patch bump — bug or improvement  |
| `feat!:` / `BREAKING CHANGE:` footer  | Major bump                       |
| `chore:`, `docs:`, `refactor:`, `ci:` | No bump                          |

A docs-only or `.claude/rules/`-only change is `docs:` or `chore:`, never
`feat:` — it ships no new capability and must not bump the minor version.

Merging to `main` opens a release-please Release PR; merging that PR creates the
tag and GitHub Release.

## Pull requests

The repository merges by squash only, and the squash commit takes the **PR
title** as its subject. That title is the commit release-please reads on
`main`, so it is the release input — the prefixes of the commits on the branch
are not.

Title the PR with the highest-impact type among its commits
(`.claude/rules/commit-types.md`): a branch holding one `feat:` commit is a
`feat:` PR, even when every other commit is `fix:` or `docs:`. The `Lint PR
title` check (`.github/workflows/pr-title.yml`) fails a title that is not a
conventional commit; it cannot tell whether the type matches the commits, so
that part is on you. Retitle the PR rather than rewording commits.

If auto-merge is already enabled, the merge uses the commit title captured when
it was enabled, not the current PR title. Disable and re-enable auto-merge after
retitling, or the old type lands on `main`. The `Lint PR title` check fails
while the captured title and the PR title disagree.

### What a PR must pass

The `main` branch ruleset is the authority; read it with
`gh api repos/ivuorinen/skills/rulesets` when this list and a blocked merge
disagree. At the time of writing it requires:

- **Status checks** `Validate`, `Lint PR title`, `Lint commit messages`,
  `Analyze (python)` and `Analyze (actions)`, run against a branch that is up
  to date with `main` (the strict policy: update the branch and let them
  re-run).
- **Signed commits** on every commit in the branch.
- **Linear history** — squash merge is the only method allowed.
- **A code-owner review** approving the **last push**; a push after approval
  dismisses the stale review, so it needs approving again.
- **Every review thread resolved**, automated reviewers' threads included.

## Adding a command

Use `/new-command`, which drives the RED → GREEN → REFACTOR → adversarial-review
→ validate → PR-review cycle. Five registration surfaces must end up in sync
(the validator enforces 1–2):

1. `skills/nitpicker/commands/<name>.md` — short kebab-case name, no
   frontmatter, h1 `# /nitpicker <name> — <Title>`, a `## When to use` section.
2. The `## Commands` table in `skills/nitpicker/SKILL.md` — 1:1 with the files
   in `commands/`; a row without a file or a file without a row fails
   `scripts/validate-skill.py`.
3. The Routing Guide in `.claude/skills/skills/SKILL.md`.
4. The command table in `README.md`.
5. `.github/copilot-instructions.md`, only if the change alters a stated rule.

Never duplicate `commands/_conventions.md` (severity table, findings protocol,
generic rules) into a command file. Never rely on Claude-only argument
substitution (`$ARGUMENTS`, `argument-hint`) — arguments are parsed from the free
text after the invocation so the skill behaves identically in Copilot and pi.

Commit as `feat: add /nitpicker <name> command`.

## The findings store has two interfaces

`docs/audit/findings/` is managed through the `np_*` MCP tools where the session
exposes them, else the shipped CLI:

```bash
python3 skills/nitpicker/scripts/findings.py --help    # every subcommand
```

Several operations have no MCP tool and always use the CLI — some behind a
consent gate a tool call would skip, some because their output belongs in a
shell pipeline rather than in the model context.
`skills/nitpicker/commands/_findings-store.md` names that set and the reasoning
for each; it is the one place that list lives.

IDs are content-hashed — never hand-assigned. The one way an id comes back is
`new --force`, which re-opens a resolved finding under the id it already had.
Never hand-edit `INDEX.md` (generated), `resolved.jsonl` (append-only ledger) or
`baseline.json` (written by `findings.py baseline`; `--remove <id>` takes one out).

## Never bypass the gate

Do not pass `--no-verify` when committing skill files, version manifests, or the
findings store (`.claude/rules/commit-gate-integrity.md`). It skips the
pre-commit validators that guard them. PostToolUse hooks cover both surfaces —
`Write|Edit` validators on edited files, and `post-bash-revalidate.py` on
edits made through Bash or the context-mode shell tools (`sed -i`, redirection,
`git mv`) — but a hook runs only
inside an agent session and pre-commit is skippable, so CI `Validate` is still
the only check that binds every change on its way into a protected branch.
