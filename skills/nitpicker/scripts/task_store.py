"""The task list behind the MCP task tools: one JSON file per project root.

Library module, imported by `mcp_server.py`. The tools used to keep their list
in a dict that died with the server process, so a restart, a crash or a second
registered server (project scope and plugin scope) each started from nothing
while the work they tracked was still half done in the tree.

The list now lives at `<git dir>/nitpicker/tasks.json`, the git dir from
`git rev-parse --absolute-git-dir` in the allowed project root. It is inside
git's own directory, so it is never committed and never shows in `git status`,
and each worktree has its own. A project root below the top of its worktree has
a file of its own beside that one. Outside a git repository, where git cannot be run or
files cannot be locked, or where the git dir does not say that it is this worktree's, the
store is the process, as before, and the tools say so with `persistent: false`.

Every mutation reads the file and writes it back under `findings.store_lock`
through `findings._atomic_write`, the one writer every store file goes
through, so a crash mid-write leaves the previous file and two servers writing
in turn keep both writes. All of it is done in one folder held open meanwhile, so
it stays with one list where the path comes to lead to another. A file this module
cannot read as a list it wrote is an error naming it: it is never overwritten or
emptied, because the tasks in it may be the only record of where an interrupted run
stopped.

Every session on a project runs as the same user, who can write this file too. So what is
refused here keeps one session from undoing another's work by mistake: that a task was read,
which list was meant, that a run had time to see a closed task. It cannot tell whether the
user allowed a change, and does not stop a session that sets out to make one.
"""

import contextlib
import copy
import hashlib
import json
import math
import os
import re
import secrets
import stat
import subprocess
import sys
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import findings

SCHEMA = 1
STATUSES = ("pending", "in_progress", "completed")
FILE_NAME = "tasks.json"
# A completed task older than this is no longer on the list, and the next write takes it
# out of the file. An open one is kept however old it is: it is the record of unfinished
# work. Not so an entry of a todo list, open or not. Its session sends that list whole each
# time, and nothing closes what it leaves when it ends. Until then that session keeps its
# own open ones; another one cannot tell that it is there. A completed task with a link to one
# that is kept is kept too.
RETENTION = timedelta(days=7)
# How long a completed task that another session has written to stays before a call can delete
# it. Nothing brings it back after that, so this is the time its run has to see that it was
# closed and to open it again: a day, so that a run left overnight has it too.
REOPENING = timedelta(days=1)
# A list takes no change that makes it larger than this, by what `_size` says of its tasks.
# What sessions leave open has no other end, and each session reads, lists and writes back
# all of it.
_LIST_BYTES = 2**21
# What each task is counted as at least, so that this much of its text and links is taken on
# a full list too: it can be how the work on it ended.
_TASK_BYTES = 2**11
# What an anchor is counted as beside its path, whether its file is there or not.
_ANCHOR_BYTES = 2**7
GIT_TIMEOUT = 10
_CUT_SHORT = "git did not finish, so it is not known where the task list is. Send the call again."
_BAD_CONFIG = (
    "git cannot read its config here, so it is not known where the task list is. Repair what "
    "`git status` names in the project, then send the call again."
)
# A line or a value in it, a file that does not open, one that is no file, a circle.
_BAD_CONFIG_RE = re.compile(
    rb"fatal: (bad (\w+ )?config |unable to access '"
    rb"|unknown error occurred while reading the config|exceeded maximum include depth)"
)
# No more than this is read of a file, and a larger one has no fingerprint.
_MAX_BYTES = 4 * 2**20
# A listing reads no further file once it has read this much: it looks at what every session
# on the project has left open. Finding a file counts as `_LOOK_BYTES`, about the time it takes.
_LISTING_BYTES = 64 * 2**20
_LOOK_BYTES = 2**15
# Inherited from a parent git process (a hook, `git rebase -x`), these point
# discovery at that process's repository instead of the project root.
_DISCOVERY_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
# Going through a directory takes the right to search it, not to list it. O_SEARCH
# asks for that much, and so does Linux's O_PATH. Where Python has neither, what is
# under a directory that cannot be listed is `UNREADABLE`.
_O_SEARCH = getattr(os, "O_SEARCH", getattr(os, "O_PATH", 0))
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
    "revision": int,
}
# Which tool made a task: `np_todo_write` replaces only the entries it made.
ORIGINS = ("task", "todo")
_ID_RE = re.compile(r"[1-9][0-9]*")
# A list's own name. Every answer carries it unfenced, so a file whose name is
# anything but this is not read.
_LIST_ID_RE = re.compile(r"[0-9a-f]{8}")
# The fields a caller writes free text into: each is redacted before it is
# stored, and fenced when a process other than its author reads it back. `authors`
# holds the session that wrote each one, apart from `session`: a status change is no
# evidence about text it did not touch. `session` is the only one to have updated the
# task, and empty once a second one has.
TEXT_FIELDS = ("subject", "description", "active_form", "owner", "metadata")
# What `authors` names a session for: every text field, and the anchor paths.
AUTHORED = (*TEXT_FIELDS, "anchors")
# The listing row: what a caller scans to pick the next step, no bodies.
# `metadata` rides along because it is where a run records how each task closed
# (`_audit-coverage.md`'s `metadata.closed`). Without it the readback before
# reporting showed every closed task as bare `completed`, so a lens closed
# `out of scope` read the same as one that ran clean (audit-cf5f40bd).
SUMMARY_KEYS = ("id", "subject", "status", "owner", "blocked_by", "metadata")
# An anchor is `path` or `path:START-END`, relative to the project root.
_ANCHOR_RE = re.compile(r"(?P<path>.+?)(?::(?P<start>[0-9]+)-(?P<end>[0-9]+))?")
# The fingerprint of a file or line range that does not exist, and of whatever is
# there but is not a file this process can read.
ABSENT = "absent"
UNREADABLE = "unreadable"

State = dict[str, Any]


class TaskStoreError(Exception):
    """The task file cannot be used as it is; the message names it."""


def _ask_git(root: Path, *question: str) -> bytes | None:
    """git's answer to one question in `root`, None where it has none for it or there is
    no git to run.

    One that was cut short has not said that there is no repository, so it is a
    TaskStoreError: with a list in memory instead, a run did not see the project's own.
    So is one to a git that cannot read its config, which can be repaired.

    One question a call: the answers are paths, a path can hold a newline, and git
    separates two answers with nothing else. `core.fsmonitor` and `core.hooksPath`
    are pinned because git reads them from the repository's own config, as
    `pr_common` does for the same reason.
    """
    env = {k: v for k, v in os.environ.items() if k not in _DISCOVERY_ENV}
    # Its errors in English, for `_BAD_CONFIG_RE`.
    env["LC_ALL"] = "C"
    pinned = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")
    try:
        # No shell, and `question` is made of literals in `locate` and `_names`.
        proc = subprocess.run(
            ["git", *pinned, *question],
            cwd=root,
            env=env,
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT,
        )
    except (FileNotFoundError, PermissionError):
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        raise TaskStoreError(_CUT_SHORT) from exc
    if proc.returncode < 0:
        raise TaskStoreError(_CUT_SHORT)
    # git exits alike where there is no repository, where it does not trust the owner of one
    # or know its format, and here. The others can be so for good, and are None: with an
    # error there, no task could be tracked at all.
    if _BAD_CONFIG_RE.search(proc.stderr):
        raise TaskStoreError(_BAD_CONFIG)
    return proc.stdout.removesuffix(b"\n") if proc.returncode == 0 else None


def _names(git_dir: bytes, root: Path, top: bytes) -> bool:
    """Whether `git_dir`, found from `root`, says itself that its worktree is at `top`.

    Of a linked worktree the file `gitdir` in there says where its `.git` file is, and of a
    submodule `core.worktree` says where it is. git keeps both right when it moves one.

    It goes no further than git does: another directory at the old path of a worktree that
    was moved by hand, with a `.git` file that leads here, is that worktree to git, which
    lets a commit there move its branch, and so its list is the one found from there. That
    is so only for the user who owns the repository, and can open the list as it is: git
    has no repository in a directory of another owner, unless `safe.directory` trusts it.
    """
    folder = Path(os.fsdecode(git_dir))
    try:
        with open(folder / "gitdir", "rb", opener=_unlinked) as f:
            # More than any path is long. None of a pipe that is held open and empty.
            way_back = (f.read(2**16) or b"").removesuffix(b"\n").removesuffix(b"/.git")
    except OSError:
        asked = ("config", "-z", "--show-scope", "--get-all", "core.worktree")
        said = (_ask_git(root, *asked) or b"").split(b"\0")
        # One from the user's config or the environment is not said by the git dir, and git
        # does not go by it. Of its own the last one counts, as it does to git.
        scopes = (b"local", b"worktree")
        own = [v for scope, v in zip(said[::2], said[1::2], strict=False) if scope in scopes]
        if not own:
            return False
        way_back = own[-1]
    if b"\0" in way_back:
        return False
    return _real(folder / os.fsdecode(way_back)) == _real(Path(os.fsdecode(top)))


def _taken(path: Path) -> bool:
    """Whether there is a list at `path`, or something that only an error can tell of.

    A folder that cannot be searched may hold one. So may what a link in place of the
    folder leads to, and that is not looked at.
    """
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return path.parent.is_symlink()
    except OSError:
        # Not known to be absent, so it counts as there.
        pass
    return True


def _started(path: Path) -> bool:
    """Whether there is a list at `path`, an empty one made here where there was none.

    Where none can be made the list is one in memory. One that is there and cannot be
    written is still the list: its tasks can be read, and a change to one is an error,
    where a list in memory would hide them.

    Made, and not tried out first: a sandbox can go by what is written, by how, and by
    its name, and modes and mounts say nothing of it. So the first task call writes a
    list, a listing too, and every session finds the same one from then on.
    """
    if _taken(path):
        return True
    try:
        with Store(path, "").transaction():
            pass
    except (OSError, TaskStoreError, findings.FindingError):
        # Another session may have started one meanwhile.
        return _taken(path)
    return True


def locate(root: Path) -> Path | None:
    """`<git dir>/nitpicker/tasks.json` for `root`, or None outside git.

    A `root` below the top of its worktree gets a file named by a digest of its
    path there. Sharing one let a server confined to a nested project change the
    wider project's tasks, and check their anchors against the wrong files.

    None where the git dir is not the `.git` directory at that top and does not `_names` it.
    A `.git` file or link can lead to any project's git dir, and a server confined to this
    one then read, changed or made a list in there. So a worktree that was moved without
    git has none before `git worktree repair`, and one made with `--separate-git-dir` none
    before `core.worktree` is set there.

    None also when git is missing, on a platform without `fcntl` (Windows), where nothing
    would lock the shared file, and where no list can be `_started`: the caller then keeps
    the list in memory and reports `persistent: false`, which is the honest answer each
    time. A TaskStoreError when git does not finish, in `GIT_TIMEOUT` or at all, and when
    it cannot read its config, which can be repaired.
    """
    if findings.fcntl is None:
        return None
    git_dir = _ask_git(root, "rev-parse", "--absolute-git-dir")
    prefix = _ask_git(root, "rev-parse", "--show-prefix")
    if git_dir is None or prefix is None:
        return None
    # `prefix` is empty at the top of the worktree, and ends in a slash below it.
    top = (os.fsencode(os.path.realpath(root)) + b"/").removesuffix(prefix)
    if git_dir != top + b".git" and not _names(git_dir, root, top):
        return None
    name = f"tasks-{hashlib.sha256(prefix).hexdigest()[:16]}.json" if prefix else FILE_NAME
    path = Path(os.fsdecode(git_dir)) / "nitpicker" / name
    return path if _started(path) else None


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def redacted(value: Any) -> Any:
    """`value` with every string in it, object keys too, passed through `findings.redact`.

    The file outlives the session, so a credential pasted into a subject or a
    metadata note would otherwise sit on disk after the run that saw it. Two keys
    of one object that redact to the same text are a ValueError: kept, one of them
    would silently replace the other.
    """
    if isinstance(value, str):
        return findings.redact(value)
    if isinstance(value, dict):
        kept = {findings.redact(k): redacted(v) for k, v in value.items()}
        if len(kept) < len(value):
            raise ValueError("two keys of one metadata object are the same once redacted")
        return kept
    if isinstance(value, list):
        return [redacted(v) for v in value]
    return value


def _empty(list_id: str) -> State:
    return {"list_id": list_id, "next_id": 1, "tasks": {}}


def _malformed(path: Path, why: str) -> TaskStoreError:
    return TaskStoreError(
        f"{path}: {why}. The file is left as it is: repair it, or stop every session on "
        "this project and delete it to start an empty list."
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
    # The type itself: a bool is an int to isinstance.
    if any(type(raw.get(key)) is not kind for key, kind in _FIELDS.items()):
        return False
    if raw["status"] not in STATUSES or raw["origin"] not in ORIGINS:
        return False
    if not all(_is_id(i) for i in (raw["id"], *raw["blocks"], *raw["blocked_by"])):
        return False
    if not all(_is_anchor(a) for a in raw["anchors"]):
        return False
    if any(not isinstance(raw["authors"].get(field), str) for field in AUTHORED):
        return False
    # An id at or past next_id would be handed out again.
    return int(raw["id"]) < next_id and _aware(raw["created"]) and _aware(raw["updated"])


def _parse(path: Path, raw: Any) -> State:
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        raise _malformed(path, f"not a schema-{SCHEMA} task list")
    list_id, next_id, tasks = raw.get("list_id"), raw.get("next_id"), raw.get("tasks")
    if not isinstance(list_id, str) or not _LIST_ID_RE.fullmatch(list_id):
        raise _malformed(path, "list_id must be eight hexadecimal digits")
    if type(next_id) is not int or next_id < 1 or not isinstance(tasks, list):
        raise _malformed(path, "next_id must be a positive integer and tasks a list")
    state: State = {"list_id": list_id, "next_id": next_id, "tasks": {}}
    for i, task in enumerate(tasks):
        if not _is_task(task, next_id) or task["id"] in state["tasks"]:
            raise _malformed(path, f"tasks[{i}] is not a task this store wrote")
        state["tasks"][task["id"]] = task
    return state


def _unlinked(path: str, flags: int, folder: int | None = None) -> int:
    """`open`'s opener for a path that must be no link, in `folder` where that is given.
    A pipe there opens at once."""
    return os.open(path, flags | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=folder)


def _direct(path: Path) -> None:
    """A TaskStoreError where `path` goes through a symlink, at any part of it.

    `locate` found it with every link followed, and it is kept for as long as the server
    runs. So a link in it is one that was put in since, and leads to another project's list
    or to one that was planted.
    """
    if _real(path) != path:
        raise TaskStoreError(
            f"{path}: it or a folder it is in is a symlink, and the task list is never read "
            "through one. If the project was moved, restart the server."
        )


def _folder(path: Path) -> int:
    """A descriptor of the folder `path` is in, which is made where there is none.

    Opened from the top down, following no link, so one that is put in after `_direct`
    looked leads nowhere. The git dir is not made: it is gone with its project.
    """
    top, folder = Path(path.anchor), path.parent
    how = _O_SEARCH | _O_DIRECTORY | _O_NOFOLLOW
    git_dir = _beneath(top, folder.parent.relative_to(top), how)
    try:
        # There already but for the first time. Where it cannot be made, it does not open.
        with contextlib.suppress(OSError):
            os.mkdir(folder.name, dir_fd=git_dir)
        return os.open(folder.name, how, dir_fd=git_dir)
    finally:
        os.close(git_dir)


@contextlib.contextmanager
def _opened(path: Path | None) -> Generator[int | None, None, None]:
    """The `_folder` of `path`, held open for the block, or None for a list in memory.

    What is locked, read and written by its name in there is in one folder, wherever the
    path has come to lead meanwhile.
    """
    if path is None:
        yield None
        return
    _direct(path)
    try:
        folder = _folder(path)
    except OSError as exc:
        raise TaskStoreError(
            f"{path}: cannot read the task list ({exc.strerror}). If the project was moved, "
            "restart the server."
        ) from None
    try:
        yield folder
    finally:
        os.close(folder)


def _load(path: Path, folder: int) -> State | None:
    """The state in the file `path` names in `folder`; None when there is none yet.

    A symlink is refused, as `_direct` says. So is anything else that is not a file: a
    pipe would be read until something wrote to it, under the lock every other session
    waits for.
    """
    try:
        with open(path.name, "rb", opener=partial(_unlinked, folder=folder)) as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise TaskStoreError(f"{path}: is not a regular file, so it holds no task list")
            data = f.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise TaskStoreError(f"{path}: cannot read the task list ({exc.strerror})") from None
    try:
        raw = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise _malformed(path, f"not JSON ({exc})") from None
    return _parse(path, raw)


def _dump(state: State) -> str:
    """The file's text. Not indented: that took many times as long, and more the deeper
    `metadata` is nested, so the size of a value did not say what it adds to the file."""
    payload = {"schema": SCHEMA, **state, "tasks": [*state["tasks"].values()]}
    return json.dumps(payload) + "\n"


def _size(state: State) -> int:
    """What the tasks in `state` count as toward `_LIST_BYTES`.

    That is what callers can make longer: text, links and anchors. The rest of a row is
    some 500 bytes. Counted on top of `_TASK_BYTES` it would take that room away again.
    """
    size = 0
    for task in state["tasks"].values():
        own = [task[key] for key in (*TEXT_FIELDS, "blocks", "blocked_by")]
        size += max(len(json.dumps(own)), _TASK_BYTES)
        size += sum(len(json.dumps(a["anchor"])) + _ANCHOR_BYTES for a in task["anchors"])
    return size


def _version(task: dict) -> str:
    """A digest of the whole stored row.

    Not its `updated` stamp: a link made or dropped from the other end changes a
    task without touching that.
    """
    return hashlib.sha256(json.dumps(task, sort_keys=True).encode()).hexdigest()


def _prune(state: State, session: str) -> None:
    """Drop the completed tasks and todo entries past `RETENTION`, and change no row that stays.

    An open entry that `session` made, and no other has written to, stays.

    `delete` takes a task's links out of the rows at their other end. Those can be
    another session's, which has not read the change and did not ask for one, so a task
    linked to one that stays does too. Found from those that stay, so each task's links
    are gone through once: this runs at every read, and in a change the list is locked.
    """
    cutoff = datetime.now(UTC) - RETENTION
    old = {
        tid: task
        for tid, task in state["tasks"].items()
        if (
            task["status"] == "completed"
            or (task["origin"] == "todo" and task["session"] != session)
        )
        and datetime.fromisoformat(task["updated"]) < cutoff
    }
    stay = [task for tid, task in state["tasks"].items() if tid not in old]
    while stay:
        task = stay.pop()
        for tid in (*task["blocks"], *task["blocked_by"]):
            if tid in old:
                stay.append(old.pop(tid))
    for tid in old:
        del state["tasks"][tid]


class Store:
    """One task list as `session` uses it: the file at `path`, or memory when it is None."""

    def __init__(self, path: Path | None, session: str) -> None:
        self.path = path
        self.session = session
        # The name of the list this process starts, if it does. Every list counts ids from
        # 1, so an id alone does not say which task it is once there has been a second.
        self._list_id = secrets.token_hex(4)
        # The name of the list in the file and its next id, as last read or written here.
        self._on, self._next_id = "", 1
        self._memory = _empty(self._list_id)
        self._seen: dict[str, str] = {}

    @property
    def persistent(self) -> bool:
        return self.path is not None

    @property
    def unused(self) -> bool:
        """Whether this is a list in memory that has issued no id."""
        return self.path is None and self._memory["next_id"] == 1

    def _stored(self, path: Path, folder: int) -> State:
        """The file's state, or an empty one where this process has been on no list yet.

        Once it has been on one, it goes on with that one only. The path was found once and
        is kept, so a list that is gone, has another name or has issued fewer ids says that
        it was deleted or restored, or that another project is there now. What was left was
        taken for the list then, with no word of the tasks that were not on it.
        """
        state = _load(path, folder)
        if state is None:
            if not self._on:
                return _empty(self._list_id)
        elif self._on in ("", state["list_id"]) and self._next_id <= state["next_id"]:
            self._on, self._next_id = state["list_id"], state["next_id"]
            return state
        raise TaskStoreError(
            f"{path}: no longer holds the list this server has been on. It was deleted, or "
            "replaced by an older copy or another list, or the project was. Restart the "
            "server to go on with what is there now, and use no id from before: it can be "
            "another task's there."
        )

    def read(self) -> State:
        """The current state, as a copy: a change lands only through `transaction`.

        What has expired is left out here and not at the write. There, a change to such a
        task was accepted and dropped in one call.
        """
        with _opened(self.path) as folder:
            return self._current(folder)

    def _current(self, folder: int | None) -> State:
        """What `read` gives, from the `folder` that is held open."""
        if self.path is None or folder is None:
            state = copy.deepcopy(self._memory)
        else:
            state = self._stored(self.path, folder)
        _prune(state, self.session)
        return state

    def saw(self, task: dict) -> None:
        """Record that this process's caller knows `task` as it now is."""
        self._seen[task["id"]] = _version(task)

    def seen(self, task: dict) -> bool:
        """Whether nobody else has changed `task` since `saw`.

        The id names whatever the row now says: without this a run could close
        work it had never read.
        """
        return self._seen.get(task["id"]) == _version(task)

    def validations(self, state: State, root: Path | None) -> dict[str, str]:
        """The `validation` of each open task in `state`, by id, as a listing gives it.

        About `_LISTING_BYTES` are read for it, and a task with an anchor that is not reached
        is `unverified`. What this session has `seen` comes first and then the newest, so
        the tasks others left take nothing from the ones it works on.
        """
        tasks = [t for t in reversed(state["tasks"].values()) if t["status"] != "completed"]
        said: dict[str, str] = {}
        left: float = _LISTING_BYTES
        for task in sorted(tasks, key=self.seen, reverse=True):
            said[task["id"]], left = _checked(task, root, self.session, left)
        return said

    def _lock(self, folder: int | None) -> contextlib.AbstractContextManager:
        """This list's own lock. The folder holds a list for each root in the worktree."""
        if self.path is None:
            return contextlib.nullcontext()
        which = self.path.stem.removeprefix("tasks")
        return findings.store_lock(self.path.parent, f".lock{which}", folder)

    @contextlib.contextmanager
    def transaction(self) -> Generator[State, None, None]:
        """Yield the state to edit; write it back whole on a clean exit only.

        An exception in the block propagates from the `yield`, so nothing after
        it runs and the stored list is exactly what it was.

        A task this process makes here, or had `seen` before, is still `seen`
        after: the change is its own. One it had not seen stays that way.

        Every row that changed here and that another session made or updated loses its
        `session`. They are found by comparing, since a link and a deletion both write to
        rows no caller named.

        A change that makes the list larger, where it is then over `_LIST_BYTES`, is a
        TaskStoreError, and nothing of it is stored. That holds for every session alike. What
        a task takes within `_TASK_BYTES` never makes the list larger.
        """
        with _opened(self.path) as folder, self._lock(folder):
            state = self._current(folder)
            before, size = (
                {tid: _version(task) for tid, task in state["tasks"].items()},
                _size(state),
            )
            unseen = {tid for tid, version in before.items() if self._seen.get(tid) != version}
            yield state
            for tid, task in state["tasks"].items():
                if task["session"] != self.session and _version(task) != before.get(tid):
                    task["session"] = ""
            if max(size, _LIST_BYTES) < _size(state):
                raise TaskStoreError(
                    "the task list is full, and this change is not stored: it takes no further "
                    "task and no further anchors, and no more text and links in a task than "
                    f"{_TASK_BYTES} bytes as JSON, or than it has already. If this added anchors, "
                    "send `anchors: []` in their place: with a part of them the task would read "
                    "`current` after one of the others had changed. If it made a task longer, "
                    "send a shorter note, or a shorter `description` with it, and leave the "
                    "`subject` as it is, by which a later run knows the task. If it added a task, "
                    "use another tracker where this was the run's first change to the list, else "
                    "ask the user which tasks can be deleted: an open one is a run's unfinished "
                    "work, and one that another session has written to can be deleted once it has "
                    "been completed for a day."
                )
            if self.path is None:
                self._memory = state
            else:
                findings._atomic_write(self.path, _dump(state), 0o600, folder)
                self._on, self._next_id = state["list_id"], state["next_id"]
        for tid, task in state["tasks"].items():
            if tid not in unseen:
                self.saw(task)


def expect(state: State, list_id: str | None) -> None:
    """A ValueError when `list_id` is given and names another list than `state`."""
    if list_id not in (None, state["list_id"]):
        raise ValueError(
            f"this server is on list {state['list_id']!r}, where an id from list "
            f"{list_id!r} names another task"
        )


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
    anchors: list[dict] | None = None,
    origin: str = "task",
) -> dict:
    """Store a task under the next id and return it. Ids are never reused.

    `anchors` is what `anchors()` returned.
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
        "metadata": redacted(metadata or {}),
        "created": stamp,
        "updated": stamp,
        "session": session,
        "anchors": anchors or [],
        "origin": origin,
        "authors": dict.fromkeys(AUTHORED, session),
        "revision": 0,
    }
    state["next_id"] += 1
    state["tasks"][task["id"]] = task
    return task


def edit(task: dict, session: str, changes: dict, anchors: list[dict] | None = None) -> None:
    """Apply `changes` to `task`, as `session`.

    `anchors`, as `anchors()` returned it, replaces the list when given. Nothing else
    renews a fingerprint: sending them is how a caller says it has checked the files.
    Fingerprinted on every update, a task given a new owner read `current` to the next
    run, and nobody had looked at what had changed.
    """
    for key, value in changes.items():
        if key in TEXT_FIELDS:
            value = redacted(value)
            task["authors"][key] = session
        task[key] = value
    if anchors is not None:
        task["anchors"], task["authors"]["anchors"] = anchors, session
    # Counted, so that one which repeats what is there changes the row too. In the second
    # of the last one it did not, and of two sessions taking a task over both were let.
    task["revision"] += 1
    task["updated"] = now()


def anchors(root: Path | None, given: list[str]) -> list[dict]:
    """Each of `given` as it is stored, with the fingerprint of what is there now.

    It reads the files, so call it before the list is locked. An anchor is a path
    inside `root`, relative to it, with any range in order: a ValueError names the
    first one that is not. A file that does not exist yet is
    a valid anchor, fingerprinted `absent`, so creating it later reads as a change,
    unless redaction would change its name.
    """
    if not given:
        return []
    if root is None:
        raise ValueError("anchors need a project root, and this server has none: leave them out")
    names = [_anchor(root, text) for text in given]
    return [{"anchor": name, "fingerprint": fingerprint(root, name)} for name in names]


def _real(path: Path) -> Path:
    """`path` with every link followed.

    Not `Path.resolve`, which raises RuntimeError on a symlink loop before Python
    3.13. A loop is only a file that cannot be read.
    """
    return Path(os.path.realpath(path))


def _anchor(root: Path, text: str) -> str:
    match = _ANCHOR_RE.fullmatch(text)
    if match is None or (path := Path(match["path"])).is_absolute() or ".." in path.parts:
        raise ValueError(
            f"anchor {text!r} must be a path relative to the project root, without '..'"
        )
    start, end = match["start"], match["end"]
    if start is not None and not 1 <= int(start) <= int(end):
        raise ValueError(f"anchor {text!r}: lines count from 1 and START must not pass END")
    # Stored as the path given and not as what it resolves to, so a link moved to
    # another file reads as a change. `..` is refused above because after a link it
    # leaves the link's target, so dropping the pair would name another file.
    if not _real(root / path).is_relative_to(root):
        raise ValueError(f"anchor {text!r} is outside the project root")
    # Redacted, the name would open nothing. A file in the tree has its name there
    # already, and an ordinary one can look like an address: `getty@tty1.service`.
    if (shown := findings.redact(text)) != text and not os.path.lexists(root / path):
        raise ValueError(
            f"anchor {shown!r} names no file, and holds what looks like a credential or an address"
        )
    rel = path.as_posix()
    return rel if start is None else f"{rel}:{start}-{end}"


def _beneath(root: Path, path: str | Path, flags: int) -> int:
    """`open`'s opener for `path` under `root`: one component at a time, following no link.

    The caller resolved every link in `path`, so one met here was planted since,
    and the open fails on it. Opened in one call, the path was walked again, and
    such a link led out of the project. A directory on the way is only searched,
    so one that cannot be listed is no obstacle. A pipe with no writer opens at
    once instead of blocking.
    """
    through = _O_SEARCH | _O_DIRECTORY | _O_NOFOLLOW
    *folders, name = Path(path).parts or (".",)
    steps = [(folder, through) for folder in folders]
    fd = os.open(root, through)
    for part, how in [*steps, (name, flags | _O_NOFOLLOW | _O_NONBLOCK)]:
        parent = fd
        try:
            fd = os.open(part, how, dir_fd=parent)
        finally:
            os.close(parent)
    return fd


def _digest(data: bytes, start: int, end: int) -> str:
    """sha256 of lines `start` to `end` of `data`, or `ABSENT` past its end.

    LF, CR and CRLF each end a line, and nothing else does: `data` is bytes.
    """
    lines = data.splitlines(keepends=True)
    if end > len(lines):
        return ABSENT
    return hashlib.sha256(b"".join(lines[start - 1 : end])).hexdigest()


def fingerprint(root: Path, anchor: str) -> str:
    """sha256 of the anchored file or line range, or `ABSENT`, or `UNREADABLE`.

    Absent is a file that is not there, or a range past its end. Unreadable is
    what is there and was not read: a file this process may not open, anything that
    is not a regular file or is over `_MAX_BYTES`, a link loop, and a path that now
    resolves outside `root`.
    A link planted after the anchor was stored is never followed out of the
    project, so a file swapped for one reads as a change. Unreadable too is every
    file where `_beneath` cannot walk (Windows).
    """
    return _look(root, anchor)[0]


def _look(root: Path, anchor: str) -> tuple[str, int]:
    """The `fingerprint` of `anchor`, and the work that took, in bytes read."""
    match = _ANCHOR_RE.fullmatch(anchor)
    if match is None:
        return UNREADABLE, _LOOK_BYTES
    found, data = _read(root, match["path"])
    if not found and match["start"] is None:
        found = hashlib.sha256(data).hexdigest()
    elif not found:
        found = _digest(data, int(match["start"]), int(match["end"]))
    return found, _LOOK_BYTES + len(data)


def _read(root: Path, name: str) -> tuple[str, bytes]:
    """The bytes of the file `name`, after `ABSENT` or `UNREADABLE` where they are not all of it."""
    path = _real(root / name)
    if os.open not in os.supports_dir_fd or not path.is_relative_to(root):
        return UNREADABLE, b""
    try:
        with open(path.relative_to(root), "rb", opener=partial(_beneath, root)) as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return UNREADABLE, b""
            # Not by its size, since it can grow while it is read.
            data = f.read(_MAX_BYTES + 1)
    except (FileNotFoundError, NotADirectoryError):
        return ABSENT, b""
    except OSError:
        return UNREADABLE, b""
    return (UNREADABLE if len(data) > _MAX_BYTES else ""), data


def validation(task: dict, root: Path | None, session: str) -> str:
    """Whether an open task still describes the tree: current, stale or unverified.

    - `stale`: an anchor's file or range changed, appeared, disappeared, or
      stopped or started being readable since the anchors were last set.
    - `current`: every anchor matches; or there are none and `session` — this
      server process — is the only one to have updated it, so nothing has had a
      chance to change behind it.
    - `unverified`: no anchors, and another process made or updated it;
      or an anchor that could not be read then and cannot be now; or no root to
      check anchors in. Nothing here can say whether its work happened since.

    The server only fingerprints. A check recorded in a task is never run.
    """
    return _checked(task, root, session, math.inf)[0]


def _checked(task: dict, root: Path | None, session: str, left: float) -> tuple[str, float]:
    """The `validation` of `task`, and what is left of `left`: no file is read once it is spent.

    An anchor that is not reached leaves the task `unverified`, as one that cannot be read does.
    """
    if not task["anchors"]:
        return ("current" if task["session"] == session else "unverified"), left
    known = True
    for a in task["anchors"]:
        if root is None or left <= 0:
            return "unverified", left
        found, work = _look(root, a["anchor"])
        left -= work
        if found != a["fingerprint"]:
            return "stale", left
        known = known and found != UNREADABLE
    return ("current" if known else "unverified"), left


def reopenable(task: dict) -> bool:
    """Whether the completed `task` was changed within `REOPENING`."""
    return datetime.now(UTC) - datetime.fromisoformat(task["updated"]) < REOPENING


def link(blocker: dict, blocked: dict) -> None:
    """Record that `blocker` blocks `blocked`, once, on both tasks.

    A ValueError where one is an entry of a todo list. The next list its session sends
    replaces it, and the link would go from the other row with it, which can be a task of
    another session that this one has not read.
    """
    for task in (blocker, blocked):
        if task["origin"] == "todo":
            raise ValueError(
                f"task {task['id']!r} is an entry of a todo list, which the next np_todo_write "
                "of its session replaces, so it takes no link: make the step with "
                "np_task_create to link it"
            )
    if blocked["id"] not in blocker["blocks"]:
        blocker["blocks"].append(blocked["id"])
    if blocker["id"] not in blocked["blocked_by"]:
        blocked["blocked_by"].append(blocker["id"])


def linked(state: State, task: dict) -> list[dict]:
    """The tasks with a link to `task`, whose rows `delete` changes too."""
    tid = task["id"]
    return [t for t in state["tasks"].values() if tid in t["blocks"] or tid in t["blocked_by"]]


def delete(state: State, task: dict) -> None:
    """Remove a task and every link to it, so no task stays blocked by a ghost."""
    del state["tasks"][task["id"]]
    for other in linked(state, task):
        for key in ("blocks", "blocked_by"):
            if task["id"] in other[key]:
                other[key].remove(task["id"])
