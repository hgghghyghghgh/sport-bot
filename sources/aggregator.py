import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Tuple

import httpx

from config import settings
from .apis import enrich_365scores_match, fetch_365scores, fetch_espn, fetch_livescore
from .models import MatchEvent
from .scrapers import (
    ExternalTip,
    scrape_1vse_pro_sport,
    scrape_betzona,
    scrape_liveresult,
    scrape_livesport,
    scrape_prognozist,
    scrape_sportandbets,
    scrape_sports_ru,
    scrape_statarea,
    scrape_tipster_sites,
    scrape_vitibet,
    search_web_match_context,
)

logger = logging.getLogger(__name__)


def _norm_team(name: str) -> str:
    s = name.lower().strip()
    for token in (
        "fc ", " fc", "fk ", " fk", "cf ", " cf", "sc ", " sc", "ac ", "bk ", "bc ",
        "фк ", " фк", "ск ", " ск", "бк ", " бк", "хк ", " хк"
    ):
        s = s.replace(token, " ")
    s = re.sub(r"[^a-z0-9а-яё\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _teams_match(a_home: str, a_away: str, b_home: str, b_away: str) -> bool:
    ah, aa = _norm_team(a_home), _norm_team(a_away)
    bh, ba = _norm_team(b_home), _norm_team(b_away)
    if not ah or not aa or not bh or not ba:
        return False
    h_sim = SequenceMatcher(None, ah, bh).ratio()
    a_sim = SequenceMatcher(None, aa, ba).ratio()
    if (h_sim >= 0.72 and a_sim >= 0.72) or ((ah in bh or bh in ah) and (aa in ba or ba in aa)):
        return True
    return False


class SportsAggregator:
    """Collects, deduplicates, filters, and enriches upcoming matches from all sources."""

    def __init__(self) -> None:
        self._cache_ts: float = 0.0
        self._cached_events: list[MatchEvent] = []
        self._cached_tips: list[ExternalTip] = []
        self._last_source_counts: dict[str, int] = {}

    def get_source_stats(self) -> dict[str, int]:
        return dict(self._last_source_counts)

    def clear_cache(self) -> None:
        self._cache_ts = 0.0

    async def _fetch_all_raw(self, now_utc: datetime) -> Tuple[list[MatchEvent], list[ExternalTip]]:
        if time.monotonic() - self._cache_ts < settings.cache_ttl_sec and self._cached_events:
            return self._cached_events, self._cached_tips

        async with httpx.AsyncClient(follow_redirects=True) as client:
            results = await asyncio.gather(
                # Core live schedules
                fetch_365scores(client, now_utc),
                fetch_livescore(client, now_utc),
                fetch_espn(client, now_utc),
                # Prediction & analysis platforms
                scrape_statarea(client),
                scrape_vitibet(client),
                scrape_betzona(client),
                scrape_liveresult(client),
                scrape_livesport(client),
                scrape_prognozist(client),
                scrape_1vse_pro_sport(client),
                scrape_sports_ru(client),
                scrape_sportandbets(client),
                scrape_tipster_sites(client),
                return_exceptions=True,
            )

        def _safe_list(res) -> list:
            return res if isinstance(res, list) else []

        ev_365 = _safe_list(results[0])
        ev_ls = _safe_list(results[1])
        ev_espn = _safe_list(results[2])

        tips_statarea = _safe_list(results[3])
        tips_vitibet = _safe_list(results[4])
        tips_betzona = _safe_list(results[5])
        tips_liveresult = _safe_list(results[6])
        tips_livesport = _safe_list(results[7])
        tips_prognozist = _safe_list(results[8])
        tips_1vse = _safe_list(results[9])
        tips_sports_ru = _safe_list(results[10])
        tips_sportandbets = _safe_list(results[11])
        tips_other = _safe_list(results[12])

        self._last_source_counts = {
            "365Scores": len(ev_365),
            "LiveScore": len(ev_ls),
            "ESPN": len(ev_espn),
            "LiveResult": len(tips_liveresult),
            "LiveSport": len(tips_livesport),
            "Prognozist": len(tips_prognozist),
            "1vse-pro-sport": len(tips_1vse),
            "Sports.ru": len(tips_sports_ru),
            "SportAndBets": len(tips_sportandbets),
            "Betzona": len(tips_betzona),
            "Statarea": len(tips_statarea),
            "Vitibet": len(tips_vitibet),
            "MightyTips": len(tips_other),
        }

        merged = self._merge_events(ev_365 + ev_espn + ev_ls)
        all_tips = (
            tips_liveresult
            + tips_livesport
            + tips_prognozist
            + tips_1vse
            + tips_sports_ru
            + tips_sportandbets
            + tips_betzona
            + tips_statarea
            + tips_vitibet
            + tips_other
        )
        self._attach_tips(merged, all_tips)

        self._cached_events = merged
        self._cached_tips = all_tips
        self._cache_ts = time.monotonic()
        return merged, all_tips

    def _merge_events(self, events: list[MatchEvent]) -> list[MatchEvent]:
        merged: list[MatchEvent] = []
        for ev in events:
            matched: MatchEvent | None = None
            for existing in merged:
                if abs((existing.start_time_utc - ev.start_time_utc).total_seconds()) <= 2400:
                    if _teams_match(existing.home_team, existing.away_team, ev.home_team, ev.away_team):
                        matched = existing
                        break
            if matched is None:
                merged.append(ev)
            else:
                for src in ev.sources:
                    if src not in matched.sources:
                        matched.sources.append(src)
                matched.odds.update({k: v for k, v in ev.odds.items() if k not in matched.odds})
                if not matched.home_record and ev.home_record:
                    matched.home_record = ev.home_record
                if not matched.away_record and ev.away_record:
                    matched.away_record = ev.away_record
                for note in ev.extra_notes:
                    if note not in matched.extra_notes:
                        matched.extra_notes.append(note)
                for k, v in ev.provider_refs.items():
                    matched.provider_refs.setdefault(k, v)
        return merged

    def _attach_tips(self, events: list[MatchEvent], tips: list[ExternalTip]) -> None:
        for tip in tips:
            for ev in events:
                if _teams_match(ev.home_team, ev.away_team, tip.home_team, tip.away_team):
                    if tip.source not in ev.sources:
                        ev.sources.append(tip.source)
                    entry = f"[{tip.source}] {tip.tip}"
                    if tip.details:
                        entry += f" ({tip.details})"
                    if entry not in ev.external_predictions:
                        ev.external_predictions.append(entry)
                    break

    async def collect_matches(
        self,
        window_minutes: int,
        desired_count: int,
    ) -> Tuple[list[MatchEvent], str]:
        """
        Collect `desired_count` (4..10) matches starting around/within `window_minutes` (20 or 50).
        Returns (selected_events, note_if_expanded).
        """
        desired_count = max(settings.min_matches, min(settings.max_matches, desired_count))
        now_utc = datetime.now(timezone.utc)
        all_events, _ = await self._fetch_all_raw(now_utc)

        future_events = [
            ev for ev in all_events if 1.0 <= ev.minutes_until_start(now_utc) <= 360.0
        ]

        strict_limit = float(window_minutes + 6)
        in_window = [
            ev for ev in future_events if ev.minutes_until_start(now_utc) <= strict_limit
        ]

        in_window.sort(
            key=lambda ev: (-ev.richness_score(), abs(ev.minutes_until_start(now_utc) - window_minutes))
        )

        note = ""
        if len(in_window) >= desired_count:
            selected = in_window[:desired_count]
        else:
            selected = list(in_window)
            used_ids = {id(ev) for ev in selected}
            later = [ev for ev in future_events if id(ev) not in used_ids]
            later.sort(
                key=lambda ev: (ev.minutes_until_start(now_utc), -ev.richness_score())
            )
            needed = desired_count - len(selected)
            selected.extend(later[:needed])
            if in_window:
                note = (
                    f"В окне до {window_minutes} мин найдено {len(in_window)} матчей; "
                    f"добавлены ближайшие следующие события до {len(selected)} шт."
                )
            elif selected:
                note = (
                    f"Матчей строго в ближайшие {window_minutes} мин сейчас нет; "
                    f"подобраны {len(selected)} самых близких предстоящих матчей."
                )

        selected.sort(key=lambda ev: ev.start_time_utc)
        await self._enrich_selected(selected)
        return selected, note

    async def _enrich_selected(self, events: list[MatchEvent]) -> None:
        if not events:
            return
        async with httpx.AsyncClient(follow_redirects=True) as client:
            tasks = []
            for ev in events:
                if ev.provider_refs.get("365_home_id"):
                    tasks.append(enrich_365scores_match(client, ev))
                if not ev.external_predictions and not ev.odds:
                    tasks.append(self._enrich_web(client, ev))
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _enrich_web(self, client: httpx.AsyncClient, ev: MatchEvent) -> None:
        snippets = await search_web_match_context(
            client, ev.home_team, ev.away_team, ev.sport
        )
        if snippets:
            if "WebSearch" not in ev.sources:
                ev.sources.append("WebSearch")
            ev.extra_notes.extend(snippets)
