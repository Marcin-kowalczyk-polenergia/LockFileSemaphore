import errno
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
import os
import subprocess
import sys
import time
from types import SimpleNamespace
import pytest
import LockFileSemaphore.core as core
from LockFileSemaphore import FileLock, begin_semaphore_ops, end_semaphore_ops


@pytest.fixture
def path(tmp_path):
    return tmp_path / "test.lock"


def age(path, seconds):
    path.touch()
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def test_defaults(path):
    lock = FileLock(path)
    assert (lock.timeout, lock.retry_interval, lock.max_lock_age) == (30, 1, 300)


@pytest.mark.parametrize("name", ["timeout", "retry_interval"])
@pytest.mark.parametrize("value,error", [
    ("0.1", TypeError), (True, TypeError), (False, TypeError),
    (None, TypeError), (1j, TypeError),
    (float("nan"), ValueError), (float("inf"), ValueError),
    (-float("inf"), ValueError), (10**400, ValueError),
    (Decimal("-1e-500"), ValueError),
])
def test_invalid_timing_has_no_filesystem_side_effects(tmp_path, name, value, error):
    path = tmp_path / "new-directory" / "report.lock"
    with pytest.raises(error, match=name):
        with FileLock(path, **{name: value}):
            pytest.fail("invalid timing allowed a lock to be acquired")
    assert not path.parent.exists()


def test_negative_retry_rejected_even_when_lock_is_free(path):
    with pytest.raises(ValueError, match="retry_interval"):
        begin_semaphore_ops(path, retry_interval=-0.1)
    assert not path.exists()


def test_finite_numeric_seconds_keep_nonblocking_behavior(path):
    with FileLock(path, timeout=Fraction(-1, 2), retry_interval=Decimal("0")):
        with pytest.raises(TimeoutError):
            begin_semaphore_ops(path, timeout=Decimal("0"), retry_interval=Fraction(1, 10))


def test_nan_timeout_on_busy_lock_never_sleeps(path, monkeypatch):
    with FileLock(path):
        monkeypatch.setattr(core.time, "sleep", lambda _: pytest.fail("unexpected retry"))
        with pytest.raises(ValueError, match="timeout"):
            begin_semaphore_ops(path, timeout=float("nan"), max_lock_age=None)


def test_manual_api(path):
    fd = begin_semaphore_ops(str(path), 0, 1, 60, False)
    assert path.is_file()
    end_semaphore_ops(path=str(path), LockID=fd)
    assert not path.exists()


def test_context_exception(path):
    nested = path / "nested.lock"
    with pytest.raises(ValueError):
        with FileLock(nested) as lock:
            assert nested.exists() and isinstance(lock.lock_id, int)
            raise ValueError
    assert not nested.exists()


@pytest.mark.parametrize("seconds,options,recover", [
    (90, {}, False), (310, {}, True), (90, {"max_lock_age":60}, True),
    (7200, {"max_lock_age":None}, False), (500, {"max_lock_age":900}, False),
])
@pytest.mark.parametrize("api", ["context", "function"])
def test_age_policy(path, seconds, options, recover, api):
    age(path, seconds)
    def attempt():
        if api == "context":
            with FileLock(path, timeout=0, **options):
                assert path.exists()
        else:
            fd = begin_semaphore_ops(path, timeout=0, **options)
            end_semaphore_ops(path, fd)
    if recover:
        attempt()
        assert not path.exists()
    else:
        with pytest.raises(TimeoutError):
            attempt()
        assert path.exists()


def test_independent_process(path):
    code = """
import sys
from LockFileSemaphore import FileLock
try:
    with FileLock(sys.argv[1], timeout=0):
        print('acquired')
except TimeoutError:
    print('busy')
"""
    def probe():
        return subprocess.check_output([sys.executable, "-I", "-c", code, str(path)], text=True).strip()
    with FileLock(path):
        assert probe() == "busy"
    assert probe() == "acquired"


def test_monotonic_and_capped_sleep(path, monkeypatch):
    path.touch()
    sleeps = []
    clock = SimpleNamespace(monotonic=lambda: 10 + sum(sleeps), sleep=sleeps.append)
    monkeypatch.setattr(core, "time", clock)
    with pytest.raises(TimeoutError):
        begin_semaphore_ops(path, timeout=2.5, retry_interval=1, max_lock_age=None)
    assert sleeps == [1, 1, 0.5]


def test_retry_permission(path, monkeypatch, clock):
    age(path, 500)
    remove = os.remove
    attempts = []
    def flaky(p):
        attempts.append(p)
        if len(attempts) == 1:
            raise PermissionError
        remove(p)
    monkeypatch.setattr(core.os, "remove", flaky)
    with FileLock(path, timeout=2, retry_interval=0.01):
        assert len(attempts) == 2


def test_persistent_denial(path, monkeypatch, clock):
    age(path, 500)
    def deny(p):
        raise PermissionError("denied")
    monkeypatch.setattr(core.os, "remove", deny)
    with pytest.raises(PermissionError, match="denied"):
        begin_semaphore_ops(path, timeout=0.10, retry_interval=0.005)
    assert path.exists()


def test_fresh_replacement_after_denial(path, monkeypatch, clock):
    age(path, 500)
    calls = []
    def deny(p):
        calls.append(p)
        os.utime(p, None)
        raise PermissionError
    monkeypatch.setattr(core.os, "remove", deny)
    with pytest.raises(TimeoutError):
        begin_semaphore_ops(path, timeout=0.05, retry_interval=0.005)
    assert len(calls) == 1 and path.exists()


def test_io_error(path, monkeypatch):
    age(path, 500)
    def fail(p):
        raise OSError(errno.EIO, "I/O failure")
    monkeypatch.setattr(core.os, "remove", fail)
    with pytest.raises(OSError) as exc:
        begin_semaphore_ops(path, timeout=0)
    assert exc.value.errno == errno.EIO


def test_disappearing_lock(path, monkeypatch, clock):
    age(path, 500)
    remove = os.remove
    def gone(p):
        remove(p)
        raise FileNotFoundError
    with monkeypatch.context() as m:
        m.setattr(core.os, "remove", gone)
        fd = begin_semaphore_ops(path, timeout=2, retry_interval=0.01)
    end_semaphore_ops(path, fd)


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(now=0.0, sleeps=[], draws=[], delay=0.025, callback=None,
                            wall=time.time_ns())
    def sleep(seconds):
        state.sleeps.append(seconds)
        state.now += seconds
        if state.callback:
            callback, state.callback = state.callback, None
            callback()
    def uniform(lo, hi):
        state.draws.append((lo, hi))
        return state.delay
    monkeypatch.setattr(core, "time", SimpleNamespace(
        monotonic=lambda: state.now, sleep=sleep, time_ns=lambda: state.wall))
    monkeypatch.setattr(core, "random", SimpleNamespace(uniform=uniform))
    return state


@pytest.mark.parametrize("delay", [0.025, 0.437, 1.0])
def test_delay_only_on_stale(path, clock, delay):
    clock.delay = delay
    age(path, 500)
    with FileLock(path):
        assert clock.draws == [(0.025, 1.0)]
        assert clock.sleeps == [delay]


def test_fresh_no_random_delay(path, clock):
    with FileLock(path):
        with pytest.raises(TimeoutError):
            begin_semaphore_ops(path, timeout=1.5)
    assert clock.draws == []
    assert clock.sleeps == [1, 0.5]


def test_zero_rechecks_without_sleep(path, clock, monkeypatch):
    age(path, 500)
    seen = []
    original = core._snapshot
    def observe(p):
        seen.append(p)
        return original(p)
    monkeypatch.setattr(core, "_snapshot", observe)
    with FileLock(path, timeout=0):
        assert len(seen) == 2
    assert not clock.sleeps and not clock.draws


def test_short_budget_leaves_stale_lock(path, clock):
    clock.delay = 1.0
    age(path, 500)
    with pytest.raises(TimeoutError):
        begin_semaphore_ops(path, timeout=0.01)
    assert clock.sleeps == [0.01]
    assert path.exists()


def test_replacement_during_delay(path, clock):
    age(path, 500)
    def replace():
        path.unlink()
        path.write_text("new owner")
    clock.callback = replace
    with pytest.raises(TimeoutError):
        begin_semaphore_ops(path, timeout=0.5)
    assert path.read_text() == "new owner"


@pytest.mark.parametrize("field", [0, 1, 2])
def test_changed_snapshot_even_if_still_old(path, clock, monkeypatch, field):
    age(path, 500)
    before = core._snapshot(path)
    after = list(before)
    after[field] += 1
    snapshots = iter([before, tuple(after)])
    monkeypatch.setattr(core, "_snapshot", lambda p: next(snapshots))
    with pytest.raises(TimeoutError):
        begin_semaphore_ops(path, timeout=0.5)
    assert path.exists()


def test_disappears_during_delay(path, clock):
    age(path, 500)
    clock.callback = path.unlink
    with FileLock(path):
        assert path.exists()
    assert clock.sleeps == [0.025]


def test_age_rechecked_if_wall_clock_moves(path, clock):
    age(path, 500)
    clock.callback = lambda: setattr(clock, "wall", clock.wall - 400_000_000_000)
    with pytest.raises(TimeoutError):
        begin_semaphore_ops(path, timeout=0.5)
    assert path.exists()


def test_disabled_cleanup_never_draws(path, clock):
    age(path, 800)
    with pytest.raises(TimeoutError):
        begin_semaphore_ops(path, timeout=1, max_lock_age=None)
    assert not clock.draws and path.exists()


def _contender(path, barrier, acquired, second_done, results, first):
    # Force both processes to observe the same stale file before either
    # proceeds. Keep the winner inside its critical section until the
    # other process has rechecked the file and timed out.
    def draw(lo, hi):
        barrier.wait(timeout=10)
        if not first and not acquired.wait(10):
            raise RuntimeError("winner did not acquire")
        return lo
    core.random = SimpleNamespace(uniform=draw)
    try:
        with FileLock(path, timeout=1.5 if not first else 5, retry_interval=0.1):
            results.put((first, "acquired"))
            if first:
                acquired.set()
                if not second_done.wait(10):
                    raise RuntimeError("second contender did not finish")
                assert path.exists()
    except TimeoutError:
        results.put((first, "timeout"))
    finally:
        if not first:
            second_done.set()


def test_two_cleaners_one_winner(path):
    import multiprocessing
    ctx = multiprocessing.get_context("spawn")
    age(path, 500)
    results = ctx.Queue()
    args = (path, ctx.Barrier(2), ctx.Event(), ctx.Event(), results)
    workers = [ctx.Process(target=_contender, args=(*args, first)) for first in (True, False)]
    for worker in workers:
        worker.start()
    try:
        for worker in workers:
            worker.join(15)
            assert worker.exitcode == 0
        assert dict(results.get(timeout=3) for _ in workers) == {True: "acquired", False: "timeout"}
        assert not path.exists()
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        results.close()


def windows_sharing_error():
    error = PermissionError("sharing violation")
    error.winerror = 32
    return error


@pytest.mark.parametrize("operation", ["_snapshot", "_read_token"])
@pytest.mark.parametrize("fail_on", [1, 2])
def test_retry_stale_inspection(path, monkeypatch, clock, operation, fail_on):
    age(path, 500)
    original = getattr(core, operation)
    calls = 0

    def inspect(p):
        nonlocal calls
        calls += 1
        if calls == fail_on:
            raise windows_sharing_error()
        return original(p)

    monkeypatch.setattr(core, operation, inspect)
    with FileLock(path, timeout=2, retry_interval=0.01):
        assert calls > fail_on


def test_retry_windows_token_read_without_winerror(path, monkeypatch, clock):
    age(path, 500)
    original = core._read_token
    error = PermissionError(errno.EACCES, "access denied")
    assert getattr(error, "winerror", None) is None
    monkeypatch.setattr(core, "sys", SimpleNamespace(platform="win32"))

    def read_token(p):
        if not clock.sleeps:
            raise error
        return original(p)

    monkeypatch.setattr(core, "_read_token", read_token)
    with FileLock(path, timeout=2, retry_interval=0.02):
        assert clock.sleeps[0] == 0.02


@pytest.mark.parametrize(("platform", "errnum", "winerror"), [
    ("linux", errno.EACCES, None),
    ("win32", errno.EPERM, None),
    ("win32", errno.EACCES, 87),
])
def test_other_permission_errors_are_not_retried(monkeypatch, platform, errnum, winerror):
    error = PermissionError(errnum, "denied")
    if winerror is not None:
        error.winerror = winerror
    monkeypatch.setattr(core, "sys", SimpleNamespace(platform=platform))
    assert not core._windows_access_denied(error)


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows file sharing")
def test_acquire_after_exclusive_reader_closes(path, clock):
    import _winapi
    from contextlib import ExitStack

    age(path, 500)
    with ExitStack() as reader:
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0,
                                    _winapi.OPEN_EXISTING, 0, 0)
        reader.callback(_winapi.CloseHandle, handle)
        with pytest.raises(PermissionError):
            core._read_token(path)
        # Release the real handle on the first retry, without relying on timing.
        clock.callback = reader.close
        with FileLock(path, timeout=2, retry_interval=0.02):
            assert clock.sleeps[0] == 0.02
    assert not path.exists()


@pytest.mark.parametrize("budget", [0, 0.1])
def test_persistent_inspection_denial(path, monkeypatch, clock, budget):
    age(path, 500)
    def denied(p):
        raise windows_sharing_error()
    monkeypatch.setattr(core, "_read_token", denied)
    with pytest.raises(PermissionError, match="sharing violation"):
        begin_semaphore_ops(path, timeout=budget, retry_interval=0.02)
    assert path.exists()


@pytest.mark.parametrize("operation", ["read", "remove"])
@pytest.mark.parametrize("replacement", [False, True])
def test_transient_release_denial(path, monkeypatch, operation, replacement):
    fd = begin_semaphore_ops(path)
    owner, name = (core, "_read_token") if operation == "read" else (core.os, "remove")
    original = getattr(owner, name)
    denied = False

    def fail_once(p):
        nonlocal denied
        if not denied:
            denied = True
            raise windows_sharing_error()
        return original(p)

    def backoff(delay):
        if replacement:
            path.write_bytes(b"f" * 32)

    monkeypatch.setattr(owner, name, fail_once)
    monkeypatch.setattr(core, "time", SimpleNamespace(sleep=backoff, monotonic=time.monotonic))
    end_semaphore_ops(path, fd)
    assert denied
    if replacement:
        assert path.read_bytes() == b"f" * 32
    else:
        assert not path.exists()


def _hold_reader(path, ready, finish):
    with open(path, "rb"):
        ready.set()
        if not finish.wait(10):
            raise RuntimeError("release did not encounter the sharing violation")


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows delete sharing")
def test_release_windows_reader(path, monkeypatch):
    import multiprocessing
    ctx = multiprocessing.get_context("spawn")
    ready, finish = ctx.Event(), ctx.Event()
    reader = ctx.Process(target=_hold_reader, args=(path, ready, finish))
    fd = begin_semaphore_ops(path)
    reader.start()
    try:
        assert ready.wait(10)
        def unblock_reader(delay):
            finish.set()
            reader.join(10)
            assert reader.exitcode == 0
        monkeypatch.setattr(core, "time", SimpleNamespace(sleep=unblock_reader, monotonic=time.monotonic))
        end_semaphore_ops(path, fd)
        assert finish.is_set() and not path.exists()
    finally:
        finish.set()
        reader.join(10)
        if reader.is_alive():
            reader.terminate()
            reader.join()


def test_persistent_windows_release_denial(path, monkeypatch, clock):
    fd = begin_semaphore_ops(path)
    token = path.read_bytes()
    error = windows_sharing_error()
    def deny(p):
        raise error
    clock.delay = 0.09
    monkeypatch.setattr(core.os, "remove", deny)
    with pytest.raises(RuntimeError) as failure:
        end_semaphore_ops(path, fd)
    assert failure.value.__cause__ is error
    assert clock.draws == [(0.025, 0.100)] * len(clock.sleeps)
    assert clock.sleeps[:-1] == [0.09] * 11
    assert clock.sleeps[-1] == pytest.approx(0.01)
    assert clock.now == pytest.approx(1.0)
    assert path.read_bytes() == token
    with pytest.raises(OSError):
        os.fstat(fd)


def test_uncontended_release_has_no_retry_delay(path, clock):
    fd = begin_semaphore_ops(path)
    end_semaphore_ops(path, fd)
    assert not clock.sleeps and not clock.draws
