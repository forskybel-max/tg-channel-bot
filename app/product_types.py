from collections.abc import Mapping
from typing import Any

from app.emojis import plural_ru

STOCK_MODES: set[str] = {"keys", "accounts", "links"}
PAID_MODES: set[str] = STOCK_MODES | {"digital"}
ALL_MODES: set[str] = PAID_MODES | {"unlimited"}

PRODUCT_TYPES: dict[str, dict[str, Any]] = {
    "keys": {
        "label": "🔑 CDK / ключи",
        "short_icon": "📦",
        "forms": ("код", "кода", "кодов"),
        "plural_acc": "коды",
        "plural_gen": "кодов",
        "buy": "Купить код",
        "heading_one": "Ваш код:",
        "heading_many": "Ваши коды",
    },
    "accounts": {
        "label": "👤 Аккаунты",
        "short_icon": "👤",
        "forms": ("аккаунт", "аккаунта", "аккаунтов"),
        "plural_acc": "аккаунты",
        "plural_gen": "аккаунтов",
        "buy": "Купить аккаунт",
        "heading_one": "Данные аккаунта:",
        "heading_many": "Данные аккаунтов",
    },
    "links": {
        "label": "🔗 Ссылки (уникальные)",
        "short_icon": "🔗",
        "forms": ("ссылка", "ссылки", "ссылок"),
        "plural_acc": "ссылки",
        "plural_gen": "ссылок",
        "buy": "Купить ссылку",
        "heading_one": "Ваша ссылка:",
        "heading_many": "Ваши ссылки",
    },
    "digital": {
        "label": "📦 Цифровой товар (один для всех)",
        "short_icon": "📄",
        "forms": ("шт.", "шт.", "шт."),
        "plural_acc": "позиции",
        "plural_gen": "позиций",
        "buy": "Купить",
        "heading_one": "Ваш товар:",
        "heading_many": "Ваш товар",
    },
    "unlimited": {
        "label": "📘 Бесплатный гайд",
        "short_icon": "📘",
        "forms": ("шт.", "шт.", "шт."),
        "plural_acc": "материалы",
        "plural_gen": "материалов",
        "buy": "Забрать",
        "heading_one": "Ваш материал:",
        "heading_many": "Ваш материал",
    },
}


def mode_of(item: Mapping[str, Any] | str | None) -> str:
    """Возвращает нормализованный stock_mode товара."""
    if isinstance(item, str):
        s = item.strip()
        return s if s in ALL_MODES else "keys"
    if item is None:
        return "unlimited"
    raw = ""
    try:
        raw = str(item["stock_mode"] or "").strip()
    except (KeyError, TypeError):
        raw = ""
    if raw in ALL_MODES:
        return raw
    is_paid = False
    try:
        is_paid = bool(item["is_paid"])
    except (KeyError, TypeError):
        is_paid = False
    return "keys" if is_paid else "unlimited"


def is_stock_based(item: Mapping[str, Any] | str | None) -> bool:
    return mode_of(item) in STOCK_MODES


def is_digital(item: Mapping[str, Any] | str | None) -> bool:
    return mode_of(item) == "digital"


SKILL_TITLE_KEYWORDS: tuple[str, ...] = (
    "скилл",
    "skill",
    "reels",
    "blender",
    "voxel",
    "vox",
    "documentary",
    "montage",
    "parallax",
    "cartoon",
)


def is_skill_item(item: Mapping[str, Any] | None) -> bool:
    """Определяет, относится ли товар к категории/типу «ИИ-Скиллы»."""
    if not item:
        return False
    try:
        cat_title = str(item["category_title"] or "").strip().lower()
    except (KeyError, TypeError):
        cat_title = ""
    if cat_title == "скиллы":
        return True
    try:
        title_l = str(item["title"] or "").strip().lower()
    except (KeyError, TypeError):
        title_l = ""
    if is_digital(item) and any(kw in title_l for kw in SKILL_TITLE_KEYWORDS):
        return True
    return False


def allows_quantity(item: Mapping[str, Any] | str | None) -> bool:
    return is_stock_based(item)


def type_info(item_or_mode: Mapping[str, Any] | str | None) -> dict[str, Any]:
    return PRODUCT_TYPES[mode_of(item_or_mode)]


def type_noun(item_or_mode: Mapping[str, Any] | str | None, n: int = 1) -> str:
    forms = PRODUCT_TYPES[mode_of(item_or_mode)]["forms"]
    return plural_ru(n, forms)


def demo_payload(mode: str) -> str | None:
    m = mode_of(mode)
    if m == "keys":
        return "DEMO-CODE-XXXX"
    if m == "accounts":
        return "demo@mail.com:Pass123:JBSWY3DPEHPK3PXP"
    if m == "links":
        return "https://example.com/invite/DEMO"
    return None


def split_stock_text(raw: str) -> list[str]:
    """
    Разбирает загруженный текст на отдельные позиции склада:
    - если есть строка '---', разделяет по таким строкам (поддержка многострочных позиций);
    - иначе каждая непустая строка считается отдельной позицией.
    """
    if not raw:
        return []
    lines = raw.splitlines()
    if any(line.strip() == "---" for line in lines):
        blocks: list[str] = []
        current: list[str] = []
        for line in lines:
            if line.strip() == "---":
                block = "\n".join(current).strip()
                if block:
                    blocks.append(block)
                current = []
            else:
                current.append(line)
        block = "\n".join(current).strip()
        if block:
            blocks.append(block)
        return blocks
    return [line.strip() for line in lines if line.strip()]
