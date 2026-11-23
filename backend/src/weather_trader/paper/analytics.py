from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation


QUICK_EXIT_HORIZONS_SECONDS = (5, 15, 60, 300)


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
    horizon_trials: dict[str, int] = field(default_factory=dict)
    horizon_reached_99: dict[str, int] = field(default_factory=dict)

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

    def observe_horizon_trial(self, *, horizon_seconds: int, success: bool) -> None:
        key = str(horizon_seconds)
        self.horizon_trials[key] = self.horizon_trials.get(key, 0) + 1
        if success:
            self.horizon_reached_99[key] = self.horizon_reached_99.get(key, 0) + 1

    def dump(self) -> dict[str, object]:
        return {
            "completed": self.completed,
            "reached_99": self.reached_99,
            "quick_trials": self.quick_trials,
            "quick_reached_99": self.quick_reached_99,
            "hold_seconds_sum": str(self.hold_seconds_sum),
            "quick_seconds_sum": str(self.quick_seconds_sum),
            "quick_seconds": [str(item) for item in self.quick_seconds[-200:]],
            "horizon_trials": dict(self.horizon_trials),
            "horizon_reached_99": dict(self.horizon_reached_99),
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
                    int(
                        payload.get("quick_trials")
                        or payload.get("completed")
                        or 0
                    ),
                ),
                quick_reached_99=max(0, int(payload.get("quick_reached_99", 0))),
                hold_seconds_sum=Decimal(str(payload.get("hold_seconds_sum", 0))),
                quick_seconds_sum=Decimal(
                    str(payload.get("quick_seconds_sum", sum(quick_seconds, Decimal(0))))
                ),
                quick_seconds=quick_seconds[-200:],
                horizon_trials={
                    str(key): max(0, int(value))
                    for key, value in dict(payload.get("horizon_trials", {})).items()
                },
                horizon_reached_99={
                    str(key): max(0, int(value))
                    for key, value in dict(payload.get("horizon_reached_99", {})).items()
                },
            )
        except (TypeError, ValueError, InvalidOperation):
            return cls()


@dataclass(frozen=True)
class PassiveExitTrial:
    trial_id: str
    token_id: str
    city: str
    station_id: str
    entry_price: Decimal
    started_at: datetime
    context_key: str

    def dump(self) -> dict[str, str]:
        return {
            "trial_id": self.trial_id,
            "token_id": self.token_id,
            "city": self.city,
            "station_id": self.station_id,
            "entry_price": str(self.entry_price),
            "started_at": self.started_at.isoformat(),
            "context_key": self.context_key,
        }

    @classmethod
    def load(cls, payload: object) -> PassiveExitTrial | None:
        if not isinstance(payload, dict):
            return None
        try:
            return cls(
                trial_id=str(payload["trial_id"]),
                token_id=str(payload["token_id"]),
                city=str(payload["city"]),
                station_id=str(payload["station_id"]),
                entry_price=Decimal(str(payload["entry_price"])),
                started_at=datetime.fromisoformat(str(payload["started_at"])),
                context_key=str(payload.get("context_key", "")),
            )
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return None


def _exit_keys(
    *, city: str, station_id: str, entry_price: Decimal, context_key: str = ""
) -> tuple[str, ...]:
    band = _price_band(entry_price)
    context = (
        (f"burst:{context_key}|{band}", f"burst:{context_key}")
        if context_key
        else ()
    )
    return (
        *context,
        f"{_station_key(station_id)}|{band}",
        f"{_city_key(city)}|{band}",
        f"global|{band}",
        "global",
    )


class PaperAnalytics:
    """Persistent, conservative calibration and time-to-99 telemetry.

    Only authoritative resolutions update probability calibration. A normal
    0.99 exit updates execution telemetry but is never treated as proof that
    the weather prediction was correct.
    """

    quick_threshold_seconds = Decimal("30")
    minimum_calibration_samples = 8
    minimum_quick_samples = 20
    # Version 2 conditions passive trials on high-confidence actionable book
    # snapshots. Older checkpoints sampled every inert candidate and therefore
    # cannot be mixed with the corrected denominator.
    passive_schema_version = 2

    def __init__(self) -> None:
        self.calibration: dict[str, CalibrationStats] = {}
        # Execution fills are retained for audit only. Entry decisions use the
        # passive store, which observes every candidate without risking paper
        # capital or introducing selection bias from positions we chose.
        self.exits: dict[str, ExitStats] = {}
        self.passive_exits: dict[str, ExitStats] = {}
        self.passive_trials: dict[str, PassiveExitTrial] = {}
        self._passive_trial_keys_by_token: dict[str, set[str]] = {}
        self.passive_started = 0
        self.passive_successes = 0
        self.passive_expired = 0
        self.quick_trial_ids: list[str] = []
        self._quick_trial_id_set: set[str] = set()
        self.horizon_trial_ids: list[str] = []
        self._horizon_trial_id_set: set[str] = set()

    # Probability bands calibrated independently (2026-11-23 review): one hit
    # rate per station used to pull every probability toward it, so 20 wins at
    # 0.97 lifted a raw 0.90 to 0.95 (past the entry floor) and cut a sealed
    # 0.999 under the 0.997 strict bar. A band is corrected only by results
    # observed in that same band.
    _calibration_band_edges = (
        Decimal("0.80"),
        Decimal("0.90"),
        Decimal("0.95"),
        Decimal("0.98"),
        Decimal("0.99"),
    )
    # Asymmetric on purpose: a losing record may cut up to 5 points, a clean
    # one adds at most 1 -- twenty wins at 0.95 are not evidence of 0.995.
    _max_upward_correction = Decimal("0.01")
    _max_downward_correction = Decimal("0.05")

    @classmethod
    def _calibration_band(cls, probability: Decimal) -> str:
        lower = Decimal(0)
        for edge in cls._calibration_band_edges:
            if probability < edge:
                return f"p{lower}-{edge}"
            lower = edge
        return f"p{lower}-1"

    def calibrate(
        self, probability: Decimal, *, city: str, station_id: str
    ) -> tuple[Decimal, int, Decimal]:
        """Return calibrated probability, sample count and absolute correction."""

        band = self._calibration_band(probability)
        keys = [
            f"{key}|{band}" for key in (_station_key(station_id), _city_key(city), "global")
        ]
        usable = [
            (self.calibration[key], weight)
            for key, weight in zip(keys, map(Decimal, ("0.70", "0.20", "0.10")), strict=True)
            if key in self.calibration and self.calibration[key].count
        ]
        if not usable:
            return probability, 0, Decimal(0)
        # Station data is most specific; city and global observations provide a
        # stable prior. The observed rate is smoothed towards the mean
        # probability the model itself claimed for those trades, and the
        # correction is scaled by the sample-size ramp, so a handful of results
        # nudges and only a real track record (20+ resolutions in the band) can
        # move the full amount. (2026-09-11: a single Guangzhou win once cut
        # every probability by 0.05 because neither safeguard existed.)
        weighted_rate = Decimal(0)
        total_weight = Decimal(0)
        samples = max(stats.count for stats, _ in usable)
        for stats, prior_weight in usable:
            weight = prior_weight * min(Decimal(1), Decimal(stats.count) / Decimal(20))
            if weight:
                claimed = stats.probability_sum / Decimal(stats.count)
                weighted_rate += weight * (
                    (Decimal(stats.successes) + 2 * claimed) / Decimal(stats.count + 2)
                )
                total_weight += weight
        if not total_weight:
            return probability, samples, Decimal(0)
        target = weighted_rate / total_weight
        correction = total_weight * max(
            -self._max_downward_correction,
            min(self._max_upward_correction, target - probability),
        )
        adjusted = min(Decimal("0.9995"), max(Decimal("0.0005"), probability + correction))
        return adjusted, samples, abs(adjusted - probability)

    def observe_resolution(
        self, *, probability: Decimal, city: str, station_id: str, success: bool
    ) -> None:
        band = self._calibration_band(probability)
        for key in (_station_key(station_id), _city_key(city), "global"):
            # The unbanded totals feed /healthz metrics only.
            self.calibration.setdefault(key, CalibrationStats()).observe(
                probability, success
            )
            self.calibration.setdefault(f"{key}|{band}", CalibrationStats()).observe(
                probability, success
            )

    def quick_exit_estimate(
        self, *, city: str, station_id: str, entry_price: Decimal
    ) -> tuple[Decimal, Decimal, int]:
        return self._quick_exit_estimate(
            self.exits,
            city=city,
            station_id=station_id,
            entry_price=entry_price,
        )

    def passive_exit_estimate(
        self,
        *,
        city: str,
        station_id: str,
        entry_price: Decimal,
        context_key: str,
    ) -> tuple[Decimal, Decimal, int]:
        return self._quick_exit_estimate(
            self.passive_exits,
            city=city,
            station_id=station_id,
            entry_price=entry_price,
            context_key=context_key,
        )

    @staticmethod
    def _quick_exit_estimate(
        stats_store: dict[str, ExitStats],
        *,
        city: str,
        station_id: str,
        entry_price: Decimal,
        context_key: str = "",
    ) -> tuple[Decimal, Decimal, int]:
        keys = _exit_keys(
            city=city,
            station_id=station_id,
            entry_price=entry_price,
            context_key=context_key,
        )
        usable = [stats_store[key] for key in keys if stats_store.get(key)]
        if not usable:
            return Decimal("0.25"), Decimal("900"), 0
        weighted_probability = Decimal(0)
        total_weight = Decimal(0)
        samples = 0
        weighted_seconds = Decimal(0)
        for index, stats in enumerate(usable):
            samples = max(samples, stats.quick_trials)
            weights = (
                Decimal("0.45"),
                Decimal("0.20"),
                Decimal("0.15"),
                Decimal("0.10"),
                Decimal("0.07"),
                Decimal("0.03"),
            )
            weight = weights[min(index, len(weights) - 1)]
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

    def quick_exit_horizon_estimates(
        self, *, city: str, station_id: str, entry_price: Decimal
    ) -> dict[int, tuple[Decimal, int]]:
        return self._quick_exit_horizon_estimates(
            self.exits,
            city=city,
            station_id=station_id,
            entry_price=entry_price,
        )

    def passive_exit_horizon_estimates(
        self,
        *,
        city: str,
        station_id: str,
        entry_price: Decimal,
        context_key: str,
    ) -> dict[int, tuple[Decimal, int]]:
        return self._quick_exit_horizon_estimates(
            self.passive_exits,
            city=city,
            station_id=station_id,
            entry_price=entry_price,
            context_key=context_key,
        )

    @staticmethod
    def _quick_exit_horizon_estimates(
        stats_store: dict[str, ExitStats],
        *,
        city: str,
        station_id: str,
        entry_price: Decimal,
        context_key: str = "",
    ) -> dict[int, tuple[Decimal, int]]:
        """Estimate reaching 0.99 within several live-execution horizons."""

        keys = _exit_keys(
            city=city,
            station_id=station_id,
            entry_price=entry_price,
            context_key=context_key,
        )
        priors = {
            5: Decimal("0.05"),
            15: Decimal("0.10"),
            60: Decimal("0.20"),
            300: Decimal("0.35"),
        }
        estimates: dict[int, tuple[Decimal, int]] = {}
        previous_probability = Decimal(0)
        for horizon in QUICK_EXIT_HORIZONS_SECONDS:
            weighted_probability = Decimal(0)
            total_weight = Decimal(0)
            samples = 0
            for index, key in enumerate(keys):
                stats = stats_store.get(key)
                if stats is None:
                    continue
                horizon_key = str(horizon)
                trials = stats.horizon_trials.get(horizon_key, 0)
                successes = min(
                    trials,
                    stats.horizon_reached_99.get(horizon_key, 0),
                )
                samples = max(samples, trials)
                weights = (
                    Decimal("0.45"),
                    Decimal("0.20"),
                    Decimal("0.15"),
                    Decimal("0.10"),
                    Decimal("0.07"),
                    Decimal("0.03"),
                )
                weight = weights[min(index, len(weights) - 1)]
                weight *= min(Decimal(1), Decimal(trials) / Decimal(20))
                if not weight:
                    continue
                prior_weight = Decimal(4)
                posterior = (
                    Decimal(successes) + priors[horizon] * prior_weight
                ) / (Decimal(trials) + prior_weight)
                weighted_probability += weight * posterior
                total_weight += weight
            probability = (
                weighted_probability / total_weight if total_weight else priors[horizon]
            )
            # A longer horizon cannot have lower cumulative probability than a
            # shorter one, even while individual sparse groups are noisy.
            probability = min(Decimal("0.999"), max(previous_probability, probability))
            estimates[horizon] = (probability, samples)
            previous_probability = probability
        return estimates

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
        for horizon in QUICK_EXIT_HORIZONS_SECONDS:
            self._observe_horizon_trial(
                trial_id=trial_id,
                keys=keys,
                horizon_seconds=horizon,
                success=(
                    exit_price >= Decimal("0.99")
                    and hold_seconds <= Decimal(horizon)
                ),
            )

    def observe_exit_horizons(
        self,
        *,
        trial_id: str,
        city: str,
        station_id: str,
        entry_price: Decimal,
        exit_price: Decimal,
        hold_seconds: Decimal,
    ) -> None:
        """Backfill horizon telemetry without duplicating legacy exit totals."""

        band = _price_band(entry_price)
        keys = (
            f"{_station_key(station_id)}|{band}",
            f"{_city_key(city)}|{band}",
            f"global|{band}",
            "global",
        )
        for horizon in QUICK_EXIT_HORIZONS_SECONDS:
            self._observe_horizon_trial(
                trial_id=trial_id,
                keys=keys,
                horizon_seconds=horizon,
                success=(
                    exit_price >= Decimal("0.99")
                    and hold_seconds <= Decimal(horizon)
                ),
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

    def observe_horizon_timeouts(
        self,
        *,
        trial_id: str,
        city: str,
        station_id: str,
        entry_price: Decimal,
        elapsed_seconds: Decimal,
    ) -> bool:
        band = _price_band(entry_price)
        keys = (
            f"{_station_key(station_id)}|{band}",
            f"{_city_key(city)}|{band}",
            f"global|{band}",
            "global",
        )
        changed = False
        for horizon in QUICK_EXIT_HORIZONS_SECONDS:
            if elapsed_seconds < Decimal(horizon):
                continue
            changed = self._observe_horizon_trial(
                trial_id=trial_id,
                keys=keys,
                horizon_seconds=horizon,
                success=False,
            ) or changed
        return changed

    def observe_passive_candidate(
        self,
        *,
        token_id: str,
        city: str,
        station_id: str,
        entry_price: Decimal,
        exit_bid_depth: Decimal,
        minimum_exit_shares: Decimal,
        observed_at: datetime,
        context_key: str,
        max_contexts_per_token: int = 8,
        start_new_trial: bool = True,
    ) -> bool:
        """Advance a public time-to-99 trial and optionally start a new one.

        Existing trials are always evaluated so a later 0.99 bid is recorded.
        The caller can restrict new trials to actionable snapshots instead of
        repeatedly labeling every inert book as a failed burst.
        """

        changed = False
        token_trials = [
            (trial_key, self.passive_trials[trial_key])
            for trial_key in tuple(
                self._passive_trial_keys_by_token.get(token_id, ())
            )
            if trial_key in self.passive_trials
        ]
        for trial_key, trial in token_trials:
            elapsed = Decimal(
                str(max(0.0, (observed_at - trial.started_at).total_seconds()))
            )
            keys = _exit_keys(
                city=trial.city,
                station_id=trial.station_id,
                entry_price=trial.entry_price,
                context_key=trial.context_key,
            )
            if exit_bid_depth >= minimum_exit_shares:
                changed = self._observe_quick_trial(
                    trial_id=trial.trial_id,
                    keys=keys,
                    success=elapsed <= self.quick_threshold_seconds,
                    elapsed_seconds=elapsed,
                    stats_store=self.passive_exits,
                ) or changed
                for horizon in QUICK_EXIT_HORIZONS_SECONDS:
                    changed = self._observe_horizon_trial(
                        trial_id=trial.trial_id,
                        keys=keys,
                        horizon_seconds=horizon,
                        success=elapsed <= Decimal(horizon),
                        stats_store=self.passive_exits,
                    ) or changed
                self.passive_trials.pop(trial_key, None)
                self._passive_trial_keys_by_token.get(token_id, set()).discard(
                    trial_key
                )
                self.passive_successes += 1
                changed = True
                continue

            if elapsed >= self.quick_threshold_seconds:
                changed = self._observe_quick_trial(
                    trial_id=trial.trial_id,
                    keys=keys,
                    success=False,
                    elapsed_seconds=self.quick_threshold_seconds,
                    stats_store=self.passive_exits,
                ) or changed
            for horizon in QUICK_EXIT_HORIZONS_SECONDS:
                if elapsed < Decimal(horizon):
                    continue
                changed = self._observe_horizon_trial(
                    trial_id=trial.trial_id,
                    keys=keys,
                    horizon_seconds=horizon,
                    success=False,
                    stats_store=self.passive_exits,
                ) or changed
            if elapsed >= Decimal(max(QUICK_EXIT_HORIZONS_SECONDS)):
                self.passive_trials.pop(trial_key, None)
                self._passive_trial_keys_by_token.get(token_id, set()).discard(
                    trial_key
                )
                self.passive_expired += 1
                changed = True

        active_key = f"{token_id}|{context_key}"
        active_token_keys = self._passive_trial_keys_by_token.get(token_id, set())
        if active_key not in self.passive_trials and len(active_token_keys) >= max(
            1, max_contexts_per_token
        ):
            lowest_priority_key = min(
                active_token_keys,
                key=lambda key: (
                    self.passive_trials[key].context_key.count("1"),
                    self.passive_trials[key].started_at,
                ),
            )
            lowest_priority = self.passive_trials[lowest_priority_key]
            if context_key.count("1") > lowest_priority.context_key.count("1"):
                self.passive_trials.pop(lowest_priority_key, None)
                active_token_keys.discard(lowest_priority_key)
        if (
            start_new_trial
            and active_key not in self.passive_trials
            and len(active_token_keys) < max(1, max_contexts_per_token)
            and Decimal(0) < entry_price < Decimal("0.99")
            and exit_bid_depth < minimum_exit_shares
        ):
            trial_id = (
                f"passive:{token_id}:{context_key}:{observed_at.isoformat()}"
            )
            self.passive_trials[active_key] = PassiveExitTrial(
                trial_id=trial_id,
                token_id=token_id,
                city=city,
                station_id=station_id,
                entry_price=entry_price,
                started_at=observed_at,
                context_key=context_key,
            )
            self._passive_trial_keys_by_token.setdefault(token_id, set()).add(
                active_key
            )
            self.passive_started += 1
            changed = True
        return changed

    def _observe_horizon_trial(
        self,
        *,
        trial_id: str,
        keys: tuple[str, ...],
        horizon_seconds: int,
        success: bool,
        stats_store: dict[str, ExitStats] | None = None,
    ) -> bool:
        horizon_trial_id = f"{trial_id}@{horizon_seconds}s"
        if not trial_id or horizon_trial_id in self._horizon_trial_id_set:
            return False
        self.horizon_trial_ids.append(horizon_trial_id)
        self._horizon_trial_id_set.add(horizon_trial_id)
        if len(self.horizon_trial_ids) > 20_000:
            expired = self.horizon_trial_ids[:-20_000]
            self.horizon_trial_ids = self.horizon_trial_ids[-20_000:]
            self._horizon_trial_id_set.difference_update(expired)
        target = self.exits if stats_store is None else stats_store
        for key in keys:
            target.setdefault(key, ExitStats()).observe_horizon_trial(
                horizon_seconds=horizon_seconds,
                success=success,
            )
        return True

    def _observe_quick_trial(
        self,
        *,
        trial_id: str,
        keys: tuple[str, ...],
        success: bool,
        elapsed_seconds: Decimal,
        stats_store: dict[str, ExitStats] | None = None,
    ) -> bool:
        if not trial_id or trial_id in self._quick_trial_id_set:
            return False
        self.quick_trial_ids.append(trial_id)
        self._quick_trial_id_set.add(trial_id)
        if len(self.quick_trial_ids) > 5000:
            expired = self.quick_trial_ids[:-5000]
            self.quick_trial_ids = self.quick_trial_ids[-5000:]
            self._quick_trial_id_set.difference_update(expired)
        target = self.exits if stats_store is None else stats_store
        for key in keys:
            target.setdefault(key, ExitStats()).observe_quick_trial(
                success=success,
                elapsed_seconds=elapsed_seconds,
            )
        return True

    def snapshot(self) -> dict[str, object]:
        return {
            "passive_schema_version": self.passive_schema_version,
            "calibration": {key: value.dump() for key, value in self.calibration.items()},
            "exits": {key: value.dump() for key, value in self.exits.items()},
            "passive_exits": {
                key: value.dump() for key, value in self.passive_exits.items()
            },
            "passive_trials": {
                key: value.dump() for key, value in self.passive_trials.items()
            },
            "passive_started": self.passive_started,
            "passive_successes": self.passive_successes,
            "passive_expired": self.passive_expired,
            "quick_trial_ids": self.quick_trial_ids[-5000:],
            "horizon_trial_ids": self.horizon_trial_ids[-20_000:],
        }

    def restore(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        raw_calibration = payload.get("calibration", {})
        raw_exits = payload.get("exits", {})
        raw_passive_exits = payload.get("passive_exits", {})
        raw_passive_trials = payload.get("passive_trials", {})
        raw_trial_ids = payload.get("quick_trial_ids", [])
        raw_horizon_trial_ids = payload.get("horizon_trial_ids", [])
        if isinstance(raw_calibration, dict):
            self.calibration = {
                str(key): CalibrationStats.load(value)
                for key, value in raw_calibration.items()
            }
        if isinstance(raw_exits, dict):
            self.exits = {
                str(key): ExitStats.load(value) for key, value in raw_exits.items()
            }
        try:
            passive_schema_version = int(payload.get("passive_schema_version", 0))
        except (TypeError, ValueError):
            passive_schema_version = 0
        passive_schema_current = passive_schema_version == self.passive_schema_version
        if passive_schema_current and isinstance(raw_passive_exits, dict):
            self.passive_exits = {
                str(key): ExitStats.load(value)
                for key, value in raw_passive_exits.items()
            }
        else:
            self.passive_exits = {}
        if passive_schema_current and isinstance(raw_passive_trials, dict):
            restored_trials = (
                (str(key), PassiveExitTrial.load(value))
                for key, value in raw_passive_trials.items()
            )
            self.passive_trials = {
                key: trial for key, trial in restored_trials if trial is not None
            }
            self._passive_trial_keys_by_token = {}
            for key, trial in self.passive_trials.items():
                self._passive_trial_keys_by_token.setdefault(
                    trial.token_id, set()
                ).add(key)
        else:
            self.passive_trials = {}
            self._passive_trial_keys_by_token = {}
        try:
            self.passive_started = (
                max(0, int(payload.get("passive_started", 0)))
                if passive_schema_current
                else 0
            )
            self.passive_successes = (
                max(0, int(payload.get("passive_successes", 0)))
                if passive_schema_current
                else 0
            )
            self.passive_expired = (
                max(0, int(payload.get("passive_expired", 0)))
                if passive_schema_current
                else 0
            )
        except (TypeError, ValueError):
            self.passive_started = 0
            self.passive_successes = 0
            self.passive_expired = 0
        if isinstance(raw_trial_ids, list):
            self.quick_trial_ids = [str(item) for item in raw_trial_ids[-5000:]]
            self._quick_trial_id_set = set(self.quick_trial_ids)
        if isinstance(raw_horizon_trial_ids, list):
            self.horizon_trial_ids = [
                str(item) for item in raw_horizon_trial_ids[-20_000:]
            ]
            self._horizon_trial_id_set = set(self.horizon_trial_ids)

    def metrics(self) -> dict[str, int | float | None]:
        calibration = self.calibration.get("global", CalibrationStats())
        global_stats = self.exits.get("global", ExitStats())
        passive_global_stats = self.passive_exits.get("global", ExitStats())
        metrics: dict[str, int | float | None] = {
            "calibration_samples": calibration.count,
            "calibration_brier": (
                float(calibration.brier_sum / Decimal(calibration.count))
                if calibration.count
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
            "passive_active_trials": len(self.passive_trials),
            "passive_started": self.passive_started,
            "passive_successes": self.passive_successes,
            "passive_expired": self.passive_expired,
            "passive_quick_exit_samples": passive_global_stats.quick_trials,
            "passive_quick_exit_successes": passive_global_stats.quick_reached_99,
        }
        for horizon in QUICK_EXIT_HORIZONS_SECONDS:
            key = str(horizon)
            trials = global_stats.horizon_trials.get(key, 0)
            successes = min(trials, global_stats.horizon_reached_99.get(key, 0))
            metrics[f"quick_exit_{horizon}s_samples"] = trials
            metrics[f"quick_exit_{horizon}s_successes"] = successes
            passive_trials = passive_global_stats.horizon_trials.get(key, 0)
            passive_successes = min(
                passive_trials,
                passive_global_stats.horizon_reached_99.get(key, 0),
            )
            metrics[f"passive_quick_exit_{horizon}s_samples"] = passive_trials
            metrics[f"passive_quick_exit_{horizon}s_successes"] = passive_successes
        return metrics
