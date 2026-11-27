import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .models import MatchEvent

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

SPORT_365_MAP = {
    1: "Футбол",
    2: "Баскетбол",
    3: "Теннис",
    4: "Хоккей",
}


def _parse_iso_utc(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_livescore_esd(esd: Any) -> datetime | None:
    if not esd:
        return None
    s = str(esd)
    if len(s) != 14 or not s.isdigit():
        return None
    try:
        return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


async def fetch_365scores(client: httpx.AsyncClient, now_utc: datetime) -> list[MatchEvent]:
    """Fetch upcoming matches across Football, Basketball, Tennis, and Hockey from 365Scores."""
    url = (
        "https://webws.365scores.com/web/games/allscores/"
        "?appTypeId=5&langId=1&timezoneName=UTC&sports=1,2,3,4"
    )
    events: list[MatchEvent] = []
    try:
        resp = await client.get(url, headers=DEFAULT_HEADERS, timeout=12.0)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("365Scores fetch failed: %s", exc)
        return events

    competitions = {
        c.get("id"): c.get("name", "") for c in data.get("competitions", [])
    }

    for g in data.get("games", []):
        # statusGroup 2 == scheduled/not started
        if g.get("statusGroup") not in (2, None):
            if g.get("statusText") not in ("Scheduled", "", None) and g.get("statusGroup") != 2:
                continue
        start_dt = _parse_iso_utc(g.get("startTime", ""))
        if not start_dt or start_dt < now_utc - timedelta(minutes=2):
            continue

        home = g.get("homeCompetitor") or {}
        away = g.get("awayCompetitor") or {}
        home_name = (home.get("name") or "").strip()
        away_name = (away.get("name") or "").strip()
        if not home_name or not away_name:
            continue

        sport = SPORT_365_MAP.get(g.get("sportId"), "Спорт")
        league = (
            g.get("competitionDisplayName")
            or competitions.get(g.get("competitionId"))
            or sport
        )

        notes: list[str] = []
        if home.get("rankings"):
            pos = home["rankings"][0].get("position")
            if pos:
                notes.append(f"Рейтинг {home_name}: #{pos}")
        if away.get("rankings"):
            pos = away["rankings"][0].get("position")
            if pos:
                notes.append(f"Рейтинг {away_name}: #{pos}")

        refs = {
            "365_game_id": str(g.get("id", "")),
            "365_comp_id": str(g.get("competitionId", "")),
            "365_home_id": str(home.get("id", "")),
            "365_away_id": str(away.get("id", "")),
        }

        events.append(
            MatchEvent(
                match_id=f"365_{g.get('id')}",
                sport=sport,
                league=league,
                home_team=home_name,
                away_team=away_name,
                start_time_utc=start_dt,
                sources=["365Scores"],
                extra_notes=notes,
                provider_refs=refs,
            )
        )
    return events


async def enrich_365scores_match(client: httpx.AsyncClient, event: MatchEvent) -> None:
    """Fetch recent match form & standings from 365Scores for a selected match."""
    home_id = event.provider_refs.get("365_home_id")
    away_id = event.provider_refs.get("365_away_id")
    comp_id = event.provider_refs.get("365_comp_id")

    async def _recent_form(comp_team_id: str, team_name: str) -> str:
        if not comp_team_id:
            return ""
        url = (
            f"https://webws.365scores.com/web/games/results/"
            f"?appTypeId=5&langId=1&competitors={comp_team_id}"
        )
        try:
            r = await client.get(url, headers=DEFAULT_HEADERS, timeout=8.0)
            if r.status_code != 200:
                return ""
            games = r.json().get("games", [])[:5]
            results: list[str] = []
            for gm in games:
                hc = gm.get("homeCompetitor", {})
                ac = gm.get("awayCompetitor", {})
                hs = hc.get("score")
                as_ = ac.get("score")
                if hs is None or as_ is None or hs < 0 or as_ < 0:
                    continue
                is_home = str(hc.get("id")) == str(comp_team_id)
                my_s, opp_s = (hs, as_) if is_home else (as_, hs)
                res_char = "W" if my_s > opp_s else ("D" if my_s == opp_s else "L")
                results.append(f"{res_char}({int(my_s)}:{int(opp_s)})")
            return " ".join(results)
        except Exception:
            return ""

    async def _standings() -> str:
        if not comp_id or not home_id or not away_id:
            return ""
        url = (
            f"https://webws.365scores.com/web/standings/"
            f"?appTypeId=5&langId=1&competitions={comp_id}"
        )
        try:
            r = await client.get(url, headers=DEFAULT_HEADERS, timeout=8.0)
            if r.status_code != 200:
                return ""
            tables = r.json().get("standings", [])
            rows_info: list[str] = []
            for tbl in tables:
                for row in tbl.get("rows", []):
                    cid = str(row.get("competitor", {}).get("id", ""))
                    if cid in (home_id, away_id):
                        cname = row.get("competitor", {}).get("name", "")
                        pos = row.get("position")
                        pts = row.get("points")
                        gp = row.get("gamePlayed")
                        w = row.get("gamesWon")
                        l = row.get("gamesLost")
                        rows_info.append(f"{cname}: #{pos} (И:{gp}, В:{w}, П:{l}, О:{pts})")
            return " | ".join(rows_info[:4])
        except Exception:
            return ""

    home_f, away_f, st_summary = await asyncio.gather(
        _recent_form(home_id or "", event.home_team),
        _recent_form(away_id or "", event.away_team),
        _standings(),
    )
    if home_f and not event.home_form:
        event.home_form = home_f
    if away_f and not event.away_form:
        event.away_form = away_f
    if st_summary and not event.standings_summary:
        event.standings_summary = st_summary


async def fetch_livescore(client: httpx.AsyncClient, now_utc: datetime) -> list[MatchEvent]:
    """Fetch upcoming matches across soccer, basketball, hockey, tennis from LiveScore."""
    sport_endpoints = [
        ("soccer", "Футбол"),
        ("basketball", "Баскетбол"),
        ("hockey", "Хоккей"),
        ("tennis", "Теннис"),
    ]
    dates = sorted({
        now_utc.strftime("%Y%m%d"),
        (now_utc + timedelta(hours=3)).strftime("%Y%m%d"),
    })

    async def _one(slug: str, label: str, ymd: str) -> list[MatchEvent]:
        url = f"https://prod-public-api.livescore.com/v1/api/app/date/{slug}/{ymd}/0"
        out: list[MatchEvent] = []
        try:
            r = await client.get(url, headers=DEFAULT_HEADERS, timeout=10.0)
            if r.status_code != 200:
                return out
            data = r.json()
        except Exception as exc:
            logger.warning("LiveScore %s fetch failed: %s", slug, exc)
            return out

        for stage in data.get("Stages", []):
            league = f"{stage.get('Cnm', '')} — {stage.get('Snm', '')}".strip(" —") or label
            for ev in stage.get("Events", []):
                if ev.get("Eps") not in ("NS", None, ""):
                    continue
                dt = _parse_livescore_esd(ev.get("Esd"))
                if not dt or dt < now_utc - timedelta(minutes=2):
                    continue
                t1 = (ev.get("T1") or [{}])[0].get("Nm", "").strip()
                t2 = (ev.get("T2") or [{}])[0].get("Nm", "").strip()
                if not t1 or not t2:
                    continue
                out.append(
                    MatchEvent(
                        match_id=f"ls_{slug}_{ev.get('Eid')}",
                        sport=label,
                        league=league,
                        home_team=t1,
                        away_team=t2,
                        start_time_utc=dt,
                        sources=["LiveScore"],
                    )
                )
        return out

    tasks = [_one(slug, label, d) for slug, label in sport_endpoints for d in dates]
    chunks = await asyncio.gather(*tasks)
    return [item for chunk in chunks for item in chunk]


async def fetch_espn(client: httpx.AsyncClient, now_utc: datetime) -> list[MatchEvent]:
    """Fetch upcoming matches, team records, and bookmaker odds from ESPN public APIs."""
    today = now_utc.strftime("%Y%m%d")
    endpoints = [
        (f"https://site.api.espn.com/apis/site/v2/sports/soccer/all/scoreboard?dates={today}", "Футбол"),
        (f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={today}", "Баскетбол"),
        (f"https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?dates={today}", "Баскетбол"),
        (f"https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard?dates={today}", "Хоккей"),
        ("https://site.api.espn.com/apis/site/v2/sports/tennis/atp/scoreboard", "Теннис"),
        ("https://site.api.espn.com/apis/site/v2/sports/tennis/wta/scoreboard", "Теннис"),
    ]

    async def _one(url: str, sport_label: str) -> list[MatchEvent]:
        out: list[MatchEvent] = []
        try:
            r = await client.get(url, headers=DEFAULT_HEADERS, timeout=10.0)
            if r.status_code != 200:
                return out
            data = r.json()
        except Exception as exc:
            logger.warning("ESPN fetch failed (%s): %s", url, exc)
            return out

        default_league = (data.get("leagues") or [{}])[0].get("name", sport_label)
        for ev in data.get("events", []):
            comps = ev.get("competitions") or []
            if not comps:
                continue
            comp = comps[0]
            state = comp.get("status", {}).get("type", {}).get("state")
            if state not in ("pre", None):
                continue
            dt = _parse_iso_utc(ev.get("date", ""))
            if not dt or dt < now_utc - timedelta(minutes=2):
                continue

            competitors = comp.get("competitors") or []
            if len(competitors) < 2:
                continue
            home_c = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
            away_c = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

            home_name = (home_c.get("team", {}).get("displayName") or home_c.get("athlete", {}).get("displayName") or "").strip()
            away_name = (away_c.get("team", {}).get("displayName") or away_c.get("athlete", {}).get("displayName") or "").strip()
            if not home_name or not away_name:
                continue

            home_rec = ", ".join(r.get("summary", "") for r in (home_c.get("records") or [])[:1] if r.get("summary"))
            away_rec = ", ".join(r.get("summary", "") for r in (away_c.get("records") or [])[:1] if r.get("summary"))

            odds_map: dict[str, str] = {}
            odds_list = comp.get("odds") or []
            if odds_list:
                o0 = odds_list[0]
                if o0.get("details"):
                    odds_map["Линия"] = str(o0["details"])
                if o0.get("overUnder") is not None:
                    odds_map["Тотал"] = str(o0["overUnder"])
                h_ml = o0.get("homeTeamOdds", {}).get("moneyLine")
                a_ml = o0.get("awayTeamOdds", {}).get("moneyLine")
                if h_ml is not None and a_ml is not None:
                    odds_map["ML (US)"] = f"{home_name}: {h_ml} / {away_name}: {a_ml}"

            league = ev.get("season", {}).get("slug") or comp.get("league", {}).get("name") or default_league
            if isinstance(league, str) and league.isdigit():
                league = default_league

            out.append(
                MatchEvent(
                    match_id=f"espn_{ev.get('id')}",
                    sport=sport_label,
                    league=str(league),
                    home_team=home_name,
                    away_team=away_name,
                    start_time_utc=dt,
                    sources=["ESPN"],
                    odds=odds_map,
                    home_record=home_rec,
                    away_record=away_rec,
                )
            )
        return out

    chunks = await asyncio.gather(*[_one(u, s) for u, s in endpoints])
    return [item for chunk in chunks for item in chunk]
