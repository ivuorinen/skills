# Plan: Hide baselined findings by default, show and mark them with `--include-baseline`

Date: 2026-12-30 (revision 4, released as `fix:`)
Status: ACCEPTED on 2026-12-30 — implementation approved by the owner

## Goal

Listings leave baselined findings out unless `--include-baseline` (MCP: `include_baseline: true`) is given, and then mark each one. `list` always says how many there are, and `INDEX.md` marks them. `--exclude-baseline` is removed, not kept as an alias.

## Scope & constraints

- The flag exists on both `list` and `export`, and on `np_list_findings`. All three change, through the one shared function `gather_findings`.
- Only **open** findings count as baselined. `baseline.json` keeps the ids of fixed findings, so filtering on id alone would hide them from `list --status fixed`.
- `baseline.json` is written by `findings.py` only. Editing it by hand is prohibited.
- Unchanged: the `baseline.json` format, finding ids, and all output in a store without a baseline.

## Tasks

Tests come first in tasks 1–5: each new test must fail before the change.

1. **Core and `list`** — files: `skills/nitpicker/scripts/findings.py` (2901–2976, 3072, 3093, 3240, 3270), `tests/test_findings.py`
   - `gather_findings(include_baseline=False)` skips baselined open rows, or sets `"baselined": True` on them. Other rows get no new key.
   - `list --include-baseline` adds a column before the title: `baselined` or `-`.
   - Right after the open findings, `list` prints one line on stdout: `3 baselined finding(s) not shown (--include-baseline lists them)`, or `3 baselined finding(s); each one listed is marked` with the flag. The count follows `--auditor` and `--severity`. No line when it is 0, or for `--status fixed` and `invalid`.
   - verify: tests for hidden by default; shown and marked with the flag; the count line in both modes, on stdout, with stderr empty; a fixed finding whose id is still in the baseline stays listed and unmarked; `limit` counts after filtering; a damaged baseline hides nothing and warns; `--exclude-baseline` exits 2 on both subcommands.
2. **`INDEX.md`** — files: `findings.py` (`build_index` 2373, `baseline` branch 3314), `tests/test_findings.py`
   - A baselined finding's line ends with `· baselined`.
   - `baseline`, `baseline --force` and a `--clear` that removed something rewrite the index. A `--clear` with nothing to clear still creates no store.
   - verify: tests for the mark, for the index after each of those commands, and for byte-identical output without a baseline.
3. **Taking one id out of the baseline** — files: `findings.py` (`new_finding` 1909, parser 3116, id check 3142, `baseline` branch 3314), `tests/test_findings.py`
   - One helper removes an id from `baseline.json` and keeps its `created` date and the other ids. It has two callers.
   - `baseline --remove <id>` removes that id and rewrites `INDEX.md`. It takes any id in the file, also one of a fixed finding. Removing the last id leaves an empty baseline, so a later `baseline` still needs `--force`.
   - It changes nothing and exits 1 when there is no baseline, the file is damaged or the id is not in it; it exits 2 on a malformed id, or together with `--clear` or `--force`.
   - `new --force` on a resolved finding does the same removal by itself, before the ledger record is dropped and under the lock already held. This replaces the hand edit `baseline.md` asks for today.
   - verify: tests that the removed finding is listed and unmarked while the others stay hidden; the index after a removal; each refusal, with the file byte-identical; a re-opened finding is listed and unmarked; `--force` over a finding still open keeps its waiver.
4. **MCP tool** — files: `skills/nitpicker/scripts/mcp_server.py` (789–824), `tests/test_mcp_server.py` (966–1030, 2093)
   - Rename the parameter, say in the description what is left out, and give the same count line after the data block. The JSON stays an array.
   - verify: tests for default, `true` and `false`; the count line; `"false"` as a string and the old `exclude_baseline` are both refused.
5. **Export marks** — files: `skills/nitpicker/scripts/findings_export.py`, `tests/test_findings_export.py`
   - JSON: the row's `baselined` key. JUnit: `<skipped message="baselined">` instead of a failure, with matching counts. No count line, since other programs parse this output.
   - SARIF: `suppressions: [{"kind": "external", "status": "accepted"}]`. The spec wants the property on all results or none, so the others get `[]` when any result is marked.
   - verify: a test per format, plus one that output without marked rows is byte-identical to today's.
6. **Callers that need every finding** — files in `skills/nitpicker/commands/`: `_conventions.md` (Findings step 1), `reverify.md`, `agent-hooks.md`, `agent-rules.md`, `x-findings-migrator.md`
   - Add `include_baseline: true` / `--include-baseline`. Without it, a baselined finding that has been fixed is never resolved, and the migrator's counts do not match.
   - verify: every `np_list_findings` and `findings.py list` mention in `commands/` is read and is either changed or meant to use the default.
7. **Gate, conventions and docs**
   - `release-gate.md`: one plain listing replaces two; its rows gate and its count line gives the baselined total. An unreadable baseline is still reported.
   - `baseline.md`: step 2 uses the plain listing, `--remove` is documented as the way to stop waiving one finding, the hand-edit advice goes, and hand edits join the forbidden moves. `baseline` stays CLI-only.
   - The ban also goes into `_findings-store.md` (reaches every user of the skill), the existing no-hand-edit bullet in `AGENTS.md`, `CONTRIBUTING.md` and `.github/copilot-instructions.md`.
   - `README.md` and `.claude/rules/audit-store.md` describe the new default, the mark and the JUnit mapping.
   - verify: no `exclude-baseline` or `exclude_baseline` left outside tests, the ledger and the changelog; `mise run validate` passes.
8. **Whole-change check** — no new files
   - In a scratch store: file two High findings, baseline them, file a third, run the CLI line from each edited command, then `--remove` one and resolve and re-open the other.
   - Break the hide, the mark, the count, the open-only rule and the id removal one at a time (`cp` snapshot, `cmp` after restore); a test must fail each time.
   - verify: `mise run check` passes; then `graphify update .`.

## Adversarial hardening

- complexity: examined an alias for the old flag and a `baselined: false` key on every row; cut both. `--remove` and the re-open share one helper, and `release-gate` loses one of its two reads.
- review: examined ids that stay in `baseline.json` after a fix, and `--remove` on an unknown id; added the open-only rule and the refusals in task 3.
- security: examined titles that imitate a mark. In `list` the mark is a column before the title, in JSON its own key, and in the index the last field of the line.
- errors: examined a damaged `baseline.json`; it yields no ids, so everything is shown and the committed index no longer matches, which `index-check` reports.
- leaks: examined the store lock in task 3; it is reused, because taking it twice would block until its deadline.
- migrations: not applicable, since `baseline.json` and the finding files keep their format. A store with a baseline gets a new `INDEX.md` once.
- concurrency: examined a crash during re-open; the waiver goes first, so the gate can only become stricter.
- contract: examined old callers. The old flag and parameter fail loudly, and a plain `list` or `export` returns fewer findings. Owner decision: this is `fix:`, since the listing should have worked this way from the start. The PR title is `fix:` too, with no `!` and no `BREAKING CHANGE` footer.
- arch: examined where to filter and count; both stay in `findings.py`, so CLI and MCP cannot differ.
- perf: examined the added work; one small file read per listing; the count comes from the same pass over the open files.
- tests: examined the two MCP tests built on the old default; they are inverted, not deleted.
- observability: examined CI use of `export`; see the first accepted risk.
- config / privacy / a11y / i18n: not applicable, since no setting, personal data, UI or locale is touched.

## Rollback / abort

Work happens on a branch. Nothing stored changes format, so reverting the commit and running `findings.py index` restores the old behaviour.

## Open questions & accepted risks

- Accepted: a SARIF upload without the flag no longer contains baselined findings, so a code-scanning UI may close those alerts. The commit body and the PR description will say so.
- Accepted: a script that still passes `--exclude-baseline` stops with exit 2 after an update that is not marked as breaking. The error names the flag, and deleting it is the whole fix.
- Accepted: `.claude/rules/commit-types.md` would call `baseline --remove` a `feat:`. The commit body records the owner's decision, so a later `/nitpicker commits` run can see why it is `fix:`.
- Accepted: the hand-edit ban is a convention, not a block. `index-check` catches an edit that changes a mark in the index, unless the index is regenerated too.
- Accepted: the running MCP server keeps the old parameter until the session restarts. I use the CLI until then.
- Accepted: the changed command texts get no paid agent test run.
- Settled: no sub-agent definition uses the old flag, by the owner's search. `release-readiness-reviewer` blocks on open Critical and High findings from a plain `list --status open`; it will now skip baselined ones, as `release-gate` does, so it needs no edit.
