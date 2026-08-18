from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from weather_trader.risk import RiskDecision
from weather_trader.signals import SignalDecision


@dataclass(frozen=True)
class ShadowProposal:
    proposal_id: str
    market_id: str
    token_id: str
    generated_at: datetime
    expires_at: datetime
    limit_price: Decimal
    shares: Decimal
    expected_value: Decimal
    explanation: tuple[str, ...]
    status: str = "PROPOSED_NOT_SENT"


class ShadowProposalEngine:
    """Creates deterministic proposals and has no exchange or signer dependency."""

    def create(
        self,
        *,
        signal_id: str,
        market_id: str,
        token_id: str,
        generated_at: datetime,
        expires_at: datetime,
        limit_price: Decimal,
        shares: Decimal,
        signal: SignalDecision,
        risk: RiskDecision,
        explanation: tuple[str, ...],
    ) -> ShadowProposal | None:
        if not signal.allowed or not risk.allowed or expires_at <= generated_at:
            return None
        identity = f"{signal_id}|{market_id}|{token_id}|{limit_price}|{shares}"
        proposal_id = hashlib.sha256(identity.encode()).hexdigest()[:32]
        return ShadowProposal(
            proposal_id,
            market_id,
            token_id,
            generated_at,
            expires_at,
            limit_price,
            shares,
            signal.expected_value,
            explanation,
        )
