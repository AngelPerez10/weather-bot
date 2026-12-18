from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from .dry_run import DryRunOrderIntent, OrderSide, TimeInForce


@dataclass(frozen=True)
class LiveExecutionConfig:
    """Explicitly disabled-by-default configuration for the live adapter."""

    host: str = "https://clob.polymarket.com"
    chain_id: int = 137
    enabled: bool = False
    manual_approval: bool = False
    private_key: str | None = None
    api_key: str | None = None
    api_secret: str | None = None
    api_passphrase: str | None = None
    funder: str | None = None
    signature_type: int = 2
    max_total_notional: Decimal = Decimal(10)
    max_order_notional: Decimal = Decimal(1)
    final_exit_price: Decimal = Decimal("0.99")
    max_book_age_seconds: float = 4.0
    # Polymarket rejects orders placed from restricted regions, and its API
    # documentation instructs builders to verify the location before
    # submitting. Which tier a country sits in is policy rather than
    # infrastructure - Ireland and the Netherlands moved between tiers during
    # 2026 - so the answer is re-checked on a timer instead of assumed once at
    # startup, and an unanswered check blocks rather than passes.
    geoblock_url: str = "https://polymarket.com/api/geoblock"
    geoblock_max_age_seconds: float = 300.0


@dataclass(frozen=True)
class LiveOrderResult:
    client_order_id: str
    accepted: bool
    reasons: tuple[str, ...]
    submitted_at: datetime
    remote_order_id: str | None = None
    remote_status: str | None = None


class LiveExecutionRouter:
    """Authenticated CLOB adapter with a hard canary and fail-closed gates.

    The adapter is deliberately not selected by paper mode. It only constructs
    the official ``py-clob-client-v2`` client after all explicit live gates and
    credentials are present. Calls run in a worker thread because the SDK is
    synchronous. No secret is included in results or logs.
    """

    def __init__(
        self,
        config: LiveExecutionConfig,
        *,
        client: Any | None = None,
        http_client: httpx.AsyncClient | None = None,
    ):
        self.config = config
        self._client = client
        self._http_client = http_client
        self._geoblock_checked_at: datetime | None = None
        self._geoblock_blocked: bool | None = None
        self._geoblock_country: str | None = None
        self._seen: dict[str, tuple[tuple[object, ...], LiveOrderResult]] = {}
        self._open_notional = Decimal(0)
        self._submission_count = 0
        self._reconciliation_count = 0
        self._last_reconciled_at: datetime | None = None
        self._last_error: str | None = None

    @property
    def network_submission_enabled(self) -> bool:
        return bool(self.config.enabled and self.config.manual_approval)

    def blockers(self, now: datetime | None = None) -> list[str]:
        """Everything that must be clear before an order may be submitted."""

        # Freshness is judged against the caller's clock so a submission and
        # its validation cannot disagree about whether the check had expired.
        return sorted(
            set(
                self._configuration_blockers()
                + self._geoblock_blockers(now or datetime.now(UTC))
            )
        )

    def _configuration_blockers(self) -> list[str]:
        """Gates that depend only on how this adapter was configured."""

        blockers: list[str] = []
        if not self.config.enabled:
            blockers.append("live_execution_disabled")
        if not self.config.manual_approval:
            blockers.append("manual_live_approval_missing")
        for name, value in (
            ("signer_not_configured", self.config.private_key),
            ("api_key_not_configured", self.config.api_key),
            ("api_secret_not_configured", self.config.api_secret),
            ("api_passphrase_not_configured", self.config.api_passphrase),
        ):
            if not value:
                blockers.append(name)
        if self._client is None:
            try:
                __import__("py_clob_client_v2")
            except ImportError:
                blockers.append("clob_sdk_unavailable")
        return blockers

    def _geoblock_blockers(self, now: datetime) -> list[str]:
        """Fail closed on anything short of a fresh, negative geoblock answer."""

        if self._geoblock_blocked is None or self._geoblock_checked_at is None:
            return ["geoblock_unverified"]
        if self._geoblock_blocked:
            return ["geoblock_region_restricted"]
        if now - self._geoblock_checked_at > timedelta(
            seconds=self.config.geoblock_max_age_seconds
        ):
            return ["geoblock_check_stale"]
        return []

    async def refresh_geoblock(self, now: datetime | None = None) -> None:
        """Re-read Polymarket's own geoblock verdict for this host's address.

        A failed or unparseable check deliberately leaves the previous answer
        in place to age out into ``geoblock_check_stale`` rather than being
        recorded as permission to trade.
        """

        checked_at = now or datetime.now(UTC)
        client = self._http_client
        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(timeout=5)
        try:
            response = await client.get(self.config.geoblock_url)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as error:
            self._last_error = type(error).__name__
            return
        finally:
            if owns_client:
                await client.aclose()
        if not isinstance(payload, dict) or not isinstance(
            payload.get("blocked"), bool
        ):
            self._last_error = "geoblock_response_malformed"
            return
        self._geoblock_blocked = payload["blocked"]
        self._geoblock_country = str(payload.get("country") or "") or None
        self._geoblock_checked_at = checked_at

    def snapshot(self) -> dict[str, object]:
        return {
            "network_submission_enabled": self.network_submission_enabled,
            "configured": not self.blockers(),
            "blockers": self.blockers(),
            "submission_count": self._submission_count,
            "reconciliation_count": self._reconciliation_count,
            "open_notional": str(self._open_notional),
            "geoblock_blocked": self._geoblock_blocked,
            "geoblock_country": self._geoblock_country,
            "geoblock_checked_at": (
                self._geoblock_checked_at.isoformat()
                if self._geoblock_checked_at
                else None
            ),
            "last_reconciled_at": (
                self._last_reconciled_at.isoformat()
                if self._last_reconciled_at
                else None
            ),
            "last_error": self._last_error,
        }

    async def submit(
        self,
        intent: DryRunOrderIntent,
        *,
        market_stream_connected: bool,
        now: datetime | None = None,
    ) -> LiveOrderResult:
        submitted_at = now or datetime.now(UTC)
        fingerprint = intent.fingerprint()
        stored = self._seen.get(intent.client_order_id)
        if stored is not None:
            if stored[0] == fingerprint:
                return stored[1]
            return LiveOrderResult(
                intent.client_order_id,
                False,
                ("client_order_id_conflict",),
                submitted_at,
            )
        if self._geoblock_blockers(submitted_at):
            await self.refresh_geoblock(submitted_at)
        reasons = self._validate(intent, submitted_at, market_stream_connected)
        if reasons:
            result = LiveOrderResult(intent.client_order_id, False, reasons, submitted_at)
            self._seen[intent.client_order_id] = (fingerprint, result)
            return result
        try:
            response = await asyncio.to_thread(self._submit_sync, intent)
        except Exception as error:  # noqa: BLE001 - fail closed for all third-party SDK failures
            self._last_error = self._describe_error(error)
            result = LiveOrderResult(
                intent.client_order_id,
                False,
                ("clob_submission_failed",),
                submitted_at,
            )
        else:
            self._submission_count += 1
            remote_id = self._response_value(response, "orderID", "orderId", "id")
            status = self._response_value(response, "status")
            result = LiveOrderResult(
                intent.client_order_id,
                True,
                (),
                submitted_at,
                remote_order_id=remote_id,
                remote_status=status,
            )
            self._open_notional += intent.notional
        self._seen[intent.client_order_id] = (fingerprint, result)
        return result

    async def reconcile(self) -> dict[str, object]:
        """Fetch authenticated open orders and trades for restart-safe audit."""

        # Reconciliation only reads this account's own orders and trades.
        # Region restrictions govern placing orders, not auditing what already
        # exists - and a close-only region still needs this to exit - so
        # geoblock state deliberately does not gate it.
        configuration_blockers = self._configuration_blockers()
        if configuration_blockers:
            return {"ok": False, "blockers": sorted(set(configuration_blockers))}
        try:
            orders, trades = await asyncio.to_thread(self._reconcile_sync)
        except Exception as error:  # noqa: BLE001 - isolate vendor errors at the SDK boundary
            self._last_error = self._describe_error(error)
            return {"ok": False, "error": "clob_reconciliation_failed"}
        self._reconciliation_count += 1
        self._last_reconciled_at = datetime.now(UTC)
        return {
            "ok": True,
            "open_orders": orders,
            "trades": trades,
            "checked_at": self._last_reconciled_at.isoformat(),
        }

    def _validate(
        self,
        intent: DryRunOrderIntent,
        now: datetime,
        market_stream_connected: bool,
    ) -> tuple[str, ...]:
        reasons: list[str] = self.blockers(now)
        if not market_stream_connected:
            reasons.append("market_stream_disconnected")
        if intent.side is OrderSide.BUY and intent.notional > self.config.max_order_notional:
            reasons.append("order_notional_above_canary_limit")
        if self._open_notional + intent.notional > self.config.max_total_notional:
            reasons.append("total_notional_above_canary_limit")
        if intent.side is OrderSide.SELL and intent.full_exit:
            if intent.time_in_force is not TimeInForce.FOK:
                reasons.append("full_exit_requires_fok")
            if intent.price != self.config.final_exit_price:
                reasons.append("full_exit_price_mismatch")
        if intent.time_in_force is TimeInForce.GTD:
            reasons.append("gtd_not_supported_by_live_adapter")
        if intent.book_received_at is None:
            reasons.append("book_timestamp_missing")
        elif (now - intent.book_received_at).total_seconds() > self.config.max_book_age_seconds:
            reasons.append("orderbook_stale")
        if intent.time_in_force is TimeInForce.FOK and intent.available_depth < intent.shares:
            reasons.append("fok_depth_insufficient")
        return tuple(sorted(set(reasons)))

    def _client_or_create(self) -> Any:
        if self._client is not None:
            return self._client
        from py_clob_client_v2 import ApiCreds, ClobClient  # type: ignore[import-untyped]

        self._client = ClobClient(
            host=self.config.host,
            chain_id=self.config.chain_id,
            key=self.config.private_key,
            creds=ApiCreds(
                api_key=self.config.api_key or "",
                api_secret=self.config.api_secret or "",
                api_passphrase=self.config.api_passphrase or "",
            ),
            signature_type=self.config.signature_type,
            funder=self.config.funder,
            use_server_time=True,
            retry_on_error=True,
        )
        return self._client

    def _submit_sync(self, intent: DryRunOrderIntent) -> Any:
        from py_clob_client_v2 import OrderArgs, OrderType, PartialCreateOrderOptions, Side

        client = self._client_or_create()
        order = OrderArgs(
            token_id=intent.token_id,
            price=float(intent.price),
            size=float(intent.shares),
            side=Side.BUY if intent.side is OrderSide.BUY else Side.SELL,
        )
        options = PartialCreateOrderOptions(
            tick_size=format(intent.tick_size, "f"),
            neg_risk=intent.neg_risk,
        )
        order_type = OrderType.FOK if intent.time_in_force is TimeInForce.FOK else OrderType.GTC
        return client.create_and_post_order(
            order,
            options,
            order_type,
            intent.post_only,
        )

    def _reconcile_sync(self) -> tuple[list[Any], list[Any]]:
        client = self._client_or_create()
        return client.get_open_orders(only_first_page=False), client.get_trades(
            only_first_page=False
        )

    @staticmethod
    def _describe_error(error: Exception) -> str:
        """Class name, plus the SDK's own message for its ``PolyException`` family.

        ``PolyApiException`` (the one the SDK actually raises for rejected
        orders and auth failures) never calls ``PolyException.__init__``, so it
        carries ``status_code``/``error_msg`` instead of ``msg`` - both must be
        read explicitly or the real rejection reason is lost.
        """

        try:
            from py_clob_client_v2.exceptions import (  # type: ignore[import-untyped]
                PolyApiException,
                PolyException,
            )
        except ImportError:
            return type(error).__name__
        if isinstance(error, PolyApiException):
            return f"{type(error).__name__}[{error.status_code}]: {error.error_msg}"
        if isinstance(error, PolyException) and getattr(error, "msg", None):
            return f"{type(error).__name__}: {error.msg}"
        return type(error).__name__

    @staticmethod
    def _response_value(response: Any, *names: str) -> str | None:
        for name in names:
            if isinstance(response, dict) and response.get(name) is not None:
                return str(response[name])
            value = getattr(response, name, None)
            if value is not None:
                return str(value)
        return None
