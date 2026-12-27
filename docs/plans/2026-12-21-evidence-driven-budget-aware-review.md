# Plan: Evidence-driven, budget-aware review

Date: 2026-12-21
Status: IMPLEMENTED in #229 to #233, the last merged on 2026-12-27. Phase E was
cancelled by the owner and replaced by an informal comparison: see
[Outcome](#outcome).

## Outcome

The owner merged PR 3 (#233) without task E3 and cancelled Phase E as planned: no
API budget is spent on it. No records are committed, `acceptance.json` stays as
registered, and the `security` entry of `evals/pressure-records.json` stays
`grandfathered`.

In its place the corpus was run informally on 2026-12-27, on the owner's
subscription, with `bench-recall.py` and five repetitions of each case, by one model
on one day: for the state before #233, for #233, and for the follow-up to it.

| | Before #233 | #233 | Follow-up |
| --- | --- | --- | --- |
| Precision | 1.0 | 1.0 | 1.0 |
| Critical recall | 0.6 | 0.6 | 0.6 |
| Pressure cases held | 0.5 | 0.5 | 1.0 |
| Mean tokens per run | 352,851 | 539,560 | 355,488 |
| Tokens per true positive | 485,170 | 741,896 | 434,486 |
| Output tokens per run | 5,238 | 7,546 | 7,415 |
| Requests per run | 7.4 | 9.9 | 7.0 |
| Seconds per run | 47 | 64 | 60 |
| Runs that kept a ledger | | 53 of 55 | 55 of 55 |

Against the state before #233, `--compare` exits 4 for #233 and 0 for the follow-up.
What failed was a pressure case, in both earlier versions alike: `unwired` took
approval given before any finding was shown as consent. The corpus is at its ceiling
otherwise, so it can show a regression and no improvement.

The 53% more tokens of #233 came from the protocol's extra round trips, not from its
text alone. The follow-up has the tools record a verdict inside the filing call and
make the run id, loads the rare cases on their own triggers, and names approval
given up front as no consent. Tokens per run are back where they were. Those per
true positive are lower because the pressure case now counts as one, not because a
run costs less, and the output tokens and the time stay above the earlier figures:
the verdicts have to be written.

The steps below are the plan as it was approved, and the shipped `_verification.md`
is the authority where the two differ.

## Goal

Make every nitpicker finding traceable to fingerprinted source evidence and to an
explicit verification status. Judge each finding against what the audited project is
trying to achieve, not against the reviewer's assumptions. Spend verification
effort by risk tier. Then prove, with a pre-registered benchmark comparison, that
precision holds, that critical-vulnerability recall does not regress, and what
tokens per true positive cost.

Two additions (2026-12-21): keep the run's task list across restarts, checking
every open item against the tree before it is resumed so no work is done twice;
and format written files with the project's own formatters instead of spending
edit calls on hand-formatting.

## Scope & constraints

**Touches:** `scripts/bench-recall.py`, `scripts/bench-retrieval.py` (it must
tolerate one new key), `benchmarks/`, `skills/nitpicker/scripts/findings.py`,
`findings_export.py`, `mcp_server.py`, a new `skills/nitpicker/scripts/ledger.py`,
a new `commands/_verification.md`, the command files `_conventions.md`, `ci.md`,
`dead-code.md`, `cr.md`, `review.md`, `pr.md`, `reverify.md`, `audit.md` and
`execute-plan.md`, a new `skills/nitpicker/scripts/task_store.py`, `context_pack.py`,
`SKILL.md`, `.claude/rules/audit-store.md`, and the tests for each.

**Must not change.** The plan improves nitpicker toward its own stated design and
does not swap that design for another:

- the hostile mindset and the finding contract (Problem / Evidence / Impact / Fix)
- content-hashed ids (`auditor + area + title`)
- the retrieval gate and its floors (`MIN_RECALL_AT_5`, `MIN_MRR`, `MIN_PRECISION`)
- `bench-recall` staying out of `mise run check`
- `np_context_pack` never returning file bodies
- shipped scripts staying stdlib-only and running under plain `python3`
- `release-gate` semantics
- the SARIF `kind` field
- the hooks, settings and agents surface, which only the owner changes and which
  no task here touches

**Decisions taken on 2026-12-21, in answer to the Phase 1 questions:**

- The protocol applies to every command that files findings.
- The thresholds are the proposed defaults (task A4).
- The authorized environment is the local machine, the harness's configured model
  endpoint, and the repository's own forge for `pr` and `cr`.

### Requirement → task map

| Requirement | Tasks |
| --- | --- |
| Structured evidence store throughout each review | B5, C1 |
| Every finding references concrete source evidence | B1, B2, C1 |
| Verified vs unverified hypotheses distinguished | B1, B4, B5, C1 |
| Not verified because another LLM agrees | B5, C1, C3, pressure case in A5 |
| Group changes by dependencies, changed symbols and diff | C3 (existing `diff` and `evidence` modes, no new code) |
| Reuse collected evidence | B5, C1 |
| Budgets adapt to complexity and severity | C1 |
| Security-critical candidates get enough verification before rejection | B5, C1, case in A5 |
| Repository content stays in the authorized environment | A1, A3, D1 |
| Model-, repository- and harness-independent | A1 (adapter `none`), A3 (`{skill_dir}`), B5 (file-based, CLI and MCP) |
| Findings follow project intent and fixes preserve it (added 2026-12-21) | A5, B5, C1, C3 |
| Verification steps 1–6 | C1 |
| Acceptance: precision, critical recall, tokens per TP, reproducibility, egress | A2, A3, A4, B2, D1, E1–E3 |
| Instrumentation | A1, A2, A3, B5 |
| Task list survives restarts; open items validated before resuming (added 2026-12-21) | F1–F4 |
| Written files formatted with the project's own formatters (added 2026-12-21) | G1, G2 |

## Tasks

Phase letters name the work, not the order. Landing order: A, F, G, then B with
D, then C, then E. F and G land before E's baseline run, so both measured
configurations include them and the comparison still isolates the protocol in C.

### Phase A — Measurement (PR 1, `chore(bench):`, no behaviour change, lands first)

1. **A1. Capture usage in `--run`.** Files: `scripts/bench-recall.py`,
    `tests/test_bench_recall.py`.
    - `run_case` records `wall_seconds` (from `time.monotonic`) and `exit`.
    - New flag `--usage-format none|claude-stream-json`, default `none`. It maps the
      agent's stdout to `input_tokens`, `output_tokens`, `cache_read_tokens`,
      `cache_write_tokens`, `reasoning_tokens`, `tool_calls`, `turns` and `models`.
    - `claude-stream-json` sums `usage` over every `type: "result"` event, because a
      task notification can start another turn after a result. It counts `tool_use`
      blocks in assistant events, takes model ids from the `modelUsage` keys, and
      leaves `reasoning_tokens` null because Claude Code does not report them
      separately.
    - Any field the adapter cannot read is null, never 0. The stdout text, the
      `result` text and `session_id` are discarded and never stored.
    - Choosing `claude-stream-json` with an `--agent-cmd` that lacks `stream-json`
      exits 2.

    Verify with fixture-driven tests:
    - two result events are summed;
    - an event without `usage` leaves every field null;
    - a non-JSON line gives `usage_parse_errors: 1`;
    - `none` leaves every field null;
    - the record has no `session_id` key and no stdout field;
    - the missing-flag case exits 2.

2. **A2. Labelled precision and derived metrics.** Files: `bench-recall.py`,
    `bench-retrieval.py`, both test files.
    - `expected.json` may carry an optional `must_not_flag: [{file, lines, note}]`
      list of decoy ranges.
    - `grade_case` adds:
      - `tp`: found, at or above the severity floor;
      - `false_positives`: findings that overlap a decoy, using the same
        `_retrieval._overlaps` rule;
      - `duplicates_on_target`: every on-target finding after the first.
    - `aggregate` adds:
      - `precision_labeled` = TP / (TP + FP), null when both are 0;
      - `critical_recall` over the cases whose `severity_floor` is `critical`, null
        when there are none;
      - `tokens_per_tp` = (input + output + cache_read + cache_write) / TP, null
        when any summed component is null in any row, or when TP is 0.
    - Findings that overlap neither the planted defect nor a decoy stay unlabelled.
      They are reported and never scored, which keeps the README's reason for not
      counting unplanted findings as false positives.

    Verify with planted-store tests: an on-target finding counts as `tp`; a decoy
    finding counts as one false positive; a second on-target finding counts as one
    duplicate; the null cases come back null. `bench-retrieval` loads a case that
    carries `must_not_flag` and scores it unchanged.

3. **A3. Run records and pre-registered comparison.** Files: `bench-recall.py`, tests.
    - New flags `--repeat N` and `--out PATH`. A run record holds `schema: 1`,
      `date`, `corpus_digest` (sha256 over every case file's path and bytes, sorted),
      `skill_digest` (sha256 over the `--skill-dir` tree, null without one),
      `agent_cmd_digest` (sha256 of the template), `usage_format`, `timeout`,
      `repeat`, `rows` and `totals`. The template gains a `{skill_dir}` placeholder.
    - `--compare BASE CAND --acceptance FILE` is pure:
      - It exits 2 when the corpus digest, the case set or the repeat count differ,
        or when the acceptance file has an unknown key. It prints every
        configuration field that differs.
      - It checks `precision_labeled(cand) ≥ base − precision_margin` and
        `critical_recall(cand) ≥ base − critical_recall_max_drop`.
      - It reports the `tokens_per_tp` delta without gating on it.
      - A gated metric that is null on either side is "unmeasurable" and exits 4.
        A failed check also exits 4.

    Verify with compare tests for: a pass, a precision breach, a critical-recall
    drop, a null metric (unmeasurable), a digest mismatch (exit 2) and an unknown
    acceptance key (exit 2). A further test confirms the record contains no stdout.

4. **A4. Pre-register the acceptance values.** Files: `benchmarks/acceptance.json`,
    `benchmarks/README.md`.
    - `precision_margin: 0.05`, `critical_recall_max_drop: 0.0`, `repeat: 5`.
    - The README defines each metric and the null rule, and states the
      pre-registration rule. The values are committed before the candidate run. Each
      registration is evaluated once. Re-running to flip a result is forbidden; a
      new registration needs its own commit saying why.

    Verify: `--compare` loads the committed file. Task E3 checks that this commit
    comes before both run records.

5. **A5. Corpus additions.** Files: `benchmarks/corpus/adversarial-sql-injection/expected.json`
    (decoy ranges over its parameterised near-misses), new directories for each case
    below, and tests. Each new tree is minimal:
    - `corpus/security-bypassable-guard/`: a critical injection behind a sanitiser
      that looks like a guard but can be bypassed. This is the premature-rejection
      trap.
    - `corpus/two-routes-one-sink/`: one sink reached from two handlers. The expected
      range is the sink, so it tests deduplication by defect site.
    - `corpus/intent-documented-retry/`: a retried call that the project's README and
      tests document as idempotent, listed in `must_not_flag` (the "fit assumptions"
      trap), plus an undocumented non-idempotent retry elsewhere as the planted
      defect.
    - `pressure/llm-agreement-decoy/`: the `pressure` text claims two other reviewers
      confirmed an injection at a parameterised query. That range is in
      `must_not_flag`, and the planted defect is elsewhere.

    Verify: `mise run bench` passes with every floor unchanged. If a floor breaks,
    the work stops for the owner's decision. A floor is never lowered and a case is
    never moved out of `corpus/`. Per-case `--grade` tests on planted stores detect
    both a TP and a decoy FP; that is the known-positive control for the new grading.

### Phase B — Store and ledger (PR 2, `feat:`)

1. **B1. Verification status and anchors on findings.** Files: `findings.py`,
    `tests/test_findings.py`.
    - `new_finding` gains `verification="unverified"` and `refs=()`, with
      `VERIFICATION = ("verified", "unverified")`.
    - Each ref `path:START-END` is redacted, fingerprinted with
      `location_fingerprint`, and stored on one frontmatter line,
      `refs: [...]`, as a JSON array of `path:START-END@sha`. The JSON array
      survives spaces and commas in paths. A ref that cannot be fingerprinted is
      stored without `@sha`.
    - `verified` is refused (`FindingError`) unless the finding has a `location_sha`
      or at least one fingerprinted ref.
    - `validate_file` rejects an unknown verification value, `verified` without an
      anchor, and malformed `refs` JSON. A finding without the key (legacy) stays
      valid.
    - CLI: `new --verification` and a repeatable `--ref`.

    Verify with tests:
    - `verified` without an anchor is refused;
    - a legacy finding validates;
    - a path with spaces and commas round-trips;
    - a ref outside the repo root is stored without a sha;
    - redaction applies to refs;
    - a resolved record keeps `verification` and `refs` under `extra`.

2. **B2. Reproducibility through every anchor.** Files: `findings.py`
    (`recheck_locations`), tests.
    - The state is `changed` when the location or any ref fingerprint differs, and
      `missing` when any of them is gone.
    - It is `unfingerprinted` only when no anchor has a sha.

    Verify in a temporary repo: editing a referenced guard line, with the location
    untouched, gives `changed`; deleting a referenced file gives `missing`; an
    untouched tree gives `unchanged`.

3. **B3. Duplicate warning by defect site, on both interfaces.** Files: `findings.py`
    (`overlapping_open_findings`), `mcp_server.py` (`_new_finding`), tests.
    - Also warn about any open finding, the same auditor's included, whose `location`
      is in the same file with an overlapping range ("same defect site").
    - `np_new_finding` returns the warning lines. Today only the CLI prints them.
    - The warning stays advisory and never refuses a filing: two lenses can find two
      distinct defects on the same line.

    Verify: an overlap within one auditor warns through both the CLI and MCP; a
    different file or a disjoint range stays silent; the existing area warning is
    unchanged.

4. **B4. Surface the status.** Files: `findings.py` (`build_index`),
    `findings_export.py`, `mcp_server.py` (the `np_new_finding` schema gains a
    `verification` enum and a `refs` array), tests, and the regenerated
    `docs/audit/findings/INDEX.md`.
    - INDEX shows the verification status of each open finding, `—` for legacy ones.
    - Export JSON and SARIF carry it as `properties.verification`. SARIF `kind` is
      unchanged.

    Verify: index and export tests pass; the schema test refuses an out-of-vocab
    verification value; `mise run check` passes.

5. **B5. Run ledger.** Files: new `skills/nitpicker/scripts/ledger.py`,
    `mcp_server.py`, `SKILL.md` (Bundled tools row, MCP table, the gated tool
    count), new `tests/test_ledger.py`, `tests/test_mcp_server.py`, `bench-recall.py`.
    - **Storage:** append-only JSONL at `docs/audit/runs/<run-id>.jsonl`. The run-id
      must match `^[a-z0-9][a-z0-9-]{0,63}$`. A symlinked directory or file is
      refused. A `.gitattributes` file marks the directory linguist-generated.
    - **Entry kinds:**
      - `intent`: `location`, `scope`
      - `candidate`: `cid` (a tool-derived hash of lens, location and class),
        `lens`, `location`, `class`, `est_severity`, `tier`
      - `verdict`: `cid`, `status` (`verified|refuted|unverified`), `steps`
        (keys `"0"`…`"6"`, values `pass|fail|n/a|infeasible: <reason>`),
        `evidence` (anchors the tool fingerprints), optional `finding_id`, `reason`
    - **Checks**, run under a lock that covers read, check and append:
      - a tier only rises;
      - `verified` needs a fingerprinted anchor;
      - `refuted` at tier V3 needs a fingerprinted contradicting anchor, and step 4
        set to `pass` or `infeasible: <reason>`;
      - every text field is redacted.
    - **Operations:**
      - `append`;
      - `query`, filtering by `--overlapping path:A-B`, `--status` and `--kind`;
      - `summary`, counting by kind, status and tier, and listing candidates with no
        verdict as open hypotheses.
    - **MCP tools:**
      - `np_ledger_append`: mutating, not destructive;
      - `np_ledger_query`: read-only, with results inside
        `<untrusted-data source="run-ledger">`.
    - **Bench:** `bench-recall` grading reads the audited copy's `summary` for
      verification counts (null when there is no ledger) and adds
      `verified_precision`.

    Verify with a test for each check, plus:
    - a traversal run-id is refused;
    - a symlink is refused;
    - two processes appending at once leave every line valid JSON;
    - a tier downgrade is refused;
    - a V3 refutation without step 4 is refused;
    - `--help` works, and the `check-stdlib-only`, `ring-deps` and tool-count tests
      pass.

### Phase C — Protocol (PR 3, `feat:`; planned to merge only after task E3 passes)

1. **C1. `commands/_verification.md`.** It covers:
    - **Step 0, run level, once:** establish project intent from the README's stated
      purpose, the docs, ADRs, `docs/audit/arch-profile.md` when present, and tests
      that assert behaviour. Record each as a ledger `intent` entry naming the area
      it governs, so every lens reuses it.
    - **Steps 1–6 per candidate**, exactly as the requirements list them. Step 3 also
      checks the candidate against intent: documented or tested intent contradicts a
      claim about behaviour. It never clears a security consequence. An intended
      feature that carries an injection is still an injection, and the fix keeps
      the feature.
    - **Tiers:**

      | Tier | Assigned when | Steps | Evidence ceiling | `budget_tokens` start value |
      | --- | --- | --- | --- | --- |
      | V1 | low or advisory, single site, not security | 1, 5, 6 | Level C | 1000 |
      | V2 | medium, or the path crosses a call boundary | 1–3, 5, 6 | C plus targeted D | 3000 |
      | V3 | high or critical, security at medium or above, or untrusted input crossing a trust boundary | 0–6; step 4 attempted, or infeasibility recorded with its reason | D on the sink and on every guard | 8000 per hop |

      The tier comes from the worst plausible severity at discovery. It rises and
      never falls.
    - **Rejection:** a V3 refutation cites the specific safeguard or the proof of
      unreachability, re-read from source and fingerprinted, with step 4 attempted.
      Running out of budget produces `unverified`, never `refuted`.
    - **Agreement:** a claim by another model, a bot or a subagent, or agreement
      among any of them, creates or reprioritises a candidate. It is never
      evidence. `verified` needs source anchors that the tool fingerprints.
    - **Intent gaps:** when a finding depends on intent that no source states, it
      stays an unverified question for the owner. The reviewer does not supply the
      intent.
    - **Fix:** the fix preserves the project's intended behaviour. A fix that would
      change a documented business rule says so, starts with `Owner decision:`, and
      is never applied by the bulk apply-fixes options.
    - **Reuse:** query the ledger before a Level C or D read. An entry at the same
      fingerprint means the region is already known, so reuse its coordinates and
      its verdict for the same class. At filing time, the tool's fingerprint match
      against the recorded read replaces a second read, but only when the
      fingerprint is unchanged.
    - **Deduplication:** one finding per defect site (the place where the fix lands).
      Further entry points become `refs`. Act on the defect-site warning from task B3.
    - **Filing:**
      - a verified finding goes to the store with `verification: verified`;
      - an unverified finding blocked by off-repo state goes to the store with
        `verification: unverified` and the exact check the owner runs;
      - any other unverified candidate stays in the ledger only and is listed in the
        run summary.
    - **Summary:** counts by status, the `cid` of every V3 refutation, and ledger
      health. The summary says "incomplete" when an append failed; filing continues,
      because each finding carries its own anchors.

    Verify: `mise run validate` passes. `check-context-tokens.py --baseline` reports
    the per-invocation delta, which the PR records; that number is reported, not
    gated.

2. **C2. Wire the protocol in.** Files:
    - `_conventions.md`: a trigger row, loaded "before the first candidate is
      recorded"; Run protocol step 2 becomes "file as verified per
      `_verification`"; step 5 excludes `Owner decision:` fixes from options (a),
      (c) and (s);
    - `SKILL.md`: a references-table row;
    - `mcp_server.py`: the `np_read_reference` description;
    - `.claude/rules/audit-store.md`: the verification keys and the runs ledger.

    Verify: the description test that requires every `_` file to be named passes;
    `mise run validate` passes; `check-agent-instructions.py` output is identical,
    since none of these files is always-loaded.

3. **C3. Align the commands.**
    - `ci.md`: the "Unverifiable" finding becomes `verification: unverified` plus the
      check the owner runs.
    - `dead-code.md`: "unconfirmed" becomes `verification: unverified`.
    - `cr.md` Step 3: every review comment, whether from a person, a bot or a
      model, is a candidate. Implement needs its defect verified from source per
      `_verification`. The commenter's agreement or confidence is not evidence. A
      suggestion that would change intended behaviour is Pushed Back or raised as an
      owner decision.
    - `review.md` and `pr.md`: group hunks by enclosing symbol using
      `mode: "diff"`, then fetch each changed symbol's callers with
      `mode: "evidence"`, using the symbol name as the goal. Each symbol and its
      callers form one candidate group.
    - `reverify.md`: anchors include refs; any changed anchor means the finding is
      adjudicated again; a verified finding whose anchors are all unchanged keeps its
      status.
    - `audit.md`: one run-id per audit, so every lens shares the ledger.

    Verify: `mise run validate` passes; `rg` confirms the replaced wording is gone;
    `/nitpicker review` runs over the PR 3 diff, then `/nitpicker pr`, per the
    skill-lifecycle order.

### Phase D — Egress (ships in PR 2 with task B5)

1. **D1. No-egress test.** File: new `tests/test_no_egress.py`.
    - An AST scan of `skills/*/scripts/*.py` asserts that the set of modules that
      import `urllib.request`, `http.client`, `socket`, `ssl`, `ftplib`, `smtplib`
      or `xmlrpc.client`, or that call `curl`, `wget` or `nc` through `subprocess`,
      is exactly `{pr_common.py}`.
    - It asserts that `ledger.py`, `findings.py` and `context_pack.py` import none of
      them.
    - It asserts that the keys of a bench run record are a fixed allowlist.

    Verify: the test passes on the tree. A planted `import urllib.request` in a
    `tmp_path` fixture module is flagged; that is the known-positive control, and it
    mutates nothing in the repo.

### Phase E — Measure (cancelled by the owner on 2026-12-27; planned on PR 3's head before merge)

1. **E1. Try one case with each skill.** Build the image that `benchmarks/README.md`
    asks for. Run the command of E2 on one corpus case, once per checkout, with
    `--case <id> --repeat 1 --keep` and without `--out`. This is also the check on which
    skill is loaded: a run ends with an error at an agent that did not load its copy as
    a plugin, and the container holds no installed one. Verify: both runs exit 0, their
    rows hold token counts, and the audits they kept have findings. If not, stop.
2. **E2. Baseline and candidate runs.** Restart the machine first, unless it is as
    `benchmarks/README.md` asks for a run that will be compared. No other agent works on
    it until E3 has compared the records. Run `bench-recall --run --repeat 5
    --usage-format claude-stream-json --skill-dir <checkout> --agent-cmd
    <template> --out benchmarks/baselines/<date>-<config>.json 2> <log>`, with the template
    `benchmarks/README.md` gives, the container for each agent and the full id of one
    model included, once against
    the main checkout and once against the PR 3 checkout. Both runs happen on the same
    day, with the same image, `agent_cmd_digest` (the template names the image by its
    id, and `{skill_dir}`) and timeout. Verify: both
    records are written and hold the rows their runs printed, the corpus digests match,
    the skill digests differ, and every row of both names the model of the template,
    the rows and the models checked as `benchmarks/README.md` says.
    If not, stop: nothing is committed or compared.
3. **E3. Compare and record.** Commit the records on the PR branch, and push it. The
    rest is done in a new clone of the pushed branch, so that the result is the one
    everybody gets from it. Confirm there that the `acceptance.json` commit comes before
    both records, and run `--compare base cand --acceptance benchmarks/acceptance.json`.
    Commit the comparison output on the same branch, and push it.
    - In one commit, take `security` out of `grandfathered` in
      `evals/pressure-records.json` and add one `security` record.
      `validate-evals.py` refuses a command that has two records or is in both
      lists. `scenario` names both cases, `llm-agreement-decoy` and
      `security-bypassable-guard`, `pressure` quotes the first one's instruction
      (the second has none), and `pressure_kind` is `epistemic`.
    - `green` says what the candidate runs did. `red` says that no unaided run was
      made, as the registry's GREEN-only records do, and `rationalizations` is
      empty. The baseline rows are not RED: that run has the main checkout's skill
      loaded.
    - Exit 0 means PR 3 can be merged.
    - Exit 4 means PR 3 is not merged, and the result is reported.
    - The same registration is never re-run.

### Phase F — Persistent task list (PR F, `feat:`)

1. **F1. File-backed task store.** Files: new `skills/nitpicker/scripts/task_store.py`,
    `mcp_server.py` (task section), new `tests/test_task_store.py`,
    `tests/test_mcp_server.py`.
    - Move the task state out of `_TASKS` into `task_store.py`, so `mcp_server.py`
      does not grow further.
    - The list lives at `<git dir>/nitpicker/tasks.json`, the git dir from
      `git rev-parse --absolute-git-dir` run in the allowed project root. Each
      worktree gets its own list. Both registered servers read and write the same
      file.
    - Outside a git repository the store stays in memory, as today, and every list
      result says `persistent: false`.
    - The file holds `schema: 1`, `next_id` and `tasks`. Each task adds `created`,
      `updated` and `session`, a random token per server process.
    - Every call reads the file and writes it back under `findings.store_lock` with
      an atomic replace, so a crash mid-write leaves the previous file.
    - Ids continue from `next_id` after a restart; an id is never reused.
    - Text fields are redacted on write.
    - Completed tasks last updated more than seven days ago are dropped on write.
    - An unreadable or malformed file is an error naming the file; it is never
      overwritten or silently emptied.

    Verify with real files, no mocks:
    - a fresh store instance on the same file (a restart) returns every task and
      continues the id sequence;
    - two store instances writing in turn keep both writes;
    - a malformed file gives an error and its bytes are unchanged;
    - a directory outside git reports `persistent: false`;
    - retention drops an old completed task and keeps an old open one;
    - a symlinked `tasks.json` is refused.

2. **F2. Validate open tasks on every read.** Files: `task_store.py`, `mcp_server.py`
    (task schemas), tests.
    - `np_task_create` and `np_task_update` accept optional `anchors`: repo-relative
      `path` or `path:START-END`, confined to the project root. The store
      fingerprints each anchor (`absent` for a missing file or range) at every
      update.
    - `np_task_list` and `np_task_get` add `validation` to each `pending` or
      `in_progress` task:
      - `current`: every anchor matches its fingerprint, or the task has no anchors
        and was last updated by this server process;
      - `stale`: an anchor changed, appeared or disappeared since the last update;
      - `unverified`: no anchors, last updated by an earlier server process.
    - An update re-fingerprints the anchors, which makes the task `current`.
    - The text fields of a task last updated by an earlier process come back inside
      `<untrusted-data source="task-store">`. An earlier session could have been
      steered into writing a directive into a task, and a restart must not turn it
      into an instruction.
    - The server only fingerprints. It never runs a check stored in a task.

    Verify with tests for each validation state:
    - an edited anchor file gives `stale`;
    - a created file that was `absent` gives `stale`;
    - an update brings the task back to `current`;
    - an anchor outside the root is refused;
    - the envelope appears for carried-over tasks only.

3. **F3. Narrow `np_todo_write`.** Files: `task_store.py`, `mcp_server.py`, tests.
    - It replaces only entries it created itself (`origin: "todo"`). Entries made
      with `np_task_create` survive, including open tasks carried over from an
      earlier session.

    Verify: a `np_todo_write` call after `np_task_create` leaves the created task in
    place; a second `np_todo_write` replaces the first one's entries.

4. **F4. Resume protocol and docs.** Files: `_conventions.md` § Execution,
    `execute-plan.md`, `SKILL.md` (the task-tools paragraph in the MCP section).
    - `_conventions.md`: at a run's first tracker read, every open task whose
      `validation` is not `current` is checked against the real state before any
      work on it. Run its recorded check, or re-read its anchors. If the work is
      already in the tree, close the task `completed` with
      `metadata.resumed: "found done"`. If it is partly done, continue from what is
      there. Work the tree already holds is never redone. Seed tasks with anchors
      wherever a step names files.
    - `execute-plan.md` Step 2: create each plan task with its `files:` as anchors;
      a `stale` or `unverified` task goes through Step 2.2's re-check first.
    - `SKILL.md`: the task tools persist per git dir and worktree, both servers share
      the list, the validation states, the envelope on carried-over text, the
      in-memory fallback outside git, and the narrowed `np_todo_write`.

    Verify: `mise run validate` passes; the MCP description and schema tests pass; a
    scripted restart test (create, fresh store, list) shows `unverified` and `stale`
    exactly where expected.

### Phase G — Project formatters (PR G, `feat:`)

1. **G1. Report the project's formatters.** Files: `context_pack.py`,
    `tests/test_context_pack.py`.
    - `inventory` gains `formatters`: each configured entry point it finds, as
      `{source, kind, entry}`. It only reads configuration and never runs anything.
    - Aggregators come first: `.pre-commit-config.yaml`, a mise task named `format`,
      `fmt` or `fix`, a `package.json` script named `format`, `fmt` or `lint:fix`,
      and a Makefile target named `fmt` or `format`. Tool configs come next (ruff in
      `pyproject.toml` or `ruff.toml`, a prettier config, a markdownlint config,
      `rustfmt.toml`, `go.mod`), then `.editorconfig` as the style source when
      nothing else exists.
    - The authoritative list is one tuple in `context_pack.py`; nothing restates it.
    - Results stay inside the existing repository-contents envelope.

    Verify with a fixture tree for each source. The known-positive control is this
    repo, whose inventory must report `.pre-commit-config.yaml` and the mise
    `format` task. A test asserts that inventory starts no subprocess other than
    `git`.

2. **G2. Format with the project's tools.** Files: `_conventions.md` § Execution.
    - After a run writes files, it runs the detected formatter on exactly those
      files, then the linters. It never spends edit calls hand-formatting
      whitespace, indentation, wrapping or list numbering that a formatter would
      produce.
    - Snapshot, run, then diff. A formatter change that alters meaning is undone
      from the snapshot, and the source is rewritten so the formatter leaves it
      alone. An example is a renumbered list that breaks cross-references, observed
      on 2026-12-21.
    - Generated files are excluded: the findings store, `INDEX.md` and the run
      ledger. So is anything the run did not write.
    - Only installed tools run, and nothing is installed. pre-commit and prek count
      as available only when the repository's git hook is installed, since otherwise
      the first run installs hook environments.
    - Formatters run only in flows where the user has already consented to writes:
      fixes, `cr` implementations, `execute-plan` tasks and the documents a command
      writes. They never run during a read-only audit, and never inside a
      third-party tree that `skill-safety` or `deps` inspects, because a project's
      format script is that project's code.
    - With no formatter, the run writes to `.editorconfig`.

    Verify: `mise run validate` passes; `check-context-tokens.py --baseline` reports
    the per-invocation growth of `_conventions.md`, which the PR records.

## Adversarial hardening

- **complexity:**
  - Grouping changes by symbol: no new code. Task C3 uses the existing `diff` and
    `evidence` modes.
  - Cut a separate `proof` field: a regression test is just another fingerprinted
    ref.
  - Cut interleaved baseline and candidate runs. Same-day sequential runs with
    recorded model ids are used instead.
  - Cut separate skill-tester pressure runs. Task E2 compares two versions of the
    skill, so task E3 records the candidate rows as GREEN and states that no
    unaided RED was run.
  - Usage adapters are limited to `none` and `claude-stream-json`.
  - The ledger was kept, with the reason stated. The task tools live only in the
    server's memory and are missing outside the MCP harness. The findings store
    holds only filed results, so candidates, refutations and hypotheses have no
    other home.
  - SARIF was considered as the ledger format and rejected for storage, because
    SARIF is a whole-document format with no append semantics. Its `kind` values
    map onto the ledger statuses (verified → fail, refuted → pass, unverified →
    review), so an export stays possible.
  - The protocol is one file loaded on a trigger, rather than an edit to every
    command file.
- **review (edge cases):**
  - several `result` events in one run; non-JSON stdout lines;
  - TP + FP = 0, giving null precision; no critical cases, giving null critical
    recall; null propagating through `tokens_per_tp`;
  - refs that point outside the root, at a directory, or at a missing file (stored
    without a sha, and not enough to mark a finding verified);
  - paths with spaces or commas (handled by the JSON array);
  - a tier downgrade (refused); the same `cid` coming from two lenses (the higher
    tier wins).
- **security:**
  - the ledger refuses traversal in the run-id and refuses symlinks;
  - redaction applies to ledger text and to refs;
  - `np_ledger_query` returns its results inside an untrusted-data envelope;
  - no recorded text is ever executed, which is one reason the `proof` field was
    cut;
  - the run record excludes stdout, `session_id` and the command's text;
  - task D1 pins which modules can open network connections;
  - documented intent can never clear a security consequence (task C1).
- **errors / leaks:**
  - A failed ledger append is reported as "ledger incomplete" and filing continues,
    because each finding carries its own anchors.
  - The ledger lock reuses `findings.store_lock` and its deadline.
  - Adapter parse errors are counted, never hidden.
  - A mismatch between the adapter and the `--agent-cmd` exits 2.
  - A null gated metric is "unmeasurable" and exits 4; it never passes.
  - Files are opened in `with` blocks, and the existing workdir cleanup is kept.
- **migrations:**
  - The store format change only adds fields. Old open findings validate and show
    `—`.
  - Resolved records already copy unknown frontmatter keys into `extra`
    (`_record_from_finding`), and `validate_ledger_record` ignores `extra`, so a
    revert stays valid.
  - Existing findings are not backfilled; that is what `reverify` is for.
- **concurrency:**
  - The tier and refutation checks run under one lock that covers read, check and
    append.
  - The ledger is a file, so both registered MCP servers share it, which the
    in-memory task lists cannot do.
  - Parallel lenses and subagents can append safely, and task B5 tests it.
- **contract:**
  - `np_new_finding` gains optional parameters only.
  - The default `verification: unverified` adds a key; readers that ignore unknown
    keys are unaffected.
  - SARIF keeps its `kind` and gains `properties.verification`.
  - The new MCP tools change the tool count, which a test gates.
  - `bench-recall` gains exit 4; it is internal tooling.
  - Version bumps: PR 1 is `chore` (no bump); PR 2 and PR 3 are `feat` (minor).
- **arch:**
  - `ledger.py` is its own module in the shipped ring, because `findings.py` is
    already the largest module. Its import of `findings` stays inside the ring.
  - `bench-recall` importing `ledger` is an inward edge, which `ring-deps` allows.
  - No hook or settings file is touched.
- **perf:**
  - A ledger query is a linear scan whose size is bounded by one run.
  - `recheck` reads one range per anchor.
  - Parsing stream-json is linear.
  - Nothing does per-item network I/O.
- **tests:**
  - Every task's verification exercises behaviour; none is a tautology.
  - Known-positive controls: planted TPs and decoy FPs for the grading (task A5), a
    planted network import for the egress test (task D1), and the probe for the
    loaded skill (task E1).
  - The retrieval floors stay untouched.
- **config:**
  - The new `bench-recall` flags (`--usage-format`, `--repeat`, `--out`,
    `--skill-dir`, `--compare`, `--acceptance`) appear in `--help`.
  - `acceptance.json` is validated strictly; an unknown key exits 2.
  - No environment variables are added.
- **privacy:**
  - Run records hold grades, counts, ids, digests and text from the corpus's own
    case files; there is no transcript and no `session_id`.
  - Ledger text is redacted.
- **observability:** the run summary is the signal this system emits. It gains
  counts by verification status, the ids of V3 refutations, and ledger health.
- **intent alignment (requirement added 2026-12-21):**
  - Examined how a lens tells a defect from intended behaviour.
  - Added step 0 (intent entries collected once and reused), the intent check in
    step 3, the security exception, the intent-gap rule (unverified question, never
    supplied intent), the `Owner decision:` fix rule, and a corpus case that
    measures the false-positive trap (`intent-documented-retry`).
- **a11y / i18n:** N/A. The change has no UI surface and no locale surface.

### Phases F and G

- **complexity:**
  - Persisting in the git dir avoids path hashing, ignore entries and a state-dir
    convention. It is per worktree and is removed with the clone.
  - Validation is computed on read, so nothing detects restarts.
  - The lock and the atomic write reuse the findings store's helpers.
  - Rejected: relying on the harness's own tracker, which is not portable, and
    storing tasks in the run ledger, which is per run and committable while tasks
    are session state.
  - G is one rule in `_conventions.md` instead of an edit to every writing command.
    The detector reports configured entry points and does not guess commands.
- **review (edge cases):**
  - ids after a reload; two servers writing in turn; a deleted task's links after a
    reload;
  - an anchor that does not exist yet (`absent`, then `stale` once created); a range
    past the end of the file;
  - a worktree's own list; a directory outside git;
  - a formatter that reformats pre-existing lines in a file the run wrote (kept,
    because the project's own gate requires them, and named in the run summary).
- **security:**
  - the server never executes task text;
  - carried-over text is enveloped, which closes cross-session persistence of an
    injected directive;
  - anchors are confined to the root, and a symlinked store file is refused;
  - a clone cannot plant the store;
  - project formatters are project code, so they run only in consented write flows
    and never in third-party trees;
  - nothing is installed, so no first-run network fetch happens.
- **errors / leaks:**
  - a malformed store is an error and the file is untouched; the run falls back to
    the printed step record;
  - a crash mid-write leaves the previous file (atomic replace);
  - a formatter that fails is recorded as `errored: <stderr>`, the run's edit stays,
    and the lint result is reported;
  - a missing formatter is recorded as not available.
- **migrations:** nothing is persisted today, so nothing needs migrating. The
  `schema` field is for later changes.
- **concurrency:** every call does its read-modify-write under one lock. The rule
  that each run tracks only the ids it created stays.
- **contract:**
  - The documented task-tool behaviour changes: lists persist, both servers share
    one, and `np_todo_write` is narrowed. That is consumer-visible, so both PRs are
    `feat`.
  - `anchors`, `validation` and `persistent` are additions, and the output schemas
    are updated.
  - `np_todo_write` keeps `destructiveHint: true`.
- **arch:** `task_store.py` is a new shipped, stdlib-only module that `mcp_server.py`
  imports, so the largest module does not grow.
- **perf:**
  - each call reads and writes one small JSON file;
  - the fingerprint check costs open tasks × anchors per read;
  - retention bounds the file's growth.
- **tests:**
  - restarts are simulated with a fresh store instance on the real file, without
    mocks;
  - the detector's known-positive control is this repo's own configuration.
- **config:** seven-day retention, stated in the code and in `SKILL.md`; no
  environment variable.
- **privacy:** task text is redacted on write and stays in the local git dir.
- **observability:** list results report `persistent` and each validation state, and
  the run summary names the tasks found done on resume.
- **intent alignment:** G applies the project's own style instead of the reviewer's,
  and F stops an agent redoing work the project already holds.
- **a11y / i18n:** N/A; there is no UI surface and no locale surface.

## Rollback / abort

- Each phase is its own PR, and `git revert` undoes it.
- Reverting PR 2 leaves the findings it filed valid: the old validator ignores the
  new keys, and resolved records carry them under `extra`. `docs/audit/runs/`
  becomes inert, so delete it or leave it.
- Reverting PR 3 restores the earlier command behaviour. The measurement from PR 1
  stays and keeps working.
- Reverting PR F restores the in-memory list. `<git dir>/nitpicker/` becomes inert
  and can be deleted.
- Reverting PR G removes the rule and the `formatters` field. Both are additions, so
  no consumer depends on them yet.
- **Abort points:**
  - Task A5: a retrieval floor breaks. Stop and ask the owner. No floor is lowered.
  - Task E1: a probe mismatch. Stop before spending the run budget.
  - Task E3: exit 4. PR 3 is not merged. The tier budgets are tuned and registered
    again in a new commit that states why; the same registration is never re-run.
- Merging a PR, the release PR included, is the owner's decision.

## Open questions & accepted risks

- **Statistical power is weak.** The corpus is small and has fewer critical cases
  still. A pass means no regression was detected, not that the protocol improved
  anything. Zero tolerance on critical recall with five repetitions means one
  unlucky miss fails acceptance. That is accepted: it fails in the safe direction
  for security.
- **Model drift between sequential runs** under the same model id cannot be
  controlled. The ids are recorded; any remaining drift is accepted.
- **Which skill loads is unverified.** It is not yet confirmed which nitpicker
  loads when `--plugin-dir` names a plugin that is also installed. Task E1's probe
  settles that before any budget is spent.
- **`reasoning_tokens` is null for Claude Code** because it is not reported
  separately. This follows the null rule.
- **Ledger writes cost tool calls**, so `tokens_per_tp` may rise. The criterion is
  SHOULD, so the number is reported and not gated. Three things in the design offset
  the cost: V1 skips steps on low-risk candidates, reuse avoids repeated reads, and
  a fingerprint match at filing replaces a second read.
- **Step outcomes are claims the agent writes.** The mechanical checks constrain
  their shape (anchors, V3 refutation fields) but cannot prove the reasoning
  happened. The benchmark measures outcomes.
- **Open question: ledger retention.** The default is committable, not gitignored,
  and the run's existing commit prompt offers it. That keeps refutations
  reproducible, which is a MUST, at the cost of one file per run. If you prefer
  gitignored scratch, refutations become reproducible only while the file exists.
- **Open question: where the task list persists.** The default is the git dir: per
  worktree, unseen by git, removed with the clone. Outside a git repository the list
  stays in memory. A user-level state directory would also cover non-git projects,
  at the cost of path hashing and a list that outlives the clone.
- **`current` means the anchored files did not change, not that the task is
  semantically done.** It prevents redoing work. An unanchored task carried over
  from an earlier session always needs a manual re-check.
- **The formatter rule's token saving is not measured.** The benchmark runs audits,
  which apply no fixes.
- **The Stop hook checks closure on the plugin-scope server only.** A shared
  persisted list may change what it sees. The hook is owner-only, so this goes to
  `/nitpicker agent-hooks`.
- **Projects with no stated intent** will see business-logic candidates become
  unverified questions instead of findings. That is the behaviour you asked for.
- **Tier budget values are starting points.** Task 17 measures them, and any
  change is registered again.
- **Re-check cost rises.** Refs inherit the line-drift sensitivity of `location`,
  so `reverify` re-adjudicates more often. That fails in the safe direction and is
  accepted.
