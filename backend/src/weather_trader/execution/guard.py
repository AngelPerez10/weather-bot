from __future__ import annotations


class ExecutionDisabledError(RuntimeError):
    pass


class ExecutionGuard:
    """Explicit safety boundary. This project contains no signer or order client."""

    async def submit_order(self, *_: object, **__: object) -> None:
        raise ExecutionDisabledError("Execution is disabled: Phase 1 is read-only")
