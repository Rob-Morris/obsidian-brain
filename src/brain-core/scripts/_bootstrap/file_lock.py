"""Cross-platform file locking helpers."""

from __future__ import annotations

import contextlib
import errno
import os
from pathlib import Path
import stat
import sys
import time
from typing import Iterator

from .owned_paths import (
    UnsafeFilesystemLayoutError,
    owned_directory,
    owned_file,
    validate_owned_record,
)


class MutationLockError(RuntimeError):
    """A vault mutation lock could not be acquired safely."""


def mutation_lock_error_message(exc: MutationLockError) -> str:
    """Return the consistent actionable message for public mutation surfaces."""
    return f"Vault is busy; retry the mutation. {exc}"


def public_mutation_error_message(exc: BaseException) -> str:
    """Format an expected public mutation failure, including lock guidance."""
    if isinstance(exc, MutationLockError):
        return mutation_lock_error_message(exc)
    return str(exc)


@contextlib.contextmanager
def exclusive_file_lock(
    lock_path: str | Path,
    *,
    timeout: float | None = None,
    follow_symlinks: bool = True,
    create_parent: bool = True,
    single_link: bool = False,
    expected_uid: int | None = None,
    create: bool = True,
) -> Iterator[None]:
    """Hold an exclusive file lock on ``lock_path`` for this process.

    Generic locks preserve the historical blocking behaviour. Callers that
    need a bounded wait pass ``timeout`` explicitly; acquisition failures then
    raise ``MutationLockError`` with the lock path and holder details where
    available. Set create_parent=False for owner-lifetime directories that
    must never be recreated after their owner removes them. create=False also
    refuses a missing endpoint. expected_uid pins the opened lock to that UID and
    private permissions before any chmod/lock. Defaults retain generic behaviour.
    """
    if expected_uid is not None and (type(expected_uid) is not int or expected_uid < 0):
        raise ValueError("Expected private lock owner must be a nonnegative UID.")
    path = Path(lock_path)
    if create_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | (os.O_CREAT if create else 0)
    if not follow_symlinks:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        if single_link and exc.errno == errno.ELOOP:
            raise UnsafeFilesystemLayoutError(".brain/local/mutation.lock") from None
        raise
    try:
        opened = os.fstat(descriptor)
        # A root administrative owner may lock a non-root service's private
        # endpoint; check the ACTUAL descriptor before chmod or taking the lock.
        if expected_uid is not None and (opened.st_uid != expected_uid or opened.st_mode & 0o077):
            raise MutationLockError("Private lock owner or permissions changed.")
        if single_link:
            validate_owned_record(
                opened, ".brain/local/mutation.lock", single_link=True
            )
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(f"lock endpoint is not a regular file: {path}")
        if not follow_symlinks:
            endpoint = os.stat(path, follow_symlinks=False)
            if (
                not stat.S_ISREG(endpoint.st_mode)
                or (endpoint.st_dev, endpoint.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise OSError(f"refusing symlinked lock endpoint: {path}")
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        lock = os.fdopen(descriptor, "r+b")
        descriptor = -1
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        raise

    with lock:
        if sys.platform == "win32":
            # Preserve an existing lock byte; msvcrt.locking cannot lock an
            # empty byte range, so initialise one byte on first use.
            if lock.seek(0, os.SEEK_END) == 0:
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            import msvcrt

            nonblocking_mode = getattr(msvcrt, "LK_NBLCK", None)
            if timeout is None or nonblocking_mode is None:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
                except OSError as exc:
                    raise MutationLockError(
                        f"could not acquire exclusive lock on {path}"
                    ) from exc
            else:
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        msvcrt.locking(lock.fileno(), nonblocking_mode, 1)
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EDEADLK):
                            raise MutationLockError(
                                f"could not acquire exclusive lock on {path}: {exc}"
                            ) from exc
                        if time.monotonic() >= deadline:
                            raise MutationLockError(
                                f"timed out after {timeout:g}s acquiring exclusive lock on {path}"
                            )
                        time.sleep(0.05)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            return

        import fcntl

        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                mode = (
                    fcntl.LOCK_EX
                    if deadline is None
                    else fcntl.LOCK_EX | fcntl.LOCK_NB
                )
                fcntl.flock(lock.fileno(), mode)
                break
            except BlockingIOError as exc:
                if deadline is not None and time.monotonic() >= deadline:
                    lock.seek(0)
                    owner = (
                        lock.read().decode("utf-8", "replace").strip()
                        or "unknown owner"
                    )
                    raise MutationLockError(
                        f"timed out after {timeout:g}s acquiring exclusive lock on {path} "
                        f"({owner})"
                    ) from exc
                time.sleep(0.05)
            except OSError as exc:
                raise MutationLockError(
                    f"could not acquire exclusive lock on {path}"
                ) from exc
        try:
            lock.seek(0)
            lock.truncate()
            lock.write(f"pid={os.getpid()} acquired={time.time():.3f}\n".encode())
            lock.flush()
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def vault_mutation_lock(
    vault_root: str | Path, *, timeout: float = 30.0, create_parent: bool = True
) -> contextlib.AbstractContextManager[None]:
    """Return the shared cross-process mutation lock for one vault or workspace folder.

    ``create_parent=False`` refuses with ``FileNotFoundError`` rather than
    recreating a ``.brain/local`` directory that has gone.
    """
    root = Path(vault_root).resolve()
    owned_directory(root, ".brain/local", create=create_parent)
    path = owned_file(
        root, ".brain/local/mutation.lock", missing_ok=True, single_link=True
    )
    with exclusive_file_lock(
        path, timeout=timeout, create_parent=False,
        follow_symlinks=False, single_link=True,
    ):
        yield
