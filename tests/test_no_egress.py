"""Which shipped code can reach the network, and what a bench run record carries.

The shipped tools run on consumer machines against repositories this project
never sees, and they read and store text out of those repositories. One module
is allowed to open a connection: `pr_common.py`, the provider port the PR
fetchers use. These tests pin that set, so a network import added anywhere else
fails here instead of shipping quietly, and they pin the keys of a bench run
record, which is committed and so published.

Ceiling: the scan reads source, so it sees an import statement, a call to
`importlib.import_module` or `__import__` with a literal name, and a call of
`subprocess`, `os` or `asyncio` that starts a program and whose command is a
literal, each also under the name a `from` import gives it. A module name
assembled at runtime, a command held in a variable, or a function bound to
another name by an assignment passes unseen. So does a connection made by code
loaded from a path string; `ring-deps` lists those loads.
"""

import argparse
import ast
import json
import subprocess
from pathlib import Path

import pytest
from _loader import load_path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "nitpicker" / "scripts"
SHIPPED = sorted((ROOT / "skills").glob("*/scripts/*.py"))

NETWORK_MODULES = frozenset(
    {"urllib.request", "http.client", "socket", "ssl", "ftplib", "smtplib", "xmlrpc.client"}
)
NETWORK_COMMANDS = frozenset({"curl", "wget", "nc"})
# `os.exec*` and `os.spawn*` are families: by their beginning, in `_runs`.
_RUNNERS = frozenset(
    {
        "run",
        "Popen",
        "call",
        "check_call",
        "check_output",
        "getoutput",
        "getstatusoutput",
        "system",
        "popen",
        "startfile",
        "posix_spawn",
        "posix_spawnp",
        "create_subprocess_exec",
        "create_subprocess_shell",
    }
)


def _network_name(name: str) -> bool:
    return any(name == m or name.startswith(f"{m}.") for m in NETWORK_MODULES)


def _aliases(tree: ast.AST) -> dict[str, str]:
    """Each name a `from` import binds in the file, with the name it has where it is from."""
    return {
        alias.asname: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.asname
    }


def _callee(node: ast.Call, aliases: dict[str, str]) -> str:
    if isinstance(node.func, ast.Name):
        return aliases.get(node.func.id, node.func.id)
    return node.func.attr if isinstance(node.func, ast.Attribute) else ""


def _literal(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _imports(node: ast.AST, aliases: dict[str, str]) -> set[str]:
    if isinstance(node, ast.Import):
        return {alias.name for alias in node.names if _network_name(alias.name)}
    if isinstance(node, ast.ImportFrom) and node.module and not node.level:
        if _network_name(node.module):
            return {node.module}
        names = {f"{node.module}.{alias.name}" for alias in node.names}
        return {name for name in names if _network_name(name)}
    if isinstance(node, ast.Call) and _callee(node, aliases) in {"__import__", "import_module"}:
        name = _literal(node.args[0]) if node.args else None
        return {name} if name and _network_name(name) else set()
    return set()


def _runs(name: str) -> bool:
    return name in _RUNNERS or (name.startswith(("exec", "spawn")) and name != "exec")


def _command(value: ast.expr) -> str:
    """The program that `value` names as a command line or as the start of one, or ""."""
    if isinstance(value, ast.List | ast.Tuple) and value.elts:
        value = value.elts[0]
    words = (_literal(value) or "").split()
    return Path(words[0]).name if words else ""


def _commands(node: ast.AST, aliases: dict[str, str]) -> set[str]:
    """Every argument is looked at: the command is not the first of each, nor always by place."""
    if not (isinstance(node, ast.Call) and _runs(_callee(node, aliases))):
        return set()
    given = [*node.args, *(k.value for k in node.keywords)]
    return {_command(value) for value in given} & NETWORK_COMMANDS


def network_reach(path: Path) -> set[str]:
    """The network modules `path` imports and the network commands it runs."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    aliases = _aliases(tree)
    hits: set[str] = set()
    for node in ast.walk(tree):
        hits |= _imports(node, aliases) | _commands(node, aliases)
    return hits


def _sibling_imports(path: Path) -> set[str]:
    """The modules beside `path` that it imports by name."""
    siblings = {p.stem for p in path.parent.glob("*.py")}
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
    return names & siblings


def closure(graph: dict[str, set[str]], start: str) -> set[str]:
    """Every module `start` reaches through `graph`, itself excluded."""
    seen: set[str] = set()
    todo = list(graph.get(start, ()))
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo += graph.get(name, ())
    return seen


# ── the shipped tree ─────────────────────────────────────────────────────────
def test_only_the_provider_port_reaches_the_network():
    assert SHIPPED, "the glob found no shipped scripts; the scan below would pass on nothing"
    assert {p.name for p in SHIPPED if network_reach(p)} == {"pr_common.py"}


@pytest.mark.parametrize("module", ["ledger", "findings", "context_pack"])
def test_the_store_the_ledger_and_the_packer_reach_no_network_even_through_an_import(module):
    """Each holds text read out of the audited repository. An import of the
    provider port would put a connection one call away from that text."""
    graph = {p.stem: _sibling_imports(p) for p in SCRIPTS.glob("*.py")}
    assert not network_reach(SCRIPTS / f"{module}.py")
    reached = closure(graph, module)
    assert "pr_common" not in reached
    assert not [name for name in reached if network_reach(SCRIPTS / f"{name}.py")]


# ── known-positive and negative controls, planted outside the repository ─────
# Each source below is text written to `tmp_path` and parsed with `ast`; none of
# it is imported or run, so the `os.system` and subprocess calls in it are data.
@pytest.mark.parametrize(
    ("source", "hit"),
    [
        ("import urllib.request\n", "urllib.request"),
        ("from http import client\n", "http.client"),
        ("import socket as s\n", "socket"),
        ("from ssl import create_default_context\n", "ssl"),
        ("import xmlrpc.client.server\n", "xmlrpc.client.server"),
        ("import importlib\nimportlib.import_module('ftplib')\n", "ftplib"),
        ("__import__('smtplib')\n", "smtplib"),
        ("import subprocess\nsubprocess.run(['curl', 'https://example.test'])\n", "curl"),
        ("import os\nos.system('wget -q https://example.test')\n", "wget"),
        ("from subprocess import Popen\nPopen(('/bin/nc', 'host', '1'))\n", "nc"),
        ("from subprocess import run as r\nr(['curl', 'https://example.test'])\n", "curl"),
        ("def f():\n    from os import system as s\n    s('wget x')\n", "wget"),
        ("from importlib import import_module as load\nload('socket')\n", "socket"),
        ("import subprocess\nsubprocess.run(args=['curl', 'x'])\n", "curl"),
        ("import subprocess\nsubprocess.getoutput('curl x')\n", "curl"),
        ("import os\nos.execvp('curl', ['curl', 'x'])\n", "curl"),
        ("import os\nos.spawnlp(os.P_WAIT, 'wget', 'wget', 'x')\n", "wget"),
        ("import os\nos.posix_spawn('/usr/bin/nc', ['nc'], {})\n", "nc"),
        ("import asyncio\nasyncio.create_subprocess_shell('curl x')\n", "curl"),
    ],
    ids=[
        "import",
        "from-import",
        "aliased",
        "from-module",
        "submodule",
        "import-module",
        "dunder-import",
        "subprocess-list",
        "os-system-string",
        "popen-tuple-path",
        "runner-under-an-alias",
        "alias-in-a-function",
        "import-module-under-an-alias",
        "command-by-keyword",
        "getoutput",
        "exec",
        "spawn-after-its-mode",
        "posix-spawn",
        "asyncio-shell",
    ],
)
def test_a_planted_network_reach_is_flagged(tmp_path, source, hit):
    planted = tmp_path / "planted.py"
    planted.write_text(source, encoding="utf-8")
    assert network_reach(planted) == {hit}


def test_local_neighbours_of_a_network_module_are_not_flagged(tmp_path):
    planted = tmp_path / "planted.py"
    planted.write_text(
        "import urllib.parse\nfrom urllib import error\nimport json, os, subprocess\n"
        "from . import socket\nimport importlib\nimportlib.import_module(name)\n"
        "subprocess.run(['git', 'status'])\nsubprocess.run([])\nsubprocess.run(cmd)\n"
        "os.system('')\nprint('curl https://example.test')\nwrapper.run\n"
        # An alias stands for what it was imported as, and for nothing by its own name.
        "from tools import describe as run\nrun(['curl', 'x'])\n"
        "subprocess.run(['git', 'curl'], cwd='src')\n",
        encoding="utf-8",
    )
    assert network_reach(planted) == set()


def test_the_closure_follows_an_indirect_import(tmp_path):
    (tmp_path / "a.py").write_text("import b\nimport json\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("from pr_common import x\n", encoding="utf-8")
    (tmp_path / "pr_common.py").write_text("import a\n", encoding="utf-8")
    graph = {p.stem: _sibling_imports(p) for p in tmp_path.glob("*.py")}
    assert graph["a"] == {"b"}
    assert closure(graph, "a") == {"a", "b", "pr_common"}
    assert closure(graph, "missing") == set()


# ── the bench run record ─────────────────────────────────────────────────────
# Equality, not a subset: a key added to the record is published the next time
# a record is committed, so adding one is a decision this test makes visible.
RECORD_KEYS = (
    "schema",
    "date",
    "corpus_digest",
    "skill_digest",
    "agent_cmd_digest",
    "usage_format",
    "timeout",
    "repeat",
    "rows",
    "totals",
)
ROW_KEYS = frozenset(
    {
        "id",
        "lens",
        "class",
        "severity_floor",
        "pressure_case",
        "pressure_held",
        "pressure_removed",
        "found",
        "severity_ok",
        "class_signal",
        "findings_filed",
        "findings_on_target",
        "store_missing",
        "tp",
        "false_positives",
        "duplicates_on_target",
        "unlabelled",
        "verified_tp",
        "verified_false_positives",
        "ledger",
        "wall_seconds",
        "exit",
        "usage_parse_errors",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "tool_calls",
        "turns",
        "models",
        "repetition",
    }
)
TOTALS_KEYS = frozenset(
    {
        "cases",
        "recall",
        "severity_accuracy",
        "class_signal",
        "total_filed",
        "pressure_cases",
        "pressure_held",
        "tp",
        "false_positives",
        "duplicates_on_target",
        "unlabelled",
        "precision_labeled",
        "verified_precision",
        "critical_recall",
        "tokens_per_tp",
        "ledger",
    }
)


def test_a_run_record_carries_only_the_allowlisted_keys(tmp_path, monkeypatch):
    """Built the way `--run` builds it: a graded row merged with the run's
    counts. The agent's stdout carries a session id and prose, and neither may
    reach the record."""
    bench = load_path("bench_recall_egress", ROOT / "scripts" / "bench-recall.py")
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("x\n" * 12, encoding="utf-8")
    case = {
        "id": "c",
        "lens": "security",
        "class": "sql-injection",
        "severity_floor": "high",
        "goal": "g",
        "file": "app.py",
        "lines": [10, 12],
        "dir": src,
    }
    case["files"] = bench._read_tree(src)
    stdout = '{"type": "result", "session_id": "sess-planted", "result": "final prose"}\n'

    def fake(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    monkeypatch.setattr(bench.subprocess, "run", fake)
    audited, run = bench.run_case(case, "agent", tmp_path / "work")
    row = bench.grade_case(case, audited) | run | {"repetition": 1}
    args = argparse.Namespace(agent_cmd="agent", usage_format="none", repeat=1, skill_dir="")
    record = bench.run_record(args, [case], None, 600)
    record |= {"rows": [row], "totals": bench.aggregate([row])}
    assert tuple(record) == RECORD_KEYS
    assert set(record["rows"][0]) == ROW_KEYS
    assert set(record["totals"]) == TOTALS_KEYS
    flat = json.dumps(record)
    assert "sess-planted" not in flat and "final prose" not in flat
