import errno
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
