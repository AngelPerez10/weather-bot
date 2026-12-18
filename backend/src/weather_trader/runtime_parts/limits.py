"""Shutdown timeouts and shared sentinels."""

from __future__ import annotations

# Sentinel for memo dictionaries whose stored value can legitimately be None.
_MISSING: object = object()


# Shutdown has to be bounded by construction. systemd allows TimeoutStopSec=30
# and then SIGKILLs, which has already happened in production and takes any
# still-queued persistence batch with it. Each phase therefore gets its own
# budget and the total stays comfortably under 30s, so a single wedged
# component can no longer cost us the whole shutdown. A phase that overruns is
# logged BY NAME: the SIGKILL left no evidence at all, which is why the cause
# could previously only be guessed at.
_SHUTDOWN_TASK_TIMEOUT_SECONDS = 8.0


_SHUTDOWN_PERSISTENCE_DRAIN_SECONDS = 10.0


_SHUTDOWN_PERSISTENCE_TASK_SECONDS = 5.0


_SHUTDOWN_STREAM_TIMEOUT_SECONDS = 8.0


_SHUTDOWN_CLIENT_TIMEOUT_SECONDS = 5.0
