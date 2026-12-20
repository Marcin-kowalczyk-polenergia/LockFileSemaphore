""" 
LockFileSemaphore - Robust File-Based Locking Mechanism (v3)

Provides cross-platform file-based locking for safely serializing access to shared resources.
Includes features like atomic lock acquisition, timeout handling, stale lock recovery, and verbose debugging.
Also supports context manager usage.

Usage Example:

    from LockFileSemaphore import begin_semaphore_ops, end_semaphore_ops, FileLock

    # Traditional usage
    lock_id = begin_semaphore_ops("/tmp/myresource.lock")
    try:
        # Critical section
        pass
    finally:
        end_semaphore_ops("/tmp/myresource.lock", lock_id)

    # Context manager usage
    with FileLock("/tmp/myresource.lock"):
        # Critical section
        pass
"""

import math
import os
import random
import sys
from uuid import uuid4
import time
from decimal import Decimal
from errno import EACCES, EEXIST
from numbers import Real
from pathlib import Path

# Keep the original value even if another writer edits the same file in place.
# A returned descriptor belongs to the acquiring process until release.
_owners: dict[tuple[int, int], bytes] = {}


def _read_token(path):
    with open(path, "rb") as stream:
        return stream.read(33)  # Reject extra bytes without reading a large file.


def _windows_access_denied(error):
    # Windows may report access denied, sharing violation, or lock violation.
    winerror = getattr(error, "winerror", None)
    if winerror is not None:
        return winerror in (5, 32, 33)
    # The Windows C runtime can report a sharing denial with errno alone.
    return sys.platform == "win32" and error.errno == EACCES


def _recognized(data):
    # 3.0.2 used an empty file. Never reclaim arbitrary nonempty content.
    return not data or (len(data) == 32 and
                        all(c in b"0123456789abcdef" for c in data))


def _initialize(path, fd):
    written = 0
    token = b""
    try:
        token = uuid4().hex.encode("ascii")
        while written < len(token):
            count = os.write(fd, token[written:])
            if count <= 0:
                raise OSError("Incomplete lock token write")
            written += count
        if _read_token(path) != token:
            raise OSError("Lock changed during acquisition")
        _owners[os.getpid(), fd] = token
    except BaseException:
        # Windows may require closing before removal. If identity cannot
        # be established, leave the file for inspection instead of guessing.
        try:
            try:
                original = os.fstat(fd)
            finally:
                os.close(fd)
            if (original.st_ino and os.path.samestat(original, os.stat(path))
                    and _read_token(path) == token[:written]):
                os.remove(path)
        except OSError:
            pass
        raise


def ensure_directory_exists(path: str | Path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)

def _snapshot(path):
    stat = os.stat(path)
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns


def _expired(snapshot, max_age):
    return time.time_ns() - snapshot[2] > max_age * 1_000_000_000


def _finite_seconds(value, name):
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal)):
        raise TypeError(f"{name} must be a real number of seconds")
    try:
        seconds = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be representable as finite seconds") from exc
    if not math.isfinite(seconds):
        raise ValueError(f"{name} must be finite")
    if seconds == 0 and value != 0:
        raise ValueError(f"{name} is too small to represent in seconds")
    return seconds


def begin_semaphore_ops(
    path: str | Path,
    timeout: float = 30,
    retry_interval: float = 1,
    max_lock_age: float | None = 300,
    verbose: bool = False
):
    timeout = _finite_seconds(timeout, "timeout")
    retry_interval = _finite_seconds(retry_interval, "retry_interval")
    if retry_interval < 0:
        raise ValueError("retry_interval must be non-negative")

    path = str(path)
    ensure_directory_exists(path)
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_BINARY", 0)
    mode = 0o644
    deadline = time.monotonic() + timeout
    final_attempt = False
    denied = None
    denied_snapshot = None

    while True:
        try:
            lock_fd = os.open(path, flags, mode)
        except OSError as e:
            if e.errno != EEXIST and not (e.errno == EACCES and sys.platform == "win32"):
                raise
        else:
            _initialize(path, lock_fd)
            try:
                if verbose:
                    print(f"Lock acquired: {path}")
                return lock_fd
            except BaseException:
                # The caller never received the descriptor and cannot release it.
                end_semaphore_ops(path, lock_fd)
                raise

        if final_attempt or (timeout > 0 and time.monotonic() >= deadline):
            break

        if max_lock_age is not None:
            before = None
            try:
                before = _snapshot(path)
                if before != denied_snapshot:
                    denied = None
                if _expired(before, max_lock_age):
                    previous_token = _read_token(path)
                    # Spread out competing cleaners. Never delay a nonblocking call.
                    if timeout > 0:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        time.sleep(min(random.uniform(0.025, 1.0), remaining))
                    current = _snapshot(path)
                    # stat and unlink are separate operations. This is best effort.
                    if (current != before or not _expired(current, max_lock_age)
                            or not _recognized(previous_token)
                            or _read_token(path) != previous_token):
                        denied = None
                    elif timeout > 0 and time.monotonic() >= deadline:
                        final_attempt = True
                        continue
                    else:
                        try:
                            os.remove(path)
                        except PermissionError as exc:
                            denied, denied_snapshot = exc, current
                            if verbose:
                                print(f"Permission denied removing stale lock: {path}")
                        else:
                            if verbose:
                                print(f"Removed stale lock: {path}")
                            denied = None
                            final_attempt = time.monotonic() >= deadline
                            continue
                else:
                    denied = None
            except PermissionError as exc:
                if not _windows_access_denied(exc):
                    raise
                denied, denied_snapshot = exc, before
            except FileNotFoundError:
                # The owner or a competing cleaner already removed the file.
                denied = None
                final_attempt = time.monotonic() >= deadline
                continue

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(retry_interval, remaining))

    if denied is not None:
        raise denied
    raise TimeoutError(f"Timeout while waiting for lock: {path}")


def end_semaphore_ops(path: str | Path, LockID: int, verbose: bool = False):
    path = str(path)
    token = _owners.pop((os.getpid(), LockID), None)
    if token is None:
        raise RuntimeError(f"No active lock for this process and descriptor: {path}")
    try:
        # Close before unlinking, including on Windows. Compare the original
        # token with the current path as late as possible.
        os.close(LockID)
        deadline = time.monotonic() + 1.0
        while True:
            try:
                if _read_token(path) != token:
                    if verbose:
                        print(f"Lock ownership changed, leaving file intact: {path}")
                    return
                os.remove(path)
                break
            except FileNotFoundError:
                if verbose:
                    print(f"Lock file already removed: {path}")
                return
            except PermissionError as exc:
                remaining = deadline - time.monotonic()
                if not _windows_access_denied(exc) or remaining <= 0:
                    raise
                time.sleep(min(random.uniform(0.025, 0.100), remaining))
        if verbose:
            print(f"Lock released: {path}")
    except OSError as e:
        raise RuntimeError(f"Failed to release lock: {path}") from e


class FileLock:
    """
    Context manager for file-based locking.

    Usage:
        with FileLock("/path/to/lockfile"):
            # critical section
            pass
    """
    def __init__(self, path: str | Path, timeout: float = 30, retry_interval: float = 1, max_lock_age: float | None = 300, verbose: bool = False):
        self.path = str(path)
        self.timeout = timeout
        self.retry_interval = retry_interval
        self.max_lock_age = max_lock_age
        self.verbose = verbose
        self.lock_id = None

    def __enter__(self):
        self.lock_id = begin_semaphore_ops(
            self.path,
            timeout=self.timeout,
            retry_interval=self.retry_interval,
            max_lock_age=self.max_lock_age,
            verbose=self.verbose
        )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.lock_id is not None:
            fd, self.lock_id = self.lock_id, None
            end_semaphore_ops(self.path, fd, verbose=self.verbose)
