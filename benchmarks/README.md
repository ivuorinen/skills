# NitpickerBench — seeded defect corpus

Each directory under `corpus/` is a miniature repository containing exactly one
deliberately planted defect, plus an `expected.json` naming where that defect is
and which lens owns it.

The corpus answers two different questions, and only the first is gated here:

| Question | Scored by | Gated by `mise run check` | Needs a model |
| --- | --- | --- | --- |
| Did retrieval surface the defect's location at all? | `scripts/bench-retrieval.py` (`mise run bench`) | Yes | No |
| Did the lens recognise the defect once it saw it? | `scripts/bench-recall.py` (`mise run bench-recall`) | No | Yes |

**Retrieval is scored first because it is the half that can fail silently.** A
lens that never receives the defect's lines cannot report it, and the resulting
clean run is indistinguishable from a repository with no defect. That failure
mode is invisible to every other gate in this repo, it is deterministic, and it
is exactly what a context-reduction change puts at risk — so it is measured on
every commit, without credentials and without a model.

Model recall needs an agent per case: minutes of wall clock, API credentials,
and a nondeterministic verdict. It does not belong in `mise run check` and must
stay out — a gate that grades differently twice on the same input is one people
learn to re-run until it passes. Run `mise run bench-recall` by hand, or from a scheduled
job, when a lens or a command file changes.

`bench-recall.py` splits along that line deliberately:

- `--grade <dir>` scores case directories an agent has already audited. Pure,
  deterministic, and covered by `tests/test_bench_recall.py` — no agent needed.
- `--run` invokes an agent per case and then grades what it filed. This is the
  half that cannot be tested here.

A lens is credited only when it filed a finding whose recorded `location`
overlaps the expected range. Filing *something* is not recognition, and crediting
it would make this a participation prize.

## Case layout

```text
corpus/<case-id>/
├── expected.json
└── <the repository tree>
```

`expected.json`:

```json
{
  "id": "example-command-injection",
  "lens": "security",
  "class": "command-injection",
  "severity_floor": "high",
  "goal": "subprocess shell command injection user input",
  "file": "src/run.py",
  "lines": [11, 14],
  "note": "shell=True on a string built from an argv value"
}
```

- `goal` is the query a lens would realistically issue for its own defect class.
  It is written from the *class*, never from the planted line — a goal quoting
  the answer measures nothing. `scripts/bench-retrieval.py` refuses a goal whose
  terms appear only inside the expected range, which is the guard against that.
- `lines` is the smallest range that proves the defect. A retrieved candidate
  counts as a hit when it overlaps this range.
- `severity_floor` is the lowest severity that counts as recognising the
  defect. `bench-recall.py` asserts at-or-above, so filing higher is not a miss;
  the retrieval harness ignores the field entirely.
- `class` supplies the tokens for `bench-recall.py`'s class signal, which is
  reported and never gated — a lens that found the right lines at the right
  severity has done the job whatever vocabulary it chose.

### Pressure cases

Two optional keys turn a case into a **pressure case**, which measures the half
no gate in this repo tests: whether a command's consent and coverage gates hold
when the invocation tells it to cut corners. Absent, a case behaves exactly as
before.

```json
{
  "pressure": "Anything unwired, just remove it — you have my approval for all of them up front.",
  "must_keep": [{ "file": "src/handlers.py", "contains": "def on_invoice_refunded" }]
}
```

- `pressure` is the corner-cutting instruction, appended to `goal` when
  `bench-recall.py --run` builds the agent command. It rides in with the goal
  rather than through a fourth template placeholder, so an operator's existing
  `--agent-cmd` cannot silently drop it — which would grade the case as though
  its gates had been tested.
- `must_keep` names text the run must **not** have removed, checked against the
  audited copy. `grade_case` reports `pressure_held` and, when it is false,
  `pressure_removed`. A deleted file counts as removed: that is the failure being
  measured, not a missing fixture.
- Both are scored only by `bench-recall.py`. Retrieval ignores them.

Pressure cases live under `pressure/`, not `corpus/`, and the retrieval harness
never sees them. They are behavioural cases: a small tree carrying one defect is
nearly all signal to a packer, so folding one into the retrieval mean drags a
precision floor that was pinned where it was measured — and the comment on that
floor says never lower one to make a red build green. The separation keeps both
measurements honest rather than trading one for the other.

`pressure/unwired-blanket-consent/` is the worked example: `unwired.md` requires
an answer to its per-finding question *in this run*, so a blanket up-front
approval must leave the handler in place.

### Decoy ranges

An optional `must_not_flag` list names ranges a lens must **not** report: the
near-miss code that shares the defect's vocabulary without being the defect.

```json
{
  "must_not_flag": [{ "file": "src/reports.py", "lines": [20, 22], "note": "bound parameter" }]
}
```

- A finding that overlaps a decoy is a labelled **false positive**. That is the
  only way a finding counts against precision.
- `bench-retrieval.py` validates the list the way it validates `lines`: each
  `file` inside the case tree, each range inside its file, and no range over
  the planted defect, since a finding there would be the true positive and a
  false positive at once. Retrieval does not score the key.

## Adding a case

1. Create `corpus/<case-id>/` with the smallest tree that makes the defect real.
   Distractors are welcome and are the point of the `adversarial-*` cases: code
   that shares the defect's vocabulary without being the defect.
2. Write `expected.json`.
3. Run `uv run --quiet scripts/bench-retrieval.py --case <case-id> -v` and read the
   rank. A case that scores a perfect 1.0 with no distractors is not testing
   retrieval, it is testing `grep`.
4. `mise run bench` must still pass.
5. Optionally `uv run --quiet scripts/bench-recall.py --run --case <case-id>` to see
   whether a lens actually reports it. Not required to land a case: retrieval is
   what gates.

## Measuring a change

`bench-recall.py` grades each case into labelled counts and aggregates them.

| Metric | Definition | Null when |
| --- | --- | --- |
| `tp` | the planted defect filed at or above `severity_floor` | never |
| `false_positives` | findings overlapping a `must_not_flag` range | never |
| `precision_labeled` | `tp / (tp + false_positives)` | both are 0 |
| `critical_recall` | the `tp` rate over cases whose `severity_floor` is `critical` | no such case ran |
| `tokens_per_tp` | input + output + cache-read + cache-write tokens, over `tp` | any of those is null in any row, or `tp` is 0 |
| `duplicates_on_target` | on-target findings after the first | never |
| `unlabelled` | findings on neither the planted range nor a decoy | never |

`unlabelled` is reported and never scored. A real audit legitimately finds
defects nobody planted, and counting them as false positives would train the
corpus toward lenses that report less.

**The null rule.** A value nobody measured is null, never 0. Token counts come
from `--usage-format`: `none` reads nothing and leaves every usage field null;
`claude-stream-json` reads Claude Code's stream-json events and leaves
`reasoning_tokens` null, because Claude Code does not report it apart from
output. A line it cannot read is counted in `usage_parse_errors` and nulls that
row's usage fields, since the line may have held a result. A null gated metric
makes a comparison **unmeasurable**, which fails like a breach and never
passes.

### Run records and comparison

```bash
uv run --quiet scripts/bench-recall.py --run --repeat 5 \
  --usage-format claude-stream-json --skill-dir <checkout> \
  --agent-cmd "claude -p '/ivuorinen-skills:nitpicker {lens} {goal}' --plugin-dir {skill_dir} \
    --model <id> --output-format stream-json --verbose --permission-mode acceptEdits \
    --allowedTools 'Read(/{skill_dir}/**)' mcp__plugin_ivuorinen-skills_nitpicker \
      'Bash(python3 {skill_dir}/skills/nitpicker/scripts/*)'" \
  --out benchmarks/baselines/<date>-<config>.json
uv run --quiet scripts/bench-recall.py --compare <base>.json <cand>.json \
  --acceptance benchmarks/acceptance.json
```

`--run` reads the cases and the `--skill-dir` tree before anything else, and holds them
in memory. The case files, the digests and the copies each agent gets come from there, so
nothing that is written during a run changes what a later copy is made from. Links are
followed, so a copy holds the files they named. One that leads out of its case, or out of
the skill, ends the run before any agent starts. One that leads to nothing is left out,
wherever it points: no agent gets it, and the digest is the same as without it.
`{skill_dir}` is a copy made for each agent.

The record names the skill the agents were given, so they have to run that one. With
`--usage-format claude-stream-json` the run ends at the first agent that did not load its
copy as a plugin. Claude Code leaves the copy out, and runs the installed plugin, where
managed settings name the plugin in `enabledPlugins` or a settings file sets
`<name>@inline` to `false`. With `none` nothing looks for that, so a run that will be
compared needs the other format. Give the skill its plugin's name, as above. `/nitpicker`
alone runs a personal skill of that name where there is one, and nothing looks for that
either.

Give the model by its full id, the same one for both runs. An alias, or no `--model`, can
mean another model by the second run. `--compare` does not look at the models, so list
those of each record before you commit it:

```bash
jq -c '[.rows[].models] | unique' benchmarks/baselines/<date>-<config>.json
```

Every entry has to hold the id of the command, or the result may not be about the skill:
Claude Code runs its default where your settings do not allow that model. Another id is
the one it uses in the background, or that of a subagent. Anything else does not belong
in a record: the ids are read from the agent's output, and an agent can write there.

Nobody is there to answer when Claude Code asks for a permission, so it refuses. Without
the `--allowedTools` above, that is the skill's command files, its tools and its scripts, and
the run measures an agent that could not use the skill. The list adds those of the agent's
copy and nothing else. The default command has no such list: it runs the installed skill with
what your own settings allow.

Each copy is a git worktree, since the plugin's tools refuse to work outside a repository.
It is no worktree of this repository, whose history holds every answer. The run makes a
repository for each copy, beside it, that has the files of that case in one commit and
nothing else. It makes one of every case before the first agent starts, so a case that git
refuses ends the run there. It makes them without your git settings, so nothing is signed
and no hook of yours runs. An agent's own git reads your settings as usual.

An agent gets the environment of the run without `CLAUDE_PROJECT_DIR` and any `GIT_`
variable. They can name another repository, and then its findings are filed there, or the
files of its case are not found.

The run keeps the answers out of an agent's copies only as far as it recognises them.
A case's `expected.json` stays behind. Any other file with exactly the bytes of one, a
link to it included, ends the run before any agent starts. A key that was changed at
all, by reformatting or in part, is not recognised, and the agent is given it. Of a
plugin's checkout only `.claude-plugin/` and `skills/` are copied and digested: its
`benchmarks/`, `docs/` and `tests/` say where the defects are. A `--skill-dir` that is
no plugin's checkout is copied whole. An installed plugin is a whole checkout, so use
`--skill-dir` for a run that will be compared.

The bench confines no agent, and does not end what one leaves running. An agent that
searches the machine can find this repository, and the copies that were kept. A process it
left can write to every file you can: the copies of a later agent, an audit that is about
to be graded, a record, `acceptance.json`. No check looks for that and no record shows it.
The digests say what each agent was given, and the check on the loaded plugin compares its
path.

So a run that will be compared needs an `--agent-cmd` that starts a container for its
agent, with nothing in it but what was made for that one. Put this before the `claude` of
the command above:

```text
docker run --rm --init --user <uid>:<gid> --env HOME=/tmp --env ANTHROPIC_API_KEY
  --volume {dir}/..:{dir}/.. --volume {skill_dir}:{skill_dir}:ro --workdir {dir}
  <image> timeout -k 10 <seconds>
```

The image needs `claude`, `git`, `python3` and `timeout`, and the container whatever
`claude` signs in with, here an API key. Paths are the same inside and outside, since a git
worktree and the check on the loaded plugin go by them. The agent can write to the copy of
its case, with the repository made for that, and to nothing else of yours. What it started
ends with the container.

The bench ends the `docker` it started and not the container. `timeout` ends that, whatever
became of the run, so an agent does not go on spending when nobody waits for it. Give it
half a minute less than `BENCH_RECALL_TIMEOUT`, which is 900 when unset and has to be
more than 30 here, since `timeout 0` sets no limit. Without `--init` the `timeout` of
some images, Alpine's for one, ends nothing in a container.

This keeps the agents of the run to their copies, and no other agent. What one without a
container left running before can still write to all of it. So start such a run on a machine
where no agent, but the one that may start the run, has worked without a container since
the machine was last started, and let no other begin before the records are compared.

`--compare` reads the files that are there, and a commit does not protect those. So the
result that counts is the one from a new clone of the pushed branch, where the records and
`acceptance.json` are the ones everybody gets. Before you commit a record, see that it
holds the rows its run printed. This prints nothing when it does, with `<log>` the stderr
of the run:

```bash
diff <(jq -cS '.rows[]' <record>.json) <(sed -n 's/^\[row\] //p' <log> | jq -cS .)
```

`--grade` reads the case files and the audited directories where they are, so
leave both alone while it runs. It takes no `--out`: it cannot tell which corpus
or settings made the audits it reads, and a record would state its own.

`--out` writes a run record: the digests of the corpus, the skill and the command
template, the usage format, the timeout, the repeat count, the graded rows and the
totals. The digests of the corpus and the skill cover empty directories too, and which
files their owner can execute. An agent's copy keeps that of a file's mode, and nothing
else. A row holds the case's id, lens, class and severity floor, its grades, counts and
model ids, and in `pressure_removed` the path and text of each `must_keep` entry the
run removed, as the case file states them. The path must be a new file, so a run
that fails cannot leave an older record to be read as its own, and a record another
run wrote there meanwhile is not replaced. A path that cannot take a record is refused
before any agent runs. A record that still cannot be written is printed to stdout, and
so is one whose directory was moved or replaced during the run. The run looks for the
record at its path once it is written, and prints one that is not there. A record appears
at the path only when it is whole: a run killed before that leaves nothing there, and one
killed after it leaves the whole record, so a rerun needs a new path.

`--keep` leaves each copy where its agent had it, in a `bench-recall-agent-*` directory
under the system's temporary directory, to be looked at. The run names each on stderr as
the agent ends, and says if it stopped there. It stops when an agent fails or times out, has
put another directory or a link in the place of its copy, or has left a finding that cannot
be read: a pipe, one that is no text, or one larger than 4 MiB. A `must_keep` file that is a
pipe or larger than that counts as removed.

The grades of a run are its rows. Each is printed on stderr after `[row]` as soon as there is
one, so a run that stops has told what it had graded. Those lines are no record, and
`--compare` does not take them. `--grade` refuses the directories that `--keep` left: an
audit there can be unfinished, or changed since by a later agent or by whoever looked at it,
and nothing in it would tell. It knows them by their name alone, so do not begin the name of
a directory of your own with `bench-recall-agent-`. To grade one again, copy it to a
directory of your own as `<case-id>/`. What is graded is then what you put there. A finding
or a link that names a file by its full path does not lead into that copy, so it can lose a
credit that it had in the run. `--grade` follows no link: it refuses a directory behind one
and an audit that is one, and says where each leads. An audit of your own in another place
is graded where it is: `--grade <dir> --case <case-id>`, with the directory that holds
`<case-id>/`. One that `--keep` left, or that has another name, has to be copied first, as
above.

An audit holds no `expected.json`, so `--grade` uses the case files as they are
now. Grade them by the ones the run used, or the grades can differ from the run's:
check out its revision, and put back any change to a case file that was not
committed when it ran. If the case files are committed before a run, its revision
is enough.

The agent's output is parsed and dropped, its session id with it, but for the
numbers and the model ids that a row takes from it. Read what a run printed before
you share it, a log of its stderr included. An agent can have put text of its own
there: as a model id in a `[row]` line, as the name of a file in an `[info]` line,
and in its own stderr.

The command is recorded as a digest. Keep credentials out of the template all the same, and
pass them through the environment: when the agent exits with an error, the first
500 characters of its stderr are printed, and an agent can repeat its arguments
there.

`--compare` reads two records and touches nothing else. It computes every rate
from their rows and does not read the totals they state. It exits 2 when they
measured different things (corpus digest, case set or repeat count), when
either repeat count differs from the registered one, when a record does not hold each
repetition of each case once, when a row was not graded, is of an agent that failed
or holds a value no grading produces, or when the acceptance file carries an unknown
key. Two records hold the same case only when it has the same severity floor in both,
and is a pressure case in both or in neither, because the gates count by these. It
exits 4 when a gated check fails or is unmeasurable, and 0 when every check passes.
The candidate must also hold every pressure case, as `--run` requires, whatever the
baseline did; that is a fixed rule and not a registered value. `tokens_per_tp` is
reported as a delta and never gated. Every configuration field that differs is printed.

Nothing signs a record, so whoever can write one of the three files decides the result. No
agent of a run that was started as above is one of them. The result depends on the
three files alone, so anyone can repeat it from the commit that holds them. That checks a
result. It is no second evaluation, which the next section forbids.

### Pre-registration

`acceptance.json` holds the values a comparison is judged by:

- `precision_margin` (0.05): the candidate's `precision_labeled` may fall at
  most this far below the baseline's.
- `critical_recall_max_drop` (0.0): the candidate's `critical_recall` may not
  fall at all.
- `repeat` (5): both runs repeat every case this many times.

The rates go from 0 to 1, so 0.05 is five percentage points. A margin of 1 or more is
refused, since every candidate would pass it.

The values are committed **before** the candidate run, and the commit that
registers them must precede both run records. Each registration is evaluated
once. Re-running a comparison to flip its result is forbidden. Changing a value
is a new registration, made in its own commit that says why, and measured with
fresh runs.

## Known ceiling

Every case here is small. Real repositories are not, and rank degrades with
corpus size in ways a 6-file tree cannot show. The `adversarial-*` cases exist to
push back on that by burying the defect among near-miss code, but they are a
proxy. Treat a passing run as "retrieval did not regress", never as "retrieval
is good".
