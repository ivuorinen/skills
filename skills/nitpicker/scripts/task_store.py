"""The task list behind the MCP task tools: one JSON file per git dir.

Library module, imported by `mcp_server.py`. The tools used to keep their list
in a dict that died with the server process, so a restart, a crash or a second
registered server (project scope and plugin scope) each started from nothing
while the work they tracked was still half done in the tree.

The list now lives at `<git dir>/nitpicker/tasks.json`, the git dir from
`git rev-parse --absolute-git-dir` in the allowed project root. It is inside
git's own directory, so it is never committed and never shows in `git status`,
and each worktree has its own. Outside a git repository, or where git cannot be
run, the store is the process, as before, and the tools say so with
`persistent: false`.

Every mutation reads the file and writes it back under `findings.store_lock`
through `findings._atomic_write`, the one writer every store file goes
through, so a crash mid-write leaves the previous file and two servers writing
in turn keep both writes. A file this module cannot read as a list it wrote is
an error naming it: it is never overwritten or emptied, because the tasks in it
may be the only record of where an interrupted run stopped.
"""

import contextlib
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import findings

SCHEMA = 1
STATUSES = ("pending", "in_progress", "completed")
FILE_NAME = "tasks.json"
# A completed task older than this is dropped on the next write. An open one is
# kept however old it is: it is the record of unfinished work.
RETENTION = timedelta(days=7)
GIT_TIMEOUT = 10
# Inherited from a parent git process (a hook, `git rebase -x`), these point
# discovery at that process's repository instead of the project root.
_DISCOVERY_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# What every stored task carries, by type. A file whose tasks differ was not
# written by this module, and reading it as if it were would KeyError later.
_FIELDS: dict[str, type] = {
    "id": str,
    "subject": str,
    "description": str,
    "active_form": str,
    "status": str,
    "owner": str,
    "blocks": list,
    "blocked_by": list,
    "metadata": dict,
    "created": str,
    "updated": str,
    "session": str,
    "anchors": list,
    "origin": str,
    "authors": dict,
}
# Which tool made a task: `np_todo_write` replaces only the entries it made.
ORIGINS = ("task", "todo")
_ID_RE = re.compile(r"[1-9][0-9]*")
# The fields a caller writes free text into: each is redacted before it is
# stored, and fenced when a process other than its author reads it back. `authors`
# holds the session that wrote each one, apart from `session`, which any update
# stamps: a status change is no evidence about text it did not touch.
TEXT_FIELDS = ("subject", "description", "active_form", "owner", "metadata")
# A metadata key is a label, `closed` or `resumed`, and not text: it is stored and
# shown as it is, so it can be neither redacted nor fenced.
_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{1,40}")
# The listing row: what a caller scans to pick the next step, no bodies.
# `metadata` rides along because it is where a run records how each task closed
# (`_audit-coverage.md`'s `metadata.closed`). Without it the readback before
# reporting showed every closed task as bare `completed`, so a lens closed
# `out of scope` read the same as one that ran clean (audit-cf5f40bd).
SUMMARY_KEYS = ("id", "subject", "status", "owner", "blocked_by", "metadata")
# An anchor is `path` or `path:START-END`, relative to the project root.
_ANCHOR_RE = re.compile(r"(?P<path>.+?)(?::(?P<start>[0-9]+)-(?P<end>[0-9]+))?")
# The fingerprint of a file or line range that does not exist.
ABSENT = "absent"

State = dict[str, Any]


class TaskStoreError(Exception):
    """The task file cannot be used as it is; the message names it."""


def locate(root: Path) -> Path | None:
    """`<git dir>/nitpicker/tasks.json` for `root`, or None outside git.

    None also when git is missing or does not answer in `GIT_TIMEOUT`: the
    caller then keeps the list in memory and reports `persistent: false`, which
    is the honest answer either way. `core.fsmonitor` and `core.hooksPath` are
    pinned because git reads them from the repository's own config, as
    `pr_common` does for the same reason.
    """
    env = {k: v for k, v in os.environ.items() if k not in _DISCOVERY_ENV}
    try:
        # A literal argv, no shell: nothing in it comes from outside this module.
        proc = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "rev-parse",
                "--absolute-git-dir",
            ],
            cwd=root,
            env=env,
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return Path(os.fsdecode(proc.stdout.strip())) / "nitpicker" / FILE_NAME


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def redacted(value: Any) -> Any:
    """`value` with every string in it passed through `findings.redact`.

    The file outlives the session, so a credential pasted into a subject or a
    metadata note would otherwise sit on disk after the run that saw it.
    """
    if isinstance(value, str):
        return findings.redact(value)
    if isinstance(value, dict):
        return {k: redacted(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redacted(v) for v in value]
    return value


def _keys(value: Any) -> Generator[str, None, None]:
    """Every object key in `value`, at any depth."""
    if isinstance(value, dict):
        yield from value
        value = [*value.values()]
    if isinstance(value, list):
        for item in value:
            yield from _keys(item)


def _labelled(metadata: dict) -> dict:
    """`metadata`, or a ValueError when a key in it is not a label.

    The message does not quote the key: it may be the credential.
    """
    if any(not _KEY_RE.fullmatch(k) or findings.redact(k) != k for k in _keys(metadata)):
        raise ValueError(
            "metadata keys must be labels: 1 to 40 letters, digits, '_', '.' or '-', "
            "and no credential. Put text in the value."
        )
    return metadata


def _empty() -> State:
    return {"next_id": 1, "tasks": {}}


def _malformed(path: Path, why: str) -> TaskStoreError:
    return TaskStoreError(
        f"{path}: {why}. The file is left as it is: repair it, or delete it to start an empty list."
    )


def _aware(value: str) -> bool:
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _is_id(raw: Any) -> bool:
    return isinstance(raw, str) and _ID_RE.fullmatch(raw) is not None


def _is_anchor(raw: Any) -> bool:
    return (
        isinstance(raw, dict)
        and isinstance(raw.get("anchor"), str)
        and _ANCHOR_RE.fullmatch(raw["anchor"]) is not None
        and isinstance(raw.get("fingerprint"), str)
    )


def _is_task(raw: Any, next_id: int) -> bool:
    if not isinstance(raw, dict):
        return False
    if any(not isinstance(raw.get(key), kind) for key, kind in _FIELDS.items()):
        return False
    if raw["status"] not in STATUSES or raw["origin"] not in ORIGINS:
        return False
    if not all(_is_id(i) for i in (raw["id"], *raw["blocks"], *raw["blocked_by"])):
        return False
    if not all(_is_anchor(a) for a in raw["anchors"]):
        return False
    if any(not isinstance(raw["authors"].get(field), str) for field in TEXT_FIELDS):
        return False
    if not all(_KEY_RE.fullmatch(k) for k in _keys(raw["metadata"])):
        return False
    # An id at or past next_id would be handed out again.
    return int(raw["id"]) < next_id and _aware(raw["created"]) and _aware(raw["updated"])


def _parse(path: Path, raw: Any) -> State:
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        raise _malformed(path, f"not a schema-{SCHEMA} task list")
    next_id, tasks = raw.get("next_id"), raw.get("tasks")
    if type(next_id) is not int or next_id < 1 or not isinstance(tasks, list):
        raise _malformed(path, "next_id must be a positive integer and tasks a list")
    state: State = {"next_id": next_id, "tasks": {}}
    for i, task in enumerate(tasks):
        if not _is_task(task, next_id) or task["id"] in state["tasks"]:
            raise _malformed(path, f"tasks[{i}] is not a task this store wrote")
        state["tasks"][task["id"]] = task
    return state


def _load(path: Path) -> State:
    """The state in `path`; empty when the file does not exist yet.

    A symlink at the file or its directory is refused rather than followed:
    git never creates one there, so one is a planted redirect.
    """
    for p in (path.parent, path):
        if p.is_symlink():
            raise TaskStoreError(f"{p}: is a symlink; the task list is never read through one")
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return _empty()
    except OSError as exc:
        raise TaskStoreError(f"{path}: cannot read the task list ({exc.strerror})") from None
    try:
        raw = json.loads(data)
    except ValueError as exc:
        raise _malformed(path, f"not JSON ({exc})") from None
    return _parse(path, raw)


def _dump(state: State) -> str:
    payload = {"schema": SCHEMA, "next_id": state["next_id"], "tasks": [*state["tasks"].values()]}
    return json.dumps(payload, indent=2) + "\n"


def _pruned(state: State) -> State:
    cutoff = datetime.now(UTC) - RETENTION
    for task in [*state["tasks"].values()]:
        if task["status"] == "completed" and datetime.fromisoformat(task["updated"]) < cutoff:
            delete(state, task)
    return state


class Store:
    """One task list: the file at `path`, or this process's memory when it is None."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._memory = _empty()

    @property
    def persistent(self) -> bool:
        return self.path is not None

    def read(self) -> State:
        """The current state, as a copy: a change lands only through `transaction`."""
        if self.path is None:
            return copy.deepcopy(self._memory)
        return _load(self.path)

    @contextlib.contextmanager
    def transaction(self) -> Generator[State, None, None]:
        """Yield the state to edit; write it back whole on a clean exit only.

        An exception in the block propagates from the `yield`, so nothing after
        it runs and the stored list is exactly what it was.
        """
        if self.path is None:
            state = copy.deepcopy(self._memory)
            yield state
            self._memory = _pruned(state)
            return
        with findings.store_lock(self.path.parent):
            state = _load(self.path)
            yield state
            findings._atomic_write(self.path, _dump(_pruned(state)), mode=0o600)


def find(state: State, tid: str) -> dict:
    """The stored task, or a ValueError naming the id the caller passed."""
    if tid not in state["tasks"]:
        raise ValueError(f"no task with id {tid!r}")
    return state["tasks"][tid]


def add(
    state: State,
    session: str,
    subject: str,
    *,
    description: str = "",
    active_form: str = "",
    metadata: dict | None = None,
    status: str = "pending",
    anchors: list[str] | None = None,
    root: Path | None = None,
    origin: str = "task",
) -> dict:
    """Store a task under the next id and return it. Ids are never reused.

    `anchors` are already normalised by `anchors()`; each is fingerprinted
    against `root` here.
    """
    stamp = now()
    task = {
        "id": str(state["next_id"]),
        "subject": redacted(subject),
        "description": redacted(description),
        "active_form": redacted(active_form),
        "status": status,
        "owner": "",
        "blocks": [],
        "blocked_by": [],
        "metadata": redacted(_labelled(metadata or {})),
        "created": stamp,
        "updated": stamp,
        "session": session,
        "anchors": _fingerprinted(root, anchors or []),
        "origin": origin,
        "authors": dict.fromkeys(TEXT_FIELDS, session),
    }
    state["next_id"] += 1
    state["tasks"][task["id"]] = task
    return task


def edit(
    task: dict,
    session: str,
    changes: dict,
    root: Path | None,
    anchors: list[str] | None = None,
) -> None:
    """Apply `changes` to `task`, re-fingerprint its anchors, stamp it as `session`'s.

    Every update re-fingerprints, so the task reads `current` afterwards: the
    caller updating it is the one vouching for the tree as it now is. `anchors`
    replaces the list when given.
    """
    _labelled(changes.get("metadata", {}))
    for key, value in changes.items():
        if key in TEXT_FIELDS:
            value = redacted(value)
            task["authors"][key] = session
        task[key] = value
    names = [a["anchor"] for a in task["anchors"]] if anchors is None else anchors
    task["anchors"] = _fingerprinted(root, names)
    task["updated"], task["session"] = now(), session


def anchors(root: Path | None, given: list[str]) -> list[str]:
    """Each of `given` as a stored anchor: inside `root`, relative to it, range in order.

    A ValueError names the first one that is not. Only the path's containment is
    checked here; a file that does not exist yet is a valid anchor, fingerprinted
    `absent`, so creating it later reads as a change.
    """
    if not given:
        return []
    if root is None:
        raise ValueError("anchors need a project root, and this server has none")
    return [_anchor(root, text) for text in given]


def _anchor(root: Path, text: str) -> str:
    match = _ANCHOR_RE.fullmatch(text)
    if match is None or Path(match["path"]).is_absolute():
        raise ValueError(f"anchor {text!r} must be a path relative to the project root")
    start, end = match["start"], match["end"]
    if start is not None and not 1 <= int(start) <= int(end):
        raise ValueError(f"anchor {text!r}: lines count from 1 and START must not pass END")
    # Stored as the path given and not as what it resolves to, so a link moved to
    # another file reads as a change. Both must stay inside the root.
    path = Path(os.path.normpath(root / match["path"]))
    if not (path.is_relative_to(root) and path.resolve().is_relative_to(root)):
        raise ValueError(f"anchor {text!r} is outside the project root")
    rel = path.relative_to(root).as_posix()
    return rel if start is None else f"{rel}:{start}-{end}"


def fingerprint(root: Path, anchor: str) -> str:
    """sha256 of the anchored file or line range, or `ABSENT`.

    Absent covers a missing file, a range past its end, and a path that now
    resolves outside `root`: a link planted after the anchor was stored is never
    followed out of the project, so a file swapped for one reads as a change.
    """
    match = _ANCHOR_RE.fullmatch(anchor)
    if match is None:
        return ABSENT
    path = (root / match["path"]).resolve()
    if not path.is_relative_to(root):
        return ABSENT
    try:
        data = path.read_bytes()
    except OSError:
        return ABSENT
    if match["start"] is not None:
        lines = data.splitlines(keepends=True)
        start, end = int(match["start"]), int(match["end"])
        if end > len(lines):
            return ABSENT
        data = b"".join(lines[start - 1 : end])
    return hashlib.sha256(data).hexdigest()


def _fingerprinted(root: Path | None, names: list[str]) -> list[dict]:
    if not names:
        return []
    if root is None:
        raise ValueError("anchors need a project root, and this server has none")
    return [{"anchor": name, "fingerprint": fingerprint(root, name)} for name in names]


def validation(task: dict, root: Path | None, session: str) -> str:
    """Whether an open task still describes the tree: current, stale or unverified.

    - `stale`: an anchor's file or range changed, appeared or disappeared since
      the task was last updated.
    - `current`: every anchor matches; or there are none and `session` — this
      server process — made the last update, so nothing has had a chance to
      change behind it.
    - `unverified`: no anchors, and the last update came from an earlier process.
      Nothing here can say whether its work happened since.

    The server only fingerprints. A check recorded in a task is never run.
    """
    if not task["anchors"]:
        return "current" if task["session"] == session else "unverified"
    if root is None:
        return "unverified"
    changed = any(fingerprint(root, a["anchor"]) != a["fingerprint"] for a in task["anchors"])
    return "stale" if changed else "current"


def link(blocker: dict, blocked: dict) -> None:
    """Record that `blocker` blocks `blocked`, once, on both tasks."""
    if blocked["id"] not in blocker["blocks"]:
        blocker["blocks"].append(blocked["id"])
    if blocker["id"] not in blocked["blocked_by"]:
        blocked["blocked_by"].append(blocker["id"])


def delete(state: State, task: dict) -> None:
    """Remove a task and every link to it, so no task stays blocked by a ghost."""
    del state["tasks"][task["id"]]
    for other in state["tasks"].values():
        for key in ("blocks", "blocked_by"):
            if task["id"] in other[key]:
                other[key].remove(task["id"])
