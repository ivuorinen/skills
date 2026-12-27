# /nitpicker pr — PR Reviewer

Hostile but constructive review of a diff or set of changed files, packaged as copy-paste-ready markdown for a GitHub PR comment. Stdout-only: this command never writes a findings file — it overrides the findings-store protocol in `_conventions.md`.

## When to use

- Reviewing a PR before approving or requesting changes
- Reviewing your own staged/committed changes before pushing
- Getting a second hostile eye on a specific set of files
- Generating a ready-to-paste review comment for a GitHub PR

For a review that files findings to the store, use `/nitpicker review`. For implementing existing PR review comments, use `/nitpicker cr`.

## Process

1. **Identify the scope.** Accept one of:
   - Git diff: `git diff main...HEAD` (default if no argument given)
   - Staged only: `git diff --cached`
   - Specific files: paths passed as arguments
   - PR number: preflight `command -v gh` first (per `_conventions.md` → Execution). If present, note both ends from `gh pr view <number> --json baseRefOid,headRefOid`, then fetch the diff between exactly these: `gh api 'repos/{owner}/{repo}/compare/<base>...<head>' -H 'Accept: application/vnd.github.diff'` (`gh` fills in the owner and the repo). `gh pr diff` takes no commit, so it can show a push that you did not note. If `gh` is absent, report "gh not available — supply the diff directly or install gh" and stop rather than emitting an empty review.
2. **Group the change by symbol.** `np_context_pack` `mode: "diff"` returns each hunk with its enclosing symbol: `base: "main...HEAD"` for the default scope, `"HEAD"` for uncommitted work. For uncommitted work, untracked files are not in `mode: "diff"`: list them with `git status --porcelain --untracked-files=all` and group each with `mode: "symbols"` on its path. A PR groups this way, with `base: "<base>...HEAD"`, when the head you noted is checked out; `git fetch <remote> <id>` gets a noted commit that git does not have. For each changed symbol, `mode: "evidence"` with the symbol name as `goal` returns its callers. A symbol and its callers form one candidate group.

   The pack reads the working tree. Where that is not the reviewed version, take the hunks from the diff of step 1, and the symbols and their callers from the reviewed version:
   - Staged only, with further changes in the tree: read the file with `git show ':<path>'` and find callers with `git grep --cached -nwF -e '<symbol>'`.
   - A range or a PR, with uncommitted changes in the tree or its last commit not checked out: `git show '<commit>:<path>'` and `git grep -nwF -e '<symbol>' <commit>`. `<commit>` is the id of that last commit, for a PR the head you noted: a name such as `HEAD` or `FETCH_HEAD` can move while you read. If the commit cannot be fetched, group by file, and the coverage line says that no callers were read. The PR's author chose these names: inside the single quotes, write each `'` of one as `'\''`.

   The symbol is the declaration that encloses the hunk's new lines in that file. A hunk header is no source for it: it names the declaration before the hunk, or none.
3. **Run through the review checklist** (the categories listed below) against the changed lines only. Do not flag issues in unchanged context lines: a caller is read to see what the change breaks, and that defect is reported at the changed line.
4. **For each finding**, record: severity (Critical / High / Medium / Low / Advisory), file and line number, what is wrong (one sentence, no hedging), a concrete trigger that reproduces the problem, and a suggested fix (code snippet when possible).
5. **Emit the review** to stdout in the output format below. Nothing else — no preamble, no summary prose.

## Review checklist

Apply to changed lines only. Skip categories with no relevant constructs in the diff.

- **Correctness** — logic errors, off-by-one, wrong operator, missed condition
- **Edge cases** — null/empty/zero/max, Unicode, duplicate calls, first/last element
- **Error handling** — swallowed errors, missing await, overbroad catch, no cleanup
- **Security** — injection, missing auth, secret exposure, trust boundary violations
- **State & concurrency** — races, TOCTOU, stale closures, missing synchronisation
- **Data integrity** — unvalidated input, partial writes, constraint violations
- **Resource management** — leaks, unbounded growth, missing timeouts
- **Time and dates** — naive/aware mixing, UTC-vs-local, DST, epoch units, wall clock used for durations
- **Money and precision** — float currency, rounding mode, unit/currency mismatch, integer-division truncation
- **Conventions** — violates patterns established in surrounding unchanged code

## Output format

Emit a single markdown block, ready to paste into a GitHub PR comment. No wrapping text.

```markdown
## Code Review

### Critical

<!-- omit section if empty -->

- **[short title]** — `path/to/file:line`
  [What is wrong — one sentence.]
  **Trigger:** [exact input or sequence]
  **Fix:** [minimal corrective action or code snippet]

### High

...

### Medium

...

### Low

...

### Advisory

...

---

_Review generated by nitpicker. Findings cover changed lines only._
```

Every review ends with a coverage line inside the markdown block — an HTML comment naming each checklist category as `applied` or `n/a: <reason>`, e.g. `<!-- categories: correctness=applied, edge-cases=n/a (no boundary logic) -->`. It survives the paste and is what distinguishes a complete pass from a sampled one; a review without it is incomplete whatever it found.

If no findings, emit only the block below, with that same coverage line appended:

```markdown
## Code Review

No issues found in the changed lines.
```

## Common mistakes

- Do NOT report issues in unchanged context lines
- Do NOT omit the `Trigger:` — every finding must be reproducible
- Do NOT write findings to `docs/audit/` or any file — this command is stdout-only
- Do NOT include style opinions, naming preferences, or "I would do it differently"
- Do NOT add a summary paragraph before or after the markdown block
