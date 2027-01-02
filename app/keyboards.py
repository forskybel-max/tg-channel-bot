import urllib.parse
from typing import Any
from aiogram.enums import ButtonStyle
from aiogram.types import (
    CopyTextButton,
    DisabledButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    SwitchInlineQueryChosenChat,
    WebAppInfo,
)

from app.config import Config, PRIVACY_POLICY_URL, SUPPORT_URL, TERMS_OF_SERVICE_URL
from app.emojis import (
    category_icon_for_button,
    ce_id,
    fmt_usd,
    item_icon_for_button,
    plural_ru,
)
from app.product_types import (
    PRODUCT_TYPES,
    allows_quantity,
    is_digital,
    is_skill_item,
    is_stock_based,
    mode_of,
)
from app.services.delivery import get_item_attachments
from app.services.exchange_rate import format_markup_pct, parse_markup_pct
from app.services.payment_gateways import (
    calculate_order_pricing,
    format_rub,
    format_usd_with_rub,
    get_max_tx_rub,
    get_rub_per_usd,
    max_qty_within_rub_limit,
)
from app.services.platega_service import get_platega_min_rub, is_platega_enabled
from app.validators import is_valid_tg_url, safe_truncate_btn_title


def _btn(
    text: str,
    emoji_key: str = "",
    fallback_prefix: str = "",
    use_ce: bool = True,
    style: ButtonStyle | None = ButtonStyle.PRIMARY,
    **kwargs: Any,
) -> InlineKeyboardButton:
    """Создает инлайн-кнопку с проверенным анимированным эмодзи (или обычным префиксом) и стилем PRIMARY."""
    btn_kwargs = dict(kwargs)
    if style is not None:
        btn_kwargs["style"] = style
    cid = ce_id(emoji_key, enabled=use_ce) if emoji_key else None
    if cid:
        return InlineKeyboardButton(text=text, icon_custom_emoji_id=cid, **btn_kwargs)
    label = f"{fallback_prefix} {text}".strip() if fallback_prefix else text
    return InlineKeyboardButton(text=label, **btn_kwargs)


make_btn = _btn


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
            style=ButtonStyle.PRIMARY,
        ),
        InlineKeyboardButton(
            text="📜 Соглашение",
            url=TERMS_OF_SERVICE_URL,
            style=ButtonStyle.PRIMARY,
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
                text="Новогодняя раздача",
                emoji_key="gift",
                fallback_prefix="🎁",
                use_ce=use_ce,
                callback_data="nav:exchange",
                style=ButtonStyle.DANGER,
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

    if is_valid_tg_url(channel_url):
        contact_row = [
            _btn(
                text="Поддержка",
                emoji_key="chat",
                fallback_prefix="💬",
                use_ce=use_ce,
                url=SUPPORT_URL,
            ),
            _btn(
                text="Наш канал",
                emoji_key="megaphone",
                fallback_prefix="📣",
                use_ce=use_ce,
                url=channel_url.strip(),
            ),
        ]
    else:
        contact_row = [
            _btn(
                text="Поддержка",
                emoji_key="chat",
                fallback_prefix="💬",
                use_ce=use_ce,
                url=SUPPORT_URL,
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
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )
    rows.extend(
        [
            [
                _btn(
                    text="Мои покупки и материалы",
                    emoji_key="pink_bags",
                    fallback_prefix="🛍",
                    use_ce=use_ce,
                    callback_data="nav:my_items",
                )
            ],
            [
                _btn(
                    text="Новогодняя раздача",
                    emoji_key="gift",
                    fallback_prefix="🎁",
                    use_ce=use_ce,
                    callback_data="nav:exchange",
                    style=ButtonStyle.DANGER,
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
                _btn(
                    text="Главное меню",
                    emoji_key="back",
                    fallback_prefix="↩",
                    use_ce=use_ce,
                    callback_data="nav:home",
                )
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_bonus_system_kb(
    ref_link: str,
    use_ce: bool = True,
    inline_enabled: bool = False,
    share_webapp_url: str = "",
) -> InlineKeyboardMarkup:
    share_text = (
        "🎁 Новогодняя раздача ИИ-подписок! Забирай ChatGPT Plus, Google AI (Gemini) "
        "и бесплатные гайды по ИИ за бонусы в боте!"
    )
    share_url = (
        f"https://t.me/share/url?url={urllib.parse.quote(ref_link)}"
        f"&text={urllib.parse.quote(share_text)}"
    )
    if is_valid_tg_url(share_webapp_url, require_https=True):
        share_btn = _btn(
            text="Поделиться карточкой",
            emoji_key="outbox",
            fallback_prefix="📤",
            use_ce=use_ce,
            web_app=WebAppInfo(url=share_webapp_url.strip()),
            style=ButtonStyle.PRIMARY,
        )
    elif inline_enabled:
        share_btn = _btn(
            text="Поделиться карточкой",
            emoji_key="outbox",
            fallback_prefix="📤",
            use_ce=use_ce,
            switch_inline_query_chosen_chat=SwitchInlineQueryChosenChat(
                query="ny",
                allow_user_chats=True,
                allow_group_chats=True,
                allow_channel_chats=True,
            ),
            style=ButtonStyle.PRIMARY,
        )
    else:
        share_btn = _btn(
            text="Поделиться карточкой",
            emoji_key="outbox",
            fallback_prefix="📤",
            use_ce=use_ce,
            url=share_url,
            style=ButtonStyle.PRIMARY,
        )

    clean_ref = (ref_link or "").strip()
    kb_rows: list[list[InlineKeyboardButton]] = []
    if clean_ref and len(clean_ref) <= 256:
        kb_rows.append(
            [
                _btn(
                    text="Скопировать ссылку",
                    emoji_key="link",
                    fallback_prefix="🔗",
                    use_ce=use_ce,
                    copy_text=CopyTextButton(text=clean_ref),
                    style=ButtonStyle.SUCCESS,
                )
            ]
        )
    kb_rows.extend(
        [
            [share_btn],
            [
                _btn(
                    text="Новогодняя раздача",
                    emoji_key="gift",
                    fallback_prefix="🎁",
                    use_ce=use_ce,
                    callback_data="nav:exchange",
                    style=ButtonStyle.DANGER,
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
                _btn(
                    text="Главное меню",
                    emoji_key="back",
                    fallback_prefix="↩",
                    use_ce=use_ce,
                    callback_data="nav:home",
                )
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=kb_rows)


def format_item_context_label(item: dict[str, Any]) -> str:
    """Добавляет понятный префикс типа/категории (например, «[Скилл] ...») в общих списках."""
    title = str(item.get("title") or "").strip()
    cat_title = str(item.get("category_title") or "").strip()
    title_l = title.lower()
    if cat_title.lower() == "скиллы":
        if "скилл" not in title_l and "skill" not in title_l:
            return f"[Скилл] {title}"
    elif is_digital(item) and cat_title:
        if cat_title.lower() not in title_l:
            return f"[{cat_title}] {title}"
    return title


def is_skill_exchange_item(item: dict[str, Any]) -> bool:
    """Определяет, относится ли бонусный товар к папке «ИИ-Скиллы», чтобы не смешивать их с подписками."""
    return is_skill_item(item)


def split_exchange_items(
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Разделяет товары обмена на (главные_призы_подписки, скиллы)."""
    sub_items: list[dict[str, Any]] = []
    skill_items: list[dict[str, Any]] = []
    for it in items:
        if is_skill_exchange_item(it):
            skill_items.append(it)
        else:
            sub_items.append(it)
    return sub_items, skill_items


def build_exchange_kb(
    items: list[dict[str, Any]], user_bonus: int, use_ce: bool = True
) -> InlineKeyboardMarkup:
    sub_items, skill_items = split_exchange_items(items)
    rows: list[list[InlineKeyboardButton]] = [
        [
            _btn(
                text="Пригласить друзей (+1 ⭐️)",
                emoji_key="users",
                fallback_prefix="👥",
                use_ce=use_ce,
                callback_data="nav:bonuses",
                style=ButtonStyle.SUCCESS,
            )
        ]
    ]

    for item in sub_items:
        cost = int(item.get("price_bonus_stars") or 0)
        b_word = plural_ru(cost, ("бонус", "бонуса", "бонусов"))
        label = str(item.get("title") or "Награда").strip()
        btn_text = f"{label} • {cost} {b_word}"[:64]
        cid, fb = item_icon_for_button(item, use_ce=use_ce)
        cb_data = f"item:view:{item['id']}:ex"
        if cid:
            btn = InlineKeyboardButton(
                text=btn_text,
                icon_custom_emoji_id=cid,
                callback_data=cb_data,
                style=ButtonStyle.PRIMARY,
            )
        else:
            btn = InlineKeyboardButton(
                text=f"{fb} {btn_text}".strip()[:64],
                callback_data=cb_data,
                style=ButtonStyle.PRIMARY,
            )
        rows.append([btn])

    if skill_items:
        min_cost = min(int(it.get("price_bonus_stars") or 0) for it in skill_items)
        gen_word = (
            "бонуса"
            if (min_cost % 10 == 1 and min_cost % 100 != 11)
            else "бонусов"
        )
        folder_text = f"ИИ-Скиллы ({len(skill_items)} шт.) • от {min_cost} {gen_word}"[:64]
        rows.append(
            [
                _btn(
                    text=folder_text,
                    emoji_key="skill_cat",
                    fallback_prefix="📁",
                    use_ce=use_ce,
                    callback_data="nav:exchange:skills",
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )

    rows.append(
        [
            _btn(
                text="Назад в меню",
                emoji_key="back",
                fallback_prefix="↩",
                use_ce=use_ce,
                callback_data="nav:home",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_exchange_skills_kb(
    skill_items: list[dict[str, Any]], use_ce: bool = True
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for item in skill_items:
        cost = int(item.get("price_bonus_stars") or 0)
        b_word = plural_ru(cost, ("бонус", "бонуса", "бонусов"))
        title = str(item.get("title") or "Скилл").strip()
        btn_text = f"{title} • {cost} {b_word}"[:64]
        cid, fb = item_icon_for_button(item, use_ce=use_ce)
        cb_data = f"item:view:{item['id']}:ex_sk"
        if cid:
            btn = InlineKeyboardButton(
                text=btn_text,
                icon_custom_emoji_id=cid,
                callback_data=cb_data,
                style=ButtonStyle.PRIMARY,
            )
        else:
            btn = InlineKeyboardButton(
                text=f"{fb} {btn_text}".strip()[:64],
                callback_data=cb_data,
                style=ButtonStyle.PRIMARY,
            )
        rows.append([btn])

    rows.append(
        [
            _btn(
                text="К раздаче",
                emoji_key="back",
                fallback_prefix="↩",
                use_ce=use_ce,
                callback_data="nav:exchange",
            ),
            _btn(
                text="Меню",
                emoji_key="home",
                fallback_prefix="🏠",
                use_ce=use_ce,
                callback_data="nav:home",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_sub_gate_kb(
    channel_url: str, retry_callback: str = "sub:check:home", use_ce: bool = True
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if is_valid_tg_url(channel_url):
        rows.append(
            [
                _btn(
                    text="Подписаться на канал",
                    emoji_key="megaphone",
                    fallback_prefix="📣",
                    use_ce=use_ce,
                    url=channel_url.strip(),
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
    page: int = 0,
    total_pages: int = 1,
    page_cb_prefix: str = "",
    show_search: bool = False,
) -> InlineKeyboardMarkup:
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    rows: list[list[InlineKeyboardButton]] = []

    for cat in categories[:80]:
        cid, fb = category_icon_for_button(cat, use_ce=use_ce)
        cat_title = str(cat.get("title") or "").strip() or "Раздел"
        cb_data = f"cat:{section}:{cat['id']}:0"
        if cid:
            btn = InlineKeyboardButton(
                text=cat_title[:64],
                icon_custom_emoji_id=cid,
                callback_data=cb_data,
                style=ButtonStyle.PRIMARY,
            )
        else:
            btn = InlineKeyboardButton(
                text=f"{fb} {cat_title}".strip()[:64],
                callback_data=cb_data,
                style=ButtonStyle.PRIMARY,
            )
        rows.append([btn])

    max_item_rows = max(0, 90 - len(rows))
    for item in items[:max_item_rows]:
        cid, fb = item_icon_for_button(item, use_ce=use_ce)
        raw_title = str(item.get("title") or "").strip() or "Без названия"
        if item.get("is_paid"):
            badge = format_price_badge(item, settings)
            sc = int(item.get("stock_count") or 0)
            stock_suffix = f" ({sc} шт.)" if (is_stock_based(item) and sc > 0) else ""
            suffix = f" • {badge}{stock_suffix}"
            btn_text = safe_truncate_btn_title(raw_title, suffix, max_len=64 if cid else 60)
        else:
            btn_text = raw_title[:64]

        if cid:
            btn = InlineKeyboardButton(
                text=btn_text,
                icon_custom_emoji_id=cid,
                callback_data=f"item:view:{item['id']}",
                style=ButtonStyle.PRIMARY,
            )
        else:
            btn = InlineKeyboardButton(
                text=f"{fb} {btn_text}".strip()[:64],
                callback_data=f"item:view:{item['id']}",
                style=ButtonStyle.PRIMARY,
            )
        rows.append([btn])

    if total_pages > 1 and page_cb_prefix:
        page = max(0, min(int(page), int(total_pages) - 1))
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="◀",
                    callback_data=f"{page_cb_prefix}:{page - 1}",
                    style=ButtonStyle.PRIMARY,
                )
            )
        nav_row.append(
            InlineKeyboardButton(
                text=f"{page + 1}/{total_pages}",
                callback_data="noop",
                style=ButtonStyle.PRIMARY,
            )
        )
        if page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text="▶",
                    callback_data=f"{page_cb_prefix}:{page + 1}",
                    style=ButtonStyle.PRIMARY,
                )
            )
        rows.append(nav_row)

    if show_search:
        rows.append(
            [
                _btn(
                    text="Поиск",
                    emoji_key="search",
                    fallback_prefix="🔎",
                    use_ce=use_ce,
                    callback_data="search:start",
                )
            ]
        )

    if in_category:
        rows.append(
            [
                _btn(
                    text="Категории",
                    emoji_key="back",
                    fallback_prefix="↩",
                    use_ce=use_ce,
                    callback_data=f"nav:{section}",
                ),
                _btn(
                    text="Главное меню",
                    emoji_key="home",
                    fallback_prefix="🏠",
                    use_ce=use_ce,
                    callback_data="nav:home",
                ),
            ]
        )
    else:
        rows.append(
            [
                _btn(
                    text="Главное меню",
                    emoji_key="back",
                    fallback_prefix="↩",
                    use_ce=use_ce,
                    callback_data="nav:home",
                )
            ]
        )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_my_items_kb(
    items: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    use_ce: bool = True,
    waiting_orders: list[dict[str, Any]] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    # 1. Оплаченные заказы в обработке
    for wo in (waiting_orders or [])[:10]:
        code = wo.get("order_code") or str(wo["id"])
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"⏳ #{code} • {wo['item_title']} (в обработке)"[:64],
                    callback_data=f"order:view:{wo['id']}",
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )
    # 2. Выданные заказы со склада (сначала фильтруем order_type == 'item', затем ограничиваем [:15])
    item_orders = [
        o for o in orders
        if o.get("order_type") == "item" and o.get("delivered_payload")
    ]
    for o in item_orders[:15]:
        code = o.get("order_code") or str(o["id"])
        qty_sfx = f" (×{o.get('quantity', 1)})"
        o_title = str(o.get("item_title") or "Заказ").strip() or "Заказ"
        rows.append(
            [
                _btn(
                    text=safe_truncate_btn_title(f"#{code} • {o_title}", qty_sfx, max_len=60),
                    emoji_key="receipt",
                    fallback_prefix="🧾",
                    use_ce=use_ce,
                    callback_data=f"order:view:{o['id']}",
                )
            ]
        )
    # 3. Бесплатные гайды и цифровые товары (digital) с открытым доступом (строго в пределах лимита Telegram 100 кнопок)
    max_accessible_rows = max(0, 90 - len(rows))
    added_items = 0
    for item in items:
        if is_stock_based(item):
            continue
        if added_items >= max_accessible_rows:
            break
        added_items += 1
        is_dig = is_digital(item)
        label = (format_item_context_label(item) or "Материал")[:64]
        if is_dig:
            ic_id, ic_fb = item_icon_for_button(item, use_ce=use_ce)
            if ic_id:
                btn = InlineKeyboardButton(
                    text=label,
                    icon_custom_emoji_id=ic_id,
                    callback_data=f"item:open:{item['id']}",
                    style=ButtonStyle.PRIMARY,
                )
            else:
                btn = InlineKeyboardButton(
                    text=f"{ic_fb} {label}"[:64],
                    callback_data=f"item:open:{item['id']}",
                    style=ButtonStyle.PRIMARY,
                )
            rows.append([btn])
        else:
            rows.append(
                [
                    _btn(
                        text=label,
                        emoji_key="grad_cap",
                        fallback_prefix="🎓",
                        use_ce=use_ce,
                        callback_data=f"item:open:{item['id']}",
                    )
                ]
            )
    rows.append(
        [
            _btn(
                text="В профиль",
                emoji_key="back",
                fallback_prefix="↩",
                use_ce=use_ce,
                callback_data="nav:profile",
            ),
            _btn(
                text="Главное меню",
                emoji_key="home",
                fallback_prefix="🏠",
                use_ce=use_ce,
                callback_data="nav:home",
            ),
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
    mode = mode_of(item)
    stock_based = is_stock_based(item)
    digital_item = is_digital(item)
    qty_allowed = allows_quantity(item)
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

    if not stock_based and has_access:
        rows.append(
            [
                _btn(
                    text="Открыть" if digital_item else "Открыть материал",
                    emoji_key="check_box",
                    fallback_prefix="✅",
                    use_ce=use_ce,
                    callback_data=f"item:open:{item_id}",
                    style=ButtonStyle.PRIMARY,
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
                    style=ButtonStyle.PRIMARY,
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
    elif stock_based or digital_item:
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
                buy_base = PRODUCT_TYPES[mode]["buy"]
                buy_text = f"{buy_base} (1 шт.)" if stock_based else buy_base
                rows.append(
                    [
                        _btn(
                            text=buy_text,
                            emoji_key="cart",
                            fallback_prefix="🛒",
                            use_ce=use_ce,
                            callback_data=f"checkout:{item_id}:1",
                            style=ButtonStyle.PRIMARY,
                        )
                    ]
                )
                if qty_allowed:
                    hard_cap = max(20, stock_count)
                    max_allowed = max_qty_within_rub_limit(
                        item, settings, hard_cap=hard_cap
                    )
                    presets = [
                        q
                        for q in (2, 3, 5, 10)
                        if q <= max_allowed
                        and calculate_order_pricing(item, q, settings)["total_rub"]
                        <= max_tx_rub
                    ]
                    if presets:
                        rows.append(
                            [
                                InlineKeyboardButton(
                                    text=f"{q} шт.",
                                    callback_data=f"checkout:{item_id}:{q}",
                                    style=ButtonStyle.PRIMARY,
                                )
                                for q in presets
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
                        style=ButtonStyle.PRIMARY,
                    )
                ]
            )
    else:
        # Бесплатный/бонусный гайд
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
                        style=ButtonStyle.PRIMARY,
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
            _btn(
                text="К товарам",
                emoji_key="back",
                fallback_prefix="↩",
                use_ce=use_ce,
                callback_data=back_callback,
            ),
            _btn(
                text="Меню",
                emoji_key="home",
                fallback_prefix="🏠",
                use_ce=use_ce,
                callback_data="nav:home",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_checkout_kb(
    item: dict[str, Any],
    quantity: int,
    settings: dict[str, str],
    user_balance_cents: int,
    user_bonus_stars: int,
    config: Config | None = None,
) -> InlineKeyboardMarkup:
    """Сетка выбора способа оплаты в экране «⚙️ Расчёт заказа» (Скрины 7 и 8)."""
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    item_id = item["id"]
    pricing = calculate_order_pricing(item, quantity, settings)
    rows: list[list[InlineKeyboardButton]] = []

    # 0. Platega (универсальная пейформа: СБП / Крипта)
    if (
        is_platega_enabled(settings, config)
        and pricing["total_rub"] >= get_platega_min_rub(settings)
    ):
        rows.append(
            [
                _btn(
                    text=f"Platega · СБП / Крипта ({format_rub(pricing['total_rub'])})",
                    emoji_key="platega",
                    fallback_prefix="💳",
                    use_ce=use_ce,
                    callback_data=f"pay:platega:{item_id}:{quantity}",
                )
            ]
        )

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
                    emoji_key="usdt",
                    fallback_prefix="💵",
                    use_ce=use_ce,
                    callback_data=f"pay:direct:trc20:{item_id}:{quantity}",
                )
            )
        if settings.get("enable_binance_uid") == "1" and settings.get("binance_uid", "").strip():
            crypto_direct_row.append(
                _btn(
                    text="UID",
                    emoji_key="binance",
                    fallback_prefix="🟡",
                    use_ce=use_ce,
                    callback_data=f"pay:direct:binance_uid:{item_id}:{quantity}",
                )
            )
        if settings.get("enable_bep20") == "1" and settings.get("bep20_address", "").strip():
            crypto_direct_row.append(
                _btn(
                    text="BEP20",
                    emoji_key="usdt",
                    fallback_prefix="💵",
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
                emoji_key="ton",
                fallback_prefix="💎",
                use_ce=use_ce,
                callback_data=f"pay:cryptobot:{item_id}:{quantity}",
            )
        )
    if auto_row:
        rows.append(auto_row)

    # 3. Внутренний баланс
    if settings.get("enable_balance", "1") == "1" and pricing["total_usd_cents"] > 0:
        bal_str = format_usd_with_rub(user_balance_cents, settings)
        rows.append(
            [
                _btn(
                    text=f"Оплатить с баланса: {bal_str}",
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

    rows.append(
        [
            _btn(
                text="Нет нужной оплаты? В поддержку",
                emoji_key="chat",
                fallback_prefix="💬",
                use_ce=use_ce,
                url=SUPPORT_URL,
                style=ButtonStyle.PRIMARY,
            )
        ]
    )

    back_label = (
        "Изменить количество"
        if allows_quantity(item)
        else "Назад к товару"
    )
    rows.append(
        [
            _btn(
                text=back_label,
                emoji_key="back",
                fallback_prefix="↩",
                use_ce=use_ce,
                callback_data=f"item:view:{item_id}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_invoice_kb(
    order_id: int,
    amount_copy: str,
    address_copy: str,
    address_label: str = "Скопировать адрес",
    pay_url: str = "",
    is_auto_check: bool = False,
    use_ce: bool = True,
    pay_emoji_key: str = "ton",
    pay_fallback: str = "💎",
) -> InlineKeyboardMarkup:
    """Клавиатура экрана «🐖 Оплата заказа #XXXX» (Скрины 7 и 9)."""
    rows: list[list[InlineKeyboardButton]] = []

    if is_valid_tg_url(pay_url):
        rows.append(
            [
                _btn(
                    text="Перейти к оплате",
                    emoji_key=pay_emoji_key,
                    fallback_prefix=pay_fallback,
                    use_ce=use_ce,
                    url=pay_url.strip(),
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )

    copy_row: list[InlineKeyboardButton] = []
    clean_amt = (amount_copy or "").strip()
    clean_addr = (address_copy or "").strip()
    if clean_amt and len(clean_amt) <= 256:
        copy_row.append(
            InlineKeyboardButton(
                text="Скопировать сумму",
                copy_text=CopyTextButton(text=clean_amt),
                style=ButtonStyle.PRIMARY,
            )
        )
    if clean_addr and len(clean_addr) <= 256:
        copy_row.append(
            InlineKeyboardButton(
                text=(address_label or "Скопировать адрес")[:64],
                copy_text=CopyTextButton(text=clean_addr),
                style=ButtonStyle.PRIMARY,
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
        [
            _btn(
                text="Назад в меню",
                emoji_key="back",
                fallback_prefix="↩",
                use_ce=use_ce,
                callback_data="nav:home",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_cancel_kb(cancel_callback: str = "nav:home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✖ Отмена",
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
    waiting_code_orders: int = 0,
) -> InlineKeyboardMarkup:
    ord_badge = f" ({pending_orders} 🔥)" if pending_orders > 0 else ""
    wait_badge = f" ({waiting_code_orders} 🔥)" if waiting_code_orders > 0 else ""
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
                    callback_data="adm:items:0",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text="📁 Категории",
                    callback_data="adm:cats",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"⏳ Ожидают выдачу{wait_badge}",
                    callback_data="adm:wait_queue",
                    style=ButtonStyle.SUCCESS if waiting_code_orders > 0 else ButtonStyle.PRIMARY,
                )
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


def build_admin_pay_settings_kb(
    settings: dict[str, str],
    config: Config | None = None,
) -> InlineKeyboardMarkup:
    pl_on = "🟢" if settings.get("enable_platega") == "1" else "🔴"
    st_on = "🟢" if settings.get("enable_stars", "1") == "1" else "🔴"
    cb_on = "🟢" if settings.get("enable_cryptobot") == "1" else "🔴"
    bal_on = "🟢" if settings.get("enable_balance", "1") == "1" else "🔴"
    trc_on = "🟢" if settings.get("enable_trc20") == "1" else "🔴"
    bep_on = "🟢" if settings.get("enable_bep20") == "1" else "🔴"
    uid_on = "🟢" if settings.get("enable_binance_uid") == "1" else "🔴"
    auto_rub_on = "🟢" if settings.get("auto_rub_rate", "1") == "1" else "🔴"
    cur_rub_rate = get_rub_per_usd(settings)
    markup_str = format_markup_pct(parse_markup_pct(settings))
    pl_min = get_platega_min_rub(settings)

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🧪 Проверить подключение Platega",
                    callback_data="adm:platega_test",
                    style=ButtonStyle.SUCCESS,
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"{pl_on} Platega (СБП / Крипта)",
                    callback_data="adm:pay_toggle:enable_platega",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text=f"₽ Мин.: {pl_min} ₽",
                    callback_data="adm:set_edit:platega_min_rub",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🆔 Platega Merchant ID",
                    callback_data="adm:set_edit:platega_merchant_id",
                ),
                InlineKeyboardButton(
                    text="🔑 Platega API Key",
                    callback_data="adm:set_edit:platega_api_secret",
                ),
            ],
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
                    text=f"{auto_rub_on} Авто-курс ₽",
                    callback_data="adm:pay_toggle:auto_rub_rate",
                ),
                InlineKeyboardButton(
                    text=f"📈 Наценка: +{markup_str}",
                    callback_data="adm:set_edit:rub_rate_markup_pct",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Обновить курс ₽",
                    callback_data="adm:rub_rate_refresh",
                ),
                InlineKeyboardButton(
                    text=f"₽ Курс: {cur_rub_rate} ₽ / $1",
                    callback_data="adm:set_edit:rub_per_usd",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"⭐️ Курс: {settings.get('stars_per_usd', '77')} ⭐️ / $1",
                    callback_data="adm:set_edit:stars_per_usd",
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
                    text="ℹ️ Текст «О проекте»",
                    callback_data="adm:set_edit:info_text",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🖼 Баннер /start",
                    callback_data="adm:set_photo:welcome_photo_id",
                ),
                InlineKeyboardButton(
                    text="🖼 Баннер Профиля",
                    callback_data="adm:set_photo:profile_photo_id",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🖼 Баннер Каталога",
                    callback_data="adm:set_photo:catalog_photo_id",
                ),
                InlineKeyboardButton(
                    text="🖼 Баннер Гайдов",
                    callback_data="adm:set_photo:guides_photo_id",
                ),
            ],
            [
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
    r_first = settings.get("ref_first_buy_bonus", "10")
    r_rep = settings.get("ref_repeat_buy_bonus", "2")
    s_first = settings.get("self_first_buy_bonus", "5")
    s_rep = settings.get("self_repeat_buy_bonus", "2")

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
                    text="🖼 Баннер «Бонусы»",
                    callback_data="adm:set_photo:bonus_banner_photo_id",
                ),
                InlineKeyboardButton(
                    text="🖼 Баннер «Раздача»",
                    callback_data="adm:set_photo:exchange_photo_id",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🖼 Баннер «Карточка репоста»",
                    callback_data="adm:set_photo:share_card_photo_id",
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


def build_admin_item_manage_kb(
    item: dict[str, Any], bot_username: str
) -> InlineKeyboardMarkup:
    item_id = item["id"]
    deep_link = f"https://t.me/{bot_username}?start=item_{item_id}"
    active_label = "🟢 Опубликован" if item.get("is_active") else "🔴 Скрыт"
    is_paid = bool(item.get("is_paid"))
    mode = mode_of(item)
    tinfo = PRODUCT_TYPES[mode]
    stock_based = is_stock_based(item)
    stock_cnt = int(item.get("stock_count") or 0)

    rows: list[list[InlineKeyboardButton]] = []
    if stock_based:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{tinfo['short_icon']} Пополнить ({stock_cnt} шт.)"[:64],
                    callback_data=f"adm:stock_add:{item_id}",
                    style=ButtonStyle.SUCCESS,
                ),
                InlineKeyboardButton(
                    text=f"🗂 Склад ({stock_cnt})"[:64],
                    callback_data=f"adm:stock_list:{item_id}:0",
                    style=ButtonStyle.PRIMARY,
                ),
            ]
        )
    else:
        att_cnt = len(get_item_attachments(item))
        files_lbl = f"📎 Файлы выдачи ({att_cnt})" if att_cnt > 0 else "📎 Файлы выдачи"
        rows.append(
            [
                InlineKeyboardButton(
                    text="📄 Текст выдачи",
                    callback_data=f"adm:item_edit:{item_id}:content_text",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text=files_lbl,
                    callback_data=f"adm:item_file:{item_id}",
                    style=ButtonStyle.PRIMARY,
                ),
            ]
        )

    if is_paid:
        rows.append(
            [
                InlineKeyboardButton(
                    text="📝 Текст и вид",
                    callback_data=f"adm:item_tab:{item_id}:text",
                ),
                InlineKeyboardButton(
                    text="💰 Цены и опт",
                    callback_data=f"adm:item_tab:{item_id}:prices",
                ),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="⚙️ Параметры",
                    callback_data=f"adm:item_tab:{item_id}:opts",
                ),
                InlineKeyboardButton(
                    text="👁 Как у клиента",
                    callback_data=f"adm:item_preview:{item_id}",
                ),
            ]
        )
        second_action = (
            InlineKeyboardButton(
                text="📣 Пополнение",
                callback_data=f"adm:restock_ask:{item_id}:{stock_cnt}",
            )
            if stock_based
            else InlineKeyboardButton(
                text="🔗 Ссылка",
                copy_text=CopyTextButton(text=deep_link),
            )
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=active_label,
                    callback_data=f"adm:item_toggle_active:{item_id}",
                ),
                second_action,
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    text="📝 Текст и вид",
                    callback_data=f"adm:item_tab:{item_id}:text",
                ),
                InlineKeyboardButton(
                    text="⚙️ Параметры",
                    callback_data=f"adm:item_tab:{item_id}:opts",
                ),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="👁 Как у клиента",
                    callback_data=f"adm:item_preview:{item_id}",
                ),
                InlineKeyboardButton(
                    text="🔗 Ссылка для поста",
                    copy_text=CopyTextButton(text=deep_link),
                ),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=active_label,
                    callback_data=f"adm:item_toggle_active:{item_id}",
                )
            ]
        )

    rows.append(
        [InlineKeyboardButton(text="⬅️ К товарам", callback_data="adm:items:0")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_admin_item_text_kb(item: dict[str, Any]) -> InlineKeyboardMarkup:
    item_id = item["id"]
    is_paid = bool(item.get("is_paid"))
    stock_based = is_stock_based(item)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="✏️ Название",
                callback_data=f"adm:item_edit:{item_id}:title",
            ),
            InlineKeyboardButton(
                text="📝 Описание",
                callback_data=f"adm:item_edit:{item_id}:description",
                style=ButtonStyle.PRIMARY,
            ),
        ],
        [
            InlineKeyboardButton(
                text="🖼 Обложка",
                callback_data=f"adm:item_cover:{item_id}",
            ),
            InlineKeyboardButton(
                text="✨ Иконка",
                callback_data=f"adm:item_icon:{item_id}",
            ),
        ],
    ]
    if is_paid:
        rows.append(
            [
                InlineKeyboardButton(
                    text="📋 Инструкция",
                    callback_data=f"adm:item_edit:{item_id}:instruction_text",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="🌐 Ссылка активации",
                    callback_data=f"adm:item_edit:{item_id}:activation_url",
                ),
                InlineKeyboardButton(
                    text="📖 Ссылка-инструкция",
                    callback_data=f"adm:item_edit:{item_id}:guide_url",
                ),
            ]
        )
    if not stock_based:
        att_cnt = len(get_item_attachments(item))
        files_lbl = f"📎 Файлы выдачи ({att_cnt})" if att_cnt > 0 else "📎 Файлы выдачи"
        rows.append(
            [
                InlineKeyboardButton(
                    text="📄 Текст выдачи",
                    callback_data=f"adm:item_edit:{item_id}:content_text",
                ),
                InlineKeyboardButton(
                    text=files_lbl,
                    callback_data=f"adm:item_file:{item_id}",
                ),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="👁 Как у клиента",
                callback_data=f"adm:item_preview:{item_id}",
            ),
            InlineKeyboardButton(
                text="⬅️ К товару",
                callback_data=f"adm:item:{item_id}",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_admin_item_prices_kb(item: dict[str, Any]) -> InlineKeyboardMarkup:
    item_id = item["id"]
    usd_str = fmt_usd(int(item.get("price_usd_cents") or 0))
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"💲 USD ({usd_str})",
                callback_data=f"adm:item_edit:{item_id}:price_usd_cents",
                style=ButtonStyle.PRIMARY,
            ),
            InlineKeyboardButton(
                text=f"💳 Рубли ({item.get('price_rub', 0)} ₽)",
                callback_data=f"adm:item_edit:{item_id}:price_rub",
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"⭐️ Stars ({item.get('price_stars', 0)})",
                callback_data=f"adm:item_edit:{item_id}:price_stars",
            ),
            InlineKeyboardButton(
                text=f"🎁 Бонусы ({item.get('price_bonus_stars', 0)} ⭐️)",
                callback_data=f"adm:item_edit:{item_id}:price_bonus_stars",
            ),
        ],
    ]
    if is_stock_based(item):
        rows.append(
            [
                InlineKeyboardButton(
                    text="🏷 Оптовые скидки",
                    callback_data=f"adm:item_edit:{item_id}:bulk_discounts_json",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="⬅️ К товару", callback_data=f"adm:item:{item_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_admin_item_opts_kb(
    item: dict[str, Any], bot_username: str
) -> InlineKeyboardMarkup:
    item_id = item["id"]
    is_paid = bool(item.get("is_paid"))
    mode = mode_of(item)
    tinfo = PRODUCT_TYPES[mode]
    sort_ord = int(item.get("sort_order") or 0)
    deep_link = f"https://t.me/{bot_username}?start=item_{item_id}"
    paid_label = "📘 В Гайды" if is_paid else "🛒 В Каталог"

    rows: list[list[InlineKeyboardButton]] = []
    if is_paid:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🔄 Тип: {tinfo['label']}"[:64],
                    callback_data=f"adm:item_type:{item_id}",
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text="📁 Категория",
                    callback_data=f"adm:item_cat:{item_id}",
                ),
                InlineKeyboardButton(
                    text=f"🔢 Позиция ({sort_ord})",
                    callback_data=f"adm:item_edit:{item_id}:sort_order",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=paid_label,
                    callback_data=f"adm:item_toggle_paid:{item_id}",
                ),
                InlineKeyboardButton(
                    text="👁 Тест выдачи",
                    callback_data=f"adm:item_test:{item_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔗 Ссылка для поста",
                    copy_text=CopyTextButton(text=deep_link),
                ),
                InlineKeyboardButton(
                    text="📑 Дублировать",
                    callback_data=f"adm:item_dup:{item_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Удалить товар",
                    callback_data=f"adm:item_del_ask:{item_id}",
                    style=ButtonStyle.DANGER,
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К товару",
                    callback_data=f"adm:item:{item_id}",
                )
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_wizard_preview_kb(has_icon: bool = False) -> InlineKeyboardMarkup:
    icon_btn_text = "✨ Изменить иконку" if has_icon else "✨ Задать иконку"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🚀 Опубликовать",
                    callback_data="adm:nc_save:1",
                    style=ButtonStyle.SUCCESS,
                ),
                InlineKeyboardButton(
                    text="💾 Сохранить скрытым",
                    callback_data="adm:nc_save:0",
                    style=ButtonStyle.PRIMARY,
                ),
            ],
            [
                InlineKeyboardButton(
                    text=icon_btn_text,
                    callback_data="adm:nc_icon",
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
