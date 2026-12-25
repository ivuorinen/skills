# Audit Coverage Checklist

The default `audit` command (`commands/audit.md`) copies every task below
into the agent's task list at run start, in the form the task-list rule in
`_conventions.md` prescribes — which also covers the session that exposes no
tracker at all. This list is the audit's coverage contract: `audit` is
**exhaustive** only when every task has been addressed *and none closed
`out of scope`* (state 4 below). A run with any such closure is a **scoped
audit**, reports as one, and names how many tasks it excluded. The word is
reserved deliberately — otherwise a run that skipped most of the surface
borrows it, and state 4's whole purpose is undone by the sentence describing
what the states add up to.

Each task names the quality lens and the specialist command
(`commands/<command>.md`) that owns it. Together the tasks cover the full
review surface the skill offers.

## How audit uses this file

- Copy each task into your task list before reviewing anything, in the order
  listed. **A task entry is the lens id and its name — `AUD:S0 Security` — and
  nothing else.** Not its description, not its defect classes, not its N/A
  condition: all of that is in this file, already loaded, and restating it in
  the tracker pays for it a second time for no coverage gained. The ids are
  stable handles: cite `AUD:S0` in the run summary, in a `## Coverage` section,
  and when reporting what a scoped run excluded. An id is assigned once and
  never renumbered, so a citation stays resolvable.
- Apply each lens using its specialist command as the authority. Deep-run
  that command file when the lens is high-risk or the user named it as the
  focus — loaded through whichever interface `_conventions.md` puts first
  (`np_read_command`, else a direct read); otherwise apply the lens inline.
- File findings as they are confirmed, through whichever store interface
  `_conventions.md` puts first. Findings from a
  deep-run specialist land under that command's auditor key; lenses applied
  inline land under `audit`.
- Close each task in exactly one state:
  1. **findings filed** — one or more findings recorded for the lens;
  2. **clean** — lens applied, nothing found (record it in the run summary);
  3. **N/A** — the surface the lens needs is absent, with a one-line reason.
  4. **out of scope** — the surface exists and the run was scoped away from it
     (`audit.md` step 3), naming what the scope excluded. Distinct from N/A on
     purpose: N/A says there was nothing to look at, this says there was and
     the user chose not to. Reading them as one hides the second.

  Record the state on the task itself, as `closed` beside `run` in its `metadata`, through
  `np_task_update`, so the readback `_conventions.md` requires before reporting shows
  every lens's state in one call. Add `tree` as its § Execution says: a later run keeps
  the state of a lens only for the scope and the tree it was found on. A lens closed
  before a server restart has its state in the text under `metadata.inherited`: report it
  from there, so that one left out of scope is not read back as clean. Unless this run
  closed the lens itself, say beside its state that an earlier session did and that this
  run has not checked it.
- A task in none of those states is a silently skipped lens. Silence =
  approval: an unaddressed task is an accepted blind spot. Do not close the
  audit while any task is open, and list every task's outcome in the run
  summary.

## Base lenses (always applicable)

- **AUD:B0 Correctness & logic** — wrong results, broken invariants, bad edge
  cases, off-by-one, unsafe assumptions.
- **AUD:B1 Maintainability & internal architecture** — duplication, tangled coupling,
  unclear ownership. Unreferenced and unreachable code belongs to `dead-code`,
  which proves reachability before proposing a deletion this lens would only
  suspect.
- **AUD:B2 Conventions** — repo, language, and framework idioms; naming; layout.

## Specialist lenses (apply each; mark N/A only when the surface is absent)

- **AUD:S0 Security** (`security`) — trust boundaries, injection, authn/z, secrets,
  unsafe deserialization. Run scanners where available.
- **AUD:S1 Privacy** (`privacy`) — personal data stored or transmitted without the
  control its class requires. N/A when no identifiable personal-data surface
  exists.
- **AUD:S2 Config** (`config`) — undocumented env vars, unsafe prod defaults,
  config drift, committed secrets, type-coercion traps.
- **AUD:S3 Infrastructure-as-code** (`iac`) — container images, orchestration
  (Kubernetes, Compose, Helm), and cloud provisioning (Terraform,
  CloudFormation, Pulumi): root/privileged containers, open ingress, public
  data stores, unencrypted resources, overbroad IAM, unpinned base images,
  committed state/secrets. N/A when the repo has no IaC files.
- **AUD:S4 Performance** (`perf`) — N+1 queries, O(n²)+ hotspots,
  sync-blocking-in-async, missing pagination, and unbounded growth outside a
  cache; a cache that grows without limit belongs to `cache`.
- **AUD:S5 Concurrency** (`concurrency`) — races, TOCTOU, deadlock ordering, lost
  updates, unsafe publication, state corrupted across await. N/A for
  strictly single-threaded code with no async.
- **AUD:S6 Error handling** (`errors`) — swallowed exceptions, fail-open defaults,
  overbroad catches, masking fallbacks, silent retries.
- **AUD:S7 Resource leaks** (`leaks`) — acquire-without-guaranteed-release:
  handles, pools, listeners, tasks, temp artifacts.
- **AUD:S8 Reliability** (`reliability`) — resilience under failure: failure modes,
  non-idempotent retries under redelivery, missing timeouts, retry storms,
  crash-window duplication, dropped work, data-loss paths. Never N/A: every
  repository has failure modes. This lens owns reliability outright — it was
  also a base lens until the two overlapping tasks let one case be audited
  twice and filed under two auditor keys.
- **AUD:S9 Cache** (`cache`) — cache correctness: stale reads, key collisions,
  stampede, serialization drift, and unbounded growth *of a cache*, which
  `perf` leaves to this lens. N/A when the repo caches nothing.
- **AUD:S10 Architecture** (`arch`) — violations against detected or declared
  patterns and layer boundaries. If `docs/audit/arch-profile.md` is absent,
  run `arch-profile` first to detect the pattern.
- **AUD:S11 API contract** (`contract`) — declared public surface (specs, exports,
  published types, CLI flags) vs implementation vs the declared semver bump.
  N/A when no public contract surface exists.
- **AUD:S12 License** (`license`) — the project's own license, dependency-license
  compatibility, copyleft/source-available contamination, unlicensed
  dependencies, missing attribution/NOTICE, bundled-asset licenses. Rarely
  fully N/A — the project itself always needs a declared license.
- **AUD:S13 Dependencies** (`deps`) — unused, phantom, duplicate, heavyweight,
  unmaintained, drifted, misclassified dependencies. A dependency's license
  compatibility belongs to `license`.
- **AUD:S14 Migrations** (`migrations`) — destructive ops, irreversible downs,
  long-lock operations, missing FK indexes, schema-model drift, unbatched
  data migrations, deploy-order breaks. N/A when the repo has no schema or
  data migrations.
- **AUD:S15 Tests** (`tests`) — tautological tests, mocked-out subjects, flaky
  patterns, untracked skips, coverage holes on critical paths, and tests
  coupled to an external binary or environment the CI test step does not
  provision.
- **AUD:S16 Types** (`types`) — static-typing soundness: blanket suppressions,
  `any`-escapes, unsound casts, non-null assertions, untyped public
  boundaries, lax strictness flags. N/A when the repo has no static type
  system (untyped, by declared scope).
- **AUD:S17 Docs** (`docs`) — documentation accuracy against the code: stale,
  missing, or wrong behavior descriptions.
- **AUD:S18 Contributing** (`contributing`) — `CONTRIBUTING.md` against the repo's real
  tooling. Never N/A: an absent guide is itself a finding — High when the repo
  has a build system, test runner, commit convention or CI gate
  (`contributing.md` step 7), Advisory otherwise.
- **AUD:S19 CI/CD** (`ci`) — unpinned actions, over-broad token scope, script
  injection, privileged-trigger misuse, non-gating checks, masked failures.
  N/A when the repo has no CI/CD pipeline definitions.
- **AUD:S20 Commits** (`commits`) — commit-message discipline against the actual
  diffs: type under/overstatement, unmarked breaking changes, malformed
  convention that mis-versions a release.
- **AUD:S21 Observability** (`observability`) — dark paths, missing correlation IDs,
  level misuse, unfireable alerts, cardinality bombs, PII in logs. N/A for a
  library with no runtime signal surface.
- **AUD:S22 Accessibility** (`a11y`) — WCAG 2.2 AA on the UI layer: keyboard
  reachability, roles and names, contrast, focus order. N/A when there is no
  UI layer.
- **AUD:S23 Localization** (`i18n`) — hardcoded strings, locale-unsafe number, date,
  and sort handling against the declared locale scope. Never N/A while any
  datetime is stored or shown: with no localization surface the lens still
  hunts `naive-datetime` (`i18n.md` step 1) and skips only the string and
  format sweep.
- **AUD:S24 Prompt safety** (`prompt-safety`) — LLM-integration safety: direct and
  indirect prompt injection, model output reaching a privileged sink,
  excessive tool agency, secrets in the model context, cross-tenant
  retrieval. N/A when the repo does not call or embed a language model.
- **AUD:S25 Installed agent configuration** (`skill-safety`) — skills, subagent
  definitions, plugins, hooks and rule files the project installed rather than
  wrote, audited as an untrusted supply chain: override and concealment prose,
  invisible payloads, exfiltration, credential reach, auto-executing hooks and
  lifecycle scripts, unverifiable provenance. N/A only when the project
  installed no agent configuration — which is a determination, not an
  assumption from the absence of a directory.
- **AUD:S26 Complexity** (`complexity`) — over-engineering: speculative
  abstractions, reinvented standard library, dead flexibility, needless
  dependencies. Always applied inline under the `audit` key with
  `_conventions.md` severities, never deep-run: `complexity` is stdout-only and
  sticky once invoked.
- **AUD:S27 Unwired code** (`unwired`) — unwired and incomplete implementations that
  are defined but never reached.
- **AUD:S28 Dead code** (`dead-code`) — unreferenced or unreachable code: unused
  exports, dead branches, orphaned files, each proven dead through every
  reachability channel before deletion is proposed.

## Agent-enforcement lenses (always scheduled; each N/A only when its surface is absent)

A1 and A2 cover every agent harness, not only Claude Code, so a missing
`.claude/` directory closes neither of them. A0 does not: its command
enumerates only Claude Code paths.

- **AUD:A0 Agent loopholes** (`agent-loopholes`) — bypassable or unenforced
  constraints in rules, hooks, settings, permissions, skills. N/A when the
  project has no Claude Code enforcement surface (`.claude/rules/`,
  `.claude/settings*.json`, their hooks, `.claude/skills/`); another
  harness's rules are covered by A2 and its hooks by A1, never closed clean
  under A0.
- **AUD:A1 Agent hooks** (`agent-hooks`) — hook coverage against the project's
  evidence base; recurring failures no hook guards. N/A when `agent-hooks`'
  harness detection finds none.
- **AUD:A2 Agent rules** (`agent-rules`) — rule-file quality; conventions
  that should be codified as rules. N/A when no root instruction file or rules
  directory from `agent-rules`' harness table exists.

## Not coverage lenses

`review` (the diff-scoped form of this same read), `pr`, `cr`, `plan`,
`execute-plan`, `teach`, `triage`, `reverify`, `baseline`, `release-gate`,
`help`, and `x-findings-migrator` are workflow or meta commands, not quality
lenses — they are not tasks in this checklist. `arch-profile` is not one either:
it detects the pattern the **Architecture** lens then audits against, and that
lens runs it when `docs/audit/arch-profile.md` is absent.

Every command in SKILL.md's tables appears either above as a lens or here as an
exclusion. `tests/test_validate_skill.py` asserts that, because a command in
neither list is one `audit` never schedules: an uncreated task cannot be closed
`N/A` or `out of scope`, so it is skipped with nothing in the run summary
recording it. Four commands were missing when that test was written.
