"""Explicitly scoped, freshness-bounded cache for deterministic context compilation."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from enum import Enum
import hashlib
import json
import math
import re
import threading
from typing import Callable

from age_new.context_compiler import (
    CompiledContext, ContextCompilationRequest, ContextCompiler, TokenCounter,
)
from age_new.telemetry import (
    TelemetryEvent, TelemetryKind, TelemetrySink, record_telemetry, utc_now,
)


def _canonical(value):
    if is_dataclass(value):
        return {item.name: _canonical(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (tuple, list)):
        return [_canonical(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _canonical(value[key]) for key in sorted(value, key=str)}
    if hasattr(value, "value") and isinstance(value.value, (str, int)):
        return value.value
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"unsupported context cache key value: {type(value).__name__}")


@dataclass(frozen=True, slots=True)
class ContextCacheKey:
    provider_ref: str
    model_ref: str
    model_version_ref: str
    task_scope_ref: str
    policy_ref: str
    tokenizer_ref: str
    snapshot_version: str
    input_digest: str

    def __post_init__(self) -> None:
        for name in (
            "provider_ref", "model_ref", "model_version_ref", "task_scope_ref",
            "policy_ref", "tokenizer_ref", "snapshot_version",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
        if not isinstance(self.input_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", self.input_digest):
            raise ValueError("input_digest must be a SHA-256 hex digest")

    @classmethod
    def build(
        cls,
        request: ContextCompilationRequest,
        *,
        provider_ref: str,
        model_ref: str,
        model_version_ref: str,
        task_scope_ref: str,
        policy_ref: str,
        tokenizer_ref: str,
    ) -> ContextCacheKey:
        if not isinstance(request, ContextCompilationRequest):
            raise TypeError("request must be ContextCompilationRequest")
        payload = {
            "scopes": request.assembly.scopes,
            "snapshot_version": request.assembly.snapshot_version,
            "facts": request.assembly.facts,
            "assembly_complete": request.assembly.complete,
            "assembly_incomplete_reason": request.assembly.incomplete_reason,
            "segments": request.segments,
            "budget": request.budget,
        }
        canonical = json.dumps(_canonical(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return cls(
            provider_ref, model_ref, model_version_ref, task_scope_ref,
            policy_ref, tokenizer_ref, request.assembly.snapshot_version, digest,
        )


class ContextCompilationCache:
    """Bounded in-memory cache; only complete contexts are eligible for reuse."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 30.0,
        max_entries: int = 256,
        clock: Callable[[], float],
    ) -> None:
        if not isinstance(ttl_seconds, (int, float)) or isinstance(ttl_seconds, bool) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be a finite positive number")
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = max_entries
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: OrderedDict[ContextCacheKey, tuple[float, CompiledContext]] = OrderedDict()

    def get(self, key: ContextCacheKey) -> CompiledContext | None:
        if not isinstance(key, ContextCacheKey):
            raise TypeError("key must be ContextCacheKey")
        now = self._clock()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise ValueError("cache clock must return a finite monotonic timestamp")
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if expires_at <= now:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return value

    def put(self, key: ContextCacheKey, value: CompiledContext) -> bool:
        if not isinstance(key, ContextCacheKey):
            raise TypeError("key must be ContextCacheKey")
        if not isinstance(value, CompiledContext):
            raise TypeError("value must be CompiledContext")
        if not value.complete:
            return False
        if key.tokenizer_ref != value.tokenizer_id:
            raise ValueError("cache key tokenizer_ref must match the compiled context tokenizer_id")
        now = self._clock()
        if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
            raise ValueError("cache clock must return a finite monotonic timestamp")
        with self._lock:
            self._entries[key] = (now + self.ttl_seconds, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
        return True

    def invalidate(self, key: ContextCacheKey) -> bool:
        if not isinstance(key, ContextCacheKey):
            raise TypeError("key must be ContextCacheKey")
        with self._lock:
            return self._entries.pop(key, None) is not None

    def invalidate_scope(self, task_scope_ref: str) -> int:
        if not isinstance(task_scope_ref, str) or not task_scope_ref.strip():
            raise ValueError("task_scope_ref must be non-empty")
        with self._lock:
            keys = [key for key in self._entries if key.task_scope_ref == task_scope_ref]
            for key in keys:
                self._entries.pop(key, None)
            return len(keys)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


class CachedContextCompiler:
    """Opt-in compilation cache keyed by provider/model/version, scope, policy and inputs."""

    def __init__(self, compiler: ContextCompiler, cache: ContextCompilationCache) -> None:
        if not isinstance(compiler, ContextCompiler):
            raise TypeError("compiler must be ContextCompiler")
        if not isinstance(cache, ContextCompilationCache):
            raise TypeError("cache must be ContextCompilationCache")
        self.compiler = compiler
        self.cache = cache

    def compile(
        self,
        request: ContextCompilationRequest,
        token_counter: TokenCounter,
        *,
        provider_ref: str,
        model_ref: str,
        model_version_ref: str,
        task_scope_ref: str,
        policy_ref: str,
        tokenizer_ref: str,
        telemetry: TelemetrySink | None = None,
        request_ref: str | None = None,
    ) -> CompiledContext:
        key = ContextCacheKey.build(
            request,
            provider_ref=provider_ref,
            model_ref=model_ref,
            model_version_ref=model_version_ref,
            task_scope_ref=task_scope_ref,
            policy_ref=policy_ref,
            tokenizer_ref=tokenizer_ref,
        )
        cached = self.cache.get(key)
        if cached is not None:
            record_telemetry(telemetry, TelemetryEvent(
                kind=TelemetryKind.CACHE_HIT,
                observed_at=utc_now(),
                request_ref=request_ref,
                provider_ref=provider_ref,
                model_ref=model_ref,
                estimated_input_tokens=cached.input_tokens,
                context_token_count=cached.input_tokens,
                tokenizer_id=cached.tokenizer_id,
                token_count_exact=cached.token_count_exact,
                context_complete=cached.complete,
            ))
            return cached
        record_telemetry(telemetry, TelemetryEvent(
            kind=TelemetryKind.CACHE_MISS,
            observed_at=utc_now(),
            request_ref=request_ref,
            provider_ref=provider_ref,
            model_ref=model_ref,
        ))
        result = self.compiler.compile(
            request, token_counter, telemetry=telemetry, request_ref=request_ref,
        )
        self.cache.put(key, result)
        return result
