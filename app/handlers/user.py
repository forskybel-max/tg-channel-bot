import html
import logging
import re
import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.enums import ButtonStyle
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedPhoto,
    InlineQueryResultsButton,
    InputMediaPhoto,
    InputTextMessageContent,
    Message,
    TelegramObject,
)

from app.config import (
    Config,
    SUPPORT_URL,
    SUPPORT_USERNAME,
    TWOFA_SITE_URL,
)
from app.database import Database
from app.emojis import (
    category_icon_html,
    ce,
    fmt_usd,
    item_icon_html,
    plural_ru,
    strip_custom_emoji_from_markup,
)
from app.keyboards import (
    build_bonus_system_kb,
    build_cancel_kb,
    build_catalog_kb,
    build_exchange_kb,
    build_exchange_skills_kb,
    build_item_card_kb,
    build_legal_docs_row,
    build_main_menu_kb,
    build_my_items_kb,
    build_profile_kb,
    build_sub_gate_kb,
    format_item_context_label,
    format_price_badge,
    make_btn,
    split_exchange_items,
)
from app.product_types import is_stock_based, mode_of
from app.services.delivery import deliver_item_content
from app.services.share_card import (
    SHARE_CARD_CAPTION,
    build_card_reply_markup,
    build_share_card_webapp_url,
)
from app.services.payment_gateways import (
    calculate_order_pricing,
    format_rub,
    format_usd_with_rub,
    get_max_tx_rub,
    parse_bulk_discounts,
    rub_for_usd_cents,
)
from app.services.subscription import check_user_subscription
from app.validators import (
    decode_delivered_payload,
    parse_nonneg_int,
    parse_pos_int,
)

logger = logging.getLogger(__name__)

SUB_GATE_TEXT = (
    '<tg-emoji emoji-id="5296369303661067030">🔒</tg-emoji> '
    "<b>Доступ к боту открыт только для подписчиков канала!</b>\n\n"
    "Чтобы открывать бесплатные гайды, пользоваться каталогом и получать бонусы, "
    'подпишитесь на наш канал и нажмите кнопку проверки ниже <tg-emoji emoji-id="5406745015365943482">⬇️</tg-emoji>'
)


def _format_sub_gate_text(settings: dict[str, str]) -> str:
    vcode = (settings.get("verification_code") or "").strip()
    if vcode:
        return f"{SUB_GATE_TEXT}\n\n<code>{html.escape(vcode)}</code>"
    return SUB_GATE_TEXT


class UserStates(StatesGroup):
    waiting_support_msg = State()
    search = State()


def _parse_ref_id(payload: str) -> int | None:
    for prefix in ("ny_ref_", "ref_"):
        if payload.startswith(prefix):
            raw = payload[len(prefix) :].strip()
            return parse_pos_int(raw, max_val=10**18)
    return None


def _is_ny_deeplink(payload: str) -> bool:
    p = (payload or "").strip()
    return p in ("ny", "exchange", "event") or p.startswith("ny_ref_")


def _build_progress_bar(current: int, target: int) -> tuple[str, int]:
    if target <= 0:
        target = 100
    pct = min(100, int((current / target) * 100))
    filled = min(10, round((pct / 100) * 10))
    bar = "■" * filled + "□" * (10 - filled)
    return bar, pct


async def notify_referrer_if_needed(bot: Bot, db: Database, user_id: int) -> None:
    """Начисляет бонус рефереру после подписки друга и отправляет уведомление (Скрин 5 — исправлено!)."""
    reward = await db.process_referral_join(user_id)
    if not reward:
        return

    settings = await db.get_all_settings()
    use_ce = settings.get("use_custom_emoji", "1") == "1"

    uname = reward.get("friend_username")
    if uname:
        friend_label = f"@{html.escape(uname)}"
    else:
        fname = html.escape(reward.get("friend_name") or f"ID {reward['friend_id']}")
        friend_label = f"<b>{fname}</b>"

    bonus = reward["bonus"]
    b_word = plural_ru(
        bonus, ("бонус начислен", "бонуса начислено", "бонусов начислено")
    )
    msg_text = (
        f"{ce('rocket', use_ce)} <b>Приглашение успешно!</b>\n\n"
        f"{ce('check_box', use_ce)} Твой друг {friend_label} присоединился к боту\n\n"
        f"{ce('star', use_ce)} <b>+{bonus} {b_word}</b>"
    )
    try:
        await bot.send_message(
            chat_id=reward["referrer_id"],
            text=msg_text,
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.debug(
            "Не удалось отправить пуш рефереру %s: %s", reward["referrer_id"], exc
        )


class SubscriptionGateMiddleware(BaseMiddleware):
    """Глобальная проверка подписки на канал перед любым взаимодействием с ботом."""

    def __init__(self, config: Config, db: Database):
        self.config = config
        self.db = db
        self._seen_users_ts: dict[int, float] = {}

    async def _touch_user(
        self, user_id: int, username: str, full_name: str, payload: str = ""
    ) -> None:
        now = time.monotonic()
        last_ts = self._seen_users_ts.get(user_id)
        ref_id = _parse_ref_id(payload)
        if payload or ref_id or last_ts is None or (now - last_ts) > 600.0:
            await self.db.upsert_user(
                user_id=user_id,
                username=username,
                full_name=full_name,
                source_param=payload,
                referrer_id=ref_id,
            )
            if len(self._seen_users_ts) > 10000:
                self._seen_users_ts.clear()
            self._seen_users_ts[user_id] = now

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        bot: Bot | None = data.get("bot")
        if bot is None:
            return await handler(event, data)

        if isinstance(event, Message):
            if event.successful_payment:
                return await handler(event, data)

            user = event.from_user
            if not user:
                return await handler(event, data)

            payload = ""
            if event.text and event.text.startswith("/start"):
                parts = event.text.split(maxsplit=1)
                if len(parts) > 1:
                    payload = parts[1].strip()

            await self._touch_user(
                user_id=user.id,
                username=user.username or "",
                full_name=user.full_name or "",
                payload=payload,
            )

            if user.id not in self.config.admin_ids:
                is_sub, ch_url = await check_user_subscription(
                    bot, self.db, user.id, self.config.admin_ids
                )
                if not is_sub:
                    settings = await self.db.get_all_settings()
                    use_ce = settings.get("use_custom_emoji", "1") == "1"
                    if payload.startswith("item_") and len(payload) < 32:
                        retry_target = payload
                    elif _is_ny_deeplink(payload):
                        retry_target = "ny"
                    else:
                        retry_target = "home"
                    await render_screen(
                        event,
                        _format_sub_gate_text(settings),
                        build_sub_gate_kb(
                            ch_url, f"sub:check:{retry_target}", use_ce=use_ce
                        ),
                    )
                    return None

            await notify_referrer_if_needed(bot, self.db, user.id)
            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            user = event.from_user
            await self._touch_user(
                user_id=user.id,
                username=user.username or "",
                full_name=user.full_name or "",
            )

            cb_data = event.data or ""
            if (
                user.id in self.config.admin_ids
                or cb_data.startswith("sub:check:")
                or cb_data.startswith("pay:check:")
            ):
                return await handler(event, data)

            is_sub, ch_url = await check_user_subscription(
                bot, self.db, user.id, self.config.admin_ids
            )
            if not is_sub:
                await event.answer(
                    "Для работы с ботом необходимо подписаться на канал!",
                    show_alert=True,
                )
                settings = await self.db.get_all_settings()
                use_ce = settings.get("use_custom_emoji", "1") == "1"
                retry_target = "home"
                if cb_data.startswith(("item:view:", "item:claim:")):
                    cb_parts = cb_data.split(":")
                    raw_id = cb_parts[2] if len(cb_parts) >= 3 else ""
                    if raw_id.isdigit():
                        retry_target = f"item_{raw_id}"
                elif cb_data.startswith("nav:exchange"):
                    retry_target = "ny"

                await render_screen(
                    event,
                    _format_sub_gate_text(settings),
                    build_sub_gate_kb(
                        ch_url, f"sub:check:{retry_target}", use_ce=use_ce
                    ),
                )
                return None

            await notify_referrer_if_needed(bot, self.db, user.id)
            return await handler(event, data)

        return await handler(event, data)


_HTML_TAG_RE = re.compile(r"<[^>]+>")


def html_visible_utf16_len(html_text: str) -> int:
    """Длина видимого текста в UTF-16 code units после удаления HTML-тегов (лимит Telegram: 1024 для caption, 4096 для text)."""
    plain = html.unescape(_HTML_TAG_RE.sub("", html_text or ""))
    return len(plain.encode("utf-16-le")) // 2


def _truncate_plain_utf16(plain: str, limit: int = 4096) -> str:
    """Усекает plain-текст строго по UTF-16 code units (корректно с эмодзи) до последующего html.escape."""
    encoded = plain.encode("utf-16-le")
    max_bytes = limit * 2
    if len(encoded) <= max_bytes:
        return plain
    sliced = encoded[:max_bytes]
    # Не режем суррогатную пару пополам
    return sliced.decode("utf-16-le", errors="ignore")


async def render_screen(
    event: Message | CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    photo_id: str = "",
) -> Message | None:
    """Плавная отрисовка экрана с автоматическим фоллбэком кастомных эмодзи."""
    photo_id = (photo_id or "").strip()
    can_fit_caption = bool(photo_id) and html_visible_utf16_len(text) <= 1024
    if html_visible_utf16_len(text) <= 4096:
        safe_text = text
    else:
        plain = html.unescape(_HTML_TAG_RE.sub("", text))
        safe_text = html.escape(_truncate_plain_utf16(plain, 4090) + "…")

    async def _send_new(msg_target: Message, markup: InlineKeyboardMarkup) -> Message:
        if can_fit_caption:
            try:
                return await msg_target.answer_photo(
                    photo=photo_id,
                    caption=text,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
            except TelegramBadRequest as exc:
                if "CUSTOM_EMOJI" in str(exc).upper():
                    fallback_kb = strip_custom_emoji_from_markup(markup)
                    return await msg_target.answer_photo(
                        photo=photo_id,
                        caption=text,
                        parse_mode="HTML",
                        reply_markup=fallback_kb,
                    )

        try:
            return await msg_target.answer(
                text=safe_text,
                parse_mode="HTML",
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        except TelegramBadRequest as exc:
            fallback_kb = strip_custom_emoji_from_markup(markup)
            if "CUSTOM_EMOJI" in str(exc).upper():
                return await msg_target.answer(
                    text=safe_text,
                    parse_mode="HTML",
                    reply_markup=fallback_kb,
                    disable_web_page_preview=True,
                )
            return await msg_target.answer(
                text=safe_text,
                reply_markup=fallback_kb,
                disable_web_page_preview=True,
            )

    if isinstance(event, Message):
        return await _send_new(event, reply_markup)

    msg = event.message
    if msg is None:
        return None

    has_current_photo = bool(msg.photo)

    try:
        if can_fit_caption and has_current_photo:
            edited = await msg.edit_media(
                media=InputMediaPhoto(
                    media=photo_id, caption=text, parse_mode="HTML"
                ),
                reply_markup=reply_markup,
            )
            return edited if isinstance(edited, Message) else msg
        if not can_fit_caption and not has_current_photo and msg.text is not None:
            edited = await msg.edit_text(
                text=safe_text,
                parse_mode="HTML",
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return edited if isinstance(edited, Message) else msg
    except TelegramBadRequest as exc:
        err_up = str(exc).upper()
        if "MESSAGE IS NOT MODIFIED" in err_up:
            return msg
        if "CUSTOM_EMOJI" in err_up:
            fallback_kb = strip_custom_emoji_from_markup(reply_markup)
            try:
                if can_fit_caption and has_current_photo:
                    edited = await msg.edit_media(
                        media=InputMediaPhoto(
                            media=photo_id, caption=text, parse_mode="HTML"
                        ),
                        reply_markup=fallback_kb,
                    )
                    return edited if isinstance(edited, Message) else msg
                if not can_fit_caption and not has_current_photo and msg.text is not None:
                    edited = await msg.edit_text(
                        text=safe_text,
                        parse_mode="HTML",
                        reply_markup=fallback_kb,
                        disable_web_page_preview=True,
                    )
                    return edited if isinstance(edited, Message) else msg
            except TelegramBadRequest:
                pass

    try:
        await msg.delete()
    except TelegramBadRequest:
        pass

    return await _send_new(msg, reply_markup)


def format_item_card_text(
    item: dict[str, Any],
    settings: dict[str, str],
    has_access: bool,
    user_bonus: int = 0,
) -> str:
    """Аккуратная карточка товара/гайда в стиле Скрина 8 с единой золотой звездой."""
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    star_ic = ce("star", use_ce)
    icon = item_icon_html(item, use_ce=use_ce)
    title = html.escape(item.get("title", "Материал"))
    desc = (item.get("description") or "").strip()
    instr = (item.get("instruction_text") or "").strip()
    mode = mode_of(item)
    stock_based = is_stock_based(item)
    is_account = mode == "accounts"
    stock_cnt = int(item.get("stock_count") or 0)

    parts = [f"{icon} <b>{title}</b>"]
    if desc:
        parts.append(desc)

    if instr and len(instr) <= 450:
        parts.append(
            f"<blockquote>{ce('key', use_ce)} <b>КАК ПРОИСХОДИТ ПОДКЛЮЧЕНИЕ?</b>\n{instr}</blockquote>"
        )

    parts.append("─" * 20)

    if not stock_based and has_access:
        parts.append(f"{ce('check_box', use_ce)} <b>Доступ открыт</b>")
    elif not item.get("is_paid") and int(item.get("price_bonus_stars") or 0) <= 0:
        parts.append(f"{ce('free', use_ce)} <b>Доступно бесплатно</b>")
    else:
        pricing = calculate_order_pricing(item, 1, settings)
        usd_cents = int(item.get("price_usd_cents") or 0)
        stars_price = int(item.get("price_stars") or 0)
        rub_price = pricing["unit_rub"]
        bonus_price = int(item.get("price_bonus_stars") or 0)

        price_lines: list[str] = []
        if rub_price > 0 and usd_cents > 0:
            price_lines.append(
                f"{ce('dollar', use_ce)} <b>Стоимость: {format_rub(rub_price)} ({fmt_usd(usd_cents)})</b>"
            )
        elif rub_price > 0:
            price_lines.append(
                f"{ce('dollar', use_ce)} <b>Стоимость: {format_rub(rub_price)}</b>"
            )
        elif usd_cents > 0:
            price_lines.append(
                f"{ce('dollar', use_ce)} <b>Стоимость: {fmt_usd(usd_cents)}</b>"
            )
        elif stars_price > 0:
            price_lines.append(f"{star_ic} <b>Стоимость: {stars_price} Stars</b>")

        if bonus_price > 0:
            b_word = plural_ru(bonus_price, ("бонус", "бонуса", "бонусов"))
            price_lines.append(f"{star_ic} <b>За бонусы: {bonus_price} {b_word}</b>")
            u_word = plural_ru(user_bonus, ("бонус", "бонуса", "бонусов"))
            price_lines.append(f"{ce('coin', use_ce)} <b>Ваши бонусы: {user_bonus} {u_word}</b>")

        if not price_lines:
            price_lines.append("⏳ <b>Скоро в продаже</b>")

        parts.append("\n".join(price_lines))

        discounts = parse_bulk_discounts(item.get("bulk_discounts_json") or "[]")
        if stock_based and discounts:
            d_lines = [f"{ce('tag', use_ce)} <b>СКИДКИ ПРИ ОПТОВОЙ ПОКУПКЕ:</b>"]
            for d in discounts:
                d_rub = rub_for_usd_cents(d["price_cents"], settings)
                d_lines.append(
                    f"• Купите {d['min_qty']}+ → <b>{format_rub(d_rub)}</b> ({fmt_usd(d['price_cents'])}) каждый"
                )
            parts.append("\n".join(d_lines))

        if item.get("is_paid") or stock_based:
            footer_lines: list[str] = []
            if stock_based and stock_cnt > 0:
                footer_lines.append(
                    f"📦 <b>В наличии: {stock_cnt} шт.</b> · выдача сразу после оплаты"
                )
            activation_url = (item.get("activation_url") or "").strip()
            if activation_url and activation_url.startswith(("http://", "https://")):
                footer_lines.append(
                    f'🌐 Активация: <a href="{html.escape(activation_url, quote=True)}">{html.escape(activation_url)}</a>'
                )
            guide_url = (item.get("guide_url") or "").strip()
            if guide_url and guide_url.startswith(("http://", "https://")):
                footer_lines.append(
                    f'📖 Гайд по активации: <a href="{html.escape(guide_url, quote=True)}">инструкция</a>'
                )
            if is_account:
                footer_lines.append(
                    f'🔐 Вход по 2FA: <a href="{TWOFA_SITE_URL}">2fa.fun</a>'
                )
            if footer_lines:
                parts.append("\n".join(footer_lines))
            parts.append(
                f"<blockquote>‼️ <b>НЕ НАШЛИ ПОДХОДЯЩИЙ СПОСОБ ОПЛАТЫ?</b>\n"
                f'Напишите в поддержку <a href="{SUPPORT_URL}">{SUPPORT_USERNAME}</a> — подберём удобный вариант!</blockquote>'
            )

    return "\n\n".join(parts)


def setup_user_router(config: Config, db: Database) -> Router:
    router = Router(name="user")
    sub_mw = SubscriptionGateMiddleware(config=config, db=db)
    router.message.middleware(sub_mw)
    router.callback_query.middleware(sub_mw)
    cached_bot_username = ""
    cached_inline_enabled = False
    cached_bot_info_ts = 0.0

    async def get_bot_info(bot: Bot) -> tuple[str, bool]:
        nonlocal cached_bot_username, cached_inline_enabled, cached_bot_info_ts
        now = time.monotonic()
        if not cached_bot_username or (now - cached_bot_info_ts) > 300.0:
            me = await bot.get_me()
            cached_bot_username = me.username or ""
            cached_inline_enabled = bool(getattr(me, "supports_inline_queries", False))
            cached_bot_info_ts = now
        return cached_bot_username, cached_inline_enabled

    async def get_bot_username(bot: Bot) -> str:
        uname, _ = await get_bot_info(bot)
        return uname

    async def show_home(event: Message | CallbackQuery, user_id: int) -> None:
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        show_paid = settings.get("show_paid_section", "1") == "1"
        channel_url = settings.get("channel_url", "").strip()
        welcome_text = (
            settings.get("welcome_text", "").strip()
            or "<b>Добро пожаловать в НейроАдмин!</b>"
        )
        if "o/ " in welcome_text:
            welcome_text = welcome_text.replace("o/ ", "", 1)
        if not welcome_text.startswith("<tg-emoji"):
            welcome_text = f"{ce('sparkle', use_ce)} {welcome_text}"
        welcome_photo = settings.get("welcome_photo_id", "").strip()

        if settings.get("show_profile_in_home", "1") == "1":
            u = await db.get_user(user_id)
            bonus_stars = int(u["bonus_stars"]) if u else 0
            bal_cents = int(u["balance_cents"]) if u else 0
            profile_block = (
                f"{ce('id_card', use_ce)} <b>Telegram ID:</b> <code>{user_id}</code>\n"
                f"{ce('money_bag', use_ce)} <b>Баланс:</b> {format_usd_with_rub(bal_cents, settings)}\n"
                f"{ce('star', use_ce)} <b>Бонусы:</b> {bonus_stars}\n\n"
                f"<b>Выберите раздел ниже</b> {ce('arrow_down', use_ce)}"
            )
            full_text = f"{welcome_text}\n\n{profile_block}"
        else:
            full_text = (
                f"{welcome_text}\n\n"
                f"<b>Выберите раздел ниже</b> {ce('arrow_down', use_ce)}"
            )

        vcode = (settings.get("verification_code") or "").strip()
        if vcode:
            full_text = f"{full_text}\n\n<code>{html.escape(vcode)}</code>"

        kb = build_main_menu_kb(
            show_paid_section=show_paid,
            is_admin=user_id in config.admin_ids,
            channel_url=channel_url,
            use_ce=use_ce,
        )
        await render_screen(event, full_text, kb, photo_id=welcome_photo)

    async def show_item_card(
        event: Message | CallbackQuery,
        bot: Bot,
        user_id: int,
        item: dict[str, Any],
        back_override: str = "",
    ) -> None:
        settings = await db.get_all_settings()
        has_access = await db.has_access(user_id, item["id"])
        u = await db.get_user(user_id)
        user_bonus = int(u["bonus_stars"]) if u else 0
        bot_uname = await get_bot_username(bot) if user_id in config.admin_ids else ""

        if back_override:
            back_cb = back_override
        elif item.get("category_id"):
            sec = "shop" if item.get("is_paid") else "guides"
            back_cb = f"cat:{sec}:{item['category_id']}:0"
        else:
            back_cb = "nav:shop" if item.get("is_paid") else "nav:guides"

        card_text = format_item_card_text(
            item, settings, has_access, user_bonus=user_bonus
        )
        kb = build_item_card_kb(
            item=item,
            has_access=has_access,
            settings=settings,
            back_callback=back_cb,
            is_admin=user_id in config.admin_ids,
            bot_username=bot_uname,
        )
        await render_screen(
            event,
            card_text,
            kb,
            photo_id=item.get("cover_photo_id", ""),
        )

    async def handle_item_deeplink(
        event: Message | CallbackQuery,
        bot: Bot,
        user_id: int,
        chat_id: int,
        item_id: int,
    ) -> bool:
        item = await db.get_item(item_id)
        if not item or (not item.get("is_active") and user_id not in config.admin_ids):
            return False

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"

        if not item.get("is_paid") and int(item.get("price_bonus_stars") or 0) <= 0:
            await db.grant_access(user_id, item["id"], access_type="free")
            await deliver_item_content(bot, chat_id, item, use_ce=use_ce)
            return True

        await show_item_card(event, bot, user_id, item)
        return True

    @router.callback_query(F.data.startswith("sub:check:"))
    async def cb_sub_check(
        call: CallbackQuery, state: FSMContext, bot: Bot
    ) -> None:
        is_sub, _ = await check_user_subscription(
            bot, db, call.from_user.id, config.admin_ids, force_refresh=True
        )
        if not is_sub:
            await call.answer(
                "❌ Подписка пока не найдена! Подпишитесь на канал и нажмите кнопку ещё раз.",
                show_alert=True,
            )
            return

        await state.clear()
        await call.answer("✅ Подписка подтверждена! Добро пожаловать!")
        await notify_referrer_if_needed(bot, db, call.from_user.id)

        parts = (call.data or "").split(":", maxsplit=2)
        target = parts[2] if len(parts) == 3 else "home"

        if target == "ny":
            await show_exchange(call, call.from_user.id)
            return

        if target.startswith("item_") and call.message:
            raw_id = target[len("item_") :]
            parsed_iid = parse_pos_int(raw_id)
            if parsed_iid is not None:
                try:
                    await call.message.delete()
                except TelegramBadRequest:
                    pass
                handled = await handle_item_deeplink(
                    call, bot, call.from_user.id, call.message.chat.id, parsed_iid
                )
                if handled:
                    return

        await show_home(call, call.from_user.id)

    @router.message(CommandStart())
    async def cmd_start(
        message: Message, command: CommandObject, state: FSMContext, bot: Bot
    ) -> None:
        await state.clear()
        user = message.from_user
        if not user:
            return

        payload = (command.args or "").strip()
        if payload.startswith("item_"):
            raw_id = payload[len("item_") :]
            parsed_iid = parse_pos_int(raw_id)
            if parsed_iid is not None:
                handled = await handle_item_deeplink(
                    message, bot, user.id, message.chat.id, parsed_iid
                )
                if handled:
                    return
            await message.answer(
                "⚠️ <b>Этот материал больше недоступен или был удалён.</b>\n"
                "Откройте актуальные позиции в каталоге ниже 👇",
                parse_mode="HTML",
            )
        if _is_ny_deeplink(payload):
            await show_exchange(message, user.id)
            return

        await show_home(message, user.id)

    @router.callback_query(F.data == "nav:home")
    async def cb_home(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_home(call, call.from_user.id)

    @router.callback_query(F.data == "noop")
    async def cb_noop(call: CallbackQuery) -> None:
        await call.answer()

    @router.callback_query(F.data.in_({"nav:guides", "nav:shop"}))
    async def cb_catalog_root(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        section = "shop" if call.data == "nav:shop" else "guides"
        is_paid = section == "shop"

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        categories = await db.get_categories(
            section=section,
            only_with_active_items=True,
            include_hidden=False,
        )
        uncat_items = await db.get_catalog_items(
            is_paid=is_paid, uncategorized_only=True
        )
        banner_key = "catalog_photo_id" if section == "shop" else "guides_photo_id"
        banner_photo = settings.get(banner_key, "").strip()

        if section == "guides":
            header = f"{ce('grad_cap', use_ce)} <b>Бесплатные гайды и база знаний</b>"
            sub_line = "Выберите нужный раздел или гайд из списка ниже"
            empty_hint = (
                "Здесь пока нет опубликованных гайдов. Скоро добавим свежие материалы!"
            )
        else:
            header = f"{ce('cart', use_ce)} <b>Каталог</b>"
            sub_line = "Выберите из списка то, что вам нужно"
            empty_hint = "В каталоге пока пусто. Загляните чуть позже!"

        if not categories and not uncat_items:
            text = f"{header}\n\n<i>{empty_hint}</i>"
        else:
            text = f"{header}\n<i>{sub_line}</i> {ce('arrow_down', use_ce)}"

        kb = build_catalog_kb(
            section=section,
            categories=categories,
            items=uncat_items,
            settings=settings,
            in_category=False,
            show_search=(section == "shop"),
        )
        await render_screen(call, text, kb, photo_id=banner_photo)

    @router.callback_query(F.data.startswith("cat:"))
    async def cb_category_view(call: CallbackQuery) -> None:
        parts = (call.data or "").split(":")
        cat_id = parse_pos_int(parts[2]) if len(parts) in (3, 4) else None
        if cat_id is None:
            await call.answer()
            return
        section = parts[1]
        page = (parse_nonneg_int(parts[3]) if len(parts) == 4 else None) or 0
        is_paid = section == "shop"

        category = await db.get_category(cat_id)
        if not category or (
            not category.get("is_active", True)
            and call.from_user.id not in config.admin_ids
        ):
            await call.answer("Раздел не найден", show_alert=True)
            return
        await call.answer()

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        all_items = await db.get_catalog_items(is_paid=is_paid, category_id=cat_id)
        per_page = 10
        total_pages = max(1, (len(all_items) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        page_items = all_items[page * per_page : (page + 1) * per_page]

        icon = category_icon_html(category, use_ce=use_ce)
        text = (
            f"{icon} <b>{html.escape(category['title'])}</b>\n\n"
            f"Выберите нужную позицию {ce('arrow_down', use_ce)}"
        )
        if not all_items:
            text = f"{icon} <b>{html.escape(category['title'])}</b>\n\n<i>В этой категории пока пусто.</i>"

        kb = build_catalog_kb(
            section=section,
            categories=[],
            items=page_items,
            settings=settings,
            in_category=True,
            page=page,
            total_pages=total_pages,
            page_cb_prefix=f"cat:{section}:{cat_id}",
        )
        cat_banner = str(category.get("banner_photo_id") or "").strip()
        await render_screen(call, text, kb, photo_id=cat_banner)

    @router.callback_query(F.data == "search:start")
    async def cb_search_start(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(UserStates.search)
        await render_screen(
            call,
            "🔎 <b>Поиск по каталогу</b>\n\nВведите название товара (минимум 2 символа):",
            build_cancel_kb("nav:shop"),
        )

    @router.message(UserStates.search)
    async def process_search_query(message: Message, state: FSMContext) -> None:
        query = (message.text or "").strip()
        if len(query) < 2:
            await message.answer(
                "Введите минимум 2 символа для поиска:",
                reply_markup=build_cancel_kb("nav:shop"),
            )
            return
        await state.clear()
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        items = await db.search_catalog_items(query, limit=20)
        if not items:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        make_btn(
                            text="Искать снова",
                            emoji_key="search",
                            fallback_prefix="🔎",
                            use_ce=use_ce,
                            callback_data="search:start",
                        )
                    ],
                    [
                        make_btn(
                            text="В каталог",
                            emoji_key="back",
                            fallback_prefix="↩",
                            use_ce=use_ce,
                            callback_data="nav:shop",
                        ),
                        make_btn(
                            text="Меню",
                            emoji_key="home",
                            fallback_prefix="🏠",
                            use_ce=use_ce,
                            callback_data="nav:home",
                        ),
                    ],
                ]
            )
            await render_screen(
                message,
                f"🔎 <b>Поиск: «{html.escape(query)}»</b>\n\n<i>Ничего не найдено.</i>",
                kb,
            )
            return
        kb = build_catalog_kb(
            section="shop",
            categories=[],
            items=items,
            settings=settings,
            in_category=True,
            show_search=True,
        )
        await render_screen(
            message,
            f"🔎 <b>Результаты поиска «{html.escape(query)}» ({len(items)})</b>",
            kb,
        )

    @router.callback_query(F.data == "nav:profile")
    async def cb_profile(call: CallbackQuery, bot: Bot) -> None:
        await call.answer()
        uid = call.from_user.id
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        u = await db.get_user(uid)
        owned = await db.get_user_items(uid)
        bot_uname = await get_bot_username(bot)
        ref_link = f"https://t.me/{bot_uname}?start=ny_ref_{uid}"

        bal_cents = int(u["balance_cents"]) if u else 0
        bonus_stars = int(u["bonus_stars"]) if u else 0
        refs_cnt = int(u["referrals_count"]) if u else 0
        orders_cnt = int(u["paid_orders_count"]) if u else 0
        uname_str = f"@{call.from_user.username}" if call.from_user.username else "—"

        text = (
            f"{ce('shield', use_ce)} <b>Личный профиль</b>\n\n"
            f"{ce('id_card', use_ce)} <b>Telegram ID:</b> <code>{uid}</code>\n"
            f"{ce('user', use_ce)} <b>Username:</b> {html.escape(uname_str)}\n"
            f"{ce('money_bag', use_ce)} <b>Баланс:</b> {format_usd_with_rub(bal_cents, settings)}\n"
            f"{ce('star', use_ce)} <b>Бонусы:</b> {bonus_stars}\n"
            f"{ce('users', use_ce)} <b>Приглашено друзей:</b> {refs_cnt}\n"
            f"{ce('receipt', use_ce)} <b>Покупок / материалов:</b> {orders_cnt} / {len(owned)}\n\n"
            f"{ce('link', use_ce)} <b>Твоя ссылка:</b>\n{ref_link}"
        )
        profile_banner = settings.get("profile_photo_id", "").strip()
        await render_screen(
            call,
            text,
            build_profile_kb(
                use_ce=use_ce,
                enable_balance=(settings.get("enable_balance", "1") == "1"),
            ),
            photo_id=profile_banner,
        )

    @router.callback_query(F.data == "nav:bonuses")
    async def cb_bonuses(call: CallbackQuery, bot: Bot) -> None:
        await call.answer()
        uid = call.from_user.id
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        u = await db.get_user(uid)
        bot_uname, inline_enabled = await get_bot_info(bot)
        ref_link = f"https://t.me/{bot_uname}?start=ny_ref_{uid}"

        bonus_stars = int(u["bonus_stars"]) if u else 0
        refs_cnt = int(u["referrals_count"]) if u else 0

        r_join = settings.get("ref_join_bonus", "1")
        r_first = settings.get("ref_first_buy_bonus", "10")
        r_rep = settings.get("ref_repeat_buy_bonus", "2")
        s_first = settings.get("self_first_buy_bonus", "5")
        s_rep = settings.get("self_repeat_buy_bonus", "2")
        banner_id = settings.get("bonus_banner_photo_id", "").strip()

        star_ic = ce("star", use_ce)
        b_word = plural_ru(bonus_stars, ("бонус", "бонуса", "бонусов"))
        text = (
            f"{ce('gift', use_ce)} <b>Пригласить друзей</b>\n\n"
            "За каждого друга, который впервые перейдёт по твоей ссылке и подпишется на канал, "
            f"ты получишь <b>+{r_join}</b> {star_ic}.\n\n"
            f"{ce('sparkle', use_ce)} <b>Бонусы за покупки подписок (кроме скиллов):</b>\n"
            f"<b>›</b> Твоя 1-я покупка — <b>+{s_first}</b> {star_ic} (далее <b>+{s_rep}</b> {star_ic})\n"
            f"<b>›</b> 1-я покупка друга — <b>+{r_first}</b> {star_ic} (далее <b>+{r_rep}</b> {star_ic})\n\n"
            f"{ce('link', use_ce)} <b>Твоя ссылка:</b>\n"
            f"{ref_link}\n"
            f"{'─' * 22}\n"
            f"{ce('users', use_ce)} <b>Подтверждено друзей: {refs_cnt}</b>\n"
            f"{star_ic} <b>Твой баланс: {bonus_stars} {b_word}</b>"
        )
        share_webapp_url = build_share_card_webapp_url(
            config.public_web_url, config.bot_token, uid
        )
        await render_screen(
            call,
            text,
            build_bonus_system_kb(
                ref_link=ref_link,
                use_ce=use_ce,
                inline_enabled=inline_enabled,
                share_webapp_url=share_webapp_url,
            ),
            photo_id=banner_id,
        )

    async def show_exchange(event: Message | CallbackQuery, uid: int) -> None:
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        u = await db.get_user(uid)
        bonus_stars = int(u["bonus_stars"]) if u else 0
        items = await db.get_bonus_exchange_items()
        sub_items, skill_items = split_exchange_items(items)
        r_join = settings.get("ref_join_bonus", "1")

        star_ic = ce("star", use_ce)
        if items:
            reward_lines = [f"{ce('gift', use_ce)} <b>ПОДАРКИ РАЗДАЧИ:</b>"]
            all_costs: list[int] = [int(it.get("price_bonus_stars") or 0) for it in items]
            for it in sub_items[:6]:
                c = int(it.get("price_bonus_stars") or 0)
                reward_lines.append(
                    f"<b>›</b> <b>{c}</b> {star_ic} — <b>{html.escape(str(it.get('title') or ''))}</b>"
                )
            if skill_items:
                sk_costs = [int(it.get("price_bonus_stars") or 0) for it in skill_items]
                min_sk, max_sk = min(sk_costs), max(sk_costs)
                range_str = f"{min_sk}–{max_sk}" if min_sk != max_sk else str(min_sk)
                reward_lines.append(
                    f"<b>›</b> <b>{range_str}</b> {star_ic} — <i>ИИ-скиллы ({len(skill_items)} шт. в папке ниже)</i>"
                )
            quote_block = "<blockquote>" + "\n".join(reward_lines) + "</blockquote>"
            higher_costs = [c for c in all_costs if c > bonus_stars]
            target_cost = min(higher_costs) if higher_costs else max(all_costs)
        else:
            quote_block = (
                f"<blockquote>{ce('gift', use_ce)} <b>ПОДАРКИ РАЗДАЧИ:</b>\n"
                f"<b>›</b> <i>Скоро здесь появятся награды за бонусы!</i></blockquote>"
            )
            target_cost = 100

        bar_str, pct = _build_progress_bar(bonus_stars, target_cost)

        text = (
            f"{ce('gift', use_ce)} <b>Новогодняя раздача подарков</b>\n\n"
            "Приглашай друзей, копи бонусы и сразу меняй их на ИИ-подписки и скиллы — без рандома и ожидания итогов!\n\n"
            f"{quote_block}\n\n"
            f"{ce('users', use_ce)} <b>Как копить:</b> по <b>+{r_join}</b> {star_ic} за друга и кэшбэк за покупки\n"
            f"{'─' * 22}\n"
            f"{star_ic} <b>Твой баланс: {bonus_stars} / {target_cost} бонусов</b>\n"
            f"<code>{bar_str}</code> {pct}%"
        )

        exchange_banner = settings.get("exchange_photo_id", "").strip()
        await render_screen(
            event,
            text,
            build_exchange_kb(items=items, user_bonus=bonus_stars, use_ce=use_ce),
            photo_id=exchange_banner,
        )

    @router.callback_query(F.data == "nav:exchange")
    async def cb_exchange(call: CallbackQuery) -> None:
        await call.answer()
        await show_exchange(call, call.from_user.id)

    @router.callback_query(F.data == "nav:exchange:skills")
    async def cb_exchange_skills(call: CallbackQuery) -> None:
        await call.answer()
        uid = call.from_user.id
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        u = await db.get_user(uid)
        bonus_stars = int(u["bonus_stars"]) if u else 0
        items = await db.get_bonus_exchange_items()
        _, skill_items = split_exchange_items(items)

        star_ic = ce("star", use_ce)
        b_word = plural_ru(bonus_stars, ("бонус", "бонуса", "бонусов"))
        text = (
            f"{ce('skill_cat', use_ce)} <b>ИИ-Скиллы за бонусы</b>\n\n"
            "Закрытые материалы и готовые пайплайны по монтажу, 3D и анимации — "
            "отличный быстрый подарок уже за первых 2–5 друзей!\n\n"
            f"{star_ic} <b>Твой баланс: {bonus_stars} {b_word}</b>\n"
            f"Выберите скилл ниже {ce('arrow_down', use_ce)}"
        )
        skills_cat = None
        for cat in await db.get_categories(
            section="shop", only_with_active_items=False, include_hidden=True
        ):
            if str(cat.get("title") or "").strip().lower() == "скиллы":
                skills_cat = cat
                break
        banner = (
            str((skills_cat or {}).get("banner_photo_id") or "").strip()
            or settings.get("exchange_photo_id", "").strip()
        )
        await render_screen(
            call,
            text,
            build_exchange_skills_kb(skill_items=skill_items, use_ce=use_ce),
            photo_id=banner,
        )

    @router.callback_query(F.data == "nav:bonus_history")
    async def cb_bonus_history(call: CallbackQuery) -> None:
        await call.answer()
        uid = call.from_user.id
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        txs = await db.get_user_bonus_history(uid, limit=15)

        reason_labels = {
            "ref_join": "Приглашение друга",
            "ref_first_buy": "1-я покупка друга",
            "ref_repeat_buy": "Покупка друга",
            "self_first_buy": "Кэшбэк за 1-ю покупку",
            "self_repeat_buy": "Кэшбэк за покупку",
            "spend_bonus": "Обмен бонусов на товар",
            "order_refund": "Возврат за отменённый заказ",
            "order_cancel_clawback": "Отмена кэшбэка (возврат заказа)",
            "ref_cancel_clawback": "Отмена реф. бонуса (возврат заказа)",
            "admin_adjust": "Начисление администратором",
        }

        if not txs:
            body = "<i>У вас пока нет операций по бонусному балансу.</i>"
        else:
            lines = []
            for tx in txs:
                amt = int(tx["amount"])
                sign = f"+{amt}" if amt > 0 else str(amt)
                if tx["reason"] == "admin_adjust" and amt < 0:
                    r_label = "Корректировка бонусов"
                else:
                    r_label = reason_labels.get(tx["reason"], tx["reason"])
                dt = (
                    tx["created_at"].strftime("%d.%m %H:%M")
                    if tx.get("created_at")
                    else ""
                )
                lines.append(
                    f"▪ <code>{dt}</code> — <b>{sign}</b> {ce('star', use_ce)} ({r_label})"
                )
            body = "\n".join(lines)

        text = f"{ce('receipt', use_ce)} <b>История бонусов</b>\n\n{body}"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    make_btn(
                        text="К бонусной системе",
                        emoji_key="back",
                        fallback_prefix="↩",
                        use_ce=use_ce,
                        callback_data="nav:bonuses",
                    )
                ],
                [
                    make_btn(
                        text="Главное меню",
                        emoji_key="home",
                        fallback_prefix="🏠",
                        use_ce=use_ce,
                        callback_data="nav:home",
                    )
                ],
            ]
        )
        await render_screen(call, text, kb)

    @router.callback_query(F.data.startswith("item:view:"))
    async def cb_item_view(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        item_id = parse_pos_int(parts[2]) if len(parts) >= 3 else None
        if item_id is None:
            await call.answer()
            return
        origin = parts[3] if len(parts) >= 4 else ""
        back_override = ""
        if origin == "ex":
            back_override = "nav:exchange"
        elif origin == "ex_sk":
            back_override = "nav:exchange:skills"

        item = await db.get_item(item_id)
        if not item or (
            not item.get("is_active") and call.from_user.id not in config.admin_ids
        ):
            await call.answer("Материал недоступен", show_alert=True)
            return
        await call.answer()
        await show_item_card(
            call, bot, call.from_user.id, item, back_override=back_override
        )

    @router.callback_query(F.data.startswith("item:instr:"))
    async def cb_item_instr(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        item_id = parse_pos_int(raw_id)
        if item_id is None or not call.message:
            await call.answer()
            return
        item = await db.get_item(item_id)
        is_admin = call.from_user.id in config.admin_ids
        if not item or not (item.get("instruction_text") or "").strip():
            await call.answer("Инструкция не задана", show_alert=True)
            return
        if not is_admin:
            if not item.get("is_active"):
                await call.answer("Инструкция недоступна", show_alert=True)
                return
            if item.get("is_paid") and not await db.has_access(call.from_user.id, item_id):
                await call.answer("Инструкция доступна после покупки товара", show_alert=True)
                return
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        await call.answer()
        instr_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    make_btn(
                        text="Главное меню",
                        emoji_key="back",
                        fallback_prefix="↩",
                        use_ce=use_ce,
                        callback_data="nav:home",
                    )
                ]
            ]
        )
        instr_text = (
            f"{ce('folder', use_ce)} <b>Инструкция — {html.escape(item['title'])}</b>\n\n"
            f"{item['instruction_text']}"
        )
        await render_screen(call.message, instr_text, instr_kb)

    @router.callback_query(F.data.startswith("order:view:"))
    async def cb_order_view(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        order_id = parse_pos_int(raw_id)
        if order_id is None or not call.message:
            await call.answer()
            return
        order = await db.get_order(order_id)
        if not order or order["user_id"] != call.from_user.id or order["status"] != "paid":
            await call.answer("Заказ не найден", show_alert=True)
            return
        item = await db.get_item(int(order["item_id"])) if order.get("item_id") else None
        if not item:
            await call.answer("Товар больше не существует", show_alert=True)
            return
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        qty = int(order.get("quantity") or 1)
        keys = decode_delivered_payload(order.get("delivered_payload"), quantity=qty)
        delivery_status = str(order.get("delivery_status") or "delivered")
        await call.answer("Открываю заказ 📦")
        await deliver_item_content(
            bot,
            call.message.chat.id,
            item,
            order_code=order.get("order_code") or str(order["id"]),
            delivered_keys=keys,
            payment_kind=order.get("payment_method", "stars"),
            use_ce=use_ce,
            order_id=int(order["id"]),
            quantity=qty,
            delivery_status=delivery_status,
        )

    @router.callback_query(F.data.startswith("item:claim:"))
    async def cb_item_claim(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        item_id = parse_pos_int(raw_id)
        if item_id is None or not call.message:
            await call.answer()
            return

        item = await db.get_item(item_id)
        if not item or not item.get("is_active"):
            await call.answer("Материал больше недоступен", show_alert=True)
            return
        if item.get("is_paid") or int(item.get("price_bonus_stars") or 0) > 0:
            await call.answer("Этот материал находится в каталоге", show_alert=True)
            await show_item_card(call, bot, call.from_user.id, item)
            return

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        await call.answer("Готово! Отправляю материал 🎁")
        await db.grant_access(call.from_user.id, item["id"], access_type="free")
        await deliver_item_content(bot, call.message.chat.id, item, use_ce=use_ce)

    @router.callback_query(F.data.startswith("item:open:"))
    async def cb_item_open(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        item_id = parse_pos_int(raw_id)
        if item_id is None or not call.message:
            await call.answer()
            return

        item = await db.get_item(item_id)
        if not item:
            await call.answer("Материал не найден", show_alert=True)
            return

        has_access = await db.has_access(call.from_user.id, item["id"])
        if not has_access and call.from_user.id not in config.admin_ids:
            await call.answer("У вас нет доступа к этому материалу", show_alert=True)
            return

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        await call.answer("Отправляю материал 📂")
        await deliver_item_content(bot, call.message.chat.id, item, use_ce=use_ce)

    @router.callback_query(F.data == "nav:my_items")
    async def cb_my_items(call: CallbackQuery) -> None:
        await call.answer()
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        uid = call.from_user.id
        items = await db.get_user_items(uid)
        orders = await db.get_user_paid_orders(uid, limit=15)
        waiting_orders = await db.get_user_waiting_code_orders(uid)
        accessible_items = [it for it in items if not is_stock_based(it)]
        has_any = (
            bool(accessible_items)
            or bool(waiting_orders)
            or any(o.get("delivered_payload") for o in orders)
        )
        if not has_any:
            text = (
                f"{ce('gift', use_ce)} <b>Мои покупки и материалы</b>\n\n"
                "У вас пока нет открытых гайдов или покупок.\n"
                "Загляните в раздел <b>«БЕСПЛАТНЫЕ ГАЙДЫ»</b> или <b>«Каталог»</b>!"
            )
        else:
            text = (
                f"{ce('gift', use_ce)} <b>Мои покупки и материалы</b>\n\n"
                f"Нажмите на заказ или материал, чтобы открыть его {ce('arrow_down', use_ce)}"
            )
        await render_screen(
            call,
            text,
            build_my_items_kb(
                items,
                orders,
                use_ce=use_ce,
                waiting_orders=waiting_orders,
            ),
        )

    @router.callback_query(F.data == "nav:info")
    async def cb_info(call: CallbackQuery) -> None:
        await call.answer()
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        max_tx_rub = get_max_tx_rub(settings)
        info_text = settings.get("info_text", "ℹ️ Информация скоро появится.")
        extra = (
            f"\n\n💬 <b>Поддержка:</b> {SUPPORT_USERNAME}\n"
            f"🛡 <b>Лимит одной транзакции:</b> до {format_rub(max_tx_rub)}"
        )
        vcode = (settings.get("verification_code") or "").strip()
        if vcode:
            extra += f"\n\n<code>{html.escape(vcode)}</code>"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    make_btn(
                        text="Поддержка",
                        emoji_key="chat",
                        fallback_prefix="💬",
                        use_ce=use_ce,
                        url=SUPPORT_URL,
                    )
                ],
                build_legal_docs_row(),
                [
                    make_btn(
                        text="Главное меню",
                        emoji_key="back",
                        fallback_prefix="↩",
                        use_ce=use_ce,
                        callback_data="nav:home",
                    )
                ],
            ]
        )
        await render_screen(call, info_text + extra, kb)

    @router.callback_query(F.data == "nav:support")
    async def cb_support_start(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        text = (
            f"{ce('chat', use_ce)} <b>Поддержка и помощь по заказам</b>\n\n"
            f"Напишите напрямую в поддержку: <b>{SUPPORT_USERNAME}</b>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    make_btn(
                        text=f"Написать {SUPPORT_USERNAME}",
                        emoji_key="chat",
                        fallback_prefix="💬",
                        use_ce=use_ce,
                        url=SUPPORT_URL,
                        style=ButtonStyle.PRIMARY,
                    )
                ],
                [
                    make_btn(
                        text="Главное меню",
                        emoji_key="back",
                        fallback_prefix="↩",
                        use_ce=use_ce,
                        callback_data="nav:home",
                    )
                ],
            ]
        )
        await render_screen(call, text, kb)

    @router.message(UserStates.waiting_support_msg)
    async def process_support_msg(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        await state.clear()
        user = message.from_user
        if not user:
            return

        uname = f"@{user.username}" if user.username else "без @username"
        header = (
            f"📩 <b>Новое обращение в поддержку</b>\n"
            f"От: <b>{html.escape(user.full_name)}</b> ({uname}, ID: <code>{user.id}</code>)"
        )
        reply_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="↩️ Ответить пользователю",
                        callback_data=f"adm:reply:{user.id}",
                        style=ButtonStyle.PRIMARY,
                    )
                ]
            ]
        )

        for admin_id in config.admin_ids:
            try:
                await bot.send_message(
                    chat_id=admin_id,
                    text=header,
                    parse_mode="HTML",
                    reply_markup=reply_kb,
                )
                await message.copy_to(chat_id=admin_id)
            except Exception as exc:
                logger.warning("Не удалось доставить тикет админу %s: %s", admin_id, exc)

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        await message.answer(
            "✅ <b>Сообщение отправлено!</b> Автор ответит вам прямо здесь в боте.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        make_btn(
                            text="Главное меню",
                            emoji_key="back",
                            fallback_prefix="↩",
                            use_ce=use_ce,
                            callback_data="nav:home",
                        )
                    ]
                ]
            ),
        )

    @router.inline_query()
    async def handle_inline_share_card(
        inline_query: InlineQuery, bot: Bot
    ) -> None:
        uid = inline_query.from_user.id
        bot_uname = await get_bot_username(bot)
        ref_link = f"https://t.me/{bot_uname}?start=ny_ref_{uid}"
        settings = await db.get_all_settings()
        card_photo_id = (
            settings.get("share_card_photo_id", "").strip()
            or settings.get("exchange_photo_id", "").strip()
            or settings.get("bonus_banner_photo_id", "").strip()
        )

        card_kb = build_card_reply_markup(ref_link, styled=True)
        plain_kb = build_card_reply_markup(ref_link, styled=False)
        hint_btn = InlineQueryResultsButton(
            text="👇 Нажми на карточку ниже, чтобы отправить",
            start_parameter="ny",
        )

        if card_photo_id:
            try:
                await inline_query.answer(
                    results=[
                        InlineQueryResultCachedPhoto(
                            id=f"ny_photo_{uid}",
                            photo_file_id=card_photo_id,
                            title="🎁 Поделиться новогодней карточкой",
                            description="Отправить карточку раздачи ChatGPT Plus и Gemini",
                            caption=SHARE_CARD_CAPTION,
                            parse_mode="HTML",
                            reply_markup=card_kb,
                        )
                    ],
                    button=hint_btn,
                    cache_time=300,
                    is_personal=True,
                )
                return
            except TelegramBadRequest:
                try:
                    await inline_query.answer(
                        results=[
                            InlineQueryResultCachedPhoto(
                                id=f"ny_photo_fb_{uid}",
                                photo_file_id=card_photo_id,
                                title="🎁 Поделиться новогодней карточкой",
                                description="Отправить карточку раздачи",
                                caption=SHARE_CARD_CAPTION,
                                parse_mode="HTML",
                                reply_markup=plain_kb,
                            )
                        ],
                        button=hint_btn,
                        cache_time=300,
                        is_personal=True,
                    )
                    return
                except TelegramBadRequest:
                    pass

        await inline_query.answer(
            results=[
                InlineQueryResultArticle(
                    id=f"ny_art_{uid}",
                    title="🎁 Поделиться новогодней карточкой",
                    description="Отправить приглашение в новогоднюю раздачу ChatGPT Plus и Gemini",
                    input_message_content=InputTextMessageContent(
                        message_text=SHARE_CARD_CAPTION,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    ),
                    reply_markup=plain_kb,
                )
            ],
            cache_time=300,
            is_personal=True,
        )

    @router.message(F.chat.type == "private")
    async def fallback_user_message(message: Message) -> None:
        """Дружелюбный ответ на случайный текст, стикеры или /help вне FSM."""
        if not message.from_user or message.successful_payment:
            return
        # Не отвечаем не-админам на попытку вызвать /admin
        txt = (message.text or "").strip()
        if txt.startswith("/admin"):
            return
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    make_btn(
                        text="Каталог",
                        emoji_key="cart",
                        fallback_prefix="🛒",
                        use_ce=use_ce,
                        callback_data="nav:shop",
                    ),
                    make_btn(
                        text="Поиск",
                        emoji_key="search",
                        fallback_prefix="🔎",
                        use_ce=use_ce,
                        callback_data="search:start",
                    ),
                ],
                [
                    make_btn(
                        text="Поддержка",
                        emoji_key="chat",
                        fallback_prefix="💬",
                        use_ce=use_ce,
                        url=SUPPORT_URL,
                    ),
                    make_btn(
                        text="Главное меню",
                        emoji_key="home",
                        fallback_prefix="🏠",
                        use_ce=use_ce,
                        callback_data="nav:home",
                    ),
                ],
            ]
        )
        await message.answer(
            "🤖 Для навигации используйте кнопки меню ниже или команду /start.\n"
            f"По вопросам заказов пишите в поддержку: <b>{SUPPORT_USERNAME}</b>",
            parse_mode="HTML",
            reply_markup=kb,
        )

    return router
