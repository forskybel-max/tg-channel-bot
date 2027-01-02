import asyncio
import logging
import math
from datetime import datetime, timezone
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

DEFAULT_RUB_MARKUP_PCT = 5.0
MIN_SANE_USD_RUB = 30.0
MAX_SANE_USD_RUB = 500.0


def parse_markup_pct(settings: dict[str, str]) -> float:
    """Читает процент наценки к рыночному курсу USD->RUB (0..50%, по умолчанию 5%)."""
    raw = str(settings.get("rub_rate_markup_pct", str(DEFAULT_RUB_MARKUP_PCT)) or "").strip()
    raw = raw.replace("%", "").replace(",", ".")
    if not raw:
        return DEFAULT_RUB_MARKUP_PCT
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_RUB_MARKUP_PCT
    return max(0.0, min(50.0, val))


def parse_live_base_rate(settings: dict[str, str]) -> float | None:
    raw = str(settings.get("rub_live_base", "") or "").strip().replace(",", ".")
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if MIN_SANE_USD_RUB <= val <= MAX_SANE_USD_RUB:
        return val
    return None


def compute_favorable_rub_rate(base_rate: float, markup_pct: float) -> int:
    """
    Считает курс USD->RUB в пользу продавца:
    рыночный курс + наценка (%), округление строго вверх до целого рубля.
    """
    pct = max(0.0, min(50.0, float(markup_pct)))
    raw = float(base_rate) * (1.0 + pct / 100.0)
    return max(1, math.ceil(raw - 1e-9))


def format_markup_pct(pct: float) -> str:
    if abs(pct - round(pct)) < 1e-6:
        return f"{int(round(pct))}%"
    return f"{pct:.1f}%"


async def _fetch_from_cbr(session: aiohttp.ClientSession) -> tuple[float, str] | None:
    url = "https://www.cbr-xml-daily.ru/daily_json.js"
    async with session.get(url) as resp:
        if resp.status != 200:
            return None
        data = await resp.json(content_type=None)
        usd = (data.get("Valute") or {}).get("USD") or {}
        val = float(usd.get("Value") or 0)
        if MIN_SANE_USD_RUB <= val <= MAX_SANE_USD_RUB:
            return val, "ЦБ РФ"
    return None


async def _fetch_from_er_api(session: aiohttp.ClientSession) -> tuple[float, str] | None:
    url = "https://open.er-api.com/v6/latest/USD"
    async with session.get(url) as resp:
        if resp.status != 200:
            return None
        data = await resp.json(content_type=None)
        val = float((data.get("rates") or {}).get("RUB") or 0)
        if MIN_SANE_USD_RUB <= val <= MAX_SANE_USD_RUB:
            return val, "ExchangeRate-API"
    return None


async def _fetch_from_jsdelivr(session: aiohttp.ClientSession) -> tuple[float, str] | None:
    url = "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/usd.json"
    async with session.get(url) as resp:
        if resp.status != 200:
            return None
        data = await resp.json(content_type=None)
        val = float((data.get("usd") or {}).get("rub") or 0)
        if MIN_SANE_USD_RUB <= val <= MAX_SANE_USD_RUB:
            return val, "CurrencyAPI"
    return None


async def fetch_live_usd_rub_rate(timeout_sec: int = 10) -> tuple[float, str] | None:
    """
    Получает актуальный курс USD->RUB из нескольких независимых источников одновременно.
    При наличии 2+ ответов берёт медиану (защита от единичного битого/скомпрометированного фида).
    """
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    fetchers = (_fetch_from_cbr, _fetch_from_er_api, _fetch_from_jsdelivr)
    valid: list[tuple[float, str]] = []
    async with aiohttp.ClientSession(timeout=timeout) as session:
        results = await asyncio.gather(
            *(fn(session) for fn in fetchers),
            return_exceptions=True,
        )
        for fn, res in zip(fetchers, results):
            if isinstance(res, Exception):
                logger.debug("Источник курса %s недоступен: %s", fn.__name__, res)
            elif res is not None:
                valid.append(res)
    if not valid:
        return None
    if len(valid) == 1:
        return valid[0]
    valid.sort(key=lambda pair: pair[0])
    mid = len(valid) // 2
    if len(valid) == 2:
        avg_val = (valid[0][0] + valid[1][0]) / 2.0
        return avg_val, f"{valid[0][1]}+{valid[1][1]}"
    return valid[mid]


async def refresh_rub_rate_in_db(
    db: Any,
    *,
    force: bool = False,
) -> dict[str, Any] | None:
    """
    Обновляет актуальный курс USD->RUB в bot_settings.
    Если auto_rub_rate включён (или force=True), пересчитывает rub_per_usd с наценкой в пользу продавца.
    """
    settings = await db.get_all_settings()
    auto_on = settings.get("auto_rub_rate", "1") == "1"
    if not auto_on and not force:
        return None

    fetched = await fetch_live_usd_rub_rate()
    if not fetched:
        logger.warning("Не удалось получить актуальный курс USD->RUB ни из одного источника.")
        return None

    base_rate, source = fetched
    markup_pct = parse_markup_pct(settings)
    effective_rub = compute_favorable_rub_rate(base_rate, markup_pct)
    updated_at = datetime.now(timezone.utc).strftime("%d.%m %H:%M UTC")

    await db.set_setting("rub_live_base", f"{base_rate:.2f}")
    await db.set_setting("rub_live_source", source)
    await db.set_setting("rub_live_updated_at", updated_at)
    if auto_on or force:
        await db.set_setting("rub_per_usd", str(effective_rub))

    logger.info(
        "Курс USD->RUB обновлён: рынок %.2f ₽ (%s) + %s -> %d ₽/$",
        base_rate,
        source,
        format_markup_pct(markup_pct),
        effective_rub,
    )
    return {
        "base_rate": base_rate,
        "source": source,
        "markup_pct": markup_pct,
        "effective_rub": effective_rub,
        "updated_at": updated_at,
    }


async def rub_rate_watcher_task(db: Any, interval_sec: int = 1800) -> None:
    """Фоновое обновление актуального курса USD->RUB каждые 30 минут."""
    logger.info("Фоновое обновление курса USD->RUB запущено (интервал %d сек).", interval_sec)
    while True:
        await asyncio.sleep(interval_sec)
        try:
            await refresh_rub_rate_in_db(db)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Ошибка фонового обновления курса USD->RUB: %s", exc)
