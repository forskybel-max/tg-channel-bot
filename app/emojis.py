from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

# Все custom_emoji_id ВИЗУАЛЬНО ПРОВЕРЕНЫ по превью из Telegram API
# Наборы: NewsEmoji, FinanceEmoji, BirthdayCollection, Topics, RestrictedEmoji
CUSTOM_EMOJI_MAP: dict[str, tuple[str, str]] = {
    # ЕДИНАЯ ЗОЛОТАЯ ЗВЕЗДА ВЕЗДЕ (NewsEmoji) — без розовых и падающих звёзд!
    "star": ("5438496463044752972", "⭐️"),
    # Главное меню и профиль (1-в-1 как в SubStore)
    "id_card": ("5445353829304387411", "💳"),          # голубая карточка (FinanceEmoji)
    "money_bag": ("5224257782013769471", "💰"),         # зелёный мешочек с жёлтым бантом (BirthdayCollection)
    "shield": ("5197288647275071607", "🛡"),            # голубой щит с белой галочкой (FinanceEmoji)
    "arrow_down": ("5406745015365943482", "⬇️"),        # синяя стрелка вниз (NewsEmoji)
    "grad_cap": ("5357419403325481346", "🎓"),          # шапка выпускника (Topics)
    "cart": ("5312361253610475399", "🛒"),              # тележка каталога (FinanceEmoji)
    "exchange": ("5471899089425667918", "💱"),          # обмен $ <-> TON (RestrictedEmoji)
    "exchange_fx": ("5402186569006210455", "💱"),       # обмен валют $ <-> ¥ (NewsEmoji)
    # Рефералы и уведомления (исправлена ракета и зелёная галочка!)
    "rocket": ("5445284980978621387", "🚀"),            # классическая анимированная ракета (RestrictedEmoji)
    "check_box": ("5427009714745517609", "✅"),         # яркая зелёная галочка в квадрате (RestrictedEmoji)
    "check": ("5206607081334906820", "✔️"),             # зелёная галочка (NewsEmoji)
    "cross": ("5210952531676504517", "❌"),             # красный крестик (NewsEmoji)
    "coin": ("5264713049637409446", "🪙"),              # рука с золотой монетой (FinanceEmoji)
    # Продажи, расчёт заказа, счета, пополнение (Скрины 6, 7, 8, 9)
    "dollar": ("5197434882321567830", "💲"),            # зелёный знак $ (FinanceEmoji)
    "gear": ("5341715473882955310", "⚙️"),              # шестерёнка (NewsEmoji)
    "green_dot": ("5416081784641168838", "🟢"),         # зелёная точка (NewsEmoji)
    "red_dot": ("5411225014148014586", "🔴"),           # красная точка (NewsEmoji)
    "chart": ("5231200819986047254", "📊"),             # цветная диаграмма Итого (NewsEmoji)
    "pig": ("5312123810638483121", "🐖"),               # золотая свинка-копилка для счёта (FinanceEmoji)
    "warn": ("5447644880824181073", "⚠️"),              # жёлтый треугольник предупреждения (NewsEmoji)
    "key": ("5330115548900501467", "🔑"),               # золотой ключ инструкции (RestrictedEmoji)
    "megaphone": ("5309984423003823246", "📣"),         # золотой мегафон (Topics)
    "speaker": ("5388632425314140043", "🔊"),           # динамик пополнения (NewsEmoji)
    "folder": ("5357315181649076022", "📁"),            # папка (Topics)
    "tag": ("5240228673738527951", "🏷"),               # бирка скидки (FinanceEmoji)
    "receipt": ("5444856076954520455", "🧾"),           # чек истории (FinanceEmoji)
    "loop": ("5264727218734524899", "🔄"),              # обновить / проверить оплату (RestrictedEmoji)
    # Прочие разделы и карточки
    "gift": ("5449800250032143374", "🎁"),              # красно-золотой подарок (BirthdayCollection)
    "pink_bags": ("5451937962629544243", "🛍"),         # пакеты покупок (BirthdayCollection)
    "sparkle": ("5451636889717062286", "✨"),           # искры (BirthdayCollection)
    "party": ("5193018401810822951", "🎉"),             # хлопушка (BirthdayCollection)
    "diamond": ("5427168083074628963", "💎"),           # бриллиант (NewsEmoji)
    "chat": ("5443038326535759644", "💬"),              # голубые облачка чата (NewsEmoji)
    "link": ("5271604874419647061", "🔗"),              # ссылка (NewsEmoji)
    "outbox": ("5445355530111437729", "📤"),            # поделиться (FinanceEmoji)
    "inbox": ("5443127283898405358", "📥"),             # скачать / забрать (FinanceEmoji)
    "laptop": ("5193177581888755275", "💻"),            # ноутбук (FinanceEmoji)
    "shush": ("5431609822288033666", "🤫"),             # тссс (NewsEmoji)
    "info": ("5334544901428229844", "ℹ️"),              # инфо (NewsEmoji)
    "lock": ("5296369303661067030", "🔒"),              # замок (NewsEmoji)
    "free": ("5406756500108501710", "🆓"),              # бесплатно (NewsEmoji)
    "fire": ("5424972470023104089", "🔥"),              # огонь (NewsEmoji)
    "home": ("5416041192905265756", "🏠"),              # домик (NewsEmoji)
    "books": ("5350481781306958339", "📚"),             # книги (Topics)
    "book": ("5226512880362332956", "📖"),              # книга (RestrictedEmoji)
    "users": ("5372926953978341366", "👥"),             # друзья (RestrictedEmoji)
    "user": ("5373012449597335010", "👤"),              # юзер (RestrictedEmoji)
    "plus": ("5397916757333654639", "➕"),              # плюс (NewsEmoji)
    "google": ("5796314805564346672", "💎"),            # Google One / Google AI (из SubStore)
}


def item_icon_key(item: dict) -> tuple[str, str]:
    """Возвращает (emoji_key, fallback) для карточки и кнопок товара/гайда."""
    if not item.get("is_paid"):
        return "grad_cap", "🎓"
    title_l = str(item.get("title") or "").lower()
    if "google" in title_l or "gemini" in title_l:
        return "google", "💎"
    return "diamond", "💎"


def item_icon_html(item: dict, use_ce: bool = True) -> str:
    """Возвращает HTML-иконку товара (персональный icon_emoji_id или стандартный фоллбэк)."""
    custom = str(item.get("icon_emoji_id") or "").strip()
    if custom:
        if custom.isdigit():
            if use_ce:
                return f'<tg-emoji emoji-id="{custom}">💎</tg-emoji>'
            return "💎" if item.get("is_paid") else "🎓"
        return custom
    key, _ = item_icon_key(item)
    return ce(key, use_ce)


def item_icon_for_button(item: dict, use_ce: bool = True) -> tuple[str | None, str]:
    """Возвращает (icon_custom_emoji_id, fallback_prefix) для InlineKeyboardButton."""
    custom = str(item.get("icon_emoji_id") or "").strip()
    if custom:
        if custom.isdigit():
            return (custom if use_ce else None), ("💎" if item.get("is_paid") else "🎓")
        return None, custom
    key, fb = item_icon_key(item)
    return ce_id(key, enabled=use_ce), fb


def category_icon_for_button(cat: dict, use_ce: bool = True) -> tuple[str | None, str]:
    """Возвращает (icon_custom_emoji_id, fallback_prefix) для кнопки категории."""
    raw_icon = str(cat.get("icon") or "").strip()
    if raw_icon:
        if raw_icon.isdigit() and len(raw_icon) >= 10:
            return (raw_icon if use_ce else None), "📁"
        return None, raw_icon
    is_shop = cat.get("section") == "shop"
    key = "pink_bags" if is_shop else "folder"
    fb = "🛍" if is_shop else "📁"
    return ce_id(key, enabled=use_ce), fb


def category_icon_html(cat: dict, use_ce: bool = True) -> str:
    """Возвращает HTML-иконку категории для заголовка экрана."""
    raw_icon = str(cat.get("icon") or "").strip()
    if raw_icon:
        if raw_icon.isdigit() and len(raw_icon) >= 10:
            if use_ce:
                return f'<tg-emoji emoji-id="{raw_icon}">📁</tg-emoji>'
            return "📁"
        return raw_icon
    key = "pink_bags" if cat.get("section") == "shop" else "folder"
    return ce(key, use_ce)


def ce(key: str, enabled: bool = True) -> str:
    """Возвращает HTML-тег анимированного кастомного эмодзи <tg-emoji> или обычный эмодзи."""
    cid, fallback = CUSTOM_EMOJI_MAP.get(key, ("", "•"))
    if not enabled or not cid:
        return fallback
    return f'<tg-emoji emoji-id="{cid}">{fallback}</tg-emoji>'


def ce_id(key: str, enabled: bool = True) -> str | None:
    """Возвращает ID кастомного эмодзи для поля icon_custom_emoji_id кнопки."""
    if not enabled:
        return None
    cid, _ = CUSTOM_EMOJI_MAP.get(key, ("", ""))
    return cid or None


def plural_ru(n: int, forms: tuple[str, str, str]) -> str:
    """Русское склонение: plural_ru(1, ('бонус', 'бонуса', 'бонусов')) -> 'бонус'."""
    n_abs = abs(int(n))
    n100 = n_abs % 100
    n10 = n_abs % 10
    if 11 <= n100 <= 19:
        return forms[2]
    if n10 == 1:
        return forms[0]
    if 2 <= n10 <= 4:
        return forms[1]
    return forms[2]


def fmt_usd(cents: int) -> str:
    """Форматирует центы в аккуратную строку USD: 300 -> '$3', 270 -> '$2.70', 0 -> '$0.00'."""
    if cents == 0:
        return "$0.00"
    dollars = cents / 100.0
    if cents % 100 == 0:
        return f"${int(dollars)}"
    return f"${dollars:.2f}"


def strip_custom_emoji_from_markup(
    markup: InlineKeyboardMarkup | None,
) -> InlineKeyboardMarkup | None:
    """Убирает icon_custom_emoji_id со всех кнопок (авто-фоллбэк, если у владельца бота нет TG Premium)."""
    if markup is None:
        return None
    new_rows: list[list[InlineKeyboardButton]] = []
    for row in markup.inline_keyboard:
        new_row: list[InlineKeyboardButton] = []
        for btn in row:
            data = btn.model_dump(exclude_none=True)
            data.pop("icon_custom_emoji_id", None)
            new_row.append(InlineKeyboardButton(**data))
        new_rows.append(new_row)
    return InlineKeyboardMarkup(inline_keyboard=new_rows)
