"""Versioned immutable Singleflight + bounded-byte LRU cache for workbench reads."""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from dataclasses import dataclass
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
    Tuple,
    TypeVar,
)
from typing import OrderedDict as OrderedDictType

from flask import Flask

from core.errors import AppError, BusinessError, ValidationError
from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.strict_json import canonical_json
from web.read_cache_sizing import resident_size_bytes
from web.runtime_host import REQUEST_LIFECYCLE_EXTENSION

if TYPE_CHECKING:
    from web.bootstrap.workbench_request_lifecycle_state import WorkbenchRequestLifecycle
    from web.routes.workbench.read_budget import ReadBudget

DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_ENTRY_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 2048

_CACHE_EXTENSION = "aps_workbench_read_cache"
_MOUNT_LOCK = threading.Lock()
_MISSING = object()
_SUPERSEDED_MESSAGE = "筛选条件已更新，前一次读取已取消。"

_CtxT = TypeVar("_CtxT")
_LoadedT = TypeVar("_LoadedT")
_RawT = TypeVar("_RawT")
_ValT = TypeVar("_ValT")


class PrivateRequestAbort(Exception):
    """Signal a request-private abort (e.g. stale snapshot token) without poisoning same-wave waiters: they retry under
    the binding the leader published and the key it read."""

    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self.exc = exc


@dataclass(frozen=True)
class CachedValue(Generic[_ValT]):
    payload: _ValT
    allow_lru: bool = True
    store_key: Optional[Hashable] = None
    run_defaults: Optional[Tuple[Optional[str], ...]] = None
    version_key: Optional[Hashable] = None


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
        field = exc.field
        return lambda: ValidationError(message, field=field)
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


class _PreparedCacheEntry(NamedTuple):
    key: Hashable
    item: _CacheItem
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
    """Bounded-byte LRU with Singleflight deduplication and cross-version deadlock prevention."""

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> None:
        self._max_bytes = max_bytes
        self._max_entry_bytes = max_entry_bytes
        self._max_entries = max_entries
        self._lock = threading.RLock()
        self._entries: OrderedDictType[Hashable, _CacheItem] = OrderedDict()
        self._run_defaults: Dict[Hashable, Tuple[Optional[str], ...]] = {}
        self._version_entry_counts: Dict[Hashable, int] = {}
        self._inflight: Dict[Hashable, _Flight] = {}
        self._total_bytes = 0
        self._sealed = False

    def get_run_defaults(self, version_key: Hashable) -> Optional[Tuple[Optional[str], ...]]:
        with self._lock:
            return self._run_defaults.get(version_key)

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
        """Clear cached entries without sealing."""
        with self._lock:
            self._entries.clear()
            self._run_defaults.clear()
            self._version_entry_counts.clear()
            self._total_bytes = 0

    def seal_and_clear(self) -> None:
        """Permanently seal against future backfills and drop all cached entries on lifecycle drain."""
        with self._lock:
            self._sealed = True
            self.clear()

    def get_cached(self, key: Hashable) -> Optional[Any]:
        """Return an already-resident LRU payload without acquiring a read slot, or None on miss."""
        with self._lock:
            hit = self._get_lru_locked(key)
            return None if hit is _MISSING else hit

    def _get_lru_locked(self, key: Hashable) -> Any:
        item = self._entries.get(key)
        if item is None:
            return _MISSING
        self._entries.move_to_end(key)
        return item.payload

    def _prepare_lru_entry(self, key: Hashable, entry: CachedValue[Any]) -> Optional[_PreparedCacheEntry]:
        if self._sealed or not entry.allow_lru:
            return None
        limit = min(self._max_entry_bytes, self._max_bytes)
        shell = _CacheItem(entry.payload, 1, entry.version_key)
        roots: Tuple[Any, ...] = (key, shell, entry.run_defaults) if entry.run_defaults is not None else (key, shell)
        size_bytes = resident_size_bytes(*roots, limit=limit)
        if size_bytes > limit:
            return None
        return _PreparedCacheEntry(
            key=key,
            item=_CacheItem(entry.payload, size_bytes, entry.version_key),
            run_defaults=entry.run_defaults,
        )

    def _put_lru_locked(self, prepared: _PreparedCacheEntry) -> None:
        if self._sealed:
            return
        key = prepared.key
        item = prepared.item
        entry_total_bytes = item.size_bytes
        version_key = item.version_key
        if version_key is not None:
            self._version_entry_counts[version_key] = self._version_entry_counts.get(version_key, 0) + 1
            if prepared.run_defaults is not None:
                self._run_defaults[version_key] = prepared.run_defaults
        existing = self._entries.pop(key, None)
        if existing is not None:
            self._total_bytes -= existing.size_bytes
            self._release_version_locked(existing.version_key)
        while self._entries and (
            self._total_bytes + entry_total_bytes > self._max_bytes
            or len(self._entries) >= self._max_entries
        ):
            _, evicted = self._entries.popitem(last=False)
            self._total_bytes -= evicted.size_bytes
            self._release_version_locked(evicted.version_key)
        self._entries[key] = item
        self._total_bytes += entry_total_bytes

    def _finish_flights(
        self,
        claimed: List[Tuple[Hashable, _Flight]],
        *,
        value: Any = _MISSING,
        error_factory: Optional[Callable[[], BaseException]] = None,
        aborted: bool = False,
        binding_fact: Any = None,
        actual_key: Optional[Hashable] = None,
        prepared_store: Optional[_PreparedCacheEntry] = None,
    ) -> None:
        with self._lock:
            if prepared_store is not None:
                self._put_lru_locked(prepared_store)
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
        load: Callable[[_CtxT, Callable[[Any], None]], _LoadedT],
        project: Callable[[_LoadedT], _RawT],
        encode: Callable[[_RawT], CachedValue[_ValT]],
        admit_binding: Optional[Callable[[Any], None]] = None,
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

            def publish_binding(fact: Any) -> None:
                nonlocal published_binding
                published_binding = fact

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
                    resolved_store_key = actual_key if cached.store_key is None else cached.store_key
                    prepared_store = self._prepare_lru_entry(resolved_store_key, cached)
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
