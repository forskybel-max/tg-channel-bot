import urllib.parse
from typing import Any
from aiogram.enums import ButtonStyle
from aiogram.types import (
    CopyTextButton,
    DisabledButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from app.config import PRIVACY_POLICY_URL, TERMS_OF_SERVICE_URL
from app.emojis import ce_id, fmt_usd, item_icon_for_button, plural_ru
from app.services.payment_gateways import (
    calculate_order_pricing,
    format_rub,
    get_max_tx_rub,
    max_qty_within_rub_limit,
)


def _btn(
    text: str,
    emoji_key: str = "",
    fallback_prefix: str = "",
    use_ce: bool = True,
    **kwargs: Any,
) -> InlineKeyboardButton:
    """Создает инлайн-кнопку с проверенным анимированным эмодзи (или обычным префиксом)."""
    cid = ce_id(emoji_key, enabled=use_ce) if emoji_key else None
    if cid:
        return InlineKeyboardButton(text=text, icon_custom_emoji_id=cid, **kwargs)
    label = f"{fallback_prefix} {text}".strip() if fallback_prefix else text
    return InlineKeyboardButton(text=label, **kwargs)


def format_price_badge(item: dict[str, Any], settings: dict[str, str]) -> str:
    if not item.get("is_paid") and int(item.get("price_bonus_stars") or 0) <= 0:
        return "Бесплатно"

    pricing = calculate_order_pricing(item, 1, settings)
    usd_cents = int(item.get("price_usd_cents") or 0)
    stars = int(item.get("price_stars") or 0)
    rub = pricing["unit_rub"]
    bonus = int(item.get("price_bonus_stars") or 0)

    parts: list[str] = []
    if rub > 0 and usd_cents > 0:
        parts.append(f"{format_rub(rub)} ({fmt_usd(usd_cents)})")
    elif rub > 0:
        parts.append(format_rub(rub))
    elif usd_cents > 0:
        parts.append(fmt_usd(usd_cents))
    elif stars > 0:
        parts.append(f"{stars} ⭐️")

    if bonus > 0 and not parts:
        b_word = plural_ru(bonus, ("бонус", "бонуса", "бонусов"))
        parts.append(f"{bonus} {b_word}")
    elif bonus > 0:
        parts.append(f"{bonus} бон.")

    return " / ".join(parts) if parts else "Скоро"


def build_legal_docs_row() -> list[InlineKeyboardButton]:
    """Компактный ряд кнопок Политики конфиденциальности и Пользовательского соглашения."""
    return [
        InlineKeyboardButton(
            text="📄 Политика",
            url=PRIVACY_POLICY_URL,
        ),
        InlineKeyboardButton(
            text="📜 Соглашение",
            url=TERMS_OF_SERVICE_URL,
        ),
    ]


def build_main_menu_kb(
    show_paid_section: bool,
    is_admin: bool,
    channel_url: str = "",
    use_ce: bool = True,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            _btn(
                text="БЕСПЛАТНЫЕ ГАЙДЫ",
                emoji_key="grad_cap",
                fallback_prefix="🎓",
                use_ce=use_ce,
                callback_data="nav:guides",
            )
        ]
    ]

    if show_paid_section:
        rows.append(
            [
                _btn(
                    text="Каталог",
                    emoji_key="cart",
                    fallback_prefix="🛒",
                    use_ce=use_ce,
                    callback_data="nav:shop",
                ),
                _btn(
                    text="Профиль",
                    emoji_key="shield",
                    fallback_prefix="🛡",
                    use_ce=use_ce,
                    callback_data="nav:profile",
                ),
            ]
        )
    else:
        rows.append(
            [
                _btn(
                    text="Профиль",
                    emoji_key="shield",
                    fallback_prefix="🛡",
                    use_ce=use_ce,
                    callback_data="nav:profile",
                ),
                _btn(
                    text="О проекте",
                    emoji_key="info",
                    fallback_prefix="ℹ️",
                    use_ce=use_ce,
                    callback_data="nav:info",
                ),
            ]
        )

    rows.append(
        [
            _btn(
                text="Обмен бонусов",
                emoji_key="exchange",
                fallback_prefix="💱",
                use_ce=use_ce,
                callback_data="nav:exchange",
            )
        ]
    )

    rows.append(
        [
            _btn(
                text="Бонусная система",
                emoji_key="star",
                fallback_prefix="⭐️",
                use_ce=use_ce,
                callback_data="nav:bonuses",
            )
        ]
    )

    rows.append(
        [
            _btn(
                text="Цены и тарифы",
                emoji_key="receipt",
                fallback_prefix="🧾",
                use_ce=use_ce,
                callback_data="nav:tariffs",
            )
        ]
    )

    if channel_url:
        contact_row = [
            _btn(
                text="Поддержка",
                emoji_key="chat",
                fallback_prefix="💬",
                use_ce=use_ce,
                callback_data="nav:support",
            ),
            _btn(
                text="Наш канал",
                emoji_key="megaphone",
                fallback_prefix="📣",
                use_ce=use_ce,
                url=channel_url,
            ),
        ]
    else:
        contact_row = [
            _btn(
                text="Поддержка",
                emoji_key="chat",
                fallback_prefix="💬",
                use_ce=use_ce,
                callback_data="nav:support",
            ),
            _btn(
                text="О проекте",
                emoji_key="info",
                fallback_prefix="ℹ️",
                use_ce=use_ce,
                callback_data="nav:info",
            ),
        ]
    rows.append(contact_row)
    rows.append(build_legal_docs_row())

    if is_admin:
        rows.append(
            [
                _btn(
                    text="Админ-панель",
                    emoji_key="gear",
                    fallback_prefix="⚙️",
                    use_ce=use_ce,
                    callback_data="adm:menu",
                )
            ]
        )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_profile_kb(use_ce: bool = True, enable_balance: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if enable_balance:
        rows.append(
            [
                _btn(
                    text="Пополнить баланс",
                    emoji_key="dollar",
                    fallback_prefix="💲",
                    use_ce=use_ce,
                    callback_data="topup:start",
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )
    rows.extend(
        [
            [
                _btn(
                    text="Мои покупки и материалы",
                    emoji_key="gift",
                    fallback_prefix="🎁",
                    use_ce=use_ce,
                    callback_data="nav:my_items",
                )
            ],
            [
                _btn(
                    text="Обмен бонусов",
                    emoji_key="exchange",
                    fallback_prefix="💱",
                    use_ce=use_ce,
                    callback_data="nav:exchange",
                ),
                _btn(
                    text="Бонусная система",
                    emoji_key="star",
                    fallback_prefix="⭐️",
                    use_ce=use_ce,
                    callback_data="nav:bonuses",
                ),
            ],
            [
                _btn(
                    text="История бонусов",
                    emoji_key="receipt",
                    fallback_prefix="🧾",
                    use_ce=use_ce,
                    callback_data="nav:bonus_history",
                )
            ],
            [
                InlineKeyboardButton(
                    text="↩️ Главное меню", callback_data="nav:home"
                )
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_bonus_system_kb(ref_link: str, use_ce: bool = True) -> InlineKeyboardMarkup:
    share_text = "Забирай бесплатные гайды по ИИ и бонусные звёзды в боте!"
    share_url = (
        f"https://t.me/share/url?url={urllib.parse.quote(ref_link)}"
        f"&text={urllib.parse.quote(share_text)}"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _btn(
                    text="Скопировать ссылку",
                    emoji_key="link",
                    fallback_prefix="🔗",
                    use_ce=use_ce,
                    copy_text=CopyTextButton(text=ref_link),
                ),
                _btn(
                    text="Поделиться",
                    emoji_key="outbox",
                    fallback_prefix="📤",
                    use_ce=use_ce,
                    url=share_url,
                ),
            ],
            [
                _btn(
                    text="Обменять бонусы",
                    emoji_key="exchange",
                    fallback_prefix="💱",
                    use_ce=use_ce,
                    callback_data="nav:exchange",
                )
            ],
            [
                _btn(
                    text="История бонусов",
                    emoji_key="receipt",
                    fallback_prefix="🧾",
                    use_ce=use_ce,
                    callback_data="nav:bonus_history",
                )
            ],
            [
                InlineKeyboardButton(
                    text="↩️ Главное меню", callback_data="nav:home"
                )
            ],
        ]
    )


def build_exchange_kb(
    items: list[dict[str, Any]], user_bonus: int, use_ce: bool = True
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            _btn(
                text="ПРИГЛАСИТЬ ДРУЗЕЙ",
                emoji_key="users",
                fallback_prefix="👥",
                use_ce=use_ce,
                callback_data="nav:bonuses",
            )
        ]
    ]

    for item in items:
        cost = int(item.get("price_bonus_stars") or 0)
        b_word = plural_ru(cost, ("бонус", "бонуса", "бонусов"))
        rows.append(
            [
                _btn(
                    text=f"{item['title']} • {cost} {b_word}"[:64],
                    emoji_key="star",
                    fallback_prefix="⭐️",
                    use_ce=use_ce,
                    callback_data=f"item:view:{item['id']}",
                )
            ]
        )

    rows.append(
        [InlineKeyboardButton(text="↩️ Назад в меню", callback_data="nav:home")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_sub_gate_kb(
    channel_url: str, retry_callback: str = "sub:check:home", use_ce: bool = True
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if channel_url:
        rows.append(
            [
                _btn(
                    text="Подписаться на канал",
                    emoji_key="megaphone",
                    fallback_prefix="📣",
                    use_ce=use_ce,
                    url=channel_url,
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )
    rows.append(
        [
            _btn(
                text="Я подписался — продолжить",
                emoji_key="check_box",
                fallback_prefix="✅",
                use_ce=use_ce,
                callback_data=retry_callback,
                style=ButtonStyle.SUCCESS,
            )
        ]
    )
    rows.append(build_legal_docs_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_catalog_kb(
    section: str,
    categories: list[dict[str, Any]],
    items: list[dict[str, Any]],
    settings: dict[str, str],
    in_category: bool = False,
) -> InlineKeyboardMarkup:
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    rows: list[list[InlineKeyboardButton]] = []

    for cat in categories:
        cnt = int(cat.get("active_count") or 0)
        rows.append(
            [
                _btn(
                    text=f"{cat['title']} ({cnt})",
                    emoji_key="folder" if section == "guides" else "pink_bags",
                    fallback_prefix="📁" if section == "guides" else "🛍",
                    use_ce=use_ce,
                    callback_data=f"cat:{section}:{cat['id']}",
                )
            ]
        )

    for item in items:
        cid, fb = item_icon_for_button(item, use_ce=use_ce)
        if item.get("is_paid"):
            badge = format_price_badge(item, settings)
            stock_suffix = ""
            if item.get("stock_mode") == "keys":
                sc = int(item.get("stock_count") or 0)
                stock_suffix = f" ({sc} шт.)" if sc > 0 else " (нет)"
            btn_text = f"{item['title']} • {badge}{stock_suffix}"[:64]
        else:
            btn_text = item["title"][:64]

        if cid:
            btn = InlineKeyboardButton(
                text=btn_text,
                icon_custom_emoji_id=cid,
                callback_data=f"item:view:{item['id']}",
            )
        else:
            btn = InlineKeyboardButton(
                text=f"{fb} {btn_text}".strip()[:64],
                callback_data=f"item:view:{item['id']}",
            )
        rows.append([btn])

    if in_category:
        rows.append(
            [
                InlineKeyboardButton(
                    text="↩️ К категориям", callback_data=f"nav:{section}"
                ),
                InlineKeyboardButton(
                    text="🏠 Главное меню", callback_data="nav:home"
                ),
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    text="↩️ Главное меню", callback_data="nav:home"
                )
            ]
        )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_my_items_kb(
    items: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    use_ce: bool = True,
    pending_orders: list[dict[str, Any]] | None = None,
    pending_manual_orders: list[dict[str, Any]] | None = None,
    activation_jobs: list[dict[str, Any]] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    # 0. Оплаченные заказы на ручную выдачу (готовятся админом)
    for pm in (pending_manual_orders or [])[:10]:
        code = pm.get("order_code") or str(pm["id"])
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"⏳ #{code} • {pm['item_title']} (готовится)"[:64],
                    callback_data=f"order:view:{pm['id']}",
                )
            ]
        )
    # 1. Оплаченные заказы на автоактивацию, ждущие ввода данных аккаунта
    for po in (pending_orders or [])[:10]:
        rem = max(1, int(po.get("quantity") or 1) - int(po.get("submitted_count") or 0))
        code = po.get("order_code") or str(po["id"])
        rows.append(
            [
                _btn(
                    text=f"Ввести данные • #{code} (осталось {rem} шт.)"[:64],
                    emoji_key="key",
                    fallback_prefix="🔑",
                    use_ce=use_ce,
                    callback_data=f"act:enter:{po['id']}",
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )
    # 2. Активные / завершённые автоактивации
    st_icons = {
        "queued": "⏳",
        "submitting": "⌛️",
        "processing": "⌛️",
        "review": "🔎",
        "completed": "✅",
        "failed": "❌",
        "action_required": "⚠️",
    }
    for job in (activation_jobs or [])[:10]:
        ic = st_icons.get(str(job.get("status") or ""), "⚡")
        jcode = job.get("job_code") or f"ORD-{job['id']}"
        em = job.get("account_email") or job.get("item_title") or ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{ic} {jcode} • {em}"[:64],
                    callback_data=f"act:view:{job['id']}",
                )
            ]
        )
    # 3. Последние заказы с выданными ключами
    for o in orders[:10]:
        if o.get("order_type") == "item" and o.get("delivered_payload"):
            code = o.get("order_code") or str(o["id"])
            rows.append(
                [
                    _btn(
                        text=f"#{code} • {o['item_title']} (×{o.get('quantity', 1)})"[:64],
                        emoji_key="receipt",
                        fallback_prefix="🧾",
                        use_ce=use_ce,
                        callback_data=f"order:view:{o['id']}",
                    )
                ]
            )
    # 4. Обычные безлимитные материалы
    for item in items:
        if item.get("stock_mode") in ("keys", "subhelp_auto", "manual_order"):
            continue
        is_paid = bool(item.get("is_paid"))
        rows.append(
            [
                _btn(
                    text=item["title"][:64],
                    emoji_key="diamond" if is_paid else "grad_cap",
                    fallback_prefix="💎" if is_paid else "🎓",
                    use_ce=use_ce,
                    callback_data=f"item:open:{item['id']}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="↩️ В профиль", callback_data="nav:profile"),
            InlineKeyboardButton(text="🏠 Главное меню", callback_data="nav:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_item_card_kb(
    item: dict[str, Any],
    has_access: bool,
    settings: dict[str, str],
    back_callback: str,
    is_admin: bool = False,
    bot_username: str = "",
) -> InlineKeyboardMarkup:
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    rows: list[list[InlineKeyboardButton]] = []
    item_id = item["id"]
    is_keys = item.get("stock_mode") == "keys"
    is_auto = item.get("stock_mode") == "subhelp_auto"
    is_manual_order = item.get("stock_mode") == "manual_order"
    stock_count = int(item.get("stock_count") or 0)

    has_money_price = (
        int(item.get("price_usd_cents") or 0) > 0
        or int(item.get("price_stars") or 0) > 0
        or int(item.get("price_rub") or 0) > 0
    )
    bonus_cost = int(item.get("price_bonus_stars") or 0)

    max_tx_rub = get_max_tx_rub(settings)
    single_pricing = calculate_order_pricing(item, 1, settings)
    exceeds_single_limit = has_money_price and single_pricing["total_rub"] > max_tx_rub

    if not is_keys and not is_auto and not is_manual_order and has_access:
        rows.append(
            [
                _btn(
                    text="Открыть материал",
                    emoji_key="check_box",
                    fallback_prefix="✅",
                    use_ce=use_ce,
                    callback_data=f"item:open:{item_id}",
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )
    elif not item.get("is_paid") and bonus_cost <= 0:
        rows.append(
            [
                _btn(
                    text="Забрать бесплатно",
                    emoji_key="inbox",
                    fallback_prefix="📥",
                    use_ce=use_ce,
                    callback_data=f"item:claim:{item_id}",
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )
    elif is_keys and stock_count <= 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⏳ Нет в наличии (скоро пополнение)",
                    disabled=DisabledButton(),
                )
            ]
        )
    elif not has_money_price and bonus_cost <= 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⏳ Скоро в продаже",
                    disabled=DisabledButton(),
                )
            ]
        )
    elif is_auto:
        # Автоактивация SubHelp API: с учётом лимита 10 000 ₽ на 1 транзакцию
        if exceeds_single_limit:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"⚠️ Превышает лимит {format_rub(max_tx_rub)}",
                        disabled=DisabledButton(),
                    )
                ]
            )
        else:
            max_allowed = max_qty_within_rub_limit(item, settings, hard_cap=20)
            rows.append(
                [
                    _btn(
                        text="Купить (1 акк.)",
                        emoji_key="cart",
                        fallback_prefix="🛒",
                        use_ce=use_ce,
                        callback_data=f"checkout:{item_id}:1",
                        style=ButtonStyle.SUCCESS,
                    )
                ]
            )
            auto_bulk_presets = [
                q for q in (2, 3, 5, 10)
                if q <= max_allowed
                and calculate_order_pricing(item, q, settings)["total_rub"] <= max_tx_rub
            ]
            if auto_bulk_presets:
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"{q} акк.",
                            callback_data=f"checkout:{item_id}:{q}",
                        )
                        for q in auto_bulk_presets
                    ]
                )
            if max_allowed > 1:
                rows.append(
                    [
                        _btn(
                            text=f"Указать другое количество (до {max_allowed})",
                            emoji_key="receipt",
                            fallback_prefix="📋",
                            use_ce=use_ce,
                            callback_data=f"checkout_custom:{item_id}",
                        )
                    ]
                )
    elif is_manual_order:
        # Товар под заказ (ручная выдача админом после оплаты)
        if has_money_price:
            if exceeds_single_limit:
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"⚠️ Превышает лимит {format_rub(max_tx_rub)}",
                            disabled=DisabledButton(),
                        )
                    ]
                )
            else:
                max_allowed = max_qty_within_rub_limit(item, settings, hard_cap=20)
                rows.append(
                    [
                        _btn(
                            text="Купить (1 шт.)",
                            emoji_key="cart",
                            fallback_prefix="🛒",
                            use_ce=use_ce,
                            callback_data=f"checkout:{item_id}:1",
                            style=ButtonStyle.SUCCESS,
                        )
                    ]
                )
                manual_presets = [
                    q for q in (2, 3, 5)
                    if q <= max_allowed
                    and calculate_order_pricing(item, q, settings)["total_rub"] <= max_tx_rub
                ]
                if manual_presets:
                    rows.append(
                        [
                            InlineKeyboardButton(
                                text=f"{q} шт.",
                                callback_data=f"checkout:{item_id}:{q}",
                            )
                            for q in manual_presets
                        ]
                    )
                if max_allowed > 1:
                    rows.append(
                        [
                            _btn(
                                text=f"Указать другое количество (до {max_allowed})",
                                emoji_key="receipt",
                                fallback_prefix="📋",
                                use_ce=use_ce,
                                callback_data=f"checkout_custom:{item_id}",
                            )
                        ]
                    )
        if bonus_cost > 0:
            b_word = plural_ru(bonus_cost, ("бонус", "бонуса", "бонусов"))
            rows.append(
                [
                    _btn(
                        text=f"Обменять за {bonus_cost} {b_word}",
                        emoji_key="star",
                        fallback_prefix="⭐️",
                        use_ce=use_ce,
                        callback_data=f"pay:bonus:{item_id}:1",
                        style=ButtonStyle.SUCCESS,
                    )
                ]
            )
    elif is_keys:
        if exceeds_single_limit:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"⚠️ Превышает лимит {format_rub(max_tx_rub)}",
                        disabled=DisabledButton(),
                    )
                ]
            )
        else:
            max_allowed = max_qty_within_rub_limit(item, settings, hard_cap=stock_count)
            presets = [1, 5, 10, 20, 30, 50, 100]
            avail_presets = [
                q for q in presets
                if q <= max_allowed
                and calculate_order_pricing(item, q, settings)["total_rub"] <= max_tx_rub
            ]
            if not avail_presets and max_allowed >= 1:
                avail_presets = [1]
            for idx in range(0, len(avail_presets), 3):
                chunk = avail_presets[idx : idx + 3]
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=str(q),
                            callback_data=f"checkout:{item_id}:{q}",
                        )
                        for q in chunk
                    ]
                )
            if max_allowed > 1:
                rows.append(
                    [
                        _btn(
                            text=f"Указать другое количество (до {max_allowed})",
                            emoji_key="receipt",
                            fallback_prefix="📋",
                            use_ce=use_ce,
                            callback_data=f"checkout_custom:{item_id}",
                        )
                    ]
                )
    else:
        # Безлимитный товар (файл / курс / доступ) — сразу к оплате или обмену
        if has_money_price:
            if exceeds_single_limit:
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"⚠️ Превышает лимит {format_rub(max_tx_rub)}",
                            disabled=DisabledButton(),
                        )
                    ]
                )
            else:
                rows.append(
                    [
                        _btn(
                            text="Купить",
                            emoji_key="cart",
                            fallback_prefix="🛒",
                            use_ce=use_ce,
                            callback_data=f"checkout:{item_id}:1",
                            style=ButtonStyle.PRIMARY,
                        )
                    ]
                )
        if bonus_cost > 0:
            b_word = plural_ru(bonus_cost, ("бонус", "бонуса", "бонусов"))
            rows.append(
                [
                    _btn(
                        text=f"Обменять за {bonus_cost} {b_word}",
                        emoji_key="star",
                        fallback_prefix="⭐️",
                        use_ce=use_ce,
                        callback_data=f"pay:bonus:{item_id}:1",
                        style=ButtonStyle.SUCCESS,
                    )
                ]
            )

    if is_admin and bot_username:
        deep_link = f"https://t.me/{bot_username}?start=item_{item_id}"
        rows.append(
            [
                _btn(
                    text="Ссылка для поста",
                    emoji_key="link",
                    fallback_prefix="🔗",
                    use_ce=use_ce,
                    copy_text=CopyTextButton(text=deep_link),
                ),
                _btn(
                    text="В админке",
                    emoji_key="gear",
                    fallback_prefix="⚙️",
                    use_ce=use_ce,
                    callback_data=f"adm:item:{item_id}",
                ),
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(text="↩️ К товарам", callback_data=back_callback),
            InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_checkout_kb(
    item: dict[str, Any],
    quantity: int,
    settings: dict[str, str],
    user_balance_cents: int,
    user_bonus_stars: int,
) -> InlineKeyboardMarkup:
    """Сетка выбора способа оплаты в экране «⚙️ Расчёт заказа» (Скрины 7 и 8)."""
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    item_id = item["id"]
    pricing = calculate_order_pricing(item, quantity, settings)
    rows: list[list[InlineKeyboardButton]] = []

    # 1. Авто-оплаты Binance (TRC20 | UID | BEP20 — как на скринах 7 и 8, без проверки чеков!)
    crypto_direct_row: list[InlineKeyboardButton] = []
    has_binance_keys = bool(
        settings.get("binance_api_key", "").strip()
        and settings.get("binance_api_secret", "").strip()
    )
    if has_binance_keys and pricing["total_usd_cents"] > 0:
        if settings.get("enable_trc20") == "1" and settings.get("trc20_address", "").strip():
            crypto_direct_row.append(
                _btn(
                    text="TRC20",
                    emoji_key="diamond",
                    fallback_prefix="🔺",
                    use_ce=use_ce,
                    callback_data=f"pay:direct:trc20:{item_id}:{quantity}",
                )
            )
        if settings.get("enable_binance_uid") == "1" and settings.get("binance_uid", "").strip():
            crypto_direct_row.append(
                _btn(
                    text="UID",
                    emoji_key="coin",
                    fallback_prefix="🟡",
                    use_ce=use_ce,
                    callback_data=f"pay:direct:binance_uid:{item_id}:{quantity}",
                )
            )
        if settings.get("enable_bep20") == "1" and settings.get("bep20_address", "").strip():
            crypto_direct_row.append(
                _btn(
                    text="BEP20",
                    emoji_key="diamond",
                    fallback_prefix="🟡",
                    use_ce=use_ce,
                    callback_data=f"pay:direct:bep20:{item_id}:{quantity}",
                )
            )
    if crypto_direct_row:
        rows.append(crypto_direct_row)

    # 2. Авто-оплаты: Telegram Stars & CryptoBot
    auto_row: list[InlineKeyboardButton] = []
    if settings.get("enable_stars", "1") == "1" and pricing["total_stars"] > 0:
        auto_row.append(
            _btn(
                text=f"Telegram Stars ({pricing['total_stars']})",
                emoji_key="star",
                fallback_prefix="⭐️",
                use_ce=use_ce,
                callback_data=f"pay:stars:{item_id}:{quantity}",
            )
        )
    if (
        settings.get("enable_cryptobot") == "1"
        and settings.get("cryptobot_token", "").strip()
        and pricing["total_usd_cents"] > 0
    ):
        auto_row.append(
            _btn(
                text="CryptoBot",
                emoji_key="diamond",
                fallback_prefix="💎",
                use_ce=use_ce,
                callback_data=f"pay:cryptobot:{item_id}:{quantity}",
            )
        )
    if auto_row:
        rows.append(auto_row)

    # 3. СБП / Карта (ручные реквизиты)
    if (
        settings.get("enable_manual_pay") == "1"
        and settings.get("payment_requisites", "").strip()
        and pricing["total_rub"] > 0
    ):
        rows.append(
            [
                _btn(
                    text=f"СБП / Карта ({pricing['total_rub']} ₽)",
                    emoji_key="id_card",
                    fallback_prefix="💳",
                    use_ce=use_ce,
                    callback_data=f"pay:direct:manual:{item_id}:{quantity}",
                )
            ]
        )

    # 4. Внутренний баланс
    if settings.get("enable_balance", "1") == "1" and pricing["total_usd_cents"] > 0:
        bal_str = fmt_usd(user_balance_cents)
        rows.append(
            [
                _btn(
                    text=f"Оплатить с баланса ({bal_str})",
                    emoji_key="dollar",
                    fallback_prefix="💲",
                    use_ce=use_ce,
                    callback_data=f"pay:balance:{item_id}:{quantity}",
                )
            ]
        )

    # 5. Бонусные звёзды
    if pricing["total_bonus"] > 0:
        b_word = plural_ru(pricing["total_bonus"], ("бонус", "бонуса", "бонусов"))
        rows.append(
            [
                _btn(
                    text=f"Оплатить бонусами ({pricing['total_bonus']} {b_word} | у вас {user_bonus_stars})",
                    emoji_key="star",
                    fallback_prefix="⭐️",
                    use_ce=use_ce,
                    callback_data=f"pay:bonus:{item_id}:{quantity}",
                )
            ]
        )

    back_label = (
        "↩️ Изменить количество"
        if item.get("stock_mode") in ("keys", "subhelp_auto", "manual_order")
        else "↩️ Назад к товару"
    )
    rows.append([InlineKeyboardButton(text=back_label, callback_data=f"item:view:{item_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_invoice_kb(
    order_id: int,
    amount_copy: str,
    address_copy: str,
    address_label: str = "Скопировать адрес",
    pay_url: str = "",
    is_auto_check: bool = False,
    use_ce: bool = True,
) -> InlineKeyboardMarkup:
    """Клавиатура экрана «🐖 Оплата заказа #XXXX» (Скрины 7 и 9)."""
    rows: list[list[InlineKeyboardButton]] = []

    if pay_url:
        rows.append(
            [
                _btn(
                    text="Перейти к оплате",
                    emoji_key="diamond",
                    fallback_prefix="💎",
                    use_ce=use_ce,
                    url=pay_url,
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )

    copy_row: list[InlineKeyboardButton] = []
    if amount_copy:
        copy_row.append(
            InlineKeyboardButton(
                text="Скопировать сумму",
                copy_text=CopyTextButton(text=amount_copy[:256]),
            )
        )
    if address_copy:
        copy_row.append(
            InlineKeyboardButton(
                text=address_label,
                copy_text=CopyTextButton(text=address_copy[:256]),
            )
        )
    if copy_row:
        rows.append(copy_row)

    if is_auto_check:
        rows.append(
            [
                _btn(
                    text="Проверить оплату",
                    emoji_key="loop",
                    fallback_prefix="🔄",
                    use_ce=use_ce,
                    callback_data=f"pay:check:{order_id}",
                )
            ]
        )
    else:
        rows.append(
            [
                _btn(
                    text="Я оплатил (отправить чек)",
                    emoji_key="check_box",
                    fallback_prefix="✅",
                    use_ce=use_ce,
                    callback_data=f"pay:receipt:{order_id}",
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )

    rows.append(
        [
            _btn(
                text="Отменить счёт",
                emoji_key="cross",
                fallback_prefix="❌",
                use_ce=use_ce,
                callback_data=f"pay:cancel:{order_id}",
                style=ButtonStyle.DANGER,
            )
        ]
    )
    rows.append(
        [InlineKeyboardButton(text="↩️ Назад в меню", callback_data="nav:home")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_cancel_kb(cancel_callback: str = "nav:home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✖️ Отмена",
                    callback_data=cancel_callback,
                    style=ButtonStyle.DANGER,
                )
            ]
        ]
    )


def build_order_review_kb(order_id: int, user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Выдать товар / зачислить",
                    callback_data=f"adm:ord_ok:{order_id}",
                    style=ButtonStyle.SUCCESS,
                ),
                InlineKeyboardButton(
                    text="❌ Отклонить",
                    callback_data=f"adm:ord_no:{order_id}",
                    style=ButtonStyle.DANGER,
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💬 Написать покупателю",
                    callback_data=f"adm:reply:{user_id}",
                )
            ],
        ]
    )


def build_admin_main_kb(
    pending_orders: int = 0,
    queued_activations: int = 0,
    pending_manual_orders: int = 0,
) -> InlineKeyboardMarkup:
    ord_badge = f" ({pending_orders} 🔥)" if pending_orders > 0 else ""
    act_badge = f" ({queued_activations} 🔥)" if queued_activations > 0 else ""
    mord_badge = f" ({pending_manual_orders} 🔥)" if pending_manual_orders > 0 else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ Добавить гайд / товар в каталог",
                    callback_data="adm:add_item",
                    style=ButtonStyle.SUCCESS,
                )
            ],
            [
                InlineKeyboardButton(
                    text="📚 Товары и склад",
                    callback_data="adm:items",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text="📁 Категории",
                    callback_data="adm:cats",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"📩 К выдаче (под заказ){mord_badge}",
                    callback_data="adm:mord_queue",
                    style=ButtonStyle.SUCCESS if pending_manual_orders > 0 else ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text=f"⚡ SubHelp API{act_badge}",
                    callback_data="adm:subhelp_menu",
                    style=ButtonStyle.SUCCESS if queued_activations > 0 else ButtonStyle.PRIMARY,
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💳 Настройка оплат",
                    callback_data="adm:pay_settings",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text="⭐️ Рефералка и бонусы",
                    callback_data="adm:ref_settings",
                    style=ButtonStyle.SUCCESS,
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🧾 Заявки на проверку{ord_badge}",
                    callback_data="adm:orders",
                    style=ButtonStyle.SUCCESS if pending_orders > 0 else None,
                ),
                InlineKeyboardButton(
                    text="📜 Логи покупок",
                    callback_data="adm:plogs:all:0",
                    style=ButtonStyle.PRIMARY,
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📊 Статистика",
                    callback_data="adm:stats",
                ),
                InlineKeyboardButton(
                    text="📢 Рассылка по базе",
                    callback_data="adm:broadcast",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⚙️ Настройки бота",
                    callback_data="adm:settings",
                ),
                InlineKeyboardButton(
                    text="✨ Узнать ID эмодзи",
                    callback_data="adm:emoji_id",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🏠 Как пользователь",
                    callback_data="nav:home",
                ),
            ],
        ]
    )


def build_admin_pay_settings_kb(settings: dict[str, str]) -> InlineKeyboardMarkup:
    st_on = "🟢" if settings.get("enable_stars", "1") == "1" else "🔴"
    cb_on = "🟢" if settings.get("enable_cryptobot") == "1" else "🔴"
    bal_on = "🟢" if settings.get("enable_balance", "1") == "1" else "🔴"
    trc_on = "🟢" if settings.get("enable_trc20") == "1" else "🔴"
    bep_on = "🟢" if settings.get("enable_bep20") == "1" else "🔴"
    uid_on = "🟢" if settings.get("enable_binance_uid") == "1" else "🔴"
    man_on = "🟢" if settings.get("enable_manual_pay") == "1" else "🔴"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🧪 Проверить подключение Binance",
                    callback_data="adm:binance_test",
                    style=ButtonStyle.SUCCESS,
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔑 Binance API Key",
                    callback_data="adm:set_edit:binance_api_key",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text="🔐 Binance Secret",
                    callback_data="adm:set_edit:binance_api_secret",
                    style=ButtonStyle.PRIMARY,
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🌐 Прокси Binance (опц.)",
                    callback_data="adm:set_edit:binance_proxy",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"{uid_on} Binance UID",
                    callback_data="adm:pay_toggle:enable_binance_uid",
                ),
                InlineKeyboardButton(
                    text="✏️ Указать UID",
                    callback_data="adm:set_edit:binance_uid",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"{bep_on} USDT BEP-20",
                    callback_data="adm:pay_toggle:enable_bep20",
                ),
                InlineKeyboardButton(
                    text="✏️ Адрес BEP-20",
                    callback_data="adm:set_edit:bep20_address",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"{trc_on} USDT TRC-20",
                    callback_data="adm:pay_toggle:enable_trc20",
                ),
                InlineKeyboardButton(
                    text="✏️ Адрес TRC-20",
                    callback_data="adm:set_edit:trc20_address",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"{st_on} Telegram Stars",
                    callback_data="adm:pay_toggle:enable_stars",
                ),
                InlineKeyboardButton(
                    text=f"{bal_on} Внутренний баланс",
                    callback_data="adm:pay_toggle:enable_balance",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"{cb_on} CryptoBot API",
                    callback_data="adm:pay_toggle:enable_cryptobot",
                ),
                InlineKeyboardButton(
                    text="🔑 Токен CryptoBot",
                    callback_data="adm:set_edit:cryptobot_token",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"{man_on} СБП / Карта (ручной)",
                    callback_data="adm:pay_toggle:enable_manual_pay",
                ),
                InlineKeyboardButton(
                    text="🏦 Реквизиты СБП",
                    callback_data="adm:set_edit:payment_requisites",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"⭐️ Курс: {settings.get('stars_per_usd', '77')} ⭐️ / $1",
                    callback_data="adm:set_edit:stars_per_usd",
                ),
                InlineKeyboardButton(
                    text=f"₽ Курс: {settings.get('rub_per_usd', '95')} ₽ / $1",
                    callback_data="adm:set_edit:rub_per_usd",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🛡 Лимит 1 операции: {format_rub(get_max_tx_rub(settings))}",
                    callback_data="adm:set_edit:max_tx_rub",
                )
            ],
            [
                InlineKeyboardButton(
                    text="💰 Пополнить баланс юзеру по ID",
                    callback_data="adm:balance_give",
                )
            ],
            [
                InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")
            ],
        ]
    )


def build_admin_settings_kb(settings: dict[str, str]) -> InlineKeyboardMarkup:
    req_sub = "🟢 Вкл" if settings.get("require_sub") == "1" else "🔴 Выкл"
    paid_sec = "🟢 Виден" if settings.get("show_paid_section", "1") == "1" else "🔴 Скрыт"
    ce_on = "🟢 Вкл" if settings.get("use_custom_emoji", "1") == "1" else "🔴 Выкл"
    prof_home = (
        "🟢 Вкл" if settings.get("show_profile_in_home", "1") == "1" else "🔴 Выкл"
    )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✨ Кастомные эмодзи: {ce_on}",
                    callback_data="adm:set_toggle:use_custom_emoji",
                    style=ButtonStyle.PRIMARY
                    if settings.get("use_custom_emoji", "1") == "1"
                    else None,
                ),
                InlineKeyboardButton(
                    text=f"🪪 Профиль в /start: {prof_home}",
                    callback_data="adm:set_toggle:show_profile_in_home",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🔒 Подписка на канал: {req_sub}",
                    callback_data="adm:set_toggle:require_sub",
                    style=ButtonStyle.SUCCESS
                    if settings.get("require_sub") == "1"
                    else None,
                )
            ],
            [
                InlineKeyboardButton(
                    text="📢 ID/@username канала",
                    callback_data="adm:set_edit:channel_id",
                ),
                InlineKeyboardButton(
                    text="🔗 Ссылка на канал",
                    callback_data="adm:set_edit:channel_url",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🛒 Раздел «Каталог»: {paid_sec}",
                    callback_data="adm:set_toggle:show_paid_section",
                    style=ButtonStyle.PRIMARY
                    if settings.get("show_paid_section", "1") == "1"
                    else None,
                )
            ],
            [
                InlineKeyboardButton(
                    text="👋 Текст /start",
                    callback_data="adm:set_edit:welcome_text",
                ),
                InlineKeyboardButton(
                    text="🖼 Баннер /start",
                    callback_data="adm:set_photo:welcome_photo_id",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="ℹ️ Текст «О проекте»",
                    callback_data="adm:set_edit:info_text",
                ),
                InlineKeyboardButton(
                    text=f"🏷 Код: {settings.get('verification_code', '').strip() or 'выкл'}"[:30],
                    callback_data="adm:set_edit:verification_code",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Назад в админку", callback_data="adm:menu"
                )
            ],
        ]
    )


def build_admin_ref_settings_kb(settings: dict[str, str]) -> InlineKeyboardMarkup:
    r_join = settings.get("ref_join_bonus", "1")
    r_first = settings.get("ref_first_buy_bonus", "15")
    r_rep = settings.get("ref_repeat_buy_bonus", "5")
    s_first = settings.get("self_first_buy_bonus", "20")
    s_rep = settings.get("self_repeat_buy_bonus", "5")

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"👥 За приглашённого друга: +{r_join} ⭐️",
                    callback_data="adm:set_edit:ref_join_bonus",
                    style=ButtonStyle.PRIMARY,
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🔥 Рефереру за 1-ю покупку друга: +{r_first} ⭐️",
                    callback_data="adm:set_edit:ref_first_buy_bonus",
                    style=ButtonStyle.SUCCESS,
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🔄 Рефереру за след. покупки: +{r_rep} ⭐️",
                    callback_data="adm:set_edit:ref_repeat_buy_bonus",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🛍 Покупателю за 1-ю покупку: +{s_first} ⭐️",
                    callback_data="adm:set_edit:self_first_buy_bonus",
                ),
                InlineKeyboardButton(
                    text=f"🛍 За следующие: +{s_rep} ⭐️",
                    callback_data="adm:set_edit:self_repeat_buy_bonus",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🖼 Баннер раздела «Бонусная система»",
                    callback_data="adm:set_photo:bonus_banner_photo_id",
                )
            ],
            [
                InlineKeyboardButton(
                    text="➕ Начислить / списать бонусы по ID",
                    callback_data="adm:bonus_give",
                    style=ButtonStyle.PRIMARY,
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ В админку", callback_data="adm:menu"
                )
            ],
        ]
    )


def build_admin_subhelp_kb(
    settings: dict[str, str], queued_count: int = 0
) -> InlineKeyboardMarkup:
    q_badge = f" ({queued_count} 🔥)" if queued_count > 0 else " (0)"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🧪 Проверить SubHelp API",
                    callback_data="adm:subhelp_test",
                    style=ButtonStyle.SUCCESS,
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔑 SubHelp API Key",
                    callback_data="adm:set_edit:subhelp_api_key",
                    style=ButtonStyle.PRIMARY,
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"⏳ Очередь активаций{q_badge}",
                    callback_data="adm:act_queue",
                    style=ButtonStyle.SUCCESS if queued_count > 0 else None,
                )
            ],
            [
                InlineKeyboardButton(
                    text="📜 Ссылка гайда по профилю",
                    callback_data="adm:set_edit:subhelp_profile_guide_url",
                )
            ],
            [InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")],
        ]
    )


def build_admin_item_manage_kb(
    item: dict[str, Any], bot_username: str
) -> InlineKeyboardMarkup:
    item_id = item["id"]
    deep_link = f"https://t.me/{bot_username}?start=item_{item_id}"
    active_label = "🟢 Опубликован" if item.get("is_active") else "🔴 Скрыт"
    paid_label = (
        "🛒 Раздел: Каталог (в Гайды)"
        if item.get("is_paid")
        else "📘 Раздел: Гайды (в Каталог)"
    )
    stock_mode = str(item.get("stock_mode") or "unlimited")
    stock_cnt = int(item.get("stock_count") or 0)
    sub_prod = str(item.get("subhelp_product") or "gemini")
    if stock_mode == "subhelp_auto":
        mode_label = f"⚡ Режим: SubHelp API ({sub_prod} • {stock_cnt} CDK)"
    elif stock_mode == "manual_order":
        mode_label = "✋ Режим: Под заказ (ручная выдача)"
    elif stock_mode == "keys":
        mode_label = f"📦 Режим: Склад ключей ({stock_cnt} шт.)"
    else:
        mode_label = "♾ Режим: Безлимитный файл/ссылка"
    usd_str = fmt_usd(int(item.get("price_usd_cents") or 0))

    mode_row: list[InlineKeyboardButton] = [
        InlineKeyboardButton(
            text=mode_label,
            callback_data=f"adm:item_toggle_stock:{item_id}",
        )
    ]
    if stock_mode == "subhelp_auto":
        mode_row.append(
            InlineKeyboardButton(
                text=f"🧩 Продукт: {sub_prod}",
                callback_data=f"adm:item_subhelp_prod:{item_id}",
            )
        )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📦 Пополнить склад CDK / ключей" if stock_mode == "subhelp_auto" else "📦 Пополнить склад (загрузить ключи)",
                    callback_data=f"adm:stock_add:{item_id}",
                    style=ButtonStyle.SUCCESS,
                )
            ],
            [
                InlineKeyboardButton(
                    text="📣 Уведомить о пополнении",
                    callback_data=f"adm:restock_ask:{item_id}:{max(1, stock_cnt)}",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text="🔗 Ссылка для поста",
                    copy_text=CopyTextButton(text=deep_link),
                ),
            ],
            mode_row,
            [
                InlineKeyboardButton(
                    text="👁 Предпросмотр выдачи",
                    callback_data=f"adm:item_test:{item_id}",
                ),
                InlineKeyboardButton(
                    text=active_label,
                    callback_data=f"adm:item_toggle_active:{item_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=paid_label,
                    callback_data=f"adm:item_toggle_paid:{item_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"💲 Цена USD ({usd_str})",
                    callback_data=f"adm:item_edit:{item_id}:price_usd_cents",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text=f"⭐️ TG Stars ({item.get('price_stars', 0)})",
                    callback_data=f"adm:item_edit:{item_id}:price_stars",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🎁 Бонусами ({item.get('price_bonus_stars', 0)} ⭐️)",
                    callback_data=f"adm:item_edit:{item_id}:price_bonus_stars",
                ),
                InlineKeyboardButton(
                    text=f"💳 Рублями ({item.get('price_rub', 0)} ₽)",
                    callback_data=f"adm:item_edit:{item_id}:price_rub",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🏷 Оптовые скидки",
                    callback_data=f"adm:item_edit:{item_id}:bulk_discounts_json",
                ),
                InlineKeyboardButton(
                    text="📁 Инструкция к товару",
                    callback_data=f"adm:item_edit:{item_id}:instruction_text",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Название",
                    callback_data=f"adm:item_edit:{item_id}:title",
                ),
                InlineKeyboardButton(
                    text="📝 Описание",
                    callback_data=f"adm:item_edit:{item_id}:description",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📄 Текст внутри",
                    callback_data=f"adm:item_edit:{item_id}:content_text",
                ),
                InlineKeyboardButton(
                    text="📎 Файл внутри",
                    callback_data=f"adm:item_file:{item_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🖼 Обложка",
                    callback_data=f"adm:item_cover:{item_id}",
                ),
                InlineKeyboardButton(
                    text="✨ Иконка товара",
                    callback_data=f"adm:item_icon:{item_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📁 Категория",
                    callback_data=f"adm:item_cat:{item_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Удалить материал",
                    callback_data=f"adm:item_del_ask:{item_id}",
                    style=ButtonStyle.DANGER,
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Ко всем материалам", callback_data="adm:items"
                )
            ],
        ]
    )
