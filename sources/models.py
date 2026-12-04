from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


@dataclass
class MatchEvent:
    """Normalized upcoming sporting event aggregated from multiple sources."""

    match_id: str
    sport: str  # "Футбол", "Баскетбол", "Хоккей", "Теннис"
    league: str
    home_team: str
    away_team: str
    start_time_utc: datetime
    sources: list[str] = field(default_factory=list)
    odds: dict[str, str] = field(default_factory=dict)
    home_record: str = ""
    away_record: str = ""
    home_form: str = ""
    away_form: str = ""
    standings_summary: str = ""
    external_predictions: list[str] = field(default_factory=list)
    extra_notes: list[str] = field(default_factory=list)
    # Internal provider identifiers for deeper enrichment
    provider_refs: dict[str, str] = field(default_factory=dict)

    @property
    def title(self) -> str:
        return f"{self.home_team} — {self.away_team}"

    def minutes_until_start(self, now_utc: datetime) -> float:
        return (self.start_time_utc - now_utc).total_seconds() / 60.0

    def richness_score(self) -> int:
        """Higher score means more stats/odds/predictions are available for AI analysis."""
        score = len(self.sources) * 3
        if self.odds:
            score += 5
        if self.external_predictions:
            score += len(self.external_predictions) * 4
        if self.home_form or self.away_form:
            score += 3
        if self.home_record or self.away_record:
            score += 2
        if self.standings_summary:
            score += 2
        if self.extra_notes:
            score += len(self.extra_notes)
        return score

    def to_analysis_prompt_block(self, now_utc: datetime, tz) -> str:
        local_dt = self.start_time_utc.astimezone(tz)
        mins = int(round(self.minutes_until_start(now_utc)))
        lines = [
            f"ID: {self.match_id}",
            f"Вид спорта: {self.sport} | Лига: {self.league}",
            f"Матч: {self.home_team} vs {self.away_team}",
            f"Начало: {local_dt.strftime('%Y-%m-%d %H:%M %Z')} (через {mins} мин, UTC {self.start_time_utc.strftime('%H:%M')})",
            f"Источники: {', '.join(self.sources) if self.sources else 'N/A'}",
        ]
        if self.odds:
            odds_str = ", ".join(f"{k}: {v}" for k, v in self.odds.items())
            lines.append(f"Коэффициенты: {odds_str}")
        if self.home_record or self.away_record:
            lines.append(f"Показатели: Хозяева ({self.home_record or 'н/д'}) | Гости ({self.away_record or 'н/д'})")
        if self.home_form or self.away_form:
            lines.append(f"Форма: Хозяева [{self.home_form or 'н/д'}] | Гости [{self.away_form or 'н/д'}]")
        if self.standings_summary:
            lines.append(f"Таблица: {self.standings_summary}")
        if self.external_predictions:
            lines.append("Прогнозы с сайтов: " + " ; ".join(self.external_predictions[:10]))
        if self.extra_notes:
            lines.append("Доп. данные: " + " ; ".join(self.extra_notes[:4]))
        return "\n".join(lines)


@dataclass
class SingleBetOption:
    """A distinct high-probability betting option for a match."""

    bet: str
    probability_pct: int
    confidence_label: str
    reasoning: str
    odds: str = ""
    market_type: str = ""


@dataclass
class BetRecommendation:
    """AI-produced recommendation for a single match containing 3 to 7 likely bet outcomes."""

    match: MatchEvent
    bets: list[SingleBetOption] = field(default_factory=list)
    model_used: str = ""
    fallback_used: bool = False
    error_note: Optional[str] = None

    @property
    def best_bet(self) -> str:
        return self.bets[0].bet if self.bets else "1X (Фора с запасом)"

    @property
    def best_odds(self) -> float:
        if not self.bets or not self.bets[0].odds:
            return 1.25
        try:
            return float(self.bets[0].odds.replace(",", "."))
        except ValueError:
            return 1.25

    @property
    def probability_pct(self) -> int:
        return self.bets[0].probability_pct if self.bets else 75

    @property
    def confidence_label(self) -> str:
        return self.bets[0].confidence_label if self.bets else "Высокая"

    @property
    def reasoning(self) -> str:
        return self.bets[0].reasoning if self.bets else ""


@dataclass
class CouponLeg:
    """One match leg inside a generated betting coupon."""

    match: MatchEvent
    option: SingleBetOption


@dataclass
class BettingCoupon:
    """Generated coupon combining high-probability legs."""

    title: str
    legs: list[CouponLeg] = field(default_factory=list)
    total_odds: float = 1.0
    combined_probability_pct: int = 0
    note: str = ""
