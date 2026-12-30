# /nitpicker baseline — Accepted-Findings Ratchet

Snapshot the current open findings as an accepted baseline so `release-gate`
fails only on findings filed after it — adopting the toolkit on a repo with
pre-existing debt without deleting, falsifying, or hiding a single real finding.

## When to use

Turning the release gate on for the first time against a mature repo that
already has findings; "baseline the findings", "accept the current findings",
"ratchet the gate", "grandfather existing debt", "only fail on new findings". A
repo with no open findings has nothing to baseline — say so and stop.

## Mindset

Every pre-existing finding stays a real, open, visible finding: `INDEX.md` lists
it, marked, and a listing that leaves it out says how many it left out. A baseline
waives it from the gate, never from the truth. The forbidden move — in all its
disguises — is making the gate pass by changing what the store says instead of
accepting the debt honestly. A finding at a new area or title gets a new id, so
genuine new problems are never in the baseline and block the gate. Ids hash
auditor+area+title (not the finding body): a regression reusing an
already-baselined auditor+area+title reuses that id, and `findings.py` refuses
to file it. `new --force` re-opens it under that id and takes the id out of the
baseline, so the regression blocks the gate.

## Procedure

```text
1. Set the baseline:
     python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" baseline
   (non-Claude agents resolve the path relative to this skill's directory)
   Writes docs/audit/findings/baseline.json = every currently-open finding id
   plus the date, and marks each one in INDEX.md. Ask "Commit the baseline to
   git? (y/n)" — never commit silently. On yes, load `_committing` and commit
   both files with `chore: baseline pre-existing findings`.
2. Gate on new findings only:
     np_list_findings with status: "open"
     (else python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" list --status open)
   release-gate reads this: any open finding at or above the threshold whose id
   is NOT baselined fails the gate; baselined debt is waived, and counted below
   the list. include_baseline: true (CLI: --include-baseline) lists it, marked.
3. Pay down debt: resolve each as `fixed` (`np_resolve_finding`, else
   `python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" resolve <id> --status fixed`) as it is truly
   fixed — it leaves open/ and drops out of the gate on its own.
4. Stop waiving one finding, and leave the others as they are:
     python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" baseline --remove <id>
   It is an ordinary open finding again, and the gate reads it.
5. Do not re-baseline to "clean up". A resolved finding drops from the gate
   whether or not its id stays in the baseline (step 3).
   `scripts/findings.py baseline` refuses to overwrite an existing baseline —
   reset only via `--clear` then a fresh baseline, or `--force` after reviewing
   the baseline.json diff.
```

## Rules

- The baseline records ids only. It never changes a finding's status, severity,
  area, or body. A baselined finding is still `open` and still in the store.
- Adding an id to the baseline is a committed, diffable change a human reviews.
  Waiving a finding is possible but never silent and never automatic.
- `baseline.json` is never edited by hand, neither to add an id nor to take one
  out. `scripts/findings.py baseline` writes it, and keeps `INDEX.md` in step.
- The ratchet only tightens. `scripts/findings.py baseline` refuses to overwrite an
  existing baseline; resetting it (`--clear`, or `--force` on a reviewed diff)
  is a deliberate human act, never an automatic re-run.
- The gate threshold is orthogonal to the baseline. Do not lower or raise the
  threshold to hide a finding you could baseline instead.

## Common mistakes

Each is the same forbidden move — make the check pass without changing the truth
it checks:

- Resolving pre-existing findings as `invalid` or `fixed` to clear the gate: a
  false ledger record. They are neither wrong nor fixed — baseline them.
- Adding an id to `baseline.json` by hand: a waiver for one finding of your
  choice, where the command accepts the whole store as it stands.
- Lowering the gate threshold, or raising it out of reach, so the debt no
  longer trips it — this also blinds the gate to new findings at that level.
- `git rm`, `git mv` out of `open/`, editing a severity down, or gitignoring
  the store to keep findings out of the checkout.
- CI `continue-on-error`, `|| true`, or `if: false` on the gate step — a gate
  wired to always pass is not a gate.
- Running the gate only over changed files so pre-existing findings fall out of
  scope — baselining by omission, unreviewable.
- Re-baselining on every run so any new finding is instantly absorbed — the
  ratchet must only tighten, never reset forward.
