# /nitpicker audit — Exhaustive Whole-Repository Review

Adversarial, exhaustive review of the entire repository across code, tests,
documentation, and configuration, with optional fixing in the same run.
Assumes the code is incorrect until proven otherwise. This is the default
command when the invocation names no other.

## When to use

Full repository audit before a release; PR review when every defect must be
found, not just obvious ones; "review the whole codebase", "audit this",
"find all problems", "tear this apart", "exhaustive review". For a single
quality dimension, the matching specialist command is cheaper and deeper —
see the command table in SKILL.md.

## Review scope

Analyze all of:

- Code correctness and logic
- Security and trust boundaries
- Reliability and operational safety
- Maintainability and architecture
- Performance characteristics
- Test coverage and effectiveness
- Documentation accuracy and completeness
- Convention adherence (repo, language, framework)

## Behavior

```text
1. Re-validate open findings per `_conventions.md` (the `audit` auditor key).
2. Settle first how the extra instructions read, as step 3 says: each task's
   `metadata.run` has that reading. Then load `_audit-coverage.md`
   (`np_read_reference` with `name: "audit-coverage"`, else read the file) and
   copy every task in it into your task list, per the task-list rule in
   `_conventions.md` — which also
   gives the form to use when the session exposes no tracker. This is
   mandatory: the list is the audit's coverage contract, and no task may be
   dropped **silently**. Dropping one on request is step 3's business.
3. Read the extra instructions as one of two things, and say which before
   starting:
   - A **focus** names a lens (a specialist command). Order that lens's task
     first and deep-run its command file (`np_read_command` with
     `command: <command>`, else read `<command>.md`) — its findings land under
     its own auditor key. A focus deepens one lens and never narrows the
     checklist; every other coverage task still runs. A focus on `complexity`
     orders AUD:S26 first but still applies it inline, as `_audit-coverage.md`
     requires.
   - A **scope** bounds what the run covers, along one of two axes. Name which:
     - **Input** — the files each lens runs against (`changed-files`, "only the
       MCP tools", "just `scripts/`"). Every lens still applies, to a smaller
       input. No task is dropped and none closes `out of scope`.
     - **Checklist** — the concerns themselves ("only security and privacy",
       "skip accessibility and i18n"). A part of the repository names files;
       a quality or concern names lenses. Tasks outside it are dropped: each
       closes **out of scope** (`_audit-coverage.md` state 4) naming what the
       scope excluded when its surface exists, or **N/A** with the reason when
       the surface is absent, and each appears in the run summary. The user then sees
       what was not looked at, rather than reading a narrowed run as an
       exhaustive one.

     A checklist scope is legitimate — an audit the user scoped is the audit
     they asked for — but it is theirs to grant, not yours to infer: **quote
     the words that establish it**. An instruction you cannot quote is a focus.
     And when the scope would drop more tasks than it keeps, say so and confirm
     before starting: that is where the two readings diverge most, where the
     cheaper one is always the tempting one, and where the whole cost of
     guessing wrong lands on the user.
   When the instructions read as either, ask instead of guessing — the two
   produce very different runs, and the wrong pick is only visible afterwards.
   With no interactive user to confirm or answer, take the reading that drops
   nothing — an input scope, or a focus that orders the named lenses first —
   and never close a task `out of scope` on a scope nobody confirmed. Record in
   the run summary the question that went unasked and the reading taken.
4. Before the first task, take one run id per `_verification`. Every lens,
   deep-run or inline, records into that run's ledger, so a region one lens
   read is reused by the next instead of read again.
   Work the task list in order. For each task: apply the lens (using its
   specialist command as the authority; deep-run it via `np_read_command`,
   else `<command>.md`, when the lens is high-risk), and file findings as
   they are confirmed —
   under the specialist's auditor key when you deep-run it, under the `audit`
   auditor key when you apply the lens inline. Close each task in
   exactly one of the states `_audit-coverage.md` defines (findings filed,
   clean, N/A with a reason, or out of scope naming what the scope excluded).
   Do not close the audit while any task is open.
5. Run the findings-store protocol in `_conventions.md` (index refresh,
   summary, apply-fixes and commit prompts). The run summary lists every
   coverage task's outcome. If fixing: severity order (Critical first), then
   re-review the changed files to confirm the open count decreases, and
   resolve fixed findings in the store.
```

## Fix strategy

- Prefer minimal diffs and idiomatic language/framework patterns.
- Replace broken logic with correct implementations; never paper over it.
- Add or update tests for each fix; update docs when behavior changes.
- Remove dead or harmful code when necessary.
- Every skipped finding stays open in the store with the reason in its file.
- Fail loudly if a Critical issue cannot be safely resolved.
