"""服务端不透明公开 token 登记表。

读取快照、写入口、预检结果、排产检查输入、导出与系统上下文、分页游标等短期绑定都登记在这里，
页面和 URL 上只出现不可逆的随机 token，绑定内容留在服务端。

【重要部署约束】登记表存放在 current_app.extensions（进程内存），并由模块级 _LOCK 保证
线程安全（生产 make_server(threaded=True) 为单进程多线程）。一旦改为多进程部署
（gunicorn/uwsgi 多 worker、多实例），A worker 颁发的 token 在 B worker 必然 miss，
各入口按自己的过期提示拒绝。届时必须改为共享存储（Redis/DB）或自带签名校验的 token，
不能沿用本进程内实现。

【签发参数】每个调用方显式给出 token 寿命（ttl_seconds）和绑定键（key），登记表不替调用方选寿命、
也不拿绑定内容充当键。group 是同批 token 共享的规范事实；不传时同一作用域的 token 共用一个无事实组。

【幂等签发,2026-07-19 盲区扫描 B09】同作用域、同一组共享事实下的同一绑定键在有效期内重复签发直接复用
已有 token,不重签、不延长 expires_at,从根上消除“同页面反复渲染/多标签页浏览”导致的
登记表膨胀,避免早先页面仍在使用的 token 被 5000 上限挤出而丢弃用户已填表单。
仅当已有 token 剩余寿命不足本次请求 TTL 的一半时才改签新 token,保证新渲染页面的保存
入口至少还有半个 TTL 可用;旧 token 仍按原 expires_at 存活,到期即拒,TTL 语义不放宽。

【精确查找】token 是签发时生成的不透明字符串，解析和删除都按原样精确查表：不 strip、不 str() 强转。首尾带空格或
不是字符串的读票在解析入口当场按过期拒绝，不会出现“查表放行、回显的却是另一串”的信封分裂。

【清理与上限】每个作用域的 token 按最近使用排在 OrderedDict 里（签发、复用、解析都挪到末尾），
到期时刻另记在惰性最小堆里：签发前只弹出已到期的堆顶，已删或到期时刻对不上的旧节点直接跳过，
堆里旧节点超过存活 token 两倍时整堆重建一次。复用命中不触发淘汰；只有真要登记新 token 且作用域已满时，
才淘汰最久未使用的一项。每次只登记一个 token，作用域内最多保留 _MAX_SCOPE_TOKENS 个 token。
"""

from __future__ import annotations

import heapq
import secrets
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional, Tuple

from flask import current_app

from core.errors import ValidationError

_EXTENSION_KEY = "aps_public_opaque_tokens"
_MAX_SCOPE_TOKENS = 5000
_TOKEN_BYTES = 24
PUBLIC_TOKEN_LENGTH = (_TOKEN_BYTES * 4) // 3
# 幂等复用门槛:已有 token 剩余寿命 >= 请求 TTL × 该比例时复用;不足则改签新 token,
# 避免新打开的页面拿到一个即将过期的旧入口(旧 token 不受影响,仍活到原 expires_at)。
_REUSE_MIN_REMAINING_RATIO = 0.5
# 进程级可重入锁：保护 registry 的读改写序列（issue/resolve/drop），消除 threaded=True 下的清理竞态。
# RLock 容忍同线程嵌套调用，不会自锁。
_LOCK = threading.RLock()


def _registry() -> Dict[str, Dict[str, Any]]:
    registry = current_app.extensions.get(_EXTENSION_KEY)
    if registry is None:
        registry = {}
        current_app.extensions[_EXTENSION_KEY] = registry
    return registry


def _scope_state(scope: str) -> Dict[str, Any]:
    """Scope owns tokens in least-recently-used order, a grouped reverse index and a lazy expiry heap.

    The reverse index maps shared facts → small key → token; each key points to its latest token.
    Superseded tokens keep their original expiry. _detach removes an empty index group together
    with its last key. Heap nodes are ``(expires_at, token)``; a dropped token leaves its node behind.
    Every caller names its scope with a module constant.
    """
    registry = _registry()
    state = registry.get(scope)
    if state is None:
        state = {"tokens": OrderedDict(), "by_value": {}, "expiries": []}
        registry[scope] = state
    return state


def _detach(state: Dict[str, Any], token: str, entry: Dict[str, Any]) -> None:
    """Remove ``token`` from its group's reverse index while it is still the latest token for its key.

    A superseded token can outlive the token that replaced it; by then its group may be gone already.
    """
    group = entry["group"]
    index = state["by_value"].get(group)
    if index is not None and index.get(entry["index_key"]) == token:
        del index[entry["index_key"]]
        if not index:
            del state["by_value"][group]


def _drop_expired(state: Dict[str, Any], now: float) -> None:
    tokens, expiries = state["tokens"], state["expiries"]
    while expiries and expiries[0][0] <= now:
        expires_at, token = heapq.heappop(expiries)
        entry = tokens.get(token)
        if entry is not None and entry["expires_at"] == expires_at:
            del tokens[token]
            _detach(state, token, entry)


def _make_room(state: Dict[str, Any]) -> None:
    """Evict the least recently used token when the scope is full.

    Tokens are registered one at a time right after this call, so the scope never exceeds the limit.
    """
    tokens = state["tokens"]
    if len(tokens) >= _MAX_SCOPE_TOKENS:
        oldest, retired = tokens.popitem(last=False)
        _detach(state, oldest, retired)


def _push_expiry(state: Dict[str, Any], expires_at: float, token: str) -> None:
    expiries = state["expiries"]
    heapq.heappush(expiries, (expires_at, token))
    tokens = state["tokens"]
    if len(expiries) > 2 * len(tokens) + 64:
        rebuilt = [(entry["expires_at"], key) for key, entry in tokens.items()]
        heapq.heapify(rebuilt)
        state["expiries"] = rebuilt


class PublicTokenIssuer:
    """One operation's scope, shared-facts group and token lifetime.

    Every issue looks the group up in the scope's reverse index under the registry lock, after the real
    clock's expiry cleanup, so a group removed by expiry or eviction is simply registered again.
    """

    def __init__(self, scope: str, *, ttl_seconds: int, group: Any = None, max_expires_at: Optional[float] = None):
        with _LOCK:
            self._state = _scope_state(scope)
        self._group = group
        self._ttl = ttl_seconds
        self._max_expires_at = max_expires_at

    def issue_with_expiry(self, value: Any, *, key: Any) -> Tuple[str, float]:
        """Retain the value directly; only the per-subject key varies in a batch."""
        return self.issue_bound_with_expiry(lambda _group: value, key=key)

    def issue_bound_with_expiry(self, binding: Callable[[Any], Any], *, key: Any) -> Tuple[str, float]:
        """Build the retained binding from the issuer's group under the lock.

        A reused token is only moved to the most recent end. Capacity is enforced only when a new
        token is registered, before its key joins the group: eviction may have removed the group.
        When ``max_expires_at`` is set, both reused and newly issued tokens strictly expire at or
        before that wall-clock timestamp; an already elapsed ceiling rejects issuance.
        """
        with _LOCK:
            now = time.time()
            expires = now + self._ttl
            if self._max_expires_at is not None:
                if self._max_expires_at <= now:
                    raise ValidationError("令牌已过期。", field="write_token")
                if self._max_expires_at < expires:
                    expires = self._max_expires_at
            effective_ttl = expires - now
            state = self._state
            _drop_expired(state, now)
            tokens = state["tokens"]
            index = state["by_value"].get(self._group)
            if index is not None:
                existing_token = index.get(key)
                if existing_token is not None:
                    entry = tokens[existing_token]
                    if (
                        (self._max_expires_at is None or entry["expires_at"] <= self._max_expires_at)
                        and entry["expires_at"] - now >= effective_ttl * _REUSE_MIN_REMAINING_RATIO
                    ):
                        tokens.move_to_end(existing_token)
                        return existing_token, entry["expires_at"]
            value = binding(self._group)
            for _attempt in range(16):
                token = secrets.token_urlsafe(_TOKEN_BYTES)
                if token not in tokens:
                    break
            else:
                raise RuntimeError("无法生成唯一公开 token。")
            _make_room(state)
            tokens[token] = {"value": value, "group": self._group, "index_key": key, "expires_at": expires}
            state["by_value"].setdefault(self._group, {})[key] = token
            _push_expiry(state, expires, token)
            return token, expires


def issue_public_token(scope: str, value: Any, *, ttl_seconds: int, key: Any, group: Any = None) -> str:
    return PublicTokenIssuer(scope, group=group, ttl_seconds=ttl_seconds).issue_with_expiry(value, key=key)[0]


def resolve_public_token_with_expiry(scope: str, token: Any, *, message: str, field: str) -> Tuple[Any, float]:
    """``token`` comes from the request as sent; only the exact issued string resolves."""
    if type(token) is not str or not token:
        raise ValidationError(message, field=field)
    with _LOCK:
        now = time.time()
        state = _scope_state(scope)
        tokens = state["tokens"]
        entry = tokens.get(token)
        if entry is None:
            raise ValidationError(message, field=field)
        if entry["expires_at"] <= now:
            del tokens[token]
            _detach(state, token, entry)
            raise ValidationError(message, field=field)
        tokens.move_to_end(token)
        return entry["value"], entry["expires_at"]


def resolve_public_token(scope: str, token: Any, *, message: str, field: str) -> Any:
    return resolve_public_token_with_expiry(scope, token, message=message, field=field)[0]


def drop_public_token(scope: str, token: str) -> None:
    """Release a token whose owner discarded its binding; ``token`` is the exact string this registry issued.

    The registry may already have expired or evicted it. Its heap node stays behind and is
    skipped when it reaches the top, as after the expiry drop in resolve_public_token.
    """
    with _LOCK:
        state = _scope_state(scope)
        entry = state["tokens"].pop(token, None)
        if entry is not None:
            _detach(state, token, entry)


def issue_public_token_with_expiry(scope: str, value: Any, *, ttl_seconds: int,
                                   key: Any, group: Any = None) -> Tuple[str, float]:
    """Return the actual expiry, including when idempotent issuance reuses a token."""
    return PublicTokenIssuer(scope, group=group, ttl_seconds=ttl_seconds).issue_with_expiry(value, key=key)


__all__ = ["PUBLIC_TOKEN_LENGTH", "PublicTokenIssuer", "issue_public_token", "resolve_public_token",
           "resolve_public_token_with_expiry", "drop_public_token", "issue_public_token_with_expiry"]
