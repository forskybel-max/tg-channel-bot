import html
import logging
from typing import Any

from aiogram import Bot
from aiogram.enums import ButtonStyle
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from app.config import SUPPORT_URL, TWOFA_SITE_URL
from app.emojis import ce, ce_id, plural_ru, strip_custom_emoji_from_markup
from app.product_types import PRODUCT_TYPES, mode_of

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
    delivered_keys: list[str] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    mode = mode_of(item)
    keys_list = [k.strip() for k in (delivered_keys or []) if k.strip()]

    snippet = (copy_payload or item.get("copy_snippet") or "").strip()
    if snippet and len(snippet) <= 256:
        if mode == "accounts" or is_account_delivery:
            copy_label = "Скопировать аккаунт"
        elif mode == "links":
            copy_label = "Скопировать ссылку"
        elif is_code_delivery:
            copy_label = "Скопировать код"
        else:
            copy_label = "Скопировать товар"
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

    if mode == "links" and len(keys_list) == 1 and keys_list[0].startswith(("http://", "https://")):
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔗 Открыть ссылку",
                    url=keys_list[0],
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )

    has_2fa_key = any(k.count(":") >= 2 for k in keys_list) or (
        not keys_list and copy_payload.count(":") >= 2
    )
    if (mode == "accounts" or is_account_delivery) and is_code_delivery and has_2fa_key:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔐 Получить 2FA-код (2fa.fun)",
                    url=TWOFA_SITE_URL,
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )

    activation_url = (item.get("activation_url") or "").strip()
    if activation_url and activation_url.startswith(("http://", "https://")):
        rows.append(
            [
                InlineKeyboardButton(
                    text="🌐 Активировать на сайте",
                    url=activation_url,
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )

    guide_url = (item.get("guide_url") or "").strip()
    if guide_url and guide_url.startswith(("http://", "https://")):
        rows.append(
            [
                InlineKeyboardButton(
                    text="📖 Гайд по активации",
                    url=guide_url,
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


def build_waiting_text(
    item: dict[str, Any],
    *,
    order_code: str = "",
    quantity: int = 1,
    payment_kind: str = "stars",
    bonus_earned: int = 0,
    bonus_spent: int = 0,
    use_ce: bool = True,
) -> str:
    """Нейтральный текст для покупателя, пока заказ находится в обработке (без упоминаний отсутствия товара)."""
    title = html.escape(item.get("title", "Материал"))
    code_suffix = f" | <code>#{html.escape(order_code)}</code>" if order_code else ""
    qty = max(1, int(quantity or 1))
    qty_str = f" ×{qty}" if qty > 1 else ""
    head = (
        f"{ce('check_box', use_ce)} <b>Обмен успешно выполнен!</b>"
        if payment_kind == "bonus"
        else f"{ce('check_box', use_ce)} <b>Заказ успешно оплачен!</b>"
    )
    lines = [
        head,
        "",
        f"📦 <b>{title}</b>{qty_str}{code_suffix}",
        "",
        "⏳ <b>Заказ принят и уже обрабатывается.</b>",
        "Товар будет автоматически отправлен вам сюда в чат в ближайшее время. Статус — в разделе «Мои покупки».",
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
    return "\n".join(lines)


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
    - платные складские товары (keys / accounts / links): выдача позиций со склада;
    - платные цифровые товары (digital) и бесплатные гайды: файлы, медиа и текст;
    - если delivery_status='waiting_codes': заказ в обработке, отправляется нейтральный статус без упоминания отсутствия.
    """
    title = html.escape(item.get("title", "Материал"))
    body = (item.get("content_text") or "").strip()
    file_id = (item.get("file_id") or "").strip()
    file_type = (item.get("file_type") or "").strip()
    keys_list = [k.strip() for k in (delivered_keys or []) if k.strip()]
    code_suffix = f" | <code>#{html.escape(order_code)}</code>" if order_code else ""
    mode = mode_of(item)
    is_account_item = mode == "accounts"

    # Заказ оплачен и ждёт обработки (клиент видит нейтральный статус «в обработке»)
    if delivery_status == "waiting_codes":
        wait_text = build_waiting_text(
            item,
            order_code=order_code,
            quantity=quantity,
            payment_kind=payment_kind,
            bonus_earned=bonus_earned,
            bonus_spent=bonus_spent,
            use_ce=use_ce,
        )
        rows_w: list[list[InlineKeyboardButton]] = []
        guide_url = (item.get("guide_url") or "").strip()
        if guide_url and guide_url.startswith(("http://", "https://")):
            rows_w.append(
                [
                    InlineKeyboardButton(
                        text="📖 Гайд по активации",
                        url=guide_url,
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
            wait_text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows_w),
        )
        return

    if payment_kind == "restock_fulfill":
        top_title = f"{ce('check_box', use_ce)} <b>Ваш заказ готов!</b>"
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
        tinfo = PRODUCT_TYPES[mode]
        heading = (
            tinfo["heading_one"]
            if len(keys_list) == 1
            else f"{tinfo['heading_many']} ({len(keys_list)} шт.):"
        )
        lines.append("")
        lines.append(f"{ce('green_dot', use_ce)} <b>{heading}</b>")
        lines.append(f"<code>{html.escape(joined)}</code>")

        if is_account_item:
            lines.append("")
            lines.append(
                "🔐 <b>Формат:</b> <code>логин:пароль:ключ 2FA</code>.\n"
                f'Если сервис запросит код 2FA — откройте <a href="{TWOFA_SITE_URL}">2fa.fun</a>, '
                "вставьте ключ и введите 6-значный код."
            )

        activation_url = (item.get("activation_url") or "").strip()
        if activation_url and activation_url.startswith(("http://", "https://")):
            lines.append("")
            lines.append(
                f'🌐 <b>Активация:</b> <a href="{html.escape(activation_url, quote=True)}">{html.escape(activation_url)}</a>'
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
        delivered_keys=keys_list,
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
    """Уведомляет админов, что заказ оплачен, но на складе не хватает позиций (заказ НЕ отменяется)."""
    mode = mode_of(stock_mode)
    tinfo = PRODUCT_TYPES[mode]
    uname = f"@{buyer_username}" if buyer_username else "без @username"
    qty = max(1, int(quantity or 1))
    miss = max(1, int(missing_count or qty))
    reserved = max(0, qty - miss)
    stock_detail = (
        f"×{qty} (зарезервировано: {reserved}, <b>не хватает: {miss} шт.</b>)"
        if reserved > 0
        else f"×{qty} (<b>не хватает: {miss} шт.</b>)"
    )
    noun_gen = tinfo["plural_gen"]
    noun_acc = tinfo["plural_acc"]
    btn_label = f"{tinfo['short_icon']} Пополнить {noun_acc}"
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
