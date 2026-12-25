"""Typed provider failure categories used by retry and circuit-breaker policy."""
class ProviderFailure(RuntimeError):
    """A provider adapter reports a provider-side failure suitable for health policy."""
