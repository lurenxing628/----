"""Pure encoded-byte LRU and bounded global snapshot slots for versioned workbench reads."""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ContextManager,
    Dict,
    Generic,
    Hashable,
    NamedTuple,
    Optional,
    Protocol,
    Tuple,
    TypeVar,
    Union,
    runtime_checkable,
)
from typing import OrderedDict as OrderedDictType

from flask import Flask

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.strict_json import canonical_json
from web.runtime_host import REQUEST_LIFECYCLE_EXTENSION

if TYPE_CHECKING:
    from web.bootstrap.workbench_request_lifecycle_state import WorkbenchRequestLifecycle
    from web.routes.workbench.read_budget import ReadBudget

DEFAULT_MAX_BYTES = 96 * 1024 * 1024
DEFAULT_MAX_ENTRY_BYTES = 24 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 2048
DEFAULT_MAX_SNAPSHOT_SLOTS = 24

_CACHE_EXTENSION = "aps_workbench_read_cache"
_MOUNT_LOCK = threading.Lock()
_MISSING = object()
_CACHED_VALUE_TOKEN = object()

_STORAGE_ENCODED_BYTES = "encoded_bytes"
_STORAGE_STRUCTURED_SNAPSHOT = "structured_snapshot"
_STORAGE_WAVE_ONLY = "wave_only"

_CtxT = TypeVar("_CtxT")
_LoadedT = TypeVar("_LoadedT")
_RawT = TypeVar("_RawT")
_ValT = TypeVar("_ValT")


@runtime_checkable
class EncodedBytesPayload(Protocol):
    """Frozen pre-encoded byte envelope that reports its exact O(1) encoded byte length."""

    def encoded_byte_count(self) -> int: ...


def _encoded_payload_byte_count(payload: Any) -> int:
    if type(payload) is bytes:
        return len(payload)
    if isinstance(payload, EncodedBytesPayload):
        envelope: EncodedBytesPayload = payload
        count = envelope.encoded_byte_count()
        if type(count) is not int or count < 0:
            raise TypeError(f"encoded_byte_count() must return a non-negative int, got {count!r}")
        return count
    raise TypeError(f"CachedValue.encoded_bytes requires bytes or EncodedBytesPayload, got {type(payload).__name__}")


def _bounded_key_byte_count(value: Any, *, limit: int) -> int:
    """Compute a lightweight bounded byte length for cache keys / run_defaults tuples without object-graph reflection."""
    if value is None or isinstance(value, (bool, int)):
        return 8
    if type(value) is bytes:
        return len(value)
    if type(value) is str:
        return len(value.encode("utf-8"))
    if type(value) is tuple:
        total = 16
        if total > limit:
            return limit + 1
        for item in value:
            total += _bounded_key_byte_count(item, limit=limit - total)
            if total > limit:
                return limit + 1
        return total
    return 32


@dataclass(frozen=True)
class CachedValue(Generic[_ValT]):
    """Typed cache residency descriptor. Construct only via ``encoded_bytes``, ``structured_snapshot``, or ``wave_only``."""

    payload: _ValT
    storage: str
    store_key: Optional[Hashable] = None
    run_defaults: Optional[Tuple[Optional[str], ...]] = None
    version_key: Optional[Hashable] = None
    _encoded_bytes: Optional[int] = field(default=None, repr=False, compare=False)
    _token: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._token is not _CACHED_VALUE_TOKEN:
            raise TypeError(
                "CachedValue cannot be instantiated directly; use CachedValue.encoded_bytes(), "
                "CachedValue.structured_snapshot(), or CachedValue.wave_only()."
            )

    @classmethod
    def encoded_bytes(
        cls,
        payload: _ValT,
        *,
        store_key: Optional[Hashable] = None,
        run_defaults: Optional[Tuple[Optional[str], ...]] = None,
        version_key: Optional[Hashable] = None,
    ) -> CachedValue[_ValT]:
        """Store pre-encoded ``bytes`` or ``EncodedBytesPayload`` in the pure byte-budgeted LRU."""
        byte_count = _encoded_payload_byte_count(payload)
        return cls(
            payload=payload,
            storage=_STORAGE_ENCODED_BYTES,
            store_key=store_key,
            run_defaults=run_defaults,
            version_key=version_key,
            _encoded_bytes=byte_count,
            _token=_CACHED_VALUE_TOKEN,
        )

    @classmethod
    def structured_snapshot(
        cls,
        payload: _ValT,
        *,
        run_defaults: Optional[Tuple[Optional[str], ...]] = None,
        version_key: Optional[Hashable] = None,
    ) -> CachedValue[_ValT]:
        """Store an immutable typed read-model snapshot in the global bounded snapshot slots (no byte estimation)."""
        if isinstance(payload, (dict, list, set)):
            raise TypeError(
                f"CachedValue.structured_snapshot requires an immutable typed snapshot, got bare {type(payload).__name__}"
            )
        return cls(
            payload=payload,
            storage=_STORAGE_STRUCTURED_SNAPSHOT,
            run_defaults=run_defaults,
            version_key=version_key,
            _token=_CACHED_VALUE_TOKEN,
        )

    @classmethod
    def wave_only(cls, payload: _ValT) -> CachedValue[_ValT]:
        """Return only to the current caller; never stored in the byte pool or snapshot slots."""
        return cls(
            payload=payload,
            storage=_STORAGE_WAVE_ONLY,
            _token=_CACHED_VALUE_TOKEN,
        )


@dataclass(frozen=True)
class CachedRejection:
    """Immutable deterministic business rejection stored on a cached snapshot entry without retaining tracebacks."""

    code: str
    message: str
    status: int
    fields: Tuple[str, ...] = ()
    conflicts_json: Optional[str] = None
    row_number: Optional[int] = None

    @classmethod
    def from_exception(cls, exc: WorkbenchCommandRejected) -> CachedRejection:
        conflicts_json = canonical_json(exc.conflicts) if exc.conflicts else None
        return cls(
            code=exc.code,
            message=str(exc),
            status=exc.status,
            fields=tuple(exc.fields),
            conflicts_json=conflicts_json,
            row_number=exc.row_number,
        )

    def to_exception(self) -> WorkbenchCommandRejected:
        conflicts = json.loads(self.conflicts_json) if self.conflicts_json is not None else None
        return WorkbenchCommandRejected(
            self.code,
            self.message,
            self.status,
            fields=self.fields,
            conflicts=conflicts,
            row_number=self.row_number,
        )


class _CacheItem(NamedTuple):
    payload: Any
    size_bytes: int
    version_key: Optional[Hashable] = None


class _SnapshotItem(NamedTuple):
    payload: Any
    version_key: Optional[Hashable] = None


class _PreparedStore(NamedTuple):
    storage: str
    key: Hashable
    item: Union[_CacheItem, _SnapshotItem]
    run_defaults: Optional[Tuple[Optional[str], ...]] = None


class WorkbenchReadCache:
    """Pure encoded-byte LRU and bounded global structured snapshot slots for versioned workbench reads."""

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_snapshot_slots: int = DEFAULT_MAX_SNAPSHOT_SLOTS,
    ) -> None:
        self._max_bytes = max_bytes
        self._max_entry_bytes = max_entry_bytes
        self._max_entries = max_entries
        self._max_snapshot_slots = max_snapshot_slots
        self._lock = threading.RLock()
        self._entries: OrderedDictType[Hashable, _CacheItem] = OrderedDict()
        self._snapshots: OrderedDictType[Hashable, _SnapshotItem] = OrderedDict()
        self._run_defaults: Dict[Hashable, Tuple[Optional[str], ...]] = {}
        self._version_entry_counts: Dict[Hashable, int] = {}
        self._total_bytes = 0
        self._sealed = False

    def get_run_defaults(self, version_key: Hashable) -> Optional[Tuple[Optional[str], ...]]:
        with self._lock:
            return self._run_defaults.get(version_key)

    def _retain_version_locked(
        self,
        version_key: Optional[Hashable],
        run_defaults: Optional[Tuple[Optional[str], ...]],
    ) -> None:
        if version_key is None:
            return
        self._version_entry_counts[version_key] = self._version_entry_counts.get(version_key, 0) + 1
        if run_defaults is not None:
            self._run_defaults[version_key] = run_defaults

    def _release_version_locked(self, version_key: Optional[Hashable]) -> None:
        if version_key is None:
            return
        remaining = self._version_entry_counts[version_key] - 1
        if remaining <= 0:
            del self._version_entry_counts[version_key]
            self._run_defaults.pop(version_key, None)
        else:
            self._version_entry_counts[version_key] = remaining

    def clear(self) -> None:
        """Clear all byte-pool entries and structured snapshot slots without sealing."""
        with self._lock:
            self._entries.clear()
            self._snapshots.clear()
            self._run_defaults.clear()
            self._version_entry_counts.clear()
            self._total_bytes = 0

    def seal_and_clear(self) -> None:
        """Permanently seal against future backfills and drop all cached entries on lifecycle drain."""
        with self._lock:
            self._sealed = True
            self.clear()

    def get_cached(self, key: Hashable) -> Optional[Any]:
        """Return an already-resident byte-pool or snapshot-slot payload without acquiring a read slot, or None on miss."""
        with self._lock:
            hit = self._get_lru_locked(key)
            return None if hit is _MISSING else hit

    def put_encoded_bytes(
        self,
        key: Hashable,
        payload: Any,
    ) -> bool:
        """Store a pre-encoded ``bytes`` or ``EncodedBytesPayload`` entry directly in the byte pool."""
        entry = CachedValue.encoded_bytes(payload)
        prepared = self._prepare_entry(key, entry)
        if prepared is None:
            return False
        with self._lock:
            if self._sealed:
                return False
            self._put_prepared_locked(prepared)
            return True

    def _get_lru_locked(
        self,
        key: Hashable,
        *,
        accept_hit: Optional[Callable[[Any], bool]] = None,
    ) -> Any:
        item = self._entries.get(key)
        if item is not None:
            if accept_hit is not None and not accept_hit(item.payload):
                return _MISSING
            self._entries.move_to_end(key)
            return item.payload
        snap = self._snapshots.get(key)
        if snap is not None:
            if accept_hit is not None and not accept_hit(snap.payload):
                return _MISSING
            self._snapshots.move_to_end(key)
            return snap.payload
        return _MISSING

    def _prepare_entry(self, key: Hashable, entry: CachedValue[Any]) -> Optional[_PreparedStore]:
        if self._sealed or entry.storage == _STORAGE_WAVE_ONLY:
            return None
        if entry.storage == _STORAGE_STRUCTURED_SNAPSHOT:
            if self._max_snapshot_slots <= 0:
                return None
            return _PreparedStore(
                storage=_STORAGE_STRUCTURED_SNAPSHOT,
                key=key,
                item=_SnapshotItem(entry.payload, entry.version_key),
                run_defaults=entry.run_defaults,
            )
        if self._max_entries <= 0:
            return None
        limit = min(self._max_entry_bytes, self._max_bytes)
        assert entry._encoded_bytes is not None
        payload_bytes = entry._encoded_bytes
        if payload_bytes > limit:
            return None
        size_bytes = payload_bytes + _bounded_key_byte_count(key, limit=limit - payload_bytes)
        if entry.run_defaults is not None and size_bytes <= limit:
            size_bytes += _bounded_key_byte_count(entry.run_defaults, limit=limit - size_bytes)
        if size_bytes > limit:
            return None
        return _PreparedStore(
            storage=_STORAGE_ENCODED_BYTES,
            key=key,
            item=_CacheItem(entry.payload, size_bytes, entry.version_key),
            run_defaults=entry.run_defaults,
        )

    def _put_prepared_locked(self, prepared: _PreparedStore) -> None:
        if self._sealed:
            return
        key = prepared.key
        item = prepared.item
        self._retain_version_locked(item.version_key, prepared.run_defaults)

        existing_byte = self._entries.pop(key, None)
        if existing_byte is not None:
            self._total_bytes -= existing_byte.size_bytes
            self._release_version_locked(existing_byte.version_key)
        existing_snap = self._snapshots.pop(key, None)
        if existing_snap is not None:
            self._release_version_locked(existing_snap.version_key)

        if prepared.storage == _STORAGE_STRUCTURED_SNAPSHOT:
            assert isinstance(item, _SnapshotItem)
            while len(self._snapshots) >= self._max_snapshot_slots:
                _, evicted_snap = self._snapshots.popitem(last=False)
                self._release_version_locked(evicted_snap.version_key)
            self._snapshots[key] = item
            return

        assert isinstance(item, _CacheItem)
        while self._entries and (
            self._total_bytes + item.size_bytes > self._max_bytes or len(self._entries) >= self._max_entries
        ):
            _, evicted_byte = self._entries.popitem(last=False)
            self._total_bytes -= evicted_byte.size_bytes
            self._release_version_locked(evicted_byte.version_key)
        self._entries[key] = item
        self._total_bytes += item.size_bytes

    def get_or_compute(
        self,
        probe_key: Hashable,
        *,
        slot_budget: ReadBudget,
        open_snapshot: Callable[[], ContextManager[_CtxT]],
        read_actual_key: Callable[[_CtxT], Hashable],
        load: Callable[[_CtxT], _LoadedT],
        project: Callable[[_LoadedT], _RawT],
        encode: Callable[[_RawT], CachedValue[_ValT]],
        accept_hit: Optional[Callable[[_ValT], bool]] = None,
    ) -> _ValT:
        """``load`` reads and materializes its facts inside ``open_snapshot()``; ``project`` turns them into the
        response with the snapshot closed but the read slot held; ``encode`` runs after the slot is released."""
        with self._lock:
            hit = self._get_lru_locked(probe_key, accept_hit=accept_hit)
            if hit is not _MISSING:
                return hit

        with slot_budget.slot():
            with open_snapshot() as ctx:
                actual_key = read_actual_key(ctx)
                if actual_key != probe_key:
                    with self._lock:
                        hit = self._get_lru_locked(actual_key, accept_hit=accept_hit)
                        if hit is not _MISSING:
                            return hit
                loaded = load(ctx)
            raw_result = project(loaded)
            del loaded

        cached = encode(raw_result)
        del raw_result
        resolved_store_key = actual_key if cached.store_key is None else cached.store_key
        prepared_store = self._prepare_entry(resolved_store_key, cached)
        if prepared_store is not None:
            with self._lock:
                self._put_prepared_locked(prepared_store)
        return cached.payload


class OfficialVersionDeliveryCache:
    """Version-scoped byte-pool adapter for ``("official_version_delivery", version)`` without nested read slots."""

    __slots__ = ("_cache",)

    def __init__(self, cache: WorkbenchReadCache) -> None:
        self._cache = cache

    def get_official_delivery(self, version: int) -> Optional[bytes]:
        return self._cache.get_cached(("official_version_delivery", int(version)))

    def put_official_delivery(self, version: int, data: bytes) -> None:
        self._cache.put_encoded_bytes(("official_version_delivery", int(version)), data)


class TrialHistoryEntryCache:
    """Byte-pool adapter for immutable trial-history metric entries; zero core->web import, zero snapshot slots."""

    __slots__ = ("_cache",)

    def __init__(self, cache: WorkbenchReadCache) -> None:
        self._cache = cache

    def get_trial_entry(self, key: Hashable) -> Optional[bytes]:
        return self._cache.get_cached(key)

    def put_trial_entry(self, key: Hashable, data: bytes) -> None:
        self._cache.put_encoded_bytes(key, data)


def get_read_cache(app: Flask) -> WorkbenchReadCache:
    """Return the app's single ``WorkbenchReadCache``, wiring lifecycle drain sealing once."""
    cache = app.extensions.get(_CACHE_EXTENSION)
    if cache is not None:
        return cache
    created = False
    with _MOUNT_LOCK:
        cache = app.extensions.get(_CACHE_EXTENSION)
        if cache is None:
            cache = WorkbenchReadCache()
            app.extensions[_CACHE_EXTENSION] = cache
            created = True
    if created:
        gate: Optional[WorkbenchRequestLifecycle] = app.extensions.get(REQUEST_LIFECYCLE_EXTENSION)
        if gate is not None:
            gate.register_drain_hook(cache.seal_and_clear)
    return cache
