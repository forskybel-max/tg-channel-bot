"""Единые безопасные валидаторы и парсеры входных данных (URL, числа, bulk-скидки, .txt)."""
from __future__ import annotations

import math
import re
import urllib.parse
from typing import Any

INT32_MAX = 2_147_483_647
INT32_MIN = -2_147_483_648

_BULK_PAIR_RE = re.compile(r"(\d+)\s*:\s*([0-9]+(?:[.,][0-9]+)?)")
_CUSTOM_EMOJI_ID_MIN_LEN = 10


def is_ascii_digits(raw: str | None) -> bool:
    s = (raw or "").strip()
    return bool(s) and s.isascii() and s.isdigit()


def parse_pos_int(raw: str | None, *, max_val: int = INT32_MAX) -> int | None:
    """Парсит строго положительное ASCII-целое в пределах 1..max_val (без падений на '²' и int32 overflow)."""
    s = (raw or "").strip()
    if not (s and s.isascii() and s.isdigit()):
        return None
    val = int(s)
    if val < 1 or val > max_val:
        return None
    return val


def parse_nonneg_int(raw: str | None, *, max_val: int = INT32_MAX) -> int | None:
    """Парсит неотрицательное ASCII-целое в пределах 0..max_val."""
    s = (raw or "").strip()
    if not (s and s.isascii() and s.isdigit()):
        return None
    val = int(s)
    if val < 0 or val > max_val:
        return None
    return val


def parse_signed_int32(raw: str | None, *, min_val: int = INT32_MIN, max_val: int = INT32_MAX) -> int | None:
    """Парсит целое со знаком (+/-), отклоняя '--50', '²' и выход за int32."""
    s = (raw or "").strip()
    if not s or not s.isascii():
        return None
    sign = 1
    if s[0] == "-":
        sign = -1
        s = s[1:]
    elif s[0] == "+":
        s = s[1:]
    if not s or not s.isdigit():
        return None
    val = sign * int(s)
    if val < min_val or val > max_val:
        return None
    return val


def parse_finite_float(raw: str | None) -> float | None:
    """Парсит конечное число с плавающей точкой (отклоняет nan, inf, -inf, 1e309)."""
    s = (raw or "").strip().replace(",", ".").replace(" ", "").replace("$", "")
    if not s:
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return val


def parse_usd_to_cents_safe(raw: str | None, *, max_cents: int = INT32_MAX) -> int | None:
    """Парсит сумму USD в центы (0..max_cents). Безопасен к inf/nan/overflow."""
    val = parse_finite_float(raw)
    if val is None or val < 0:
        return None
    cents = round(val * 100)
    if cents < 0 or cents > max_cents:
        return None
    return int(cents)


def is_valid_tg_url(url: str | None, *, require_https: bool = False) -> bool:
    """Строгая проверка URL для Telegram InlineKeyboardButton(url=...) / WebAppInfo."""
    s = (url or "").strip()
    if not s or len(s) > 2048:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ch in "<>\"'`" for ch in s):
        return False
    try:
        parsed = urllib.parse.urlparse(s)
    except ValueError:
        return False
    allowed_schemes = ("https",) if require_https else ("http", "https", "tg")
    if parsed.scheme.lower() not in allowed_schemes:
        return False
    if parsed.scheme.lower() in ("http", "https"):
        host = parsed.hostname or ""
        if not host or "." not in host:
            return False
    elif not parsed.netloc and not parsed.path:
        return False
    return True


def normalize_channel_url(raw: str | None) -> str | None:
    """
    Нормализует ввод админа для channel_url:
    - '@mychannel' -> 'https://t.me/mychannel'
    - 't.me/mychannel' -> 'https://t.me/mychannel'
    - 'https://t.me/+invite' -> валидно
    Возвращает None если ссылка невалидна.
    """
    s = (raw or "").strip()
    if not s:
        return None
    if s.startswith("@") and len(s) > 1 and not any(ch.isspace() for ch in s):
        cand = f"https://t.me/{s[1:]}"
        return cand if is_valid_tg_url(cand) else None
    if s.lower().startswith("t.me/") and not any(ch.isspace() for ch in s):
        cand = f"https://{s}"
        return cand if is_valid_tg_url(cand) else None
    return s if is_valid_tg_url(s) else None


def is_valid_custom_emoji_id(raw: str | None) -> bool:
    s = (raw or "").strip()
    return bool(s) and s.isascii() and s.isdigit() and len(s) >= _CUSTOM_EMOJI_ID_MIN_LEN


def parse_bulk_discounts_input(raw: str | None, *, max_cents: int = INT32_MAX) -> tuple[list[dict[str, int]] | None, str]:
    """
    Надёжный парсер оптовых скидок, поддерживающий как точку ('5:2.70, 10:2.30'),
    так и русскую запятую ('5:2,70, 10:2,30' или '5:2,70; 10:2,30').
    Отклоняет min_qty < 2, нулевые/отрицательные цены, дубли и мусор.
    """
    text = (raw or "").strip()
    if not text:
        return None, "Пустой ввод."

    # Заменяем разделитель пар: перенос строки, ';', или запятую/пробел ПЕРЕД следующей парой '<цифры>:'
    normalized = re.sub(r"[\n;]+", "|", text)
    normalized = re.sub(r"[,\s]+(?=\d+\s*:)", "|", normalized)
    chunks = [c.strip() for c in normalized.split("|") if c.strip()]
    if not chunks:
        return None, "Не найдено ни одного порога скидки."

    seen_qty: set[int] = set()
    parsed: list[dict[str, int]] = []
    for chunk in chunks:
        if ":" not in chunk:
            return None, f"Неверный фрагмент «{chunk[:30]}». Ожидается формат количество:цена."
        q_s, p_s = chunk.split(":", 1)
        mq = parse_pos_int(q_s, max_val=100_000)
        if mq is None or mq < 2:
            return None, f"Количество должно быть целым числом >= 2 (получено «{q_s.strip()[:20]}»)."
        if mq in seen_qty:
            return None, f"Дублируется порог количества {mq}."
        cents = parse_usd_to_cents_safe(p_s, max_cents=max_cents)
        if cents is None or cents <= 0:
            return None, f"Некорректная цена «{p_s.strip()[:20]}» для порога {mq}+."
        seen_qty.add(mq)
        parsed.append({"min_qty": mq, "price_cents": cents})

    parsed.sort(key=lambda d: d["min_qty"])
    return parsed, ""


def decode_stock_bytes(raw_bytes: bytes) -> tuple[str | None, str]:
    """
    Безопасно декодирует загруженный .txt файл со складом:
    - отклоняет пустые файлы и бинарные файлы (NUL-байты, PDF/ZIP/PNG/JPEG сигнатуры);
    - снимает UTF-8 BOM (utf-8-sig);
    - поддерживает Windows-1251 (cp1251) fallback без молчаливой порчи в U+FFFD.
    """
    if not raw_bytes:
        return None, "Файл пустой."
    if b"\x00" in raw_bytes:
        return None, "Файл выглядит бинарным (содержит NUL-байты). Загрузите текстовый .txt файл."
    binary_sigs = (b"PK\x03\x04", b"%PDF-", b"\x89PNG", b"\xff\xd8\xff", b"Rar!", b"\x1f\x8b")
    if any(raw_bytes.startswith(sig) for sig in binary_sigs):
        return None, "Загружен не текстовый файл (архив/PDF/изображение). Отправьте обычный .txt файл."
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw_bytes.decode("cp1251")
        except UnicodeDecodeError:
            return None, "Не удалось прочитать кодировку файла. Сохраните .txt в UTF-8 или Windows-1251."
    if "\x00" in text:
        return None, "Файл содержит недопустимые бинарные символы."
    return text, ""


def escape_ilike(query: str) -> str:
    """Экранирует спецсимволы PostgreSQL ILIKE (\\, %, _)."""
    return query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def safe_truncate_btn_title(title: str, suffix: str = "", *, max_len: int = 64) -> str:
    """Усекает название кнопки ДО добавления суффикса (цены/остатка), чтобы суффикс никогда не обрезался."""
    clean_title = (title or "").strip() or "Без названия"
    if not suffix:
        return clean_title[:max_len]
    avail = max_len - len(suffix)
    if avail <= 3:
        return f"{clean_title}{suffix}"[:max_len]
    if len(clean_title) > avail:
        clean_title = clean_title[: avail - 1].rstrip() + "…"
    return f"{clean_title}{suffix}"


def decode_delivered_payload(raw_payload: str | None, *, quantity: int = 1) -> list[str]:
    """
    Восстанавливает список выданных позиций из orders.delivered_payload:
    - поддерживает новый JSON-формат (сохраняет многострочные позиции 1-в-1);
    - поддерживает legacy-формат ('\\n'.join), не дробя одиночную многострочную позицию при quantity==1.
    """
    raw = (raw_payload or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            import json
            loaded = json.loads(raw)
            if isinstance(loaded, list) and all(isinstance(x, str) for x in loaded):
                return [x.strip() for x in loaded if x.strip()]
        except Exception:
            pass
    if int(quantity or 1) <= 1:
        return [raw]
    return [k for k in raw.splitlines() if k.strip()]


def encode_delivered_payload(keys: list[str]) -> str:
    """Кодирует выданные позиции в orders.delivered_payload (JSON если есть переносы строк внутри позиции, иначе '\\n')."""
    clean = [k.strip() for k in keys if k and k.strip()]
    if not clean:
        return ""
    if any("\n" in k or k.startswith("[") for k in clean):
        import json
        return json.dumps(clean, ensure_ascii=False)
    return "\n".join(clean)
