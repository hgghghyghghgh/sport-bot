import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from config import settings
from sources.models import BetRecommendation, MatchEvent, SingleBetOption

logger = logging.getLogger(__name__)


@dataclass
class ModelRuntimeState:
    name: str
    requests_ok: int = 0
    requests_failed: int = 0
    cooldown_until: float = 0.0
    last_error: str = ""

    @property
    def is_on_cooldown(self) -> bool:
        return time.monotonic() < self.cooldown_until

    @property
    def cooldown_remaining_sec(self) -> int:
        return max(0, int(self.cooldown_until - time.monotonic()))


def _is_limit_or_transient_error(status_code: int, body_text: str) -> bool:
    if status_code in (402, 429, 500, 502, 503, 504):
        return True
    lower = body_text.lower()
    keywords = (
        "rate limit",
        "ratelimit",
        "quota",
        "limit",
        "exceeded",
        "capacity",
        "overloaded",
        "temporarily unavailable",
        "insufficient",
    )
    return any(k in lower for k in keywords)


def _extract_json_array(text: str) -> list[dict[str, Any]]:
    """Robustly extract the JSON array of objects from model output."""
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned)
    if fence:
        cleaned = fence.group(1).strip()

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch == "[":
            try:
                obj, _ = decoder.raw_decode(cleaned[idx:])
                if isinstance(obj, list) and all(isinstance(x, dict) for x in obj):
                    return obj
            except json.JSONDecodeError:
                continue
        elif ch == "{":
            try:
                obj, _ = decoder.raw_decode(cleaned[idx:])
                if isinstance(obj, dict) and isinstance(obj.get("matches"), list):
                    return [x for x in obj["matches"] if isinstance(x, dict)]
            except json.JSONDecodeError:
                continue

    raise ValueError(f"Expected JSON array from AI model; got: {cleaned[:160]!r}")


def _estimate_odds(prob: int, raw_odds: Any = None) -> str:
    """Return realistic decimal betting odds string (e.g. '1.35')."""
    if raw_odds is not None:
        s = str(raw_odds).strip().replace(",", ".")
        m = re.search(r"(\d+\.\d{1,2})", s)
        if m:
            val = float(m.group(1))
            if 1.05 <= val <= 20.0:
                return f"{val:.2f}"
    # Standard realistic bookmaker odds formula (~7-8% margin):
    calc = max(1.10, min(3.80, 0.93 / (max(prob, 25) / 100.0)))
    return f"{calc:.2f}"


def _normalize_bet_options(raw_bets: list[dict[str, Any]], ev: MatchEvent) -> list[SingleBetOption]:
    """Ensure each match has up to 6 (at least 3) high-probability bet options with odds."""
    options: list[SingleBetOption] = []
    seen_bets = set()

    for item in raw_bets:
        bet_title = str(item.get("bet") or item.get("best_bet") or "").strip()
        if not bet_title or bet_title.lower() in seen_bets:
            continue
        seen_bets.add(bet_title.lower())
        prob = int(max(50, min(95, int(item.get("probability_pct") or 70))))
        conf = str(item.get("confidence_label") or ("Очень высокая" if prob >= 82 else ("Высокая" if prob >= 72 else "Средне-высокая")))
        reason = str(item.get("reasoning") or "Высокая проходимость подтверждена статистикой и формой команд.").strip()
        m_type = str(item.get("market_type") or "Основной").strip()
        odds_val = _estimate_odds(prob, item.get("odds"))
        options.append(
            SingleBetOption(
                bet=bet_title,
                probability_pct=prob,
                confidence_label=conf,
                reasoning=reason,
                odds=odds_val,
                market_type=m_type,
            )
        )

    # If AI returned fewer than 3, complement with contextual safe bets to meet 3..6 requirement
    if len(options) < 3:
        sport = ev.sport
        complementary = []
        if sport == "Футбол":
            complementary = [
                ("1X (Хозяева не проиграют)", 82, "1.25", "Двойной шанс", "Фактор домашнего поля и страховка от ничейного исхода."),
                ("Тотал больше 1.5 гола (ТБ 1.5)", 80, "1.32", "Тотал", "Осторожная планка тотала, пробиваемая в большинстве встреч."),
                ("Фора 1 (+1.5)", 85, "1.22", "Фора", "Плюсовая фора хозяев с надежным запасом в полтора мяча."),
                ("Индивидуальный тотал хозяев больше 0.5", 78, "1.38", "ИТБ", "Хозяева стабильно создают моменты в атаке."),
            ]
        elif sport == "Баскетбол":
            complementary = [
                ("Победа хозяев с ОТ", 74, "1.45", "Исход", "Домашняя площадка дает статистическое преимущество."),
                ("Фора 1 (+5.5)", 82, "1.30", "Фора", "Плюсовая фора с запасом на близкую концовку."),
                ("Фора 2 (+9.5)", 80, "1.35", "Фора", "Широкий коридор форы со страховкой."),
                ("Тотал меньше максимальной планки", 75, "1.42", "Тотал", "Защитный темп матча держит тотал в безопасных границах."),
            ]
        elif sport == "Хоккей":
            complementary = [
                ("1X (Хозяева не проиграют в осн. время)", 79, "1.34", "Двойной шанс", "Хозяева берут очки на домашнем льду."),
                ("Тотал больше 3.5 шайб (ТБ 3.5)", 84, "1.26", "Тотал", "Базовый результативный порог для большинства лиг."),
                ("Фора 1 (+1.5)", 83, "1.28", "Фора", "Страховка на случай минимального поражения."),
                ("Тотал меньше 6.5 шайб (ТМ 6.5)", 78, "1.36", "Тотал", "Команды редко пробивают аномальные тоталы."),
            ]
        else:
            complementary = [
                ("П1 (Победа 1-го игрока)", 74, "1.44", "Исход", "Текущая игровая форма фаворита надежнее соперника."),
                ("Фора 1 (+1.5 по сетам)", 84, "1.25", "Фора", "Достаточно взять хотя бы один сет для прохода ставки."),
                ("Тотал больше 19.5 геймов", 76, "1.40", "Тотал", "Ожидается упорная борьба минимум в двух сетах."),
            ]

        for bet_t, p, o, mtype, r in complementary:
            if bet_t.lower() not in seen_bets and len(options) < 5:
                seen_bets.add(bet_t.lower())
                options.append(
                    SingleBetOption(
                        bet=bet_t,
                        probability_pct=p,
                        confidence_label="Высокая" if p >= 78 else "Средне-высокая",
                        reasoning=r,
                        odds=o,
                        market_type=mtype,
                    )
                )

    # Sort strictly descending by probability
    options.sort(key=lambda o: -o.probability_pct)
    # Strictly limit to up to 6 events per match
    return options[:6]


class AIAnalyzer:
    """
    Analyzes collected matches using OpenRouter models with automatic fallback:
      1. nvidia/nemotron-3.5-super-vl:free (chat/completions)
      2. particle-ai/particle-1:free (chat/completions)
      3. perplexity/pplx-decider-v1.3:free (/api/alpha/decisions)
    """

    def __init__(self, api_key: str | None = None) -> None:
        self.api_key = api_key or settings.openrouter_api_key
        self.model_states: dict[str, ModelRuntimeState] = {
            m: ModelRuntimeState(name=m) for m in settings.ai_models
        }
        self.last_used_model: str = settings.ai_models[0]

    def reset_cooldowns(self) -> None:
        for st in self.model_states.values():
            st.cooldown_until = 0.0
            st.last_error = ""

    def get_status_report(self) -> list[ModelRuntimeState]:
        return [self.model_states[m] for m in settings.ai_models]

    async def analyze_matches(
        self,
        matches: list[MatchEvent],
        tz_name: str | None = None,
    ) -> tuple[list[BetRecommendation], str, bool]:
        """
        Analyze all matches and return (recommendations, model_used, fallback_used).
        Automatically switches to the next model if rate limits or errors occur.
        """
        if not matches:
            return [], settings.ai_models[0], False

        tz = ZoneInfo(tz_name or settings.timezone_name)
        now_utc = datetime.now(timezone.utc)

        active = [m for m in settings.ai_models if not self.model_states[m].is_on_cooldown]
        cooling = [m for m in settings.ai_models if self.model_states[m].is_on_cooldown]
        candidates = active + cooling

        last_err = ""
        for model in candidates:
            state = self.model_states[model]
            try:
                if model in settings.decisions_models:
                    recs = await self._analyze_with_decisions_api(model, matches, now_utc, tz)
                else:
                    recs = await self._analyze_with_chat_api(model, matches, now_utc, tz)

                state.requests_ok += 1
                state.last_error = ""
                self.last_used_model = model
                fallback_used = model != settings.ai_models[0]
                for r in recs:
                    r.model_used = model
                    r.fallback_used = fallback_used
                return recs, model, fallback_used

            except Exception as exc:
                state.requests_failed += 1
                state.last_error = str(exc)[:200]
                last_err = f"{model}: {state.last_error}"
                logger.warning("AI model %s failed: %s", model, exc)
                state.cooldown_until = time.monotonic() + settings.rate_limit_cooldown_sec

        logger.error("All AI models failed (%s); using heuristic fallback", last_err)
        recs = self._heuristic_fallback(matches, last_err)
        return recs, "heuristic-fallback", True

    async def _analyze_with_chat_api(
        self,
        model: str,
        matches: list[MatchEvent],
        now_utc: datetime,
        tz: ZoneInfo,
    ) -> list[BetRecommendation]:
        match_blocks = "\n\n---\n\n".join(
            ev.to_analysis_prompt_block(now_utc, tz) for ev in matches
        )
        system_prompt = (
            "Ты — ведущий спортивный аналитик и специалист по теории вероятностей. "
            "Твоя задача: для КАЖДОГО предоставленного матча составить список ВСЕХ возможных ставок с ВЫСОКОЙ вероятностью прохода.\n"
            "ТРЕБОВАНИЯ:\n"
            "1. Для КАЖДОГО матча ОБЯЗАТЕЛЬНО выдай от 3 до 5 (максимум до 6) различных событий/ставок с максимальной проходимостью.\n"
            "2. Выбирай только надёжные, осторожные маркеты с солидным запасом безопасности:\n"
            "   - Двойной шанс (1X, X2)\n"
            "   - Тотал с запасом (ТБ 1.5, ТМ 3.5, ТБ 1.0, ИТБ 0.5/1.0)\n"
            "   - Фора со страховкой (Ф1 (+1.5), Ф2 (+1.5), Ф1 (0))\n"
            "   - Исход (П1/П2) только если фаворит очевиден\n"
            "   - Обе команды забьют (ОЗ - Да/Нет) по статистике\n"
            "3. Для КАЖДОГО события обязательно укажи реалистичный букмекерский коэффициент (odds, например: 1.25, 1.34, 1.48, 1.62).\n"
            "4. Внутри каждого матча события должны быть отсортированы строго по убыванию вероятности (самое надежное — первым).\n"
            "5. Для каждой ставки укажи краткое обоснование, опираясь на форму команд, турнирную таблицу, коэффициенты и прогнозы сайтов-источников.\n"
            "Верни СТРОГО валидный JSON-массив без markdown-оберток:\n"
            "[\n"
            "  {\n"
            '    "match_id": "...",\n'
            '    "bets": [\n'
            '      {"bet": "1X (Хозяева не проиграют)", "odds": "1.28", "probability_pct": 88, "confidence_label": "Высокая", "reasoning": "...", "market_type": "Двойной шанс"},\n'
            '      {"bet": "Тотал больше 1.5 гола", "odds": "1.35", "probability_pct": 84, "confidence_label": "Высокая", "reasoning": "...", "market_type": "Тотал"},\n'
            '      {"bet": "Фора 1 (0)", "odds": "1.42", "probability_pct": 78, "confidence_label": "Высокая", "reasoning": "...", "market_type": "Фора"},\n'
            '      {"bet": "Индивидуальный тотал 1 больше 1.0", "odds": "1.48", "probability_pct": 74, "confidence_label": "Средне-высокая", "reasoning": "...", "market_type": "ИТБ"}\n'
            "    ]\n"
            "  }\n"
            "]"
        )
        user_prompt = (
            f"Проанализируй эти {len(matches)} матчей и для каждого дай до 6 наиболее проходимых ставок с коэффициентами:\n\n"
            f"{match_blocks}"
        )

        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 3400,
        }
        if "nemotron" in model:
            payload["reasoning"] = {"effort": "low"}

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://t.me/sport_bot",
            "X-Title": "Sport Bot",
        }

        async with httpx.AsyncClient(timeout=55.0) as client:
            resp = await client.post(settings.openrouter_chat_url, json=payload, headers=headers)

        if resp.status_code != 200:
            body_txt = resp.text[:400]
            if _is_limit_or_transient_error(resp.status_code, body_txt):
                raise RuntimeError(f"Rate/limit error HTTP {resp.status_code}: {body_txt}")
            raise RuntimeError(f"HTTP {resp.status_code}: {body_txt}")

        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"API error: {data['error']}")

        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        content = msg.get("content") or ""
        if not content.strip():
            reasoning = msg.get("reasoning") or ""
            if "[" in reasoning and "]" in reasoning:
                content = reasoning
            else:
                raise RuntimeError("Empty content from model")

        parsed = _extract_json_array(content)
        by_id = {str(item.get("match_id", "")): item for item in parsed}

        recommendations: list[BetRecommendation] = []
        for idx, ev in enumerate(matches):
            item = by_id.get(ev.match_id)
            if item is None and idx < len(parsed):
                item = parsed[idx]
            if item is None:
                item = {}

            raw_bets = item.get("bets")
            if not isinstance(raw_bets, list) or not raw_bets:
                # If model returned single bet structure, wrap it
                raw_bets = [
                    {
                        "bet": item.get("best_bet") or "1X (Хозяева не проиграют)",
                        "probability_pct": item.get("probability_pct") or 78,
                        "confidence_label": item.get("confidence_label") or "Высокая",
                        "reasoning": item.get("reasoning") or "Высокая надежность по статистике.",
                    }
                ]

            normalized_bets = _normalize_bet_options(raw_bets, ev)
            recommendations.append(
                BetRecommendation(
                    match=ev,
                    bets=normalized_bets,
                    model_used=model,
                )
            )
        return recommendations

    async def _analyze_with_decisions_api(
        self,
        model: str,
        matches: list[MatchEvent],
        now_utc: datetime,
        tz: ZoneInfo,
    ) -> list[BetRecommendation]:
        """Evaluate each match via OpenRouter /api/alpha/decisions for perplexity/pplx-decider-v1.3:free."""
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://t.me/sport_bot",
            "X-Title": "Sport Bot",
        }

        async def _eval_one(client: httpx.AsyncClient, ev: MatchEvent) -> BetRecommendation:
            sport = ev.sport
            if sport == "Футбол":
                markets = {
                    "double_chance": "1X (Хозяева не проиграют)",
                    "double_chance_away": "X2 (Гости не проиграют)",
                    "total_over": "Тотал больше 1.5 гола (ТБ 1.5)",
                    "total_under": "Тотал меньше 3.5 голов (ТМ 3.5)",
                    "handicap_home": "Фора 1 (+1.5)",
                    "both_score": "Обе команды забьют (ОЗ - Да)",
                }
            elif sport == "Баскетбол":
                markets = {
                    "home_win": "Победа хозяев с ОТ",
                    "away_win": "Победа гостей с ОТ",
                    "home_hcap": "Фора 1 (+6.5)",
                    "away_hcap": "Фора 2 (+6.5)",
                    "total_safe": "Тотал в надежном диапазоне",
                }
            elif sport == "Хоккей":
                markets = {
                    "home_safe": "1X (Хозяева не проиграют в осн. время)",
                    "away_safe": "X2 (Гости не проиграют в осн. время)",
                    "total_over": "Тотал больше 3.5 шайб (ТБ 3.5)",
                    "total_under": "Тотал меньше 6.5 шайб (ТМ 6.5)",
                    "handicap_home": "Фора 1 (+1.5)",
                }
            else:
                markets = {
                    "p1": "П1 (Победа 1-го игрока)",
                    "p2": "П2 (Победа 2-го игрока)",
                    "set1": "Фора 1 (+1.5 по сетам)",
                    "set2": "Фора 2 (+1.5 по сетам)",
                    "games_total": "Тотал больше 20.5 геймов",
                }

            payload = {
                "model": model,
                "state": ev.to_analysis_prompt_block(now_utc, tz),
                "questions": {
                    "safest_option": {
                        "type": "choice",
                        "instructions": "Rank and score which betting markets are safest and most likely to win.",
                        "criteria": markets,
                    },
                    "high_confidence": {
                        "type": "noul",
                        "instructions": "Is the top selected market highly probable (>=75%)?",
                    },
                },
            }
            resp = await client.post(settings.openrouter_decisions_url, json=payload, headers=headers)
            if resp.status_code != 200:
                raise RuntimeError(f"Decisions HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            answers = data.get("answers") or {}
            safest = answers.get("safest_option") or {}
            probs = safest.get("probabilities") or {}
            noul_val = float((answers.get("high_confidence") or {}).get("noul", 0.70))

            sorted_options = sorted(probs.items(), key=lambda x: -x[1])
            bets_list: list[SingleBetOption] = []
            srcs = ", ".join(ev.sources[:4]) if ev.sources else "открытые данные"

            for key, raw_p in sorted_options[:5]:
                label = markets.get(key, key)
                prob_pct = int(round(max(56.0, min(92.0, (float(raw_p) * 0.7 + noul_val * 0.3) * 100))))
                conf = "Очень высокая" if prob_pct >= 82 else ("Высокая" if prob_pct >= 74 else "Средне-высокая")
                reason = f"Оценено математической моделью OpenRouter Decisions по источникам ({srcs})."
                bets_list.append(
                    SingleBetOption(
                        bet=label,
                        probability_pct=prob_pct,
                        confidence_label=conf,
                        reasoning=reason,
                        market_type="Аналитический прогноз",
                    )
                )

            # Ensure minimum 3..5 options
            normalized = _normalize_bet_options(
                [
                    {
                        "bet": b.bet,
                        "probability_pct": b.probability_pct,
                        "confidence_label": b.confidence_label,
                        "reasoning": b.reasoning,
                        "market_type": b.market_type,
                    }
                    for b in bets_list
                ],
                ev,
            )
            return BetRecommendation(
                match=ev,
                bets=normalized,
                model_used=model,
            )

        async with httpx.AsyncClient(timeout=35.0) as client:
            out: list[BetRecommendation] = []
            for ev in matches:
                out.append(await _eval_one(client, ev))
            return out

    def _heuristic_fallback(self, matches: list[MatchEvent], err_note: str) -> list[BetRecommendation]:
        recs: list[BetRecommendation] = []
        for ev in matches:
            fallback_raw = []
            if ev.sport == "Футбол":
                fallback_raw = [
                    {"bet": "1X (Хозяева не проиграют)", "probability_pct": 82, "confidence_label": "Высокая", "reasoning": "Домашняя форма и двойной шанс обеспечивают минимальный риск."},
                    {"bet": "Тотал больше 1.5 гола (ТБ 1.5)", "probability_pct": 79, "confidence_label": "Высокая", "reasoning": "Осторожный результативный порог для матча."},
                    {"bet": "Фора 1 (+1.5)", "probability_pct": 84, "confidence_label": "Высокая", "reasoning": "Фора с солидной страховкой в полтора мяча."},
                    {"bet": "Индивидуальный тотал хозяев больше 0.5", "probability_pct": 76, "confidence_label": "Средне-высокая", "reasoning": "Стабильная результативность хозяев на домашней арене."},
                ]
            else:
                fallback_raw = [
                    {"bet": "Фора 1 (+3.5)", "probability_pct": 80, "confidence_label": "Высокая", "reasoning": "Запас по форе защищает от плотной концовки."},
                    {"bet": "Победа фаворита со страховкой", "probability_pct": 76, "confidence_label": "Высокая", "reasoning": "Преимущество по ключевым метрикам формы."},
                    {"bet": "Тотал в безопасном коридоре", "probability_pct": 74, "confidence_label": "Средне-высокая", "reasoning": "Матч ожидается в рамках среднестатистического темпа."},
                ]
            norm_bets = _normalize_bet_options(fallback_raw, ev)
            recs.append(
                BetRecommendation(
                    match=ev,
                    bets=norm_bets,
                    model_used="heuristic-fallback",
                    fallback_used=True,
                    error_note=err_note,
                )
            )
        return recs
