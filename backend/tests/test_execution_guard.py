import pytest

from weather_trader.execution import ExecutionDisabledError, ExecutionGuard


async def test_execution_is_impossible_in_phase_one() -> None:
    with pytest.raises(ExecutionDisabledError):
        await ExecutionGuard().submit_order()
