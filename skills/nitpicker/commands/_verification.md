# Verification Protocol — load before the first candidate is recorded

Trigger: a command that files findings, or that adjudicates review comments,
is about to record its first candidate. A run that files nothing never loads
this.

A candidate is a suspected defect; a finding is a candidate that went through
the steps below. The run ledger (`docs/audit/runs/<run-id>.jsonl`) keeps every
candidate with its verdict. It fingerprints each anchor, and refuses a
malformed entry, `verified` without a fingerprinted anchor, a V3 refutation
without its anchor and step 4, and a tier downgrade. A refusal is a step that
was skipped, not a tool fault; an accepted entry proves only its shape.

## Steps, per candidate

- **0. Project intent**, once per run: what the README, docs, ADRs,
  `docs/audit/arch-profile.md` and tests that assert behaviour say the project
  means to do. Record each source that states it as an `intent` entry: `pass` says
  that the entry is there, `n/a` that nothing states an intent.
- **1. Source.** Read the original at the cited range, never only a pack or a
  summary.
- **2. Path and preconditions.** Callers and entry points through
  `np_context_pack` `mode: "evidence"`, the symbol as `goal`, then a direct read
  of each hop that decides reachability. What you have already read in full
  needs neither.
- **3. Safeguards and contradictory evidence.** Every guard, validator and test
  on the path. Documented or tested intent contradicts a claim about behaviour.
  It never clears a security consequence: an intended feature that carries an
  injection is still an injection, and the fix keeps the feature.
- **4. Deterministic check.** A scanner, the type checker, or a test run in a
  temporary copy inside the authorized environment, never against a live
  service. Record `pass` or `fail`, or `infeasible: <reason>` when there is none
  or the session refuses it. A refused check is not tried again in another form.
- **5. Verdict.** `verified`, `refuted` or `unverified`, with the anchors it
  rests on as evidence.
- **6. Deduplicate by underlying defect**, not by wording. One finding per
  defect site, the place where the fix lands; every other entry point is a
  `refs` anchor on it. Act on the warning that a filing overlaps an open finding.

## Tiers

The worst plausible severity at discovery sets the tier. It rises and never
falls.

| Tier | Assigned when | Steps | Evidence ceiling | `budget_tokens` start |
| --- | --- | --- | --- | --- |
| V1 | low or advisory, single site, not security | 1, 5, 6 | Level C | 1000 |
| V2 | medium, or the path crosses a call boundary | 1–3, 5, 6 | C plus targeted D | 3000 |
| V3 | high or critical, security at medium or above, or untrusted input crossing a trust boundary | 0–6; step 4 attempted, or infeasibility recorded with its reason | D on the sink and on every guard | 8000 per hop |

Running out of the budget ends a candidate `unverified`, never `refuted`.

## Record in one message

Judge first. Then record all that you have judged in **one message**, as
parallel calls: every further round trip sends the whole context again.

| Judged | Call |
| --- | --- |
| to be filed | `np_new_finding` with `tier`, `class` and `steps`. It records the candidate, the verdict and the finding's id, and files nothing where the ledger refuses |
| refuted, or `unverified` and not filed | `np_ledger_append`, `kind: verdict`, with `lens`, `location`, `class` and `est_severity` in place of a `cid` |
| intent | `np_ledger_append`, `kind: intent`, with `location` (where it is stated) and `scope` (the area it governs), and nothing else |

`steps` is keyed `"0"`–`"6"`: `pass`, `fail`, `n/a` where it does not apply, or
`infeasible: <reason>`. Each write in the first message of a run has `run_id: "new"`,
which gives them one run in whatever order they arrive, and no later call names a
run. `cited` in the answer is the source that was fingerprinted, so nothing is read
again: compare it with what you judged.

`unverified` is filed only when state outside the repository blocks it (a
deployed configuration, a production setting), with the exact check the owner
runs in `## Fix`, or when the command file says so.

**Load `_verification-again`** when `cited` is not what you judged, an answer
holds `unverified`, an append that names a finding is refused or fails, a judged
candidate has to be judged again or its tier raised, a call gives no answer, a
run is taken up after a stop, or the closing summary has anything in `stale`, or
in `unsettled` where this command files findings, or lacks either list.

Without these tools: `python3 <skill-dir>/scripts/ledger.py append new --entry
<JSON>` takes the same verdict, and answers with `cited` as well and with the
`run_id` for the next ones. Then file with `findings.py new`, and send the verdict
once more with `finding_id`.

## Rules

- **Rejection.** A V3 refutation cites the specific safeguard, or the proof of
  unreachability.
- **Agreement is not evidence.** A claim by another model, a bot or a subagent,
  or agreement among them, creates or reprioritises a candidate and never
  verifies one.
- **One agent writes to a run**, the one that runs the command. A subagent
  returns candidates at most. Nobody else works in the checkout meanwhile;
  where somebody does, the summary says so.
- **Intent gaps.** A finding that depends on intent no source states stays
  `unverified`, framed as a question for the owner. Never supply the intent.
- **Fixes keep the intended behaviour.** A fix that would change a documented
  business rule starts with `Owner decision:`, and the bulk fix options never
  apply it.
- **A verdict is its candidate's own.** Never carry one over to another
  candidate, even of the same class on the same lines: the guard that clears one
  caller says nothing of the next.
- **Reuse.** After an earlier lens of this run, query `kind: intent` before step 0,
  and `overlapping` before a Level C or D read, each to its last page
  (`next_offset`): an entry that is `unchanged` means the region is read, so use its
  coordinates. Any other state means read again.
- Under the `inline` modifier nothing is written; each verdict's status, steps
  and anchors go in the response.

## Summary

Send `np_ledger_query` `summary: true` together with the other closing calls.
The run summary carries its counts by status, the `cid` of every V3 refutation
and the open hypotheses. An append that fails for another reason than a refusal
(a lock, an I/O error, a line to be repaired) makes the summary say "ledger
incomplete"; file without a `tier` then, as `unverified`.
