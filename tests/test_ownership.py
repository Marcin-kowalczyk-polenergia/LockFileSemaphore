"""Regression cases for the public APIs, including separate processes."""
import os
import subprocess
import sys
import time
import uuid
from types import SimpleNamespace

import pytest
import LockFileSemaphore.core as core
from LockFileSemaphore import FileLock, begin_semaphore_ops as acquire, end_semaphore_ops as release


@pytest.fixture
def path(tmp_path):
    return tmp_path / "shared.lock"


@pytest.fixture(autouse=True)
def no_leaked_owners():
    original = core._owners.copy()
    yield
    assert core._owners == original


def old(path, token):
    path.write_bytes(token)
    stamp = time.time() - 600
    os.utime(path, (stamp, stamp))


def test_unique_uuid_per_acquisition(path):
    tokens = set()
    for _ in range(50):
        with FileLock(path) as lock:
            token = path.read_bytes()
            assert isinstance(lock.lock_id, int)
            assert len(token) == 32
            assert uuid.UUID(hex=token.decode()).version == 4
            tokens.add(token)
        assert not path.exists()
    assert len(tokens) == 50


@pytest.mark.parametrize("data", [b"", b"invalid", b"b"*32, b"a"*33])
def test_changed_in_place_preserved(path, data):
    fd = acquire(path)
    path.write_bytes(data)
    release(path, fd)
    assert path.read_bytes() == data
    with pytest.raises(OSError):
        os.fstat(fd)


@pytest.mark.parametrize("data", [b"123", b"x"*32, b"0"*33, b"workbook"*10000])
def test_malformed_old_file_preserved(path, data):
    old(path, data)
    with pytest.raises(TimeoutError):
        acquire(path, timeout=0)
    assert path.read_bytes() == data


@pytest.mark.parametrize("data", [b"", uuid.uuid4().hex.encode()])
def test_expired_legacy_or_complete_token(path, data):
    old(path, data)
    with FileLock(path, timeout=0):
        assert len(path.read_bytes()) == 32 and path.read_bytes() != data


def test_token_change_even_if_metadata_identical(path, monkeypatch):
    old(path, b"a"*32)
    snap = core._snapshot(path)
    monkeypatch.setattr(core, "_snapshot", lambda _: snap)
    def replace(lo, hi):
        old(path, b"b"*32)
        return lo
    monkeypatch.setattr(core, "random", SimpleNamespace(uniform=replace))
    with pytest.raises(TimeoutError):
        acquire(path, timeout=0.25, retry_interval=1)
    assert path.read_bytes() == b"b"*32


def test_release_race_after_close(path, monkeypatch):
    fd = acquire(path)
    close = os.close
    def close_and_replace(n):
        close(n)
        if n == fd:
            path.unlink()
            path.write_bytes(b"f"*32)
    with monkeypatch.context() as m:
        m.setattr(core.os, "close", close_and_replace)
        release(path, fd)
    assert path.read_bytes() == b"f"*32


def test_missing_after_close(path, monkeypatch):
    fd = acquire(path)
    close = os.close
    def close_and_unlink(n):
        close(n)
        if n == fd:
            path.unlink()
    with monkeypatch.context() as m:
        m.setattr(core.os, "close", close_and_unlink)
        release(path, fd)
    assert not path.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows may prohibit unlinking an open file")
def test_live_owner_displaced_then_releases(path):
    fd = acquire(path)
    stamp = time.time() - 600
    os.utime(path, (stamp, stamp))
    with FileLock(path, timeout=0):
        successor = path.read_bytes()
        release(path, fd)
        assert path.read_bytes() == successor
        with pytest.raises(TimeoutError):
            acquire(path, timeout=0)
    assert not path.exists()


def test_short_writes(path, monkeypatch):
    write = os.write
    monkeypatch.setattr(core.os, "write", lambda fd, data: write(fd, data[:3]))
    with FileLock(path):
        assert len(path.read_bytes()) == 32


@pytest.mark.parametrize("zero", [True, False])
def test_interrupted_initialization(path, monkeypatch, zero):
    write = os.write
    seen = []
    def fail(fd, data):
        seen.append(fd)
        if len(seen) == 1:
            return write(fd, data[:3])
        if zero:
            return 0
        raise OSError("simulated write failure")
    with monkeypatch.context() as m:
        m.setattr(core.os, "write", fail)
        with pytest.raises(OSError):
            acquire(path)
    with pytest.raises(OSError):
        os.fstat(seen[0])
    if path.exists():  # A filesystem without a stable ID may retain partial data.
        assert path.read_bytes() and len(path.read_bytes()) == 3
        path.unlink()
    with FileLock(path, timeout=0):
        assert path.exists()


def test_verbose_acquisition_failure_releases_lock(path, monkeypatch):
    def fail(message):
        raise BrokenPipeError("output closed")

    monkeypatch.setattr(core, "print", fail, raising=False)
    with pytest.raises(BrokenPipeError, match="output closed"):
        with FileLock(path, verbose=True):
            pytest.fail("entered the critical section despite output failure")
    with FileLock(path, timeout=0, max_lock_age=None):
        assert path.exists()


def test_verify_failure_preserves_changed_data(path, monkeypatch):
    read = core._read_token
    def replace(p):
        path.write_bytes(b"successor")
        return read(p)
    monkeypatch.setattr(core, "_read_token", replace)
    with pytest.raises(OSError, match="changed"):
        acquire(path)
    assert path.read_bytes() == b"successor"


def test_release_read_denied(path, monkeypatch):
    fd = acquire(path)
    token = path.read_bytes()
    def deny(p):
        raise PermissionError("test")
    monkeypatch.setattr(core, "_read_token", deny)
    with pytest.raises(RuntimeError) as err:
        release(path, fd)
    assert isinstance(err.value.__cause__, PermissionError)
    assert path.read_bytes() == token
    with pytest.raises(OSError):
        os.fstat(fd)


def test_second_release_rejected(path):
    fd = acquire(path)
    release(path, fd)
    with pytest.raises(RuntimeError):
        release(path, fd)


def test_crashed_process(path):
    code = """
import os, sys
from LockFileSemaphore import begin_semaphore_ops
fd = begin_semaphore_ops(sys.argv[1])
os._exit(17)
"""
    assert subprocess.run([sys.executable, "-I", "-c", code, str(path)], timeout=15).returncode == 17
    abandoned = path.read_bytes()
    assert len(abandoned) == 32
    with pytest.raises(TimeoutError):
        acquire(path, timeout=0)
    old(path, abandoned)
    with FileLock(path, timeout=0):
        assert path.read_bytes() != abandoned


def _writer(path, barrier, counter, guard):
    barrier.wait(timeout=20)
    for _ in range(10):
        with FileLock(path, timeout=15, retry_interval=0.005):
            # A second independent exclusive file detects overlapping owners.
            with guard.open("xb"):
                value = int(counter.read_text())
                time.sleep(0.003)
                counter.write_text(str(value + 1))
            guard.unlink()


def test_four_processes_serialize_40_updates(path):
    import multiprocessing
    ctx = multiprocessing.get_context("spawn")
    counter = path.with_suffix(".txt")
    guard = path.with_suffix(".guard")
    counter.write_text("0")
    barrier = ctx.Barrier(4)
    workers = [ctx.Process(target=_writer, args=(path, barrier, counter, guard))
               for _ in range(4)]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(40)
            assert worker.exitcode == 0
        assert counter.read_text() == "40"
        assert not guard.exists() and not path.exists()
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
