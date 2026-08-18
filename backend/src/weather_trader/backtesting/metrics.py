from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class ScoredTrade:
    probability: Decimal
    outcome: int
    pnl: Decimal


@dataclass(frozen=True)
class BacktestMetrics:
    brier_score: Decimal
    log_loss: Decimal
    expected_calibration_error: Decimal
    roi: Decimal
    profit_factor: Decimal | None
    maximum_drawdown: Decimal
    average_win: Decimal
    average_loss: Decimal
    var_95: Decimal
    expected_shortfall_95: Decimal
    pnl_without_top_five: Decimal


def calculate_metrics(trades: list[ScoredTrade], capital: Decimal) -> BacktestMetrics:
    if not trades or capital <= 0:
        raise ValueError("Metrics require trades and positive capital")
    count = Decimal(len(trades))
    epsilon = Decimal("0.000001")
    brier = (
        sum(
            ((trade.probability - Decimal(trade.outcome)) ** 2 for trade in trades),
            Decimal(0),
        )
        / count
    )
    log_loss = (
        -sum(
            (
                Decimal(trade.outcome) * max(epsilon, trade.probability).ln()
                + (Decimal(1) - Decimal(trade.outcome))
                * max(epsilon, Decimal(1) - trade.probability).ln()
                for trade in trades
            ),
            Decimal(0),
        )
        / count
    )
    ece = _expected_calibration_error(trades)
    pnl_values = [trade.pnl for trade in trades]
    total_pnl = sum(pnl_values, Decimal(0))
    wins = [pnl for pnl in pnl_values if pnl > 0]
    losses = [pnl for pnl in pnl_values if pnl < 0]
    gross_profit = sum(wins, Decimal(0))
    gross_loss = abs(sum(losses, Decimal(0)))
    ordered_losses = sorted(pnl_values)
    tail_count = max(1, (len(ordered_losses) * 5 + 99) // 100)
    var_95 = ordered_losses[tail_count - 1]
    expected_shortfall = sum(ordered_losses[:tail_count], Decimal(0)) / Decimal(
        tail_count
    )
    return BacktestMetrics(
        brier,
        log_loss,
        ece,
        total_pnl / capital,
        gross_profit / gross_loss if gross_loss else None,
        _maximum_drawdown(pnl_values),
        gross_profit / Decimal(len(wins)) if wins else Decimal(0),
        sum(losses, Decimal(0)) / Decimal(len(losses)) if losses else Decimal(0),
        var_95,
        expected_shortfall,
        sum(sorted(pnl_values, reverse=True)[5:], Decimal(0)),
    )


def _expected_calibration_error(trades: list[ScoredTrade], bins: int = 10) -> Decimal:
    total = Decimal(len(trades))
    error = Decimal(0)
    for index in range(bins):
        lower = Decimal(index) / Decimal(bins)
        upper = Decimal(index + 1) / Decimal(bins)
        bucket = [
            trade
            for trade in trades
            if lower <= trade.probability <= upper
            and (index == bins - 1 or trade.probability < upper)
        ]
        if not bucket:
            continue
        confidence = sum((trade.probability for trade in bucket), Decimal(0)) / Decimal(
            len(bucket)
        )
        accuracy = sum(
            (Decimal(trade.outcome) for trade in bucket), Decimal(0)
        ) / Decimal(len(bucket))
        error += Decimal(len(bucket)) / total * abs(confidence - accuracy)
    return error


def _maximum_drawdown(pnls: list[Decimal]) -> Decimal:
    equity = Decimal(0)
    peak = Decimal(0)
    drawdown = Decimal(0)
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return drawdown
