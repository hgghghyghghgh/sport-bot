import asyncio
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
from sources.models import (
    BetRecommendation,
    BettingCoupon,
    CouponLeg,
    MatchEvent,
    SingleBetOption,
)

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

    # Partial recovery: if response got truncated mid-array, salvage all complete match dicts
    salvaged: list[dict[str, Any]] = []
    pos = 0
    while pos < len(cleaned):
        idx = cleaned.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(cleaned[idx:])
            if isinstance(obj, dict) and ("match_id" in obj or "bets" in obj):
                salvaged.append(obj)
            pos = idx + end
        except json.JSONDecodeError:
            pos = idx + 1
    if salvaged:
        return salvaged

    raise ValueError(f"Expected JSON array from AI model; got: {cleaned[:160]!r}")


def _parse_odds_float(raw_odds: Any) -> float | None:
    if raw_odds is None:
        return None
    s = str(raw_odds).strip().replace(",", ".")
    m = re.search(r"(\d+\.\d{1,2})", s)
    if not m:
        return None
    val = float(m.group(1))
    return val if 1.01 <= val <= 50.0 else None


def _estimate_odds(prob: int, raw_odds: Any = None) -> str:
    """Return decimal betting odds string strictly within [min_odds, max_odds] (1.20..1.80)."""
    parsed = _parse_odds_float(raw_odds)
    if parsed is not None:
        if settings.min_odds <= parsed <= settings.max_odds:
            return f"{parsed:.2f}"
    # Derive realistic odds calibrated into [1.20, 1.80]
    calc = 0.96 / (max(prob, 53) / 100.0)
    clamped = max(settings.min_odds, min(settings.max_odds, calc))
    return f"{clamped:.2f}"


def _normalize_bet_options(raw_bets: list[dict[str, Any]], ev: MatchEvent) -> list[SingleBetOption]:
    """Ensure each match has 3..6 high-probability bet options strictly with odds in [1.20, 1.80]."""
    options: list[SingleBetOption] = []
    seen_bets = set()

    for item in raw_bets:
        bet_title = str(item.get("bet") or item.get("best_bet") or "").strip()
        if not bet_title or bet_title.lower() in seen_bets:
            continue

        # Enforce strict odds range: skip bets whose explicit odds are outside 1.20..1.80
        parsed_raw = _parse_odds_float(item.get("odds"))
        if parsed_raw is not None and not (settings.min_odds <= parsed_raw <= settings.max_odds):
            continue

        seen_bets.add(bet_title.lower())
        prob = int(max(55, min(94, int(item.get("probability_pct") or 76))))
        conf = str(
            item.get("confidence_label")
            or ("Огромная" if prob >= 83 else ("Очень высокая" if prob >= 76 else "Высокая"))
        )
        reason = str(
            item.get("reasoning") or "Высокая проходимость подтверждена статистикой и формой команд."
        ).strip()
        m_type = str(item.get("market_type") or "Основной").strip()
        odds_val = _estimate_odds(prob, parsed_raw)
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

    # Complement if fewer than 3 valid options in [1.20, 1.80]
    if len(options) < 3:
        sport = ev.sport
        if sport == "Футбол":
            complementary = [
                ("1X (Хозяева не проиграют)", 83, "1.24", "Двойной шанс", "Фактор домашнего поля и страховка от ничейного исхода."),
                ("Тотал больше 1.5 гола (ТБ 1.5)", 81, "1.28", "Тотал", "Осторожная планка тотала, пробиваемая в большинстве встреч."),
                ("Фора 1 (+1.0)", 84, "1.22", "Фора", "Плюсовая фора хозяев с надёжным запасом."),
                ("Тотал меньше 3.5 голов (ТМ 3.5)", 79, "1.34", "Тотал", "Запас по верховому тоталу для осторожной игры."),
                ("Индивидуальный тотал хозяев больше 0.5", 78, "1.35", "ИТБ", "Хозяева стабильно создают моменты в атаке."),
            ]
        elif sport == "Баскетбол":
            complementary = [
                ("Фора 1 (+6.5)", 83, "1.26", "Фора", "Плюсовая фора с запасом на плотную концовку."),
                ("Фора 2 (+8.5)", 81, "1.30", "Фора", "Широкий коридор форы со страховкой."),
                ("Победа фаворита с ОТ", 76, "1.40", "Исход", "Преимущество по текущей форме и составу."),
                ("Тотал в безопасном коридоре (ТБ мин.)", 77, "1.35", "Тотал", "Средний темп команд позволяет уверенно пробить базовый порог."),
            ]
        elif sport == "Хоккей":
            complementary = [
                ("Тотал больше 3.5 шайб (ТБ 3.5)", 84, "1.24", "Тотал", "Базовый результативный порог для большинства хоккейных лиг."),
                ("Фора 1 (+1.5)", 83, "1.26", "Фора", "Страховка от минимального поражения в 1 шайбу."),
                ("1X (Хозяева не проиграют в осн. время)", 78, "1.35", "Двойной шанс", "Хозяева регулярно набирают очки на домашнем льду."),
                ("Тотал меньше 6.5 шайб (ТМ 6.5)", 79, "1.32", "Тотал", "Команды редко пробивают аномально высокий тотал."),
            ]
        else:
            complementary = [
                ("Фора 1 (+1.5 по сетам)", 84, "1.24", "Фора", "Достаточно выиграть хотя бы один сет для прохода ставки."),
                ("Тотал больше 19.5 геймов", 78, "1.34", "Тотал", "Ожидается упорная борьба минимум в двух сетах."),
                ("П1 (Победа 1-го игрока)", 75, "1.42", "Исход", "Текущая игровая форма фаворита стабильнее соперника."),
            ]

        for bet_t, p, o, mtype, r in complementary:
            if bet_t.lower() not in seen_bets and len(options) < 5:
                seen_bets.add(bet_t.lower())
                options.append(
                    SingleBetOption(
                        bet=bet_t,
                        probability_pct=p,
                        confidence_label="Огромная" if p >= 83 else "Высокая",
                        reasoning=r,
                        odds=o,
                        market_type=mtype,
                    )
                )

    options.sort(key=lambda o: -o.probability_pct)
    return options[: settings.max_events_per_match]


def build_coupons(recs: list[BetRecommendation]) -> tuple[BettingCoupon, BettingCoupon]:
    """
    Build two ready-to-use coupons from analyzed matches:
      1. Super-reliable express coupon whose TOTAL combined odds stay within 1.20..1.80.
      2. Full coupon combining the top 1.20..1.80 pick from every selected match.
    """
    # 1. Full coupon (1 safest pick per match)
    full_legs: list[CouponLeg] = []
    full_odds = 1.0
    probs: list[int] = []
    for rec in recs:
        if not rec.bets:
            continue
        best = rec.bets[0]
        full_legs.append(CouponLeg(match=rec.match, option=best))
        try:
            full_odds *= float(best.odds)
        except ValueError:
            full_odds *= 1.25
        probs.append(best.probability_pct)

    avg_prob = int(round(sum(probs) / len(probs))) if probs else 0
    full_coupon = BettingCoupon(
        title="Полный купон на все выбранные матчи",
        legs=full_legs,
        total_odds=round(full_odds, 2),
        combined_probability_pct=avg_prob,
        note="В каждом матче выбрано самое надёжное событие с кэфом 1.20–1.80",
    )

    # 2. Super-safe coupon with TOTAL coupon odds strictly in [1.20, 1.80]
    # Flatten candidate safest options (prob >= 76, odds in 1.20..1.80), one per match max
    candidates: list[tuple[MatchEvent, SingleBetOption, float]] = []
    for rec in recs:
        if not rec.bets:
            continue
        # Prefer the lowest-risk (highest-probability) option for this match
        best_opt = max(rec.bets, key=lambda b: (b.probability_pct, -float(b.odds or 1.30)))
        try:
            k = float(best_opt.odds)
        except ValueError:
            k = 1.25
        if settings.min_odds <= k <= settings.max_odds:
            candidates.append((rec.match, best_opt, k))

    candidates.sort(key=lambda x: (-x[1].probability_pct, x[2]))

    best_pair: list[CouponLeg] = []
    best_pair_odds = 0.0
    best_pair_prob = 0

    # Try pairs of distinct matches whose product <= 1.80 (and >= 1.20)
    for i in range(len(candidates)):
        for j in range(i + 1, len(candidates)):
            m1, o1, k1 = candidates[i]
            m2, o2, k2 = candidates[j]
            prod = round(k1 * k2, 2)
            if settings.min_odds <= prod <= settings.max_odds:
                # Joint approximate probability
                joint_p = int(round((o1.probability_pct / 100.0) * (o2.probability_pct / 100.0) * 100))
                if joint_p > best_pair_prob or (joint_p == best_pair_prob and prod < best_pair_odds):
                    best_pair = [CouponLeg(match=m1, option=o1), CouponLeg(match=m2, option=o2)]
                    best_pair_odds = prod
                    best_pair_prob = joint_p

    if best_pair:
        super_coupon = BettingCoupon(
            title="Супер-надёжный купон (общий кэф 1.20–1.80)",
            legs=best_pair,
            total_odds=best_pair_odds,
            combined_probability_pct=best_pair_prob,
            note="Двойник с максимальной вероятностью прохода и общим кэфом строго 1.20–1.80",
        )
    elif candidates:
        m0, o0, k0 = candidates[0]
        super_coupon = BettingCoupon(
            title="Супер-надёжный купон (одинар, кэф 1.20–1.80)",
            legs=[CouponLeg(match=m0, option=o0)],
            total_odds=round(k0, 2),
            combined_probability_pct=o0.probability_pct,
            note="Максимально надёжный одинар в коридоре кэфов 1.20–1.80",
        )
    else:
        super_coupon = BettingCoupon(title="Супер-надёжный купон", legs=[], total_odds=1.0, combined_probability_pct=0)

    return super_coupon, full_coupon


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
        # Process in small batches of 2 matches so free models never truncate output
        if len(matches) > 2:
            batches = [matches[i : i + 2] for i in range(0, len(matches), 2)]
            results = await asyncio.gather(
                *(self._analyze_chat_batch(model, b, now_utc, tz) for b in batches)
            )
            merged: list[BetRecommendation] = []
            for chunk in results:
                merged.extend(chunk)
            return merged
        return await self._analyze_chat_batch(model, matches, now_utc, tz)

    async def _analyze_chat_batch(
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
            "Ты — спортивный аналитик и генератор надёжных купонов. "
            "Для КАЖДОГО матча подбери 3–5 (до 6) событий с ОГРОМНОЙ вероятностью прохода "
            "и кэфом СТРОГО от 1.20 до 1.80.\n"
            "Маркеты: 1X, X2, ТБ 1.5, ТМ 3.5, Ф1 (+1.0), Ф1 (0), ИТБ 0.5/1.0, П1/П2 (если кэф 1.20–1.80).\n"
            "Сортируй ставки внутри матча по убыванию вероятности. Обоснование — 1 короткое предложение.\n"
            "Верни СТРОГО компактный JSON-массив (без markdown и лишних переносов):\n"
            '[{"match_id":"...","bets":[{"bet":"1X (Хозяева не проиграют)","odds":"1.24","probability_pct":86,"confidence_label":"Огромная","reasoning":"..."}]}]'
        )
        user_prompt = (
            f"Собери купонные ставки (кэф 1.20–1.80) для {len(matches)} матчей:\n\n{match_blocks}"
        )

        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 3500,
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

            top_p = max([float(v) for v in probs.values()], default=0.3) or 0.3
            for rank, (key, raw_p) in enumerate(sorted_options[:5]):
                label = markets.get(key, key)
                rel = float(raw_p) / top_p
                prob_pct = int(round(max(62.0, min(86.0, 62.0 + rel * 16.0 + noul_val * 8.0 - rank * 2.0))))
                conf = "Огромная" if prob_pct >= 83 else ("Очень высокая" if prob_pct >= 76 else "Высокая")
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
                    {"bet": "1X (Хозяева не проиграют)", "odds": "1.24", "probability_pct": 83, "confidence_label": "Огромная", "reasoning": "Домашняя форма и двойной шанс обеспечивают минимальный риск."},
                    {"bet": "Тотал больше 1.5 гола (ТБ 1.5)", "odds": "1.28", "probability_pct": 81, "confidence_label": "Очень высокая", "reasoning": "Осторожный результативный порог для матча."},
                    {"bet": "Фора 1 (+1.0)", "odds": "1.22", "probability_pct": 84, "confidence_label": "Огромная", "reasoning": "Фора с солидной страховкой."},
                    {"bet": "Индивидуальный тотал хозяев больше 0.5", "odds": "1.35", "probability_pct": 77, "confidence_label": "Высокая", "reasoning": "Стабильная результативность хозяев на домашней арене."},
                ]
            else:
                fallback_raw = [
                    {"bet": "Фора 1 (+4.5)", "odds": "1.25", "probability_pct": 82, "confidence_label": "Очень высокая", "reasoning": "Запас по форе защищает от плотной концовки."},
                    {"bet": "Победа фаворита со страховкой", "odds": "1.34", "probability_pct": 78, "confidence_label": "Высокая", "reasoning": "Преимущество по ключевым метрикам формы."},
                    {"bet": "Тотал в безопасном коридоре", "odds": "1.40", "probability_pct": 75, "confidence_label": "Высокая", "reasoning": "Матч ожидается в рамках среднестатистического темпа."},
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
