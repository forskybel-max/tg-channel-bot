import html
import logging
from typing import Any

from aiogram import Bot
from aiogram.enums import ButtonStyle
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from app.config import ACTIVATION_GUIDE_URL, ACTIVATION_SITE_URL, SUPPORT_URL, TWOFA_SITE_URL
from app.emojis import ce, ce_id, plural_ru, strip_custom_emoji_from_markup

logger = logging.getLogger(__name__)


def _deliv_btn(
    text: str,
    emoji_key: str = "",
    fallback: str = "",
    use_ce: bool = True,
    **kwargs: Any,
) -> InlineKeyboardButton:
    cid = ce_id(emoji_key, enabled=use_ce) if emoji_key else None
    if cid:
        return InlineKeyboardButton(text=text, icon_custom_emoji_id=cid, **kwargs)
    return InlineKeyboardButton(text=f"{fallback} {text}".strip(), **kwargs)


def build_delivery_keyboard(
    item: dict[str, Any],
    copy_payload: str = "",
    is_code_delivery: bool = False,
    is_account_delivery: bool = False,
    use_ce: bool = True,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    snippet = (copy_payload or item.get("copy_snippet") or "").strip()
    if snippet and len(snippet) <= 256:
        copy_label = (
            "Скопировать аккаунт"
            if is_account_delivery
            else ("Скопировать код" if is_code_delivery else "Скопировать товар")
        )
        rows.append(
            [
                _deliv_btn(
                    text=copy_label,
                    emoji_key="link",
                    fallback="📋",
                    use_ce=use_ce,
                    copy_text=CopyTextButton(text=snippet),
                )
            ]
        )

    if is_account_delivery and is_code_delivery:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔐 Получить 2FA-код (2fa.fun)",
                    url=TWOFA_SITE_URL,
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )
    elif is_code_delivery:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🌐 Активировать на сайте",
                    url=ACTIVATION_SITE_URL,
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="📖 Гайд по активации",
                    url=ACTIVATION_GUIDE_URL,
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )

    if (item.get("instruction_text") or "").strip():
        rows.append(
            [
                _deliv_btn(
                    text="Инструкция",
                    emoji_key="folder",
                    fallback="📁",
                    use_ce=use_ce,
                    callback_data=f"item:instr:{item['id']}",
                )
            ]
        )

    rows.append(
        [
            _deliv_btn(
                text="Помощь по заказу",
                emoji_key="chat",
                fallback="💬",
                use_ce=use_ce,
                url=SUPPORT_URL,
            )
        ]
    )

    rows.append(
        [
            InlineKeyboardButton(
                text="↩️ Главное меню",
                callback_data="nav:home",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _safe_send_html(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as exc:
        if "CUSTOM_EMOJI" in str(exc).upper():
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_markup=strip_custom_emoji_from_markup(reply_markup),
                disable_web_page_preview=True,
            )
        else:
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=strip_custom_emoji_from_markup(reply_markup),
                disable_web_page_preview=True,
            )


async def deliver_item_content(
    bot: Bot,
    chat_id: int,
    item: dict[str, Any],
    order_code: str = "",
    delivered_keys: list[str] | None = None,
    payment_kind: str = "free",
    bonus_earned: int = 0,
    bonus_spent: int = 0,
    use_ce: bool = True,
    order_id: int | None = None,
    quantity: int = 1,
    delivery_status: str = "delivered",
) -> None:
    """
    Выдача заказа/материала:
    - платные товары: выдача кодов со склада + кнопка активации на https://neurostore.work.gd/;
    - если кодов не хватило (delivery_status='waiting_codes'): заказ НЕ отменяется, клиент ждёт авто-выдачу;
    - бесплатные гайды: файлы, медиа и текст.
    """
    title = html.escape(item.get("title", "Материал"))
    body = (item.get("content_text") or "").strip()
    file_id = (item.get("file_id") or "").strip()
    file_type = (item.get("file_type") or "").strip()
    keys_list = [k.strip() for k in (delivered_keys or []) if k.strip()]
    code_suffix = f" | <code>#{html.escape(order_code)}</code>" if order_code else ""
    is_account_item = item.get("stock_mode") == "accounts"

    # Заказ оплачен, но товара на складе не хватило — ждём пополнения (заказ НЕ отменяется)
    if delivery_status == "waiting_codes":
        qty = max(1, int(quantity or 1))
        qty_str = f" ×{qty}" if qty > 1 else ""
        head = (
            f"{ce('check_box', use_ce)} <b>Обмен успешно выполнен!</b>"
            if payment_kind == "bonus"
            else f"{ce('check_box', use_ce)} <b>Заказ успешно оплачен!</b>"
        )
        if is_account_item:
            lines = [
                head,
                "",
                f"📦 <b>{title}</b>{qty_str}{code_suffix}",
                "",
                "⏳ <b>Заказ принят — ожидаем пополнение аккаунтов.</b>",
                "Заказ <b>не отменён</b>, но выполнение может занять некоторое время. Администратор уже получил уведомление и пополняет склад.",
                "Как только аккаунты поступят, бот <b>автоматически</b> отправит данные для входа вам сюда в чат.",
            ]
        else:
            lines = [
                head,
                "",
                f"📦 <b>{title}</b>{qty_str}{code_suffix}",
                "",
                "⏳ <b>Заказ принят — ожидаем пополнение кодов.</b>",
                "Заказ <b>не отменён</b>, но выполнение может занять некоторое время. Администратор уже получил уведомление и пополняет склад.",
                "Как только коды поступят, бот <b>автоматически</b> отправит их вам сюда в чат.",
                "",
                f'🌐 После получения вы сможете активировать код на сайте: <a href="{ACTIVATION_SITE_URL}">neurostore.work.gd</a>',
            ]
        if bonus_earned > 0:
            lines.append("")
            lines.append(
                f"{ce('star', use_ce)} <b>Бонус за покупку: +{bonus_earned} начислен.</b>"
            )
        elif bonus_spent > 0:
            b_word = plural_ru(bonus_spent, ("бонус", "бонуса", "бонусов"))
            lines.append("")
            lines.append(
                f"{ce('star', use_ce)} <b>Списано с бонусного баланса: {bonus_spent} {b_word}.</b>"
            )
        rows_w: list[list[InlineKeyboardButton]] = []
        if not is_account_item:
            rows_w.append(
                [
                    InlineKeyboardButton(
                        text="📖 Гайд по активации",
                        url=ACTIVATION_GUIDE_URL,
                        style=ButtonStyle.PRIMARY,
                    )
                ]
            )
        if (item.get("instruction_text") or "").strip():
            rows_w.append(
                [
                    _deliv_btn(
                        text="Инструкция",
                        emoji_key="folder",
                        fallback="📁",
                        use_ce=use_ce,
                        callback_data=f"item:instr:{item['id']}",
                    )
                ]
            )
        rows_w.append(
            [
                _deliv_btn(
                    text="Помощь по заказу",
                    emoji_key="chat",
                    fallback="💬",
                    use_ce=use_ce,
                    url=SUPPORT_URL,
                )
            ]
        )
        rows_w.append(
            [
                InlineKeyboardButton(text="🎁 Мои покупки", callback_data="nav:my_items"),
                InlineKeyboardButton(text="↩️ Главное меню", callback_data="nav:home"),
            ]
        )
        await _safe_send_html(
            bot,
            chat_id,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows_w),
        )
        return

    if payment_kind == "restock_fulfill":
        if is_account_item:
            acc_done = "аккаунт выдан" if len(keys_list) == 1 else "аккаунты выданы"
            top_title = f"{ce('check_box', use_ce)} <b>Ваш заказ готов — {acc_done}!</b>"
        else:
            top_title = f"{ce('check_box', use_ce)} <b>Ваш заказ готов — коды выданы!</b>"
    elif payment_kind == "bonus":
        top_title = f"{ce('check_box', use_ce)} <b>Обмен успешно выполнен!</b>"
    elif payment_kind in ("stars", "cryptobot", "balance", "manual", "trc20", "bep20", "binance_uid"):
        top_title = f"{ce('check_box', use_ce)} <b>Заказ успешно оплачен!</b>"
    else:
        top_title = f"{ce('gift', use_ce)} <b>Ваш материал готов!</b>"

    lines = [
        top_title,
        "",
        f"📦 <b>{title}</b>{code_suffix}",
    ]

    is_code_delivery = bool(keys_list)
    copy_target = ""
    if keys_list:
        joined = "\n".join(keys_list)
        copy_target = keys_list[0] if len(keys_list) == 1 else joined[:256]
        if is_account_item:
            acc_heading = (
                "Данные вашего готового аккаунта:"
                if len(keys_list) == 1
                else f"Данные ваших готовых аккаунтов ({len(keys_list)} шт.):"
            )
            lines.append("")
            lines.append(f"{ce('green_dot', use_ce)} <b>{acc_heading}</b>")
            lines.append(f"<code>{html.escape(joined)}</code>")
            lines.append("")
            lines.append(
                "🔐 <b>Как войти в аккаунт:</b>\n"
                "1. Введите <b>Gmail</b> и <b>пароль</b> на странице входа Google.\n"
                f'2. Когда Google запросит код 2FA — откройте <a href="{TWOFA_SITE_URL}">2fa.fun</a>, вставьте <b>ключ 2FA</b> и скопируйте 6-значный код.\n'
                "3. Введите полученный код для входа.\n"
                "‼️ <i>Не удаляйте платёжную карту из аккаунта — иначе подписка слетит.</i>"
            )
        else:
            code_heading = (
                "Ваш код для активации:"
                if len(keys_list) == 1
                else f"Ваши коды для активации ({len(keys_list)} шт.):"
            )
            lines.append("")
            lines.append(f"{ce('green_dot', use_ce)} <b>{code_heading}</b>")
            lines.append(f"<code>{html.escape(joined)}</code>")
            lines.append("")
            lines.append(
                f'🌐 <b>Активация:</b> перейдите на наш сайт '
                f'<a href="{ACTIVATION_SITE_URL}">neurostore.work.gd</a> и введите полученный код.\n'
                f"⏳ <i>Активация на сайте может занять некоторое время (обычно 5–15 мин., в часы нагрузки — дольше).</i>"
            )
    elif body:
        lines.append("")
        lines.append(body)
        if not item.get("copy_snippet") and len(body) <= 256 and "<" not in body:
            copy_target = body

    if payment_kind != "free":
        lines.append("")
        lines.append(f"<i>Спасибо, что выбрали нас</i> {ce('party', use_ce)}")

    if bonus_earned > 0:
        lines.append("")
        lines.append(
            f"{ce('star', use_ce)} <b>Бонус за покупку: +{bonus_earned} начислен.</b>"
        )
    elif bonus_spent > 0:
        b_word = plural_ru(bonus_spent, ("бонус", "бонуса", "бонусов"))
        lines.append("")
        lines.append(
            f"{ce('star', use_ce)} <b>Списано с бонусного баланса: {bonus_spent} {b_word}.</b>"
        )

    full_text = "\n".join(lines)
    markup = build_delivery_keyboard(
        item,
        copy_payload=copy_target,
        is_code_delivery=is_code_delivery,
        is_account_delivery=is_account_item,
        use_ce=use_ce,
    )

    if not file_id:
        await _safe_send_html(bot, chat_id, full_text[:4096], reply_markup=markup)
        return

    caption = full_text if len(full_text) <= 1024 else f"{top_title}\n\n📦 <b>{title}</b>{code_suffix}"
    attach_markup = markup if len(full_text) <= 1024 else None

    try:
        if file_type == "photo":
            await bot.send_photo(
                chat_id=chat_id,
                photo=file_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=attach_markup,
            )
        elif file_type == "video":
            await bot.send_video(
                chat_id=chat_id,
                video=file_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=attach_markup,
            )
        elif file_type == "audio":
            await bot.send_audio(
                chat_id=chat_id,
                audio=file_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=attach_markup,
            )
        else:
            await bot.send_document(
                chat_id=chat_id,
                document=file_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=attach_markup,
            )
    except TelegramBadRequest:
        await bot.send_document(
            chat_id=chat_id,
            document=file_id,
            caption=item.get("title", "Материал")[:1024],
            reply_markup=strip_custom_emoji_from_markup(attach_markup),
        )

    if len(full_text) > 1024:
        await _safe_send_html(bot, chat_id, full_text[:4096], reply_markup=markup)


async def notify_admins_missing_codes(
    bot: Bot,
    admin_ids: list[int],
    *,
    item_id: int,
    order_id: int,
    order_code: str,
    item_title: str,
    quantity: int,
    missing_count: int,
    payment_label: str,
    amount_str: str,
    buyer_id: int,
    buyer_name: str,
    buyer_username: str = "",
    stock_mode: str = "keys",
) -> None:
    """Уведомляет админов, что заказ оплачен, но на складе не хватает кодов/аккаунтов (заказ НЕ отменяется)."""
    is_acc = stock_mode == "accounts"
    uname = f"@{buyer_username}" if buyer_username else "без @username"
    qty = max(1, int(quantity or 1))
    miss = max(1, int(missing_count or qty))
    reserved = max(0, qty - miss)
    stock_detail = (
        f"×{qty} (зарезервировано: {reserved}, <b>не хватает: {miss} шт.</b>)"
        if reserved > 0
        else f"×{qty} (<b>не хватает: {miss} шт.</b>)"
    )
    noun_gen = "готовых аккаунтов" if is_acc else "кодов"
    noun_acc = "аккаунты" if is_acc else "коды"
    btn_label = "👤 Пополнить аккаунты" if is_acc else "📦 Пополнить коды"
    text = (
        f"🚨 <b>Нет {noun_gen} на складе для заказа <code>#{html.escape(order_code)}</code>!</b>\n\n"
        f"• <b>Товар:</b> <b>{html.escape(item_title)}</b> — {stock_detail}\n"
        f"• <b>Оплата:</b> {html.escape(payment_label)} — <b>{html.escape(amount_str)}</b>\n"
        f"• <b>Покупатель:</b> <b>{html.escape(buyer_name or str(buyer_id))}</b> ({html.escape(uname)}, <code>{buyer_id}</code>)\n\n"
        f"<i>Заказ НЕ отменён. Нажмите «{btn_label}» и отправьте {noun_acc} — бот сразу автоматически выдаст их покупателю!</i>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=btn_label,
                    callback_data=f"adm:stock_add:{item_id}",
                    style=ButtonStyle.SUCCESS,
                )
            ],
            [
                InlineKeyboardButton(
                    text="⏳ Очередь ожидания",
                    callback_data="adm:wait_queue",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text="↩️ Возврат",
                    callback_data=f"adm:wait_refund_ask:{order_id}",
                    style=ButtonStyle.DANGER,
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💬 Написать покупателю",
                    callback_data=f"adm:reply:{buyer_id}",
                )
            ],
        ]
    )
    for aid in admin_ids:
        try:
            await bot.send_message(aid, text, parse_mode="HTML", reply_markup=kb)
        except Exception as exc:
            logger.warning(
                "Не удалось уведомить админа %s о нехватке кодов по заказу #%s: %s",
                aid,
                order_id,
                exc,
            )


async def deliver_fulfilled_waiting_orders(
    bot: Bot,
    item: dict[str, Any],
    fulfilled_entries: list[dict[str, Any]],
    *,
    use_ce: bool = True,
) -> tuple[int, list[str]]:
    """
    Отправляет коды всем покупателям, чьи ожидающие заказы только что были укомплектованы.
    Возвращает (успешно_отправлено, список_ошибок_доставки).
    """
    sent = 0
    errors: list[str] = []
    for entry in fulfilled_entries:
        order = entry["order"]
        keys = entry["keys"]
        code = str(order.get("order_code") or order["id"])
        uid = int(order["user_id"])
        try:
            await deliver_item_content(
                bot,
                uid,
                item,
                order_code=code,
                delivered_keys=keys,
                payment_kind="restock_fulfill",
                use_ce=use_ce,
                order_id=int(order["id"]),
                quantity=int(order.get("quantity") or 1),
                delivery_status="delivered",
            )
            sent += 1
        except Exception as exc:
            logger.warning(
                "Не удалось отправить коды по ожидающему заказу #%s пользователю %s: %s",
                order["id"],
                uid,
                exc,
            )
            errors.append(f"#{code} (ID {uid})")
    return sent, errors
