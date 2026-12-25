"""task_store: the file-backed list behind the MCP task tools, on real files and real git."""

import hashlib
import json
import os
import subprocess
import threading
import tracemalloc
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _loader import load_path

_TOOL = (
    Path(__file__).resolve().parent.parent / "skills" / "nitpicker" / "scripts" / "task_store.py"
)
task_store = load_path("task_store", _TOOL)
needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root opens a file of any mode"
)


def _git(*args: str, cwd: Path) -> None:
    """Run git with no inherited repository variables, so a test run from a git
    hook cannot initialise or commit into the repository running the hook."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", cwd=path)
    return path


def _path(tmp_path: Path) -> Path:
    """A tasks file inside a `.git` directory, where `locate` puts it.

    The `.git` beside it is what ends the store lock's symlink walk at the
    repository, as it does in a real checkout.
    """
    (tmp_path / ".git").mkdir(exist_ok=True)
    return tmp_path / ".git" / "nitpicker" / "tasks.json"


def _record(tid: str = "1", **over) -> dict:
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    task = {
        "id": tid,
        "subject": f"task {tid}",
        "description": "",
        "active_form": "",
        "status": "pending",
        "owner": "",
        "blocks": [],
        "blocked_by": [],
        "metadata": {},
        "created": stamp,
        "updated": stamp,
        "session": "earlier",
        "anchors": [],
        "origin": "task",
        "authors": dict.fromkeys(task_store.AUTHORED, "earlier"),
        "revision": 0,
    }
    return task | over


def _write(path: Path, tasks: list, next_id: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ids = [int(t["id"]) for t in tasks]
    payload = {
        "schema": 1,
        "list_id": "0a1b2c3d",
        "next_id": next_id or max(ids, default=0) + 1,
        "tasks": tasks,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def _subjects(path: Path) -> list[str]:
    return [task["subject"] for task in json.loads(path.read_text(encoding="utf-8"))["tasks"]]


# ── where the list lives ──────────────────────────────────────────────────────


def test_the_list_lives_in_the_git_dir(tmp_path):
    repo = _repo(tmp_path / "repo")
    path = task_store.locate(repo)
    assert path is not None
    assert path.resolve() == (repo / ".git" / "nitpicker" / "tasks.json").resolve()


def _with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A repository, and a second worktree of it."""
    main, linked = _repo(tmp_path / "main"), tmp_path / "wt"
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    no_side_effects = ("-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null")
    _git(*identity, *no_side_effects, "commit", "-q", "--allow-empty", "-m", "x", cwd=main)
    _git("worktree", "add", "-q", str(linked), cwd=main)
    return main, linked


def test_each_worktree_gets_its_own_list(tmp_path):
    main, linked = _with_worktree(tmp_path)
    in_main, in_worktree = task_store.locate(main), task_store.locate(linked)
    assert in_main is not None and in_worktree is not None
    assert in_main != in_worktree
    assert "worktrees" in in_worktree.parts
    assert in_worktree == task_store.locate(linked)


def _separate(git_dir: Path, worktree: Path) -> Path:
    """A repository whose `.git` is a file that leads to `git_dir`."""
    _git("init", "-q", f"--separate-git-dir={git_dir}", str(worktree), cwd=git_dir.parent)
    return worktree


@pytest.mark.parametrize("how", ["file", "link", "nested", "worktree", "submodule", "bare"])
def test_a_git_that_leads_to_another_project_is_not_written_to(tmp_path, how):
    """git goes where a `.git` file or link says. The server is confined to its own project,
    and there it read and changed the other one's tasks, and later made a list of its own."""
    main, _linked = _with_worktree(tmp_path)
    bare, module = tmp_path / "bare.git", tmp_path / "module.git"
    _git("init", "-q", "--bare", str(bare), cwd=tmp_path)
    _git("config", "core.worktree", "../sub", cwd=_separate(module, tmp_path / "sub"))
    of_linked = main / ".git" / "worktrees" / "wt"
    # git changes what is there only when it is told to, however old that is.
    os.utime(of_linked / "gitdir", (0, 0))
    here = main / "nested" if how == "nested" else tmp_path / "here"
    (here / "below").mkdir(parents=True)
    leads_to = {"nested": "../.git", "worktree": of_linked, "submodule": module, "bare": bare}
    if how == "link":
        (here / ".git").symlink_to(main / ".git")
    else:
        way = leads_to.get(how, main / ".git")
        (here / ".git").write_text(f"gitdir: {way}\n", encoding="utf-8")
    before = {*tmp_path.rglob("*")}
    assert task_store.locate(here) is None
    assert task_store.locate(here / "below") is None
    assert {*tmp_path.rglob("*")} == before


def test_a_worktree_that_git_moves_keeps_its_list(tmp_path):
    """The list had the path in its name, so what was open in it stayed behind unseen."""
    main, linked = _with_worktree(tmp_path)
    (linked / "a").mkdir()
    paths = [task_store.locate(root) for root in (linked, linked / "a")]
    assert None not in paths and len(set(paths)) == 2
    moved, by_hand = tmp_path / "moved", tmp_path / "by hand"
    _git("worktree", "move", str(linked), str(moved), cwd=main)
    assert paths == [task_store.locate(root) for root in (moved, moved / "a")]
    # Moved without git, it is no worktree that git knows of until it is told.
    moved.rename(by_hand)
    assert task_store.locate(by_hand) is None
    _git("worktree", "repair", str(by_hand), cwd=main)
    assert paths == [task_store.locate(root) for root in (by_hand, by_hand / "a")]


def test_a_worktree_with_a_relative_way_back_has_its_list(tmp_path):
    """As `worktree.useRelativePaths` has git write it."""
    main, linked = _with_worktree(tmp_path)
    path = task_store.locate(linked)
    way_back = main / ".git" / "worktrees" / "wt" / "gitdir"
    way_back.write_text("../../../../wt/.git\n", encoding="utf-8")
    assert path is not None and task_store.locate(linked) == path


@pytest.mark.parametrize("relative", [True, False])
def test_a_git_dir_elsewhere_has_a_list_where_it_names_its_worktree(tmp_path, relative):
    """git has a submodule's say so, and changes it when it moves that. One made with
    `--separate-git-dir` does not, and a `.git` that leads to one is no proof."""
    git_dir, here, moved = (tmp_path / name for name in ("module.git", "here", "moved"))
    _separate(git_dir, here)
    assert task_store.locate(here) is None
    assert not (git_dir / "nitpicker").exists()
    for now in (here, moved):
        if now == moved:
            here.rename(moved)
            assert task_store.locate(moved) is None
        value = f"../{now.name}" if relative else str(now)
        _git("config", "--file", str(git_dir / "config"), "core.worktree", value, cwd=tmp_path)
        path = task_store.locate(now)
        assert path is not None
        assert path.resolve() == (git_dir / "nitpicker" / "tasks.json").resolve()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a named pipe")
@pytest.mark.parametrize("writer", [False, True])
def test_a_pipe_in_place_of_the_way_back_does_not_hold_a_call_up(tmp_path, writer):
    """With one that has nothing to say, a read gives None and not no bytes."""
    here, pipe = (
        _separate(tmp_path / "module.git", tmp_path / "here"),
        tmp_path / "module.git/gitdir",
    )
    os.mkfifo(pipe)
    held = os.open(pipe, os.O_RDWR) if writer else None
    try:
        assert task_store.locate(here) is None
    finally:
        if held is not None:
            os.close(held)


@pytest.mark.parametrize("where", ["environment", "home"])
def test_only_the_git_dir_itself_says_which_worktree_it_has(tmp_path, monkeypatch, where):
    """git does not go by a `core.worktree` from anywhere else. It was taken for the git
    dir's own, and any project that a `.git` file led there from then had a list in it."""
    here, home = _separate(tmp_path / "module.git", tmp_path / "here"), tmp_path / "home"
    home.mkdir()
    if where == "home":
        (home / ".gitconfig").write_text(f"[core]\n\tworktree = {here}\n", encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    else:
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.worktree")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(here))
    assert task_store._ask_git(here, "config", "--get", "core.worktree") == os.fsencode(here)
    assert task_store.locate(here) is None


def test_a_git_dir_with_a_config_for_each_worktree_names_its_own(tmp_path):
    """`git sparse-checkout` moves a submodule's `core.worktree` there."""
    git_dir, here = tmp_path / "module.git", tmp_path / "here"
    _separate(git_dir, here)
    _git("config", "extensions.worktreeConfig", "true", cwd=here)
    _git("config", "--worktree", "core.worktree", "../here", cwd=here)
    assert (git_dir / "config.worktree").exists()
    assert task_store.locate(here) is not None


@pytest.mark.parametrize("value", ["../here", "../other"])
def test_what_the_git_dir_says_is_not_hidden_by_the_environment(tmp_path, monkeypatch, value):
    """git gives the last value it has, and one from there comes after the git dir's own."""
    here = _separate(tmp_path / "module.git", tmp_path / "here")
    _git("config", "core.worktree", value, cwd=here)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.worktree")
    monkeypatch.setenv(
        "GIT_CONFIG_VALUE_0", str(tmp_path / "other" if value == "../here" else here)
    )
    assert (task_store.locate(here) is None) is (value == "../other")


@pytest.mark.parametrize("last", ["../here", "../other"])
def test_of_two_worktrees_a_git_dir_names_the_last_one_counts(tmp_path, last):
    """As it does to git, which works there and not in the first."""
    here = _separate(tmp_path / "module.git", tmp_path / "here")
    for value in ("../other" if last == "../here" else "../here", last):
        _git(
            "config",
            "--file",
            str(tmp_path / "module.git/config"),
            "--add",
            "core.worktree",
            value,
            cwd=tmp_path,
        )
    assert (task_store.locate(here) is None) is (last == "../other")


@pytest.mark.parametrize(
    "held",
    [b"", b"\n", b"\0/.git\n", b"\xff/.git\n", b"x" * 2**17],
    # pytest puts the id in the environment, and git does not start with one that long.
    ids=["empty", "newline", "nul", "not UTF-8", "too long"],
)
def test_a_way_back_that_is_no_path_leads_nowhere(tmp_path, held):
    here = _separate(tmp_path / "module.git", tmp_path / "here")
    (tmp_path / "module.git" / "gitdir").write_bytes(held)
    assert task_store.locate(here) is None


def test_a_project_that_is_moved_or_linked_to_keeps_its_list(tmp_path):
    """Its git dir goes with it, so the open tasks in there are still its own."""
    repo, moved, link = _repo(tmp_path / "repo"), tmp_path / "moved", tmp_path / "link"
    (repo / "a").mkdir()
    names = [task_store.locate(root).name for root in (repo, repo / "a")]
    repo.rename(moved)
    link.symlink_to(moved)
    for now in (moved, link):
        assert names == [task_store.locate(root).name for root in (now, now / "a")]


def test_each_project_root_in_a_worktree_gets_its_own_list(tmp_path):
    """A server whose root is a nested project resolves anchors against that root,
    so the wider project's list is not its to read or change."""
    repo = _repo(tmp_path / "repo")
    (repo / "a" / "b").mkdir(parents=True)
    (repo / "a-b").mkdir()
    roots = [repo, repo / "a", repo / "a" / "b", repo / "a-b"]
    paths = [task_store.locate(root) for root in roots]
    assert None not in paths
    assert len(set(paths)) == len(roots)
    assert paths == [task_store.locate(root) for root in roots]
    assert {path.parent for path in paths if path} == {task_store.locate(repo).parent}


def test_a_newline_in_a_path_does_not_move_the_list_out_of_the_git_dir(tmp_path):
    repo = _repo(tmp_path / "re\npo")
    nested = repo / "line\nbreak"
    nested.mkdir()
    for root in (repo, nested):
        path = task_store.locate(root)
        assert path is not None
        assert path.parent.resolve() == (repo / ".git" / "nitpicker").resolve()


def test_outside_a_repository_there_is_no_file(tmp_path):
    assert task_store.locate(tmp_path) is None
    # An empty `.git` is a marker to `find_repo_root`, not a repository to git.
    (tmp_path / ".git").mkdir()
    assert task_store.locate(tmp_path) is None


def test_without_git_there_is_no_file(tmp_path, monkeypatch):
    repo = _repo(tmp_path / "repo")
    monkeypatch.setenv("PATH", str(tmp_path / "no-binaries-here"))
    assert task_store.locate(repo) is None


@pytest.mark.parametrize("how", ["too slow", "not started", "killed"])
def test_a_git_that_is_cut_short_is_an_error_and_not_an_answer(tmp_path, monkeypatch, how):
    """It was taken for "no repository". The run then began on a list in memory, did not see
    what the project's own list held, and its steps were gone at the next restart."""
    repo = _repo(tmp_path / "repo")

    def cut_short(cmd, **_k):
        if how == "too slow":
            raise subprocess.TimeoutExpired(cmd, task_store.GIT_TIMEOUT)
        if how == "not started":
            raise BlockingIOError(11, "Resource temporarily unavailable")
        return subprocess.CompletedProcess(cmd, -9, b"", b"")

    with monkeypatch.context() as patch:
        patch.setattr(task_store.subprocess, "run", cut_short)
        with pytest.raises(task_store.TaskStoreError, match="Send the call again"):
            task_store.locate(repo)
    assert task_store.locate(repo) is not None


@pytest.mark.parametrize(
    "broken", [b"[broken\n", b"[core]\n\tbare = maybe\n"], ids=["line", "value"]
)
@pytest.mark.parametrize("whose", ["repository", "user"])
def test_a_config_git_cannot_read_is_an_error_and_not_an_answer(
    tmp_path, monkeypatch, whose, broken
):
    """git exits as it does where there is no repository. A run began on a list in memory,
    and stayed on it once the config was repaired."""
    repo, home = _repo(tmp_path / "repo"), tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    config = repo / ".git/config" if whose == "repository" else home / ".gitconfig"
    sound = config.read_bytes() if config.exists() else b""
    path = task_store.locate(repo)
    config.write_bytes(sound + broken)
    with pytest.raises(task_store.TaskStoreError, match="cannot read its config"):
        task_store.locate(repo)
    config.write_bytes(sound)
    assert path is not None and task_store.locate(repo) == path


@pytest.mark.parametrize(
    "fault",
    [
        pytest.param(lambda config: config.touch(mode=0), id="closed", marks=needs_permissions),
        pytest.param(lambda config: config.mkdir(), id="folder"),
        pytest.param(lambda config: config.symlink_to(config.name), id="loop"),
        pytest.param(
            lambda config: config.write_text("[include]\n\tpath = config\n", encoding="utf-8"),
            id="circle",
        ),
    ],
)
def test_a_config_git_cannot_open_is_an_error_too(tmp_path, fault):
    """git has other words for each of these than for a line it cannot make out."""
    repo = _repo(tmp_path / "repo")
    config, path = repo / ".git/config", task_store.locate(repo)
    config.rename(tmp_path / "sound")
    fault(config)
    with pytest.raises(task_store.TaskStoreError, match="cannot read its config"):
        task_store.locate(repo)
    config.rename(tmp_path / "faulty")
    (tmp_path / "sound").rename(config)
    assert path is not None and task_store.locate(repo) == path


def test_git_is_asked_for_its_errors_in_english(tmp_path, monkeypatch):
    """One of them is told from the others by its words, and git translates them."""
    repo, said, run = _repo(tmp_path / "repo"), [], subprocess.run
    monkeypatch.setenv("LC_ALL", "fi_FI.UTF-8")

    def noted(cmd, **given):
        said.append(given["env"]["LC_ALL"])
        return run(cmd, **given)

    monkeypatch.setattr(task_store.subprocess, "run", noted)
    assert task_store.locate(repo) is not None
    assert set(said) == {"C"}


def _of_another_owner(monkeypatch):
    """Has git take each repository for another user's."""
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    # A machine's own config can trust every owner, and GitHub's runners have one that does.
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    # So can the environment this runs in, where a caller of git has put one.
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)


def test_a_directory_in_place_of_a_moved_worktree_leads_no_other_user_to_its_list(
    tmp_path, monkeypatch
):
    """To git it is that worktree. So it is here for the owner, who can open the list
    anyway, and git itself refuses it where somebody else has put it there."""
    _, linked = _with_worktree(tmp_path)
    path, way = task_store.locate(linked), (linked / ".git").read_bytes()
    linked.rename(tmp_path / "moved")
    linked.mkdir()
    (linked / ".git").write_bytes(way)
    assert path is not None and task_store.locate(linked) == path
    _of_another_owner(monkeypatch)
    assert task_store.locate(linked) is None


@pytest.mark.parametrize("why", ["its owner", "its format", "it leads nowhere"])
def test_a_repository_git_does_not_use_is_none(tmp_path, monkeypatch, why):
    """That can be so for good, in a container say. With an error there, no task could be
    tracked at all."""
    repo = _repo(tmp_path / "repo")
    if why == "its owner":
        _of_another_owner(monkeypatch)
    elif why == "its format":
        (repo / ".git/config").write_text("[core]\n\trepositoryformatversion = 99\n")
    else:
        repo = tmp_path / "worktree"
        repo.mkdir()
        (repo / ".git").write_text(f"gitdir: {tmp_path / 'gone'}\n", encoding="utf-8")
    assert task_store.locate(repo) is None


@needs_permissions
def test_where_no_list_can_be_started_there_is_no_file(tmp_path):
    """A sandbox can leave the git dir readable only. The listing then said the list was
    kept, and the first task to be stored was an error."""
    git_dir = _repo(tmp_path / "repo") / ".git"
    folder = git_dir / "nitpicker"
    git_dir.chmod(0o555)
    try:
        assert task_store.locate(git_dir.parent) is None
        git_dir.chmod(0o755)
        folder.mkdir()
        folder.chmod(0o555)
        assert task_store.locate(git_dir.parent) is None
        # One that cannot be searched may hold a list, and only an error says so.
        folder.chmod(0o400)
        assert task_store.locate(git_dir.parent) is not None
    finally:
        git_dir.chmod(0o755)
        if folder.exists():
            folder.chmod(0o755)
    assert task_store.locate(git_dir.parent) is not None


@needs_permissions
def test_a_refused_write_is_found_whatever_the_modes_say(tmp_path, monkeypatch):
    """A sandbox refuses it with modes that allow it. The list was still said to be
    kept, and no task could be stored."""
    git_dir = _repo(tmp_path / "repo") / ".git"
    monkeypatch.setattr(os, "access", lambda *_a, **_k: True)
    git_dir.chmod(0o555)
    try:
        assert task_store.locate(git_dir.parent) is None
    finally:
        git_dir.chmod(0o755)


def test_a_refused_folder_is_found_where_a_file_is_not_refused(tmp_path, monkeypatch):
    """A sandbox can allow the one and not the other. The list was said to be kept, and
    the first task to be stored was an error."""
    git_dir = _repo(tmp_path / "repo") / ".git"

    def refused(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", refused)
        assert task_store.locate(git_dir.parent) is None
    (git_dir / "nitpicker").mkdir()
    monkeypatch.setattr(os, "mkdir", refused)
    assert task_store.locate(git_dir.parent) is not None, "there is none to be made"


@pytest.mark.parametrize(
    ("call", "name"), [("mkdir", "nitpicker"), ("open", ".lock"), ("replace", "tasks.json")]
)
def test_a_name_that_is_refused_is_found_where_others_are_not(tmp_path, monkeypatch, call, name):
    """A sandbox can go by the name. What was tried had another, so the list was said to
    be kept, and the first task to be stored was an error."""
    root, real = _repo(tmp_path / "repo"), getattr(os, call)

    def by_name(*args, **kwargs):
        if Path(args[1 if call == "replace" else 0]).name == name:
            raise PermissionError(13, "Permission denied")
        return real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, call, by_name)
        assert task_store.locate(root) is None
    assert task_store.locate(root) is not None


def test_a_file_in_place_of_the_folder_holds_no_list(tmp_path):
    """A sandbox can put a device there to refuse the name. No task is hidden by a list
    in memory then, and every task to be stored was an error."""
    root = _repo(tmp_path / "repo")
    (root / ".git" / "nitpicker").write_text("", encoding="utf-8")
    assert task_store.locate(root) is None


def test_a_list_that_another_session_starts_meanwhile_is_the_list(tmp_path, monkeypatch):
    root = _repo(tmp_path / "repo")

    def held(folder, *_a, **_k):
        _write(folder / "tasks.json", [_record()])
        raise task_store.findings.FindingError("locked by another session")

    monkeypatch.setattr(task_store.findings, "store_lock", held)
    path = task_store.locate(root)
    assert path is not None
    assert [*task_store.Store(path, "s").read()["tasks"]] == ["1"]


def test_the_list_is_started_once_and_every_session_finds_that_one(tmp_path):
    """Two sessions that looked before there was a list each had a name for it, and the
    first task to be stored left one of them with the wrong one."""
    root = _repo(tmp_path / "repo")
    path = task_store.locate(root)
    assert path is not None
    first, there = task_store.Store(path, "first").read(), path.stat()
    assert first["tasks"] == {}
    assert task_store.locate(root) == path
    assert task_store.Store(path, "second").read()["list_id"] == first["list_id"]
    assert path.stat() == there, "one that is there is not written"


@needs_permissions
def test_a_link_in_place_of_the_folder_is_an_error_and_not_a_list_in_memory(tmp_path):
    """git makes none there, so someone planted it. Where it leads is not looked at."""
    folder, elsewhere = _path(tmp_path).parent, tmp_path / "elsewhere"
    _repo(tmp_path)
    elsewhere.mkdir(mode=0o555)
    folder.symlink_to(elsewhere)
    path = task_store.locate(tmp_path)
    assert path is not None
    with pytest.raises(task_store.TaskStoreError, match="symlink"):
        task_store.Store(path, "s").read()


@needs_permissions
def test_a_list_that_cannot_be_written_is_still_the_list(tmp_path):
    """Its tasks can be read. One in memory in its place would hide them."""
    repo = _repo(tmp_path / "repo")
    path = task_store.locate(repo)
    assert path is not None
    _write(path, [_record()])
    path.parent.chmod(0o555)
    try:
        assert task_store.locate(repo) == path
        store = task_store.Store(path, "s")
        assert [*store.read()["tasks"]] == ["1"]
        with pytest.raises((OSError, task_store.findings.FindingError)), store.transaction():
            pass
    finally:
        path.parent.chmod(0o755)


def test_without_a_file_lock_there_is_no_file(tmp_path, monkeypatch):
    """Windows has no `fcntl`: `store_lock` locks nothing there, so two servers
    sharing one file would lose each other's tasks."""
    repo = _repo(tmp_path / "repo")
    monkeypatch.setattr(task_store.findings, "fcntl", None)
    assert task_store.locate(repo) is None


def test_an_inherited_git_dir_does_not_redirect_the_list(tmp_path, monkeypatch):
    """A server started from a git hook inherits GIT_DIR, which names the hook's
    repository, not the project's."""
    project, other = _repo(tmp_path / "project"), _repo(tmp_path / "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    path = task_store.locate(project)
    assert path is not None
    assert path.resolve().is_relative_to((project / ".git").resolve())


# ── persistence ───────────────────────────────────────────────────────────────


def test_a_restart_returns_every_task_and_continues_the_ids(tmp_path):
    path = _path(tmp_path)
    first = task_store.Store(path, "s")
    with first.transaction() as state:
        kept = task_store.add(state, "s1", "one")
        dropped = task_store.add(state, "s1", "two")
    with first.transaction() as state:
        task_store.delete(state, task_store.find(state, dropped["id"]))

    restarted = task_store.Store(path, "s")
    assert restarted.persistent is True
    assert [*restarted.read()["tasks"]] == [kept["id"]]
    with restarted.transaction() as state:
        # Past the deleted id, not back to it: a stale reference must not
        # resolve to a different task after a restart either.
        assert task_store.add(state, "s2", "three")["id"] == "3"
    assert json.loads(path.read_text(encoding="utf-8"))["schema"] == 1


@pytest.mark.parametrize("change", ["gone", "older"])
def test_a_list_that_has_lost_tasks_is_an_error_until_a_restart(tmp_path, change):
    """A server went on with what was left. Tasks it had made were not on the list, and
    the next change was stored with no word of it."""
    path = _path(tmp_path)
    writer = task_store.Store(path, "s")
    with writer.transaction() as state:
        task_store.add(state, "s", "one")
    older = path.read_bytes()
    with writer.transaction() as state:
        task_store.add(state, "s", "two")
    reader = task_store.Store(path, "s")
    reader.read()
    if change == "gone":
        path.unlink()
    else:
        path.write_bytes(older)
    # A server started on the older copy issues the ids after it again, for other tasks.
    for store in (writer, reader):
        with pytest.raises(task_store.TaskStoreError, match=r"Restart the .* no id from before"):
            store.read()
        with pytest.raises(task_store.TaskStoreError, match=r"Restart the .* no id from before"):
            _add_then_fail(store)
    assert path.exists() is (change == "older")
    restarted = task_store.Store(path, "s")
    assert len(restarted.read()["tasks"]) == (change == "older")
    with restarted.transaction() as state:
        task_store.add(state, "s", "next")


def test_a_server_that_found_no_list_goes_on_with_the_one_another_starts(tmp_path):
    """Both registered servers list the tasks before either has made one."""
    path = _path(tmp_path)
    first, second = task_store.Store(path, "s"), task_store.Store(path, "s")
    for store in (first, second):
        assert store.read()["tasks"] == {}
    with first.transaction() as state:
        task_store.add(state, "s", "one")
    with second.transaction() as state:
        assert task_store.add(state, "s", "two")["id"] == "2"
    assert [*first.read()["tasks"]] == ["1", "2"]


def test_two_stores_writing_in_turn_keep_both_writes(tmp_path):
    path = _path(tmp_path)
    project, plugin = task_store.Store(path, "s"), task_store.Store(path, "s")
    with project.transaction() as state:
        task_store.add(state, "project", "from the project server")
    with plugin.transaction() as state:
        task_store.add(state, "plugin", "from the plugin server")
    for store in (project, plugin):
        subjects = [t["subject"] for t in store.read()["tasks"].values()]
        assert subjects == ["from the project server", "from the plugin server"]


def _add_then_fail(store) -> None:
    """Raise inside a transaction that has already added a task.

    A function of its own so the `raise` ends this body, not the test's: CodeQL
    does not model `pytest.raises` swallowing it, and reported the assertion
    after the block as unreachable.
    """
    with store.transaction() as state:
        task_store.add(state, "s", "half-done")
        raise ValueError("refused")


@pytest.mark.parametrize("persistent", [True, False])
def test_a_failed_transaction_writes_nothing(tmp_path, persistent):
    store = task_store.Store(_path(tmp_path) if persistent else None, "s")
    with store.transaction() as state:
        task_store.add(state, "s", "kept")
    before = store.read()
    with pytest.raises(ValueError, match="refused"):
        _add_then_fail(store)
    assert store.read() == before


def test_a_memory_read_is_a_copy():
    store = task_store.Store(None, "s")
    assert store.persistent is False
    store.read()["tasks"]["1"] = _record()
    assert store.read()["tasks"] == {}


def test_an_unknown_id_names_itself():
    with pytest.raises(ValueError, match="no task with id '7'"):
        task_store.find({"next_id": 1, "tasks": {}}, "7")


# ── a file this module did not write ──────────────────────────────────────────


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b"\xff\xfe\x00",
        b"[]",
        json.dumps({"schema": 2, "list_id": "0a1b2c3d", "next_id": 1, "tasks": []}).encode(),
        json.dumps({"schema": 1, "next_id": 1, "tasks": []}).encode(),
        json.dumps({"schema": 1, "list_id": "do this", "next_id": 1, "tasks": []}).encode(),
        json.dumps({"schema": 1, "list_id": "0a1b2c3d", "next_id": 0, "tasks": []}).encode(),
        json.dumps({"schema": 1, "list_id": "0a1b2c3d", "next_id": True, "tasks": []}).encode(),
        json.dumps({"schema": 1, "list_id": "0a1b2c3d", "next_id": 2, "tasks": {}}).encode(),
        json.dumps({"schema": 1, "list_id": "0a1b2c3d", "next_id": 2, "tasks": ["1"]}).encode(),
        json.dumps(
            {
                "schema": 1,
                "list_id": "0a1b2c3d",
                "next_id": 2,
                "tasks": [_record() | {"owner": None}],
            }
        ).encode(),
        json.dumps(
            {"schema": 1, "list_id": "0a1b2c3d", "next_id": 2, "tasks": [_record(status="done")]}
        ).encode(),
        json.dumps(
            {"schema": 1, "list_id": "0a1b2c3d", "next_id": 9, "tasks": [_record("01")]}
        ).encode(),
        json.dumps(
            {"schema": 1, "list_id": "0a1b2c3d", "next_id": 2, "tasks": [_record("2")]}
        ).encode(),
        json.dumps(
            {"schema": 1, "list_id": "0a1b2c3d", "next_id": 3, "tasks": [_record(), _record()]}
        ).encode(),
        json.dumps(
            {
                "schema": 1,
                "list_id": "0a1b2c3d",
                "next_id": 2,
                "tasks": [_record(updated="yesterday")],
            }
        ).encode(),
        json.dumps(
            {
                "schema": 1,
                "list_id": "0a1b2c3d",
                "next_id": 2,
                "tasks": [_record(updated="2026-01-01T00:00:00")],
            }
        ).encode(),
        json.dumps(
            {"schema": 1, "list_id": "0a1b2c3d", "next_id": 2, "tasks": [_record(created="today")]}
        ).encode(),
        json.dumps(
            {"schema": 1, "list_id": "0a1b2c3d", "next_id": 2, "tasks": [_record(blocks=[None])]}
        ).encode(),
        json.dumps(
            {
                "schema": 1,
                "list_id": "0a1b2c3d",
                "next_id": 2,
                "tasks": [_record(blocked_by=["01"])],
            }
        ).encode(),
        json.dumps(
            {"schema": 1, "list_id": "0a1b2c3d", "next_id": 2, "tasks": [_record(origin="import")]}
        ).encode(),
        json.dumps(
            {"schema": 1, "list_id": "0a1b2c3d", "next_id": 2, "tasks": [_record(anchors=["a.py"])]}
        ).encode(),
        json.dumps(
            {
                "schema": 1,
                "list_id": "0a1b2c3d",
                "next_id": 2,
                "tasks": [_record(anchors=[{"anchor": "a.py"}])],
            }
        ).encode(),
        json.dumps(
            {"schema": 1, "list_id": "0a1b2c3d", "next_id": 2, "tasks": [_record(authors={})]}
        ).encode(),
        json.dumps(
            {
                "schema": 1,
                "list_id": "0a1b2c3d",
                "next_id": 2,
                "tasks": [_record(authors=dict.fromkeys(task_store.AUTHORED, 1))],
            }
        ).encode(),
        json.dumps(
            {"schema": 1, "list_id": "0a1b2c3d", "next_id": 2, "tasks": [_record(revision=True)]}
        ).encode(),
    ],
    ids=[
        "not-json",
        "not-utf8",
        "not-an-object",
        "other-schema",
        "no-list-id",
        "list-id-that-is-text",
        "zero-next-id",
        "bool-next-id",
        "tasks-not-a-list",
        "task-not-an-object",
        "field-of-the-wrong-type",
        "unknown-status",
        "non-canonical-id",
        "id-next-id-would-reuse",
        "repeated-id",
        "unparseable-timestamp",
        "naive-timestamp",
        "unparseable-created",
        "link-not-an-id",
        "link-not-canonical",
        "unknown-origin",
        "anchor-not-an-object",
        "anchor-without-fingerprint",
        "field-without-an-author",
        "author-not-a-string",
        "bool-revision",
    ],
)
def test_a_malformed_file_is_an_error_and_is_never_overwritten(tmp_path, content):
    path = _path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    store = task_store.Store(path, "s")
    with pytest.raises(task_store.TaskStoreError, match="left as it is") as read:
        store.read()
    assert str(path) in str(read.value)
    with pytest.raises(task_store.TaskStoreError), store.transaction() as state:
        task_store.add(state, "s", "would have replaced the file")
    assert path.read_bytes() == content


@pytest.mark.parametrize("field", sorted(_record()))
def test_a_task_that_lacks_a_field_was_not_written_here(tmp_path, field):
    """Read as if it were, its first use would be a KeyError."""
    path = _path(tmp_path)
    _write(path, [_record()])
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["tasks"][0][field]
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(task_store.TaskStoreError, match="not a task this store wrote"):
        task_store.Store(path, "s").read()


def test_an_unreadable_file_is_an_error(tmp_path):
    path = _path(tmp_path)
    path.mkdir(parents=True)  # a directory where the file should be
    with pytest.raises(task_store.TaskStoreError, match="cannot read the task list"):
        task_store.Store(path, "s").read()


@pytest.mark.parametrize("linked", ["file", "directory"])
def test_a_symlinked_list_is_refused(tmp_path, linked):
    path = _path(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write(elsewhere / "tasks.json", [_record()])
    original = (elsewhere / "tasks.json").read_bytes()
    if linked == "file":
        path.parent.mkdir(parents=True)
        path.symlink_to(elsewhere / "tasks.json")
    else:
        path.parent.symlink_to(elsewhere, target_is_directory=True)
    store = task_store.Store(path, "s")
    with pytest.raises(task_store.TaskStoreError, match="is a symlink"):
        store.read()
    with pytest.raises(task_store.TaskStoreError, match="symlink"), store.transaction() as state:
        task_store.add(state, "s", "written through the link")
    assert (elsewhere / "tasks.json").read_bytes() == original


@pytest.mark.parametrize("replaced", ["repo", "repo/.git"])
def test_a_list_that_a_link_put_in_later_leads_from_is_refused(tmp_path, replaced):
    """The server keeps the path it found. Once a link stood in for the project or its git
    dir, a listing gave the tasks of the project it led to."""
    mine, other = (
        task_store.Store(task_store.locate(_repo(tmp_path / name)), "s")
        for name in ("repo", "other")
    )
    with other.transaction() as state:
        task_store.add(state, "s", "theirs")
    (tmp_path / replaced).rename(tmp_path / "gone")
    (tmp_path / replaced).symlink_to(tmp_path / replaced.replace("repo", "other"))
    held = {path: path.stat().st_mtime_ns for path in other.path.parent.iterdir()}
    with pytest.raises(task_store.TaskStoreError, match="is a symlink"):
        mine.read()
    with pytest.raises(task_store.TaskStoreError, match="is a symlink"), mine.transaction():
        pass
    assert {path: path.stat().st_mtime_ns for path in other.path.parent.iterdir()} == held


@pytest.mark.parametrize("replaced", ["repo", "repo/.git", "repo/.git/nitpicker"])
def test_a_link_put_in_after_the_look_for_one_is_not_followed(tmp_path, monkeypatch, replaced):
    """The path was gone through again to open the file, and by then it can lead elsewhere."""
    mine, other = (
        task_store.Store(task_store.locate(_repo(tmp_path / name)), "s")
        for name in ("repo", "other")
    )
    with other.transaction() as state:
        task_store.add(state, "s", "theirs")
    look = task_store._direct

    def then_swapped(path):
        look(path)
        (tmp_path / replaced).rename(tmp_path / "gone")
        (tmp_path / replaced).symlink_to(tmp_path / replaced.replace("repo", "other"))

    monkeypatch.setattr(task_store, "_direct", then_swapped)
    with pytest.raises(task_store.TaskStoreError, match="cannot read the task list"):
        mine.read()


@pytest.mark.parametrize("by", ["link", "folder"])
@pytest.mark.parametrize("replaced", ["repo", "repo/.git", "repo/.git/nitpicker"])
def test_a_change_is_stored_in_the_folder_it_was_read_in(tmp_path, replaced, by):
    """The path was gone through once more for the write. Where it led to another project by
    then, that one's list was replaced by this one's, and not under its lock."""
    mine, other = (
        task_store.Store(task_store.locate(_repo(tmp_path / name)), "s")
        for name in ("repo", "other")
    )
    with other.transaction() as state:
        task_store.add(state, "s", "theirs")
    here, there = tmp_path / replaced, tmp_path / replaced.replace("repo", "other")
    with mine.transaction() as state:
        task_store.add(state, "s", "mine")
        here.rename(tmp_path / "gone")
        if by == "link":
            here.symlink_to(there)
        else:
            there.rename(here)
    kept = tmp_path / "gone" / mine.path.relative_to(here)
    for path, subject in ((mine.path, "theirs"), (kept, "mine")):
        assert _subjects(path) == [subject]
        assert sorted(p.name for p in path.parent.iterdir()) == [".lock", "tasks.json"]


@pytest.mark.parametrize("by", ["another", "nothing"])
@pytest.mark.parametrize("after", ["_beneath", "_folder"])
def test_the_list_is_locked_and_read_in_the_folder_that_was_opened(
    tmp_path, monkeypatch, after, by
):
    """The folder is made there too. Two sessions that each lock another one do not wait for
    each other, and a list read elsewhere would be stored here."""
    mine, other = (
        task_store.Store(task_store.locate(_repo(tmp_path / name)), "s")
        for name in ("repo", "other")
    )
    with other.transaction() as state:
        task_store.add(state, "s", "theirs")
    other.path.with_name(".lock").unlink()
    mine.path.parent.rename(tmp_path / "unused")
    opened = getattr(task_store, after)

    def then_swapped(*args):
        folder = opened(*args)
        (tmp_path / "repo").rename(tmp_path / "gone")
        if by == "another":
            (tmp_path / "other").rename(tmp_path / "repo")
        return folder

    monkeypatch.setattr(task_store, after, then_swapped)
    with mine.transaction() as state:
        assert state["tasks"] == {}
        task_store.add(state, "s", "mine")
    kept = tmp_path / "gone" / ".git/nitpicker"
    assert sorted(p.name for p in kept.iterdir()) == [".lock", "tasks.json"]
    assert _subjects(kept / "tasks.json") == ["mine"]
    if by == "another":
        assert [p.name for p in mine.path.parent.iterdir()] == ["tasks.json"]
        assert _subjects(mine.path) == ["theirs"]
    else:
        assert not (tmp_path / "repo").exists()


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("replaced", ["repo", "repo/.git", "repo/.git/nitpicker"])
def test_a_server_does_not_go_over_to_what_is_put_in_place_of_its_list(tmp_path, replaced, listed):
    """It listed the other project's tasks as this one's, and added its own to them. Where
    that one had no list, it started one there."""
    mine, other = (
        task_store.Store(task_store.locate(_repo(tmp_path / name)), "s")
        for name in ("repo", "other")
    )
    for store, subject in ((mine, "mine"), (other, "theirs")):
        with store.transaction() as state:
            task_store.add(state, "s", subject)
    if not listed:
        other.path.unlink()
    reader = task_store.Store(mine.path, "s")
    reader.read()
    (tmp_path / replaced).rename(tmp_path / "gone")
    (tmp_path / replaced.replace("repo", "other")).rename(tmp_path / replaced)
    for store in (mine, reader):
        with pytest.raises(task_store.TaskStoreError, match="Restart the server"):
            store.read()
        with pytest.raises(task_store.TaskStoreError, match="Restart the server"):
            _add_then_fail(store)
    assert mine.path.exists() is listed
    restarted = task_store.Store(mine.path, "s").read()
    assert [task["subject"] for task in restarted["tasks"].values()] == ["theirs"] * listed


def test_a_project_that_is_gone_is_not_made_again(tmp_path):
    """A change made each folder on the path anew, and in them a list no session would find."""
    repo = _repo(tmp_path / "repo")
    store = task_store.Store(task_store.locate(repo), "s")
    repo.rename(tmp_path / "moved")
    with pytest.raises(task_store.TaskStoreError, match="cannot read the task list"):
        _add_then_fail(store)
    assert not repo.exists()


@pytest.mark.parametrize("piped", ["tasks.json", ".lock"])
def test_a_pipe_in_place_of_the_list_or_its_lock_is_refused(tmp_path, piped):
    """Opening one waits for its other end, and the list is read under the lock: one
    pipe stopped every session on the project, with no error to say why."""
    path = _path(tmp_path)
    path.parent.mkdir()
    os.mkfifo(path.parent / piped)
    raised: list[str] = []

    def write() -> None:
        try:
            _add_then_fail(task_store.Store(path, "s"))
        except Exception as exc:
            raised.append(str(exc))

    # In a thread, so that one that does wait fails here and does not hang the suite.
    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    writer.join(timeout=10)
    assert raised, "it waited for the pipe"
    assert str(path.parent / piped) in raised[0]


def test_a_pipe_that_something_reads_is_no_lock_either(tmp_path):
    """With no reader the open fails. With one it succeeded, `flock` took the pipe, and
    the list was written under a lock that is no file."""
    path = _path(tmp_path)
    path.parent.mkdir()
    lock = path.parent / ".lock"
    os.mkfifo(lock)
    reader = os.open(lock, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(task_store.findings.FindingError, match="not a regular file"):
            _add_then_fail(task_store.Store(path, "s"))
    finally:
        os.close(reader)


def test_only_sessions_on_the_same_list_wait_for_each_other(tmp_path, monkeypatch):
    """A nested project has a list of its own, and waited for the wider project's."""
    monkeypatch.setattr(task_store.findings, "_LOCK_TIMEOUT", 0.1)
    nested = _repo(tmp_path) / "sub"
    nested.mkdir()
    wide, below = (task_store.Store(task_store.locate(root), "s") for root in (tmp_path, nested))
    with wide.transaction() as state, below.transaction() as other:
        task_store.add(state, "s", "wide")
        task_store.add(other, "s", "nested")
    for store, subject in ((wide, "wide"), (below, "nested")):
        assert [t["subject"] for t in store.read()["tasks"].values()] == [subject]
        with (
            store.transaction(),
            pytest.raises(task_store.findings.FindingError, match="locked by another"),
        ):
            _add_then_fail(task_store.Store(store.path, "t"))


# ── retention and redaction ───────────────────────────────────────────────────


def test_retention_drops_an_old_completed_task_and_keeps_an_old_open_one(tmp_path):
    path = _path(tmp_path)
    old = (datetime.now(UTC) - timedelta(days=8)).isoformat(timespec="seconds")
    recent = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="seconds")
    _write(
        path,
        [
            _record("1", status="completed", updated=old),
            _record("2", status="pending", updated=old),
            _record("3", status="completed", updated=recent),
        ],
    )
    store = task_store.Store(path, "s")
    assert [*store.read()["tasks"]] == ["2", "3"]
    with store.transaction():
        pass
    stored = json.loads(path.read_text(encoding="utf-8"))["tasks"]
    assert [task["id"] for task in stored] == ["2", "3"]


def test_an_expired_task_is_gone_before_a_change_to_it(tmp_path):
    """It went after the change and with the same write. So the call was answered with the
    task as changed, and the next one said that there is none."""
    path = _path(tmp_path)
    old = (datetime.now(UTC) - task_store.RETENTION - timedelta(hours=1)).isoformat()
    _write(path, [_record("1", status="completed", updated=old)])
    store = task_store.Store(path, "s")
    with pytest.raises(ValueError, match="no task with id '1'"), store.transaction() as state:
        task_store.edit(task_store.find(state, "1"), "s", {"owner": "me"})


_FULL = "the task list is full"


def _full_list(tmp_path, monkeypatch, size: int, **over) -> Path:
    """A list an earlier session left, of `size` tasks and over the limit."""
    path = _path(tmp_path)
    _write(path, [_record(str(i), **over) for i in range(1, size + 1)])
    monkeypatch.setattr(task_store, "_LIST_BYTES", 1)
    return path


@pytest.mark.parametrize("persistent", [True, False])
def test_no_change_takes_a_list_past_its_size(tmp_path, persistent):
    """A full list took every update, however long, so it had an end in tasks and none in
    bytes. Every session reads all of it, and writes it back at each change."""
    store = task_store.Store(_path(tmp_path) if persistent else None, "s")
    with store.transaction() as state:
        for _ in range(8):
            task_store.add(state, "s", "step")
    refused = 0
    for size in (task_store._LIST_BYTES // 6, task_store._LIST_BYTES // 2):
        for tid in range(1, 9):
            try:
                with store.transaction() as state:
                    task = task_store.find(state, str(tid))
                    task_store.edit(task, "s", {"description": "x" * size})
            except task_store.TaskStoreError as exc:
                assert _FULL in str(exc)
                refused += 1
    assert refused
    assert len(task_store._dump(store.read())) < task_store._LIST_BYTES + 8 * 1_000


def test_a_long_task_of_a_full_list_takes_a_note_once_it_is_shorter(tmp_path, monkeypatch):
    """It has used up the room kept for it, and the error gave only that size, which it had
    passed long before."""
    long = "x" * (3 * task_store._TASK_BYTES)
    store = task_store.Store(_full_list(tmp_path, monkeypatch, 1, description=long), "s")
    note = {"closed": "y" * 300}
    with pytest.raises(task_store.TaskStoreError) as refused, store.transaction() as state:
        task_store.edit(task_store.find(state, "1"), "s", {"metadata": note})
    assert _FULL in str(refused.value)
    assert "or than it has already" in str(refused.value)
    for changes in ({"status": "completed"}, {"description": long[:-400], "metadata": note}):
        with store.transaction() as state:
            task_store.edit(task_store.find(state, "1"), "s", changes)
    task = store.read()["tasks"]["1"]
    assert (task["status"], task["metadata"]) == ("completed", note)


def test_each_short_task_of_a_full_list_has_room_for_how_it_ended(tmp_path, monkeypatch):
    """It is counted when the task is made, so no other task can have used it up."""
    monkeypatch.setattr(task_store, "_LIST_BYTES", 20 * task_store._TASK_BYTES)
    store = task_store.Store(_path(tmp_path), "s")
    with store.transaction() as state:
        for _ in range(20):
            task_store.add(state, "s", "step")
    with pytest.raises(task_store.TaskStoreError, match=_FULL), store.transaction() as state:
        task_store.add(state, "s", "step")
    note = {"run": "audit", "closed": "y" * (task_store._TASK_BYTES - 200)}
    for tid in [*store.read()["tasks"]]:
        with store.transaction() as state:
            changes = {"status": "completed", "metadata": note}
            task_store.edit(task_store.find(state, tid), "s", changes)
    assert [t["metadata"] for t in store.read()["tasks"].values()] == [note] * 20


def test_a_full_list_takes_the_same_anchors_again_and_no_more(tmp_path, monkeypatch):
    names = [f"src/{i}.py" for i in range(50)]
    store = task_store.Store(_path(tmp_path), "s")
    with store.transaction() as state:
        task_store.add(state, "s", "step", anchors=task_store.anchors(tmp_path, names))
        task_store.add(state, "s", "bare")
    monkeypatch.setattr(task_store, "_LIST_BYTES", 1)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/0.py").write_text("made since\n", encoding="utf-8")
    renewed = task_store.anchors(tmp_path, names)
    with store.transaction() as state:
        task_store.edit(task_store.find(state, "1"), "s", {"status": "completed"}, renewed)
    with pytest.raises(task_store.TaskStoreError, match=_FULL), store.transaction() as state:
        task_store.edit(task_store.find(state, "2"), "s", {}, renewed)


def test_an_entry_a_full_list_refused_an_anchor_for_can_do_without(tmp_path, monkeypatch):
    """Sent without the new one, it kept those it had, and read `current` to the next run
    when the file it could not name had changed."""
    held, more = (task_store.anchors(tmp_path, names) for names in (["a.py"], ["a.py", "b.py"]))
    path = _full_list(tmp_path, monkeypatch, 1, anchors=held)
    store = task_store.Store(path, "s")
    with pytest.raises(task_store.TaskStoreError) as refused, store.transaction() as state:
        task_store.edit(task_store.find(state, "1"), "s", {}, more)
    assert "`anchors: []`" in str(refused.value)
    with store.transaction() as state:
        task_store.edit(task_store.find(state, "1"), "s", {}, [])
    task = store.read()["tasks"]["1"]
    assert task_store.validation(task, tmp_path, "next") == "unverified"


def test_the_links_of_a_task_count_too(tmp_path, monkeypatch):
    path = _full_list(tmp_path, monkeypatch, 2)
    monkeypatch.setattr(task_store, "_TASK_BYTES", 1)
    store = task_store.Store(path, "s")
    with pytest.raises(task_store.TaskStoreError, match=_FULL), store.transaction() as state:
        task_store.link(task_store.find(state, "1"), task_store.find(state, "2"))


def test_a_nested_value_takes_no_more_of_the_file_than_it_is_long(tmp_path):
    """Indented, each level of it added its own depth to every line: 100 levels were
    counted as 700 bytes and took 22,000."""
    nested: dict = {}
    for _ in range(100):
        nested = {"a": nested}
    path = _path(tmp_path)
    with task_store.Store(path, "s").transaction() as state:
        task_store.add(state, "s", "step", metadata=nested)
    assert path.stat().st_size < len(json.dumps(nested)) + 1_000


@pytest.mark.parametrize("sessions", [1, 1000], ids=["one session", "a new one each time"])
def test_what_is_left_open_does_not_grow_without_end(tmp_path, monkeypatch, sessions):
    """An open task is kept however old it is, and every session reads, lists and writes
    all of them. A restart did not clear what a loop had left. A session with an open task
    there had room of its own, and kept that on another list with a task of the same id.
    """
    monkeypatch.setattr(task_store, "_LIST_BYTES", 10 * task_store._TASK_BYTES)
    path, made = _path(tmp_path), 0
    stores = [task_store.Store(path, f"session {i}") for i in range(sessions)]
    with pytest.raises(task_store.TaskStoreError, match=_FULL):
        for made in range(1000):
            with stores[made % sessions].transaction() as state:
                task_store.add(state, "s", "step")
    assert made == 10
    assert len(stores[0].read()["tasks"]) == made, "the refused one is not in"
    assert path.stat().st_size <= task_store._LIST_BYTES


@pytest.mark.parametrize("persistent", [True, False])
def test_a_change_is_refused_whole_where_it_adds_too_much(tmp_path, monkeypatch, persistent):
    store = task_store.Store(_path(tmp_path) if persistent else None, "s")
    with store.transaction() as state:
        task_store.add(state, "s", "kept")
    before = store.read()
    monkeypatch.setattr(task_store, "_LIST_BYTES", 5_000)
    with pytest.raises(task_store.TaskStoreError, match=_FULL), store.transaction() as state:
        task_store.edit(task_store.find(state, "1"), "s", {"status": "completed"})
        task_store.add(state, "s", "x" * 10_000)
    assert store.read() == before


@pytest.mark.parametrize(
    ("change", "made"),
    [
        (
            lambda state, task: task_store.edit(task, "another", {"status": "completed"}),
            {"1": {"status": "completed"}},
        ),
        (
            lambda state, task: task_store.edit(task, "another", {"status": "in_progress"}),
            {"1": {"status": "in_progress"}},
        ),
        (
            lambda state, task: task_store.edit(task, "another", {"subject": "short"}),
            {"1": {"subject": "short"}},
        ),
        (
            lambda state, task: task_store.edit(
                task, "another", {"status": "completed", "metadata": {"closed": "y" * 1_500}}
            ),
            {"1": {"status": "completed", "metadata": {"closed": "y" * 1_500}}},
        ),
        (
            lambda state, task: task_store.link(task, task_store.find(state, "2")),
            {"1": {"blocks": ["2"]}, "2": {"blocked_by": ["1"]}},
        ),
        (lambda state, task: task_store.delete(state, task), {}),
        (
            lambda state, task: (
                task_store.delete(state, task),
                task_store.add(state, "another", "task 1"),
            ),
            {"10": {"subject": "task 1", "status": "pending"}},
        ),
    ],
    ids=[
        "closed",
        "taken over",
        "shortened",
        "closed with a note",
        "linked",
        "deleted",
        "replaced",
    ],
)
def test_a_full_list_takes_what_is_within_the_room_of_a_task(tmp_path, monkeypatch, change, made):
    """The work in it can be finished and how it ended be said, whoever began it. Nothing
    unfinished has to go for that."""
    path = _full_list(tmp_path, monkeypatch, 9, revision=9)
    others = task_store.Store(path, "another").read()["tasks"]
    for tid in {"1", *made} & {*others}:
        del others[tid]
    with task_store.Store(path, "another").transaction() as state:
        change(state, task_store.find(state, "1"))
    left = task_store.Store(path, "another").read()["tasks"]
    changed = {tid: left.pop(tid) for tid in made}
    assert changed == {tid: changed[tid] | row for tid, row in made.items()}
    assert left == others


@pytest.mark.parametrize(
    "change",
    [
        lambda state, task: task_store.add(state, "another", "x"),
        lambda state, task: (
            task_store.edit(task, "another", {"status": "completed"}),
            task_store.add(state, "another", "task 1"),
        ),
        lambda state, task: task_store.edit(task, "another", {"description": "y" * 9_000}),
    ],
    ids=["a task", "a task for a closed one", "a long text"],
)
def test_a_full_list_takes_nothing_past_that_room(tmp_path, monkeypatch, change):
    path = _full_list(tmp_path, monkeypatch, 2)
    held = path.read_bytes()
    with (
        pytest.raises(task_store.TaskStoreError, match="ask the user which tasks can be deleted"),
        task_store.Store(path, "another").transaction() as state,
    ):
        change(state, task_store.find(state, "1"))
    assert path.read_bytes() == held


@pytest.mark.parametrize("status", ["completed", "pending"])
def test_updated_says_when_a_task_was_last_updated(status):
    """Whatever the update was. Which tree a result is for, `metadata.tree` says."""
    old = "2026-01-01T00:00:00+00:00"
    task = _record(status=status, updated=old)
    task_store.edit(task, "s", {"owner": "me"})
    assert task["revision"] == 1
    assert task["updated"] > old


def test_what_has_expired_makes_room_first(tmp_path, monkeypatch):
    old = (datetime.now(UTC) - timedelta(days=8)).isoformat(timespec="seconds")
    path = _full_list(tmp_path, monkeypatch, 20, status="completed", updated=old)
    monkeypatch.setattr(task_store, "_LIST_BYTES", 10 * task_store._TASK_BYTES)
    with task_store.Store(path, "s").transaction() as state:
        task_store.add(state, "s", "step")
    assert [*task_store.Store(path, "s").read()["tasks"]] == ["21"]


def test_an_update_that_repeats_what_is_there_is_an_update(tmp_path, monkeypatch):
    """In the second of the last write it leaves the row as it was. The task still read
    `current` to its maker, which says that no other session has updated it."""
    stamp = task_store.now()
    monkeypatch.setattr(task_store, "now", lambda: stamp)
    mine, other = (task_store.Store(_path(tmp_path), session) for session in ("mine", "other"))
    with mine.transaction() as state:
        tid = task_store.add(state, "mine", "step")["id"]
    with other.transaction() as state:
        task_store.edit(task_store.find(state, tid), "other", {"status": "pending"})
    task = mine.read()["tasks"][tid]
    assert task_store.validation(task, tmp_path, "mine") == "unverified"
    assert not mine.seen(task)


def test_of_two_sessions_that_read_a_task_only_one_takes_it_over(tmp_path, monkeypatch):
    """A second session had updated it already, so the takeover left the row as it was
    when it came in the same second. The other session's was then let through as well."""
    stamp = task_store.now()
    monkeypatch.setattr(task_store, "now", lambda: stamp)
    path = _path(tmp_path)
    _write(path, [_record(status="in_progress", session="", updated=stamp)])
    one, two = (task_store.Store(path, session) for session in ("one", "two"))
    for store in (one, two):
        store.saw(store.read()["tasks"]["1"])
    with one.transaction() as state:
        task_store.edit(state["tasks"]["1"], "one", {"status": "in_progress"})
    task = two.read()["tasks"]["1"]
    assert (one.seen(task), two.seen(task)) == (True, False)


def test_retention_changes_no_task_it_keeps(tmp_path):
    """Dropping a task takes its links out of the other's row. Any write did that to
    another session's open task, which that session could then not update."""
    path = _path(tmp_path)
    old = (datetime.now(UTC) - task_store.RETENTION - timedelta(hours=1)).isoformat()
    done = {"status": "completed", "updated": old}
    _write(
        path,
        [
            # 1 and 2 are held by 3, which is open, and 7 by 6. 4 and 5 have only each other.
            _record("1", **done, blocks=["2"]),
            _record("2", **done, blocked_by=["1"], blocks=["3"]),
            _record("3", blocked_by=["2"]),
            _record("4", **done, blocks=["5"]),
            _record("5", **done, blocked_by=["4"]),
            _record("6", blocks=["7"]),
            _record("7", **done, blocked_by=["6"]),
        ],
    )
    mine, other = task_store.Store(path, "s"), task_store.Store(path, "s")
    before = {task["id"]: task for task in json.loads(path.read_text(encoding="utf-8"))["tasks"]}
    mine.saw(before["3"])
    with other.transaction():
        pass
    after = mine.read()["tasks"]
    assert after == {tid: before[tid] for tid in ("1", "2", "3", "6", "7")}
    assert mine.seen(after["3"])


def test_an_open_todo_entry_leaves_the_list_too(tmp_path):
    """A client that only sends its whole todo list never closes what an earlier session
    of its left. Each restart added a list of them, until no session could add a task."""
    path = _path(tmp_path)
    old = (datetime.now(UTC) - task_store.RETENTION - timedelta(hours=1)).isoformat()
    _write(
        path,
        [
            _record("1", origin="todo", updated=old),
            _record("2", origin="todo", updated=old, status="in_progress"),
            _record("3", origin="todo", created=old),
            _record("4", updated=old),
            _record("5", origin="todo", updated=old, blocks=["6"]),
            _record("6", updated=old, blocked_by=["5"]),
        ],
    )
    assert [*task_store.Store(path, "s").read()["tasks"]] == ["3", "4", "5", "6"]


def test_a_sessions_own_open_todo_entry_stays_on_its_list(tmp_path):
    """The session is still there, and after a week without an update its unfinished entry
    was gone from the list it reads. Ceiling: another session cannot tell that it is there,
    and its next write takes the entry out."""
    path = _path(tmp_path)
    old = (datetime.now(UTC) - task_store.RETENTION - timedelta(hours=1)).isoformat()
    _write(
        path,
        [
            _record("1", origin="todo", updated=old, session="mine"),
            _record("2", origin="todo", updated=old, session="mine", status="completed"),
            _record("3", origin="todo", updated=old, session="other"),
        ],
    )
    mine, later = (task_store.Store(path, session) for session in ("mine", "later"))
    for _ in range(2):
        assert [*mine.read()["tasks"]] == ["1"]
        with mine.transaction():
            pass
    assert [*later.read()["tasks"]] == []
    with later.transaction():
        pass
    assert [*mine.read()["tasks"]] == []


def test_retention_goes_through_the_links_once(tmp_path):
    """Each change runs it with the list locked. A chain of old tasks that an open one
    holds was gone through once for every pair of them, at every change."""
    reads = []

    class Links(list):
        def __iter__(self):
            reads.append(self)
            return super().__iter__()

        def __contains__(self, item):
            reads.append(self)
            return super().__contains__(item)

    old = (datetime.now(UTC) - task_store.RETENTION - timedelta(hours=1)).isoformat()
    count = 40
    tasks = {}
    for n in range(1, count + 1):
        links = {
            "blocks": Links([str(n + 1)] if n < count else []),
            "blocked_by": Links([str(n - 1)] if n > 1 else []),
        }
        done = {"status": "completed", "updated": old} if n < count else {}
        tasks[str(n)] = _record(str(n), **links, **done)
    state = {"list_id": "0a1b2c3d", "next_id": count + 1, "tasks": tasks}
    task_store._prune(state, "s")
    assert len(state["tasks"]) == count
    assert len(reads) <= 2 * count


def test_text_is_redacted_before_it_is_stored(tmp_path):
    token = "gh" + "p_" + "A" * 36
    path = _path(tmp_path)
    store = task_store.Store(path, "s")
    with store.transaction() as state:
        task = task_store.add(
            state,
            "s1",
            f"rotate {token}",
            description=f"found {token}",
            metadata={"closed": f"leaked {token}", token: [{"n": 3, token: token}]},
        )
        task_store.edit(task, "s2", {"owner": f"by {token}", "status": "in_progress"})
    stored = path.read_text(encoding="utf-8")
    assert token not in stored
    task = store.read()["tasks"][task["id"]]
    closed, (nested,) = task["metadata"].values()
    assert closed.startswith("leaked ") and nested["n"] == 3
    # Two sessions have updated it, so it is no longer one session's alone.
    assert (task["status"], task["session"]) == ("in_progress", "")


# ── anchors ───────────────────────────────────────────────────────────────────


def test_a_file_swapped_for_a_link_out_of_the_project_reads_as_changed(tmp_path):
    """The link is never followed: what it points at is not the project's file."""
    root, outside = tmp_path / "root", tmp_path / "outside.py"
    root.mkdir()
    (root / "app.py").write_text("x\n", encoding="utf-8")
    outside.write_text("x\n", encoding="utf-8")
    (stored,) = task_store.anchors(root, ["app.py"])
    name, before = stored["anchor"], stored["fingerprint"]
    (root / "app.py").unlink()
    (root / "app.py").symlink_to(outside)
    assert before not in (task_store.ABSENT, task_store.UNREADABLE)
    assert task_store.fingerprint(root, name) == task_store.UNREADABLE
    # And a link that already points out is refused as an anchor in the first place.
    with pytest.raises(ValueError, match="outside the project root"):
        task_store.anchors(root, ["app.py"])


@pytest.mark.parametrize("swapped", ["pkg", "pkg/app.py"])
def test_a_link_planted_after_the_containment_check_is_not_followed(tmp_path, monkeypatch, swapped):
    """The check resolved the path and the open walked it again, so a component
    swapped for a link in between led out of the project."""
    root, outside = tmp_path / "root", tmp_path / "outside"
    for base in (root, outside):
        (base / "pkg").mkdir(parents=True)
        (base / "pkg" / "app.py").write_text("x\n", encoding="utf-8")
    before = task_store.fingerprint(root, "pkg/app.py")
    assert before not in (task_store.ABSENT, task_store.UNREADABLE)
    real = task_store._real

    def swapped_once_resolved(path):
        resolved = real(path)
        (root / swapped).rename(tmp_path / "moved")
        (root / swapped).symlink_to(outside / swapped)
        return resolved

    monkeypatch.setattr(task_store, "_real", swapped_once_resolved)
    # The file outside holds the same bytes, so reading it would give the same digest.
    assert task_store.fingerprint(root, "pkg/app.py") != before


def test_without_directory_descriptors_no_anchor_is_opened_or_vouched_for(tmp_path, monkeypatch):
    """Windows has none. Opened whole, the path could be swapped for a link after
    the containment check, and `absent` twice would have read as unchanged."""
    (tmp_path / "app.py").write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(task_store.os, "supports_dir_fd", set())
    state = {"next_id": 1, "tasks": {}}
    task = task_store.add(state, "s", "t", anchors=task_store.anchors(tmp_path, ["app.py"]))
    assert task["anchors"] == [{"anchor": "app.py", "fingerprint": task_store.UNREADABLE}]
    assert task_store.validation(task, tmp_path, "s") == "unverified"


def test_a_link_pointed_at_another_file_reads_as_changed(tmp_path):
    """The anchor was stored as the link's target, so the target was what got
    fingerprinted, and moving the link changed nothing."""
    (tmp_path / "a.py").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("b\n", encoding="utf-8")
    link = tmp_path / "alias.py"
    link.symlink_to("a.py")
    anchors = task_store.anchors(tmp_path, ["./alias.py:1-1"])
    assert [a["anchor"] for a in anchors] == ["alias.py:1-1"]
    state = {"next_id": 1, "tasks": {}}
    task = task_store.add(state, "s", "t", anchors=anchors)
    assert task_store.validation(task, tmp_path, "s") == "current"
    link.unlink()
    link.symlink_to("b.py")
    assert task_store.validation(task, tmp_path, "s") == "stale"


def test_a_link_turned_into_a_loop_reads_as_changed(tmp_path):
    """`Path.resolve` raises RuntimeError on a loop before Python 3.13, so one
    looping anchor failed the listing of every task."""
    (tmp_path / "a.py").write_text("a\n", encoding="utf-8")
    link = tmp_path / "alias.py"
    link.symlink_to("a.py")
    state = {"next_id": 1, "tasks": {}}
    task = task_store.add(state, "s", "t", anchors=task_store.anchors(tmp_path, ["alias.py"]))
    link.unlink()
    link.symlink_to("alias.py")
    assert task_store.validation(task, tmp_path, "s") == "stale"
    # The loop itself can be anchored, and is then vouched for by nothing.
    looped = {"anchor": "alias.py", "fingerprint": task_store.UNREADABLE}
    assert task_store.anchors(tmp_path, ["alias.py"]) == [looped]


@pytest.mark.parametrize("given", ["ln/../f.py", "../back/f.py", "x/../f.py", "x/.."])
def test_a_path_with_a_parent_step_is_refused(tmp_path, given):
    """After a link, `..` leaves the link's target: `ln/../f.py` opens `x/f.py`
    here, and was stored and fingerprinted as the project's own `f.py`."""
    root = tmp_path / "root"
    (root / "x" / "deep").mkdir(parents=True)
    (root / "x" / "f.py").write_text("in x\n", encoding="utf-8")
    (root / "f.py").write_text("in root\n", encoding="utf-8")
    (root / "ln").symlink_to("x/deep")
    (tmp_path / "back").symlink_to(root)
    with pytest.raises(ValueError, match=r"relative to the project root, without '\.\.'"):
        task_store.anchors(root, [given])


def test_an_anchor_name_redaction_would_change_must_be_a_file_that_exists(tmp_path):
    """A path is stored as given, to be opened again, so a name with no file behind
    it kept whatever a subject would have had redacted."""
    token = "gh" + "p_" + "A" * 36
    for name in (f"keys/{token}.txt", "alice@example.com/notes.md:1-2"):
        with pytest.raises(ValueError, match="names no file") as refused:
            task_store.anchors(tmp_path, [name])
        assert token not in str(refused.value) and "alice" not in str(refused.value)
    # The tree already holds the name of a file in it, and this one is an ordinary name.
    unit = "getty@tty1.service"
    (tmp_path / unit).write_text("[Unit]\n", encoding="utf-8")
    kept = task_store.anchors(tmp_path, [unit, "logo@2x.png"])
    assert [a["anchor"] for a in kept] == [unit, "logo@2x.png"]


def test_a_directory_is_no_file_and_is_never_vouched_for(tmp_path):
    """It was `absent` at every read, so a task anchored to one stayed `current`
    whatever changed in it."""
    (tmp_path / "pkg").mkdir()
    state = {"next_id": 1, "tasks": {}}
    task = task_store.add(state, "s", "t", anchors=task_store.anchors(tmp_path, ["pkg"]))
    assert task_store.validation(task, tmp_path, "s") == "unverified"
    for name in ("pkg", ".", ""):
        assert task_store.fingerprint(tmp_path, name) == task_store.UNREADABLE


@needs_permissions
def test_a_file_that_cannot_be_read_is_told_from_one_that_is_not_there(tmp_path):
    """Both were `absent`, so a planned file that was written since, and could not
    be opened, left its task `current`."""
    state = {"next_id": 1, "tasks": {}}
    task = task_store.add(state, "s", "t", anchors=task_store.anchors(tmp_path, ["app.py"]))
    assert task_store.validation(task, tmp_path, "s") == "current"
    target = tmp_path / "app.py"
    target.write_text("x\n", encoding="utf-8")
    target.chmod(0)
    assert task_store.validation(task, tmp_path, "s") == "stale"
    task_store.edit(task, "s", {}, task_store.anchors(tmp_path, ["app.py"]))
    assert task["anchors"] == [{"anchor": "app.py", "fingerprint": task_store.UNREADABLE}]
    assert task_store.validation(task, tmp_path, "s") == "unverified"
    target.chmod(0o644)
    assert task_store.validation(task, tmp_path, "s") == "stale"


@needs_permissions
@pytest.mark.skipif(
    not (hasattr(os, "O_PATH") or hasattr(os, "O_SEARCH")), reason="needs a search-only open"
)
def test_a_file_under_a_directory_that_cannot_be_listed_is_read(tmp_path):
    """Mode 0111 lets a known name through. Each directory was opened to be read,
    which that mode refuses, so the file was `absent` before and after an edit."""
    folder = tmp_path / "pkg"
    folder.mkdir()
    (folder / "app.py").write_text("x\n", encoding="utf-8")
    folder.chmod(0o111)
    try:
        found = task_store.fingerprint(tmp_path, "pkg/app.py")
    finally:
        folder.chmod(0o755)
    assert found == hashlib.sha256(b"x\n").hexdigest()


@pytest.mark.parametrize("anchor", ["app.py", "app.py:1-1"])
def test_a_pipe_in_place_of_a_file_is_unreadable_and_is_not_waited_on(tmp_path, anchor):
    """Opening one blocks until something writes to it. One such anchor stopped the
    server on every listing, and held the lock when an update met it."""
    os.mkfifo(tmp_path / "app.py")
    found: list[str] = []
    # In a thread, so that a reader that does wait fails here and does not hang the suite.
    reader = threading.Thread(
        target=lambda: found.append(task_store.fingerprint(tmp_path, anchor)), daemon=True
    )
    reader.start()
    reader.join(timeout=10)
    assert found == [task_store.UNREADABLE]


@pytest.mark.parametrize("anchor", ["big.log", "big.log:1-1"])
def test_a_file_over_the_limit_is_not_read(tmp_path, anchor):
    """Every listing reads each file an open task is anchored to. One huge file held up
    every session on the project, and a restart did not end it."""
    limit = 4 * 2**20
    with (tmp_path / "big.log").open("wb") as f:
        f.truncate(limit)
    assert task_store.fingerprint(tmp_path, anchor) == hashlib.sha256(bytes(limit)).hexdigest()
    with (tmp_path / "big.log").open("ab") as f:
        f.truncate(limit + 1)
    assert task_store.fingerprint(tmp_path, anchor) == task_store.UNREADABLE


@pytest.mark.parametrize("anchor", ["big.log", "big.log:1-1"])
def test_no_more_than_the_limit_is_read_of_a_file_that_grows(tmp_path, monkeypatch, anchor):
    """Only its size was looked at, once, and what was written after that was read too."""
    limit, log, plain = 4 * 2**20, tmp_path / "big.log", os.fstat
    log.write_bytes(b"x")

    def grown(descriptor):
        found = plain(descriptor)
        os.truncate(log, 16 * limit)
        return found

    monkeypatch.setattr(task_store.os, "fstat", grown)
    tracemalloc.start()
    try:
        assert task_store.fingerprint(tmp_path, anchor) == task_store.UNREADABLE
        assert tracemalloc.get_traced_memory()[1] < 2 * limit
    finally:
        tracemalloc.stop()


def _left_open(tmp_path: Path, count: int, *names: str, **over):
    """A new session's store, on a list where an earlier one left `count` anchored tasks."""
    kept = task_store.anchors(tmp_path, list(names))
    _write(_path(tmp_path), [_record(str(n + 1), anchors=kept, **over) for n in range(count)])
    return task_store.Store(_path(tmp_path), "mine")


@pytest.mark.parametrize("names", [["big.log", "a.py"], ["a.py", "big.log"]], ids=["first", "last"])
def test_one_unreadable_anchor_leaves_the_task_unverified(tmp_path, names):
    """Wherever it stands: a readable one after it says nothing of it."""
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    with (tmp_path / "big.log").open("wb") as f:
        f.truncate(4 * 2**20 + 1)
    task = _record("1", anchors=task_store.anchors(tmp_path, names))
    assert task_store.validation(task, tmp_path, "mine") == "unverified"
    (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")
    assert task_store.validation(task, tmp_path, "mine") == "stale"


def test_a_listing_reads_a_limited_amount_of_the_tree(tmp_path):
    """Each open task was checked in every listing, so what one session left open took
    minutes of every other's, and a restart did not end it."""
    big = tmp_path / "big.log"
    with big.open("wb") as f:
        f.truncate(4 * 2**20)
    store = _left_open(tmp_path, 40, "big.log")
    reached = [str(n) for n in range(25, 41)]  # 64 MiB of them, the newest first
    said = store.validations(store.read(), tmp_path)
    assert sorted(tid for tid, found in said.items() if found == "current") == reached
    assert set(said.values()) == {"current", "unverified"} and len(said) == 40
    # What was not looked at is not said to have changed either.
    big.write_bytes(b"x")
    os.truncate(big, 4 * 2**20)
    said = store.validations(store.read(), tmp_path)
    assert sorted(tid for tid, found in said.items() if found == "stale") == reached
    assert said["1"] == "unverified"


def test_a_listing_looks_for_a_limited_number_of_files(tmp_path):
    """One that is not there has no bytes to count, and finding that out takes time too."""
    store = _left_open(tmp_path, 60, *(f"none/{n}.py" for n in range(50)))
    said = store.validations(store.read(), tmp_path)
    assert [*said.values()] == ["current"] * 40 + ["unverified"] * 20


def test_a_listing_checks_what_this_session_works_on_first(tmp_path, monkeypatch):
    monkeypatch.setattr(task_store, "_LISTING_BYTES", 1)
    store = _left_open(tmp_path, 3, "none.py")
    store.saw(task_store.find(store.read(), "1"))
    said = store.validations(store.read(), tmp_path)
    assert said == {"1": "current", "3": "unverified", "2": "unverified"}


def test_a_listing_reads_nothing_for_a_completed_task(tmp_path, monkeypatch):
    store = _left_open(tmp_path, 3, "none.py", status="completed")
    monkeypatch.setattr(task_store, "_read", lambda *_a: pytest.fail("read"))
    assert store.validations(store.read(), tmp_path) == {}


@pytest.mark.parametrize("end", [b"\n", b"\r", b"\r\n"], ids=["lf", "cr", "crlf"])
def test_a_range_counts_lines_by_any_line_ending(tmp_path, end):
    """Only LF ended a line, so a range past the first line of a CR-only file was
    `absent` before and after an edit to it, and read as unchanged."""
    target = tmp_path / "notes.txt"
    target.write_bytes(end.join([b"one", b"two", b"\xff three", b"four"]))
    ranged = hashlib.sha256(end.join([b"two", b"\xff three", b""])).hexdigest()
    assert task_store.fingerprint(tmp_path, "notes.txt:2-3") == ranged
    target.write_bytes(end.join([b"ONE", b"two", b"\xff three", b"FOUR"]))
    assert task_store.fingerprint(tmp_path, "notes.txt:2-3") == ranged
    target.write_bytes(end.join([b"one", b"TWO", b"\xff three", b"four"]))
    assert task_store.fingerprint(tmp_path, "notes.txt:2-3") not in (ranged, task_store.ABSENT)
    assert task_store.fingerprint(tmp_path, "notes.txt:4-5") == task_store.ABSENT


def test_anchors_need_a_root():
    assert task_store.anchors(None, []) == []
    with pytest.raises(ValueError, match="anchors need a project root"):
        task_store.anchors(None, ["app.py"])


def test_an_anchored_task_without_a_root_to_check_it_against_is_unverified(tmp_path):
    state = {"next_id": 1, "tasks": {}}
    task = task_store.add(state, "s", "t", anchors=task_store.anchors(tmp_path, ["app.py"]))
    assert task_store.validation(task, tmp_path, "s") == "current"
    assert task_store.validation(task, None, "s") == "unverified"
