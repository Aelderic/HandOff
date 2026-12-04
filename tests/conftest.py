"""Keep Git fixtures independent of a contributor's repository and global config."""

import os

import pytest


@pytest.fixture(autouse=True)
def isolate_git_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset Git's environment for every test; pytest restores it after the test."""
    # Snapshot the names before deletion: iterating os.environ directly while
    # monkeypatch removes entries would change the mapping being iterated.
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")


@pytest.fixture
def child_line():
    """Read one readiness message with a deadline, including from Windows pipes."""
    from queue import Queue
    from threading import Thread

    def read(stream):
        result = Queue()
        Thread(target=lambda: result.put(stream.readline()), daemon=True).start()
        return result.get(timeout=10)

    return read
