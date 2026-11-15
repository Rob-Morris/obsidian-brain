"""Serialize installed startup publication and exact selected connection removal.

This lock is local coordination, not remote authority or a running-client lock.
Startup holds it from full profile/credential admission through actual OPEN and
durable recovery publication, then releases before business calls/stdio service.
Removal holds it while observing/draining recorded owners and changing slots.
"""
from __future__ import annotations

from contextlib import contextmanager
import errno
import os

from . import private_files
from .connection_reference import ConnectionReference
from .file_lock import exclusive_file_lock


@contextmanager
def connection_lifecycle_lock(reference: ConnectionReference):
    """Use one create-once private lock in the selected installed UUID directory.

    No parent creation, permission repair, profile read or credential/network
    operation occurs here. Missing/redirected/replaced private layout refuses.
    """
    if not isinstance(reference, ConnectionReference):
        raise TypeError("Use an immutable installed connection reference.")
    directory = reference.private_directory
    private_files.validate_existing_dir(directory)
    identity = directory.stat(follow_symlinks=False)
    path = directory / ".lifecycle.lock"
    try:
        private_files.create_secret(path, b"")
    except private_files.PrivateFileError as error:
        if error.errno != errno.EEXIST:
            raise
    descriptor = private_files.open_private_file(path)
    try:
        if os.fstat(descriptor).st_nlink != 1:
            raise private_files.PrivateFileError(errno.EACCES, "Connection lifecycle lock is unavailable.")
    finally:
        os.close(descriptor)
    with exclusive_file_lock(path, timeout=10, follow_symlinks=False,
                             create_parent=False, single_link=True):
        private_files.validate_existing_dir(directory)
        current = directory.stat(follow_symlinks=False)
        if (identity.st_dev, identity.st_ino) != (current.st_dev, current.st_ino):
            raise private_files.PrivateFileError(errno.EACCES, "Connection lifecycle layout changed.")
        yield
