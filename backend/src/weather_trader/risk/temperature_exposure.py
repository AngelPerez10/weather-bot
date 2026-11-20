from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from itertools import pairwise

from weather_trader.signals.temperature_market import QuestionTemperatureRange


@dataclass(frozen=True)
class TemperatureExposure:
    represented: QuestionTemperatureRange | None
    outcome: str
    shares: Decimal
    cost: Decimal
    pending: bool = False

    def loss_at(self, temperature: Decimal) -> Decimal:
        if self.represented is None:
            return self.cost
        lower, upper = self.represented.lower, self.represented.upper
        inside = (lower is None or temperature >= lower) and (upper is None or temperature <= upper)
        wins = inside == (self.outcome == "Yes")
        loss = self.cost - (self.shares if wins else Decimal(0))
        # A resting hedge is only committed when it fills. Its possible payout
        # must never reduce risk already present in the portfolio.
        return max(Decimal(0), loss) if self.pending else loss


def worst_temperature_loss(exposures: list[TemperatureExposure]) -> Decimal:
    groups: dict[tuple[str, str], list[TemperatureExposure]] = defaultdict(list)
    total = Decimal(0)
    for item in exposures:
        if item.represented is None:
            total += item.cost
        else:
            groups[(item.represented.kind, item.represented.unit)].append(item)
    for grouped in groups.values():
        bounds = sorted({
            edge for item in grouped if item.represented is not None
            for edge in (item.represented.lower, item.represented.upper) if edge is not None
        })
        # Payoffs are constant between inclusive range endpoints. Evaluate both
        # endpoints and each open interval, including both unbounded tails.
        temperatures = (
            [bounds[0] - 1, *bounds, *((a + b) / 2 for a, b in pairwise(bounds)), bounds[-1] + 1]
            if bounds else [Decimal(0)]
        )
        total += max(Decimal(0), max(sum(item.loss_at(value) for item in grouped) for value in temperatures))
    return total
