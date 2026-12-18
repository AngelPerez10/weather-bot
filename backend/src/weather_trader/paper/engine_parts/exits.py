"""Resting exits, stops, settlement and closing."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from weather_trader.market_data import LocalOrderBook, MarketTrade
from weather_trader.market_data.fees import weather_taker_rate_at
from weather_trader.paper.engine_parts.evidence import EvidenceLayer
from weather_trader.paper.engine_parts.sizing import SizingLayer
from weather_trader.paper.engine_parts.types import PaperCandidate
from weather_trader.paper.models import PaperClosedTrade, PaperPosition


class ExitsLayer(EvidenceLayer, SizingLayer):
    """Resting exits, stops, settlement and closing."""

    def _holds_for_settlement(self, position: PaperPosition) -> bool:
        """Whether this position should ride to actual Gamma settlement
        (1.00, or 0.00 if wrong) instead of being flipped to a market buyer
        near 0.99.

        True for a sealed-settlement-taker fill (see that field's docstring)
        and, more generally, for any position whose own entry price already
        sits at or above the fast lane's floor (paper_fast_entry_floor,
        0.97 by default): at that point the 0.99 flip only has a cent or two
        of margin left over the entry price, most of which per-share fee
        drag and rounding eat, while the settlement payout (1.00, no exit
        fee) keeps the rest. A cheaper hold-to-resolution entry (<=0.94, its
        own separate lane) is deliberately excluded -- there the 0.99 flip
        already captures most of the edge in seconds, and recycling that
        capital quickly into the next signal is worth more than the extra
        cent a multi-hour hold to settlement would add.
        """

        return bool(
            position.sealed_settlement_entry
            or position.average_entry >= self._settings.paper_fast_entry_floor
        )

    def _arm_exit_orders(self, books: dict[str, LocalOrderBook], now: datetime) -> None:
        """Post a paper GTC SELL for 100% of every filled position at 0.99 --
        or higher, if the position itself was filled above 0.99.

        `_sealed_maker_ceiling` can now price an entry above the flat 0.99
        (settlement-based economics, 2026-09-05), so a flat 0.99 exit target
        would flip a position back out for LESS than it cost the moment any
        bid reached 0.99 -- a guaranteed loss, not a profitable round trip.
        The London two_source loss (entry 0.99095, exit 0.99, -$0.03) was
        exactly this: `immediate_bid_ready` took the first 0.99 bid without
        ever checking it against what the position actually paid.
        """

        for market_id, position in list(self.positions.items()):
            if position.exit_order_submitted_at is not None:
                continue
            if self._holds_for_settlement(position):
                # Bought near 0.99 -- either through the sealed-settlement
                # taker or any other lane -- so little of the 0.99 flip's
                # edge is left over the entry price that it is worth more to
                # hold for the 1.00 settlement instead. Arming a sell at
                # entry + $0.001 here would give away nearly the entire edge
                # (2026-09-21, user-reported: a 0.983 entry sold at 0.99 six
                # seconds later for +$0.001 -- Tel Aviv). The price stop-loss
                # and reconcile_closed_market still protect and settle it;
                # only the competing GTC sell is skipped.
                continue
            target = max(
                self._settings.paper_exit_final,
                position.average_entry + Decimal("0.001"),
            )
            book = books.get(position.token_id)
            queue_ahead = (
                book.ask_depth_at_price(target)
                if book is not None and book.synchronized
                else Decimal(0)
            )
            self.positions[market_id] = position.model_copy(
                update={
                    "exit_order_submitted_at": now,
                    "exit_order_price": target,
                    "exit_queue_ahead_shares": queue_ahead,
                }
            )

    def _process_resting_exits(
        self,
        books: dict[str, LocalOrderBook],
        now: datetime,
        trades: list[MarketTrade],
    ) -> int:
        """Fill the full resting exit only after auditable BUY flow, at
        whatever price that exit was actually armed at (see `_arm_exit_orders`
        -- no longer always the flat 0.99, once an entry itself filled above
        it)."""

        closed = 0
        for market_id, position in list(self.positions.items()):
            submitted_at = position.exit_order_submitted_at
            if submitted_at is None:
                continue
            if (
                now - position.opened_at
            ).total_seconds() < self._settings.paper_exit_confirmation_seconds:
                continue
            target = position.exit_order_price
            queue = position.exit_queue_ahead_shares
            executable = Decimal(0)
            for trade in trades:
                if (
                    trade.token_id != position.token_id
                    or trade.side != "BUY"
                    or trade.traded_at < submitted_at
                    or trade.price < target
                ):
                    continue
                consumed = min(queue, trade.size)
                queue -= consumed
                executable += max(Decimal(0), trade.size - consumed)
            book = books.get(position.token_id)
            if book is not None and book.synchronized:
                # A cancellation ahead of our resting paper order shortens the
                # real FIFO queue even when no trade event is emitted. Never
                # increase the queue here: newly displayed asks arrived behind
                # an already-posted exit order.
                queue = min(
                    queue,
                    book.ask_depth_at_price(target),
                )
            if executable >= position.shares:
                self._close(
                    market_id,
                    position,
                    position.shares,
                    target,
                    now,
                    "full_gtc_exit_0.99",
                    taker=False,
                )
                closed += 1
            elif queue != position.exit_queue_ahead_shares:
                self.positions[market_id] = position.model_copy(
                    update={"exit_queue_ahead_shares": queue}
                )
        return closed

    def reprice_and_exit(
        self, books: dict[str, LocalOrderBook], now: datetime | None = None
    ) -> int:
        """React to fresh books and close only against full real 0.99 depth."""

        # No fresh weather candidates on this path, so the stop-loss's
        # data-reversal bypass below has nothing to check against and falls
        # back to its normal price-based behavior here -- it still gets the
        # bypass on the next full cycle()/market_update() call that does
        # carry candidates.
        return self._mark_and_exit(books, now or datetime.now(UTC))

    def reconcile_closed_market(
        self,
        market_id: str,
        outcome_prices: dict[str, Decimal],
        now: datetime | None = None,
    ) -> str:
        """Cancel stale entries and settle an unequivocally resolved market.

        ``outcome_prices`` must already come from a closed, final Gamma
        snapshot. Keeping that validation in the provider/runtime boundary
        prevents a transient last trade or an indicative 99c quote from being
        mistaken for official settlement.
        """

        decision_time = now or datetime.now(UTC)
        cancelled = False
        for order_id, order in list(self.orders.items()):
            if order.market_id == market_id and order.status in {"OPEN", "PARTIAL"}:
                self.orders[order_id] = order.model_copy(
                    update={
                        "status": "CANCELLED",
                        "cancel_reason": "market_closed",
                    }
                )
                cancelled = True
        position = self.positions.get(market_id)
        if position is None:
            return "orders_cancelled" if cancelled else "no_inventory"
        reported_price = outcome_prices.get(position.outcome.casefold())
        if reported_price is None:
            return "closed_unresolved_orders_cancelled" if cancelled else "closed_unresolved"
        if reported_price >= Decimal("0.999"):
            settlement_price = Decimal(1)
        elif reported_price <= Decimal("0.001"):
            settlement_price = Decimal(0)
        else:
            return "closed_unresolved_orders_cancelled" if cancelled else "closed_unresolved"
        self._close(
            market_id,
            position,
            position.shares,
            settlement_price,
            decision_time,
            (
                "market_resolution_win"
                if settlement_price == Decimal(1)
                else "market_resolution_loss"
            ),
        )
        return "settled_win" if settlement_price == Decimal(1) else "settled_loss"

    def _mark_and_exit(
        self,
        books: dict[str, LocalOrderBook],
        now: datetime,
        candidates_by_token: dict[str, PaperCandidate] | None = None,
    ) -> int:
        closed = 0
        for market_id, position in list(self.positions.items()):
            book = books.get(position.token_id)
            if book is None or not book.synchronized:
                continue
            candidate = (candidates_by_token or {}).get(position.token_id)
            if candidate is not None:
                rate = candidate.market.taker_fee_rate
                if rate is None:
                    rate = weather_taker_rate_at(now)
                if position.taker_fee_rate != rate:
                    position = position.model_copy(update={"taker_fee_rate": rate})
            target = position.exit_order_price
            best_bid = book.best_bid
            best_ask = book.best_ask
            mark = best_bid if best_bid is not None else position.mark_price
            exit_depth = book.bid_depth_at_or_above(target)
            received_at_ms = book.validated_at_ms or book.received_at_ms or book.timestamp_ms
            received_at = (
                datetime.fromtimestamp(received_at_ms / 1000, UTC)
                if received_at_ms is not None
                else None
            )
            updated = position.model_copy(
                update={
                    "mark_price": mark,
                    "unrealized_pnl": position.shares * mark
                    - self._exit_fee(position, position.shares, mark, now)
                    - position.cost_basis,
                    "best_bid": best_bid,
                    "best_ask": best_ask,
                    "exit_bid_depth": exit_depth,
                    "book_received_at": received_at,
                }
            )
            opened_timestamp_ms = int(position.opened_at.timestamp() * 1000)
            now_timestamp_ms = int(now.timestamp() * 1000)
            book_freshness_ms = book.validated_at_ms or book.received_at_ms
            if book_freshness_ms is None or book_freshness_ms > now_timestamp_ms + 1000:
                book_freshness_ms = book.timestamp_ms
            book_age_ms = (
                now_timestamp_ms - book_freshness_ms if book_freshness_ms is not None else None
            )
            confirmation_elapsed = (
                now - position.opened_at
            ).total_seconds() >= self._settings.paper_exit_confirmation_seconds
            fresh_post_entry_book = bool(
                book_freshness_ms is not None
                and book_freshness_ms > opened_timestamp_ms
                and book_age_ms is not None
                and -1000 <= book_age_ms <= self._settings.paper_exit_book_max_age_seconds * 1000
            )
            immediate_bid_ready = bool(
                self._settings.paper_exit_use_immediate_bid
                and not self._holds_for_settlement(position)
                and best_bid is not None
                and best_bid >= target
                and exit_depth >= updated.shares
                and confirmation_elapsed
                and fresh_post_entry_book
            )
            # Protective stop-loss: only a *fresh* book can start or extend the
            # countdown, so one stale/erroneous snapshot can't fake a hold.
            # A stale tick simply pauses the clock rather than resetting it,
            # since it carries no information either way.
            #
            # A thin, illiquid book pushing the mark down is not evidence the
            # trade is wrong -- it just means few counterparties are quoting
            # right now. The KLGA NYC position proved this: NOAA recorded
            # 78.8F twice, never revised it, and the stop-loss still fired on
            # a temporary bid collapse. When this cycle carries a fresh
            # candidate for the position's token and its station data still
            # supports the entry, the price-based countdown is bypassed
            # entirely -- only the station's own reading reversing should
            # override a monotonic-confirmed entry, not the market's mood.
            # Falls back to the normal price-based behavior whenever no
            # candidate is available this cycle (e.g. reprice_and_exit's
            # books-only path) so the position is never left unprotected.
            data_still_supports_entry = bool(
                candidate is not None
                and self._position_data_still_supports_outcome(candidate)
            )
            entered_on_seal = bool(
                position.first_mover_tier != "none" or position.confirming_sources
            )
            # The probabilistic-lane counterpart of `data_still_supports_entry`
            # above: a monotonic-confirmed entry never qualifies here (physical
            # certainty either holds or it doesn't -- see
            # `_position_data_still_supports_outcome`), so a probabilistic
            # entry got zero protection from a pure liquidity air pocket until
            # this was added. See `_forecast_data_still_supports_outcome` for
            # the Shanghai 2026-09-06 case that forced the point: a 52-second
            # round trip to a near-total loss while the station reading never
            # moved against the bet.
            forecast_data_still_supports_entry = bool(
                not entered_on_seal
                and candidate is not None
                and self._forecast_data_still_supports_outcome(candidate)
            )
            # A third, narrower bridge for two-sided bands specifically (see
            # `_band_reading_locked_by_reversal`): a band can never earn
            # `data_still_supports_entry` (monotonic certainty is structurally
            # unreachable for it) and the forecast ensemble can lag well
            # behind a physically-settled reading, so this checks the
            # station's own instantaneous reading directly.
            band_reading_locked = bool(
                not entered_on_seal
                and candidate is not None
                and self._band_reading_locked_by_reversal(candidate)
            )
            # Time-capped safety net for a sealed hold that never flipped to
            # 0.99. Normally such a position rides to settlement at 1.00 and the
            # price-based stop-loss stays disabled while the station reading
            # still supports it. The gap: a seal that has quietly lapsed (a
            # fresh cycle no longer confirms it) but whose bid has not yet
            # fallen to the stop-loss threshold would otherwise sit unbounded.
            # Past this age, with a fresh informative cycle showing the seal
            # unsupported and no 0.99 buyer, take the live bid now. Only touches
            # positions that entered on a seal/first-mover confirmation.
            hold_cap_seconds = self._settings.paper_hold_to_resolution_max_hold_seconds
            if (
                hold_cap_seconds > 0
                and entered_on_seal
                and confirmation_elapsed
                and candidate is not None
                and not data_still_supports_entry
                and fresh_post_entry_book
                and best_bid is not None
                and best_bid < self._settings.paper_exit_final
                and (now - position.opened_at).total_seconds() >= hold_cap_seconds
            ):
                self._close(
                    market_id,
                    updated,
                    updated.shares,
                    best_bid,
                    now,
                    "hold_to_resolution_seal_lapsed_exit",
                )
                closed += 1
                continue
            # A forecast (non-sealed) position is exited on the thermometer,
            # not on the tape: if the station reading has actually made the
            # outcome impossible, the bet is dead and there is nothing to wait
            # for. Beijing 2026-09-06 is why -- a 12-point price drawdown cut
            # it at -15.85% while the observed maximum was 31C against a 32C
            # strike, so the position was still live (the market itself still
            # rated it ~75%) and only the price had moved.
            if (
                not entered_on_seal
                and candidate is not None
                and self._position_data_contradicts_outcome(candidate)
                and fresh_post_entry_book
                and best_bid is not None
                and confirmation_elapsed
            ):
                self._close(
                    market_id,
                    updated,
                    updated.shares,
                    best_bid,
                    now,
                    "forecast_invalidated_exit",
                )
                closed += 1
                continue
            # The forecast that priced this position has been disproven by
            # today's readings (Atlanta 2026-11-24): leave at the bid instead
            # of riding an unpriced bet to settlement. A reading that already
            # seals the outcome, or a locked band, keeps the position.
            if (
                self._settings.paper_probabilistic_off_track_exit_enabled
                and not entered_on_seal
                and candidate is not None
                and not data_still_supports_entry
                and not band_reading_locked
                and fresh_post_entry_book
                and best_bid is not None
                and confirmation_elapsed
                and self._off_track_threatens_position(candidate)
            ):
                off_track_floor = (
                    position.average_entry
                    - self._settings.paper_probabilistic_off_track_exit_max_loss
                )
                if best_bid >= off_track_floor:
                    self._close(
                        market_id,
                        updated,
                        updated.shares,
                        best_bid,
                        now,
                        "forecast_off_track_exit",
                    )
                    closed += 1
                    continue
                # Air pocket: rest the exit at the floor; the next cycle sells
                # as soon as a buyer reaches it, and the target returns to
                # 0.99 if the forecast catches up first.
                self.positions[market_id] = updated.model_copy(
                    update={
                        "exit_order_price": max(off_track_floor, Decimal("0.01")),
                        "exit_status": "off_track_resting_at_floor",
                    }
                )
                continue
            # The price-based drawdown stop for forecast entries is opt-in now
            # (`paper_probabilistic_entry_max_drawdown`, default 0 = off); the
            # deep absolute floor below still backstops a genuine collapse.
            drawdown = self._settings.paper_probabilistic_entry_max_drawdown
            stop_loss_since = position.stop_loss_since
            stop_loss_ready = False
            stop_floor = (
                position.average_entry
                - drawdown
                - self._settings.paper_stop_loss_max_slippage
            )
            # The drawdown band is the forecast lane's loss cap: the ensemble
            # cannot shield it (the ensemble is what is wrong when such an
            # entry goes bad); only a sealed station reading or a locked band
            # can.
            # A breach needs the market to have actually REPRICED, not just a
            # bid that vanished: on these thin books the best bid routinely
            # drops 20-40 points for a minute while the ask never moves
            # (Shanghai 2026-09-06, bid 0.24 under an ask still at 0.80). If
            # buyers can still not get in below what we paid minus half the
            # band, nobody is selling the outcome cheaper -- that is an air
            # pocket, and selling into it is the whipsaw the user asked
            # about. No ask at all cannot prove either way, so it counts as a
            # breach (fail safe).
            drawdown_breached = bool(
                not entered_on_seal
                and drawdown > 0
                and fresh_post_entry_book
                and best_bid is not None
                and best_bid <= position.average_entry - drawdown
                and (
                    best_ask is None
                    or best_ask <= position.average_entry - drawdown / 2
                )
            )
            # A stop that could not execute (see below) left the exit order
            # resting at the floor; once the breach is gone -- the ask came
            # back, or the station sealed the outcome -- the order goes back
            # to the normal 0.99 target so a recovery is not sold cheap.
            if target < self._settings.paper_exit_final and (
                not drawdown_breached or data_still_supports_entry or band_reading_locked
            ):
                target = self._settings.paper_exit_final
                updated = updated.model_copy(update={"exit_order_price": target})
                exit_depth = book.bid_depth_at_or_above(target)
                immediate_bid_ready = False
            if self._settings.paper_stop_loss_enabled and confirmation_elapsed:
                if (
                    data_still_supports_entry
                    or band_reading_locked
                    or (forecast_data_still_supports_entry and not drawdown_breached)
                ):
                    stop_loss_since = None
                elif drawdown_breached or (
                    fresh_post_entry_book
                    and best_bid is not None
                    and best_bid <= self._settings.paper_stop_loss_price
                ):
                    # Either the forecast-lane band was breached on both sides
                    # of the book, or the deep absolute floor was hit (which
                    # needs no repricing proof: a bid that low is the loss).
                    if stop_loss_since is None:
                        stop_loss_since = now
                    elapsed = (now - stop_loss_since).total_seconds()
                    stop_loss_ready = (
                        elapsed >= self._settings.paper_stop_loss_confirmation_seconds
                    )
                elif fresh_post_entry_book:
                    stop_loss_since = None
            updated = updated.model_copy(update={"stop_loss_since": stop_loss_since})
            if stop_loss_ready and best_bid is not None:
                if entered_on_seal or drawdown <= 0 or best_bid >= stop_floor:
                    self._close(
                        market_id,
                        updated,
                        updated.shares,
                        best_bid,
                        now,
                        "stop_loss_protective_exit",
                    )
                    closed += 1
                    continue
                # Air pocket under the band (Miami 2026-09-14: bid 0.51 under
                # an entry at 0.97): do not dump into it. Rest the exit at the
                # floor instead; `immediate_bid_ready` below sells the moment
                # a real buyer reaches it, and the target snaps back to 0.99
                # if the breach clears first.
                if target > stop_floor:
                    target = stop_floor
                    updated = updated.model_copy(
                        update={"exit_order_price": target, "exit_status": "stop_resting_at_floor"}
                    )
                    self.positions[market_id] = updated
                    continue
            if not confirmation_elapsed:
                exit_status = "confirming_entry"
            elif not fresh_post_entry_book:
                exit_status = "waiting_fresh_book"
            elif target < self._settings.paper_exit_final and not immediate_bid_ready:
                exit_status = "stop_resting_at_floor"
            elif immediate_bid_ready:
                # This is an executable FOK-style path. The passive ask queue
                # shown in telemetry is irrelevant once a complete real bid
                # is visible; waiting for a maker trade would add latency.
                exit_status = "executable_0.99_taker"
            elif best_bid is None or best_bid < target:
                exit_status = "waiting_buyer_0.99"
            elif exit_depth < updated.shares:
                exit_status = "waiting_full_depth_0.99"
            else:
                exit_status = "executable_0.99"
            updated = updated.model_copy(update={"exit_status": exit_status})
            if immediate_bid_ready:
                # Liquidate the complete position only at the reference's
                # final target after a separately refreshed book confirms the
                # FOK-sized buyer. The entry snapshot cannot fill both legs.
                floored = target < self._settings.paper_exit_final
                self._close(
                    market_id,
                    updated,
                    updated.shares,
                    (best_bid if floored and best_bid is not None else target),
                    now,
                    "stop_loss_limit_exit" if floored else "full_exit_0.99",
                )
                closed += 1
            else:
                self.positions[market_id] = updated
        return closed

    def _close(
        self,
        market_id: str,
        position: PaperPosition,
        shares: Decimal,
        price: Decimal,
        now: datetime,
        reason: str,
        *,
        taker: bool = True,
    ) -> None:
        if shares <= 0:
            return
        allocated_cost = position.cost_basis * shares / position.shares
        allocated_entry_fee = position.entry_fees * shares / position.shares
        exit_fee = self._exit_fee(position, shares, price, now) if taker else Decimal(0)
        proceeds = shares * price - exit_fee
        pnl = proceeds - allocated_cost
        self.cash += proceeds
        self.realized_pnl += pnl
        self.high_water_realized_profit = max(
            self.high_water_realized_profit, self.realized_pnl, Decimal(0)
        )
        self.wins += int(pnl > 0)
        self.losses += int(pnl < 0)
        self.fills_today += 1
        self._record_ladder_outcome(pnl)
        self.closed_trades.append(
            PaperClosedTrade(
                trade_id=self._id(market_id, now.isoformat(), str(shares)),
                market_id=market_id,
                token_id=position.token_id,
                title=position.title,
                city=position.city,
                target_date=position.target_date,
                outcome=position.outcome,
                entry_average=position.average_entry,
                exit_price=price,
                shares=shares,
                pnl=pnl,
                closed_at=now,
                reason=reason,
                opened_at=position.opened_at,
                hold_seconds=Decimal(str((now - position.opened_at).total_seconds())),
                entry_fee=allocated_entry_fee,
                exit_fee=exit_fee,
                station_id=position.station_id,
                model_probability=position.model_probability,
                first_mover_tier=position.first_mover_tier,
                confirming_sources=position.confirming_sources,
            )
        )
        trade = self.closed_trades[-1]
        self.analytics.observe_exit(
            trial_id=position.position_id,
            city=trade.city,
            station_id=trade.station_id,
            entry_price=trade.entry_average,
            exit_price=trade.exit_price,
            hold_seconds=trade.hold_seconds,
        )
        if reason in {"market_resolution_win", "market_resolution_loss"}:
            self.analytics.observe_resolution(
                probability=trade.model_probability,
                city=trade.city,
                station_id=trade.station_id,
                success=price >= Decimal("1"),
            )
        remaining = position.shares - shares
        if remaining <= 0:
            del self.positions[market_id]
        else:
            remaining_cost = position.cost_basis - allocated_cost
            remaining_entry_fees = position.entry_fees - allocated_entry_fee
            self.positions[market_id] = position.model_copy(
                update={
                    "shares": remaining,
                    "cost_basis": remaining_cost,
                    "entry_fees": remaining_entry_fees,
                    "mark_price": price,
                    "unrealized_pnl": remaining * price
                    - self._exit_fee(position, remaining, price, now)
                    - remaining_cost,
                    "realized_pnl": position.realized_pnl + pnl,
                    "first_exit_completed": True,
                }
            )
