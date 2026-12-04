import asyncio
import html
import logging
import os
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from ai_analyzer import AIAnalyzer, build_coupons
from config import settings
from sources.aggregator import SportsAggregator
from sources.models import BetRecommendation, BettingCoupon

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("sports_bot")

router = Router()
aggregator = SportsAggregator()
analyzer = AIAnalyzer()
known_users: set[int] = set()

SPORT_EMOJI = {
    "Футбол": "⚽",
    "Баскетбол": "🏀",
    "Хоккей": "🏒",
    "Теннис": "🎾",
}


class CollectFlow(StatesGroup):
    waiting_count = State()


def main_reply_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    rows = [
        [
            KeyboardButton(text="⏱ События через 20 минут"),
            KeyboardButton(text="🕒 События через 50 минут"),
        ],
        [
            KeyboardButton(text="🤖 Статус ИИ и источников"),
        ],
    ]
    if user_id == settings.admin_id:
        rows[1].append(KeyboardButton(text="⚙️ Админ-панель"))
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def main_inline_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text="⏱ Начало через 20 минут", callback_data="window:20"
            ),
            InlineKeyboardButton(
                text="🕒 Начало через 50 минут", callback_data="window:50"
            ),
        ],
        [
            InlineKeyboardButton(
                text="🤖 Статус ИИ и сайтов", callback_data="status:info"
            )
        ],
    ]
    if user_id == settings.admin_id:
        rows.append(
            [InlineKeyboardButton(text="⚙️ Админ-панель", callback_data="admin:panel")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def count_keyboard(window_minutes: int) -> InlineKeyboardMarkup:
    counts = [4, 5, 6, 8, 10]
    buttons = [
        InlineKeyboardButton(
            text=f"{n} матчей" if n >= 5 else f"{n} матча",
            callback_data=f"collect:{window_minutes}:{n}",
        )
        for n in counts
    ]
    rows = [
        buttons[:3],
        buttons[3:],
        [InlineKeyboardButton(text="⬅️ Назад к выбору времени", callback_data="menu:home")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_inline_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔄 Сбросить лимиты ИИ", callback_data="admin:reset_ai"
                ),
                InlineKeyboardButton(
                    text="🗑 Обновить кэш матчей", callback_data="admin:clear_cache"
                ),
            ],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:home")],
        ]
    )


def _split_html_chunks(blocks: list[str], limit: int = 3800) -> list[str]:
    chunks: list[str] = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            if len(block) <= limit:
                current = block
            else:
                chunks.append(block[:limit])
                current = ""
    if current:
        chunks.append(current)
    return chunks


def _format_coupon_block(coupon: BettingCoupon, tz: ZoneInfo, now_utc: datetime, badge: str) -> str:
    if not coupon.legs:
        return ""
    lines = [
        f"{badge} <b>{html.escape(coupon.title)}</b>",
        f"💹 Общий коэффициент купона: <b>{coupon.total_odds:.2f}</b> | "
        f"Вероятность: <b>{coupon.combined_probability_pct}%</b>",
    ]
    if coupon.note:
        lines.append(f"<i>{html.escape(coupon.note)}</i>")

    for idx, leg in enumerate(coupon.legs, start=1):
        ev = leg.match
        opt = leg.option
        local_dt = ev.start_time_utc.astimezone(tz)
        mins_left = max(0, int(round(ev.minutes_until_start(now_utc))))
        emoji = SPORT_EMOJI.get(ev.sport, "🏅")
        lines.append(
            f"  {idx}. {emoji} <code>{html.escape(ev.home_team)} — {html.escape(ev.away_team)}</code> "
            f"({local_dt.strftime('%H:%M')}, +{mins_left} мин)\n"
            f"     🎯 <b>{html.escape(opt.bet)}</b> • Кэф <b>{html.escape(opt.odds)}</b> "
            f"• <b>{opt.probability_pct}%</b>"
        )
    return "\n".join(lines)


def _format_recommendations(
    recs: list[BetRecommendation],
    window_minutes: int,
    model_used: str,
    fallback_used: bool,
    note: str,
) -> list[str]:
    tz = ZoneInfo(settings.timezone_name)
    now_utc = datetime.now(timezone.utc)

    super_coupon, full_coupon = build_coupons(recs)

    fallback_badge = " (резервная модель)" if fallback_used else " (основная модель)"
    header_lines = [
        f"🎟 <b>Генератор купонов (~{window_minutes} мин) • Кэфы {settings.min_odds:.2f}–{settings.max_odds:.2f}</b>",
        f"🤖 ИИ-модель: <code>{html.escape(model_used)}</code>{fallback_badge}",
        f"📌 Собрано матчей: <b>{len(recs)}</b> (огромная проходимость, кэф строго {settings.min_odds:.2f}–{settings.max_odds:.2f})",
    ]
    if note:
        header_lines.append(f"ℹ️ <i>{html.escape(note)}</i>")

    blocks: list[str] = ["\n".join(header_lines)]

    super_block = _format_coupon_block(super_coupon, tz, now_utc, "🛡")
    if super_block:
        blocks.append(super_block)

    full_block = _format_coupon_block(full_coupon, tz, now_utc, "🎟")
    if full_block:
        blocks.append(full_block)

    num_emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣"]

    for idx, rec in enumerate(recs, start=1):
        ev = rec.match
        emoji = SPORT_EMOJI.get(ev.sport, "🏅")
        local_dt = ev.start_time_utc.astimezone(tz)
        mins_left = max(0, int(round(ev.minutes_until_start(now_utc))))
        sources_str = ", ".join(ev.sources) if ev.sources else "Открытые спортивные данные"

        odds_line = ""
        if ev.odds:
            odds_txt = "; ".join(f"{k}: {v}" for k, v in ev.odds.items())
            odds_line = f"\n💹 Коэффициенты букмекеров: <i>{html.escape(odds_txt)}</i>"

        tips_block = ""
        if ev.external_predictions:
            tips_txt = " ; ".join(ev.external_predictions[:5])
            tips_block = f"\n📊 Прогнозы сайтов: <i>{html.escape(tips_txt)}</i>"

        bets_lines = []
        for b_idx, b in enumerate(rec.bets[:6]):
            e_num = num_emojis[b_idx] if b_idx < len(num_emojis) else f"{b_idx+1}."
            odds_str = f"<b>Кэф {html.escape(b.odds)}</b>" if b.odds else ""
            sep = " • " if odds_str else ""
            bets_lines.append(
                f"{e_num} <b>{html.escape(b.bet)}</b>\n"
                f"   💰 {odds_str}{sep}Вероятность: <b>{b.probability_pct}%</b> <i>({html.escape(b.confidence_label)})</i>\n"
                f"   💡 {html.escape(b.reasoning)}"
            )

        card = (
            f"<b>{idx}. {emoji} <code>{html.escape(ev.home_team)} — {html.escape(ev.away_team)}</code></b> 📋 <i>(нажмите для копирования)</i>\n"
            f"🏆 {html.escape(ev.sport)} • {html.escape(ev.league)}\n"
            f"🕒 Начало: <b>{local_dt.strftime('%d.%m %H:%M')}</b> ({html.escape(settings.timezone_name)}, "
            f"{ev.start_time_utc.strftime('%H:%M')} UTC, через <b>{mins_left} мин</b>)\n"
            f"🌐 Откуда взята информация: <b>{html.escape(sources_str)}</b>"
            f"{odds_line}"
            f"{tips_block}\n\n"
            f"🎯 <b>Проходимые события в купон (топ-{len(rec.bets[:6])}, кэф 1.20–1.80):</b>\n"
            + "\n".join(bets_lines)
        )
        blocks.append(card)

    blocks.append(
        "⚠️ <i>Дисклеймер: купоны, коэффициенты и вероятности сформированы ИИ на базе открытой статистики и сайтов прогнозов.</i>"
    )
    return _split_html_chunks(blocks)


def _format_status_text() -> str:
    models_lines = []
    for idx, st in enumerate(analyzer.get_status_report(), start=1):
        if st.is_on_cooldown:
            status = f"⏳ Лимит/пауза ({st.cooldown_remaining_sec} сек)"
        else:
            status = "✅ Готова"
        models_lines.append(
            f"{idx}. <code>{html.escape(st.name)}</code> — {status} "
            f"(OK: {st.requests_ok}, Ошибок: {st.requests_failed})"
        )

    src_stats = aggregator.get_source_stats()
    if src_stats:
        src_text = "\n".join(f"• {html.escape(k)}: <b>{v}</b> записей" for k, v in src_stats.items())
    else:
        src_text = (
            "• 365Scores, LiveScore, ESPN (расписание, форма, таблицы, кэфы)\n"
            "• Statarea, Vitibet, SportyTrader, MightyTips, WebSearch (неофициальные прогнозы)"
        )

    return (
        "🤖 <b>Цепочка ИИ-моделей (автопереключение при лимите):</b>\n"
        + "\n".join(models_lines)
        + "\n\n🌐 <b>Подключённые источники данных:</b>\n"
        + src_text
    )


async def _ask_match_count(target: Message | CallbackQuery, state: FSMContext, window_minutes: int) -> None:
    await state.set_state(CollectFlow.waiting_count)
    await state.update_data(window_minutes=window_minutes)
    text = (
        f"⏱ Выбрано окно: <b>события с началом через ~{window_minutes} минут</b>.\n\n"
        f"❓ <b>Сколько матчей собрать и проанализировать?</b>\n"
        f"Минимум <b>{settings.min_matches}</b>, максимум <b>{settings.max_matches}</b>.\n"
        f"Нажмите кнопку ниже или просто отправьте число (например, <code>6</code>):"
    )
    kb = count_keyboard(window_minutes)
    if isinstance(target, CallbackQuery) and target.message:
        await target.message.edit_text(text, reply_markup=kb)
        await target.answer()
    elif isinstance(target, Message):
        await target.answer(text, reply_markup=kb)


async def _run_collection_and_reply(
    chat_msg: Message,
    user_id: int,
    window_minutes: int,
    desired_count: int,
) -> None:
    known_users.add(user_id)
    progress = await chat_msg.answer(
        f"🔍 Собираю <b>{desired_count}</b> матчей (старт ~через {window_minutes} мин) "
        f"с официальных и неофициальных сайтов..."
    )
    try:
        events, note = await aggregator.collect_matches(window_minutes, desired_count)
        if not events:
            await progress.edit_text(
                "😔 Сейчас не удалось найти подходящие предстоящие матчи. Попробуйте чуть позже или нажмите /start.",
                reply_markup=main_inline_keyboard(user_id),
            )
            return

        await progress.edit_text(
            f"📊 Найдено <b>{len(events)}</b> матчей. Обогатил форму и прогнозы.\n"
            f"🧠 Запускаю анализ ИИ (<i>при исчерпании лимита автоматически переключусь на резервную модель</i>)..."
        )

        recs, model_used, fallback_used = await analyzer.analyze_matches(events)
        chunks = _format_recommendations(recs, window_minutes, model_used, fallback_used, note)

        await progress.edit_text(chunks[0])
        for extra_chunk in chunks[1:]:
            await chat_msg.answer(extra_chunk)
        await chat_msg.answer(
            "Выберите следующее действие:",
            reply_markup=main_inline_keyboard(user_id),
        )
    except Exception as exc:
        logger.exception("Error while analyzing matches")
        await progress.edit_text(
            f"⚠️ Произошла ошибка при сборе/анализе: <code>{html.escape(str(exc)[:300])}</code>",
            reply_markup=main_inline_keyboard(user_id),
        )


@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    uid = message.from_user.id if message.from_user else 0
    known_users.add(uid)
    welcome = (
        "👋 <b>Спорт бот — Генератор купонов</b>\n\n"
        "Я сканирую спортивные базы и сайты прогнозов:\n"
        "• <b>365Scores, LiveScore, ESPN</b> (расписания, форма, таблицы, коэффициенты)\n"
        "• <b>LiveResult, LiveSport, Prognozist, 1vse-pro-sport, Sports.ru, Sportandbets, Betzona, Statarea, Vitibet</b> (аналитика и прогнозы экспертов)\n\n"
        f"🎟 Собираю готовые <b>купоны с огромной вероятностью прохода</b> "
        f"и коэффициентами строго от <b>{settings.min_odds:.2f}</b> до <b>{settings.max_odds:.2f}</b> "
        "(до 6 вариантов событий на каждый матч + копирование названия в 1 клик).\n\n"
        "Выберите окно времени до старта событий (<b>20</b> или <b>50 минут</b>):"
    )
    await message.answer(welcome, reply_markup=main_reply_keyboard(uid))
    await message.answer("👇 Быстрый старт:", reply_markup=main_inline_keyboard(uid))


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    uid = message.from_user.id if message.from_user else 0
    if uid != settings.admin_id:
        await message.answer("⛔ Доступ только для администратора.")
        return
    await message.answer(
        f"⚙️ <b>Админ-панель</b>\n👥 Пользователей в сессии: <b>{len(known_users)}</b>\n\n"
        + _format_status_text(),
        reply_markup=admin_inline_keyboard(),
    )


@router.message(F.text == "⏱ События через 20 минут")
async def btn_window_20(message: Message, state: FSMContext) -> None:
    await _ask_match_count(message, state, 20)


@router.message(F.text == "🕒 События через 50 минут")
async def btn_window_50(message: Message, state: FSMContext) -> None:
    await _ask_match_count(message, state, 50)


@router.message(F.text == "🤖 Статус ИИ и источников")
async def btn_status(message: Message) -> None:
    await message.answer(_format_status_text())


@router.message(F.text == "⚙️ Админ-панель")
async def btn_admin(message: Message) -> None:
    await cmd_admin(message)


@router.callback_query(F.data == "menu:home")
async def cb_menu_home(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    uid = callback.from_user.id
    if callback.message:
        await callback.message.edit_text(
            "Выберите окно времени до начала матчей:",
            reply_markup=main_inline_keyboard(uid),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("window:"))
async def cb_window(callback: CallbackQuery, state: FSMContext) -> None:
    window_minutes = int(callback.data.split(":")[1])
    await _ask_match_count(callback, state, window_minutes)


@router.callback_query(F.data.startswith("collect:"))
async def cb_collect(callback: CallbackQuery, state: FSMContext) -> None:
    _, win_s, cnt_s = callback.data.split(":")
    window_minutes = int(win_s)
    desired_count = int(cnt_s)
    await state.clear()
    await callback.answer(f"Собираю {desired_count} матчей...")
    if callback.message:
        await _run_collection_and_reply(
            callback.message, callback.from_user.id, window_minutes, desired_count
        )


@router.callback_query(F.data == "status:info")
async def cb_status(callback: CallbackQuery) -> None:
    if callback.message:
        await callback.message.answer(_format_status_text())
    await callback.answer()


@router.callback_query(F.data.startswith("admin:"))
async def cb_admin(callback: CallbackQuery) -> None:
    if callback.from_user.id != settings.admin_id:
        await callback.answer("Нет доступа", show_alert=True)
        return
    action = callback.data.split(":")[1]
    if action == "reset_ai":
        analyzer.reset_cooldowns()
        await callback.answer("Лимиты/паузы моделей сброшены!", show_alert=True)
    elif action == "clear_cache":
        aggregator.clear_cache()
        await callback.answer("Кэш матчей очищен!", show_alert=True)
    else:
        await callback.answer()

    if callback.message:
        await callback.message.edit_text(
            f"⚙️ <b>Админ-панель</b>\n👥 Пользователей в сессии: <b>{len(known_users)}</b>\n\n"
            + _format_status_text(),
            reply_markup=admin_inline_keyboard(),
        )


@router.message(CollectFlow.waiting_count)
async def handle_manual_count(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer(
            f"Пожалуйста, введите число от <b>{settings.min_matches}</b> до <b>{settings.max_matches}</b> "
            f"или выберите кнопку выше."
        )
        return
    count = int(raw)
    if count < settings.min_matches or count > settings.max_matches:
        await message.answer(
            f"Количество матчей должно быть от <b>{settings.min_matches}</b> до <b>{settings.max_matches}</b>. "
            f"Введите другое число:"
        )
        return

    data = await state.get_data()
    window_minutes = int(data.get("window_minutes", 20))
    await state.clear()
    uid = message.from_user.id if message.from_user else 0
    await _run_collection_and_reply(message, uid, window_minutes, count)


async def _start_healthcheck_server() -> None:
    port_env = os.getenv("PORT")
    if not port_env:
        return
    try:
        port = int(port_env)
        async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.read(512)
                body = b'{"status":"ok","bot":"online"}'
                response = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n".encode("ascii")
                    + b"Connection: close\r\n\r\n"
                    + body
                )
                writer.write(response)
                await writer.drain()
            except Exception:
                pass
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_server(handle_client, "0.0.0.0", port)
        logger.info("Healthcheck web server running on port %s (Render/Cloud ready)", port)
        asyncio.create_task(server.serve_forever())
    except Exception as exc:
        logger.warning("Could not bind healthcheck port: %s", exc)


async def _keep_alive_task() -> None:
    """Send an external HTTP ping every 7 minutes to keep Render instance awake 24/7."""
    render_url = os.getenv("RENDER_EXTERNAL_URL") or "https://sport-bot-sq58.onrender.com"
    if not render_url:
        return
    await asyncio.sleep(60)
    while True:
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.get(render_url)
                logger.info("24/7 keep-alive ping to %s: HTTP %s", render_url, r.status_code)
        except Exception as exc:
            logger.warning("Keep-alive ping exception: %s", exc)
        await asyncio.sleep(7 * 60)


async def main() -> None:
    if not settings.telegram_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing in .env")
    if not settings.openrouter_api_key:
        raise RuntimeError("OPENROUTER_API_KEY is missing in .env")

    await _start_healthcheck_server()
    asyncio.create_task(_keep_alive_task())

    bot = Bot(
        token=settings.telegram_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    logger.info("Bot starting polling... Admin ID: %s", settings.admin_id)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
