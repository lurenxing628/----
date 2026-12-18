"""Read-only startup proof of the launcher's database lock ownership."""

import os

from web.runtime_host import normalize_runtime_db_path

from .launcher_lock_result import read_runtime_lock_result_from_path
from .launcher_paths import current_runtime_owner, db_scope_lock_path
from .launcher_processes import current_process_executable


class RunRuntimeOwnershipError(RuntimeError):
    pass


def _identity(payload):
    return tuple(str(payload[key]) for key in ("pid", "owner", "exe_path", "started_at", "db_path"))


def _read_owned(path, db_path):
    result = read_runtime_lock_result_from_path(path)
    if result.payload is None:
        raise RunRuntimeOwnershipError("runtime_lock_" + result.status + ": " + path)
    payload = result.payload
    if (payload["pid"] != os.getpid()
            or payload.get("owner") != current_runtime_owner()
            or normalize_runtime_db_path(payload.get("exe_path")) !=
            normalize_runtime_db_path(current_process_executable())
            or normalize_runtime_db_path(payload.get("db_path")) != db_path
            or not payload.get("started_at")):
        raise RunRuntimeOwnershipError("runtime_lock_owner_mismatch: " + path)
    return _identity(payload)


def verify_runtime_lock_ownership(db_path, runtime_lock):
    normalized_db = normalize_runtime_db_path(db_path)
    if _read_owned(runtime_lock["path"], normalized_db) != _identity(runtime_lock):
        raise RunRuntimeOwnershipError("runtime_lock_claim_mismatch")
    _read_owned(db_scope_lock_path(normalized_db), normalized_db)
    return normalized_db


class RunRuntimeLockProof:
    """Startup proof that both launcher lock files match this process's claim.

    The launcher acquires shell and DB locks separately, possibly across a clock
    second. Their started_at values need not match; each is verified once at
    startup. No path here acquires, removes, repairs, or releases a lock.
    """

    def __init__(self, db_path, runtime_lock):
        self.db_path = verify_runtime_lock_ownership(db_path, runtime_lock)
        self.claim = dict(runtime_lock)

    def matches(self, db_path, runtime_lock):
        return self.db_path == normalize_runtime_db_path(db_path) and runtime_lock == self.claim
