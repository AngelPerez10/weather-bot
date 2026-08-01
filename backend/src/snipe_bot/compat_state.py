from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from snipe_bot.config import Settings
from snipe_bot.store import PaperStore
from snipe_bot.worker import Worker

_HORIZONS = ("5m", "30m", "2h", "6h", "24h")
_HORIZON_SECONDS = {"5m": 300, "30m": 1800, "2h": 7200, "6h": 21600, "24h": 86400}


def _empty_markout_horizons() -> list[dict[str, Any]]:
    return [
        {
            "horizon": horizon,
            "seconds": _HORIZON_SECONDS[horizon],
            "samples": 0,
            "positive": 0,
            "positive_rate": 0.0,
            "avg_net_markout_per_share": 0.0,
            "median_net_markout_per_share": 0.0,
            "avg_return_on_cost": 0.0,
        }
        for horizon in _HORIZONS
    ]


def _empty_execution_metrics() -> dict[str, Any]:
    return {
        "attempts": 0,
        "fills": 0,
        "rejects": 0,
        "partials": 0,
        "fill_rate": 0.0,
        "avg_latency_ms": 0.0,
        "avg_abs_slippage": 0.0,
        "taker_attempts": 0,
        "taker_fills": 0,
        "taker_rejects": 0,
        "taker_partials": 0,
        "taker_fill_rate": 0.0,
        "maker_attempts": 0,
        "maker_fills": 0,
        "unattributed_attempts": 0,
        "reason_counts": {},
    }


def _empty_maker_order_metrics() -> dict[str, Any]:
    return {
        "placed": 0,
        "cancelled": 0,
        "open": 0,
        "orders_with_fill": 0,
        "fill_events": 0,
        "order_fill_rate": 0.0,
        "cancel_rate": 0.0,
        "diagnosed_orders": 0,
        "diagnosed_order_hours": 0.0,
        "orders_with_observed_trades": 0,
        "orders_with_marketable_trades": 0,
        "observed_trade_events": 0,
        "marketable_trade_events": 0,
        "marketable_trade_shares": 0.0,
        "queue_consumed_shares": 0.0,
        "observed_trades_per_order_hour": 0.0,
    }


def _empty_opportunity_markouts() -> dict[str, Any]:
    horizons = _empty_markout_horizons()
    return {
        "probes": 0,
        "completed_horizons": 0,
        "pending_horizons": 0,
        "by_horizon": horizons,
        "by_segment": [],
    }


def _empty_decision_calibration() -> dict[str, Any]:
    return {
        "attributed_buy_fills": 0,
        "missing_decision_buy_fills": 0,
        "settled_buy_fills": 0,
        "settled_shares": 0.0,
        "brier_score": 0.0,
        "raw_brier_score": 0.0,
        "log_loss": 0.0,
        "avg_predicted_probability": 0.0,
        "observed_win_rate": 0.0,
        "predicted_ev_usd": 0.0,
        "raw_predicted_ev_usd": 0.0,
    }


def _empty_reward_quote_metrics() -> dict[str, Any]:
    return {
        "eligible_open_orders": 0,
        "eligible_markets": 0,
        "eligible_capital_usd": 0.0,
        "daily_pool_ceiling_usd": 0.0,
        "continuous_quote_seconds": 0.0,
        "reward_pnl_included_usd": 0.0,
    }


def _empty_profile_metrics() -> dict[str, Any]:
    return {
        "buy_fills": 0,
        "sell_fills": 0,
        "micro_buy_fills": 0,
        "micro_fill_ratio": 0.0,
        "avg_buy_usd": 0.0,
        "median_buy_usd": 0.0,
        "scaled_positions": 0,
        "max_entries_single_position": 0,
        "maker_fills": 0,
        "taker_fills": 0,
        "reward_eligible_maker_fills": 0,
        "maker_notional_usd": 0.0,
        "taker_notional_usd": 0.0,
        "maker_orders_placed": 0,
        "maker_orders_cancelled": 0,
        "yes_buy_fills": 0,
        "no_buy_fills": 0,
        "yes_deployed_share": 0.0,
        "rival_copy_buys": 0,
        "rival_copy_sells": 0,
        "rival_copy_skipped": 0,
        "rival_markets_followed": 0,
        "rival_market_own_buys": 0,
    }


def _settings_config(settings: Settings) -> dict[str, float]:
    return {
        "bank_usd": settings.bank_usd,
        "order_usd": settings.order_usd,
        "min_ask": settings.min_ask,
        "max_deploy_usd": settings.max_deploy_usd,
        "min_order_usd": settings.min_order_usd,
        "poll_sec": settings.poll_sec,
        "fee_bps": settings.fee_bps,
    }


def _format_last_cycle(last_cycle: dict[str, Any] | None) -> dict[str, Any] | None:
    if last_cycle is None:
        return None
    payload = dict(last_cycle)
    ts = payload.get("ts")
    if isinstance(ts, (int, float)):
        payload["ts"] = datetime.fromtimestamp(int(ts), tz=UTC).isoformat()
    return payload


def build_state(store: PaperStore, worker: Worker, settings: Settings) -> dict[str, Any]:
    metrics = store.equity_metrics()
    open_positions = store.open_positions()
    total_trades = store.wins + store.losses
    win_rate = (store.wins / total_trades) if total_trades else 0.0
    portfolio_value = metrics["equity"]

    return {
        "strategy": "certainty_snipe_v1",
        "execution_profile": "certainty_snipe_v1",
        "mode": "paper",
        "status": store.status,
        "bank_usd": metrics["bank_usd"],
        "realized_pnl": metrics["realized_pnl"],
        "unrealized_pnl": metrics["unrealized_pnl"],
        "net_pnl": metrics["net_pnl"],
        "equity": metrics["equity"],
        "cash_available": metrics["cash_available"],
        "portfolio_value": portfolio_value,
        "equity_high_water": metrics["equity_high_water"],
        "drawdown_usd": metrics["drawdown_usd"],
        "drawdown_pct": metrics["drawdown_pct"],
        "max_drawdown_pct": metrics["drawdown_pct"],
        "fees_paid": metrics["fees_paid"],
        "deployed_usd": metrics["deployed_usd"],
        "reserved_usd": 0.0,
        "deploy_limit_base_usd": settings.max_deploy_usd,
        "effective_deploy_limit_usd": settings.max_deploy_usd,
        "open_positions": len(open_positions),
        "open_orders": 0,
        "settlements": store.sells,
        "execution_metrics": _empty_execution_metrics(),
        "maker_order_metrics": _empty_maker_order_metrics(),
        "execution_attribution": {},
        "decision_calibration": _empty_decision_calibration(),
        "opportunity_markouts": _empty_opportunity_markouts(),
        "reward_quote_metrics": _empty_reward_quote_metrics(),
        "profile_metrics": _empty_profile_metrics(),
        "rival_monitor": False,
        "win_rate": win_rate,
        "wins": store.wins,
        "losses": store.losses,
        "config": _settings_config(settings),
        "last_cycle": _format_last_cycle(worker.last_cycle),
        "updated_at": datetime.now(tz=UTC).isoformat(),
    }
