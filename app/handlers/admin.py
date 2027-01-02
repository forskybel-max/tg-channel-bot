import asyncio
import html
import io
import json
import logging
import os
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.enums import ButtonStyle
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    PhotoSize,
)

from app.config import Config
from app.database import Database
from app.emojis import (
    category_icon_html,
    ce,
    ce_id,
    fmt_usd,
    item_icon_html,
    strip_custom_emoji_from_markup,
)
from app.handlers.payments import notify_purchase_bonuses
from app.handlers.user import format_item_card_text, render_screen
from app.keyboards import (
    build_admin_item_manage_kb,
    build_admin_item_opts_kb,
    build_admin_item_prices_kb,
    build_admin_item_text_kb,
    build_admin_main_kb,
    build_admin_pay_settings_kb,
    build_admin_ref_settings_kb,
    build_admin_settings_kb,
    build_cancel_kb,
    build_order_review_kb,
    build_wizard_preview_kb,
    format_price_badge,
)
from app.product_types import (
    PRODUCT_TYPES,
    demo_payload,
    is_stock_based,
    mode_of,
    split_stock_text,
)
from app.services.delivery import (
    MAX_ITEM_ATTACHMENTS,
    deliver_fulfilled_waiting_orders,
    deliver_item_content,
    format_attachment_label,
    get_item_attachments,
    notify_admins_missing_codes,
    serialize_attachments,
)
from app.services.exchange_rate import (
    compute_favorable_rub_rate,
    format_markup_pct,
    parse_live_base_rate,
    parse_markup_pct,
    refresh_rub_rate_in_db,
)
from app.services.payment_gateways import (
    BinanceClient,
    BinanceGeoBlockError,
    CryptoBotClient,
    PlategaClient,
    calculate_order_pricing,
    format_rub,
    format_usd_with_rub,
    get_max_topup_usd_cents,
    get_max_tx_rub,
    get_rub_per_usd,
    parse_bulk_discounts,
    rub_for_usd_cents,
)
from app.services.platega_service import (
    format_platega_balances,
    get_platega_credentials,
    get_platega_min_rub,
)
from app.validators import (
    INT32_MAX,
    decode_stock_bytes,
    is_valid_custom_emoji_id,
    is_valid_tg_url,
    normalize_channel_url,
    parse_bulk_discounts_input,
    parse_finite_float,
    parse_nonneg_int,
    parse_pos_int,
    parse_signed_int32,
    parse_usd_to_cents_safe,
)

logger = logging.getLogger(__name__)


def select_compact_photo_size(
    photos: list[PhotoSize], max_side: int = 1024
) -> PhotoSize:
    """Выбирает оптимальный PhotoSize (до 1024px, фоллбэк до 1280px) без тяжёлого 2560px HD-слоя."""
    within_1024 = [p for p in photos if max(p.width, p.height) <= max_side]
    if within_1024:
        return within_1024[-1]
    within_1280 = [p for p in photos if max(p.width, p.height) <= 1280]
    if within_1280:
        return within_1280[-1]
    return photos[-1]


async def normalize_banner_photo_id(message: Message) -> str:
    """
    Гарантирует лёгкий мгновенно загружаемый баннер (<=1280px, <=120 КБ без 2560px w-слоя).
    Если админ загрузил тяжёлое 2K/4K HD-фото, пересохраняет компактный слой как отдельный Photo-объект
    БЕЗ удаления сообщения, чтобы клиент Telegram не отменял автозагрузку (стрелка ↓).
    """
    photos = list(message.photo or [])
    if not photos:
        return ""
    top = photos[-1]
    if max(top.width, top.height) <= 1280 and (top.file_size or 0) <= 120_000:
        return top.file_id

    bot = message.bot
    if bot is None:
        return top.file_id

    compact = select_compact_photo_size(photos, max_side=1024)
    try:
        buf = io.BytesIO()
        await bot.download(compact.file_id, destination=buf)
        raw_bytes = buf.getvalue()
        if raw_bytes:
            sent = await message.answer_photo(
                photo=BufferedInputFile(raw_bytes, filename="banner_opt.jpg"),
                caption="⚡ <i>Баннер оптимизирован для мгновенной загрузки.</i>",
                parse_mode="HTML",
                disable_notification=True,
            )
            if sent.photo:
                return sent.photo[-1].file_id
    except Exception as exc:
        logger.warning("Не удалось оптимизировать HD-баннер, используем оригинал: %s", exc)
    return top.file_id


class AdminStates(StatesGroup):
    # Создание материала
    new_category = State()
    new_cat_inline = State()
    new_title = State()
    new_description = State()
    new_content = State()
    new_prices = State()
    new_cover = State()
    new_icon = State()

    # Редактирование материала, поиск и склад
    edit_item_field = State()
    edit_item_file = State()
    edit_item_cover = State()
    edit_item_icon = State()
    add_stock_keys = State()
    del_stock_keys = State()
    item_search = State()

    # Категории
    new_cat_title = State()
    edit_cat_field = State()
    edit_cat_banner = State()

    # Настройки
    edit_setting_text = State()
    edit_setting_photo = State()

    # Управление бонусами, балансом и эмодзи
    give_bonus = State()
    give_balance = State()
    inspect_emoji = State()

    # Рассылка
    broadcast_msg = State()
    broadcast_btn = State()

    # Ответ в поддержку
    reply_user = State()


def _extract_html(message: Message) -> str:
    if message.text or message.caption:
        try:
            return (message.html_text or "").strip()
        except Exception:
            return (message.text or message.caption or "").strip()
    return ""


def _extract_media(message: Message) -> tuple[str, str, str]:
    """Извлекает (file_id, file_type, display_name) из поддерживаемых вложений Telegram."""
    if message.document:
        return (
            message.document.file_id,
            "document",
            (message.document.file_name or "Файл")[:120],
        )
    if message.video:
        return (
            message.video.file_id,
            "video",
            (message.video.file_name or "Видео")[:120],
        )
    if message.photo:
        return message.photo[-1].file_id, "photo", "Фото"
    if message.audio:
        name = message.audio.file_name or message.audio.title or "Аудио"
        return message.audio.file_id, "audio", name[:120]
    if message.voice:
        return message.voice.file_id, "voice", "Голосовое"
    if message.animation:
        return (
            message.animation.file_id,
            "animation",
            (message.animation.file_name or "GIF")[:120],
        )
    if message.video_note:
        return message.video_note.file_id, "video_note", "Кружочек"
    return "", "", ""


def parse_icon_input(
    raw: str, custom_emoji_ids: list[str] | None = None
) -> tuple[bool, str]:
    """
    Разбирает ввод иконки товара.
    Возвращает (is_valid, icon_value), где '' означает сброс на иконку по умолчанию.
    """
    cleaned = (raw or "").strip()
    if cleaned == "-":
        return True, ""
    for cid in custom_emoji_ids or []:
        c = str(cid or "").strip()
        if is_valid_custom_emoji_id(c):
            return True, c
    if is_valid_custom_emoji_id(cleaned):
        return True, cleaned
    # Отклоняем короткие числа (<10 цифр), HTML-символы (<, >, &) и команды (/...)
    if not cleaned or len(cleaned) > 12:
        return False, ""
    if any(ch in cleaned for ch in "<>&/") or (cleaned.isascii() and cleaned.isdigit()):
        return False, ""
    return True, cleaned


async def send_with_retry(
    send_fn: Callable[[], Awaitable[Any]],
    *,
    max_retries: int = 3,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    cancel_event: asyncio.Event | None = None,
) -> str:
    """
    Выполняет отправку одного сообщения с корректным повтором при TelegramRetryAfter.
    Возвращает: 'sent' | 'blocked' | 'error'.
    """
    for attempt in range(max_retries):
        if cancel_event is not None and cancel_event.is_set():
            return "error"
        try:
            await send_fn()
            return "sent"
        except TelegramRetryAfter as exc:
            if attempt + 1 >= max_retries:
                logger.warning("send_with_retry: RetryAfter exhausted: %s", exc)
                return "error"
            wait_sec = float(exc.retry_after) + 1.0
            if cancel_event is not None:
                try:
                    await asyncio.wait_for(cancel_event.wait(), timeout=wait_sec)
                    return "error"
                except asyncio.TimeoutError:
                    pass
            else:
                await sleep_fn(wait_sec)
        except TelegramForbiddenError:
            return "blocked"
        except Exception as exc:
            logger.debug("send_with_retry error: %s", exc)
            return "error"
    return "error"


def _parse_usd_to_cents(raw: str) -> int | None:
    return parse_usd_to_cents_safe(raw)


def _build_restock_message(
    item: dict[str, Any], added_count: int, settings: dict[str, str]
) -> str:
    """Формирует красивую карточку пополнения товара 1-в-1 как на Скрине 6."""
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    is_limited = is_stock_based(item)
    stock_now = int(item.get("stock_count") or 0)
    price_str = format_price_badge(item, settings)

    lines = [
        f"{ce('speaker', use_ce)} <b>Пополнение товара</b>\n",
        f"{item_icon_html(item, use_ce=use_ce)} <b>{html.escape(item['title'])}</b>",
    ]
    if added_count > 0:
        lines.append(f"{ce('gear', use_ce)} Добавлено: <b>{added_count}</b>")
    lines.append(f"{ce('dollar', use_ce)} Цена: <b>{price_str}</b>")
    if not is_limited:
        lines.append(f"{ce('folder', use_ce)} В наличии: <b>∞</b>")
    elif stock_now > 0:
        lines.append(f"{ce('folder', use_ce)} В наличии: <b>{stock_now}</b>")

    return "\n".join(lines)


FIELD_RETURN_TAB: dict[str, str] = {
    "title": "text",
    "description": "text",
    "instruction_text": "text",
    "activation_url": "text",
    "guide_url": "text",
    "copy_snippet": "text",
    "price_usd_cents": "prices",
    "price_stars": "prices",
    "price_bonus_stars": "prices",
    "price_rub": "prices",
    "bulk_discounts_json": "prices",
    "sort_order": "opts",
    "content_text": "",
}


def build_edit_field_prompt(
    item: dict[str, Any], field: str
) -> tuple[str, str | None, bool, str]:
    """
    Формирует подсказку редактирования поля товара с показом текущего значения.
    Возвращает (prompt_html, copy_text_or_none, can_send_copy_msg, return_tab).
    """
    title_esc = html.escape(str(item.get("title") or f"#{item.get('id', '')}"))
    ret_tab = FIELD_RETURN_TAB.get(field, "")

    rich_meta = {
        "description": (
            "📝 <b>Описание карточки</b>",
            "Отправьте новое описание (поддерживается форматирование и анимированные эмодзи) или <code>-</code>, чтобы очистить:",
        ),
        "instruction_text": (
            "📋 <b>Инструкция к товару</b>",
            "Отправьте новую инструкцию (показывается в карточке и после покупки) или <code>-</code>, чтобы убрать:",
        ),
        "content_text": (
            "📄 <b>Выдаваемый текст / ссылка</b>",
            "Отправьте новый текст или ссылку для выдачи покупателю (или <code>-</code>, чтобы очистить):",
        ),
    }
    if field in rich_meta:
        heading, footer = rich_meta[field]
        cur = str(item.get(field) or "").strip()
        if cur:
            if len(cur) <= 2800:
                cur_block = (
                    f"<b>Текущее значение:</b>\n{'─' * 20}\n{cur}\n{'─' * 20}\n"
                    "<i>Нажмите кнопку ниже, чтобы бот прислал текст отдельным сообщением — его легко скопировать со всеми эмодзи и поправить.</i>"
                )
            else:
                cur_block = (
                    f"<b>Текущее значение:</b> <i>{len(cur)} симв. (слишком длинное для превью). "
                    "Нажмите кнопку ниже, чтобы получить его целиком для копирования.</i>"
                )
        else:
            cur_block = "<b>Текущее значение:</b> <i>не задано</i>"
        prompt = f"{heading} — <i>{title_esc}</i>\n\n{cur_block}\n\n{footer}"
        return prompt, None, bool(cur), ret_tab

    if field == "price_usd_cents":
        cents = int(item.get("price_usd_cents") or 0)
        raw_val = (
            str(cents // 100) if cents % 100 == 0 else f"{cents / 100:.2f}"
        )
        cur_disp = fmt_usd(cents)
        prompt = (
            f"💲 <b>Цена в USD</b> — <i>{title_esc}</i>\n\n"
            f"<b>Текущее:</b> <code>{cur_disp}</code>\n\n"
            "Введите новую цену в <b>USD</b> (например: <code>3</code>, <code>15</code>, <code>2.50</code> или <code>0</code>):"
        )
        return prompt, raw_val if cents > 0 else None, False, ret_tab

    if field == "bulk_discounts_json":
        discounts = parse_bulk_discounts(item.get("bulk_discounts_json") or "[]")
        if discounts:
            raw_val = ", ".join(
                f"{d['min_qty']}:{d['price_cents'] // 100 if d['price_cents'] % 100 == 0 else d['price_cents'] / 100:.2f}".replace(".00", "")
                for d in discounts
            )
            cur_block = f"<b>Текущее:</b> <code>{html.escape(raw_val)}</code>"
        else:
            raw_val = ""
            cur_block = "<b>Текущее:</b> <i>нет</i>"
        prompt = (
            f"🏷 <b>Оптовые скидки</b> — <i>{title_esc}</i>\n\n"
            f"{cur_block}\n\n"
            "Отправьте через запятую в формате <code>МинКолво:ЦенаUSD</code>\n"
            "Пример: <code>5:8, 10:7</code> (или <code>-</code>, чтобы убрать):"
        )
        return prompt, (raw_val if raw_val and len(raw_val) <= 256 else None), False, ret_tab

    plain_meta = {
        "title": ("✏️ <b>Название товара</b>", "Введите новое название:"),
        "activation_url": (
            "🌐 <b>Ссылка активации</b>",
            "Отправьте ссылку вида <code>https://...</code> (или <code>-</code>, чтобы убрать):",
        ),
        "guide_url": (
            "📖 <b>Ссылка-инструкция</b>",
            "Отправьте ссылку вида <code>https://...</code> (или <code>-</code>, чтобы убрать):",
        ),
        "sort_order": (
            "🔢 <b>Позиция в списке</b>",
            "Введите целое число (меньше = выше в каталоге, по умолчанию <code>0</code>):",
        ),
        "price_stars": (
            "⭐️ <b>Фикс. цена в TG Stars</b>",
            "Введите число (<code>0</code> = авто-пересчёт из USD):",
        ),
        "price_bonus_stars": (
            "🎁 <b>Цена в бонусных звёздах</b>",
            "Введите число (<code>0</code> = убрать из Обмена бонусов):",
        ),
        "price_rub": (
            "💳 <b>Фикс. цена в рублях</b>",
            "Введите число (<code>0</code> = авто-пересчёт из USD):",
        ),
        "copy_snippet": (
            "📋 <b>Текст для кнопки копирования</b>",
            "Отправьте текст (до 256 симв., или <code>-</code> чтобы убрать):",
        ),
    }
    heading, footer = plain_meta.get(field, ("✏️ <b>Редактирование</b>", "Введите новое значение:"))
    raw_val = str(item.get(field) if item.get(field) is not None else "").strip()
    cur_block = (
        f"<b>Текущее:</b> <code>{html.escape(raw_val)}</code>"
        if raw_val
        else "<b>Текущее:</b> <i>не задано</i>"
    )
    copy_str = raw_val if raw_val and len(raw_val) <= 256 else None
    prompt = f"{heading} — <i>{title_esc}</i>\n\n{cur_block}\n\n{footer}"
    return prompt, copy_str, False, ret_tab


def setup_admin_router(config: Config, db: Database) -> Router:
    router = Router(name="admin")
    cached_bot_username = ""
    active_broadcasts: dict[str, dict[str, Any]] = {}

    router.message.filter(F.chat.type == "private", F.from_user.id.in_(config.admin_ids))
    router.callback_query.filter(F.from_user.id.in_(config.admin_ids))

    @router.message(CommandStart())
    async def cmd_start_clear_admin_fsm(message: Message, state: FSMContext) -> Any:
        """Сбрасывает активное FSM-состояние админки при /start и передаёт команду в user_router."""
        cur = await state.get_state()
        if cur and str(cur).startswith("AdminStates:"):
            await state.clear()
        return UNHANDLED

    @router.message(Command("cancel"))
    async def cmd_cancel_admin_fsm(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("✖️ Текущее действие отменено.")
        await show_admin_home(message)

    def _start_broadcast_job(
        *,
        status_msg: Message,
        user_ids: list[int],
        send_one: Callable[[int], Awaitable[Any]],
        title: str,
        back_cb: str,
        back_label: str,
        delay: float = 0.05,
    ) -> str:
        job_id = secrets.token_hex(4)
        cancel_event = asyncio.Event()

        def _stop_kb() -> InlineKeyboardMarkup:
            return InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="⏹ Остановить рассылку",
                            callback_data=f"adm:bc_stop:{job_id}",
                            style=ButtonStyle.DANGER,
                        )
                    ]
                ]
            )

        async def _worker() -> None:
            sent, blocked, errors = 0, 0, 0
            total = len(user_ids)
            last_edit = 0.0
            stopped = False
            try:
                for idx, uid in enumerate(user_ids, start=1):
                    if cancel_event.is_set():
                        stopped = True
                        break
                    res = await send_with_retry(
                        lambda u=uid: send_one(u),
                        cancel_event=cancel_event,
                    )
                    if res == "sent":
                        sent += 1
                    elif res == "blocked":
                        blocked += 1
                        await db.set_user_blocked(uid, True)
                    else:
                        errors += 1

                    now = time.monotonic()
                    if (now - last_edit) >= 3.0:
                        last_edit = now
                        try:
                            await status_msg.edit_text(
                                f"⏳ <b>{html.escape(title)}</b> ({idx} / {total})\n"
                                f"Доставлено: <b>{sent}</b> | Блок: <b>{blocked}</b> | Ошибок: <b>{errors}</b>",
                                parse_mode="HTML",
                                reply_markup=_stop_kb(),
                            )
                        except Exception:
                            pass
                    await asyncio.sleep(delay)
            except asyncio.CancelledError:
                stopped = True
            finally:
                active_broadcasts.pop(job_id, None)
                heading = (
                    f"⏹ <b>{html.escape(title)} остановлена</b> ({sent + blocked + errors} / {total})"
                    if stopped
                    else f"✅ <b>{html.escape(title)} завершена!</b>"
                )
                try:
                    await status_msg.edit_text(
                        f"{heading}\n"
                        f"Доставлено: <b>{sent}</b> | Блок: <b>{blocked}</b> | Ошибок: <b>{errors}</b>",
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup(
                            inline_keyboard=[
                                [InlineKeyboardButton(text=back_label, callback_data=back_cb)]
                            ]
                        ),
                    )
                except Exception as exc:
                    logger.warning("Не удалось обновить финал рассылки %s: %s", job_id, exc)

        task = asyncio.create_task(_worker())
        active_broadcasts[job_id] = {"cancel": cancel_event, "task": task}
        # Сразу показываем кнопку «Остановить рассылку» на статусном сообщении
        asyncio.create_task(
            status_msg.edit_reply_markup(reply_markup=_stop_kb())
        )
        return job_id

    @router.callback_query(F.data.startswith("adm:bc_stop:"))
    async def cb_broadcast_stop(call: CallbackQuery) -> None:
        job_id = (call.data or "").split(":")[-1]
        job = active_broadcasts.get(job_id)
        if not job:
            await call.answer("Рассылка уже завершена", show_alert=True)
            return
        job["cancel"].set()
        await call.answer("Останавливаем рассылку...")

    async def get_bot_username(bot: Bot) -> str:
        nonlocal cached_bot_username
        if not cached_bot_username:
            me = await bot.get_me()
            cached_bot_username = me.username or ""
        return cached_bot_username

    async def show_admin_home(event: Message | CallbackQuery) -> None:
        stats = await db.get_stats()
        waiting_codes = await db.count_waiting_code_orders()
        text = (
            "⚙️ <b>Панель управления ботом</b>\n\n"
            f"👥 Пользователей: <b>{stats['total_users']}</b> (за 24ч: +{stats['new_24h']})\n"
            f"🤝 Приглашено по рефке: <b>{stats['total_referrals']}</b>\n"
            f"⭐️ Бонусов на балансах: <b>{stats['total_bonus_circulation']} ⭐️</b>\n"
            f"📘 Гайдов: <b>{stats['free_items']}</b> | 🛒 Товаров: <b>{stats['paid_items']}</b>\n"
            f"💰 Оплаченных заказов: <b>{stats['paid_orders']}</b>\n"
            f"⏳ Ожидают выдачу: <b>{waiting_codes}</b>\n"
            f"🧾 Чеков на проверке: <b>{stats['pending_orders']}</b>"
        )
        await render_screen(
            event,
            text,
            build_admin_main_kb(
                pending_orders=stats["pending_orders"],
                waiting_code_orders=waiting_codes,
            ),
        )

    async def show_admin_item(
        event: Message | CallbackQuery, bot: Bot, item_id: int
    ) -> None:
        item = await db.get_item(item_id)
        if not item:
            if isinstance(event, CallbackQuery):
                await event.answer("Материал не найден", show_alert=True)
            return

        bot_username = await get_bot_username(bot)
        deep_link = f"https://t.me/{bot_username}?start=item_{item['id']}"

        kind_str = (
            "🛒 Каталог" if item.get("is_paid") else "📘 Бесплатные гайды"
        )
        status_str = "🟢 Опубликован" if item.get("is_active") else "🔴 Скрыт"
        cat_str = html.escape(item.get("category_title") or "Без папки")
        mode = mode_of(item)
        tinfo = PRODUCT_TYPES[mode]
        stock_based = is_stock_based(item)
        if stock_based:
            waiting_cnt = await db.count_waiting_code_orders(item_id)
            wait_note = f" | ⏳ ждут: {waiting_cnt} зак." if waiting_cnt > 0 else ""
            stock_str = f"{tinfo['label']} ({item.get('stock_count', 0)} шт. в наличии{wait_note})"
        else:
            stock_str = tinfo["label"]
        discounts = parse_bulk_discounts(item.get("bulk_discounts_json") or "[]")
        disc_str = (
            ", ".join(f"{d['min_qty']}+→{fmt_usd(d['price_cents'])}" for d in discounts)
            if discounts
            else "нет"
        )

        settings = await db.get_all_settings()
        max_tx_rub = get_max_tx_rub(settings)
        unit_pricing = calculate_order_pricing(item, 1, settings)
        limit_warn = (
            f"\n⚠️ <b>Цена товара ({format_rub(unit_pricing['unit_rub'])}) превышает лимит 1 операции ({format_rub(max_tx_rub)})!</b>"
            if item.get("is_paid") and unit_pricing["unit_rub"] > max_tx_rub
            else ""
        )
        act_url = (item.get("activation_url") or "").strip()
        guide_url = (item.get("guide_url") or "").strip()
        urls_line = (
            f"\n• <b>Ссылки:</b> активация {'✅' if act_url else 'нет'} | гайд {'✅' if guide_url else 'нет'}"
            if item.get("is_paid")
            else ""
        )

        att_list = get_item_attachments(item)
        files_s = f"✅ {len(att_list)} шт." if att_list else "нет"
        content_s = (
            f"✅ {len((item.get('content_text') or '').strip())} симв."
            if (item.get("content_text") or "").strip()
            else "нет"
        )
        content_line = (
            f"• <b>Инструкция:</b> {'✅ есть' if item.get('instruction_text') else 'нет'} | "
            f"<b>Файлы:</b> {files_s}\n"
            if stock_based
            else f"• <b>Текст выдачи:</b> {content_s} | <b>Файлы:</b> {files_s}\n"
        )

        text = (
            f"🛠 <b>Товар #{item['id']}: {html.escape(item['title'])}</b>\n\n"
            f"• <b>Раздел:</b> {kind_str} | {status_str}\n"
            f"• <b>Категория:</b> {cat_str} | <b>Позиция:</b> {item.get('sort_order', 0)}\n"
            f"• <b>Режим выдачи:</b> {stock_str}\n"
            f"• <b>Цены:</b> <b>{format_rub(unit_pricing['unit_rub'])}</b> ({fmt_usd(int(item.get('price_usd_cents') or 0))}) | "
            f"⭐️ {item.get('price_stars', 0)} | 🎁 {item.get('price_bonus_stars', 0)} бон. | фикс. {item.get('price_rub', 0)} ₽{limit_warn}\n"
            f"• <b>Опт:</b> {disc_str}{urls_line}\n"
            f"{content_line}"
            f"• <b>Продано / выдано:</b> {item.get('claims_count', 0)} шт.\n\n"
            f"🔗 <code>{deep_link}</code>"
        )
        await render_screen(
            event,
            text,
            build_admin_item_manage_kb(item, bot_username=bot_username),
        )

    @router.message(Command("admin"))
    async def cmd_admin(message: Message, state: FSMContext) -> None:
        await state.clear()
        await show_admin_home(message)

    @router.callback_query(F.data == "adm:menu")
    async def cb_admin_menu(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_admin_home(call)

    # ==========================================
    # НАСТРОЙКА ПЛАТЁЖНЫХ СИСТЕМ
    # ==========================================

    async def show_pay_settings_screen(event: Message | CallbackQuery) -> None:
        s = await db.get_all_settings()
        pl_mid, pl_sec, _ = get_platega_credentials(s, config)
        pl_mid_s = f"✅ задан (<code>{html.escape(pl_mid[:8])}…</code>)" if pl_mid else "❌ нет"
        pl_sec_s = "✅ задан" if pl_sec else "❌ нет"
        pl_state = "🟢 включена" if (s.get("enable_platega") == "1" and pl_mid and pl_sec) else "🔴 выключена"
        b_key = "✅ задан" if s.get("binance_api_key") else "❌ нет"
        b_sec = "✅ задан" if s.get("binance_api_secret") else "❌ нет"
        b_prx = "✅ задан" if s.get("binance_proxy") else "нет (напрямую)"
        cb_status = "✅ токен задан" if s.get("cryptobot_token") else "❌ нет токена"
        trc_s = f"<code>{html.escape(s['trc20_address'])}</code>" if s.get("trc20_address") else "не задан"
        bep_s = f"<code>{html.escape(s['bep20_address'])}</code>" if s.get("bep20_address") else "не задан"
        uid_s = f"<code>{html.escape(s['binance_uid'])}</code>" if s.get("binance_uid") else "не задан"

        eff_rub = get_rub_per_usd(s)
        auto_rub = s.get("auto_rub_rate", "1") == "1"
        live_base = parse_live_base_rate(s)
        markup_str = format_markup_pct(parse_markup_pct(s))
        if auto_rub and live_base is not None:
            src = html.escape(s.get("rub_live_source") or "рынок")
            upd = html.escape(s.get("rub_live_updated_at") or "")
            upd_part = f" · {upd}" if upd else ""
            rate_line = (
                f"₽ <b>Курс USD→RUB:</b> <b>{eff_rub} ₽ / $1</b> "
                f"(авто: {live_base:.2f} ₽ + {markup_str} ↑ · {src}{upd_part})"
            )
        elif auto_rub:
            rate_line = (
                f"₽ <b>Курс USD→RUB:</b> <b>{eff_rub} ₽ / $1</b> "
                f"(авто +{markup_str}, ждёт обновления)"
            )
        else:
            rate_line = f"₽ <b>Курс USD→RUB:</b> <b>{eff_rub} ₽ / $1</b> (ручной)"

        external_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        cb_url = (
            f"{external_url}/webhook/platega"
            if external_url
            else "https://tg-channel-bot-eu-u5rh.onrender.com/webhook/platega"
        )

        text = (
            "💳 <b>Автоматические платёжные системы</b>\n\n"
            f"{rate_line}\n"
            f"🛡 <b>Лимит одной транзакции:</b> {format_rub(get_max_tx_rub(s))}\n\n"
            f"🏦 <b>Platega (СБП / Крипта):</b> {pl_state}\n"
            f"• Merchant ID: {pl_mid_s} | API Key: {pl_sec_s}\n"
            f"• Мин. сумма: <b>{format_rub(get_platega_min_rub(s))}</b>\n"
            f"• Callback URL: <code>{html.escape(cb_url)}</code>\n\n"
            f"🟡 <b>Binance Auto-Pay (без проверки чеков!):</b>\n"
            f"• API Key: {b_key} | Secret: {b_sec}\n"
            f"• Прокси: {b_prx}\n"
            f"• Binance UID: {uid_s}\n"
            f"• USDT BEP-20: {bep_s}\n"
            f"• USDT TRC-20: {trc_s}\n\n"
            f"💎 <b>CryptoBot API:</b> {cb_status}"
        )
        await render_screen(event, text, build_admin_pay_settings_kb(s, config=config))

    @router.callback_query(F.data == "adm:platega_test")
    async def cb_platega_test(call: CallbackQuery) -> None:
        s = await db.get_all_settings()
        mid, sec, base_url = get_platega_credentials(s, config)
        if not mid or not sec:
            await call.answer(
                "Сначала укажите Platega Merchant ID и Platega API Key!",
                show_alert=True,
            )
            return

        await call.answer("Проверяю подключение к Platega API...")
        client = PlategaClient(merchant_id=mid, api_secret=sec, base_url=base_url)
        try:
            balances = await client.get_balances()
            bal_str = format_platega_balances(balances)
            if call.message:
                await call.message.answer(
                    f"✅ <b>Platega API подключен и работает!</b>\n"
                    f"• Балансы кассы: <b>{html.escape(bal_str)}</b>",
                    parse_mode="HTML",
                )
        except Exception as exc:
            if call.message:
                await call.message.answer(
                    f"❌ <b>Ошибка подключения Platega:</b>\n<code>{html.escape(str(exc))}</code>",
                    parse_mode="HTML",
                )

    @router.callback_query(F.data == "adm:binance_test")
    async def cb_binance_test(call: CallbackQuery) -> None:
        s = await db.get_all_settings()
        key = s.get("binance_api_key", "").strip()
        sec = s.get("binance_api_secret", "").strip()
        prx = s.get("binance_proxy", "").strip()
        if not key or not sec:
            await call.answer(
                "Сначала укажите Binance API Key и Binance Secret!", show_alert=True
            )
            return

        await call.answer("Проверяю подключение к api.binance.com...")
        client = BinanceClient(api_key=key, api_secret=sec, proxy=prx)
        try:
            info = await client.test_connection()
            read_ok = "✅" if info.get("enableReading") else "❌"
            wd_warn = (
                "\n⚠️ Внимание: включён вывод средств! Для безопасности выключите Enable Withdrawals в Binance."
                if info.get("enableWithdrawals")
                else "\n🔒 Безопасно: ключ только для чтения (вывод выключен)."
            )
            if call.message:
                await call.message.answer(
                    f"✅ <b>Binance API подключен и работает!</b>\n"
                    f"• Права на чтение (Enable Reading): {read_ok}{wd_warn}",
                    parse_mode="HTML",
                )
        except BinanceGeoBlockError as exc:
            if call.message:
                await call.message.answer(
                    f"🚫 <b>Геоблок Binance (HTTP 451)!</b>\n\n{html.escape(str(exc))}",
                    parse_mode="HTML",
                )
        except Exception as exc:
            if call.message:
                await call.message.answer(
                    f"❌ <b>Ошибка подключения Binance:</b>\n<code>{html.escape(str(exc))}</code>",
                    parse_mode="HTML",
                )

    @router.callback_query(F.data == "adm:pay_settings")
    async def cb_pay_settings(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_pay_settings_screen(call)

    @router.callback_query(F.data.startswith("adm:pay_toggle:"))
    async def cb_pay_toggle(call: CallbackQuery) -> None:
        key = (call.data or "").split(":")[-1]
        default_cur = "1" if key in ("enable_stars", "enable_balance", "auto_rub_rate") else "0"
        cur = await db.get_setting(key, default_cur)
        new_val = "0" if cur == "1" else "1"
        await db.set_setting(key, new_val)
        if key == "auto_rub_rate" and new_val == "1":
            res = await refresh_rub_rate_in_db(db, force=True)
            if res:
                await call.answer(
                    f"Авто-курс включён: {res['effective_rub']} ₽/$ ({res['base_rate']:.2f} + {format_markup_pct(res['markup_pct'])})",
                    show_alert=True,
                )
            else:
                await call.answer("Авто-курс включён (обновится при следующей синхронизации)")
        else:
            await call.answer("Обновлено!")
        await show_pay_settings_screen(call)

    @router.callback_query(F.data == "adm:rub_rate_refresh")
    async def cb_rub_rate_refresh(call: CallbackQuery) -> None:
        res = await refresh_rub_rate_in_db(db, force=True)
        if res:
            await call.answer(
                f"✅ Курс обновлён: {res['effective_rub']} ₽/$ "
                f"(рынок {res['base_rate']:.2f} ₽ + {format_markup_pct(res['markup_pct'])}, {res['source']})",
                show_alert=True,
            )
        else:
            await call.answer(
                "⚠️ Не удалось получить актуальный курс. Попробуйте позже.",
                show_alert=True,
            )
        await show_pay_settings_screen(call)

    @router.callback_query(F.data == "adm:balance_give")
    async def cb_balance_give(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(AdminStates.give_balance)
        await render_screen(
            call,
            "💰 <b>Пополнение / списание внутреннего баланса (USD)</b>\n\n"
            "Отправьте через пробел: <code>Telegram_ID Сумма_USD</code>\n"
            "• Начислить $5: <code>6994033812 5</code>\n"
            "• Списать $2.50: <code>6994033812 -2.5</code>",
            build_cancel_kb("adm:pay_settings"),
        )

    @router.message(AdminStates.give_balance)
    async def process_balance_give(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        parts = (message.text or "").strip().split()
        uid = parse_pos_int(parts[0], max_val=10**18) if len(parts) == 2 else None
        if uid is None:
            await message.answer("Формат: <code>ID Сумма</code>, например: <code>6994033812 5</code>", parse_mode="HTML")
            return
        val = parse_finite_float(parts[1])
        if val is None:
            await message.answer("Укажите корректную сумму в USD.")
            return
        delta_cents = round(val * 100)
        if abs(delta_cents) > INT32_MAX:
            await message.answer("Сумма слишком велика. Введите разумное значение.")
            return

        new_bal = await db.adjust_user_balance(uid, delta_cents)
        if new_bal is None:
            await message.answer("Пользователь с таким ID не найден в базе.")
            return

        await state.clear()
        settings = await db.get_all_settings()
        await message.answer(
            f"✅ Баланс пользователя <code>{uid}</code> обновлён: <b>{format_usd_with_rub(new_bal, settings)}</b>",
            parse_mode="HTML",
        )
        if delta_cents > 0:
            try:
                await bot.send_message(
                    uid,
                    f"💰 Администратор пополнил ваш баланс на <b>+{format_usd_with_rub(delta_cents, settings)}</b>!\n"
                    f"Текущий баланс: <b>{format_usd_with_rub(new_bal, settings)}</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        await show_pay_settings_screen(message)

    # ==========================================
    # СТАТИСТИКА
    # ==========================================

    @router.callback_query(F.data == "adm:stats")
    async def cb_stats(call: CallbackQuery) -> None:
        await call.answer()
        st = await db.get_stats()
        top_lines = []
        for idx, it in enumerate(st["top_items"], start=1):
            ic = "🛒" if it["is_paid"] else "📘"
            top_lines.append(
                f"{idx}. {ic} {html.escape(it['title'])} — <b>{it['claims_count']}</b>"
            )
        top_block = "\n".join(top_lines) if top_lines else "<i>Пока нет выдач</i>"

        text = (
            "📊 <b>Статистика бота</b>\n\n"
            f"👥 Всего пользователей: <b>{st['total_users']}</b>\n"
            f"🟢 Активных (для рассылки): <b>{st['active_users']}</b>\n"
            f"🆕 Новых за 24 часа: <b>+{st['new_24h']}</b>\n"
            f"📅 Новых за 7 дней: <b>+{st['new_7d']}</b>\n\n"
            f"🤝 Приглашено рефералов: <b>{st['total_referrals']}</b>\n"
            f"⭐️ Бонусных звёзд у юзеров: <b>{st['total_bonus_circulation']} ⭐️</b>\n"
            f"📥 Всего выдано материалов: <b>{st['total_claims']}</b>\n"
            f"💰 Оплаченных заказов: <b>{st['paid_orders']}</b>\n\n"
            f"🏆 <b>Топ позиций:</b>\n{top_block}"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:stats")],
                [InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")],
            ]
        )
        await render_screen(call, text, kb)

    # ==========================================
    # КАТЕГОРИИ
    # ==========================================

    async def render_categories_admin(
        event: Message | CallbackQuery, section: str = "shop"
    ) -> None:
        sec = "guides" if section == "guides" else "shop"
        cats = await db.get_categories(section=sec, include_hidden=True)
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text="🛒 Каталог" + (" ✓" if sec == "shop" else ""),
                    callback_data="adm:cats:shop",
                    style=ButtonStyle.PRIMARY if sec == "shop" else None,
                ),
                InlineKeyboardButton(
                    text="📚 Гайды" + (" ✓" if sec == "guides" else ""),
                    callback_data="adm:cats:guides",
                    style=ButtonStyle.PRIMARY if sec == "guides" else None,
                ),
            ]
        ]
        for c in cats:
            raw_ic = str(c.get("icon") or "").strip()
            ic_prefix = (
                "✨ "
                if (raw_ic.isdigit() and len(raw_ic) >= 10)
                else (f"{raw_ic} " if raw_ic else "📁 ")
            )
            hidden_tag = " 🔴" if not c.get("is_active", True) else ""
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{ic_prefix}{c['title']} ({c['active_count']}){hidden_tag}"[:64],
                        callback_data=f"adm:catv:{c['id']}",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text="➕ Новая категория",
                    callback_data=f"adm:cat_add:{sec}",
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )
        if sec == "shop":
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🤖 Шаблон ИИ-категорий",
                        callback_data="adm:cat_seed",
                        style=ButtonStyle.PRIMARY,
                    ),
                    InlineKeyboardButton(
                        text="🪄 Разложить товары",
                        callback_data="adm:cat_auto",
                        style=ButtonStyle.PRIMARY,
                    ),
                ]
            )
        rows.append([InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")])
        sec_title = "🛒 Каталог" if sec == "shop" else "📚 Гайды"
        hint = (
            "Нажмите на категорию для настройки иконки, порядка и видимости:"
            if cats
            else "В этом разделе пока нет категорий."
        )
        await render_screen(
            event,
            f"📁 <b>Категории — {sec_title} ({len(cats)})</b>\n\n{hint}",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    async def show_category_admin(
        event: Message | CallbackQuery, cat_id: int
    ) -> None:
        cat = await db.get_category(cat_id)
        if not cat:
            if isinstance(event, CallbackQuery):
                await event.answer("Категория не найдена", show_alert=True)
            return
        sec = cat.get("section") or "shop"
        _, total_items = await db.get_items_admin_page(0, 1, category_id=cat_id)
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        icon_preview = category_icon_html(cat, use_ce=use_ce)
        raw_ic = str(cat.get("icon") or "").strip()
        icon_desc = f"<code>{html.escape(raw_ic)}</code>" if raw_ic else "по умолчанию"
        status_str = "🟢 Показывается" if cat.get("is_active", True) else "🔴 Скрыта"
        toggle_label = "🔴 Скрыть" if cat.get("is_active", True) else "🟢 Показать"
        banner_state = "установлен ✅" if (cat.get("banner_photo_id") or "").strip() else "нет"

        text = (
            f"{icon_preview} <b>Категория: {html.escape(cat['title'])}</b>\n\n"
            f"• <b>Раздел:</b> {'🛒 Каталог' if sec == 'shop' else '📚 Гайды'}\n"
            f"• <b>Статус:</b> {status_str}\n"
            f"• <b>Иконка:</b> {icon_desc}\n"
            f"• <b>Баннер:</b> {banner_state}\n"
            f"• <b>Порядок:</b> {cat.get('sort_order', 0)}\n"
            f"• <b>Товаров в категории:</b> {total_items}"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✏️ Название",
                        callback_data=f"adm:cat_edit:{cat_id}:title",
                    ),
                    InlineKeyboardButton(
                        text="✨ Иконка",
                        callback_data=f"adm:cat_edit:{cat_id}:icon",
                    ),
                    InlineKeyboardButton(
                        text="🖼 Баннер",
                        callback_data=f"adm:cat_banner:{cat_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="⬆️ Выше",
                        callback_data=f"adm:cat_mv:{cat_id}:-1",
                    ),
                    InlineKeyboardButton(
                        text="⬇️ Ниже",
                        callback_data=f"adm:cat_mv:{cat_id}:1",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=toggle_label,
                        callback_data=f"adm:cat_tg:{cat_id}",
                    ),
                    InlineKeyboardButton(
                        text=f"📦 Товары ({total_items})",
                        callback_data=f"adm:items_c:{cat_id}:0",
                        style=ButtonStyle.PRIMARY,
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="🗑 Удалить категорию",
                        callback_data=f"adm:cat_del_ask:{cat_id}",
                        style=ButtonStyle.DANGER,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="⬅️ К категориям",
                        callback_data=f"adm:cats:{sec}",
                    )
                ],
            ]
        )
        await render_screen(event, text, kb)

    @router.callback_query(F.data == "adm:noop")
    async def cb_noop(call: CallbackQuery) -> None:
        await call.answer()

    @router.callback_query(F.data == "adm:cats")
    async def cb_cats(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await render_categories_admin(call, "shop")

    @router.callback_query(F.data.startswith("adm:cats:"))
    async def cb_cats_section(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        sec = (call.data or "").split(":")[-1]
        await call.answer()
        await render_categories_admin(call, sec)

    @router.callback_query(F.data == "adm:cat_seed")
    async def cb_cat_seed(call: CallbackQuery) -> None:
        created = await db.seed_ai_categories()
        await call.answer(f"🤖 Создано категорий: {created}", show_alert=True)
        await render_categories_admin(call, "shop")

    @router.callback_query(F.data == "adm:cat_auto")
    async def cb_cat_auto(call: CallbackQuery) -> None:
        assigned = await db.auto_assign_items_by_keywords()
        await call.answer(f"🪄 Назначено товаров: {assigned}", show_alert=True)
        await render_categories_admin(call, "shop")

    @router.callback_query(F.data.startswith("adm:catv:"))
    async def cb_cat_view(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        await call.answer()
        await show_category_admin(call, int(raw_id))

    @router.callback_query(F.data.startswith("adm:cat_edit:"))
    async def cb_cat_edit(call: CallbackQuery, state: FSMContext) -> None:
        parts = (call.data or "").split(":")
        if len(parts) != 4 or not parts[2].isdigit():
            await call.answer()
            return
        cat_id = int(parts[2])
        field = parts[3]
        cat = await db.get_category(cat_id)
        cur_val = str(cat.get(field) or "").strip() if cat else ""
        await call.answer()
        await state.set_state(AdminStates.edit_cat_field)
        await state.update_data(edit_cat_id=cat_id, edit_cat_field=field)
        if field == "icon":
            cur_line = f"<b>Текущая иконка:</b> <code>{html.escape(cur_val)}</code>" if cur_val else "<b>Текущая иконка:</b> <i>по умолчанию</i>"
            prompt = (
                f"✨ <b>Иконка категории</b>\n\n{cur_line}\n\n"
                "Отправьте:\n"
                "• <b>любой кастомный эмодзи</b> (Telegram Premium) — бот сам вытащит его ID;\n"
                "• <b>числовой ID</b> кастомного эмодзи;\n"
                "• <b>обычный эмодзи</b> (например <code>🤖</code>);\n"
                "• или <code>-</code>, чтобы вернуть стандартную иконку."
            )
        else:
            cur_line = f"<b>Текущее название:</b> <code>{html.escape(cur_val)}</code>" if cur_val else ""
            prompt = f"✏️ <b>Название категории</b>\n\n{cur_line}\n\nВведите новое название категории:"
        rows: list[list[InlineKeyboardButton]] = []
        if cur_val and len(cur_val) <= 256:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="📋 Скопировать текущее",
                        copy_text=CopyTextButton(text=cur_val),
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text="✖️ Отмена",
                    callback_data=f"adm:catv:{cat_id}",
                    style=ButtonStyle.DANGER,
                )
            ]
        )
        await render_screen(call, prompt, InlineKeyboardMarkup(inline_keyboard=rows))

    @router.message(AdminStates.edit_cat_field)
    async def process_edit_cat_field(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        cat_id = int(data["edit_cat_id"])
        field = data["edit_cat_field"]
        raw = (message.text or "").strip()

        if field == "icon":
            if raw == "-":
                val = ""
            else:
                entities = (message.entities or []) + (message.caption_entities or [])
                ce_list = [
                    e for e in entities if e.type == "custom_emoji" and e.custom_emoji_id
                ]
                if ce_list:
                    val = str(ce_list[0].custom_emoji_id)
                elif raw.isdigit() and len(raw) >= 10:
                    val = raw
                elif raw and len(raw) <= 12:
                    val = raw
                else:
                    await message.answer(
                        "Отправьте кастомный эмодзи, обычный эмодзи, его числовой ID или <code>-</code> для сброса.",
                        parse_mode="HTML",
                    )
                    return
        else:
            if not raw:
                await message.answer("Название категории не может быть пустым.")
                return
            val = raw

        await state.clear()
        await db.update_category_field(cat_id, field, val)
        await show_category_admin(message, cat_id)

    @router.callback_query(F.data.startswith("adm:cat_banner:"))
    async def cb_cat_banner(call: CallbackQuery, state: FSMContext) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        cat_id = int(raw_id)
        await call.answer()
        await state.set_state(AdminStates.edit_cat_banner)
        await state.update_data(edit_cat_id=cat_id)
        await render_screen(
            call,
            "🖼 <b>Баннер категории</b>\n\nОтправьте картинку (как Фото) для баннера категории, или <code>-</code> чтобы убрать:",
            build_cancel_kb(f"adm:catv:{cat_id}"),
        )

    @router.message(AdminStates.edit_cat_banner)
    async def process_edit_cat_banner(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        cat_id = int(data["edit_cat_id"])
        if (message.text or "").strip() == "-":
            await state.clear()
            await db.update_category_field(cat_id, "banner_photo_id", "")
        elif not message.photo:
            await message.answer("Отправьте фото или <code>-</code>.", parse_mode="HTML")
            return
        else:
            await state.clear()
            banner_fid = await normalize_banner_photo_id(message)
            await db.update_category_field(cat_id, "banner_photo_id", banner_fid)
        await show_category_admin(message, cat_id)

    @router.callback_query(F.data.startswith("adm:cat_mv:"))
    async def cb_cat_move(call: CallbackQuery) -> None:
        parts = (call.data or "").split(":")
        if len(parts) != 4 or not parts[2].isdigit():
            await call.answer()
            return
        cat_id = int(parts[2])
        direction = -1 if parts[3] == "-1" else 1
        moved = await db.move_category(cat_id, direction)
        await call.answer("Порядок обновлён" if moved else "Уже на краю списка")
        await show_category_admin(call, cat_id)

    @router.callback_query(F.data.startswith("adm:cat_tg:"))
    async def cb_cat_toggle(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        cat_id = int(raw_id)
        cat = await db.get_category(cat_id)
        if not cat:
            await call.answer("Категория не найдена", show_alert=True)
            return
        new_val = not bool(cat.get("is_active", True))
        await db.update_category_field(cat_id, "is_active", new_val)
        await call.answer("Категория показана" if new_val else "Категория скрыта")
        await show_category_admin(call, cat_id)

    @router.callback_query(F.data.startswith("adm:cat_add:"))
    async def cb_cat_add(call: CallbackQuery, state: FSMContext) -> None:
        section = (call.data or "").split(":")[-1]
        await call.answer()
        await state.set_state(AdminStates.new_cat_title)
        await state.update_data(cat_section=section)
        sec_name = "📚 Гайды" if section == "guides" else "🛒 Каталог"
        await render_screen(
            call,
            f"📁 Введите название новой категории для раздела <b>«{sec_name}»</b>:",
            build_cancel_kb(f"adm:cats:{section}"),
        )

    @router.message(AdminStates.new_cat_title)
    async def process_new_cat_title(message: Message, state: FSMContext) -> None:
        title = (message.text or "").strip()
        if not title:
            await message.answer("Отправьте текстовое название категории.")
            return
        data = await state.get_data()
        sec = data.get("cat_section", "shop")
        await state.clear()
        await db.create_category(title=title, section=sec)
        await render_categories_admin(message, sec)

    @router.callback_query(F.data.startswith("adm:cat_del_ask:"))
    async def cb_cat_del_ask(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        cat_id = int(raw_id)
        cat = await db.get_category(cat_id)
        title = html.escape(cat["title"]) if cat else f"#{cat_id}"
        await call.answer()
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🗑 Да, удалить",
                        callback_data=f"adm:cat_del:{cat_id}",
                        style=ButtonStyle.DANGER,
                    )
                ],
                [InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"adm:catv:{cat_id}")],
            ]
        )
        await render_screen(
            call,
            f"⚠️ <b>Удалить категорию «{title}»?</b>\n\n"
            "<i>Товары из этой категории не удалятся — они перейдут в «Без категории».</i>",
            kb,
        )

    @router.callback_query(F.data.startswith("adm:cat_del:"))
    async def cb_cat_del(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        sec = "shop"
        if raw_id.isdigit():
            cat = await db.get_category(int(raw_id))
            if cat:
                sec = cat.get("section") or "shop"
            await db.delete_category(int(raw_id))
            await call.answer("Категория удалена")
        await render_categories_admin(call, sec)

    # ==========================================
    # СОЗДАНИЕ, СКЛАД И ПОПОЛНЕНИЕ ТОВАРОВ
    # ==========================================

    async def show_items_list_admin(
        event: Message | CallbackQuery,
        page: int = 0,
        category_id: int | None = None,
        query: str = "",
    ) -> None:
        per_page = 25 if query else 15
        page = max(0, int(page))
        items, total = await db.get_items_admin_page(
            offset=page * per_page,
            limit=per_page,
            category_id=category_id,
            query=query,
        )
        total_pages = max(1, (total + per_page - 1) // per_page)
        if page >= total_pages:
            page = total_pages - 1
            items, total = await db.get_items_admin_page(
                offset=page * per_page,
                limit=per_page,
                category_id=category_id,
                query=query,
            )

        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text="➕ Добавить товар",
                    callback_data="adm:add_item",
                    style=ButtonStyle.SUCCESS,
                ),
                InlineKeyboardButton(
                    text="🔎 Поиск",
                    callback_data="adm:items_search",
                    style=ButtonStyle.PRIMARY,
                ),
            ]
        ]
        if category_id is not None or query:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="✖️ Сбросить фильтр",
                        callback_data="adm:items:0",
                    )
                ]
            )

        for it in items:
            mode = mode_of(it)
            ic = "🛒" if it["is_paid"] else "📘"
            st = "🟢" if it["is_active"] else "🔴"
            if is_stock_based(it):
                stock_tag = f" [{PRODUCT_TYPES[mode]['short_icon']}{it['stock_count']}]"
            elif mode == "digital":
                stock_tag = " [📄]"
            else:
                stock_tag = ""
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{st} {ic} #{it['id']} {it['title']}{stock_tag}"[:64],
                        callback_data=f"adm:item:{it['id']}",
                    )
                ]
            )

        if total_pages > 1 and not query:
            prefix = f"adm:items_c:{category_id}" if category_id is not None else "adm:items"
            nav_row: list[InlineKeyboardButton] = []
            if page > 0:
                nav_row.append(
                    InlineKeyboardButton(text="◀️", callback_data=f"{prefix}:{page - 1}")
                )
            nav_row.append(
                InlineKeyboardButton(
                    text=f"{page + 1}/{total_pages}", callback_data="adm:noop"
                )
            )
            if page + 1 < total_pages:
                nav_row.append(
                    InlineKeyboardButton(text="▶️", callback_data=f"{prefix}:{page + 1}")
                )
            rows.append(nav_row)

        if category_id:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="⬅️ К категории", callback_data=f"adm:catv:{category_id}"
                    ),
                    InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu"),
                ]
            )
        else:
            rows.append([InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")])

        if query:
            header = f"🔎 <b>Поиск «{html.escape(query)}» ({total})</b>"
        elif category_id is not None:
            cat = await db.get_category(category_id) if category_id > 0 else None
            cname = html.escape(cat["title"]) if cat else "Без категории"
            header = f"📁 <b>Товары категории «{cname}» ({total})</b>"
        else:
            header = f"📚 <b>Все товары, гайды и склад ({total})</b>"

        page_note = f" · стр. {page + 1}/{total_pages}" if total_pages > 1 and not query else ""
        await render_screen(
            event,
            f"{header}{page_note}\n\nНажмите на позицию для настройки или пополнения склада:",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data == "adm:items")
    async def cb_items_list(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_items_list_admin(call, page=0)

    @router.callback_query(F.data.startswith("adm:items:"))
    async def cb_items_page(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        parts = (call.data or "").split(":")
        page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        await call.answer()
        await show_items_list_admin(call, page=page)

    @router.callback_query(F.data.startswith("adm:items_c:"))
    async def cb_items_by_cat(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        parts = (call.data or "").split(":")
        if len(parts) < 3 or not parts[2].isdigit():
            await call.answer()
            return
        cat_id = int(parts[2])
        page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        await call.answer()
        await show_items_list_admin(call, page=page, category_id=cat_id)

    @router.callback_query(F.data == "adm:items_search")
    async def cb_items_search_start(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(AdminStates.item_search)
        await render_screen(
            call,
            "🔎 <b>Поиск товаров</b>\n\nВведите ID товара (например <code>12</code>) или часть названия:",
            build_cancel_kb("adm:items:0"),
        )

    @router.message(AdminStates.item_search)
    async def process_item_search(message: Message, state: FSMContext) -> None:
        q = (message.text or "").strip()
        if not q:
            await message.answer("Введите ID или часть названия.")
            return
        await state.clear()
        await show_items_list_admin(message, page=0, query=q)

    # --- Мастер создания товара ---

    async def _ask_wizard_title(
        event: Message | CallbackQuery, state: FSMContext
    ) -> None:
        data = await state.get_data()
        stock_mode = data.get("stock_mode", "keys")
        total_steps = 6 if data.get("is_paid") else 5
        examples = {
            "accounts": "[Аккаунт] ChatGPT Plus · 1 мес.",
            "links": "ChatGPT Plus — инвайт-ссылка",
            "digital": "Пак промптов для ChatGPT (PDF)",
            "keys": "Google AI Pro — 3 месяца (CDK)",
            "unlimited": "Гайд по промптам для ИИ",
        }
        example = examples.get(stock_mode, "ChatGPT Plus — 1 месяц")
        await state.set_state(AdminStates.new_title)
        await render_screen(
            event,
            f"✏️ <b>Шаг 2 из {total_steps} — Название</b>\n\nВведите название (например: <code>{example}</code>):",
            build_cancel_kb("adm:menu"),
        )

    async def _ask_wizard_cover(
        event: Message | CallbackQuery, state: FSMContext
    ) -> None:
        data = await state.get_data()
        total_steps = 6 if data.get("is_paid") else 5
        await state.set_state(AdminStates.new_cover)
        await render_screen(
            event,
            f"🖼 <b>Шаг {total_steps} из {total_steps} — Обложка карточки</b>\n\n"
            "Отправьте картинку (как фото) или <code>-</code>, чтобы пропустить:",
            build_cancel_kb("adm:menu"),
        )

    @router.callback_query(F.data == "adm:add_item")
    async def cb_add_item_start(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🔑 В «Каталог» — CDK / ключи",
                        callback_data="adm:new_type:keys",
                        style=ButtonStyle.SUCCESS,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="👤 В «Каталог» — Аккаунты",
                        callback_data="adm:new_type:accounts",
                        style=ButtonStyle.SUCCESS,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🔗 В «Каталог» — Ссылки (уникальные)",
                        callback_data="adm:new_type:links",
                        style=ButtonStyle.SUCCESS,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📦 В «Каталог» — Цифровой товар (один для всех)",
                        callback_data="adm:new_type:digital",
                        style=ButtonStyle.SUCCESS,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📘 В «Гайды» — Бесплатный материал",
                        callback_data="adm:new_type:free",
                        style=ButtonStyle.PRIMARY,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="✖️ Отмена",
                        callback_data="adm:menu",
                        style=ButtonStyle.DANGER,
                    )
                ],
            ]
        )
        await render_screen(call, "➕ <b>Добавление позиции</b>\n\nВыберите тип товара:", kb)

    @router.callback_query(F.data.startswith("adm:new_type:"))
    async def cb_new_type(call: CallbackQuery, state: FSMContext) -> None:
        kind = (call.data or "").split(":")[-1]
        is_paid = kind in ("keys", "accounts", "links", "digital")
        stock_mode = kind if is_paid else "unlimited"
        section = "shop" if is_paid else "guides"
        total_steps = 6 if is_paid else 5
        await call.answer()
        await state.set_state(AdminStates.new_category)
        await state.update_data(
            is_paid=is_paid,
            stock_mode=stock_mode,
            section=section,
        )
        cats = await db.get_categories(section=section, include_hidden=True)
        rows: list[list[InlineKeyboardButton]] = []
        for c in cats:
            raw_ic = str(c.get("icon") or "").strip()
            ic_prefix = "" if (raw_ic.isdigit() and len(raw_ic) >= 10) else (f"{raw_ic} " if raw_ic else "📁 ")
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{ic_prefix}{c['title']}"[:64],
                        callback_data=f"adm:nc_pick:{c['id']}",
                        style=ButtonStyle.PRIMARY,
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text="📂 Без категории",
                    callback_data="adm:nc_pick:0",
                ),
                InlineKeyboardButton(
                    text="➕ Новая категория",
                    callback_data="adm:nc_new",
                    style=ButtonStyle.SUCCESS,
                ),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="✖️ Отмена",
                    callback_data="adm:menu",
                    style=ButtonStyle.DANGER,
                )
            ]
        )
        await render_screen(
            call,
            f"📁 <b>Шаг 1 из {total_steps} — Категория</b>\n\nВыберите категорию для товара:",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(AdminStates.new_category, F.data == "adm:nc_new")
    async def cb_nc_new(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(AdminStates.new_cat_inline)
        await render_screen(
            call,
            "📁 Введите название новой категории:",
            build_cancel_kb("adm:menu"),
        )

    @router.message(AdminStates.new_cat_inline)
    async def process_nc_new(message: Message, state: FSMContext) -> None:
        title = (message.text or "").strip()
        if not title:
            await message.answer("Отправьте название категории текстом.")
            return
        data = await state.get_data()
        section = data.get("section", "shop")
        cat_id = await db.create_category(title=title, section=section)
        await state.update_data(category_id=cat_id, category_title=title)
        await _ask_wizard_title(message, state)

    @router.callback_query(AdminStates.new_category, F.data.startswith("adm:nc_pick:"))
    async def cb_nc_pick(call: CallbackQuery, state: FSMContext) -> None:
        raw_id = (call.data or "").split(":")[-1]
        cat_id = int(raw_id) if raw_id.isdigit() and int(raw_id) > 0 else None
        cat_title = "Без категории"
        if cat_id:
            c = await db.get_category(cat_id)
            if c:
                cat_title = c["title"]
        await call.answer()
        await state.update_data(category_id=cat_id, category_title=cat_title)
        await _ask_wizard_title(call, state)

    @router.message(AdminStates.new_title)
    async def process_new_title(message: Message, state: FSMContext) -> None:
        title = (message.text or "").strip()
        if not title:
            await message.answer("Отправьте название текстом.")
            return
        data = await state.get_data()
        total_steps = 6 if data.get("is_paid") else 5
        await state.update_data(title=title)
        await state.set_state(AdminStates.new_description)
        await message.answer(
            f"📝 <b>Шаг 3 из {total_steps} — Описание карточки</b>\n\n"
            "Отправьте описание для витрины (или <code>-</code>, чтобы пропустить):",
            parse_mode="HTML",
            reply_markup=build_cancel_kb("adm:menu"),
        )

    @router.message(AdminStates.new_description)
    async def process_new_desc(message: Message, state: FSMContext) -> None:
        raw = _extract_html(message)
        desc = "" if raw == "-" else raw
        await state.update_data(description=desc)
        data = await state.get_data()
        stock_mode = data.get("stock_mode", "unlimited")
        total_steps = 6 if data.get("is_paid") else 5

        await state.set_state(AdminStates.new_content)
        if stock_mode == "accounts":
            await message.answer(
                f"👤 <b>Шаг 4 из {total_steps} — Загрузка аккаунтов на склад (или <code>-</code>, чтобы позже)</b>\n\n"
                "Отправьте список аккаунтов — <b>каждый с новой строки</b> в формате "
                "<code>логин:пароль:ключ_2FA</code> (или прикрепите <code>.txt</code> файл).\n"
                "<i>Для многострочных позиций разделяйте блоки строкой <code>---</code>.</i>",
                parse_mode="HTML",
                reply_markup=build_cancel_kb("adm:menu"),
            )
            return

        if stock_mode == "links":
            await message.answer(
                f"🔗 <b>Шаг 4 из {total_steps} — Загрузка уникальных ссылок (или <code>-</code>, чтобы позже)</b>\n\n"
                "Отправьте список ссылок — <b>каждая с новой строки</b> (или прикрепите <code>.txt</code> файл).\n"
                "<i>Для многострочных позиций разделяйте блоки строкой <code>---</code>.</i>",
                parse_mode="HTML",
                reply_markup=build_cancel_kb("adm:menu"),
            )
            return

        if stock_mode == "keys":
            await message.answer(
                f"🔑 <b>Шаг 4 из {total_steps} — Загрузка кодов / CDK на склад (или <code>-</code>, чтобы позже)</b>\n\n"
                "Отправьте список кодов — <b>каждый с новой строки</b> (или прикрепите <code>.txt</code> файл).\n"
                "<i>Для многострочных позиций разделяйте блоки строкой <code>---</code>.</i>",
                parse_mode="HTML",
                reply_markup=build_cancel_kb("adm:menu"),
            )
            return

        await state.update_data(
            content_text="",
            attachments=[],
            file_id="",
            file_type="",
        )
        await message.answer(
            f"🎁 <b>Шаг 4 из {total_steps} — Выдаваемый контент</b>\n\n"
            "Отправляйте материал в любом удобном виде:\n"
            "• <b>только текст / ссылки</b> (поддерживается форматирование);\n"
            "• <b>один или несколько файлов</b> (PDF, архив, фото, видео, аудио, голосовое, GIF, кружочек — до 10 шт.);\n"
            "• <b>текст + файлы</b> (в одном сообщении подписью или несколькими сообщениями подряд).\n\n"
            "<i>После добавления нажмите кнопку «✅ Готово, далее».</i>",
            parse_mode="HTML",
            reply_markup=build_cancel_kb("adm:menu"),
        )

    def _build_wizard_content_status(
        data: dict[str, Any],
    ) -> tuple[str, InlineKeyboardMarkup]:
        total_steps = 6 if data.get("is_paid") else 5
        content_text = (data.get("content_text") or "").strip()
        attachments: list[dict[str, str]] = list(data.get("attachments") or [])
        lines = [
            f"🎁 <b>Шаг 4 из {total_steps} — Контент выдачи</b>\n",
            f"• <b>Текст:</b> {'✅ ' + str(len(content_text)) + ' симв.' if content_text else 'не добавлен'}",
            f"• <b>Файлы:</b> {len(attachments)} / {MAX_ITEM_ATTACHMENTS}",
        ]
        if attachments:
            lines.append("")
            for idx, att in enumerate(attachments, start=1):
                lines.append(f"  {html.escape(format_attachment_label(att, index=idx))}")
        lines.append(
            "\n<i>Можете дослать ещё текст или файлы (PDF, фото, видео, аудио, GIF), либо нажмите «✅ Готово, далее».</i>"
        )
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text="✅ Готово, далее",
                    callback_data="adm:nc_content_done",
                    style=ButtonStyle.SUCCESS,
                )
            ]
        ]
        clear_row: list[InlineKeyboardButton] = []
        if content_text:
            clear_row.append(
                InlineKeyboardButton(
                    text="🗑 Очистить текст",
                    callback_data="adm:nc_content_clr_txt",
                )
            )
        if attachments:
            clear_row.append(
                InlineKeyboardButton(
                    text="↩️ Убрать последний файл",
                    callback_data="adm:nc_content_pop_file",
                )
            )
        if clear_row:
            rows.append(clear_row)
        rows.append(
            [
                InlineKeyboardButton(
                    text="✖️ Отмена",
                    callback_data="adm:menu",
                    style=ButtonStyle.DANGER,
                )
            ]
        )
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    async def _advance_after_content(
        event: Message | CallbackQuery, state: FSMContext
    ) -> None:
        data = await state.get_data()
        if data.get("is_paid"):
            await state.set_state(AdminStates.new_prices)
            await render_screen(
                event,
                "💲 <b>Шаг 5 из 6 — Цена товара</b>\n\n"
                "Отправьте цену в <b>USD</b> (Stars и ₽ пересчитаются автоматически по курсу!) и опционально цену в <b>бонусах</b>:\n"
                "• <code>3</code> → <b>$3</b> (авто-расчёт Stars и ₽)\n"
                "• <code>3 150</code> → <b>$3</b> ИЛИ <b>150 бонусных звёзд</b>\n"
                "• <code>0 25</code> → товар ТОЛЬКО за <b>25 бонусных звёзд</b>",
                build_cancel_kb("adm:menu"),
            )
            return

        await state.update_data(price_usd_cents=0, price_bonus_stars=0)
        await _ask_wizard_cover(event, state)

    async def _render_wizard_preview(
        event: Message | CallbackQuery, state: FSMContext
    ) -> None:
        data = await state.get_data()
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        init_keys = data.get("initial_keys") or []
        attachments = list(data.get("attachments") or [])
        icon_val = str(data.get("icon_emoji_id") or "").strip()
        cover_id = str(data.get("cover_photo_id") or "").strip()
        draft_item: dict[str, Any] = {
            "id": 0,
            "title": data.get("title", ""),
            "description": data.get("description", ""),
            "stock_mode": data.get("stock_mode", "unlimited"),
            "is_paid": bool(data.get("is_paid")),
            "price_usd_cents": int(data.get("price_usd_cents") or 0),
            "price_rub": 0,
            "price_stars": 0,
            "price_bonus_stars": int(data.get("price_bonus_stars") or 0),
            "bulk_discounts_json": "[]",
            "stock_count": len(init_keys),
            "instruction_text": "",
            "activation_url": "",
            "guide_url": "",
            "icon_emoji_id": icon_val,
        }
        card_preview = format_item_card_text(draft_item, settings, has_access=False)
        mode_lbl = PRODUCT_TYPES[mode_of(draft_item)]["label"]
        cat_lbl = html.escape(data.get("category_title") or "Без категории")
        if is_stock_based(draft_item):
            content_note = f" | Склад: {len(init_keys)} шт."
        else:
            c_parts: list[str] = []
            if (data.get("content_text") or "").strip():
                c_parts.append("текст")
            if attachments:
                c_parts.append(f"файлов: {len(attachments)}")
            content_note = f" | Контент: {', '.join(c_parts)}" if c_parts else ""
        icon_note = (
            f" | Иконка: {item_icon_html(draft_item, use_ce=use_ce)}"
            if icon_val
            else ""
        )
        summary = (
            f"👁 <b>Предпросмотр новой позиции</b>\n"
            f"<i>Тип: {mode_lbl} | Категория: {cat_lbl}{content_note}</i>{icon_note}\n"
            f"{'─' * 20}\n"
            f"{card_preview}"
        )
        await render_screen(
            event,
            summary,
            build_wizard_preview_kb(has_icon=bool(icon_val)),
            photo_id=cover_id,
        )

    async def _extract_stock_lines(message: Message, bot: Bot) -> tuple[list[str], str]:
        if message.document:
            fsize = getattr(message.document, "file_size", None) or 0
            if fsize > 5 * 1024 * 1024:
                return [], "Файл слишком большой (лимит 5 МБ). Разбейте .txt на несколько частей."
            try:
                f = await bot.get_file(message.document.file_id)
                buf = await bot.download_file(f.file_path)
                raw_bytes = buf.read() if hasattr(buf, "read") else bytes(buf)
            except Exception as exc:
                return [], f"Не удалось скачать файл: {exc}"
            raw_text, err = decode_stock_bytes(raw_bytes)
            if err or raw_text is None:
                return [], err or "Не удалось прочитать текстовый файл."
            return split_stock_text(raw_text), ""
        if message.text:
            return split_stock_text(message.text), ""
        return [], ""

    @router.message(AdminStates.new_content)
    async def process_new_content(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        stock_mode = data.get("stock_mode", "unlimited")
        if is_stock_based(stock_mode):
            raw_txt = (message.text or "").strip()
            if raw_txt == "-":
                lines, err = [], ""
            else:
                lines, err = await _extract_stock_lines(message, bot)
                if err:
                    await message.answer(f"❌ {html.escape(err)}", parse_mode="HTML")
                    return
                if not lines:
                    await message.answer(
                        "Отправьте список позиций текстом, <code>.txt</code> файлом или <code>-</code>, чтобы пропустить склад:",
                        parse_mode="HTML",
                    )
                    return
            await state.update_data(
                initial_keys=lines,
                content_text="",
                attachments=[],
                file_id="",
                file_type="",
            )
            await _advance_after_content(message, state)
            return

        msg_html = _extract_html(message)
        file_id, file_type, file_name = _extract_media(message)
        if not msg_html and not file_id:
            await message.answer(
                "Отправьте текст, ссылку или поддерживаемый файл (документ, фото, видео, аудио, голосовое, GIF, кружочек)."
            )
            return

        cur_text = (data.get("content_text") or "").strip()
        attachments: list[dict[str, str]] = list(data.get("attachments") or [])

        if file_id:
            if len(attachments) >= MAX_ITEM_ATTACHMENTS:
                await message.answer(
                    f"⚠️ Достигнут лимит вложений ({MAX_ITEM_ATTACHMENTS} шт.). "
                    "Уберите лишний файл или нажмите «✅ Готово, далее»."
                )
                return
            att_caption = ""
            if msg_html:
                if not cur_text and not attachments:
                    cur_text = msg_html
                else:
                    att_caption = msg_html
            attachments.append(
                {
                    "file_id": file_id,
                    "file_type": file_type,
                    "name": file_name,
                    "caption": att_caption,
                }
            )
        else:
            cur_text = f"{cur_text}\n\n{msg_html}" if cur_text else msg_html

        await state.update_data(
            initial_keys=[],
            content_text=cur_text,
            attachments=attachments,
            file_id=attachments[0]["file_id"] if attachments else "",
            file_type=attachments[0]["file_type"] if attachments else "",
        )
        updated_data = await state.get_data()
        status_text, status_kb = _build_wizard_content_status(updated_data)
        await message.answer(status_text, parse_mode="HTML", reply_markup=status_kb)

    @router.callback_query(AdminStates.new_content, F.data == "adm:nc_content_done")
    async def cb_nc_content_done(call: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        has_text = bool((data.get("content_text") or "").strip())
        has_files = bool(data.get("attachments"))
        if not has_text and not has_files:
            await call.answer("Сначала отправьте текст или хотя бы один файл", show_alert=True)
            return
        await call.answer()
        await _advance_after_content(call, state)

    @router.callback_query(AdminStates.new_content, F.data == "adm:nc_content_clr_txt")
    async def cb_nc_content_clr_txt(call: CallbackQuery, state: FSMContext) -> None:
        await state.update_data(content_text="")
        await call.answer("Текст очищен")
        data = await state.get_data()
        status_text, status_kb = _build_wizard_content_status(data)
        await render_screen(call, status_text, status_kb)

    @router.callback_query(AdminStates.new_content, F.data == "adm:nc_content_pop_file")
    async def cb_nc_content_pop_file(call: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        attachments: list[dict[str, str]] = list(data.get("attachments") or [])
        if attachments:
            attachments.pop()
        await state.update_data(
            attachments=attachments,
            file_id=attachments[0]["file_id"] if attachments else "",
            file_type=attachments[0]["file_type"] if attachments else "",
        )
        await call.answer("Последний файл убран")
        updated = await state.get_data()
        status_text, status_kb = _build_wizard_content_status(updated)
        await render_screen(call, status_text, status_kb)

    @router.message(AdminStates.new_prices)
    async def process_new_prices(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        parts = (message.text or "").strip().split()
        if not parts or len(parts) > 2:
            await message.answer(
                "Введите цену в USD (например <code>3</code>) или две цифры: <code>USD Бонусы</code> (например <code>3 150</code>).",
                parse_mode="HTML",
            )
            return

        usd_cents = _parse_usd_to_cents(parts[0])
        if usd_cents is None:
            await message.answer("Укажите корректную цену в USD, например <code>3</code> или <code>2.5</code>.", parse_mode="HTML")
            return
        bonus_price = 0
        if len(parts) == 2:
            parsed_bonus = parse_nonneg_int(parts[1])
            if parsed_bonus is None:
                await message.answer(
                    "Цена в бонусах должна быть целым неотрицательным числом (например: <code>3 150</code>).",
                    parse_mode="HTML",
                )
                return
            bonus_price = parsed_bonus

        settings = await db.get_all_settings()
        max_tx_rub = get_max_tx_rub(settings)
        max_cents = get_max_topup_usd_cents(settings)
        if usd_cents > 0 and rub_for_usd_cents(usd_cents, settings) > max_tx_rub:
            await message.answer(
                f"❌ Цена превышает лимит одной транзакции <b>{format_rub(max_tx_rub)}</b> "
                f"(максимум <b>{fmt_usd(max_cents)}</b>). Введите меньшую сумму:",
                parse_mode="HTML",
            )
            return

        await state.update_data(
            price_usd_cents=usd_cents,
            price_bonus_stars=bonus_price,
        )
        await _ask_wizard_cover(message, state)

    @router.message(AdminStates.new_cover)
    async def process_new_cover(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").strip()
        if raw == "-":
            cover_id = ""
        elif message.photo:
            cover_id = await normalize_banner_photo_id(message)
        else:
            await message.answer(
                "Отправьте картинку (как фото) или <code>-</code>, чтобы пропустить:",
                parse_mode="HTML",
            )
            return

        await state.update_data(cover_photo_id=cover_id)
        await state.set_state(None)
        await _render_wizard_preview(message, state)

    @router.callback_query(F.data == "adm:nc_icon")
    async def cb_nc_icon(call: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        if not data.get("title"):
            await call.answer("Черновик устарел, начните заново", show_alert=True)
            await state.clear()
            await show_admin_home(call)
            return
        cur_ic = str(data.get("icon_emoji_id") or "").strip()
        cur_line = (
            f"<b>Текущая:</b> <code>{html.escape(cur_ic)}</code>"
            if cur_ic
            else "<b>Текущая:</b> <i>по умолчанию</i>"
        )
        await call.answer()
        await state.set_state(AdminStates.new_icon)
        await render_screen(
            call,
            f"✨ <b>Иконка новой позиции</b>\n\n{cur_line}\n\n"
            "Отправьте:\n"
            "• <b>любой кастомный эмодзи</b> (Telegram Premium) — бот сам вытащит его ID;\n"
            "• <b>числовой ID</b> кастомного эмодзи (например <code>5796314805564346672</code>);\n"
            "• <b>обычный эмодзи</b> (например <code>🤖</code> или <code>🔥</code>);\n"
            "• или <code>-</code>, чтобы вернуть стандартную иконку.",
            build_cancel_kb("adm:nc_preview"),
        )

    @router.callback_query(F.data == "adm:nc_preview")
    async def cb_nc_preview(call: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        if not data.get("title"):
            await call.answer("Черновик устарел, начните заново", show_alert=True)
            await state.clear()
            await show_admin_home(call)
            return
        await call.answer()
        await state.set_state(None)
        await _render_wizard_preview(call, state)

    @router.message(AdminStates.new_icon)
    async def process_new_icon(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").strip()
        entities = (message.entities or []) + (message.caption_entities or [])
        ce_ids = [
            str(e.custom_emoji_id)
            for e in entities
            if e.type == "custom_emoji" and e.custom_emoji_id
        ]
        ok, icon_val = parse_icon_input(raw, ce_ids)
        if not ok:
            await message.answer(
                "Отправьте кастомный эмодзи, обычный эмодзи, его числовой ID или <code>-</code> для сброса.",
                parse_mode="HTML",
            )
            return
        await state.update_data(icon_emoji_id=icon_val)
        await state.set_state(None)
        await _render_wizard_preview(message, state)

    @router.callback_query(F.data.startswith("adm:nc_save:"))
    async def cb_nc_save(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
        data = await state.get_data()
        if not data.get("title"):
            await call.answer("Черновик устарел, начните заново", show_alert=True)
            await state.clear()
            await show_admin_home(call)
            return
        is_active = (call.data or "").endswith(":1")
        attachments: list[dict[str, str]] = list(data.get("attachments") or [])
        first_fid = attachments[0]["file_id"] if attachments else data.get("file_id", "")
        first_ft = attachments[0]["file_type"] if attachments else data.get("file_type", "")
        await state.clear()
        await call.answer("Опубликовано! 🚀" if is_active else "Сохранено скрытым 💾")
        item_id = await db.create_item(
            title=data["title"],
            description=data.get("description", ""),
            cover_photo_id=data.get("cover_photo_id", ""),
            icon_emoji_id=data.get("icon_emoji_id", ""),
            content_text=data.get("content_text", ""),
            file_id=first_fid,
            file_type=first_ft,
            attachments_json=serialize_attachments(attachments),
            category_id=data.get("category_id"),
            stock_mode=data.get("stock_mode", "unlimited"),
            is_paid=bool(data.get("is_paid")),
            price_usd_cents=int(data.get("price_usd_cents") or 0),
            price_bonus_stars=int(data.get("price_bonus_stars") or 0),
            is_active=is_active,
        )
        init_keys = data.get("initial_keys") or []
        if init_keys:
            await db.add_stock_items(item_id, init_keys)
        await show_admin_item(call, bot, item_id)

    @router.callback_query(F.data.startswith("adm:stock_add:"))
    async def cb_stock_add(call: CallbackQuery, state: FSMContext) -> None:
        item_id = int((call.data or "").split(":")[-1])
        item = await db.get_item(item_id)
        item_title = html.escape(item["title"]) if item else f"#{item_id}"
        mode = mode_of(item) if item else "keys"
        tinfo = PRODUCT_TYPES[mode]
        noun_gen = tinfo["plural_gen"]
        noun_acc = tinfo["plural_acc"]
        waiting_orders = await db.get_waiting_code_orders(item_id=item_id, limit=50)
        wait_hint = ""
        if waiting_orders:
            total_miss = sum(int(o.get("missing_count") or 0) for o in waiting_orders)
            wait_hint = (
                f"\n\n⏳ <b>Сейчас ждут пополнение: {len(waiting_orders)} зак. "
                f"(нужно ещё {total_miss} {noun_gen}).</b>\n"
                f"Как только вы отправите {noun_acc}, бот <b>автоматически</b> выдаст их ожидающим покупателям!"
            )
        await call.answer()
        await state.set_state(AdminStates.add_stock_keys)
        await state.update_data(stock_item_id=item_id)
        if mode == "accounts":
            format_hint = (
                "Отправьте список новых аккаунтов — <b>каждый с новой строки</b> "
                "в формате <code>логин:пароль:ключ_2FA</code>"
            )
        elif mode == "links":
            format_hint = "Отправьте список новых ссылок — <b>каждая с новой строки</b>"
        else:
            format_hint = "Отправьте список новых кодов — <b>каждый с новой строки</b>"
        prompt = (
            f"{tinfo['short_icon']} <b>Пополнение ({noun_gen}) — {item_title}</b>\n\n"
            f"{format_hint} (или прикрепите <code>.txt</code> файл).\n"
            f"<i>Для многострочных позиций разделяйте блоки строкой <code>---</code>.</i>{wait_hint}"
        )
        await render_screen(
            call,
            prompt,
            build_cancel_kb(f"adm:item:{item_id}"),
        )

    @router.message(AdminStates.add_stock_keys)
    async def process_stock_add(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        item_id = int(data["stock_item_id"])
        item_pre = await db.get_item(item_id)
        mode_pre = mode_of(item_pre) if item_pre else "keys"
        tinfo = PRODUCT_TYPES[mode_pre]
        noun_acc = tinfo["plural_acc"]
        noun_gen = tinfo["plural_gen"]
        lines, err = await _extract_stock_lines(message, bot)
        if err:
            await message.answer(f"❌ {html.escape(err)}", parse_mode="HTML")
            return
        if not lines:
            await message.answer(
                f"Не найдено ни одной позиции. Отправьте {noun_acc} текстом или .txt файлом."
            )
            return

        if mode_pre == "links":
            bad_links = [ln for ln in lines if not is_valid_tg_url(ln)]
            if bad_links:
                await message.answer(
                    f"❌ Обнаружены некорректные ссылки ({len(bad_links)} шт., например: <code>{html.escape(bad_links[0][:80])}</code>).\n"
                    "Каждая ссылка должна начинаться с <code>https://</code> и не содержать пробелов.",
                    parse_mode="HTML",
                )
                return

        await state.clear()
        added, _ = await db.add_stock_items(item_id, lines)
        skipped_dups = max(0, len(lines) - added)
        fulfill_res = await db.fulfill_waiting_orders_for_item(item_id)
        item = await db.get_item(item_id)
        if not item:
            await message.answer("⚠️ Товар был удалён во время загрузки.")
            return
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        total = int(fulfill_res.get("stock_left") or 0)

        auto_notes: list[str] = []
        if skipped_dups > 0:
            auto_notes.append(f"ℹ️ Пропущено дублей (уже были на складе или проданы): <b>{skipped_dups} шт.</b>")
        fulfilled_entries = fulfill_res.get("fulfilled") or []
        if fulfilled_entries and item:
            sent_cnt, err_list = await deliver_fulfilled_waiting_orders(
                bot, item, fulfilled_entries, db=db, use_ce=use_ce
            )
            auto_notes.append(
                f"🚀 <b>Автоматически выданы {noun_acc} ожидающим заказам: {sent_cnt} из {len(fulfilled_entries)} шт.!</b>"
            )
            if err_list:
                auto_notes.append(
                    f"⚠️ Не удалось отправить в ЛС (сохранено в «Мои покупки»): {', '.join(err_list[:5])}"
                )

        still_waiting = fulfill_res.get("still_waiting") or []
        if still_waiting:
            rem_missing = sum(int(w.get("missing") or 0) for w in still_waiting)
            auto_notes.append(
                f"⏳ <b>Ещё ждут {noun_acc}: {len(still_waiting)} зак. (не хватает ещё {rem_missing} шт.)</b>"
            )

        auto_block = ("\n" + "\n".join(auto_notes)) if auto_notes else ""
        preview = _build_restock_message(item, added, settings)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="📣 Разослать по базе бота",
                        callback_data=f"adm:restock_send:bot:{item_id}:{added}",
                        style=ButtonStyle.SUCCESS,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📢 Опубликовать в канал",
                        callback_data=f"adm:restock_send:channel:{item_id}:{added}",
                        style=ButtonStyle.PRIMARY,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="⬅️ Вернуться к товару",
                        callback_data=f"adm:item:{item_id}",
                    )
                ],
            ]
        )
        await message.answer(
            f"✅ <b>Загружено {noun_gen}: {added} шт.!</b> Свободный остаток на складе: <b>{total} шт.</b>{auto_block}\n\n"
            f"👁 <b>Предпросмотр уведомления о пополнении:</b>\n{'─' * 20}\n{preview}",
            parse_mode="HTML",
            reply_markup=kb,
        )

    # ==========================================
    # УПРАВЛЕНИЕ СКЛАДОМ (КОДЫ / АККАУНТЫ: ПРОСМОТР / УДАЛЕНИЕ)
    # ==========================================

    async def show_stock_manage_screen(
        event: Message | CallbackQuery, item_id: int, page: int = 0
    ) -> None:
        item = await db.get_item(item_id)
        if not item:
            if isinstance(event, CallbackQuery):
                await event.answer("Товар не найден", show_alert=True)
            return

        tinfo = PRODUCT_TYPES[mode_of(item)]
        per_page = 10
        page = max(0, int(page))
        stock_rows, unsold_total, sold_total = await db.get_unsold_stock_page(
            item_id, limit=per_page, offset=page * per_page
        )
        total_pages = max(1, (unsold_total + per_page - 1) // per_page)
        if page >= total_pages:
            page = total_pages - 1
            stock_rows, unsold_total, sold_total = await db.get_unsold_stock_page(
                item_id, limit=per_page, offset=page * per_page
            )

        heading_noun = f"{tinfo['plural_acc'].capitalize()} в базе"
        empty_noun = tinfo["plural_gen"]
        single_acc = tinfo["forms"][0]
        lines = [
            f"🗂 <b>{heading_noun} — {html.escape(item['title'])}</b>",
            f"📦 Свободных: <b>{unsold_total} шт.</b> · Выдано: <b>{sold_total} шт.</b>"
            + (f" · стр. {page + 1}/{total_pages}" if unsold_total > per_page else ""),
            "",
        ]

        kb_rows: list[list[InlineKeyboardButton]] = []
        if not stock_rows:
            lines.append(f"<i>Свободных {empty_noun} на складе сейчас нет.</i>")
        else:
            lines.append(f"<i>Нажмите на {single_acc} ниже, чтобы удалить его из базы (порядок выдачи — сверху вниз):</i>")
            for idx, r in enumerate(stock_rows, start=page * per_page + 1):
                sid = int(r["id"])
                code_raw = str(r["payload"])
                dt_s = (
                    r["created_at"].strftime("%d.%m %H:%M")
                    if r.get("created_at")
                    else ""
                )
                lines.append(
                    f"{idx}. <code>{html.escape(code_raw)}</code>"
                    + (f" <i>({dt_s})</i>" if dt_s else "")
                )
                short_code = (
                    code_raw if len(code_raw) <= 32 else f"{code_raw[:16]}…{code_raw[-10:]}"
                )
                kb_rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"🗑 #{idx} · {short_code}"[:64],
                            callback_data=f"adm:stock_del:{sid}:{item_id}:{page}",
                        )
                    ]
                )

        if total_pages > 1:
            nav_row: list[InlineKeyboardButton] = []
            if page > 0:
                nav_row.append(
                    InlineKeyboardButton(
                        text="⬅️ Назад",
                        callback_data=f"adm:stock_list:{item_id}:{page - 1}",
                    )
                )
            nav_row.append(
                InlineKeyboardButton(
                    text="🔄 Обновить",
                    callback_data=f"adm:stock_list:{item_id}:{page}",
                )
            )
            if page + 1 < total_pages:
                nav_row.append(
                    InlineKeyboardButton(
                        text="Вперёд ➡️",
                        callback_data=f"adm:stock_list:{item_id}:{page + 1}",
                    )
                )
            kb_rows.append(nav_row)

        kb_rows.append(
            [
                InlineKeyboardButton(
                    text=f"➕ Добавить {tinfo['plural_acc']}"[:64],
                    callback_data=f"adm:stock_add:{item_id}",
                    style=ButtonStyle.SUCCESS,
                ),
                InlineKeyboardButton(
                    text="✂️ Удалить по списку",
                    callback_data=f"adm:stock_del_bulk:{item_id}",
                    style=ButtonStyle.PRIMARY,
                ),
            ]
        )
        if unsold_total > 0:
            kb_rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🗑 Очистить все свободные ({unsold_total} шт.)",
                        callback_data=f"adm:stock_clear_ask:{item_id}",
                        style=ButtonStyle.DANGER,
                    )
                ]
            )
        kb_rows.append(
            [InlineKeyboardButton(text="⬅️ К товару", callback_data=f"adm:item:{item_id}")]
        )

        await render_screen(
            event,
            "\n".join(lines)[:4096],
            InlineKeyboardMarkup(inline_keyboard=kb_rows),
        )

    @router.callback_query(F.data.startswith("adm:stock_list:"))
    async def cb_stock_list(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        parts = (call.data or "").split(":")
        if len(parts) < 3 or not parts[2].isdigit():
            await call.answer()
            return
        item_id = int(parts[2])
        page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        await call.answer()
        await show_stock_manage_screen(call, item_id, page=page)

    @router.callback_query(F.data.startswith("adm:stock_del:"))
    async def cb_stock_delete_one(call: CallbackQuery) -> None:
        parts = (call.data or "").split(":")
        if len(parts) < 4 or not (parts[2].isdigit() and parts[3].isdigit()):
            await call.answer()
            return
        stock_id = int(parts[2])
        item_id = int(parts[3])
        page = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 0
        deleted_code = await db.delete_stock_row(stock_id, item_id)
        if deleted_code is not None:
            await call.answer(f"🗑 Удалён: {deleted_code[:40]}")
        else:
            await call.answer("Позиция уже удалена или была выдана покупателю", show_alert=True)
        await show_stock_manage_screen(call, item_id, page=page)

    @router.callback_query(F.data.startswith("adm:stock_del_bulk:"))
    async def cb_stock_del_bulk_start(call: CallbackQuery, state: FSMContext) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        item_id = int(raw_id)
        item = await db.get_item(item_id)
        title = html.escape(item["title"]) if item else f"#{item_id}"
        tinfo = PRODUCT_TYPES[mode_of(item) if item else "keys"]
        noun_gen = tinfo["plural_gen"]
        noun_acc = tinfo["plural_acc"]
        single_nom = tinfo["forms"][0]
        await call.answer()
        await state.set_state(AdminStates.del_stock_keys)
        await state.update_data(del_stock_item_id=item_id)
        await render_screen(
            call,
            f"✂️ <b>Удаление неактивных {noun_gen} — {title}</b>\n\n"
            f"Отправьте {noun_acc}, которые нужно удалить из базы — <b>каждый {single_nom} с новой строки</b> "
            "(или прикрепите <code>.txt</code> файл).\n\n"
            f"<i>Удаляются только свободные (невыданные) {noun_acc} по точному совпадению.</i>",
            build_cancel_kb(f"adm:stock_list:{item_id}:0"),
        )

    @router.message(AdminStates.del_stock_keys)
    async def process_stock_del_bulk(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        item_id = int(data.get("del_stock_item_id") or 0)
        item = await db.get_item(item_id)
        tinfo = PRODUCT_TYPES[mode_of(item) if item else "keys"]
        noun_gen = tinfo["plural_gen"]
        noun_acc = tinfo["plural_acc"]
        lines = await _extract_stock_lines(message, bot)
        if not lines:
            await message.answer(f"Не найдено ни одной строки. Отправьте {noun_acc} текстом или .txt файлом.")
            return
        await state.clear()
        deleted_cnt, not_found = await db.delete_stock_by_payloads(item_id, lines)
        left = await db.get_stock_count(item_id)
        note = f"🗑 <b>Удалено {noun_gen} из базы: {deleted_cnt} шт.</b>\n📦 Осталось на складе: <b>{left} шт.</b>"
        if not_found:
            preview_nf = "\n".join(f"• <code>{html.escape(x[:60])}</code>" for x in not_found[:10])
            more = f"\n<i>…и ещё {len(not_found) - 10}</i>" if len(not_found) > 10 else ""
            note += f"\n\n⚠️ <b>Не найдены среди свободных ({len(not_found)}):</b>\n{preview_nf}{more}"
        await message.answer(
            note,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"🗂 К списку {noun_gen}",
                            callback_data=f"adm:stock_list:{item_id}:0",
                            style=ButtonStyle.PRIMARY,
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="⬅️ К товару",
                            callback_data=f"adm:item:{item_id}",
                        )
                    ],
                ]
            ),
        )

    @router.callback_query(F.data.startswith("adm:stock_clear_ask:"))
    async def cb_stock_clear_ask(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        item_id = int(raw_id)
        item = await db.get_item(item_id)
        tinfo = PRODUCT_TYPES[mode_of(item) if item else "keys"]
        noun_acc = tinfo["plural_acc"]
        cnt = await db.get_stock_count(item_id)
        await call.answer()
        await render_screen(
            call,
            f"⚠️ <b>Удалить ВСЕ свободные {noun_acc} ({cnt} шт.) у товара #{item_id}?</b>\n\n"
            f"<i>Уже выданные покупателям {noun_acc} не затрагиваются.</i>",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"🗑 Да, удалить все ({cnt} шт.)",
                            callback_data=f"adm:stock_clear_yes:{item_id}",
                            style=ButtonStyle.DANGER,
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="✖️ Отмена",
                            callback_data=f"adm:stock_list:{item_id}:0",
                        )
                    ],
                ]
            ),
        )

    @router.callback_query(F.data.startswith("adm:stock_clear_yes:"))
    async def cb_stock_clear_yes(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        item_id = int(raw_id)
        item = await db.get_item(item_id)
        tinfo = PRODUCT_TYPES[mode_of(item) if item else "keys"]
        noun_gen = tinfo["plural_gen"]
        deleted = await db.clear_unsold_stock(item_id)
        await call.answer(f"🗑 Удалено {noun_gen}: {deleted} шт.", show_alert=True)
        await show_stock_manage_screen(call, item_id, page=0)

    @router.callback_query(F.data.startswith("adm:restock_ask:"))
    async def cb_restock_ask(call: CallbackQuery) -> None:
        parts = (call.data or "").split(":")
        item_id, added = int(parts[2]), int(parts[3])
        item = await db.get_item(item_id)
        if not item:
            await call.answer("Товар не найден", show_alert=True)
            return
        settings = await db.get_all_settings()
        preview = _build_restock_message(item, added, settings)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="📣 Разослать по базе бота",
                        callback_data=f"adm:restock_send:bot:{item_id}:{added}",
                        style=ButtonStyle.SUCCESS,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📢 Опубликовать в канал",
                        callback_data=f"adm:restock_send:channel:{item_id}:{added}",
                        style=ButtonStyle.PRIMARY,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="⬅️ Назад к товару",
                        callback_data=f"adm:item:{item_id}",
                    )
                ],
            ]
        )
        await call.answer()
        await render_screen(
            call,
            f"👁 <b>Предпросмотр карточки пополнения:</b>\n{'─' * 20}\n{preview}",
            kb,
        )

    @router.callback_query(F.data.startswith("adm:restock_send:"))
    async def cb_restock_send(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        target_type, item_id, added = parts[2], int(parts[3]), int(parts[4])
        item = await db.get_item(item_id)
        if not item or not call.message:
            await call.answer("Товар не найден", show_alert=True)
            return

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        text = _build_restock_message(item, added, settings)
        cart_cid = ce_id("cart", enabled=use_ce)

        if target_type == "channel":
            ch_id = settings.get("channel_id", "").strip()
            if not ch_id:
                await call.answer("Сначала укажите ID канала в Настройках бота!", show_alert=True)
                return
            bot_uname = await get_bot_username(bot)
            buy_url = f"https://t.me/{bot_uname}?start=item_{item_id}"
            btn = (
                InlineKeyboardButton(text="Купить", url=buy_url, icon_custom_emoji_id=cart_cid)
                if cart_cid
                else InlineKeyboardButton(text="🛒 Купить", url=buy_url)
            )
            try:
                parsed_ch = parse_signed_int32(ch_id, min_val=-10**18, max_val=10**18)
                target_chat: int | str = parsed_ch if parsed_ch is not None else ch_id
                await bot.send_message(
                    chat_id=target_chat,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[btn]]),
                )
                await call.answer("✅ Опубликовано в канал!", show_alert=True)
            except Exception as exc:
                await call.answer(f"Ошибка публикации в канал: {str(exc)[:150]}", show_alert=True)
            return

        if active_broadcasts:
            await call.answer("⏳ Другая рассылка уже выполняется. Дождитесь завершения или остановите её.", show_alert=True)
            return

        # Рассылка по всем активным пользователям бота (фоново, с ретраем при флуд-лимите и кнопкой «Стоп»)
        await call.answer("Рассылка о пополнении запущена!")
        btn = (
            InlineKeyboardButton(
                text="Купить", callback_data=f"item:view:{item_id}", icon_custom_emoji_id=cart_cid
            )
            if cart_cid
            else InlineKeyboardButton(text="🛒 Купить", callback_data=f"item:view:{item_id}")
        )
        buy_kb = InlineKeyboardMarkup(inline_keyboard=[[btn]])
        fallback_kb = strip_custom_emoji_from_markup(buy_kb)
        users = await db.get_all_active_user_ids()
        status_msg = await call.message.edit_text(
            f"⏳ <b>Уведомление о пополнении</b> (0 / {len(users)})",
            parse_mode="HTML",
        )

        async def _send_restock(uid: int) -> None:
            try:
                await bot.send_message(uid, text, parse_mode="HTML", reply_markup=buy_kb)
            except TelegramBadRequest as exc:
                if "CUSTOM_EMOJI" in str(exc).upper():
                    await bot.send_message(uid, text, parse_mode="HTML", reply_markup=fallback_kb)
                else:
                    raise

        _start_broadcast_job(
            status_msg=status_msg,
            user_ids=users,
            send_one=_send_restock,
            title="Рассылка о пополнении",
            back_cb=f"adm:item:{item_id}",
            back_label="⬅️ К товару",
            delay=0.04,
        )

    async def show_admin_item_tab(
        event: Message | CallbackQuery, bot: Bot, item_id: int, tab: str
    ) -> None:
        item = await db.get_item(item_id)
        if not item:
            if isinstance(event, CallbackQuery):
                await event.answer("Материал не найден", show_alert=True)
            return

        title_esc = html.escape(item["title"])
        if tab == "text":
            desc = (item.get("description") or "").strip()
            instr = (item.get("instruction_text") or "").strip()
            cover_s = "✅ есть" if item.get("cover_photo_id") else "нет"
            icon_raw = (item.get("icon_emoji_id") or "").strip()
            icon_s = f"<code>{html.escape(icon_raw)}</code>" if icon_raw else "по умолчанию"
            act_s = (item.get("activation_url") or "").strip() or "нет"
            guide_s = (item.get("guide_url") or "").strip() or "нет"
            lines = [
                f"📝 <b>Текст и вид — #{item_id} {title_esc}</b>\n",
                f"• <b>Описание:</b> {'✅ ' + str(len(desc)) + ' симв.' if desc else 'не задано'}",
                f"• <b>Инструкция:</b> {'✅ ' + str(len(instr)) + ' симв.' if instr else 'не задана'}",
                f"• <b>Обложка:</b> {cover_s} | <b>Иконка:</b> {icon_s}",
            ]
            if item.get("is_paid"):
                lines.append(f"• <b>Активация:</b> {html.escape(act_s[:60])}")
                lines.append(f"• <b>Гайд:</b> {html.escape(guide_s[:60])}")
            if not is_stock_based(item):
                c_txt = (item.get("content_text") or "").strip()
                atts = get_item_attachments(item)
                lines.append(
                    f"• <b>Контент выдачи:</b> текст {'✅ ' + str(len(c_txt)) + ' симв.' if c_txt else 'нет'} | "
                    f"файлы {'✅ ' + str(len(atts)) + ' шт.' if atts else 'нет'}"
                )
            await render_screen(event, "\n".join(lines), build_admin_item_text_kb(item))
            return

        if tab == "prices":
            settings = await db.get_all_settings()
            pricing = calculate_order_pricing(item, 1, settings)
            discounts = parse_bulk_discounts(item.get("bulk_discounts_json") or "[]")
            disc_str = (
                ", ".join(f"{d['min_qty']}+ → {fmt_usd(d['price_cents'])}" for d in discounts)
                if discounts
                else "нет"
            )
            text = (
                f"💰 <b>Цены и опт — #{item_id} {title_esc}</b>\n\n"
                f"• <b>USD:</b> <b>{fmt_usd(int(item.get('price_usd_cents') or 0))}</b>\n"
                f"• <b>Рубли:</b> <b>{format_rub(pricing['unit_rub'])}</b> "
                f"({'фикс.' if int(item.get('price_rub') or 0) > 0 else 'авто по курсу'})\n"
                f"• <b>TG Stars:</b> <b>{pricing['unit_stars']} ⭐️</b> "
                f"({'фикс.' if int(item.get('price_stars') or 0) > 0 else 'авто по курсу'})\n"
                f"• <b>Бонусами:</b> <b>{item.get('price_bonus_stars', 0)} ⭐️</b>\n"
                f"• <b>Оптовые скидки:</b> {disc_str}"
            )
            await render_screen(event, text, build_admin_item_prices_kb(item))
            return

        # tab == "opts"
        bot_username = await get_bot_username(bot)
        deep_link = f"https://t.me/{bot_username}?start=item_{item_id}"
        mode = mode_of(item)
        cat_str = html.escape(item.get("category_title") or "Без категории")
        sec_str = "🛒 Каталог" if item.get("is_paid") else "📘 Гайды"
        text = (
            f"⚙️ <b>Параметры — #{item_id} {title_esc}</b>\n\n"
            f"• <b>Раздел:</b> {sec_str}\n"
            f"• <b>Тип:</b> {PRODUCT_TYPES[mode]['label']}\n"
            f"• <b>Категория:</b> {cat_str}\n"
            f"• <b>Позиция (sort_order):</b> {item.get('sort_order', 0)}\n\n"
            f"🔗 <code>{deep_link}</code>"
        )
        await render_screen(event, text, build_admin_item_opts_kb(item, bot_username))

    @router.callback_query(F.data.startswith("adm:item:"))
    async def cb_item_manage(
        call: CallbackQuery, state: FSMContext, bot: Bot
    ) -> None:
        await state.clear()
        await call.answer()
        raw_id = (call.data or "").split(":")[-1]
        if raw_id.isdigit():
            await show_admin_item(call, bot, int(raw_id))

    @router.callback_query(F.data.startswith("adm:item_tab:"))
    async def cb_item_tab(
        call: CallbackQuery, state: FSMContext, bot: Bot
    ) -> None:
        await state.clear()
        parts = (call.data or "").split(":")
        if len(parts) != 4 or not parts[2].isdigit():
            await call.answer()
            return
        await call.answer()
        await show_admin_item_tab(call, bot, int(parts[2]), parts[3])

    @router.callback_query(F.data.startswith("adm:item_preview:"))
    async def cb_item_preview(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        item_id = int(raw_id)
        item = await db.get_item(item_id)
        if not item:
            await call.answer("Товар не найден", show_alert=True)
            return
        settings = await db.get_all_settings()
        card_text = format_item_card_text(item, settings, has_access=False)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="📝 Редактировать текст",
                        callback_data=f"adm:item_tab:{item_id}:text",
                        style=ButtonStyle.PRIMARY,
                    ),
                    InlineKeyboardButton(
                        text="👁 Тест выдачи",
                        callback_data=f"adm:item_test:{item_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="⬅️ К товару",
                        callback_data=f"adm:item:{item_id}",
                    )
                ],
            ]
        )
        await call.answer()
        await render_screen(
            call,
            card_text,
            kb,
            photo_id=item.get("cover_photo_id", ""),
        )

    @router.callback_query(F.data.startswith("adm:item_copy:"))
    async def cb_item_send_copy(call: CallbackQuery) -> None:
        parts = (call.data or "").split(":")
        if len(parts) != 4 or not parts[2].isdigit() or not call.message:
            await call.answer()
            return
        item = await db.get_item(int(parts[2]))
        field = parts[3]
        if not item or field not in ("description", "instruction_text", "content_text"):
            await call.answer("Не найдено", show_alert=True)
            return
        raw_val = str(item.get(field) or "").strip()
        if not raw_val:
            await call.answer("Поле пустое", show_alert=True)
            return
        await call.answer("Отправил отдельным сообщением — зажмите и скопируйте 📋")
        try:
            await call.message.answer(
                raw_val[:4096],
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception:
            await call.message.answer(raw_val[:4096], disable_web_page_preview=True)

    @router.callback_query(F.data.startswith("adm:item_test:"))
    async def cb_item_test(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit() or not call.message:
            await call.answer()
            return
        item = await db.get_item(int(raw_id))
        if not item:
            await call.answer("Не найдено", show_alert=True)
            return
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        await call.answer("Отправляю тестовую выдачу 👁")
        demo_val = demo_payload(mode_of(item))
        demo_keys = [demo_val] if demo_val else None
        await deliver_item_content(
            bot,
            call.message.chat.id,
            item,
            order_code="TEST",
            delivered_keys=demo_keys,
            payment_kind="stars" if item.get("is_paid") else "free",
            bonus_earned=20 if item.get("is_paid") else 0,
            use_ce=use_ce,
        )

    @router.callback_query(F.data.startswith("adm:item_toggle_active:"))
    async def cb_item_toggle_active(call: CallbackQuery, bot: Bot) -> None:
        item_id = int((call.data or "").split(":")[-1])
        item = await db.get_item(item_id)
        if not item:
            return
        new_val = not bool(item.get("is_active"))
        await db.update_item_field(item_id, "is_active", new_val)
        await call.answer("Опубликовано!" if new_val else "Скрыто")
        await show_admin_item(call, bot, item_id)

    @router.callback_query(F.data.startswith("adm:item_toggle_paid:"))
    async def cb_item_toggle_paid(call: CallbackQuery, bot: Bot) -> None:
        item_id = int((call.data or "").split(":")[-1])
        item = await db.get_item(item_id)
        if not item:
            return
        new_val = not bool(item.get("is_paid"))
        await db.update_item_field(item_id, "is_paid", new_val)
        await db.update_item_field(item_id, "stock_mode", "keys" if new_val else "unlimited")
        await db.update_item_field(item_id, "category_id", None)
        await call.answer("Перенесено в Каталог (коды)!" if new_val else "Перенесено в Гайды!")
        await show_admin_item(call, bot, item_id)

    @router.callback_query(F.data.startswith("adm:item_type:"))
    async def cb_item_type_choose(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        item_id = int(raw_id)
        item = await db.get_item(item_id)
        if not item or not item.get("is_paid"):
            await call.answer("Доступно только для платных товаров", show_alert=True)
            return
        cur_mode = mode_of(item)
        rows: list[list[InlineKeyboardButton]] = []
        for m in ("keys", "accounts", "links", "digital"):
            lbl = PRODUCT_TYPES[m]["label"]
            mark = "✅ " if m == cur_mode else ""
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{mark}{lbl}"[:64],
                        callback_data=f"adm:item_settype:{item_id}:{m}",
                        style=ButtonStyle.SUCCESS if m == cur_mode else ButtonStyle.PRIMARY,
                    )
                ]
            )
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:item_tab:{item_id}:opts")])
        await call.answer()
        await render_screen(
            call,
            f"🔄 <b>Выберите тип товара #{item_id}</b>\n\nТекущий: <b>{PRODUCT_TYPES[cur_mode]['label']}</b>",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data.startswith("adm:item_settype:"))
    async def cb_item_settype(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        if len(parts) != 4 or not parts[2].isdigit():
            await call.answer()
            return
        item_id = int(parts[2])
        new_mode = parts[3]
        if new_mode not in ("keys", "accounts", "links", "digital"):
            await call.answer("Неверный тип", show_alert=True)
            return
        item = await db.get_item(item_id)
        if not item or not item.get("is_paid"):
            await call.answer("Товар не найден", show_alert=True)
            return
        old_stock_based = is_stock_based(item)
        stock_cnt = int(item.get("stock_count") or 0)
        await db.update_item_field(item_id, "stock_mode", new_mode)
        if old_stock_based and new_mode == "digital" and stock_cnt > 0:
            await call.answer(
                f"Тип изменён. На складе осталось {stock_cnt} поз. — они не будут выдаваться.",
                show_alert=True,
            )
        else:
            await call.answer(f"Формат: {PRODUCT_TYPES[new_mode]['label']}")
        await show_admin_item_tab(call, bot, item_id, "opts")

    @router.callback_query(F.data.startswith("adm:item_dup:"))
    async def cb_item_duplicate(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        new_id = await db.duplicate_item(int(raw_id))
        if not new_id:
            await call.answer("Не удалось создать копию", show_alert=True)
            return
        await call.answer("📑 Копия создана (скрыта)")
        await show_admin_item(call, bot, new_id)

    @router.callback_query(F.data.startswith("adm:item_edit:"))
    async def cb_item_edit_field(call: CallbackQuery, state: FSMContext) -> None:
        parts = (call.data or "").split(":")
        if len(parts) != 4 or not parts[2].isdigit():
            return
        item_id = int(parts[2])
        field = parts[3]
        item = await db.get_item(item_id)
        if not item:
            await call.answer("Товар не найден", show_alert=True)
            return

        prompt, copy_val, can_send_copy, ret_tab = build_edit_field_prompt(item, field)
        back_cb = f"adm:item_tab:{item_id}:{ret_tab}" if ret_tab else f"adm:item:{item_id}"

        kb_rows: list[list[InlineKeyboardButton]] = []
        if copy_val:
            kb_rows.append(
                [
                    InlineKeyboardButton(
                        text="📋 Скопировать текущее",
                        copy_text=CopyTextButton(text=copy_val),
                    )
                ]
            )
        elif can_send_copy:
            kb_rows.append(
                [
                    InlineKeyboardButton(
                        text="📋 Прислать текст для копирования",
                        callback_data=f"adm:item_copy:{item_id}:{field}",
                        style=ButtonStyle.PRIMARY,
                    )
                ]
            )
        kb_rows.append(
            [
                InlineKeyboardButton(
                    text="✖️ Отмена",
                    callback_data=back_cb,
                    style=ButtonStyle.DANGER,
                )
            ]
        )

        await call.answer()
        await state.set_state(AdminStates.edit_item_field)
        await state.update_data(
            edit_item_id=item_id, edit_field=field, edit_return_tab=ret_tab
        )
        await render_screen(call, prompt, InlineKeyboardMarkup(inline_keyboard=kb_rows))

    @router.message(AdminStates.edit_item_field)
    async def process_edit_item_field(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        item_id = int(data["edit_item_id"])
        field = data["edit_field"]

        if field == "price_usd_cents":
            cents = _parse_usd_to_cents(message.text or "")
            if cents is None:
                await message.answer("Введите корректное число в USD (например: <code>3</code> или <code>2.50</code>).", parse_mode="HTML")
                return
            settings = await db.get_all_settings()
            max_tx_rub = get_max_tx_rub(settings)
            max_cents = get_max_topup_usd_cents(settings)
            if cents > 0 and rub_for_usd_cents(cents, settings) > max_tx_rub:
                await message.answer(
                    f"❌ Цена превышает лимит 1 операции <b>{format_rub(max_tx_rub)}</b> "
                    f"(максимум <b>{fmt_usd(max_cents)}</b>). Введите меньшую цену:",
                    parse_mode="HTML",
                )
                return
            val: Any = cents
        elif field == "bulk_discounts_json":
            raw = (message.text or "").strip()
            if raw == "-":
                val = "[]"
            else:
                settings = await db.get_all_settings()
                max_cents = get_max_topup_usd_cents(settings)
                parsed, err_msg = parse_bulk_discounts_input(raw, max_cents=max_cents)
                if err_msg or not parsed:
                    await message.answer(
                        f"❌ {html.escape(err_msg or 'Неверный формат')}\n"
                        "Используйте формат <code>10:2.70, 30:2.30</code> или <code>-</code>.",
                        parse_mode="HTML",
                    )
                    return
                val = json.dumps(parsed)
        elif field in ("price_rub", "price_stars", "price_bonus_stars"):
            parsed_num = parse_nonneg_int(message.text or "")
            if parsed_num is None:
                await message.answer("Введите корректное целое неотрицательное число.")
                return
            val = parsed_num
            if field == "price_rub":
                settings = await db.get_all_settings()
                max_tx_rub = get_max_tx_rub(settings)
                if val > max_tx_rub:
                    await message.answer(
                        f"❌ Цена не может превышать лимит одной транзакции <b>{format_rub(max_tx_rub)}</b>.",
                        parse_mode="HTML",
                    )
                    return
        elif field == "sort_order":
            parsed_ord = parse_signed_int32(message.text or "")
            if parsed_ord is None:
                await message.answer("Введите целое число (например <code>0</code>, <code>1</code>, <code>10</code>).", parse_mode="HTML")
                return
            val = parsed_ord
        elif field in ("activation_url", "guide_url"):
            txt = (message.text or "").strip()
            if txt == "-":
                val = ""
            elif is_valid_tg_url(txt):
                val = txt
            else:
                await message.answer(
                    "Введите корректную ссылку вида <code>https://example.com/...</code> (без пробелов) или отправьте <code>-</code>, чтобы убрать.",
                    parse_mode="HTML",
                )
                return
        elif field in ("description", "content_text", "instruction_text"):
            if message.text is None and message.caption is None:
                await message.answer("Отправьте текстовое сообщение (или <code>-</code>, чтобы очистить).", parse_mode="HTML")
                return
            txt = _extract_html(message)
            val = "" if txt == "-" else txt
        else:
            if message.text is None:
                await message.answer("Отправьте текстовое сообщение.")
                return
            txt = message.text.strip()
            if field == "title":
                if not txt or txt == "-":
                    await message.answer("Название товара не может быть пустым.")
                    return
                val = txt[:120]
            elif field == "copy_snippet":
                if txt != "-" and len(txt) > 256:
                    await message.answer("Текст для копирования не должен превышать 256 символов.")
                    return
                val = "" if txt == "-" else txt
            else:
                val = "" if txt == "-" else txt

        ret_tab = data.get("edit_return_tab", "")
        await db.update_item_field(item_id, field, val)
        await state.clear()
        if ret_tab:
            await show_admin_item_tab(message, bot, item_id, ret_tab)
        else:
            await show_admin_item(message, bot, item_id)

    async def show_item_files_screen(
        event: Message | CallbackQuery, item_id: int
    ) -> None:
        item = await db.get_item(item_id)
        if not item:
            if isinstance(event, CallbackQuery):
                await event.answer("Материал не найден", show_alert=True)
            return
        atts = get_item_attachments(item)
        title_esc = html.escape(item["title"])
        lines = [
            f"📎 <b>Файлы выдачи — #{item_id} {title_esc}</b> ({len(atts)} / {MAX_ITEM_ATTACHMENTS})\n"
        ]
        rows: list[list[InlineKeyboardButton]] = []
        if atts:
            for idx, att in enumerate(atts):
                lbl = format_attachment_label(att, index=idx + 1)
                cap_mark = " 💬" if att.get("caption") else ""
                lines.append(f"{html.escape(lbl)}{cap_mark}")
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"🗑 Удалить #{idx + 1}: {format_attachment_label(att)}"[:64],
                            callback_data=f"adm:item_file_del:{item_id}:{idx}",
                        )
                    ]
                )
        else:
            lines.append("<i>Файлы пока не прикреплены — выдаётся только текст (если задан).</i>")

        if len(atts) < MAX_ITEM_ATTACHMENTS:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="➕ Добавить файлы",
                        callback_data=f"adm:item_file_add:{item_id}",
                        style=ButtonStyle.SUCCESS,
                    )
                ]
            )
        if atts:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🗑 Удалить все файлы",
                        callback_data=f"adm:item_file_clear:{item_id}",
                        style=ButtonStyle.DANGER,
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text="📄 Текст выдачи",
                    callback_data=f"adm:item_edit:{item_id}:content_text",
                ),
                InlineKeyboardButton(
                    text="⬅️ К товару",
                    callback_data=f"adm:item:{item_id}",
                ),
            ]
        )
        await render_screen(event, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("adm:item_file:"))
    async def cb_item_file(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        await call.answer()
        await show_item_files_screen(call, int(raw_id))

    @router.callback_query(F.data.startswith("adm:item_file_add:"))
    async def cb_item_file_add(call: CallbackQuery, state: FSMContext) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        item_id = int(raw_id)
        item = await db.get_item(item_id)
        cur_cnt = len(get_item_attachments(item))
        await call.answer()
        await state.set_state(AdminStates.edit_item_file)
        await state.update_data(edit_item_id=item_id)
        await render_screen(
            call,
            f"➕ <b>Добавление файлов</b> (сейчас: {cur_cnt} / {MAX_ITEM_ATTACHMENTS})\n\n"
            "Отправляйте один или несколько файлов подряд:\n"
            "• PDF / архив / документ, фото, видео, аудио, голосовое, GIF или кружочек;\n"
            "• можно добавить подпись к файлу — она придёт вместе с ним;\n"
            "• отправьте <code>-</code>, чтобы очистить все файлы.\n\n"
            "<i>Когда закончите, нажмите «✅ Готово».</i>",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="✅ Готово",
                            callback_data=f"adm:item_file:{item_id}",
                            style=ButtonStyle.SUCCESS,
                        )
                    ]
                ]
            ),
        )

    @router.callback_query(F.data.startswith("adm:item_file_del:"))
    async def cb_item_file_del(call: CallbackQuery) -> None:
        parts = (call.data or "").split(":")
        if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
            await call.answer()
            return
        item_id, idx = int(parts[2]), int(parts[3])
        item = await db.get_item(item_id)
        if not item:
            await call.answer("Материал не найден", show_alert=True)
            return
        atts = get_item_attachments(item)
        if 0 <= idx < len(atts):
            atts.pop(idx)
            await db.update_item_attachments(
                item_id,
                serialize_attachments(atts),
                first_file_id=atts[0]["file_id"] if atts else "",
                first_file_type=atts[0]["file_type"] if atts else "",
            )
            await call.answer("Файл удалён")
        else:
            await call.answer()
        await show_item_files_screen(call, item_id)

    @router.callback_query(F.data.startswith("adm:item_file_clear:"))
    async def cb_item_file_clear(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        item_id = int(raw_id)
        await db.update_item_attachments(item_id, "[]", first_file_id="", first_file_type="")
        await call.answer("Все файлы удалены")
        await show_item_files_screen(call, item_id)

    @router.message(AdminStates.edit_item_file)
    async def process_item_file(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        item_id = int(data["edit_item_id"])
        if (message.text or "").strip() == "-":
            await state.clear()
            await db.update_item_attachments(item_id, "[]", first_file_id="", first_file_type="")
            await show_item_files_screen(message, item_id)
            return

        file_id, file_type, file_name = _extract_media(message)
        if not file_id:
            await message.answer(
                "Прикрепите файл/медиа (PDF, фото, видео, аудио, голосовое, GIF, кружочек) или отправьте <code>-</code>.",
                parse_mode="HTML",
            )
            return

        item = await db.get_item(item_id)
        if not item:
            await state.clear()
            return
        atts = get_item_attachments(item)
        if len(atts) >= MAX_ITEM_ATTACHMENTS:
            await message.answer(
                f"⚠️ Достигнут лимит файлов ({MAX_ITEM_ATTACHMENTS} шт.). Нажмите «✅ Готово»."
            )
            return

        caption_html = _extract_html(message)
        atts.append(
            {
                "file_id": file_id,
                "file_type": file_type,
                "name": file_name,
                "caption": caption_html,
            }
        )
        await db.update_item_attachments(
            item_id,
            serialize_attachments(atts),
            first_file_id=atts[0]["file_id"],
            first_file_type=atts[0]["file_type"],
        )
        await message.answer(
            f"✅ Добавлено: <b>{html.escape(format_attachment_label(atts[-1]))}</b> "
            f"(всего файлов: <b>{len(atts)}/{MAX_ITEM_ATTACHMENTS}</b>)\n"
            "<i>Можете отправить ещё файл или нажать «✅ Готово».</i>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="✅ Готово",
                            callback_data=f"adm:item_file:{item_id}",
                            style=ButtonStyle.SUCCESS,
                        )
                    ]
                ]
            ),
        )

    @router.callback_query(F.data.startswith("adm:item_cover:"))
    async def cb_item_cover(call: CallbackQuery, state: FSMContext) -> None:
        item_id = int((call.data or "").split(":")[-1])
        item = await db.get_item(item_id)
        cur_s = "установлена ✅" if item and item.get("cover_photo_id") else "не задана"
        await call.answer()
        await state.set_state(AdminStates.edit_item_cover)
        await state.update_data(edit_item_id=item_id)
        await render_screen(
            call,
            f"🖼 <b>Обложка карточки</b>\n\n<b>Текущая:</b> {cur_s}\n\n"
            "Отправьте картинку (как фото), или <code>-</code> чтобы убрать:",
            build_cancel_kb(f"adm:item_tab:{item_id}:text"),
            photo_id=item.get("cover_photo_id", "") if item else "",
        )

    @router.message(AdminStates.edit_item_cover)
    async def process_item_cover(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        item_id = int(data["edit_item_id"])
        if (message.text or "").strip() == "-":
            await state.clear()
            await db.update_item_field(item_id, "cover_photo_id", "")
            await show_admin_item_tab(message, bot, item_id, "text")
            return
        if not message.photo:
            await message.answer("Отправьте именно фото или <code>-</code>.", parse_mode="HTML")
            return
        await state.clear()
        cover_fid = await normalize_banner_photo_id(message)
        await db.update_item_field(item_id, "cover_photo_id", cover_fid)
        await show_admin_item_tab(message, bot, item_id, "text")

    @router.callback_query(F.data.startswith("adm:item_icon:"))
    async def cb_item_icon(call: CallbackQuery, state: FSMContext) -> None:
        item_id = int((call.data or "").split(":")[-1])
        item = await db.get_item(item_id)
        cur_ic = str(item.get("icon_emoji_id") or "").strip() if item else ""
        cur_line = f"<b>Текущая:</b> <code>{html.escape(cur_ic)}</code>" if cur_ic else "<b>Текущая:</b> <i>по умолчанию</i>"
        await call.answer()
        await state.set_state(AdminStates.edit_item_icon)
        await state.update_data(edit_item_id=item_id)
        await render_screen(
            call,
            f"✨ <b>Иконка товара (вместо 💎 в каталоге и карточке)</b>\n\n{cur_line}\n\n"
            "Отправьте:\n"
            "• <b>любой кастомный эмодзи</b> (Telegram Premium) — бот сам вытащит его ID;\n"
            "• <b>числовой ID</b> кастомного эмодзи (например <code>5796314805564346672</code>);\n"
            "• <b>обычный эмодзи</b> (например <code>🤖</code> или <code>🔥</code>);\n"
            "• или <code>-</code>, чтобы вернуть стандартную иконку.",
            build_cancel_kb(f"adm:item_tab:{item_id}:text"),
        )

    @router.message(AdminStates.edit_item_icon)
    async def process_item_icon(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        item_id = int(data["edit_item_id"])
        raw = (message.text or "").strip()
        entities = (message.entities or []) + (message.caption_entities or [])
        ce_ids = [
            str(e.custom_emoji_id)
            for e in entities
            if e.type == "custom_emoji" and e.custom_emoji_id
        ]
        ok, icon_val = parse_icon_input(raw, ce_ids)
        if not ok:
            await message.answer(
                "Отправьте кастомный эмодзи, обычный эмодзи, его числовой ID или <code>-</code> для сброса.",
                parse_mode="HTML",
            )
            return

        await state.clear()
        await db.update_item_field(item_id, "icon_emoji_id", icon_val)
        await show_admin_item_tab(message, bot, item_id, "text")

    @router.callback_query(F.data.startswith("adm:item_cat:"))
    async def cb_item_cat_choose(call: CallbackQuery) -> None:
        item_id = int((call.data or "").split(":")[-1])
        item = await db.get_item(item_id)
        if not item:
            return
        section = "shop" if item.get("is_paid") else "guides"
        cats = await db.get_categories(section=section)
        cur_cat = html.escape(item.get("category_title") or "Без категории")
        rows = [
            [
                InlineKeyboardButton(
                    text="📂 Без папки (в корне раздела)",
                    callback_data=f"adm:item_setcat:{item_id}:0",
                )
            ]
        ]
        for c in cats:
            mark = "✅ " if c["id"] == item.get("category_id") else "📁 "
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{mark}{c['title']}"[:64],
                        callback_data=f"adm:item_setcat:{item_id}:{c['id']}",
                        style=ButtonStyle.SUCCESS if c["id"] == item.get("category_id") else ButtonStyle.PRIMARY,
                    )
                ]
            )
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:item_tab:{item_id}:opts")])
        await call.answer()
        await render_screen(
            call,
            f"📁 <b>Выберите категорию</b>\n\n<b>Текущая:</b> {cur_cat}",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data.startswith("adm:item_setcat:"))
    async def cb_item_setcat(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        item_id, cat_id = int(parts[2]), int(parts[3])
        await db.update_item_field(item_id, "category_id", cat_id if cat_id > 0 else None)
        await call.answer("Категория обновлена")
        await show_admin_item_tab(call, bot, item_id, "opts")

    @router.callback_query(F.data.startswith("adm:item_del_ask:"))
    async def cb_item_del_ask(call: CallbackQuery) -> None:
        item_id = int((call.data or "").split(":")[-1])
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🗑 Да, удалить навсегда",
                        callback_data=f"adm:item_del_yes:{item_id}",
                        style=ButtonStyle.DANGER,
                    )
                ],
                [InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"adm:item:{item_id}")],
            ]
        )
        await call.answer()
        await render_screen(call, f"⚠️ Точно удалить материал #{item_id}?", kb)

    @router.callback_query(F.data.startswith("adm:item_del_yes:"))
    async def cb_item_del_yes(call: CallbackQuery, state: FSMContext) -> None:
        item_id = parse_pos_int((call.data or "").split(":")[-1])
        if item_id is None:
            await call.answer()
            return
        deleted = await db.delete_item(item_id)
        if deleted is False:
            await call.answer("📦 У товара есть заказы — скрыт из каталога (история сохранена)", show_alert=True)
        else:
            await call.answer("Удалено")
        await cb_items_list(call, state)

    # ==========================================
    # РЕФЕРАЛКА, БОНУСЫ И ID ЭМОДЗИ
    # ==========================================

    async def show_ref_settings_screen(event: Message | CallbackQuery) -> None:
        s = await db.get_all_settings()
        st = await db.get_stats()
        banner_state = "установлен ✅" if s.get("bonus_banner_photo_id") else "нет"
        ex_banner_state = "установлен ✅" if s.get("exchange_photo_id") else "нет"
        card_banner_state = (
            "установлен ✅"
            if s.get("share_card_photo_id")
            else "авто (баннер раздачи)"
        )
        text = (
            "⭐️ <b>Управление реферальной и бонусной системой</b>\n\n"
            f"🤝 Всего приглашено по реф. ссылкам: <b>{st['total_referrals']} чел.</b>\n"
            f"🪙 Бонусов на балансах юзеров: <b>{st['total_bonus_circulation']} ⭐️</b>\n"
            f"🖼 Баннер «Бонусная система»: <b>{banner_state}</b>\n"
            f"🖼 Баннер «Новогодняя раздача»: <b>{ex_banner_state}</b>\n"
            f"🖼 Баннер «Карточка репоста»: <b>{card_banner_state}</b>"
        )
        await render_screen(event, text, build_admin_ref_settings_kb(s))

    @router.callback_query(F.data == "adm:ref_settings")
    async def cb_ref_settings(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_ref_settings_screen(call)

    @router.callback_query(F.data == "adm:bonus_give")
    async def cb_bonus_give(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(AdminStates.give_bonus)
        await render_screen(
            call,
            "➕ <b>Начисление / списание бонусных звёзд</b>\n\n"
            "Отправьте через пробел: <code>Telegram_ID Количество</code>\n"
            "• Начислить 50 звёзд: <code>6994033812 50</code>\n"
            "• Списать 20 звёзд: <code>6994033812 -20</code>",
            build_cancel_kb("adm:ref_settings"),
        )

    @router.message(AdminStates.give_bonus)
    async def process_bonus_give(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        parts = (message.text or "").strip().split()
        target_uid = parse_pos_int(parts[0], max_val=10**18) if len(parts) == 2 else None
        delta = parse_signed_int32(parts[1]) if len(parts) == 2 else None
        if target_uid is None or delta is None:
            await message.answer("Формат: <code>ID Число</code>, например: <code>6994033812 50</code>", parse_mode="HTML")
            return

        new_bal = await db.adjust_user_bonus(target_uid, delta)
        if new_bal is None:
            await message.answer("Пользователь с таким ID ещё не запускал бота.")
            return

        await state.clear()
        await message.answer(
            f"✅ Новый бонусный баланс пользователя <code>{target_uid}</code>: <b>{new_bal} ⭐️</b>",
            parse_mode="HTML",
        )
        if delta > 0:
            try:
                await bot.send_message(
                    chat_id=target_uid,
                    text=f"🎁 Вам начислено <b>+{delta} ⭐️</b> бонусных звёзд! Баланс: <b>{new_bal} ⭐️</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        await show_ref_settings_screen(message)

    @router.callback_query(F.data == "adm:emoji_id")
    async def cb_emoji_id_start(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(AdminStates.inspect_emoji)
        await render_screen(
            call,
            "✨ <b>Инспектор кастомных анимированных эмодзи</b>\n\n"
            "Отправьте сюда сообщение с любым кастомным эмодзи — я вытащу его точный <code>emoji_id</code>!",
            build_cancel_kb("adm:menu"),
        )

    @router.message(AdminStates.inspect_emoji)
    async def process_inspect_emoji(message: Message, state: FSMContext) -> None:
        entities = (message.entities or []) + (message.caption_entities or [])
        ce_list = [e for e in entities if e.type == "custom_emoji" and e.custom_emoji_id]
        if not ce_list:
            await message.answer("В сообщении не найдено кастомных эмодзи Telegram Premium.")
            return

        await state.clear()
        lines = ["✨ <b>Найденные кастомные эмодзи:</b>\n"]
        for idx, ent in enumerate(ce_list, start=1):
            cid = ent.custom_emoji_id
            lines.append(
                f"{idx}. ID: <code>{cid}</code>\n"
                f"HTML: <code>&lt;tg-emoji emoji-id=\"{cid}\"&gt;⭐️&lt;/tg-emoji&gt;</code>"
            )
        await message.answer(
            "\n\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")]]
            ),
        )

    # ==========================================
    # ЗАЯВКИ НА ОПЛАТУ (ПОЛУАВТОМАТ / ПЕРЕВОДЫ)
    # ==========================================

    @router.callback_query(F.data == "adm:orders")
    async def cb_orders_list(call: CallbackQuery) -> None:
        await call.answer()
        pending = await db.get_pending_orders()
        if not pending:
            await render_screen(
                call,
                "🧾 <b>Заявки на проверку оплаты</b>\n\nСейчас нет неразобранных чеков — все чисто! ✅",
                InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")]]
                ),
            )
            return

        rows = []
        for o in pending[:25]:
            code = o.get("order_code") or str(o["id"])
            amt_s = (
                fmt_usd(int(o["amount"]))
                if o["currency"] == "USD_CENTS"
                else f"{o['amount']} {o['currency']}"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🧾 #{code} • {o['item_title']} ({amt_s})"[:64],
                        callback_data=f"adm:ord_view:{o['id']}",
                        style=ButtonStyle.PRIMARY,
                    )
                ]
            )
        rows.append([InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")])
        await render_screen(
            call,
            f"🧾 <b>Ожидают проверки ({len(pending)}):</b>",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data.startswith("adm:ord_view:"))
    async def cb_order_view(call: CallbackQuery, bot: Bot) -> None:
        order_id = int((call.data or "").split(":")[-1])
        order = await db.get_order(order_id)
        if not order or not call.message:
            await call.answer("Заявка не найдена", show_alert=True)
            return

        await call.answer()
        uname = f"@{order['username']}" if order.get("username") else "без @username"
        amt_s = (
            fmt_usd(int(order["amount"]))
            if order["currency"] == "USD_CENTS"
            else f"{order['amount']} {order['currency']}"
        )
        caption = (
            f"🧾 <b>Заявка #{order.get('order_code') or order['id']}</b> ({order['status']})\n"
            f"Способ: <b>{order['payment_method'].upper()}</b>\n"
            f"Товар: <b>{html.escape(order['item_title'])}</b> (×{order.get('quantity', 1)})\n"
            f"Сумма: <b>{amt_s}</b>\n"
            f"Покупатель: <b>{html.escape(order.get('full_name') or '')}</b> ({uname}, <code>{order['user_id']}</code>)"
        )
        if order.get("receipt_note"):
            caption += f"\nКомментарий: <i>{html.escape(order['receipt_note'][:400])}</i>"

        kb = (
            build_order_review_kb(order["id"], order["user_id"])
            if order["status"] == "pending"
            else InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ К заявкам", callback_data="adm:orders")]]
            )
        )
        fid, ftype = order.get("receipt_file_id", ""), order.get("receipt_file_type", "")
        if ftype == "photo" and fid:
            await bot.send_photo(call.message.chat.id, fid, caption=caption[:1024], parse_mode="HTML", reply_markup=kb)
        elif ftype == "document" and fid:
            await bot.send_document(call.message.chat.id, fid, caption=caption[:1024], parse_mode="HTML", reply_markup=kb)
        else:
            await render_screen(call, caption, kb)

    @router.callback_query(F.data.startswith("adm:ord_ok:"))
    async def cb_order_approve(call: CallbackQuery, bot: Bot) -> None:
        order_id = int((call.data or "").split(":")[-1])
        resolved, keys = await db.resolve_order(order_id, "paid", call.from_user.id)
        if not resolved:
            await call.answer("Эта заявка уже обработана!", show_alert=True)
            return

        await call.answer("✅ Подтверждено! Товар отправлен покупателю.")
        if call.message:
            try:
                await call.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await call.message.answer(
                f"✅ Заказ <b>#{resolved.get('order_code') or order_id}</b> подтвержден!",
                parse_mode="HTML",
            )

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"

        if resolved.get("order_type") == "topup":
            try:
                await bot.send_message(
                    resolved["user_id"],
                    f"{ce('check_box', use_ce)} <b>Баланс пополнен на {format_usd_with_rub(int(resolved['amount']), settings)}!</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return

        buyer_bonus = await notify_purchase_bonuses(
            bot, db, int(resolved["user_id"]), order_id=order_id
        )
        item = await db.get_item(int(resolved["item_id"])) if resolved.get("item_id") else None
        delivery_status = str(resolved.get("delivery_status") or "delivered")
        missing_count = int(resolved.get("missing_count") or 0)
        if item:
            try:
                await deliver_item_content(
                    bot,
                    int(resolved["user_id"]),
                    item,
                    order_code=resolved.get("order_code") or str(order_id),
                    delivered_keys=keys,
                    payment_kind=resolved.get("payment_method", "manual"),
                    bonus_earned=buyer_bonus,
                    use_ce=use_ce,
                    order_id=order_id,
                    quantity=int(resolved.get("quantity") or 1),
                    delivery_status=delivery_status,
                )
            except Exception as exc:
                logger.warning("Ошибка выдачи заказа #%s: %s", order_id, exc)

            if delivery_status == "waiting_codes":
                buyer_u = await db.get_user(int(resolved["user_id"]))
                amt_s = (
                    fmt_usd(int(resolved["amount"]))
                    if resolved.get("currency") == "USD_CENTS"
                    else f"{resolved.get('amount')} {resolved.get('currency', '')}"
                )
                await notify_admins_missing_codes(
                    bot,
                    config.admin_ids,
                    item_id=int(item["id"]),
                    order_id=order_id,
                    order_code=resolved.get("order_code") or str(order_id),
                    item_title=item["title"],
                    quantity=int(resolved.get("quantity") or 1),
                    missing_count=missing_count,
                    payment_label=str(resolved.get("payment_method", "manual")).upper(),
                    amount_str=amt_s,
                    buyer_id=int(resolved["user_id"]),
                    buyer_name=(buyer_u.get("full_name") or str(resolved["user_id"])) if buyer_u else str(resolved["user_id"]),
                    buyer_username=(buyer_u.get("username") or "") if buyer_u else "",
                    stock_mode=str(item.get("stock_mode") or "keys"),
                )

    @router.callback_query(F.data.startswith("adm:ord_no:"))
    async def cb_order_reject(call: CallbackQuery, bot: Bot) -> None:
        order_id = int((call.data or "").split(":")[-1])
        resolved, _ = await db.resolve_order(order_id, "rejected", call.from_user.id)
        if not resolved:
            await call.answer("Заявка уже обработана!", show_alert=True)
            return

        await call.answer("❌ Заявка отклонена")
        if call.message:
            try:
                await call.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await call.message.answer(
                f"❌ Заказ <b>#{resolved.get('order_code') or order_id}</b> отклонен.",
                parse_mode="HTML",
            )

        try:
            await bot.send_message(
                chat_id=resolved["user_id"],
                text=(
                    f"⚠️ <b>Заявка на оплату #{resolved.get('order_code') or order_id} отклонена.</b>\n"
                    "Если возникла ошибка, напишите в «💬 Поддержка»."
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass

    # ==========================================
    # НАСТРОЙКИ БОТА
    # ==========================================

    async def show_settings_screen(event: Message | CallbackQuery) -> None:
        s = await db.get_all_settings()
        ch_id = html.escape(s.get("channel_id") or "не задан")
        ch_url = html.escape(s.get("channel_url") or "не задана")
        w_photo = "установлен ✅" if s.get("welcome_photo_id") else "нет"
        p_photo = "установлен ✅" if s.get("profile_photo_id") else "нет"
        c_photo = "установлен ✅" if s.get("catalog_photo_id") else "нет"
        g_photo = "установлен ✅" if s.get("guides_photo_id") else "нет"
        vcode = (s.get("verification_code") or "").strip()
        vcode_str = f"<code>{html.escape(vcode)}</code>" if vcode else "выключен"
        text = (
            "⚙️ <b>Общие настройки бота</b>\n\n"
            f"• <b>Канал подписки:</b> <code>{ch_id}</code>\n"
            f"• <b>Ссылка на канал:</b> {ch_url}\n"
            f"• <b>Баннер /start:</b> {w_photo} | <b>Профиль:</b> {p_photo}\n"
            f"• <b>Баннер Каталога:</b> {c_photo} | <b>Гайдов:</b> {g_photo}\n"
            f"• <b>Код проверки (Platega):</b> {vcode_str}"
        )
        await render_screen(event, text, build_admin_settings_kb(s))

    @router.callback_query(F.data == "adm:settings")
    async def cb_settings(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_settings_screen(call)

    @router.callback_query(F.data.startswith("adm:set_toggle:"))
    async def cb_set_toggle(call: CallbackQuery) -> None:
        key = (call.data or "").split(":")[-1]
        default_on = {"show_paid_section", "use_custom_emoji", "show_profile_in_home"}
        cur = await db.get_setting(key, "1" if key in default_on else "0")
        await db.set_setting(key, "0" if cur == "1" else "1")
        await call.answer("Обновлено!")
        await show_settings_screen(call)

    @router.callback_query(F.data.startswith("adm:set_edit:"))
    async def cb_set_edit(call: CallbackQuery, state: FSMContext) -> None:
        key = (call.data or "").split(":")[-1]
        ref_keys = {
            "ref_join_bonus",
            "ref_first_buy_bonus",
            "ref_repeat_buy_bonus",
            "self_first_buy_bonus",
            "self_repeat_buy_bonus",
        }
        pay_keys = {
            "platega_merchant_id",
            "platega_api_secret",
            "platega_min_rub",
            "binance_api_key",
            "binance_api_secret",
            "binance_proxy",
            "cryptobot_token",
            "trc20_address",
            "bep20_address",
            "binance_uid",
            "stars_per_usd",
            "rub_per_usd",
            "rub_rate_markup_pct",
            "max_tx_rub",
        }
        dest = (
            "ref"
            if key in ref_keys
            else ("pay" if key in pay_keys else "settings")
        )
        cancel_cb = (
            "adm:ref_settings"
            if dest == "ref"
            else ("adm:pay_settings" if dest == "pay" else "adm:settings")
        )

        hints = {
            "channel_id": "📢 Отправьте <code>@username</code> канала, ID <code>-100...</code> или перешлите пост из канала:",
            "channel_url": "🔗 Отправьте ссылку на канал (<code>https://t.me/...</code>):",
            "platega_merchant_id": (
                "🆔 <b>Platega Merchant ID (X-MerchantId)</b>\n\n"
                "Отправьте UUID мерчанта из ЛК Platega → Настройки проекта (или <code>-</code>, чтобы очистить).\n"
                "<i>Убедитесь, что нет лишних пробелов. Сообщение удалится из чата после сохранения.</i>"
            ),
            "platega_api_secret": (
                "🔑 <b>Platega API Key (X-Secret)</b>\n\n"
                "Отправьте секретный API-ключ из ЛК Platega → Настройки проекта (или <code>-</code>, чтобы очистить).\n"
                "<i>Сообщение автоматически удалится из чата после сохранения.</i>"
            ),
            "platega_min_rub": "₽ Минимальная сумма оплаты через Platega в рублях (например: <code>10</code>):",
            "binance_api_key": (
                "🔑 <b>Binance API Key (только Read-Only!)</b>\n\n"
                "Отправьте ваш API Key из Binance → Управление API (или <code>-</code>, чтобы очистить).\n"
                "<i>Сообщение автоматически удалится из чата после сохранения для безопасности.</i>"
            ),
            "binance_api_secret": (
                "🔐 <b>Binance Secret Key</b>\n\n"
                "Отправьте ваш Secret Key от Binance (или <code>-</code>, чтобы очистить).\n"
                "<i>Сообщение автоматически удалится из чата после сохранения.</i>"
            ),
            "binance_proxy": (
                "🌐 <b>HTTP-прокси для Binance (опционально)</b>\n\n"
                "Нужен только если ваш сервер в США и Binance отдаёт HTTP 451.\n"
                "Формат: <code>http://user:pass@ip:port</code> (или <code>-</code>, чтобы работать напрямую):"
            ),
            "cryptobot_token": "🔑 Отправьте API Token из <code>@CryptoBot → Crypto Pay → Мои приложения</code> (или <code>-</code> чтобы очистить):",
            "trc20_address": "🔺 Отправьте ваш кошелёк <b>USDT TRC-20</b> (или <code>-</code>):",
            "bep20_address": "🟡 Отправьте ваш кошелёк <b>USDT BEP-20</b> (или <code>-</code>):",
            "binance_uid": "🟡 Отправьте ваш <b>Binance UID</b> (или <code>-</code>):",
            "stars_per_usd": "⭐️ Сколько Telegram Stars брать за $1 (например: <code>77</code>):",
            "rub_per_usd": (
                "₽ <b>Ручной курс рубля к $1</b>\n\n"
                "Введите целое число (например: <code>95</code>).\n"
                "<i>После ручного ввода авто-курс автоматически выключится, чтобы ваш курс не перезаписывался.</i>"
            ),
            "rub_rate_markup_pct": (
                "📈 <b>Наценка к рыночному курсу USD→RUB (%)</b>\n\n"
                "Бот берёт актуальный курс USD→RUB, прибавляет указанный процент в вашу пользу и округляет вверх до целого рубля.\n"
                "Введите число от <code>0</code> до <code>50</code> (например: <code>5</code>, <code>7</code> или <code>3.5</code>):"
            ),
            "max_tx_rub": "🛡 Максимальная сумма одной транзакции в рублях (по требованиям Platega — <code>10000</code>):",
            "welcome_text": "👋 Отправьте новый приветственный текст для /start:",
            "info_text": "ℹ️ Отправьте новый текст «О проекте»:",
            "verification_code": (
                "🏷 <b>Кодовое слово для проверки кассы</b>\n\n"
                "Отправьте текст (например <code>Platega test</code>) или <code>-</code>, чтобы полностью убрать его после согласования:"
            ),
            "ref_join_bonus": "👥 Сколько бонусных звёзд за приглашённого друга (например <code>1</code>):",
            "ref_first_buy_bonus": "🔥 Сколько звёзд рефереру за ПЕРВУЮ покупку друга (например <code>10</code>):",
            "ref_repeat_buy_bonus": "🔄 Сколько звёзд рефереру за следующие покупки друга (например <code>2</code>):",
            "self_first_buy_bonus": "🛍 Кэшбэк звёздами покупателю за 1-ю покупку (например <code>5</code>):",
            "self_repeat_buy_bonus": "🛍 Кэшбэк звёздами за следующие покупки (например <code>2</code>):",
        }
        await call.answer()
        await state.set_state(AdminStates.edit_setting_text)
        await state.update_data(setting_key=key, setting_dest=dest)
        await render_screen(call, hints.get(key, "Введите значение:"), build_cancel_kb(cancel_cb))

    @router.message(AdminStates.edit_setting_text)
    async def process_setting_text(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        key = data["setting_key"]
        dest = data.get("setting_dest", "settings")

        int_keys = {
            "ref_join_bonus",
            "ref_first_buy_bonus",
            "ref_repeat_buy_bonus",
            "self_first_buy_bonus",
            "self_repeat_buy_bonus",
            "stars_per_usd",
            "rub_per_usd",
            "platega_min_rub",
            "max_tx_rub",
        }
        if key in int_keys:
            parsed_int = parse_nonneg_int(message.text or "", max_val=10_000_000)
            if parsed_int is None:
                await message.answer("Введите корректное целое неотрицательное число.")
                return
            if key == "max_tx_rub" and parsed_int < 100:
                await message.answer("Лимит транзакции должен быть не менее 100 ₽.")
                return
            if key == "platega_min_rub" and parsed_int < 1:
                await message.answer("Минимальная сумма должна быть не менее 1 ₽.")
                return
            if key in ("rub_per_usd", "stars_per_usd") and parsed_int < 1:
                await message.answer("Значение должно быть не менее 1.")
                return
            val = str(parsed_int)
        elif key == "rub_rate_markup_pct":
            raw_pct = (message.text or "").strip().replace("%", "")
            pct = parse_finite_float(raw_pct)
            if pct is None or pct < 0 or pct > 50:
                await message.answer("Введите число от <code>0</code> до <code>50</code>% (например <code>5</code> или <code>3.5</code>).", parse_mode="HTML")
                return
            val = str(int(pct)) if abs(pct - round(pct)) < 1e-6 else f"{pct:.1f}"
        elif key == "channel_id" and message.forward_from_chat:
            val = str(message.forward_from_chat.id)
            if message.forward_from_chat.username and not await db.get_setting("channel_url"):
                await db.set_setting("channel_url", f"https://t.me/{message.forward_from_chat.username}")
        elif key == "channel_url":
            if message.text is None:
                await message.answer("Отправьте ссылку на канал текстом (например <code>https://t.me/mychannel</code> или <code>-</code>).", parse_mode="HTML")
                return
            raw = message.text.strip()
            if raw == "-":
                val = ""
            else:
                norm = normalize_channel_url(raw)
                if not norm:
                    await message.answer(
                        "❌ Некорректная ссылка на канал.\n"
                        "Отправьте ссылку вида <code>https://t.me/channel</code>, <code>@channel</code> или <code>-</code>, чтобы очистить.",
                        parse_mode="HTML",
                    )
                    return
                val = norm
        elif key in ("welcome_text", "info_text"):
            if message.text is None and message.caption is None:
                await message.answer("Отправьте текстовое сообщение (или <code>-</code>, чтобы очистить).", parse_mode="HTML")
                return
            raw = _extract_html(message)
            val = "" if raw == "-" else raw
        else:
            if message.text is None:
                await message.answer("Отправьте текстовое сообщение (или <code>-</code>, чтобы очистить).", parse_mode="HTML")
                return
            raw = message.text.strip()
            val = "" if raw == "-" else raw

        # Удаляем сообщение с секретными ключами из истории чата Telegram
        if key in (
            "platega_merchant_id",
            "platega_api_secret",
            "binance_api_key",
            "binance_api_secret",
            "cryptobot_token",
        ):
            try:
                await message.delete()
            except Exception:
                pass

        # Если вставлен токен CryptoBot — сразу проверяем его через getMe!
        if key == "cryptobot_token" and val:
            try:
                info = await CryptoBotClient(token=val).get_me()
                await db.set_setting("enable_cryptobot", "1")
                await message.answer(
                    f"✅ <b>CryptoBot успешно подключен!</b> Приложение: <b>{html.escape(str(info.get('name', 'CryptoPay')))}</b>",
                    parse_mode="HTML",
                )
            except Exception as exc:
                await message.answer(
                    f"⚠️ Токен сохранён, но тест CryptoBot вернул ошибку: <code>{html.escape(str(exc))}</code>",
                    parse_mode="HTML",
                )

        await state.clear()
        await db.set_setting(key, val)
        if key in ("platega_merchant_id", "platega_api_secret") and val:
            cur_s = await db.get_all_settings()
            mid, sec, base_url = get_platega_credentials(cur_s, config)
            if mid and sec:
                try:
                    bals = await PlategaClient(mid, sec, base_url=base_url).get_balances()
                    await db.set_setting("enable_platega", "1")
                    await message.answer(
                        f"✅ <b>Platega подключена!</b> Балансы: <b>{html.escape(format_platega_balances(bals))}</b>",
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    await message.answer(
                        f"⚠️ Ключ сохранён, но тест Platega вернул ошибку: <code>{html.escape(str(exc))}</code>",
                        parse_mode="HTML",
                    )
        if key == "rub_per_usd":
            await db.set_setting("auto_rub_rate", "0")
        elif key == "rub_rate_markup_pct":
            cur_s = await db.get_all_settings()
            live_b = parse_live_base_rate(cur_s)
            if live_b is not None and cur_s.get("auto_rub_rate", "1") == "1":
                eff = compute_favorable_rub_rate(live_b, float(val))
                await db.set_setting("rub_per_usd", str(eff))
        if dest == "ref":
            await show_ref_settings_screen(message)
        elif dest == "pay":
            await show_pay_settings_screen(message)
        else:
            await show_settings_screen(message)

    @router.callback_query(F.data.startswith("adm:set_photo:"))
    async def cb_set_photo(call: CallbackQuery, state: FSMContext) -> None:
        key = (call.data or "").split(":")[-1]
        cancel_cb = (
            "adm:ref_settings"
            if key in ("bonus_banner_photo_id", "exchange_photo_id", "share_card_photo_id")
            else "adm:settings"
        )
        await call.answer()
        await state.set_state(AdminStates.edit_setting_photo)
        await state.update_data(setting_key=key)
        await render_screen(
            call,
            "🖼 Отправьте картинку (как Фото) для баннера, или <code>-</code> чтобы убрать:",
            build_cancel_kb(cancel_cb),
        )

    @router.message(AdminStates.edit_setting_photo)
    async def process_setting_photo(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        key = data["setting_key"]
        if (message.text or "").strip() == "-":
            await state.clear()
            await db.set_setting(key, "")
        elif not message.photo:
            await message.answer("Отправьте фото или <code>-</code>.", parse_mode="HTML")
            return
        else:
            await state.clear()
            banner_fid = await normalize_banner_photo_id(message)
            await db.set_setting(key, banner_fid)

        if key in ("bonus_banner_photo_id", "exchange_photo_id", "share_card_photo_id"):
            await show_ref_settings_screen(message)
        else:
            await show_settings_screen(message)

    # ==========================================
    # РАССЫЛКА ПО БАЗЕ
    # ==========================================

    @router.callback_query(F.data == "adm:broadcast")
    async def cb_broadcast_start(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(AdminStates.broadcast_msg)
        await render_screen(
            call,
            "📢 <b>Создание рассылки по базе</b>\n\nОтправьте пост (текст, фото, видео или документ):",
            build_cancel_kb("adm:menu"),
        )

    @router.message(AdminStates.broadcast_msg)
    async def process_broadcast_msg(message: Message, state: FSMContext) -> None:
        await state.update_data(bc_chat_id=message.chat.id, bc_message_id=message.message_id)
        await state.set_state(AdminStates.broadcast_btn)
        await message.answer(
            "🔗 Добавить кнопку под пост? Формат: <code>Текст | https://...</code> или <code>-</code>:",
            parse_mode="HTML",
            reply_markup=build_cancel_kb("adm:menu"),
        )

    @router.message(AdminStates.broadcast_btn)
    async def process_broadcast_btn(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        raw = (message.text or "").strip()
        btn_markup: InlineKeyboardMarkup | None = None
        btn_text, btn_url = "", ""
        if raw != "-":
            if "|" not in raw:
                await message.answer("Формат: <code>Текст | https://...</code> или <code>-</code>.", parse_mode="HTML")
                return
            left, right = [p.strip() for p in raw.split("|", maxsplit=1)]
            if not left or not is_valid_tg_url(right):
                await message.answer("Укажите непустой текст и корректную ссылку вида <code>https://...</code> (без пробелов).", parse_mode="HTML")
                return
            btn_text, btn_url = left[:64], right
            btn_markup = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=btn_text, url=btn_url, style=ButtonStyle.PRIMARY)]]
            )

        await state.update_data(bc_btn_text=btn_text, bc_btn_url=btn_url)
        await state.set_state(None)
        data = await state.get_data()
        users = await db.get_all_active_user_ids()
        await message.answer("👁 <b>Предпросмотр:</b>", parse_mode="HTML")
        try:
            await bot.copy_message(
                chat_id=message.chat.id,
                from_chat_id=data["bc_chat_id"],
                message_id=data["bc_message_id"],
                reply_markup=btn_markup,
            )
        except Exception as exc:
            await message.answer(f"⚠️ Ошибка предпросмотра поста: <code>{html.escape(str(exc)[:200])}</code>", parse_mode="HTML")
            return
        await message.answer(
            f"Отправляем <b>{len(users)}</b> активным пользователям?",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=f"🚀 Отправить ({len(users)})", callback_data="adm:bc_go", style=ButtonStyle.SUCCESS)],
                    [InlineKeyboardButton(text="✖️ Отмена", callback_data="adm:menu", style=ButtonStyle.DANGER)],
                ]
            ),
        )

    @router.callback_query(F.data == "adm:bc_go")
    async def cb_broadcast_go(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
        if active_broadcasts:
            await call.answer("⏳ Рассылка уже идёт!", show_alert=True)
            return
        data = await state.get_data()
        await state.clear()
        if not data.get("bc_message_id") or not call.message:
            await call.answer("Сессия истекла", show_alert=True)
            return
        await call.answer("Рассылка запущена!")
        btn_markup = (
            InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=str(data["bc_btn_text"])[:64], url=data["bc_btn_url"], style=ButtonStyle.PRIMARY)]]
            )
            if data.get("bc_btn_text") and is_valid_tg_url(data.get("bc_btn_url"))
            else None
        )
        user_ids = await db.get_all_active_user_ids()
        bc_chat_id = data["bc_chat_id"]
        bc_message_id = data["bc_message_id"]
        status_msg = await call.message.edit_text(
            f"⏳ <b>Рассылка</b> (0 / {len(user_ids)})",
            parse_mode="HTML",
        )
        _start_broadcast_job(
            status_msg=status_msg,
            user_ids=user_ids,
            send_one=lambda uid: bot.copy_message(
                uid, bc_chat_id, bc_message_id, reply_markup=btn_markup
            ),
            title="Рассылка",
            back_cb="adm:menu",
            back_label="⬅️ В админку",
            delay=0.05,
        )

    # ==========================================
    # ОТВЕТ ПОЛЬЗОВАТЕЛЮ
    # ==========================================

    @router.callback_query(F.data.startswith("adm:reply:"))
    async def cb_reply_user(call: CallbackQuery, state: FSMContext) -> None:
        uid = int((call.data or "").split(":")[-1])
        await call.answer()
        await state.set_state(AdminStates.reply_user)
        await state.update_data(reply_uid=uid)
        if call.message:
            await call.message.answer(
                f"↩️ Отправьте ответ пользователю <code>{uid}</code>:",
                parse_mode="HTML",
                reply_markup=build_cancel_kb("adm:menu"),
            )

    @router.message(AdminStates.reply_user)
    async def process_reply_user(message: Message, state: FSMContext, bot: Bot) -> None:
        data = await state.get_data()
        uid = data.get("reply_uid")
        await state.clear()
        if not uid:
            return
        try:
            await bot.send_message(uid, "💬 <b>Ответ от поддержки:</b>", parse_mode="HTML")
            await message.copy_to(uid)
            await message.answer("✅ Ответ доставлен!")
        except Exception as exc:
            await message.answer(f"⚠️ Не удалось доставить: {exc}")

    # ==========================================
    # ОЧЕРЕДЬ ЗАКАЗОВ, ОЖИДАЮЩИХ ПОПОЛНЕНИЯ КОДОВ
    # ==========================================

    async def show_waiting_codes_queue(event: Message | CallbackQuery) -> None:
        orders = await db.get_waiting_code_orders(limit=25)
        if not orders:
            await render_screen(
                event,
                "⏳ <b>Очередь ожидания выдачи пуста!</b>\n\nВсе оплаченные заказы уже получили свои коды и аккаунты. ✅",
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:wait_queue")],
                        [InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")],
                    ]
                ),
            )
            return

        rows: list[list[InlineKeyboardButton]] = []
        lines = [f"⏳ <b>Заказы, ожидающие пополнения склада ({len(orders)}):</b>\n"]
        seen_items: list[tuple[int, str]] = []
        seen_ids: set[int] = set()

        for o in orders:
            oid = int(o["id"])
            code = html.escape(str(o.get("order_code") or oid))
            title = html.escape(str(o.get("item_title") or "Товар"))
            qty = max(1, int(o.get("quantity") or 1))
            miss = max(1, int(o.get("missing_count") or qty))
            uname = f"@{o['username']}" if o.get("username") else f"ID {o['user_id']}"
            amt_s = (
                fmt_usd(int(o["amount"]))
                if o.get("currency") == "USD_CENTS"
                else f"{o.get('amount')} {o.get('currency', '')}"
            )
            lines.append(
                f"• <code>#{code}</code> — <b>{title}</b> (×{qty}, не хватает: <b>{miss}</b>, {amt_s}) · {html.escape(uname)}"
            )
            iid = o.get("item_id")
            if iid and int(iid) not in seen_ids:
                seen_ids.add(int(iid))
                seen_items.append((int(iid), str(o.get("item_title") or f"#{iid}")))
            row_btns: list[InlineKeyboardButton] = []
            if iid:
                row_btns.append(
                    InlineKeyboardButton(
                        text=f"📦 Пополнить #{code} ({str(o.get('item_title') or '')[:16]})",
                        callback_data=f"adm:stock_add:{int(iid)}",
                        style=ButtonStyle.SUCCESS,
                    )
                )
            row_btns.append(
                InlineKeyboardButton(
                    text="↩️ Возврат",
                    callback_data=f"adm:wait_refund_ask:{oid}",
                    style=ButtonStyle.DANGER,
                )
            )
            rows.append(row_btns)

        lines.append(
            "\n<i>Нажмите «📦 Пополнить» — после загрузки кодов бот автоматически отправит их всем ожидающим покупателям в порядке очереди.</i>"
        )
        rows.append(
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:wait_queue"),
                InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu"),
            ]
        )
        await render_screen(
            event,
            "\n".join(lines)[:4096],
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data == "adm:wait_queue")
    async def cb_wait_queue(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_waiting_codes_queue(call)

    async def _calc_order_refund(order: dict[str, Any]) -> tuple[int, int, str]:
        """Возвращает (refund_usd_cents, refund_bonus_stars, human_label)."""
        currency = str(order.get("currency") or "")
        amount = int(order.get("amount") or 0)
        if currency == "BONUS":
            return 0, max(0, amount), f"{amount} бонусных звёзд"
        if currency == "USD_CENTS" and amount > 0:
            return amount, 0, f"{fmt_usd(amount)} на баланс"
        item = await db.get_item(int(order["item_id"])) if order.get("item_id") else None
        qty = max(1, int(order.get("quantity") or 1))
        if item and int(item.get("price_usd_cents") or 0) > 0:
            cents = int(item["price_usd_cents"]) * qty
            return cents, 0, f"{fmt_usd(cents)} на баланс"
        settings = await db.get_all_settings()
        if currency == "XTR":
            rate = max(1, int(settings.get("stars_per_usd", "77") or "77"))
            cents = max(1, round((amount / rate) * 100))
            return cents, 0, f"{fmt_usd(cents)} на баланс"
        if currency == "RUB":
            rate = get_rub_per_usd(settings)
            cents = max(1, round((amount / rate) * 100))
            return cents, 0, f"{fmt_usd(cents)} на баланс"
        return 0, 0, "$0"

    @router.callback_query(F.data.startswith("adm:wait_refund_ask:"))
    async def cb_wait_refund_ask(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        order_id = int(raw_id)
        order = await db.get_order(order_id)
        if (
            not order
            or order.get("status") != "paid"
            or order.get("delivery_status") != "waiting_codes"
        ):
            await call.answer("Этот заказ уже выдан или отменён", show_alert=True)
            return
        await call.answer()
        _, _, ref_label = await _calc_order_refund(order)
        code = html.escape(str(order.get("order_code") or order_id))
        await render_screen(
            call,
            f"⚠️ <b>Отменить ожидающий заказ <code>#{code}</code> и вернуть {html.escape(ref_label)}?</b>\n\n"
            f"Товар: <b>{html.escape(order['item_title'])}</b> (×{order.get('quantity', 1)})\n"
            f"Покупатель: <b>{html.escape(order.get('full_name') or '')}</b> (<code>{order['user_id']}</code>)",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"✅ Да, вернуть ({ref_label})"[:64],
                            callback_data=f"adm:wait_refund_ok:{order_id}",
                            style=ButtonStyle.DANGER,
                        )
                    ],
                    [InlineKeyboardButton(text="✖️ Отмена", callback_data="adm:wait_queue")],
                ]
            ),
        )

    @router.callback_query(F.data.startswith("adm:wait_refund_ok:"))
    async def cb_wait_refund_ok(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        order_id = int(raw_id)
        order = await db.get_order(order_id)
        if (
            not order
            or order.get("status") != "paid"
            or order.get("delivery_status") != "waiting_codes"
        ):
            await call.answer("Заказ уже обработан", show_alert=True)
            return

        ref_cents, ref_bonus, ref_label = await _calc_order_refund(order)
        refunded = await db.refund_waiting_order(
            order_id,
            call.from_user.id,
            refund_usd_cents=ref_cents,
            refund_bonus_stars=ref_bonus,
        )
        if not refunded:
            await call.answer("Заказ уже был обработан ранее", show_alert=True)
            return

        # Если при возврате освободились зарезервированные коды — сразу выдадим следующему в очереди!
        if order.get("item_id"):
            item_id = int(order["item_id"])
            fulfill_res = await db.fulfill_waiting_orders_for_item(item_id)
            if fulfill_res.get("fulfilled"):
                item = await db.get_item(item_id)
                if item:
                    settings = await db.get_all_settings()
                    use_ce = settings.get("use_custom_emoji", "1") == "1"
                    await deliver_fulfilled_waiting_orders(
                        bot, item, fulfill_res["fulfilled"], db=db, use_ce=use_ce
                    )

        revoked = refunded.get("revoked_bonuses") or {}
        claw_buyer = int(revoked.get("buyer_clawback") or 0)
        claw_note = f" (снято бонусов: -{claw_buyer})" if claw_buyer > 0 else ""
        await call.answer(f"↩️ Возвращено: {ref_label}{claw_note}"[:200])
        code = html.escape(str(order.get("order_code") or order_id))
        claw_user_line = (
            f"Начисленные за заказ бонусы (<b>-{claw_buyer}</b>) списаны.\n"
            if claw_buyer > 0
            else ""
        )
        try:
            await bot.send_message(
                int(order["user_id"]),
                f"↩️ <b>Заказ <code>#{code}</code> ({html.escape(order['item_title'])}) отменён.</b>\n\n"
                f"Средства возвращены: <b>{html.escape(ref_label)}</b>.\n"
                f"{claw_user_line}"
                "Вы можете оформить другой товар или написать в «💬 Поддержка».",
                parse_mode="HTML",
            )
        except Exception:
            pass
        await show_waiting_codes_queue(call)

    @router.callback_query(F.data.startswith("adm:ord_cancel_ask:"))
    async def cb_paid_order_cancel_ask(call: CallbackQuery) -> None:
        parts = (call.data or "").split(":")
        if len(parts) < 3 or not parts[2].isdigit():
            await call.answer()
            return
        order_id = int(parts[2])
        flt = parts[3] if len(parts) >= 4 else "all"
        page = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 0
        order = await db.get_order(order_id)
        if not order or order.get("status") != "paid" or order.get("order_type") != "item":
            await call.answer("Этот заказ уже отменён или не является покупкой товара", show_alert=True)
            return
        await call.answer()
        _, _, ref_label = await _calc_order_refund(order)
        code = html.escape(str(order.get("order_code") or order_id))
        await render_screen(
            call,
            f"⚠️ <b>Отмена оплаченного заказа <code>#{code}</code></b>\n\n"
            f"Товар: <b>{html.escape(str(order.get('item_title') or '—'))}</b> (×{order.get('quantity', 1)})\n"
            f"Покупатель: <b>{html.escape(str(order.get('full_name') or ''))}</b> (<code>{order['user_id']}</code>)\n\n"
            "При отмене бот автоматически <b>снимет начисленные за этот заказ бонусы</b> и уменьшит счётчик покупок.",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"↩️ Отменить + вернуть ({ref_label})"[:64],
                            callback_data=f"adm:ord_cancel_do:{order_id}:1:{flt}:{page}",
                            style=ButtonStyle.DANGER,
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="🚫 Отменить без возврата средств (только бонусы)",
                            callback_data=f"adm:ord_cancel_do:{order_id}:0:{flt}:{page}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="✖️ Назад к заказу",
                            callback_data=f"adm:plog_view:{order_id}:{flt}:{page}",
                        )
                    ],
                ]
            ),
        )

    @router.callback_query(F.data.startswith("adm:ord_cancel_do:"))
    async def cb_paid_order_cancel_do(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        if len(parts) < 4 or not parts[2].isdigit():
            await call.answer()
            return
        order_id = int(parts[2])
        with_refund = parts[3] == "1"
        flt = parts[4] if len(parts) >= 5 else "all"
        page = int(parts[5]) if len(parts) >= 6 and parts[5].isdigit() else 0

        order = await db.get_order(order_id)
        if not order or order.get("status") != "paid" or order.get("order_type") != "item":
            await call.answer("Заказ уже обработан", show_alert=True)
            return

        ref_cents, ref_bonus, ref_label = (
            await _calc_order_refund(order) if with_refund else (0, 0, "")
        )
        refunded = await db.refund_waiting_order(
            order_id,
            call.from_user.id,
            refund_usd_cents=ref_cents,
            refund_bonus_stars=ref_bonus,
            allow_delivered=True,
        )
        if not refunded:
            await call.answer("Заказ уже был отменён", show_alert=True)
            return

        if order.get("delivery_status") == "waiting_codes" and order.get("item_id"):
            item_id = int(order["item_id"])
            fulfill_res = await db.fulfill_waiting_orders_for_item(item_id)
            if fulfill_res.get("fulfilled"):
                item = await db.get_item(item_id)
                if item:
                    settings = await db.get_all_settings()
                    use_ce = settings.get("use_custom_emoji", "1") == "1"
                    await deliver_fulfilled_waiting_orders(
                        bot, item, fulfill_res["fulfilled"], db=db, use_ce=use_ce
                    )

        revoked = refunded.get("revoked_bonuses") or {}
        claw_buyer = int(revoked.get("buyer_clawback") or 0)
        msg_parts = ["Заказ отменён"]
        if with_refund and ref_label:
            msg_parts.append(f"возврат: {ref_label}")
        if claw_buyer > 0:
            msg_parts.append(f"бонусы: -{claw_buyer}")
        await call.answer(" · ".join(msg_parts)[:200], show_alert=True)
        await show_purchase_logs(call, status_filter=flt, page=page)

    # ==========================================
    # ЛОГИ ПОКУПОК (ИСТОРИЯ ЗАКАЗОВ ДЛЯ АДМИНА)
    # ==========================================

    def _format_order_amount_short(order: dict[str, Any]) -> str:
        cur = str(order.get("currency") or "")
        amt = int(order.get("amount") or 0)
        if cur == "USD_CENTS":
            return fmt_usd(amt)
        if cur == "XTR":
            return f"⭐️ {amt}"
        if cur == "BONUS":
            return f"🎁 {amt} бон."
        if cur == "RUB":
            return f"{amt} ₽"
        return f"{amt} {cur}".strip()

    async def show_purchase_logs(
        event: Message | CallbackQuery,
        status_filter: str = "all",
        page: int = 0,
    ) -> None:
        valid_filters = ("all", "paid", "pending", "refunded")
        flt = status_filter if status_filter in valid_filters else "all"
        per_page = 8
        page = max(0, int(page))

        orders, total = await db.get_orders_log(
            status_filter=flt, limit=per_page, offset=page * per_page
        )
        total_pages = max(1, (total + per_page - 1) // per_page)
        if page >= total_pages:
            page = total_pages - 1
            orders, total = await db.get_orders_log(
                status_filter=flt, limit=per_page, offset=page * per_page
            )

        summary = await db.get_purchase_log_summary()
        rev_parts: list[str] = []
        if summary["paid_usd_cents"] > 0:
            rev_parts.append(fmt_usd(summary["paid_usd_cents"]))
        if summary["paid_stars"] > 0:
            rev_parts.append(f"⭐️ {summary['paid_stars']}")
        if summary["paid_rub"] > 0:
            rev_parts.append(f"{summary['paid_rub']} ₽")
        if summary["paid_bonus"] > 0:
            rev_parts.append(f"🎁 {summary['paid_bonus']} бон.")
        rev_str = " · ".join(rev_parts) if rev_parts else "$0"

        st_icons = {
            "paid": "✅",
            "pending": "⏳",
            "refunded": "↩️",
            "rejected": "❌",
            "cancelled": "🚫",
        }
        method_labels = {
            "platega": "Platega",
            "stars": "Stars",
            "cryptobot": "CryptoBot",
            "binance_uid": "Binance UID",
            "bep20": "BEP20",
            "trc20": "TRC20",
            "balance": "Баланс",
            "bonus": "Бонусы",
            "manual": "СБП/Карта (архив)",
        }

        lines = [
            f"📜 <b>Логи покупок</b> (стр. {page + 1}/{total_pages} · всего: {total})",
            f"💰 Оплачено товаров: <b>{summary['paid_items_count']}</b> ({rev_str})",
        ]
        if summary["topups_usd_cents"] > 0:
            lines.append(
                f"💳 Пополнений баланса: <b>{fmt_usd(summary['topups_usd_cents'])}</b>"
            )
        lines.append("")

        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text=("• Все" if flt == "all" else "Все"),
                    callback_data="adm:plogs:all:0",
                    style=ButtonStyle.PRIMARY if flt == "all" else None,
                ),
                InlineKeyboardButton(
                    text=("• ✅ Оплач." if flt == "paid" else "✅ Оплач."),
                    callback_data="adm:plogs:paid:0",
                    style=ButtonStyle.SUCCESS if flt == "paid" else None,
                ),
                InlineKeyboardButton(
                    text=("• ⏳ Ожид." if flt == "pending" else "⏳ Ожид."),
                    callback_data="adm:plogs:pending:0",
                    style=ButtonStyle.PRIMARY if flt == "pending" else None,
                ),
                InlineKeyboardButton(
                    text=("• ↩️ Отм." if flt == "refunded" else "↩️ Отм."),
                    callback_data="adm:plogs:refunded:0",
                    style=ButtonStyle.DANGER if flt == "refunded" else None,
                ),
            ]
        ]

        if not orders:
            lines.append("<i>Заказов по выбранному фильтру пока нет.</i>")
        else:
            for o in orders:
                oid = int(o["id"])
                code = str(o.get("order_code") or oid)
                st = str(o.get("status") or "")
                ic = st_icons.get(st, "•")
                dt_str = (
                    o["created_at"].strftime("%d.%m %H:%M")
                    if o.get("created_at")
                    else "—"
                )
                title = html.escape(str(o.get("item_title") or "Заказ"))
                qty = max(1, int(o.get("quantity") or 1))
                qty_s = f" ×{qty}" if o.get("order_type") == "item" and qty > 1 else ""
                amt_s = _format_order_amount_short(o)
                m_lbl = method_labels.get(
                    str(o.get("payment_method") or ""),
                    str(o.get("payment_method") or "").upper(),
                )
                uname = (
                    f"@{html.escape(o['username'])}"
                    if o.get("username")
                    else f"ID <code>{o['user_id']}</code>"
                )
                lines.append(
                    f"{ic} <code>{dt_str}</code> · <code>#{html.escape(code)}</code> · "
                    f"<b>{title}</b>{qty_s}\n"
                    f"   └ {amt_s} ({m_lbl}) · {uname}"
                )
                btn_title = f"{ic} #{code} · {str(o.get('item_title') or 'Заказ')[:22]} ({amt_s})"
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=btn_title[:64],
                            callback_data=f"adm:plog_view:{oid}:{flt}:{page}",
                        )
                    ]
                )

        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️ Назад", callback_data=f"adm:plogs:{flt}:{page - 1}"
                )
            )
        nav_row.append(
            InlineKeyboardButton(
                text="🔄 Обновить", callback_data=f"adm:plogs:{flt}:{page}"
            )
        )
        if page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text="Вперёд ➡️", callback_data=f"adm:plogs:{flt}:{page + 1}"
                )
            )
        rows.append(nav_row)
        rows.append([InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")])

        await render_screen(
            event,
            "\n".join(lines)[:4096],
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data.startswith("adm:plogs:"))
    async def cb_purchase_logs(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        parts = (call.data or "").split(":")
        flt = parts[2] if len(parts) >= 3 else "all"
        page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        await call.answer()
        await show_purchase_logs(call, status_filter=flt, page=page)

    @router.callback_query(F.data.startswith("adm:plog_view:"))
    async def cb_purchase_log_view(call: CallbackQuery) -> None:
        parts = (call.data or "").split(":")
        if len(parts) < 3 or not parts[2].isdigit():
            await call.answer()
            return
        order_id = int(parts[2])
        flt = parts[3] if len(parts) >= 4 else "all"
        page = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 0

        order = await db.get_order(order_id)
        if not order:
            await call.answer("Заказ не найден", show_alert=True)
            return
        await call.answer()

        code = html.escape(str(order.get("order_code") or order_id))
        created_s = (
            order["created_at"].strftime("%d.%m.%Y %H:%M UTC")
            if order.get("created_at")
            else "—"
        )
        updated_s = (
            order["updated_at"].strftime("%d.%m.%Y %H:%M UTC")
            if order.get("updated_at")
            else "—"
        )
        uname = f"@{order['username']}" if order.get("username") else "без @username"
        amt_s = _format_order_amount_short(order)
        is_waiting_codes = (
            order.get("status") == "paid"
            and order.get("delivery_status") == "waiting_codes"
        )
        missing_cnt = 0
        if is_waiting_codes:
            res_cnt = await db.get_order_reserved_stock_count(order_id)
            missing_cnt = max(1, int(order.get("quantity") or 1) - res_cnt)

        lines = [
            f"📄 <b>Детали заказа <code>#{code}</code></b> (ID: {order_id})",
            "",
            f"• <b>Статус:</b> <code>{html.escape(str(order.get('status') or ''))}</code>",
            f"• <b>Тип:</b> {'Пополнение баланса' if order.get('order_type') == 'topup' else 'Покупка товара'}",
            f"• <b>Позиция:</b> <b>{html.escape(str(order.get('item_title') or '—'))}</b> (×{order.get('quantity', 1)})",
            f"• <b>Оплата:</b> {html.escape(str(order.get('payment_method') or '').upper())} — <b>{html.escape(amt_s)}</b>",
            f"• <b>Покупатель:</b> <b>{html.escape(str(order.get('full_name') or ''))}</b> ({html.escape(uname)}, <code>{order['user_id']}</code>)",
            f"• <b>Создан:</b> <code>{created_s}</code>",
            f"• <b>Обновлён:</b> <code>{updated_s}</code>",
        ]
        if order.get("external_invoice_id"):
            lines.append(
                f"• <b>Tx / Invoice ID:</b> <code>{html.escape(str(order['external_invoice_id'])[:80])}</code>"
            )
        if order.get("receipt_note"):
            lines.append(
                f"• <b>Примечание:</b> <i>{html.escape(str(order['receipt_note'])[:250])}</i>"
            )

        payload = (order.get("delivered_payload") or "").strip()
        if payload:
            preview = payload if len(payload) <= 500 else payload[:500] + "…"
            lines.append("")
            lines.append(f"📦 <b>Выданные коды:</b>\n<code>{html.escape(preview)}</code>")
        elif is_waiting_codes:
            lines.append("")
            lines.append(
                f"⏳ <b>Ожидает пополнения кодов (не хватает: {missing_cnt} шт.)!</b>"
            )

        kb_rows: list[list[InlineKeyboardButton]] = []
        if is_waiting_codes:
            wait_row: list[InlineKeyboardButton] = []
            if order.get("item_id"):
                wait_row.append(
                    InlineKeyboardButton(
                        text="📦 Пополнить коды",
                        callback_data=f"adm:stock_add:{int(order['item_id'])}",
                        style=ButtonStyle.SUCCESS,
                    )
                )
            wait_row.append(
                InlineKeyboardButton(
                    text="↩️ Возврат",
                    callback_data=f"adm:wait_refund_ask:{order_id}",
                    style=ButtonStyle.DANGER,
                )
            )
            kb_rows.append(wait_row)
        elif order.get("status") == "paid" and order.get("order_type") == "item":
            kb_rows.append(
                [
                    InlineKeyboardButton(
                        text="↩️ Отменить заказ / Снять бонусы",
                        callback_data=f"adm:ord_cancel_ask:{order_id}:{flt}:{page}",
                        style=ButtonStyle.DANGER,
                    )
                ]
            )
        kb_rows.append(
            [
                InlineKeyboardButton(
                    text="💬 Написать покупателю",
                    callback_data=f"adm:reply:{order['user_id']}",
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )
        kb_rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️ К логам покупок",
                    callback_data=f"adm:plogs:{flt}:{page}",
                ),
                InlineKeyboardButton(text="⚙️ Админка", callback_data="adm:menu"),
            ]
        )
        await render_screen(
            call,
            "\n".join(lines)[:4096],
            InlineKeyboardMarkup(inline_keyboard=kb_rows),
        )

    return router
