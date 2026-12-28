# Judging Again — load when a judged candidate is not settled

Trigger: named in `_verification`. A run whose verdicts all stand never loads
this.

The ledger is append-only. For one `cid` the last `verdict` entry stands while
it is `unchanged` and at the tier that the candidate has now; any other is
history. It refuses an old verdict sent again word for word after a later one
replaced it or its source changed: read what it cites, and say in `reason` why
it still stands.

## When to judge again

- **`cited` is not what you judged**, or reads "changed since": the fingerprint
  is of other source. Read it and judge again.
- **`stale` in the summary.** A verdict whose source is not `unchanged`. Judge a
  refutation again on an anchor that the tool can read, or report the candidate
  as open.
- **`unsettled` in the summary.** The finding does not say what the verdict does. The
  verdict stands, unless it is in `stale` too. `earlier` has the open findings that
  former verdicts named: steps 1, 2 and 4 for each whose label is not that of the
  verdict. `filing` has the ids of findings that were about to be filed and are not
  known to be: look for each of these before anything else.
  - One that is there, or that a refusal names, has this title: read it. Where it
    makes another claim, leave it, and name both in your report. Where it makes the
    same one, append the verdict with that `finding_id` and read it once more: only
    then is it known that the link is to what you read. Then do steps 1, 2 and 4
    below unless its label is that of the verdict.
  - Of several with the same claim, link one, and resolve each other one as a
    duplicate by steps 1, 2 and 4, with the id of the one that stays in `--notes`.
  - A refuted candidate is never filed again: steps 1, 2 and 4 close what is open.
  - Where there is no finding (`finding_id` is null, or of none that is open or
    resolved), file it. Otherwise its label is another: steps 1, 2 and 4.
- **No `stale` or no `unsettled` in the summary.** The server is older than this
  text and has not looked: run `ledger.py summary <run-id>` instead.
- **The tier rises.** A verdict counts for the tier it was given at. Append the
  candidate at the new tier, do the steps that tier adds, and append the verdict
  again; until then it is an open hypothesis. A verdict refused for its tier
  means that the candidate was raised meanwhile: do the same, and never only
  change the `tier` in the entry.
- **A run taken up after a stop, or a call that gave no answer.** Name the `run_id` in
  each call, up to and with the first write. Before anything else, read the source and
  the finding of each verdict that was not compared after it was recorded: one whose
  answer you do not have, and one that you linked by hand and did not read again.
  Several are recorded at a time, so it is not only the last.

These checks see source that changed, not source that changed and changed back.
`unsettled` compares labels, not claims: a finding that another session replaces
later, under the same title and with the same label, still counts as this one.

## A filed finding follows its verdict

1. Look at the finding now. When it is no longer open, whatever its label says, or is
   not as this run left it, another session has judged it since: leave it as it is,
   and name it in your report with both verdicts. So it is with one that `unsettled`
   named and that is settled by now.
2. Set `verification: unverified` in its file and refresh the index, when it reads
   `verified` and the verdict that stands does not, when an append that names it is
   refused or fails, and before you judge a candidate again or raise its tier while a
   finding that any of its verdicts names, not only the last, is open. An answer that
   holds `unverified` says that the tool has left it so. Then take the `sha256sum` of
   the file, and read the file after that, not before: where it is not what you looked
   at, begin again at 1.
3. Judge again, with that `finding_id` in the verdict.
4. Act on the file that you read and on no other: `--if-sha256 <sum>` is refused where
   it was changed since. Where a step here is refused or fails, or `cited` is not what
   you judged, begin again at 1.
   - `verified`: `findings.py new --if-sha256 <sum> --verification verified` with the
     same auditor, area and title and the anchors that you judged, then append the
     verdict once more. A label changed back by hand would keep the old anchors. The
     text stays: give a `--body` where it no longer says what you found.
   - `refuted`, or a duplicate: `findings.py resolve --if-sha256 <sum>`, as `fixed` when
     the defect was there and is gone, as `invalid` when it never was or is filed twice.
   - `unverified`: nothing is left to do after 2.

   Without a shell, 4 is for somebody who has one: leave the finding `unverified` and
   name it in your report. Where you cannot edit its file either and it still reads
   `verified`, say there that its source is not confirmed: `unsettled` need not list it.
