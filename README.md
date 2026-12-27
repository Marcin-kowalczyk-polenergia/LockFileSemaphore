# LockFileSemaphore

Coordinate Python processes that agree to use the same lock file. The lock is created with exclusive file creation (`O_CREAT | O_EXCL`) and removed on release. Requires Python 3.11 or later and uses only the standard library.

## Installation

```bash
python -m pip install LockFileSemaphore
```

Building from source requires setuptools 77.0.3 or later. The source
distribution includes the lock and ownership tests. The wheel and source
distribution both declare the MIT license using SPDX metadata.

## Upgrading from 3.0.2

**The default stale age increases from 60 to 300 seconds** for both `FileLock` and `begin_semaphore_ops`. A waiting process can still give up after 30 seconds. To retain the previous age threshold, explicitly pass `max_lock_age=60` to every participating caller.

Timeouts use a monotonic clock. The final sleep is capped to the remaining wait. A permission denial while deleting an expired lock is retried within the wait budget. A persistent denial raises `PermissionError` on a failed cleanup at expiry. On Windows, access or sharing denials while inspecting a lock for stale recovery also use the remaining timeout. During release, the first attempt is immediate. After a Windows access or sharing denial, retries wait a random 25–100 ms, capped to the time remaining in a one-second release budget. Each retry checks the ownership token again. If release still fails, the descriptor is closed and the caller receives a `RuntimeError` with the filesystem error as its cause. Other filesystem errors can propagate. A blocked filesystem operation can outlast the timeout.

## Ownership in 3.1.0

Each successful acquisition writes a new 32-byte lowercase UUID token to the dedicated lock file. The API still returns an integer descriptor. Release it exactly once in the same process, using the original path. Do not close or reuse it yourself. Keep the path stable throughout the operation.

The acquiring process remembers the original token. On release, a missing path is harmless and a different token is left untouched. Use `verbose=True` to see these events. A read or deletion error during release raises `RuntimeError`. Readers need permission to read the lock file and the creator needs read/write access. No workbook contents or permissions are changed by the library.

Empty locks from 3.0.2 remain eligible for age-based cleanup. Unexpected nonempty contents, including partial tokens left by a crash, are left in place for manual inspection. Confirm all writers have stopped before removing them. Upgrade cooperating processes together, since older releases ignore the token.

## Stale recovery in 3.1.0

A contender that finds an expired lock waits a random 25–1000 ms per cleanup attempt, capped by its remaining wait. It then compares the device, file ID, modification timestamp and token with the earlier observation and rechecks the age. If the file changed, it skips deletion on that attempt. If the file disappeared, it retries exclusive creation. Ordinary acquisition and fresh locks incur no random delay.

A positive timeout can expire before cleanup finishes. In that case the caller leaves the lock in place. With `timeout=0`, the caller skips the delay but still checks the file twice and can reclaim an expired lock. To probe without removing old locks, also set `max_lock_age=None`.

This reduces simultaneous cleanup attempts. A file can still be replaced between the last check and deletion, and some filesystems provide limited identity or timestamp information.

## Context manager

```python
from LockFileSemaphore import FileLock

with FileLock("reports/report.xlsx.lock", timeout=30, retry_interval=1, max_lock_age=300):
    # Read, update and save the workbook inside this block.
    pass
```

Pass a dedicated lock path. **Never pass the workbook itself** as the lock path. Stale cleanup and release delete the file at that path.

## Explicit acquisition and release

```python
from LockFileSemaphore import begin_semaphore_ops, end_semaphore_ops

path = "reports/report.xlsx.lock"
lock_id = begin_semaphore_ops(path, max_lock_age=None)
try:
    # Perform the entire operation here.
    pass
finally:
    end_semaphore_ops(path, lock_id)
```

## Choosing a policy

Both `timeout` and `retry_interval` accept real numbers of seconds, including
`Decimal` and `Fraction`, that fit in a finite Python float. A finite negative
timeout still makes an immediate acquisition attempt. A retry interval of zero
is valid. Negative retry intervals, NaN and infinity raise `ValueError`.
Booleans, strings and other non-real inputs raise `TypeError`. Acquisition
validates these settings before creating the lock directory or file.

- `timeout` controls how long a caller waits for acquisition. A busy lock normally raises `TimeoutError` when the wait expires. Use zero for an immediate attempt.
- `retry_interval` controls the delay between attempts, in seconds.
- `max_lock_age` controls when the **waiting caller** may delete an existing lock. Age is measured from the file's modification time. The owner does not refresh it.
- `max_lock_age=None` disables stale cleanup for that caller. Use it consistently across all writers when a live operation must never be displaced based on age. After a crash, confirm the owner has stopped before manually removing an abandoned lock.

Choose one policy for all participants. An older client can still remove a lock after 60 seconds. A caller that times out does not automatically retry later.

## Shared drives and limits

All clients must address the same lock file on a filesystem that supports exclusive creation. Desktop Excel does not participate in this protocol. Clock differences, network interruptions and cached timestamps can affect recovery. Age alone cannot prove the owner has stopped. A slow writer can lose its lock and two contenders can race during stale cleanup. The token check and deletion are separate operations. A replacement in that final interval can still be removed. This library does not guarantee exclusive access during these events or recover interrupted workbook saves.
