import errno
import json
import os
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# Test helpers (`from _loader import load_path`) are imported by bare name. The
# tests execution environment in pyproject.toml is rooted here, so pyright
# resolves them from this directory; this makes the runtime agree.
TESTS_DIR = Path(__file__).parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))


# Several tests need a number that Python gives up on, and the environment can change how
# many digits that takes or allow any. Set here for this process and for what it starts.
sys.set_int_max_str_digits(4300)
os.environ.pop("PYTHONINTMAXSTRDIGITS", None)


@pytest.fixture
def resolve_before_313(monkeypatch):
    """`Path.resolve` as Python 3.11 and 3.12 have it: RuntimeError on a symlink loop.

    The shipped tools support both, and this suite mostly runs on a newer Python,
    where a call that fails there succeeds.
    """
    resolve = Path.resolve

    def raising(self: Path, strict: bool = False) -> Path:
        path = resolve(self, strict=strict)
        try:
            path.stat()
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise RuntimeError(f"Symlink loop from {str(path)!r}") from exc
        return path

    monkeypatch.setattr(Path, "resolve", raising)


@pytest.fixture
def json_on_a_small_stack(monkeypatch):
    """`json` as it is where the stack is small: a RecursionError for text nested 1,000 deep.

    How deep it goes depends on the interpreter, and on a newer one on the machine's stack
    (`ulimit -s`): text that is nested too deep on one machine is read on the next.
    """
    loads = json.loads

    def limited(text: str | bytes, **kwargs):
        if "[" * 1_000 in text if isinstance(text, str) else b"[" * 1_000 in text:
            raise RecursionError("nested too deep")
        return loads(text, **kwargs)

    monkeypatch.setattr(json, "loads", limited)


@pytest.fixture(autouse=True)
def _clean_degraded_record():
    """Start every test with an empty `pr_common` degraded record.

    `best_effort` records a failed secondary fetch in a module-level list that
    only an envelope drains, so a test that fails a fetch without building one
    would leave its failure for the next test's envelope to report. Tests load
    `pr_common` both by import and by path, so every loaded copy is cleared.
    """
    for module in list(sys.modules.values()):
        record = getattr(module, "_DEGRADED", None)
        if isinstance(record, list) and hasattr(module, "best_effort"):
            record.clear()
    yield
