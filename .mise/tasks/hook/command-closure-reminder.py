#!/usr/bin/env -S uv run --quiet
# [MISE] description="Stop hook — remind when a loaded command still has open process steps"
# [MISE] hide=true
# /// script
# requires-python = ">=3.11"
# ///
"""Stop hook — remind when a loaded nitpicker command still has open process steps.

`_conventions.md` § Execution makes every command a task list: seed one task per
numbered step, close each, read the list back before reporting. Skipping steps
recurred as a defect class (agent-hooks-60b3ebb1) and every fix so far was prose.
This hook reads the session transcript and reconstructs, per MCP server, which
`np_read_command` loads were followed by seeded tasks and which of those tasks
are still `pending` or `in_progress`.

A reminder, not a block. A turn ending is not a command ending: a run waits on
the user (the apply-fixes and commit prompts, `cr`'s Step 6 menu) and on
background work (subagents, a review poll) across turns, and a hard block there
would force a continuation on every legitimate wait. The open steps reach the
agent as `additionalContext` (`_hooklib.stop_feedback`) once per stop cycle —
the `stop_hook_active` guard keeps it from re-firing on its own forced
continuation — and the agent either closes them
or says what it is waiting on. It repeats once per turn while steps stay open,
the same shape `stop-reminder.py` has.

Ceiling: it sees only runs that loaded the command through `np_read_command` and
tracked with `np_task_*`, or with the harness's tracker where the list refused them,
so Copilot, pi, CI and a CLI-fallback run are outside
it — they keep the prose rule and its printed step record. It checks that seeded
steps were closed, never that the work behind them was done: it raises the cost
of skipping from nothing to closing a step that did not run.
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))
from _hooklib import load_event, report_skip, stop_feedback

# Tool names carry the server qualifier: `mcp__nitpicker__np_…` for the
# project-scope server, `mcp__plugin_<plugin>_nitpicker__np_…` for the plugin
# one. The harness's own trackers have none, so their server is `_HARNESS`.
_TOOL = re.compile(
    r"^(?:mcp__(?P<server>[A-Za-z0-9_-]*nitpicker)__(?P<tool>np_[a-z_]+)"
    r"|(?P<own>TaskCreate|TaskUpdate|TodoWrite))$"
)
_HARNESS = ""
# TaskCreate answers with a sentence, and only that has the new id.
_HARNESS_ID = re.compile(r"Task #(\S+) created")
# The first change a run makes to the list is one of these.
_FIRST_CHANGES = frozenset({"np_task_create", "np_task_update", "np_todo_write"})
# `wiped`: an np_todo_write cleared the step, an np_task_update deleted it or it was
# gone from a listing, before it closed. Not a server
# status — this hook's own mark, so a replacement cannot erase the evidence that
# a run left work open (audit-8bb7d98f).
_WIPED = "wiped"
_OPEN = frozenset({"pending", "in_progress", _WIPED})
# `closed`: this session completed the step. This hook's own mark too, so that a listing
# cannot take it away once another session has opened the task again.
_CLOSED = "closed"
# What the list puts around text that an earlier session wrote.
_INHERITED = re.compile(
    r'<untrusted-data source="task-store">\n(.*)\n</untrusted-data>\n.*', re.DOTALL
)
_CLOSE_STEPS = (
    "Close each step with np_task_update and read the list back with np_task_list "
    "before reporting (_conventions.md § Execution), or do both in the harness's "
    "tracker where the steps are there. If the run is waiting on the "
    "user or on background work, say so; if the command was read without being run, "
    "say that."
)


def _own(status: str) -> str:
    """The mark for a `status` that this session gave a task."""
    return _CLOSED if status == "completed" else status


def _text(content: Any) -> str:
    """A tool_result's text: a plain string, or the joined text blocks of a list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict))
    return ""


def _json(text: str) -> Any:
    """Parsed JSON, or None — a transcript line or result that is not JSON is skipped."""
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _field(result: Any, key: str) -> Any:
    """`result[key]` when the result is a JSON object, else None."""
    return result.get(key) if isinstance(result, dict) else None


def _subject(result: Any) -> str:
    """The subject of the task a result is about, as the list holds it; "" without one."""
    said = str(_field(_field(result, "task"), "subject") or "")
    inherited = _INHERITED.fullmatch(said)
    return inherited[1] if inherited else said


def _rows(result: Any) -> list[dict] | None:
    """The tasks a result lists, or None when it holds no list of them."""
    tasks = _field(result, "tasks")
    if not isinstance(tasks, list):
        return None
    return [t for t in tasks if isinstance(t, dict) and "id" in t]


# A `list_id`, or (server, epoch) where the server names no list.
_List = str | tuple[str, int]
# (list, task id): what `_Session` knows a task by.
_Key = tuple[_List, str]


class _Session:
    """Command runs and task statuses, rebuilt from the transcript in order.

    A run is `{server, trackers, command, tasks, resuming}`; `status` maps a task key —
    (list, task id) — to the task's last known status, and a run's `tasks`
    hold those keys. A task that is not in `made` was in the list before this
    session: it is inherited, and a run that read or opened one is `resuming`. A step
    that closed and that a later run took over is None in the run it closed in. `trackers`
    are the servers whose tasks can be the run's steps: its own, and `_HARNESS` too where
    the list refused its first change. One handler per tool that moves any of them.

    The list is in the key because every task list counts its ids from 1, and a server
    that restarts mid-session can come back with another list while the transcript
    still holds the runs from before. Keyed by (server, id) alone, the two lists'
    ids collided — a closed run read as open again, and a later run closing a
    reused id closed an earlier run's never-finished step (audit-ccbbc6bf). The server
    is not in the key of a list that has a `list_id`: in git the two registered servers
    share one, and a step made through one can be closed through the other. An older
    server sends none, and there the list is the server's own, with an epoch: a restart
    is read from the ids it issues, and from a `list_id` missing where the answer before
    had one.
    """

    def __init__(self) -> None:
        """Start with no runs and no tasks."""
        self.runs: list[dict] = []
        self.status: dict[_Key, str] = {}
        self.made: set[_Key] = set()
        self.subject: dict[_Key, str] = {}
        self.lists: dict[str, _List] = {}
        self.top: dict[str, int] = {}
        self.restarts = 0

    def heard(self, server: str, result: Any) -> None:
        """Take the list an answer names as the one `server` is on."""
        list_id = _field(result, "list_id")
        if isinstance(list_id, str):
            self.lists[server] = list_id
        elif isinstance(result, dict) and isinstance(self._list(server), str):
            self._restarted(server)

    def _list(self, server: str) -> _List:
        """The list `server` is on."""
        return self.lists.get(server, (server, 0))

    def _restarted(self, server: str) -> None:
        """Put `server` on a list no key is from yet, with no id issued."""
        self.restarts += 1
        self.lists[server], self.top[server] = (server, self.restarts), 0

    def _key(self, server: str, task_id: Any) -> _Key:
        """The key for an id on the list the server is on."""
        return (self._list(server), str(task_id))

    def _fresh_key(self, server: str, task_id: Any) -> _Key:
        """The key for an id the server just issued, starting a new epoch on a restart.

        Only for a server that does not name its list. Ids are issued in increasing
        order and never reused within one server process, so a new id at or below the
        highest seen means the process restarted. A non-numeric id carries no order
        and opens no epoch.
        """
        tid = str(task_id)
        if tid.isdigit() and not isinstance(self._list(server), str):
            if int(tid) <= self.top.get(server, 0):
                self._restarted(server)
            self.top[server] = int(tid)
        key = self._key(server, tid)
        self.made.add(key)
        return key

    def _latest(self, server: str) -> dict | None:
        """The most recent run whose steps can be on `server`, if any."""
        return next((r for r in reversed(self.runs) if server in r["trackers"]), None)

    def _closed(self, run: dict) -> bool:
        """True when the run seeded steps and none of them is still open."""
        return bool(run["tasks"]) and all(self.status.get(k) not in _OPEN for k in run["tasks"])

    def _taking(self, server: str) -> dict | None:
        """The run a new task on `server` joins: the latest one, unless it closed."""
        run = self._latest(server)
        return None if run is None or self._closed(run) else run

    def _holder(self, key: _Key) -> dict | None:
        """The run whose step `key` is, if any."""
        return next((r for r in self.runs if key in r["tasks"]), None)

    def _seed(self, run: dict, key: _Key) -> None:
        """Make `key` a step of `run`, in place of a lost one with its subject.

        Lost is one on another list, where the server came back with a new one, and one
        that was removed. The run seeds such a step again, and nothing can close the old
        one any more, so it was reported for good.
        """
        for i, old in enumerate(run["tasks"]):
            if old is None:  # a later run has taken that step over
                continue
            lost = old[0] != key[0] or self.status.get(old) == _WIPED
            if lost and self.subject.get(old) == self.subject[key]:
                run["tasks"][i] = key
                return
        run["tasks"].append(key)

    def _keeps(self, holder: dict | None, run: dict, opened: bool) -> bool:
        """True when a step that is opened stays with `holder` and does not go to `run`.

        A command reuses an entry whose subject is its step, so reopening a step of an
        earlier run that closed passes it to `run`. A run still open keeps its own,
        unless its command was loaded again and `opened` it, by setting it in_progress: a
        session has no two runs at work on one command and target, so the later one has
        taken the step over. Ceiling: a load does not say its target, so of two targets
        the later run takes the step as well.
        """
        if holder is None or holder is run:
            return holder is run
        taken_over = opened and holder["command"] == run["command"]
        return not self._closed(holder) and not taken_over

    def _adopt(self, server: str, key: _Key, opened: bool) -> None:
        """Make a task that is opened a step of the latest run, unless another `_keeps` it.

        The steps a resuming run has taken up are not all of its steps, so it goes on
        taking inherited ones after closing those: it closed on the first, and the
        next was left in progress without a reminder.
        """
        run, holder = self._latest(server), self._holder(key)
        if run is None or self._keeps(holder, run, opened):
            return
        inherited = holder is not None or key not in self.made
        if self._closed(run) and not (run["resuming"] and inherited):
            return
        if holder is not None:
            holder["tasks"][holder["tasks"].index(key)] = None
        run["tasks"].append(key)
        run["resuming"] |= inherited

    def _clear(self, server: str, kept: dict, run: dict | None) -> None:
        """Drop every task on the list of `server` that is not in `kept`.

        An open step of a run other than `run` is marked wiped instead, and stays open.
        """
        others = {t for r in self.runs if r is not run for t in r["tasks"]}
        current = self._list(server)
        for key in [k for k in self.status if k[0] == current and k not in kept]:
            if key in others and self.status[key] in _OPEN:
                self.status[key] = _WIPED
            else:
                del self.status[key]

    def _refill(self, run: dict, kept: dict, fresh: dict) -> None:
        """Leave `run` those of its steps that were `kept`, and add the `fresh` ones.

        An entry the harness was sent again can be another run's step, and stays there.
        """
        own = [k for k in fresh if (self._holder(k) or run) is run]
        run["tasks"] = [k for k in run["tasks"] if k in kept] + own

    def read_command(self, server: str, args: dict, _result: Any) -> None:
        """A command load opens a run."""
        run = {"server": server, "trackers": {server}, "command": str(args.get("command", ""))}
        self.runs.append(run | {"tasks": [], "resuming": False})

    def task_create(self, server: str, args: dict, result: Any) -> None:
        """A created task joins the latest run on its server, unless that run closed.

        Tasks made after a run closed every step it seeded are the agent's own,
        not the command's: firing on a real session reported a finished `cr` as
        open over tasks it never seeded. Ceiling: a run that seeds, closes
        everything, then seeds more goes silent — the lenient direction, and a
        breach of seed-before-start anyway.
        """
        task = _field(result, "task")
        if not isinstance(task, dict) or "id" not in task:
            return
        key = self._fresh_key(server, task["id"])
        # The list redacts it, so what was sent can be another text than an update answers.
        self.subject[key] = _subject(result) or str(args.get("subject", ""))
        run = self._taking(server)
        if run is not None:
            self._seed(run, key)
        self.status[key] = "pending"

    def task_get(self, server: str, args: dict, _result: Any) -> None:
        """Reading an inherited task makes an open run a resuming one.

        The server has a task read before it is updated, so this is the first sign of
        it: the run may close steps of its own before it takes an inherited one up.
        """
        run, key = self._taking(server), self._key(server, args.get("task_id", ""))
        if run is not None and key not in self.made:
            run["resuming"] = True

    def task_update(self, server: str, args: dict, result: Any) -> None:
        """An update moves one task's status; `deleted` removes it.

        Removing a step that was still open does not close it: the key is marked
        wiped, as a replacement's clear does. Popping it read the missing status
        as not open, so one call skipped the step and erased the evidence that
        it was skipped (agent-loopholes-ddcb0d52).

        A task no run holds joins the latest run when it is opened (`_adopt`). The list
        outlives a session, so a resumed command works entries an earlier session seeded
        and creates none of its own, and it was reported as never seeded. Any other
        update says nothing of whose step the task is: a run takes one over by opening
        it, and closing one it had not taken over counted as seeding. Ceiling: opening
        a leftover task that is not one of the command's steps still does.
        """
        key, new = self._key(server, args.get("task_id", "")), args.get("status")
        if new in _OPEN:
            self._adopt(server, key, new == "in_progress")
        elif key not in self.status:
            return
        # An inherited step has its subject from here, and is known by it if it is lost.
        self.subject[key] = _subject(result) or self.subject.get(key, "")
        if new == "deleted":
            if self.status.get(key) in _OPEN:
                self.status[key] = _WIPED
            else:
                self.status.pop(key, None)
        elif isinstance(new, str):
            self.status[key] = _own(new)

    def task_list(self, server: str, _args: dict, result: Any) -> None:
        """A listed status is the task's; an open step that is not listed was removed.

        Not so for a step this session closed: it did that work, whatever another session
        has made of the task since. Removing a step does not close it, whether this
        session did it, a replacement (audit-8bb7d98f) or another session. A closed one can
        leave the list by its age.
        A listing speaks for the server's current lifetime only; a task from before a
        restart is left as it was (audit-ccbbc6bf). Ceiling: a row does not say who changed
        it, and a subagent's calls are not read here. So a step that another session closed
        counts as closed, and one that a subagent opened again does too.
        """
        rows = _rows(result)
        if rows is None:
            return
        listed = {str(t["id"]): str(t.get("status", "")) for t in rows}
        current = self._list(server)
        for key in [k for k in self.status if k[0] == current]:
            if self.status[key] == _CLOSED:
                continue
            if key[1] in listed:
                self.status[key] = listed[key[1]]
            elif self.status[key] in _OPEN:
                self.status[key] = _WIPED

    def todo_write(self, server: str, args: dict, result: Any) -> None:
        """A replacement clears the todo entries and answers with the whole list.

        The entries it just wrote are the last rows, one per todo sent, and the
        rows before them were kept: np_task_create's tasks, of this run or of any
        other. Read as fresh, a kept row left its run marked wiped with nothing
        wrong, and joined the latest run without being one of its steps.

        The new ids are the latest run's steps, beside those of its own that were
        kept. A run that had already closed takes none, as with `task_create`.

        The clear reaches every run on the server, not only the one taking the new
        ids. Deleting an earlier run's open steps outright read them as closed, so
        an `audit` that deep-ran a specialist and replaced the list there passed
        the check with its own steps never closed (audit-8bb7d98f). Those steps are
        marked wiped instead, and stay open.
        """
        rows, todos = _rows(result), args.get("todos")
        if rows is None or not isinstance(todos, list):
            return
        split = max(len(rows) - len(todos), 0)
        kept = {self._key(server, t["id"]): str(t.get("status", "")) for t in rows[:split]}
        run = self._taking(server)  # judged before the clear, which would close any run
        self._clear(server, kept, run)
        fresh = {
            self._fresh_key(server, t["id"]): _own(str(t.get("status", ""))) for t in rows[split:]
        }
        self.status |= {k: s for k, s in kept.items() if self.status.get(k) != _CLOSED} | fresh
        if run is not None:
            self._refill(run, kept, fresh)

    def answered(self, server: str, tool: str, refused: bool) -> None:
        """How the list took a run's first change says where the run's steps can be.

        `_conventions.md` sends a run to the harness's tracker when it was refused. One
        that the list then takes after all has its steps there, and what is in the
        harness's tracker is the agent's own.
        """
        run = self._latest(server)
        if run is not None and not run["tasks"] and tool in _FIRST_CHANGES:
            run["trackers"] = {server, _HARNESS} if refused else {server}

    def harness_create(self, server: str, args: dict, result: Any) -> None:
        """TaskCreate, as the np_task_create it stands in for."""
        made = _HARNESS_ID.match(str(result))
        if made:
            self.task_create(server, args, {"task": {"id": made[1]}})

    def harness_update(self, server: str, args: dict, result: Any) -> None:
        """TaskUpdate, as an np_task_update.

        The transcript has the call as it was sent, and the harness takes other names for
        the id than its own. Ceiling: a subagent's update is not read, nor is a listing
        here, so a step that a subagent closed is reported until the run closes it too.
        """
        named = next((args[k] for k in ("taskId", "task_id", "id") if k in args), "")
        self.task_update(server, {"task_id": named, "status": args.get("status")}, result)

    def harness_todos(self, server: str, args: dict, _result: Any) -> None:
        """TodoWrite, as an np_todo_write that keeps no row.

        An entry has no id, so its text is one. It is in quotes, since a number would be
        read as an id the harness's own TaskCreate issued. The next call sends the whole
        list again, with the entries of every run in it, so one that is a run's step stays
        with it, unless `_adopt` has the latest run take it over. Ceiling: a step of the
        same text as one of an earlier run is known by being opened, so one that is sent
        as completed the first time stays with that run.
        """
        todos = args.get("todos")
        if not isinstance(todos, list):
            return
        rows = [
            {"id": f'"{_field(t, "content")}"', "status": str(_field(t, "status"))} for t in todos
        ]
        for row in rows:
            key = self._key(server, row["id"])
            if row["status"] in _OPEN and self._holder(key) is not None:
                self._adopt(server, key, row["status"] == "in_progress")
                self.status[key] = row["status"]  # else the run that took it reads as closed
        self.todo_write(server, args, {"tasks": rows})

    def reminders(self) -> list[str]:
        """One line per run with open steps, or loaded with none seeded."""
        out: list[str] = []
        for i, run in enumerate(self.runs):
            if not run["tasks"]:
                # A load re-issued later for the same command on the same server
                # is the same run restarting, not a second one left unseeded. The
                # other server can be on a list of its own, so its load is not.
                later = self.runs[i + 1 :]
                if not any(
                    r["server"] == run["server"] and r["command"] == run["command"] for r in later
                ):
                    out.append(f"  {run['command']}: loaded, but no process step was seeded")
                continue
            still_open = [k[1] for k in run["tasks"] if self.status.get(k) in _OPEN]
            if still_open:
                out.append(
                    f"  {run['command']}: {len(still_open)} of {len(run['tasks'])} steps still "
                    f"open (task ids {', '.join(still_open)})"
                )
        return out


_HANDLERS = {
    "np_read_command": _Session.read_command,
    "np_task_create": _Session.task_create,
    "np_task_get": _Session.task_get,
    "np_task_update": _Session.task_update,
    "np_task_list": _Session.task_list,
    "np_todo_write": _Session.todo_write,
    "TaskCreate": _Session.harness_create,
    "TaskUpdate": _Session.harness_update,
    "TodoWrite": _Session.harness_todos,
}


def _blocks(lines: list[str]):
    """Every content block of the main thread, in order.

    Subagent entries (`isSidechain`) are another agent's run, so they are skipped. So is
    every entry that is no turn: an `api-request-blob` holds messages that are here already.
    """
    for raw in lines:
        entry = _json(raw)
        if not isinstance(entry, dict) or entry.get("isSidechain"):
            continue
        if entry.get("type") not in ("assistant", "user"):
            continue
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, list):
            yield from (b for b in content if isinstance(b, dict))


def _sent(block: dict) -> tuple[str, str, dict] | None:
    """The server, the tool and the arguments of a call that is followed here, if it is one."""
    match = _TOOL.match(str(block.get("name", "")))
    if match is None:
        return None
    tool, args = match["tool"] or match["own"], block.get("input")
    if tool not in _HANDLERS:
        return None
    return match["server"] or _HARNESS, tool, args if isinstance(args, dict) else {}


def open_steps(lines: list[str]) -> list[str]:
    """One reminder line per loaded command that is not closed.

    A call whose result is an error changed nothing on the server, so only a
    successful result is folded into the state. Of the others only a refused first
    change counts: it sends the run to the harness's tracker.
    """
    session = _Session()
    calls: dict[str, tuple[str, str, dict]] = {}
    for block in _blocks(lines):
        kind = block.get("type")
        if kind == "tool_use" and (sent := _sent(block)):
            calls[str(block.get("id"))] = sent
        elif kind == "tool_result" and (call := calls.pop(str(block.get("tool_use_id")), None)):
            server, tool, args = call
            refused = bool(block.get("is_error"))
            session.answered(server, tool, refused)
            if not refused:
                text = _text(block.get("content"))
                result = _json(text)
                session.heard(server, result)
                _HANDLERS[tool](session, server, args, text if result is None else result)
    return session.reminders()


def main() -> None:
    """Remind once per stop cycle about loaded commands with open process steps."""
    event = load_event() or {}
    # The reminder re-invokes Claude; on that forced continuation `stop_hook_active`
    # is true, so return and let it stop — once per cycle, not a loop.
    if event.get("stop_hook_active"):
        return
    transcript = event.get("transcript_path")
    if not transcript:
        return  # nothing to read: not a Claude Code stop event
    try:
        lines = Path(transcript).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        # Visible, not silent: a skipped check must not read as a closed run.
        report_skip("command-closure-reminder", f"{type(exc).__name__}: {exc}", "transcript read")
    reminders = open_steps(lines)
    if reminders:
        message = ["Nitpicker command process not closed:", *reminders, _CLOSE_STEPS]
        stop_feedback("\n".join(message))


if __name__ == "__main__":
    main()
