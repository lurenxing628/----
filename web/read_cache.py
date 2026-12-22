"""Versioned immutable Singleflight + pure encoded-byte LRU + bounded global snapshot slots for workbench reads."""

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
    List,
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

from core.errors import AppError, BusinessError, ValidationError
from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.strict_json import canonical_json
from web.runtime_host import REQUEST_LIFECYCLE_EXTENSION

if TYPE_CHECKING:
    from web.bootstrap.workbench_request_lifecycle_state import WorkbenchRequestLifecycle
    from web.routes.workbench.read_budget import ReadBudget

DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_ENTRY_BYTES = 24 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 2048
DEFAULT_MAX_SNAPSHOT_SLOTS = 8

_CACHE_EXTENSION = "aps_workbench_read_cache"
_MOUNT_LOCK = threading.Lock()
_MISSING = object()
_CACHED_VALUE_TOKEN = object()
_SUPERSEDED_MESSAGE = "筛选条件已更新，前一次读取已取消。"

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
            raise TypeError(
                f"encoded_byte_count() must return a non-negative int, got {count!r}"
            )
        return count
    raise TypeError(
        f"CachedValue.encoded_bytes requires bytes or EncodedBytesPayload, got {type(payload).__name__}"
    )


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


class PrivateRequestAbort(Exception):
    """Signal a request-private abort (e.g. stale snapshot token) without poisoning same-wave waiters: they retry under
    the binding the leader published and the key it read."""

    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self.exc = exc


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
        store_key: Optional[Hashable] = None,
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
            store_key=store_key,
            run_defaults=run_defaults,
            version_key=version_key,
            _token=_CACHED_VALUE_TOKEN,
        )

    @classmethod
    def wave_only(cls, payload: _ValT) -> CachedValue[_ValT]:
        """Share only across the current Singleflight wave; never stored in byte pool or snapshot slots."""
        return cls(
            payload=payload,
            storage=_STORAGE_WAVE_ONLY,
            _token=_CACHED_VALUE_TOKEN,
        )


@dataclass(frozen=True)
class CachedRejection:
    """Immutable deterministic business rejection shared only across the same Singleflight wave."""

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


def _make_error_factory(exc: BaseException) -> Callable[[], BaseException]:
    """Capture an immutable failure payload so every same-wave waiter raises a fresh exception without stacking tracebacks."""
    if isinstance(exc, WorkbenchCommandRejected):
        return CachedRejection.from_exception(exc).to_exception
    if isinstance(exc, ValidationError):
        message = exc.message
        field_name = exc.field
        return lambda: ValidationError(message, field=field_name)
    if isinstance(exc, BusinessError):
        code = exc.code
        message = exc.message
        return lambda: BusinessError(code=code, message=message)
    if isinstance(exc, AppError):
        code = exc.code
        message = exc.message
        return lambda: AppError(code=code, message=message)
    exc_type = type(exc)
    args = exc.args
    message = str(exc)

    def _build_generic() -> BaseException:
        try:
            return exc_type(*args)
        except TypeError:
            return RuntimeError(message)

    return _build_generic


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


class _Flight:
    __slots__ = ("event", "value", "error_factory", "aborted", "binding_fact", "actual_key")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: Any = None
        self.error_factory: Optional[Callable[[], BaseException]] = None
        self.aborted: bool = False
        self.binding_fact: Any = None
        self.actual_key: Optional[Hashable] = None


class WorkbenchReadCache:
    """Singleflight deduplication over a pure encoded-byte LRU and bounded global structured snapshot slots."""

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
        self._inflight: Dict[Hashable, _Flight] = {}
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
        *,
        version_key: Optional[Hashable] = None,
    ) -> bool:
        """Store a pre-encoded ``bytes`` or ``EncodedBytesPayload`` entry directly in the byte pool."""
        entry = CachedValue.encoded_bytes(payload, version_key=version_key)
        prepared = self._prepare_entry(key, entry)
        if prepared is None:
            return False
        with self._lock:
            if self._sealed:
                return False
            self._put_prepared_locked(prepared)
            return True

    def _get_lru_locked(self, key: Hashable) -> Any:
        item = self._entries.get(key)
        if item is not None:
            self._entries.move_to_end(key)
            return item.payload
        snap = self._snapshots.get(key)
        if snap is not None:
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
            self._total_bytes + item.size_bytes > self._max_bytes
            or len(self._entries) >= self._max_entries
        ):
            _, evicted_byte = self._entries.popitem(last=False)
            self._total_bytes -= evicted_byte.size_bytes
            self._release_version_locked(evicted_byte.version_key)
        self._entries[key] = item
        self._total_bytes += item.size_bytes

    def _finish_flights(
        self,
        claimed: List[Tuple[Hashable, _Flight]],
        *,
        value: Any = _MISSING,
        error_factory: Optional[Callable[[], BaseException]] = None,
        aborted: bool = False,
        binding_fact: Any = None,
        actual_key: Optional[Hashable] = None,
        prepared_store: Optional[_PreparedStore] = None,
    ) -> None:
        with self._lock:
            if prepared_store is not None:
                self._put_prepared_locked(prepared_store)
            for key, flight in claimed:
                flight.binding_fact = binding_fact
                flight.actual_key = actual_key
                if aborted:
                    flight.aborted = True
                elif value is not _MISSING:
                    flight.value = value
                else:
                    flight.error_factory = error_factory
                del self._inflight[key]
                flight.event.set()

    def get_or_compute(
        self,
        probe_key: Hashable,
        *,
        slot_budget: ReadBudget,
        open_snapshot: Callable[[], ContextManager[_CtxT]],
        read_actual_key: Callable[[_CtxT], Hashable],
        load: Callable[[_CtxT, Callable[[Any], Any]], _LoadedT],
        project: Callable[[_LoadedT], _RawT],
        encode: Callable[[_RawT], CachedValue[_ValT]],
        admit_binding: Optional[Callable[[Any], Any]] = None,
        lane: Optional[str] = None,
        lane_seq: Optional[int] = None,
    ) -> _ValT:
        """``load`` reads and materializes its facts inside ``open_snapshot()``; ``project`` turns them into the
        response with the snapshot closed but the read slot held; ``encode`` runs after the slot is released."""
        if lane:
            if lane_seq is None:
                effective_seq: Optional[int] = slot_budget.register_lane(lane)
            else:
                effective_seq = lane_seq
                if slot_budget.is_lane_superseded(lane, effective_seq):
                    raise WorkbenchCommandRejected("request_superseded", _SUPERSEDED_MESSAGE, 499)
        else:
            effective_seq = None
        while True:
            with self._lock:
                hit = self._get_lru_locked(probe_key)
                if hit is not _MISSING:
                    return hit
                existing = self._inflight.get(probe_key)
                if existing is None:
                    probe_flight = _Flight()
                    self._inflight[probe_key] = probe_flight
                    is_leader = True
                else:
                    probe_flight = existing
                    is_leader = False

            if not is_leader:
                probe_flight.event.wait()
                if admit_binding is not None and probe_flight.binding_fact is not None:
                    admit_binding(probe_flight.binding_fact)
                if probe_flight.aborted:
                    if lane and slot_budget.is_lane_superseded(lane, effective_seq):
                        raise WorkbenchCommandRejected("request_superseded", _SUPERSEDED_MESSAGE, 499)
                    if probe_flight.actual_key is not None:
                        probe_key = probe_flight.actual_key
                    continue
                if probe_flight.error_factory is not None:
                    raise probe_flight.error_factory()
                return probe_flight.value

            claimed: List[Tuple[Hashable, _Flight]] = [(probe_key, probe_flight)]
            actual_key: Hashable = probe_key
            wait_flight: Optional[_Flight] = None
            lru_hit: Any = _MISSING
            loaded: Any = _MISSING
            raw_result: Any = _MISSING
            published_binding: Any = None

            def publish_binding(fact: Any) -> Any:
                nonlocal published_binding
                published_binding = fact
                if admit_binding is None:
                    return None
                try:
                    return admit_binding(fact)
                except WorkbenchCommandRejected as exc:
                    raise PrivateRequestAbort(exc) from None

            try:
                slot_cm = slot_budget.slot(lane=lane, lane_seq=effective_seq) if lane else slot_budget.slot()
                try:
                    with slot_cm:
                        with open_snapshot() as ctx:
                            actual_key = read_actual_key(ctx)
                            if actual_key != probe_key:
                                with self._lock:
                                    hit = self._get_lru_locked(actual_key)
                                    if hit is not _MISSING:
                                        lru_hit = hit
                                    else:
                                        other = self._inflight.get(actual_key)
                                        if other is not None:
                                            wait_flight = other
                                        else:
                                            actual_flight = _Flight()
                                            self._inflight[actual_key] = actual_flight
                                            claimed.append((actual_key, actual_flight))
                            if lru_hit is _MISSING and wait_flight is None:
                                loaded = load(ctx, publish_binding)
                        if loaded is not _MISSING:
                            raw_result = project(loaded)
                            loaded = _MISSING
                except WorkbenchCommandRejected as exc:
                    if exc.code == "request_superseded":
                        raise PrivateRequestAbort(exc) from None
                    raise

                if lru_hit is not _MISSING:
                    self._finish_flights(claimed, value=lru_hit, actual_key=actual_key)
                    return lru_hit

                if wait_flight is not None:
                    wait_flight.event.wait()
                    next_key = wait_flight.actual_key if wait_flight.actual_key is not None else actual_key
                    if wait_flight.aborted:
                        self._finish_flights(
                            claimed,
                            aborted=True,
                            binding_fact=wait_flight.binding_fact,
                            actual_key=next_key,
                        )
                    elif wait_flight.error_factory is not None:
                        self._finish_flights(
                            claimed,
                            error_factory=wait_flight.error_factory,
                            binding_fact=wait_flight.binding_fact,
                            actual_key=wait_flight.actual_key,
                        )
                    else:
                        self._finish_flights(
                            claimed,
                            value=wait_flight.value,
                            binding_fact=wait_flight.binding_fact,
                            actual_key=wait_flight.actual_key,
                        )
                else:
                    cached = encode(raw_result)
                    raw_result = _MISSING
                    resolved_store_key = actual_key if cached.store_key is None else cached.store_key
                    prepared_store = self._prepare_entry(resolved_store_key, cached)
                    self._finish_flights(
                        claimed,
                        value=cached.payload,
                        binding_fact=published_binding,
                        actual_key=actual_key,
                        prepared_store=prepared_store,
                    )
                    return cached.payload
            except PrivateRequestAbort as abort:
                self._finish_flights(
                    claimed,
                    aborted=True,
                    binding_fact=published_binding,
                    actual_key=actual_key,
                )
                raise abort.exc from None
            except BaseException as exc:
                self._finish_flights(
                    claimed,
                    error_factory=_make_error_factory(exc),
                    binding_fact=published_binding,
                    actual_key=actual_key,
                )
                raise

            if admit_binding is not None and wait_flight.binding_fact is not None:
                admit_binding(wait_flight.binding_fact)
            if wait_flight.aborted:
                if lane and slot_budget.is_lane_superseded(lane, effective_seq):
                    raise WorkbenchCommandRejected("request_superseded", _SUPERSEDED_MESSAGE, 499)
                probe_key = wait_flight.actual_key if wait_flight.actual_key is not None else actual_key
                continue
            if wait_flight.error_factory is not None:
                raise wait_flight.error_factory()
            return wait_flight.value


class OfficialVersionDeliveryCache:
    """Version-scoped byte-pool adapter for ``("official_version_delivery", version)`` without nested read slots."""

    __slots__ = ("_cache",)

    def __init__(self, cache: WorkbenchReadCache) -> None:
        self._cache = cache

    def get_official_delivery(self, version: int) -> Optional[bytes]:
        return self._cache.get_cached(("official_version_delivery", int(version)))

    def put_official_delivery(self, version: int, data: bytes) -> None:
        self._cache.put_encoded_bytes(("official_version_delivery", int(version)), data)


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
