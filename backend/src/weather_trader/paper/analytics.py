from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation


def _city_key(city: str) -> str:
    return "city:" + " ".join(city.casefold().split())


def _station_key(station_id: str) -> str:
    return "station:" + station_id.strip().upper()


def _price_band(price: Decimal) -> str:
    if price < Decimal("0.85"):
        return "low"
    if price < Decimal("0.93"):
        return "mid"
    if price < Decimal("0.97"):
        return "high"
    return "near_99"


@dataclass
class CalibrationStats:
    count: int = 0
    successes: int = 0
    probability_sum: Decimal = Decimal(0)
    brier_sum: Decimal = Decimal(0)

    def observe(self, probability: Decimal, success: bool) -> None:
        probability = min(Decimal(1), max(Decimal(0), probability))
        actual = Decimal(1 if success else 0)
        self.count += 1
        self.successes += int(success)
        self.probability_sum += probability
        self.brier_sum += (probability - actual) ** 2

    @property
    def observed_rate(self) -> Decimal:
        return (
            Decimal(self.successes) / Decimal(self.count)
            if self.count
            else Decimal("0.5")
        )

    def dump(self) -> dict[str, object]:
        return {
            "count": self.count,
            "successes": self.successes,
            "probability_sum": str(self.probability_sum),
            "brier_sum": str(self.brier_sum),
        }

    @classmethod
    def load(cls, payload: object) -> CalibrationStats:
        if not isinstance(payload, dict):
            return cls()
        try:
            return cls(
                count=max(0, int(payload.get("count", 0))),
                successes=max(0, int(payload.get("successes", 0))),
                probability_sum=Decimal(str(payload.get("probability_sum", 0))),
                brier_sum=Decimal(str(payload.get("brier_sum", 0))),
            )
        except (TypeError, ValueError, InvalidOperation):
            return cls()


@dataclass
class ExitStats:
    completed: int = 0
    reached_99: int = 0
    quick_trials: int = 0
    quick_reached_99: int = 0
    hold_seconds_sum: Decimal = Decimal(0)
    quick_seconds_sum: Decimal = Decimal(0)
    quick_seconds: list[Decimal] = field(default_factory=list)

    def observe_completion(
        self,
        *,
        exit_price: Decimal,
        hold_seconds: Decimal,
    ) -> None:
        self.completed += 1
        self.hold_seconds_sum += max(Decimal(0), hold_seconds)
        if exit_price >= Decimal("0.99"):
            self.reached_99 += 1

    def observe_quick_trial(self, *, success: bool, elapsed_seconds: Decimal) -> None:
        self.quick_trials += 1
        if success:
            seconds = max(Decimal(0), elapsed_seconds)
            self.quick_reached_99 += 1
            self.quick_seconds_sum += seconds
            self.quick_seconds.append(seconds)
            self.quick_seconds = self.quick_seconds[-200:]

    def dump(self) -> dict[str, object]:
        return {
            "completed": self.completed,
            "reached_99": self.reached_99,
            "quick_trials": self.quick_trials,
            "quick_reached_99": self.quick_reached_99,
            "hold_seconds_sum": str(self.hold_seconds_sum),
            "quick_seconds_sum": str(self.quick_seconds_sum),
            "quick_seconds": [str(item) for item in self.quick_seconds[-200:]],
        }

    @classmethod
    def load(cls, payload: object) -> ExitStats:
        if not isinstance(payload, dict):
            return cls()
        try:
            quick_seconds = [
                Decimal(str(item))
                for item in payload.get("quick_seconds", [])
                if Decimal(str(item)) >= 0
            ]
            return cls(
                completed=max(0, int(payload.get("completed", 0))),
                reached_99=max(0, int(payload.get("reached_99", 0))),
                quick_trials=max(
                    0,
                    int(payload.get("quick_trials", payload.get("completed", 0))),
                ),
                quick_reached_99=max(0, int(payload.get("quick_reached_99", 0))),
                hold_seconds_sum=Decimal(str(payload.get("hold_seconds_sum", 0))),
                quick_seconds_sum=Decimal(
                    str(payload.get("quick_seconds_sum", sum(quick_seconds, Decimal(0))))
                ),
                quick_seconds=quick_seconds[-200:],
            )
        except (TypeError, ValueError, InvalidOperation):
            return cls()


class PaperAnalytics:
    """Persistent, conservative calibration and time-to-99 telemetry.

    Only authoritative resolutions update probability calibration. A normal
    0.99 exit updates execution telemetry but is never treated as proof that
    the weather prediction was correct.
    """

    quick_threshold_seconds = Decimal("30")
    minimum_calibration_samples = 8
    minimum_quick_samples = 20

    def __init__(self) -> None:
        self.calibration: dict[str, CalibrationStats] = {}
        self.exits: dict[str, ExitStats] = {}
        self.quick_trial_ids: list[str] = []
        self._quick_trial_id_set: set[str] = set()

    def calibrate(
        self, probability: Decimal, *, city: str, station_id: str
    ) -> tuple[Decimal, int, Decimal]:
        """Return calibrated probability, sample count and absolute correction."""

        keys = [_station_key(station_id), _city_key(city), "global"]
        usable = [self.calibration[key] for key in keys if self.calibration.get(key)]
        if not usable:
            return probability, 0, Decimal(0)
        # Station data is most specific; city and global observations provide a
        # stable prior while keeping a small sample from over-correcting.
        weighted_rate = Decimal(0)
        total_weight = Decimal(0)
        samples = 0
        for index, stats in enumerate(usable):
            samples += stats.count
            prior_weight = (Decimal("0.70"), Decimal("0.20"), Decimal("0.10"))[min(index, 2)]
            weight = prior_weight * min(Decimal(1), Decimal(stats.count) / Decimal(20))
            if weight:
                weighted_rate += weight * (
                    Decimal(stats.successes + 1) / Decimal(stats.count + 2)
                )
                total_weight += weight
        if not total_weight:
            return probability, samples, Decimal(0)
        target = weighted_rate / total_weight
        correction = max(Decimal("-0.05"), min(Decimal("0.05"), target - probability))
        adjusted = min(Decimal("0.9995"), max(Decimal("0.0005"), probability + correction))
        return adjusted, samples, abs(adjusted - probability)

    def observe_resolution(
        self, *, probability: Decimal, city: str, station_id: str, success: bool
    ) -> None:
        for key in (_station_key(station_id), _city_key(city), "global"):
            self.calibration.setdefault(key, CalibrationStats()).observe(
                probability, success
            )

    def quick_exit_estimate(
        self, *, city: str, station_id: str, entry_price: Decimal
    ) -> tuple[Decimal, Decimal, int]:
        band = _price_band(entry_price)
        keys = [
            f"{_station_key(station_id)}|{band}",
            f"{_city_key(city)}|{band}",
            f"global|{band}",
            "global",
        ]
        usable = [self.exits[key] for key in keys if self.exits.get(key)]
        if not usable:
            return Decimal("0.25"), Decimal("900"), 0
        weighted_probability = Decimal(0)
        total_weight = Decimal(0)
        samples = 0
        weighted_seconds = Decimal(0)
        for index, stats in enumerate(usable):
            samples = max(samples, stats.quick_trials)
            weight = (Decimal("0.70"), Decimal("0.20"), Decimal("0.08"), Decimal("0.02"))[min(index, 3)]
            weight *= min(Decimal(1), Decimal(stats.quick_trials) / Decimal(20))
            if not weight:
                continue
            # Beta(1,3) keeps a no-data or tiny-data group from claiming that a
            # fast 0.99 exit is likely. Open positions that miss the 30-second
            # window are recorded as failures, eliminating survivorship bias.
            weighted_probability += weight * Decimal(stats.quick_reached_99 + 1) / Decimal(
                stats.quick_trials + 4
            )
            failures = max(0, stats.quick_trials - stats.quick_reached_99)
            weighted_seconds += weight * (
                min(
                    Decimal("900"),
                    (
                        stats.quick_seconds_sum
                        + Decimal(failures) * Decimal("900")
                    )
                    / Decimal(stats.quick_trials),
                )
                if stats.quick_trials
                else Decimal("900")
            )
            total_weight += weight
        if not total_weight:
            return Decimal("0.25"), Decimal("900"), samples
        return (
            min(Decimal("0.999"), weighted_probability / total_weight),
            weighted_seconds / total_weight,
            samples,
        )

    def observe_exit(
        self,
        *,
        trial_id: str,
        city: str,
        station_id: str,
        entry_price: Decimal,
        exit_price: Decimal,
        hold_seconds: Decimal,
    ) -> None:
        band = _price_band(entry_price)
        keys = (
            f"{_station_key(station_id)}|{band}",
            f"{_city_key(city)}|{band}",
            f"global|{band}",
            "global",
        )
        for key in keys:
            self.exits.setdefault(key, ExitStats()).observe_completion(
                exit_price=exit_price,
                hold_seconds=hold_seconds,
            )
        self._observe_quick_trial(
            trial_id=trial_id,
            keys=keys,
            success=(
                exit_price >= Decimal("0.99")
                and hold_seconds <= self.quick_threshold_seconds
            ),
            elapsed_seconds=hold_seconds,
        )

    def observe_quick_timeout(
        self,
        *,
        trial_id: str,
        city: str,
        station_id: str,
        entry_price: Decimal,
        elapsed_seconds: Decimal,
    ) -> bool:
        if elapsed_seconds < self.quick_threshold_seconds:
            return False
        band = _price_band(entry_price)
        return self._observe_quick_trial(
            trial_id=trial_id,
            keys=(
                f"{_station_key(station_id)}|{band}",
                f"{_city_key(city)}|{band}",
                f"global|{band}",
                "global",
            ),
            success=False,
            elapsed_seconds=self.quick_threshold_seconds,
        )

    def _observe_quick_trial(
        self,
        *,
        trial_id: str,
        keys: tuple[str, ...],
        success: bool,
        elapsed_seconds: Decimal,
    ) -> bool:
        if not trial_id or trial_id in self._quick_trial_id_set:
            return False
        self.quick_trial_ids.append(trial_id)
        self._quick_trial_id_set.add(trial_id)
        if len(self.quick_trial_ids) > 5000:
            expired = self.quick_trial_ids[:-5000]
            self.quick_trial_ids = self.quick_trial_ids[-5000:]
            self._quick_trial_id_set.difference_update(expired)
        for key in keys:
            self.exits.setdefault(key, ExitStats()).observe_quick_trial(
                success=success,
                elapsed_seconds=elapsed_seconds,
            )
        return True

    def snapshot(self) -> dict[str, object]:
        return {
            "calibration": {key: value.dump() for key, value in self.calibration.items()},
            "exits": {key: value.dump() for key, value in self.exits.items()},
            "quick_trial_ids": self.quick_trial_ids[-5000:],
        }

    def restore(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        raw_calibration = payload.get("calibration", {})
        raw_exits = payload.get("exits", {})
        raw_trial_ids = payload.get("quick_trial_ids", [])
        if isinstance(raw_calibration, dict):
            self.calibration = {
                str(key): CalibrationStats.load(value)
                for key, value in raw_calibration.items()
            }
        if isinstance(raw_exits, dict):
            self.exits = {
                str(key): ExitStats.load(value) for key, value in raw_exits.items()
            }
        if isinstance(raw_trial_ids, list):
            self.quick_trial_ids = [str(item) for item in raw_trial_ids[-5000:]]
            self._quick_trial_id_set = set(self.quick_trial_ids)

    def metrics(self) -> dict[str, object]:
        calibration_samples = sum(item.count for item in self.calibration.values())
        calibration_brier = sum(
            (item.brier_sum for item in self.calibration.values()), Decimal(0)
        )
        calibration_count = sum(item.count for item in self.calibration.values())
        global_stats = self.exits.get("global", ExitStats())
        return {
            "calibration_samples": calibration_samples,
            "calibration_brier": (
                float(calibration_brier / Decimal(calibration_count))
                if calibration_count
                else None
            ),
            "calibration_groups": len(self.calibration),
            "execution_groups": len(self.exits),
            "execution_samples": global_stats.completed,
            "quick_exit_samples": global_stats.quick_trials,
            "quick_exit_successes": global_stats.quick_reached_99,
            "quick_exit_failures": max(
                0, global_stats.quick_trials - global_stats.quick_reached_99
            ),
        }
