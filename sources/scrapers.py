import asyncio
import logging
import re
import subprocess
from dataclasses import dataclass
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

HTML_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}


@dataclass
class ExternalTip:
    source: str
    home_team: str
    away_team: str
    tip: str
    details: str = ""


# -------------------------------------------------------------
# New Russian & International Betting Sites Scrapers
# -------------------------------------------------------------

async def scrape_betzona(client: httpx.AsyncClient) -> list[ExternalTip]:
    """Scrape Betzona.ru predictions using AES FORT anti-bot cookie calculation."""
    tips: list[ExternalTip] = []
    try:
        r = await client.get("https://betzona.ru/", headers=HTML_HEADERS, timeout=10.0)
        m = re.search(r'var a=toNumbers\("([a-f0-9]+)"\),b=toNumbers\("([a-f0-9]+)"\),c=toNumbers\("([a-f0-9]+)"\)', r.text)
        if m:
            a_hex, b_hex, c_hex = m.groups()
            r_aes = await client.get("https://betzona.ru/aes.min.js", headers=HTML_HEADERS, timeout=8.0)
            js_code = f"""
            {r_aes.text}
            function toNumbers(d){{var e=[];d.replace(/(..)/g,function(d){{e.push(parseInt(d,16))}});return e}}
            function toHex(){{for(var d=[],d=1==arguments.length&&arguments[0].constructor==Array?arguments[0]:arguments,e="",f=0;f<d.length;f++)e+=(16>d[f]?"0":"")+d[f].toString(16);return e.toLowerCase()}}
            var a=toNumbers("{a_hex}"),b=toNumbers("{b_hex}"),c=toNumbers("{c_hex}");
            console.log(toHex(slowAES.decrypt(c, 2, a, b)));
            """
            proc = subprocess.run(["node", "-e", js_code], capture_output=True, text=True, timeout=8)
            cookie = proc.stdout.strip()
            if cookie:
                client.cookies.set("FORT", cookie, domain="betzona.ru")
                r2 = await client.get("https://betzona.ru/", headers=HTML_HEADERS, timeout=12.0)
                soup = BeautifulSoup(r2.text, "lxml")
                for a in soup.select("a[href*='prognoz'], div.match-item, tr"):
                    txt = a.get_text(" ", strip=True)
                    m_teams = re.search(r"([А-Яа-яA-Za-z0-9 .'\-]{3,30})\s+[—–-]\s+([А-Яа-яA-Za-z0-9 .'\-]{3,30})", txt)
                    if m_teams and len(txt) > 15:
                        h, aw = m_teams.group(1).strip(), m_teams.group(2).strip()
                        if h.lower() not in ("прогноз", "ставки", "матч", "чемпионат"):
                            tips.append(
                                ExternalTip(
                                    source="Betzona",
                                    home_team=h,
                                    away_team=aw,
                                    tip=txt[:100],
                                )
                            )
    except Exception as exc:
        logger.warning("Betzona scrape failed: %s", exc)
    return tips[:50]


async def scrape_liveresult(client: httpx.AsyncClient) -> list[ExternalTip]:
    """Scrape LiveResult.ru /tips predictions."""
    tips: list[ExternalTip] = []
    try:
        r = await client.get("https://www.liveresult.ru/tips", headers=HTML_HEADERS, timeout=12.0)
        if r.status_code != 200:
            return tips
        soup = BeautifulSoup(r.text, "lxml")
        for card in soup.select("div.tips-list a, .tip-of-the-day-container, div[class*='tip']"):
            txt = card.get_text(" ", strip=True)
            # Example text: "2.80 Аль-Хулуд Аль-Халидж Футбол • Сегодня в 17:15"
            m = re.search(r"(\d+\.\d+)\s+([А-Яа-яA-Za-z0-9 .'\-]{3,30}?)\s+([А-Яа-яA-Za-z0-9 .'\-]{3,30}?)\s+(Футбол|Хоккей|Баскетбол|Теннис)", txt)
            if not m:
                m = re.search(r"([А-Яа-яA-Za-z0-9 .'\-]{3,30}?)\s+[—–-]\s+([А-Яа-яA-Za-z0-9 .'\-]{3,30}?)(?:\s+(Футбол|Хоккей|Баскетбол|Теннис))", txt)
            if m:
                if len(m.groups()) == 4 and m.group(1) and m.group(1).replace(".", "").isdigit():
                    odds, h, aw, sport = m.group(1), m.group(2).strip(), m.group(3).strip(), m.group(4)
                    tips.append(
                        ExternalTip(
                            source="LiveResult",
                            home_team=h,
                            away_team=aw,
                            tip=f"Ставка на матч ({sport})",
                            details=f"Коэффициент: {odds}",
                        )
                    )
                else:
                    h, aw = m.group(1).strip(), m.group(2).strip()
                    tips.append(
                        ExternalTip(
                            source="LiveResult",
                            home_team=h,
                            away_team=aw,
                            tip=txt[:90],
                        )
                    )
    except Exception as exc:
        logger.warning("LiveResult scrape failed: %s", exc)
    return tips[:70]


async def scrape_livesport(client: httpx.AsyncClient) -> list[ExternalTip]:
    """Scrape LiveSport.ru /tips/today/ predictions."""
    tips: list[ExternalTip] = []
    try:
        r = await client.get("https://www.livesport.ru/tips/today/", headers=HTML_HEADERS, timeout=12.0)
        if r.status_code != 200:
            return tips
        soup = BeautifulSoup(r.text, "lxml")
        for a in soup.find_all("a", href=re.compile(r"/tips/(?:football|hockey|basketball|tennis)/")):
            txt = a.get_text(" ", strip=True)
            # Example: "Сегодня в 17:00 Прогноз на матч Оренбург — Спартак «Спартак» быстро расправится с «пуховыми» Футбол 2.30"
            m = re.search(r"Прогноз на матч\s+([А-Яа-яA-Za-z0-9 .'\-]{3,35})\s+[—–-]\s+([А-Яа-яA-Za-z0-9 .'\-]{3,35})(.*)", txt)
            if m:
                h = m.group(1).strip()
                aw = m.group(2).strip()
                rest = m.group(3).strip()
                odds_m = re.search(r"(\d+\.\d+)$", rest)
                odds = odds_m.group(1) if odds_m else ""
                tips.append(
                    ExternalTip(
                        source="LiveSport",
                        home_team=h,
                        away_team=aw,
                        tip=rest[:100] or "Прогноз экспертов",
                        details=f"Кэф: {odds}" if odds else "",
                    )
                )
    except Exception as exc:
        logger.warning("LiveSport scrape failed: %s", exc)
    return tips[:50]


async def scrape_prognozist(client: httpx.AsyncClient) -> list[ExternalTip]:
    """Scrape Prognozist.ru today's predictions."""
    tips: list[ExternalTip] = []
    try:
        r = await client.get("https://prognozist.ru/", headers=HTML_HEADERS, timeout=12.0)
        if r.status_code != 200:
            return tips
        soup = BeautifulSoup(r.text, "lxml")
        for a in soup.find_all("a", href=re.compile(r"/mc/(?:football|hockey|basketball|tennis)/")):
            txt = a.get_text(" ", strip=True)
            if not txt:
                continue
            m = re.search(r"([А-Яа-яA-Za-z0-9 .'\-]{3,30})\s+[—–-]\s+([А-Яа-яA-Za-z0-9 .'\-]{3,30})", txt)
            if m and "MSK" not in txt:
                tips.append(
                    ExternalTip(
                        source="Prognozist",
                        home_team=m.group(1).strip(),
                        away_team=m.group(2).strip(),
                        tip=txt[:110],
                    )
                )
            elif "прогноз" in txt.lower():
                m2 = re.search(r"([А-Яа-яA-Za-z0-9 .'\-]{3,30})\s+[—–-]\s+([А-Яа-яA-Za-z0-9 .'\-]{3,30})", txt)
                if m2:
                    tips.append(
                        ExternalTip(
                            source="Prognozist",
                            home_team=m2.group(1).strip(),
                            away_team=m2.group(2).strip(),
                            tip=txt[:110],
                        )
                    )
    except Exception as exc:
        logger.warning("Prognozist scrape failed: %s", exc)
    return tips[:50]


async def scrape_1vse_pro_sport(client: httpx.AsyncClient) -> list[ExternalTip]:
    """Scrape 1vse-pro-sport.com.ua today's predictions."""
    tips: list[ExternalTip] = []
    try:
        r = await client.get("https://www.1vse-pro-sport.com.ua/news/today", headers=HTML_HEADERS, timeout=12.0)
        if r.status_code != 200:
            return tips
        soup = BeautifulSoup(r.text, "lxml")
        for a in soup.find_all("a", href=re.compile(r"/news/\d{4}/\d{2}/\d{2}/")):
            txt = a.get_text(" ", strip=True)
            m = re.search(r"([А-Яа-яA-Za-z0-9 .'\-]{3,30})\s+[—–-]\s+([А-Яа-яA-Za-z0-9 .'\-]{3,30})", txt)
            if m:
                tips.append(
                    ExternalTip(
                        source="1vse-pro-sport",
                        home_team=m.group(1).strip(),
                        away_team=m.group(2).strip(),
                        tip=txt[:100],
                    )
                )
            else:
                slug = a.get("href", "").split("/")[-1]
                sm = re.search(r"^([a-z0-9-]+?)-([a-z0-9-]+?)-prognoz(?:-kf-([0-9-]+))?", slug)
                if sm:
                    h = sm.group(1).replace("-", " ").title()
                    aw = sm.group(2).replace("-", " ").title()
                    kf = sm.group(3).replace("-", ".") if sm.group(3) else ""
                    tips.append(
                        ExternalTip(
                            source="1vse-pro-sport",
                            home_team=h,
                            away_team=aw,
                            tip=f"Прогноз на матч (кф {kf})" if kf else "Прогноз экспертов",
                            details=f"Кэф: {kf}" if kf else "",
                        )
                    )
    except Exception as exc:
        logger.warning("1vse-pro-sport scrape failed: %s", exc)
    return tips[:50]


async def scrape_sports_ru(client: httpx.AsyncClient) -> list[ExternalTip]:
    """Scrape Sports.ru /predictions/ articles."""
    tips: list[ExternalTip] = []
    try:
        r = await client.get("https://www.sports.ru/predictions/", headers=HTML_HEADERS, timeout=12.0)
        if r.status_code != 200:
            return tips
        soup = BeautifulSoup(r.text, "lxml")
        for el in soup.find_all(["article", "div", "a"]):
            txt = el.get_text(" ", strip=True)
            if ("прогноз" in txt.lower() or "ставка" in txt.lower()) and ("—" in txt or "–" in txt or " - " in txt) and 25 < len(txt) < 180:
                m = re.search(r"([А-Яа-яA-Za-z0-9 .'\-]{3,30})\s+[—–-]\s+([А-Яа-яA-Za-z0-9 .'\-]{3,30})", txt)
                if m:
                    tips.append(
                        ExternalTip(
                            source="Sports.ru",
                            home_team=m.group(1).strip(),
                            away_team=m.group(2).strip(),
                            tip=txt[:110],
                        )
                    )
    except Exception as exc:
        logger.warning("Sports.ru scrape failed: %s", exc)
    # Deduplicate
    seen = set()
    out = []
    for t in tips:
        k = (t.home_team, t.away_team)
        if k not in seen:
            seen.add(k)
            out.append(t)
    return out[:40]


async def scrape_sportandbets(client: httpx.AsyncClient) -> list[ExternalTip]:
    """Scrape Sportandbets.com /prognozy/ tips."""
    tips: list[ExternalTip] = []
    try:
        r = await client.get("https://sportandbets.com/prognozy/", headers=HTML_HEADERS, timeout=12.0)
        if r.status_code != 200:
            return tips
        soup = BeautifulSoup(r.text, "lxml")
        for a in soup.find_all("a"):
            txt = a.get_text(" ", strip=True)
            href = a.get("href", "")
            if "/prognozy-" in href and ("—" in txt or "–" in txt or " - " in txt) and 15 < len(txt) < 150:
                m = re.search(r"([А-Яа-яA-Za-z0-9 .'\-]{3,30})\s+[—–-]\s+([А-Яа-яA-Za-z0-9 .'\-]{3,30})", txt)
                if m:
                    tips.append(
                        ExternalTip(
                            source="SportAndBets",
                            home_team=m.group(1).strip(),
                            away_team=m.group(2).strip(),
                            tip=txt[:100],
                        )
                    )
    except Exception as exc:
        logger.warning("Sportandbets scrape failed: %s", exc)
    return tips[:40]


# -------------------------------------------------------------
# Existing Scrapers (Statarea, Vitibet, Tipster sites, WebSearch)
# -------------------------------------------------------------

async def scrape_statarea(client: httpx.AsyncClient) -> list[ExternalTip]:
    """Scrape Statarea football predictions and probabilities."""
    url = "https://www.statarea.com/predictions"
    tips: list[ExternalTip] = []
    try:
        r = await client.get(url, headers=HTML_HEADERS, timeout=14.0)
        if r.status_code != 200:
            return tips
        soup = BeautifulSoup(r.text, "lxml")
    except Exception as exc:
        logger.warning("Statarea scrape failed: %s", exc)
        return tips

    for cmatch in soup.select("div.cmatch"):
        teams_links = cmatch.select("div.teams a")
        if len(teams_links) < 2:
            continue
        home = teams_links[0].get_text(strip=True)
        away = teams_links[1].get_text(strip=True)
        tip_el = cmatch.select_one("div.tip div.value")
        tip_val = tip_el.get_text(strip=True) if tip_el else ""

        details_parts: list[str] = []
        sibling = cmatch.find_next_sibling("div", class_="match")
        if sibling:
            values = [v.get_text(strip=True) for v in sibling.select("div.value") if v.get_text(strip=True)]
            nums = [v for v in values if v.isdigit() or re.match(r"^\d+%?$", v)]
            if len(nums) >= 3:
                details_parts.append(f"Вероятности 1/X/2: {nums[0]}%/{nums[1]}%/{nums[2]}%")
            if len(nums) >= 8:
                details_parts.append(f"ТБ1.5={nums[5]}%, ТБ2.5={nums[6]}%, ОЗ={nums[-1]}%")

        if home and away and (tip_val or details_parts):
            tips.append(
                ExternalTip(
                    source="Statarea",
                    home_team=home,
                    away_team=away,
                    tip=tip_val or "прогноз",
                    details=" | ".join(details_parts),
                )
            )
    return tips


async def scrape_vitibet(client: httpx.AsyncClient) -> list[ExternalTip]:
    """Scrape Vitibet football and hockey predictions."""
    urls = [
        ("Vitibet (Футбол)", "https://www.vitibet.com/index.php?clanek=quicktips&sekce=fotbal&lang=en"),
        ("Vitibet (Хоккей)", "https://www.vitibet.com/index.php?clanek=quicktips&sekce=hokej&lang=en"),
    ]
    tips: list[ExternalTip] = []

    async def _one(src_name: str, url: str) -> list[ExternalTip]:
        out: list[ExternalTip] = []
        try:
            r = await client.get(url, headers=HTML_HEADERS, timeout=14.0)
            if r.status_code != 200:
                return out
            soup = BeautifulSoup(r.text, "lxml")
        except Exception as exc:
            logger.warning("%s scrape failed: %s", src_name, exc)
            return out

        for row in soup.select("div.livescore-match-row, div.livescore-match-item, div.livescore-match-teams-col"):
            container = row.parent if "livescore-match-teams-col" in (row.get("class") or []) else row
            team_els = container.select(".livescore-team-name")
            if len(team_els) < 2:
                continue
            home = team_els[0].get_text(strip=True)
            away = team_els[1].get_text(strip=True)
            if not home or not away:
                continue

            prob_el = container.select_one(".livescore-match-prob-col")
            tip_el = container.select_one(".livescore-desktop-tip-label, .livescore-tip-badge")
            score_el = container.select_one(".livescore-match-score-col")

            prob_txt = prob_el.get_text(" / ", strip=True) if prob_el else ""
            tip_val = tip_el.get_text(strip=True) if tip_el else ""
            pred_score = score_el.get_text(strip=True) if score_el else ""

            details_parts = []
            if prob_txt:
                details_parts.append(f"1/X/2: {prob_txt}")
            if pred_score:
                details_parts.append(f"Счёт: {pred_score}")

            out.append(
                ExternalTip(
                    source=src_name,
                    home_team=home,
                    away_team=away,
                    tip=tip_val or (prob_txt or "статистика"),
                    details=" | ".join(details_parts),
                )
            )
        seen = set()
        unique_out: list[ExternalTip] = []
        for t in out:
            k = (t.home_team, t.away_team)
            if k not in seen:
                seen.add(k)
                unique_out.append(t)
        return unique_out

    chunks = await asyncio.gather(*[_one(n, u) for n, u in urls])
    for ch in chunks:
        tips.extend(ch)
    return tips


async def scrape_tipster_sites(client: httpx.AsyncClient) -> list[ExternalTip]:
    """Scrape MightyTips today's tips."""
    tips: list[ExternalTip] = []
    try:
        r = await client.get(
            "https://www.mightytips.com/football-predictions/",
            headers=HTML_HEADERS,
            timeout=12.0,
        )
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "lxml")
            for el in soup.select("article, div.prediction-item, tr"):
                txt = el.get_text(" ", strip=True)
                if (" vs " in txt or " - " in txt) and 10 < len(txt) < 220:
                    m = re.search(r"([A-Za-z0-9 .'\-]{3,35})\s+(?:vs|-)\s+([A-Za-z0-9 .'\-]{3,35})", txt, re.I)
                    if m:
                        tips.append(
                            ExternalTip(
                                source="MightyTips",
                                home_team=m.group(1).strip(),
                                away_team=m.group(2).strip(),
                                tip=txt[:140],
                            )
                        )
    except Exception as exc:
        logger.warning("MightyTips scrape failed: %s", exc)
    return tips[:40]


async def search_web_match_context(
    client: httpx.AsyncClient, home: str, away: str, sport: str
) -> list[str]:
    """Fallback enrichment via DuckDuckGo HTML search for unofficial prediction/odds snippets."""
    query = f"{home} vs {away} {sport} прогноз ставка"
    url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
    snippets: list[str] = []
    try:
        r = await client.get(url, headers=HTML_HEADERS, timeout=8.0)
        if r.status_code != 200:
            return snippets
        soup = BeautifulSoup(r.text, "lxml")
        for res in soup.select("a.result__snippet")[:3]:
            txt = res.get_text(" ", strip=True)
            if txt:
                snippets.append(f"[Web] {txt[:180]}")
    except Exception:
        pass
    return snippets
