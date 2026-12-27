# Verification Protocol — load before the first candidate is recorded

Trigger: a command that files findings, or that adjudicates review comments,
is about to record its first candidate. A run that files nothing never loads
this.

A candidate is a suspected defect; a finding is a candidate that went through
the steps below. Every step is recorded in the run ledger
(`docs/audit/runs/<run-id>.jsonl`): `np_ledger_append` and `np_ledger_query`
where the session has them, else `python3 <skill-dir>/scripts/ledger.py
append|query|summary`. The ledger fingerprints every anchor and refuses a
malformed entry, a candidate that supplies its own `cid`, a verdict for a
candidate the run does not hold or for another tier than the candidate has now,
a `verified` verdict with no fingerprinted anchor, a V3 refutation without its
anchor and step 4, and a tier downgrade. A refusal is a step that was skipped,
not a tool fault; an accepted entry proves only its shape.

**Run id.** One per run: `<command>-<yyyymmdd>-<hhmm>-<xxxx>` in UTC, lowercase.
`<xxxx>` is what `python3 -c 'import secrets; print(secrets.token_hex(2))'`
prints, never made up: two runs that start in one minute would otherwise share a
ledger. One agent writes to a run and files its findings: the one that runs the
command. What a subagent returns is a candidate at most, and that agent verifies
it. Nobody else works in the checkout meanwhile: the checks below see cited source
that changed, not source that changed and changed back. Where somebody does, the
summary says so. Under the `inline` modifier nothing is written; each verdict's
status, steps and anchors go in the response instead.

## Step 0 — project intent, once per run

Before the first candidate, establish what the project means to do: the
README's stated purpose, the docs, ADRs, `docs/audit/arch-profile.md` when
present, and tests that assert behaviour. Record each source as an `intent`
entry: `location` is where the intent is stated, `scope` is the area it
governs. Every lens reuses them; query `kind: intent` before reading any of
these again.

## Steps 1–6, per candidate

1. **Confirm the affected source location.** Re-read the original at the cited
   range — never a pack or a summary — and record the `candidate`: `lens`,
   `location`, `class`, `est_severity`, `tier`. Keep the `cid` it returns.
2. **Establish the relevant execution path and preconditions.** Callers and
   entry points through `np_context_pack` `mode: "evidence"`, the symbol as
   `goal`, then a direct read of each hop that decides reachability.
3. **Check applicable safeguards and contradictory evidence.** Every guard,
   validator and test on the path. Check the claim against intent too:
   documented or tested intent contradicts a claim about behaviour. It never
   clears a security consequence — an intended feature that carries an
   injection is still an injection, and the fix keeps the feature.
4. **Use deterministic analysis or isolated regression tests where feasible.**
   A scanner, the type checker, or a test run in a temporary copy — inside the
   authorized environment, never against a live service. Record `pass` or
   `fail`, or `infeasible: <reason>` when no such check exists.
5. **Assign a verification status and record supporting evidence.** A
   `verdict` with `status` (`verified`, `refuted` or `unverified`), `tier` (the
   one the candidate was judged at), `steps` keyed `"0"`–`"6"` (`pass`, `fail`,
   `n/a`, `infeasible: <reason>`), and `evidence`: the anchors the status rests
   on. Re-read each from source once the append is in, not before: the ledger
   fingerprints what is there at that moment. Where that is not what you judged,
   judge again. A run taken up after a stop begins with this read for its last
   verdict.
6. **Deduplicate findings by underlying defect rather than textual
   similarity.** One finding per defect site, the place where the fix lands.
   Every other entry point becomes a `refs` anchor on that finding. When
   filing warns that an open finding overlaps the site, act on it.

## Tiers

The tier comes from the worst plausible severity at discovery. It rises and
never falls; the ledger refuses a downgrade. A verdict counts for the tier it
was given at: after a rise, do the steps the new tier adds and append the
verdict again, or the candidate is reported as an open hypothesis. A verdict
refused for its tier means that the candidate was raised meanwhile: do the same,
and never only change the `tier` in the entry.

| Tier | Assigned when | Steps | Evidence ceiling | `budget_tokens` start |
| --- | --- | --- | --- | --- |
| V1 | low or advisory, single site, not security | 1, 5, 6 | Level C | 1000 |
| V2 | medium, or the path crosses a call boundary | 1–3, 5, 6 | C plus targeted D | 3000 |
| V3 | high or critical, security at medium or above, or untrusted input crossing a trust boundary | 0–6; step 4 attempted, or infeasibility recorded with its reason | D on the sink and on every guard | 8000 per hop |

A step a tier skips is recorded `n/a`. The budget is the `budget_tokens` of
each `evidence` call; running out of it ends the candidate `unverified`, never
`refuted`.

## Rules

- **Rejection.** A V3 refutation cites the specific safeguard or the proof of
  unreachability, re-read from source and fingerprinted, with step 4 attempted.
  The ledger refuses one without both.
- **Agreement is not evidence.** A claim by another model, a bot or a subagent,
  or agreement among any of them, creates or reprioritises a candidate.
  `verified` needs source anchors the tool fingerprinted.
- **Intent gaps.** When a finding depends on intent no source states, it stays
  `unverified`, framed as a question for the owner. The reviewer never supplies
  the intent.
- **Fixes keep the intended behaviour.** A fix that would change a documented
  business rule says so, starts with `Owner decision:`, and is never applied by
  the bulk fix options.
- **Reuse.** Query the ledger with `overlapping` before a Level C or D read. An
  entry whose `anchor_state` is `unchanged` means the region is already read:
  reuse its coordinates. Any other state means read again. The answer is one part
  of the entries that match: while its `next_offset` is not null, query again
  with that `offset`.
- **A verdict is its candidate's own.** Never carry one over to another `cid`,
  even of the same class on the same lines: the guard that clears one caller says
  nothing of the next. For the same `cid` the last `verdict` entry stands, while
  it is `unchanged` and at the tier the candidate has now. Any other is history.

## Filing

- `verified` → append the verdict first. A refusal names work that is still to
  do, and nothing is filed as verified before the ledger takes it. Then the store,
  `verification: verified`, the verdict's evidence as `location` and `refs`. Then
  the same verdict once more, with the returned id as `finding_id`: it is refused
  when the tier, the verdict or the cited source changed in between.
- **A filed finding follows its verdict.** When that second append is refused or
  fails, and before you judge a candidate again or raise its tier while a finding
  that any of its verdicts names, not only the last, is open, set
  `verification: unverified` in the finding's file and refresh the index. Then
  judge again, with that `finding_id` in the verdict, and look at the finding
  before you act on the result. When it is no longer open, whatever its label says,
  or no longer reads `unverified`, another session has judged it since: leave it
  as it is, and name it in the summary with both verdicts. Otherwise, on
  `verified`, file it again as above, with `findings.py new --force` and the same
  auditor, area and title: that takes the new anchors, which a label changed back
  by hand does not. On `refuted`, resolve it as `fixed` when the defect was there
  and is gone, as `invalid` when it never was.
- `unverified` and blocked by state outside the repository (a deployed
  configuration, a production setting) → the store, `verification:
  unverified`, with the exact check the owner runs in `## Fix`.
- Any other `unverified` candidate, and every `refuted` one, stays in the
  ledger only, unless the command file says to file it `unverified`.

## Summary

The run summary carries the ledger summary: counts by status, the `cid` of
every V3 refutation, and the open hypotheses. Those counts do not look at the
source, so query `kind: verdict` first, to the last page: a candidate whose last
verdict is `refuted` and not `unchanged` is judged again on an anchor that the
tool can read, or reported as open. A refusal is never a failed append: do the
step the refusal names and append again. Only an append that fails for another
reason (a lock, an I/O error, a ledger with a line that has to be repaired) makes
the summary say "ledger incomplete"; filing continues, as `unverified`, because
each finding carries its own anchors.
