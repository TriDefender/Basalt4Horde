"""Unit tests for the single-instance lock: exclusive acquisition, stale detection and release."""

from __future__ import annotations

import os

import pytest

from basalt_worker.config.instance_lock import InstanceLock, acquire, pid_alive

CANDIDATE_DEAD_PIDS = (2**22 - 1, 2**24 - 1, 2**28 - 1)


def _dead_pid() -> int:
    """Return a PID that no process on this machine currently uses."""
    for candidate in CANDIDATE_DEAD_PIDS:
        if not pid_alive(candidate):
            return candidate
    pytest.fail("no dead PID found for the stale-lock test")


def test_pid_alive_detects_self_and_a_dead_pid() -> None:
    """Our own process is alive; a PID far outside the local range is not."""
    assert pid_alive(os.getpid()) is True
    assert pid_alive(_dead_pid()) is False
    assert pid_alive(0) is False
    assert pid_alive(-1) is False


def test_acquire_creates_the_file_with_our_pid(tmp_path) -> None:
    """The first acquire on a fresh path succeeds and records the owning PID."""
    path = tmp_path / "basalt-worker.lock"
    lock = acquire(path)
    assert isinstance(lock, InstanceLock)
    assert lock.pid == os.getpid()
    assert path.read_text(encoding="ascii").strip() == str(os.getpid())


def test_acquire_makes_a_missing_config_directory_instead_of_failing(tmp_path) -> None:
    """The lock sits in the config directory; on a first run that directory does not exist yet."""
    path = tmp_path / "not-yet" / "config" / "basalt-worker.lock"
    lock = acquire(path)
    assert isinstance(lock, InstanceLock)
    assert path.read_text(encoding="ascii").strip() == str(os.getpid())
    lock.release()
    assert not path.exists()


def test_second_acquire_on_the_same_path_fails_while_the_pid_is_alive(tmp_path) -> None:
    """A live holder keeps a second instance out (plan D16)."""
    lock = acquire(tmp_path / "basalt-worker.lock")
    assert lock is not None
    assert acquire(tmp_path / "basalt-worker.lock") is None


def test_a_stale_lock_with_a_dead_pid_is_replaced(tmp_path) -> None:
    """A lock file left behind by a crashed process is removed and re-created."""
    path = tmp_path / "basalt-worker.lock"
    path.write_text(str(_dead_pid()), encoding="ascii")
    lock = acquire(path)
    assert lock is not None
    assert lock.pid == os.getpid()
    assert path.read_text(encoding="ascii").strip() == str(os.getpid())


def test_a_corrupt_lock_file_is_replaced(tmp_path) -> None:
    """A lock file that holds no number reads as stale instead of blocking forever."""
    path = tmp_path / "basalt-worker.lock"
    path.write_text("not-a-pid", encoding="ascii")
    lock = acquire(path)
    assert lock is not None
    assert lock.pid == os.getpid()


def test_release_removes_the_file_and_is_idempotent(tmp_path) -> None:
    """Release deletes the lock file; releasing again is a no-op."""
    path = tmp_path / "basalt-worker.lock"
    lock = acquire(path)
    assert lock is not None
    lock.release()
    assert not path.exists()
    lock.release()
    assert not path.exists()


def test_release_keeps_a_file_that_no_longer_holds_our_pid(tmp_path) -> None:
    """A lock taken over by another PID is left alone when the old owner releases."""
    path = tmp_path / "basalt-worker.lock"
    lock = acquire(path)
    assert lock is not None
    path.write_text(str(_dead_pid()), encoding="ascii")  # someone else took over the file
    lock.release()
    assert path.exists()


def test_context_manager_releases_on_exit(tmp_path) -> None:
    """Leaving the with-block releases the lock even when the body raised."""
    path = tmp_path / "basalt-worker.lock"
    with pytest.raises(RuntimeError, match="boom"), acquire(path) as lock:
        assert lock is not None
        assert path.exists()
        raise RuntimeError("boom")
    assert not path.exists()
