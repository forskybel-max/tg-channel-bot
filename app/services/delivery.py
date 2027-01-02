import asyncio
import html
import json
import logging
import re
from collections.abc import Mapping
from typing import Any

from aiogram import Bot
from aiogram.enums import ButtonStyle
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from app.config import SUPPORT_URL, TWOFA_SITE_URL
from app.emojis import ce, ce_id, plural_ru, strip_custom_emoji_from_markup
from app.product_types import PRODUCT_TYPES, mode_of
from app.validators import is_valid_tg_url

logger = logging.getLogger(__name__)

MAX_ITEM_ATTACHMENTS = 10

ATTACHMENT_TYPE_META: dict[str, tuple[str, str]] = {
    "document": ("📄", "Файл"),
    "photo": ("🖼", "Фото"),
    "video": ("🎥", "Видео"),
    "audio": ("🎵", "Аудио"),
    "voice": ("🎤", "Голосовое"),
    "animation": ("🎞", "GIF"),
    "video_note": ("⚪️", "Кружочек"),
}


def get_item_attachments(item: Mapping[str, Any] | None) -> list[dict[str, str]]:
    """
    Возвращает нормализованный список вложений товара/гайда.
    Поддерживает новый формат attachments_json и старые поля file_id/file_type.
    """
    if not item:
        return []
    raw = item.get("attachments_json")
    parsed: list[dict[str, str]] = []
    if isinstance(raw, list):
        candidates = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            candidates = loaded if isinstance(loaded, list) else []
        except Exception:
            candidates = []
    else:
        candidates = []

    for entry in candidates:
        if not isinstance(entry, Mapping):
            continue
        fid = str(entry.get("file_id") or "").strip()
        ftype = str(entry.get("file_type") or "document").strip().lower()
        if not fid:
            continue
        if ftype not in ATTACHMENT_TYPE_META:
            ftype = "document"
        parsed.append(
            {
                "file_id": fid,
                "file_type": ftype,
                "name": str(entry.get("name") or "").strip()[:120],
                "caption": str(entry.get("caption") or "").strip(),
            }
        )
        if len(parsed) >= MAX_ITEM_ATTACHMENTS:
            break

    if parsed:
        return parsed

    legacy_fid = str(item.get("file_id") or "").strip()
    if legacy_fid:
        legacy_ft = str(item.get("file_type") or "document").strip().lower()
        if legacy_ft not in ATTACHMENT_TYPE_META:
            legacy_ft = "document"
        return [
            {
                "file_id": legacy_fid,
                "file_type": legacy_ft,
                "name": "",
                "caption": "",
            }
        ]
    return []


def serialize_attachments(attachments: list[dict[str, str]]) -> str:
    clean: list[dict[str, str]] = []
    for entry in attachments[:MAX_ITEM_ATTACHMENTS]:
        fid = str(entry.get("file_id") or "").strip()
        if not fid:
            continue
        ftype = str(entry.get("file_type") or "document").strip().lower()
        if ftype not in ATTACHMENT_TYPE_META:
            ftype = "document"
        clean.append(
            {
                "file_id": fid,
                "file_type": ftype,
                "name": str(entry.get("name") or "").strip()[:120],
                "caption": str(entry.get("caption") or "").strip(),
            }
        )
    return json.dumps(clean, ensure_ascii=False)


def format_attachment_label(att: Mapping[str, Any], index: int | None = None) -> str:
    ftype = str(att.get("file_type") or "document").strip().lower()
    icon, default_name = ATTACHMENT_TYPE_META.get(ftype, ("📎", "Файл"))
    name = str(att.get("name") or "").strip() or default_name
    prefix = f"{index}. " if index is not None else ""
    return f"{prefix}{icon} {name}"


_OPEN_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)(\s+[^<>]*)?>")


def _balance_html_chunk(chunk: str, open_stack: list[tuple[str, str]]) -> tuple[str, list[tuple[str, str]]]:
    """Закрывает незакрытые HTML-теги в конце чанка и возвращает стек тегов для открытия в следующем чанке."""
    prefix = "".join(full_tag for _, full_tag in open_stack)
    stack = list(open_stack)
    for m in _OPEN_TAG_RE.finditer(chunk):
        is_close = m.group(1) == "/"
        tag_name = m.group(2).lower()
        full_tag = m.group(0)
        if not is_close:
            stack.append((tag_name, full_tag))
        else:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == tag_name:
                    stack.pop(idx)
                    break
    suffix = "".join(f"</{t}>" for t, _ in reversed(stack))
    return prefix + chunk + suffix, stack


def split_html_text(text: str, limit: int = 4096) -> list[str]:
    """
    Разбивает длинный HTML-текст на части <= limit символов по переносам строк,
    не разрывая HTML-теги и корректно закрывая/переоткрывая открытые теги между частями.
    """
    if not text:
        return [""]
    if len(text) <= limit:
        return [text]

    # Оставляем небольшой запас на закрытие/открытие тегов между частями
    safe_limit = max(64, limit - 96)
    raw_chunks: list[str] = []
    remaining = text
    while len(remaining) > safe_limit:
        cut = remaining.rfind("\n\n", 0, safe_limit)
        if cut < safe_limit // 3:
            cut = remaining.rfind("\n", 0, safe_limit)
        if cut < safe_limit // 3:
            cut = remaining.rfind(" ", 0, safe_limit)
        if cut <= 0:
            cut = safe_limit
        # Не режем прямо внутри <tag ...> или &entity;
        last_lt = remaining.rfind("<", 0, cut)
        last_gt = remaining.rfind(">", 0, cut)
        if last_lt > last_gt and last_lt > 0:
            cut = last_lt
        raw_chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        raw_chunks.append(remaining)

    balanced: list[str] = []
    open_stack: list[tuple[str, str]] = []
    for ch in raw_chunks:
        fixed, open_stack = _balance_html_chunk(ch, open_stack)
        balanced.append(fixed)
    return balanced


def _deliv_btn(
    text: str,
    emoji_key: str = "",
    fallback: str = "",
    use_ce: bool = True,
    style: ButtonStyle | None = ButtonStyle.PRIMARY,
    **kwargs: Any,
) -> InlineKeyboardButton:
    btn_kwargs = dict(kwargs)
    if style is not None:
        btn_kwargs["style"] = style
    cid = ce_id(emoji_key, enabled=use_ce) if emoji_key else None
    if cid:
        return InlineKeyboardButton(text=text, icon_custom_emoji_id=cid, **btn_kwargs)
    return InlineKeyboardButton(text=f"{fallback} {text}".strip(), **btn_kwargs)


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

    if mode == "links" and len(keys_list) == 1 and is_valid_tg_url(keys_list[0]):
        rows.append(
            [
                _deliv_btn(
                    text="Открыть ссылку",
                    emoji_key="link",
                    fallback="🔗",
                    use_ce=use_ce,
                    url=keys_list[0],
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )

    has_2fa_key = any(k.count(":") >= 2 for k in keys_list) or (
        not keys_list and copy_payload.count(":") >= 2
    )
    if (mode == "accounts" or is_account_delivery) and is_code_delivery and has_2fa_key:
        rows.append(
            [
                _deliv_btn(
                    text="Получить 2FA-код (2fa.fun)",
                    emoji_key="lock",
                    fallback="🔐",
                    use_ce=use_ce,
                    url=TWOFA_SITE_URL,
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )

    activation_url = (item.get("activation_url") or "").strip()
    if is_valid_tg_url(activation_url):
        rows.append(
            [
                _deliv_btn(
                    text="Активировать на сайте",
                    emoji_key="globe",
                    fallback="🌐",
                    use_ce=use_ce,
                    url=activation_url,
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )

    guide_url = (item.get("guide_url") or "").strip()
    if is_valid_tg_url(guide_url):
        rows.append(
            [
                _deliv_btn(
                    text="Гайд по активации",
                    emoji_key="book",
                    fallback="📖",
                    use_ce=use_ce,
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
            _deliv_btn(
                text="Главное меню",
                emoji_key="back",
                fallback="↩",
                use_ce=use_ce,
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
    chunks = split_html_text(text, limit=4096)
    for idx, chunk in enumerate(chunks):
        kb = reply_markup if idx == len(chunks) - 1 else None
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=chunk,
                parse_mode="HTML",
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        except TelegramBadRequest as exc:
            if "CUSTOM_EMOJI" in str(exc).upper():
                await bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    parse_mode="HTML",
                    reply_markup=strip_custom_emoji_from_markup(kb),
                    disable_web_page_preview=True,
                )
            else:
                await bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    reply_markup=strip_custom_emoji_from_markup(kb),
                    disable_web_page_preview=True,
                )


async def _send_single_media(
    bot: Bot,
    chat_id: int,
    att: Mapping[str, Any],
    *,
    caption: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Отправляет одно вложение нужного типа с корректным фоллбэком (тем же методом, а не send_document)."""
    file_id = str(att.get("file_id") or "").strip()
    file_type = str(att.get("file_type") or "document").strip().lower()
    if not file_id:
        return

    cap = caption[:1024] if caption else None

    async def _call(
        *,
        use_html: bool,
        kb: InlineKeyboardMarkup | None,
    ) -> None:
        pm = "HTML" if use_html else None
        if file_type == "photo":
            await bot.send_photo(
                chat_id=chat_id, photo=file_id, caption=cap, parse_mode=pm, reply_markup=kb
            )
        elif file_type == "video":
            await bot.send_video(
                chat_id=chat_id, video=file_id, caption=cap, parse_mode=pm, reply_markup=kb
            )
        elif file_type == "audio":
            await bot.send_audio(
                chat_id=chat_id, audio=file_id, caption=cap, parse_mode=pm, reply_markup=kb
            )
        elif file_type == "voice":
            await bot.send_voice(
                chat_id=chat_id, voice=file_id, caption=cap, parse_mode=pm, reply_markup=kb
            )
        elif file_type == "animation":
            await bot.send_animation(
                chat_id=chat_id, animation=file_id, caption=cap, parse_mode=pm, reply_markup=kb
            )
        elif file_type == "video_note":
            await bot.send_video_note(
                chat_id=chat_id, video_note=file_id, reply_markup=kb
            )
        else:
            await bot.send_document(
                chat_id=chat_id, document=file_id, caption=cap, parse_mode=pm, reply_markup=kb
            )

    try:
        await _call(use_html=True, kb=reply_markup)
    except TelegramBadRequest as exc:
        clean_kb = strip_custom_emoji_from_markup(reply_markup)
        if "CUSTOM_EMOJI" in str(exc).upper():
            try:
                await _call(use_html=True, kb=clean_kb)
                return
            except TelegramBadRequest:
                pass
        await _call(use_html=False, kb=clean_kb)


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
    attachments = get_item_attachments(item)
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
        if is_valid_tg_url(guide_url):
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
                _deliv_btn(
                    text="Мои покупки",
                    emoji_key="pink_bags",
                    fallback="🛍",
                    use_ce=use_ce,
                    callback_data="nav:my_items",
                ),
                _deliv_btn(
                    text="Главное меню",
                    emoji_key="back",
                    fallback="↩",
                    use_ce=use_ce,
                    callback_data="nav:home",
                ),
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
    elif payment_kind in ("stars", "cryptobot", "platega", "balance", "manual", "trc20", "bep20", "binance_uid"):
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
        # Не обрезаем ключи молча: CopyTextButton показываем только если всё содержимое помещается в 256 симв.
        copy_target = joined if len(joined) <= 256 else ""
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

    if not attachments:
        await _safe_send_html(bot, chat_id, full_text, reply_markup=markup)
        return

    # Одиночное вложение: если помещается в caption и тип поддерживает подпись — отправляем одним сообщением
    if len(attachments) == 1:
        att = attachments[0]
        att_cap = (att.get("caption") or "").strip()
        combined_text = (
            f"{full_text}\n\n{att_cap}" if (att_cap and att_cap not in full_text) else full_text
        )
        if att["file_type"] != "video_note" and len(combined_text) <= 1024:
            await _send_single_media(
                bot, chat_id, att, caption=combined_text, reply_markup=markup
            )
            return

        short_cap = (
            None
            if att["file_type"] == "video_note"
            else (att_cap[:1024] if att_cap else f"{top_title}\n\n📦 <b>{title}</b>{code_suffix}")
        )
        await _send_single_media(bot, chat_id, att, caption=short_cap, reply_markup=None)
        await _safe_send_html(bot, chat_id, full_text, reply_markup=markup)
        return

    # Несколько вложений: сначала шапка/текст гайда, затем все файлы, а кнопки — под последним файлом
    await _safe_send_html(bot, chat_id, full_text, reply_markup=None)
    last_idx = len(attachments) - 1
    for idx, att in enumerate(attachments):
        att_cap = (att.get("caption") or "").strip() or None
        await _send_single_media(
            bot,
            chat_id,
            att,
            caption=None if att["file_type"] == "video_note" else att_cap,
            reply_markup=markup if idx == last_idx else None,
        )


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
    db: Any = None,
    use_ce: bool = True,
) -> tuple[int, list[str]]:
    """
    Отправляет коды всем покупателям, чьи ожидающие заказы только что были укомплектованы,
    и начисляет бонусы за покупку в момент фактической выдачи.
    Возвращает (успешно_отправлено, список_ошибок_доставки).
    """
    sent = 0
    errors: list[str] = []
    for entry in fulfilled_entries:
        order = entry["order"]
        keys = entry["keys"]
        code = str(order.get("order_code") or order["id"])
        uid = int(order["user_id"])
        oid = int(order["id"])
        buyer_bonus = 0
        if (
            db is not None
            and order.get("order_type") == "item"
            and order.get("payment_method") != "bonus"
        ):
            from app.handlers.payments import notify_purchase_bonuses

            try:
                buyer_bonus = await notify_purchase_bonuses(
                    bot, db, uid, order_id=oid
                )
            except Exception as exc:
                logger.warning(
                    "Ошибка начисления бонусов при довыдаче заказа #%s: %s",
                    oid,
                    exc,
                )
        delivered_ok = False
        for attempt in range(4):
            try:
                await deliver_item_content(
                    bot,
                    uid,
                    item,
                    order_code=code,
                    delivered_keys=keys,
                    payment_kind="restock_fulfill",
                    bonus_earned=buyer_bonus,
                    use_ce=use_ce,
                    order_id=oid,
                    quantity=int(order.get("quantity") or 1),
                    delivery_status="delivered",
                )
                delivered_ok = True
                break
            except TelegramRetryAfter as exc:
                wait_s = max(0.05, float(getattr(exc, "retry_after", 1.0))) + 0.1
                if attempt < 3:
                    await asyncio.sleep(wait_s)
                    continue
                logger.warning(
                    "RetryAfter исчерпан при доставке заказа #%s пользователю %s: %s",
                    order["id"],
                    uid,
                    exc,
                )
            except TelegramForbiddenError as exc:
                logger.warning(
                    "Пользователь %s заблокировал бота (заказ #%s сохранён в «Мои покупки»): %s",
                    uid,
                    order["id"],
                    exc,
                )
                if db is not None and hasattr(db, "set_user_blocked"):
                    try:
                        await db.set_user_blocked(uid, True)
                    except Exception:
                        pass
                break
            except Exception as exc:
                logger.warning(
                    "Не удалось отправить коды по ожидающему заказу #%s пользователю %s: %s",
                    order["id"],
                    uid,
                    exc,
                )
                break
        if delivered_ok:
            sent += 1
        else:
            errors.append(f"#{code} (ID {uid})")
        if len(fulfilled_entries) > 1:
            await asyncio.sleep(0.05)
    return sent, errors
