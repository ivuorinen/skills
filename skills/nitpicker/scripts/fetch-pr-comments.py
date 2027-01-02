#!/usr/bin/env python3
"""Fetch a PR/MR review surface — inline threads AND out-of-thread notes.

Covers GitHub, GitLab and Bitbucket Cloud behind one output format, so `cr` reads
the same JSON whichever platform hosts the review.

Usage:
    fetch-pr-comments.py <pr-url>
    fetch-pr-comments.py <pr_number>                    # repo from the git remote
    fetch-pr-comments.py <owner>/<repo> <pr_number>
    fetch-pr-comments.py <host>/<group>/<project> <pr_number>
    fetch-pr-comments.py <owner> <repo> <pr_number>

A leading segment counts as a host only when a platform claims it (`github.*`,
`gitlab.*`, `bitbucket.org`); anything else is part of the project path, so a
GitLab group whose name contains a dot is not mistaken for a hostname. Name a
custom self-hosted host with the PR URL, or omit the repo and let it come from
the git remote.

Options:
    --platform github|gitlab|bitbucket   Override platform detection. Required
                                         for a self-hosted host whose name does
                                         not start with `gitlab.`/`github.`.
    --remote <name>                      Git remote to read (default: origin).
    --help, -h                           This text.

Outputs a JSON object to stdout:
    {
      "platform": "github" | "gitlab" | "bitbucket",
      "host": "github.com",
      "repo": "owner/repo",
      "pr_number": 42,
      "transport": "gh-graphql" | "gh-rest" | "token-rest" | "glab" | ...,
      "threads": [
        {
          "thread_id": "...",
          "path": "src/foo.py",
          "line": 12 | null,
          "diff_hunk": "@@ ... @@",
          "is_resolved": false | true | null,
          "url": "...",
          "comments": [{"id", "author", "body", "created_at", "diff_hunk", "url"}]
        }
      ],
      "review_bodies": [{"author", "mention", "state", "commit_id", "submitted_at", "body"}],
      "summary_comments": [{"author", "mention", "created_at", "updated_at", "body"}],
      "degraded": ["summary comments: HTTPError: ..."]
    }

`degraded` names each secondary fetch that failed and is `[]` when none did; a
section it names is unknown, not empty.

`threads` are the inline review threads. `review_bodies` and `summary_comments`
carry notices that do NOT appear as inline threads and are historically missed: a
reviewer's outside-diff-range comments live in the review BODY, and bots
(CodeRabbit, Copilot) post summaries as issue comments. Evaluate all three.

`mention` is the text that addresses the author in a reply: `@login` without `[bot]`
on GitHub, `@username` on GitLab, `@{account_id}` on Bitbucket. It is empty where the
account is unknown or deleted, and `Copilot` without the `@` for Copilot, which
pushes commits when a comment mentions it.

Platform differences are expressed as empty values, never as missing keys:
  * `review_bodies` is always empty on GitLab and Bitbucket — neither has a
    review-body concept; a reviewer's prose is an ordinary comment and lands in
    `summary_comments`.
  * `diff_hunk` is empty on GitLab and Bitbucket, which report a line anchor
    rather than a hunk; `line` carries it there.

`is_resolved` is tri-state. `null` means resolution is unknown for that thread:
GitHub's REST fallback reports none for any thread, a GitLab discussion with no
resolvable note has none, and a Bitbucket comment without a `resolution` field
has none. On GitLab and Bitbucket it is a per-thread fact, not a degraded fetch.
Either way the caller must check whether the flagged code still exists rather
than assuming the thread is live.

Auth, per platform:
    GitHub    gh CLI (GraphQL, the only source of `is_resolved`) -> gh REST ->
              GITHUB_TOKEN. A token is sent to a non-github.com host only when
              GH_HOST names that host.
    GitLab    GITLAB_TOKEN -> glab CLI. A token is sent to a non-gitlab.com host
              only when GITLAB_HOST names that host.
    Bitbucket BITBUCKET_TOKEN, or BITBUCKET_USERNAME + BITBUCKET_APP_PASSWORD.

Exit codes: 0 = success, 1 = API/auth error, 2 = usage error.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_cli

if __name__ == "__main__":
    sys.exit(pr_cli.run_cli(__doc__ or "", "fetch_comments", sys.argv[1:]))
