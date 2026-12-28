# Formatting Protocol — load after a run writes files

Trigger: the run has written or changed files of the project: a fix, a `cr`
implementation, an `execute-plan` task, a document that a command writes. The
findings store and the run ledger do not count.

After a run writes files, it runs
the project's formatters on exactly those files, then its linters, and never
spends an edit on whitespace, indentation, wrapping or list numbering a
formatter produces. The formatters are `inventory`'s `formatters` rows
(`np_context_pack`, else `context_pack.py`). For each file take the first row
that handles files of its type and whose tool the preflight below finds, and
install nothing.

The `aggregator` rows come first: they are how the project itself formats its
files. Such an entry is the project's own code and can write anywhere, so read
what it runs before you run it, to see which files it handles and changes. Take
the next row where it cannot run, or where one of these forbids it:

- one that can change more than the files it is given (a mise task, npm script,
  make target, or a hook with `pass_filenames: false`) runs only when every
  uncommitted change in the tree is the run's own;
- a mise task runs with `MISE_AUTO_INSTALL=false`;
- pre-commit and prek install what a hook lacks and do not say so beforehand,
  not even with prek's `--dry-run`. Run them only where this session has seen
  the same one run on files of the same types with the hook configuration as it
  is now, or where the user agrees to the install.

Run a `formatter` row's entry as it is, with the file added: it then changes no
other file. Only these need more for that:

- `markdownlint-cli2` reads a file name as a glob: put a `:` before it, as in
  `:docs/a[1].md`;
- `rustfmt` goes on into the modules a file declares: run it in the file's
  directory with the file on stdin. If it exits 0, write back what it prints in
  the same command that first checks that the file is still the one it was given.

Copy each file before and compare after. Where a change alters meaning, such as
a renumbered list that breaks its cross-references, edit those lines back, each
by replacing the exact text the formatter left, and write them so that the
formatter leaves them alone. Never put the whole copy back: someone else may
have changed the file since. Where that exact text is no longer there, someone
has: leave the line, and name it in the summary. After an aggregator, `git status`
names each other file that it changed. Where it only changed the text and staged
nothing, take that back in the same way. Leave a file that it staged, deleted or
added as it is, and name it in the summary.

A file that no row handles is written to `.editorconfig`. If an aggregator
that did not run could have formatted it, name its entry in the summary.

Never format generated files: the findings store, `INDEX.md`, the run
ledger. This runs only where the user already consented to writes: fixes,
`cr` implementations, `execute-plan` tasks, and the documents a command
writes. Never during a read-only audit, and never inside a third-party tree
that `skill-safety` or `deps` inspects.
