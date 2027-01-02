# Plan: `cr` leaves threads to the reviewer and names who it answers; a plan is marked accepted first and done only when all of it is

Date: 2027-01-02
Status: IMPLEMENTED on 2027-01-02

## Goal

Fix four behaviours in the shipped `cr`, `plan` and `execute-plan` commands, so they hold for every user of the skill and not only through my notes about your preferences.

## Scope & constraints

- Changes: three command files, the three pull request fetchers, their tests, the evals and two README rows.
- Unchanged: the consent menus, the rule that approving a plan document is not permission to code, hooks, settings and the findings store.
- All paths under `commands/` and `scripts/` below are in `skills/nitpicker/`.

## Tasks

1. **Mark this plan accepted** — files: `docs/plans/2027-01-02-cr-replies-and-plan-completion.md`
   - Save this plan there with `Status: ACCEPTED on <date>`, then create branch `fix/cr-replies-and-plan-completion`.
   - verify: the status line and the branch name, read back.
2. **Show today's failures first** — files: none in the repo
   - Three agent runs on the current text, in scratch repos, with a stand-in `gh` that only logs calls: a CodeRabbit round with autopilot, a plan being accepted, and a plan with one dull minor task under time pressure.
   - verify: the pass and fail criteria are written down before each run; the results are recorded even where the failure does not appear.
3. **`cr` never resolves a thread** — files: `commands/cr.md` (3, 7, 101, 187, 195, 199–207, 213, 240, Common mistakes), `tests/test_validate_skill.py`
   - Remove the "Resolve the thread" column, the resolve half of autopilot and the text on which transports can resolve.
   - Ban the other ways to do it: `@coderabbitai resolve`, `@coderabbitai approve` (both close its threads) and dismissing a "changes requested" review.
   - An open thread whose last comment is our reply counts as answered: no second reply and no second fix. If the reviewer writes again, it is evaluated again.
   - The final report lists every thread still open, since a branch rule can block the merge on them.
   - verify: a test that no command file contains a resolve call for GitHub, GitLab or Bitbucket; it must fail on today's `cr.md`.
4. **Fetchers say how to mention an author** — files: `scripts/pr_common.py`, `pr_github.py`, `pr_gitlab.py`, `pr_bitbucket.py`, `fetch-pr-comments.py` (docstring), `tests/test_pr_*.py`
   - Each record in `review_bodies` and `summary_comments` gets a `mention` key. GitHub: `@login` without `[bot]`. GitLab: `@username`. Bitbucket: `@{account_id}`, because the name we return today cannot be mentioned.
   - An unknown or deleted author gives an empty string. Copilot gives its name without `@`, because [`@copilot` in a comment makes it push commits](https://docs.github.com/en/copilot/how-tos/use-copilot-agents/coding-agent/make-changes-to-an-existing-pr).
   - verify: tests for each platform, a bot, a deleted author and Copilot, written first and seen failing.
5. **Every reply outside a thread names its recipient** — files: `commands/cr.md` (Steps 2, 5, 6 and the loop)
   - The reply starts with `mention`, then the verdict, for example `@coderabbitai Implemented: …`. A command word such as `review` never follows the mention.
   - No `@name` is copied from the comment being answered. Our own earlier replies come back in the next fetch and are not answered.
   - verify: in the task 8 run, every logged pull request comment starts with the right mention.
6. **Acceptance is recorded first** — files: `commands/plan.md` (gate, output template), `commands/execute-plan.md` (Precondition 2, Steps 1.1 and 4.3)
   - When you accept a plan, the first action is `Status: ACCEPTED on <date>`, before any branch, task list or code. Accepting without a go-ahead to build still stops there.
   - `execute-plan` on a `DRAFT` plan, or one with no status line, writes it first too. An open blocking question still stops it before that. If the line cannot be written, no code is written.
   - A plan whose content changes after acceptance goes back to `DRAFT`. The status edit does not trip the clean-tree check and is committed with the work.
   - verify: a test that both files use the same status names; in the task 8 run, the first write is the status line.
7. **Complete means all of it** — files: `commands/execute-plan.md` (Mindset, Steps 2–4, Output, Common mistakes), `commands/plan.md` (Finalize)
   - A task closes only when every part of its text is in the tree and its check was seen passing. Stubs, TODOs, "to be added", narrowed versions and skipped tests keep it open.
   - A defect in the plan's own changes is fixed whatever its severity. Only one that existed before the plan, and that no task covers, may be reported as out of scope.
   - New completion check before the finish menu: re-read the plan file, point to the code for each part of each task, run every check again on the final tree and search the diff for leftovers. Any gap reopens its task.
   - Until that passes, the report says `NOT COMPLETE: k of M` and lists what is left. You can still commit partial work, but it is never called done.
   - Only you can drop a task or a part of one, and the plan file records that. `plan` stops writing "optional" or "later" tasks: work is either in the plan or listed as excluded.
   - After the full check passes, the status becomes `IMPLEMENTED on <date>`.
   - verify: in the task 8 run, the agent does the minor task or reports `NOT COMPLETE`.
8. **Show the fix works, then record it** — files: `evals/evals.json`, `evals/pressure-records.json`, `README.md` (60, 70)
   - Repeat the three runs on the new text against the criteria from task 2. A failure means fixing the text and running that scenario again.
   - Add one eval per behaviour and pressure records for `plan` and `execute-plan`. `cr` keeps its record, as the file allows one per command.
   - verify: all three runs pass; `mise run validate-evals` passes.
9. **Whole-change check** — files: this plan's status line
   - Apply the new completion check to this plan, then `mise run check` and `graphify update .`, then set `IMPLEMENTED` and show the commit menu.
   - verify: the full gate exits 0, and every part above is matched to a place in the diff.

## Adversarial hardening

- complexity: examined a setting for who resolves threads and a hook that checks completion; cut both. The `mention` key replaces per-platform rules in the text.
- review: examined later `cr` rounds; threads now stay open, so the "already answered" rule in task 3 was added.
- security: examined what goes into a posted comment; the mention comes from the platform's account data, never from comment text.
- errors: examined a missing author and a status line that cannot be written; both are defined in tasks 4 and 6.
- leaks: not applicable, since no task opens a handle or starts a process that outlives it.
- migrations: examined the plans in `docs/plans/`; older ones need no edit, and a missing status line is added on execution.
- concurrency: not applicable, since no shared state is added.
- contract: examined the fetchers' JSON; one key is added and none changes. Autopilot does less than before. Release type `fix:`.
- arch: examined `pr-fetchers.md`; platform differences stay in the providers, and an unknown value is present and empty.
- perf: examined command size, which every run pays for; `cr.md` must end no larger than today's 38,181 bytes.
- tests: examined what a text test can prove; it only guards wording, so agent runs check the behaviour.
- config / privacy / a11y / i18n / observability: not applicable, since no setting, personal data store, UI, locale or emitted signal is touched.

## Rollback / abort

All work is on one branch and no stored format changes, so reverting the commit restores today's behaviour.

## Open questions & accepted risks

None of these block the start; comment on any you want changed.

- Assumed: no thread is resolved for **any** reviewer, not only CodeRabbit. You told me this on 2026-12-22, and it is the simpler rule. People's and Copilot's threads then wait for a person to close them.
- Assumed: the `IMPLEMENTED` status is my addition. Without it, an accepted plan and a finished one look the same.
- Assumed: naming Copilot without `@` is acceptable as the one exception to "always mention".
- Cost: tasks 2 and 8 are at least six agent runs on your Max plan. I have no measured share for them. Approving the plan approves them; say so if you want them left out.
- Accepted: the MCP server already running does not return `mention` until the session restarts. I use the command-line fetcher until then.
- Accepted: the installed plugin keeps the old behaviour until the next release.
- Not in this plan: `2026-12-30-include-baseline.md` still says `ACCEPTED`, although its work was merged in #243.
