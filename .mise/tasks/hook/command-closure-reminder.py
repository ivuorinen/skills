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
tracked with `np_task_*`, so Copilot, pi, CI and a CLI-fallback run are outside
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
# one. Outside git the two hold separate task lists whose ids collide, so state
# is keyed by server as well as id.
_TOOL = re.compile(r"^mcp__(?P<server>[A-Za-z0-9_-]*nitpicker)__(?P<tool>np_[a-z_]+)$")
# `wiped`: an np_todo_write cleared the step, or an np_task_update deleted it,
# before it closed. Not a server
# status — this hook's own mark, so a replacement cannot erase the evidence that
# a run left work open (audit-8bb7d98f).
_WIPED = "wiped"
_OPEN = frozenset({"pending", "in_progress", _WIPED})
_CLOSE_STEPS = (
    "Close each step with np_task_update and read the list back with np_task_list "
    "before reporting (_conventions.md § Execution). If the run is waiting on the "
    "user or on background work, say so; if the command was read without being run, "
    "say that."
)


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


class _Session:
    """Command runs and task statuses, rebuilt from the transcript in order.

    A run is `{server, command, tasks}`; `status` maps a task key — (server,
    epoch, task id) — to the task's last known status, and a run's `tasks` hold
    those keys. One handler per nitpicker tool that moves either.

    The epoch exists because task ids are a per-process counter: a server that
    restarts mid-session hands out 1, 2, … again while the transcript still holds
    the runs from before. Keyed by (server, id) alone, the two lifetimes' ids
    collided — a closed run read as open again, and a later run closing a reused
    id closed an earlier run's never-finished step (audit-ccbbc6bf).
    """

    def __init__(self) -> None:
        """Start with no runs and no tasks."""
        self.runs: list[dict] = []
        self.status: dict[tuple[str, int, str], str] = {}
        self.epoch: dict[str, int] = {}
        self.top: dict[str, int] = {}

    def _key(self, server: str, task_id: Any) -> tuple[str, int, str]:
        """The key for an id in the server's current lifetime."""
        return (server, self.epoch.get(server, 0), str(task_id))

    def _fresh_key(self, server: str, task_id: Any) -> tuple[str, int, str]:
        """The key for an id the server just issued, starting a new epoch on a restart.

        Ids are issued in increasing order and never reused within one server
        process, so a new id at or below the highest seen means the process
        restarted. A non-numeric id carries no order and opens no epoch.
        """
        tid = str(task_id)
        if tid.isdigit():
            n = int(tid)
            if n <= self.top.get(server, 0):
                self.epoch[server] = self.epoch.get(server, 0) + 1
                self.top[server] = n
            else:
                self.top[server] = n
        return self._key(server, tid)

    def _latest(self, server: str) -> dict | None:
        """The most recent run loaded through `server`, if any."""
        return next((r for r in reversed(self.runs) if r["server"] == server), None)

    def _closed(self, run: dict) -> bool:
        """True when the run seeded steps and none of them is still open."""
        return bool(run["tasks"]) and all(self.status.get(k) not in _OPEN for k in run["tasks"])

    def read_command(self, server: str, args: dict, _result: Any) -> None:
        """A command load opens a run."""
        self.runs.append({"server": server, "command": str(args.get("command", "")), "tasks": []})

    def task_create(self, server: str, _args: dict, result: Any) -> None:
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
        run = self._latest(server)
        if run is not None and not self._closed(run):
            run["tasks"].append(key)
        self.status[key] = "pending"

    def task_update(self, server: str, args: dict, _result: Any) -> None:
        """An update moves one task's status; `deleted` removes it.

        Removing a step that was still open does not close it: the key is marked
        wiped, as a replacement's clear does. Popping it read the missing status
        as not open, so one call skipped the step and erased the evidence that
        it was skipped (agent-loopholes-ddcb0d52).

        A task no run holds joins the latest run, by the rule `task_create`
        follows. The list outlives a session, so a resumed command works entries
        an earlier session seeded and creates none of its own, and it was reported
        as never seeded. Ceiling: updating a leftover task that is not one of the
        command's steps counts as seeding one.
        """
        key = self._key(server, args.get("task_id", ""))
        run = self._latest(server)
        if (
            run is not None
            and not self._closed(run)
            and not any(key in r["tasks"] for r in self.runs)
        ):
            run["tasks"].append(key)
        new = args.get("status")
        if new == "deleted":
            if self.status.get(key) in _OPEN:
                self.status[key] = _WIPED
            else:
                self.status.pop(key, None)
        elif isinstance(new, str):
            self.status[key] = new

    def task_list(self, server: str, _args: dict, result: Any) -> None:
        """The server's whole list is authoritative: an id it no longer carries was deleted.

        Except a wiped step: the server stopped carrying it because a replacement
        cleared it, not because it closed, so a later readback must not turn it
        back into a closed one (audit-8bb7d98f). A listing speaks for the server's
        current lifetime only; a task from before a restart is left as it was
        (audit-ccbbc6bf).
        """
        tasks = _field(result, "tasks")
        if not isinstance(tasks, list):
            return
        listed = {
            str(t["id"]): str(t.get("status", ""))
            for t in tasks
            if isinstance(t, dict) and "id" in t
        }
        current = self.epoch.get(server, 0)
        for key in [k for k in self.status if k[0] == server and k[1] == current]:
            if key[2] in listed:
                self.status[key] = listed[key[2]]
            elif self.status[key] != _WIPED:
                del self.status[key]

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
        tasks, todos = _field(result, "tasks"), args.get("todos")
        if not isinstance(tasks, list) or not isinstance(todos, list):
            return
        rows = [t for t in tasks if isinstance(t, dict) and "id" in t]
        split = max(len(rows) - len(todos), 0)
        kept = {self._key(server, t["id"]): str(t.get("status", "")) for t in rows[:split]}
        run = self._latest(server)
        if run is not None and self._closed(run):
            run = None  # judged before the clear below, which would close any run
        others = {
            t for r in self.runs if r is not run and r["server"] == server for t in r["tasks"]
        }
        for key in [k for k in self.status if k[0] == server and k not in kept]:
            if key in others and self.status[key] in _OPEN:
                self.status[key] = _WIPED
            else:
                del self.status[key]
        self.status |= kept
        keys = [k for k in run["tasks"] if k in kept] if run is not None else []
        for t in rows[split:]:
            keys.append(self._fresh_key(server, t["id"]))
            self.status[keys[-1]] = str(t.get("status", ""))
        if run is not None:
            run["tasks"] = keys

    def reminders(self) -> list[str]:
        """One line per run with open steps, or loaded with none seeded."""
        out: list[str] = []
        for i, run in enumerate(self.runs):
            if not run["tasks"]:
                # A load re-issued later for the same command on the same server
                # is the same run restarting, not a second one left unseeded. The
                # other server keeps its own task list, so its load cannot be.
                later = self.runs[i + 1 :]
                if not any(
                    r["server"] == run["server"] and r["command"] == run["command"] for r in later
                ):
                    out.append(f"  {run['command']}: loaded, but no process step was seeded")
                continue
            still_open = [k[2] for k in run["tasks"] if self.status.get(k) in _OPEN]
            if still_open:
                out.append(
                    f"  {run['command']}: {len(still_open)} of {len(run['tasks'])} steps still "
                    f"open (task ids {', '.join(still_open)})"
                )
        return out


_HANDLERS = {
    "np_read_command": _Session.read_command,
    "np_task_create": _Session.task_create,
    "np_task_update": _Session.task_update,
    "np_task_list": _Session.task_list,
    "np_todo_write": _Session.todo_write,
}


def _blocks(lines: list[str]):
    """Every content block of the main thread, in order.

    Subagent entries (`isSidechain`) are another agent's run, so they are skipped.
    """
    for raw in lines:
        entry = _json(raw)
        if not isinstance(entry, dict) or entry.get("isSidechain"):
            continue
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, list):
            yield from (b for b in content if isinstance(b, dict))


def open_steps(lines: list[str]) -> list[str]:
    """One reminder line per loaded command that is not closed.

    A call whose result is an error changed nothing on the server, so only a
    successful result is folded into the state.
    """
    session = _Session()
    calls: dict[str, tuple[str, str, dict]] = {}
    for block in _blocks(lines):
        if block.get("type") == "tool_use":
            match = _TOOL.match(str(block.get("name", "")))
            if match and match["tool"] in _HANDLERS:
                args = block.get("input")
                calls[str(block.get("id"))] = (
                    match["server"],
                    match["tool"],
                    args if isinstance(args, dict) else {},
                )
        elif block.get("type") == "tool_result" and not block.get("is_error"):
            call = calls.pop(str(block.get("tool_use_id")), None)
            if call:
                server, tool, args = call
                _HANDLERS[tool](session, server, args, _json(_text(block.get("content"))))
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
