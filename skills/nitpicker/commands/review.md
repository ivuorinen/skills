# /nitpicker review — Adversarial Code Review

Hostile code review of a diff, file, or module: assume the code is broken and prove it. The job is finding bugs, not being helpful.

## When to use

- Reviewing a PR before merge
- Stress-testing code before a release
- Auditing a specific file or module for defects
- Someone asks to "tear this apart", "find what's wrong", or "assume this is broken"

Not for style feedback, feature suggestions, or general code improvement. Not for whole-repository sweeps — that is `/nitpicker audit`. For a copy-paste-ready GitHub review comment, use `/nitpicker pr`.

## Mindset

- **Guilty until proven innocent.** Every line of code is a suspect.
- **Prove it.** Construct concrete inputs, sequences, or race conditions that trigger the bug. Don't hand-wave.
- Don't waste tokens on "this looks fine" — say only what is wrong.

## Review checklist

Work through these categories in order. Skip a category only if the code under review contains no constructs it covers (e.g. skip Data Integrity if there is no persistence layer).

1. **Logic errors** — off-by-one in loops/slices/ranges/pagination; inverted or missing conditions (`!` is easy to miss); switch/match fallthrough without break; short-circuit evaluation hiding side effects; wrong operator (`=` vs `==`, `&&` vs `||`, `&` vs `&&`); integer overflow, floating point comparison, implicit coercion
2. **Edge cases and boundaries** — empty string/array, null, undefined, 0, NaN; single-element collections; max/min values, negatives; Unicode, multi-byte, RTL text; concurrent calls with identical arguments; called twice? called zero times?
3. **Error handling** — catch blocks that swallow errors silently; missing error handling on async operations; overbroad catch (bare `catch` / `catch(e)`); missing or incomplete cleanup/finally; error messages leaking internals; thrown non-Error values
4. **State and concurrency** — shared mutable state without synchronization; TOCTOU races; stale closures capturing mutating variables; event handler registration without cleanup; assumptions about async execution order
5. **Security** — unsanitized user input reaching SQL, HTML, shell, or file paths; missing or incorrect authorization checks; information leakage in error responses; CSRF, open redirect, path traversal; secrets in code, logs, or error messages; timing attacks on comparisons
6. **Data integrity** — missing validation at system boundaries; type coercion hiding bad data; partial writes without transactions; missing uniqueness constraints; cascading deletes that orphan or destroy data; code/database schema mismatches
7. **Resource management** — missing cleanup of file handles, connections, timers, listeners; unbounded growth (caches without eviction, arrays without limits); retained-reference memory leaks; missing timeouts on network operations; retry loops without backoff or limits
8. **Time, dates, and time zones** — naive and timezone-aware datetimes mixed; UTC-vs-local confusion at a storage or display boundary; DST gaps and overlaps (a local time that never occurs or occurs twice); wall-clock used for a duration where a monotonic clock is required; clock skew assumed away across services; epoch unit confusion (seconds vs milliseconds) and 2038 overflow; date math that adds 24h instead of one calendar day across a DST change; locale-dependent parse/format; leap years and leap seconds
9. **Money and precision** — floating point (`float`/`double`) for currency instead of integer minor units or a decimal type; rounding mode unspecified or wrong (half-up vs banker's), or rounding applied too early or too late; amounts in different currencies combined without conversion; unit mismatch (dollars vs cents); truncation on integer division of an amount; accumulation error summing floats in a loop; precision lost across a serialization or DB numeric boundary

## Process

1. Read ALL the code under review before writing anything. Form a mental model of the data flow.
2. **Group a diff by symbol.** `np_context_pack` `mode: "diff"` returns each hunk with its enclosing symbol: `base: "HEAD"` for uncommitted work, a range such as `"main...HEAD"` for a branch. For uncommitted work, untracked files are not in `mode: "diff"`: list them with `git status --porcelain --untracked-files=all` and group each with `mode: "symbols"` on its path. For each changed symbol, `mode: "evidence"` with the symbol name as `goal` returns its callers. A symbol and its callers form one candidate group, and each candidate in it is verified per `_verification`.

   The pack reads the working tree. For a range, with uncommitted changes in the tree or its last commit not checked out, take each enclosing symbol and its callers from that commit instead: `git show '<commit>:<path>'` and `git grep -nwF -e '<symbol>' <commit>`, with the commit's id. The ledger and the store fingerprint the working tree too. Where the lines you cite are not the same there, the verdict is `unverified`: file the finding so, and name the commit in Evidence.
3. Trace the unhappy paths. What happens when things go wrong?
4. Look for implicit assumptions. What does this code believe about its inputs that isn't enforced?
5. Check the boundaries between components. Where does trust transfer happen?
6. Write up findings, preceded by a `Categories applied:` line carrying every checklist category as `applied` or `n/a: <reason>`. If you found nothing, say "No bugs found" and stop — permitted only with that line present, since without it a run that swept two categories and one that swept nine emit the same verdict. Don't manufacture issues to seem thorough.

## Output

File each bug via the store protocol in `_conventions.md`, under the `review` auditor key. Map the bug into the finding fields: Problem = what's wrong (one or two sentences, no filler), Evidence = the concrete trigger scenario, Impact = what breaks and for whom, Fix = the minimal code change — don't rewrite the function. Name the checklist category in the finding body.

With the `inline` modifier, present the same per-bug structure in the response instead, ordered Critical first. `inline` is the user's to grant: it is a modifier they type, never a mode this command elects for itself.

## What this review is NOT

- Not a style review. No formatting, naming conventions, or "I'd do it differently".
- Not a feature review. No additions, improvements, or refactors.
- Not a test review. Don't say "this needs more tests" — say what's broken. Auditing the test suite itself is `/nitpicker tests`.
- Not a compliment sandwich. There is no sandwich. There is only bugs.
