# /nitpicker release-gate — Findings Threshold Gate

Pass/fail gate over the findings store. Writes nothing, fixes nothing.

## When to use

Release readiness checks, CI gates, "can we ship", "run the release gate".

## Behavior

```text
1. np_list_findings with status: "open", else
   python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" list --status open
   (non-Claude agents resolve the path relative to this skill's directory)
   Findings accepted by `/nitpicker baseline` are waived: they stay open, but
   the list leaves them out and the line below it counts them. If
   docs/audit/findings/baseline.json exists and there is no such line, check
   that it is not a symlink, without reading through one, and then that it
   parses and has an `ids` list. If all hold, no open finding is baselined: the
   count is 0. If not, nothing was waived: report "baseline unreadable — no
   findings waived" and gate on the list as it is; never silently skip it.
2. Threshold: High, unless the extra instructions name another severity
   (e.g. "/nitpicker release-gate medium").
3. Any open finding at or above the threshold → report each (id, severity,
   auditor, title) and FAIL the gate.
4. None → report "release gate: PASS (threshold <level>)" with the open
   counts below threshold for visibility. When a baseline is in effect, report
   the baselined count from step 1 too, so waived debt stays visible.
```

The gate never resolves, edits, or files findings — disputes with a finding
are settled by running its auditor command, not by the gate. It never lowers
the threshold or edits the baseline to pass; pre-existing debt is waived only
through `/nitpicker baseline`. The `changed-files` modifier does not apply: the
gate always reads every open finding that is not baselined, never a diff-scoped
subset.
