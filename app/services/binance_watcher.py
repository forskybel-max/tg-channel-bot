import asyncio
import html
import logging
from datetime import timezone
from typing import Any

from aiogram import Bot

from app.config import Config
from app.database import Database
from app.emojis import ce, fmt_usd
from app.services.delivery import deliver_item_content, notify_admins_missing_codes
from app.services.payment_gateways import (
    BinanceClient,
    BinanceGeoBlockError,
    format_milli_usdt,
    format_usd_with_rub,
)

logger = logging.getLogger(__name__)

BINANCE_METHODS = ("binance_uid", "bep20", "trc20")


async def _deliver_completed_binance_order(
    bot: Bot,
    db: Database,
    config: Config,
    order: dict[str, Any],
    keys: list[str],
) -> None:
    """Убирает старое сообщение со счётом, начисляет бонусы и отправляет товар/баланс покупателю."""
    settings = await db.get_all_settings()
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    user_id = int(order["user_id"])

    # Удаляем старый экран счёта, если сохранён message_id
    inv_chat = order.get("invoice_chat_id")
    inv_msg = order.get("invoice_message_id")
    if inv_chat and inv_msg:
        try:
            await bot.delete_message(chat_id=int(inv_chat), message_id=int(inv_msg))
        except Exception:
            pass

    delivery_status = str(order.get("delivery_status") or "delivered")
    missing_count = int(order.get("missing_count") or 0)

    if order.get("order_type") == "topup":
        item = None
        u = await db.get_user(user_id)
        amt_cents = int(order["amount"])
        bal_cents = int(u["balance_cents"]) if u else amt_cents
        try:
            await bot.send_message(
                chat_id=user_id,
                text=(
                    f"{ce('check_box', use_ce)} <b>Баланс автоматически пополнен на {format_usd_with_rub(amt_cents, settings)}!</b>\n\n"
                    f"Счёт: <code>#{order['order_code']}</code>\n"
                    f"{ce('money_bag', use_ce)} Текущий баланс: <b>{format_usd_with_rub(bal_cents, settings)}</b>"
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass
    else:
        from app.handlers.payments import notify_purchase_bonuses

        item = (
            await db.get_item(int(order["item_id"]))
            if order.get("item_id")
            else None
        )
        buyer_bonus = await notify_purchase_bonuses(
            bot, db, user_id, order_id=int(order["id"])
        )
        if item:
            try:
                await deliver_item_content(
                    bot,
                    user_id,
                    item,
                    order_code=order.get("order_code") or str(order["id"]),
                    delivered_keys=keys,
                    payment_kind=order.get("payment_method", "binance_uid"),
                    bonus_earned=buyer_bonus,
                    use_ce=use_ce,
                    order_id=int(order["id"]),
                    quantity=int(order.get("quantity") or 1),
                    delivery_status=delivery_status,
                )
            except Exception as exc:
                logger.warning("Ошибка выдачи Binance-заказа #%s: %s", order["id"], exc)

    # Уведомление администраторам
    u = await db.get_user(user_id)
    uname = f"@{u['username']}" if (u and u.get("username")) else f"ID {user_id}"
    raw_uname = (u.get("username") or "") if u else ""
    fname_raw = (u.get("full_name") or str(user_id)) if u else str(user_id)
    fname = html.escape(fname_raw)
    usdt_str = format_milli_usdt(int(order.get("expected_amount_milli") or 0))
    if item and delivery_status == "waiting_codes":
        await notify_admins_missing_codes(
            bot,
            config.admin_ids,
            item_id=int(item["id"]),
            order_id=int(order["id"]),
            order_code=order.get("order_code") or str(order["id"]),
            item_title=item["title"],
            quantity=int(order.get("quantity") or 1),
            missing_count=missing_count,
            payment_label=f"Binance ({order['payment_method'].upper()})",
            amount_str=f"{usdt_str} USDT",
            buyer_id=user_id,
            buyer_name=fname_raw,
            buyer_username=raw_uname,
            stock_mode=str(item.get("stock_mode") or "keys"),
        )
        return

    title_str = (
        "Пополнение баланса"
        if order.get("order_type") == "topup"
        else html.escape(order.get("item_title") or f"Товар #{order.get('item_id')}")
    )
    for aid in config.admin_ids:
        try:
            await bot.send_message(
                aid,
                f"⚡ <b>Авто-оплата Binance ({order['payment_method'].upper()})!</b>\n"
                f"Заказ: <code>#{order.get('order_code') or order['id']}</code>\n"
                f"Позиция: <b>{title_str}</b> (×{order.get('quantity', 1)})\n"
                f"Поступило: <b>{usdt_str} USDT</b>\n"
                f"Покупатель: <b>{fname}</b> ({uname})",
                parse_mode="HTML",
            )
        except Exception:
            pass


async def check_and_finalize_binance_orders(
    bot: Bot,
    db: Database,
    config: Config,
    specific_order_id: int | None = None,
) -> tuple[int, str]:
    """
    Проверяет все активные Binance-счета (или конкретный заказ) через Read-Only API.
    Возвращает (количество_оплаченных, статус_строка).
    """
    settings = await db.get_all_settings()
    api_key = settings.get("binance_api_key", "").strip()
    api_secret = settings.get("binance_api_secret", "").strip()
    proxy = settings.get("binance_proxy", "").strip()

    if not api_key or not api_secret:
        return 0, "no_keys"

    active_orders = await db.get_active_binance_orders()
    if not active_orders:
        return 0, "no_active"

    if specific_order_id is not None:
        target_orders = [o for o in active_orders if int(o["id"]) == specific_order_id]
        if not target_orders:
            return 0, "order_not_active"
    else:
        target_orders = active_orders

    methods_needed = {o["payment_method"] for o in target_orders}
    min_created_ms = min(
        int(o["created_at"].astimezone(timezone.utc).timestamp() * 1000)
        for o in target_orders
    )
    start_ms = max(0, min_created_ms - 120_000)

    client = BinanceClient(api_key=api_key, api_secret=api_secret, proxy=proxy)
    txs_by_method: dict[str, list[dict[str, Any]]] = {}
    endpoint_errors: list[str] = []

    async def _poll(method_key: str, coro: Any) -> None:
        try:
            txs_by_method[method_key] = await coro
        except BinanceGeoBlockError:
            raise
        except Exception as exc:
            logger.warning("Binance poll error (%s): %s", method_key, exc)
            endpoint_errors.append(f"{method_key}:{exc}")

    try:
        if "binance_uid" in methods_needed:
            await _poll("binance_uid", client.get_pay_incoming_usdt(start_ms))
        if "bep20" in methods_needed:
            await _poll("bep20", client.get_deposit_usdt("BSC", start_ms))
        if "trc20" in methods_needed:
            await _poll("trc20", client.get_deposit_usdt("TRX", start_ms))
    except BinanceGeoBlockError as exc:
        logger.error("Binance Geo-Block (451): %s", exc)
        return 0, "geo_451"

    if not txs_by_method and endpoint_errors:
        return 0, f"api_error:{endpoint_errors[0]}"

    all_tx_ids = [
        tx["tx_id"]
        for lst in txs_by_method.values()
        for tx in lst
    ]
    used_txs = await db.get_used_payment_tx_ids(all_tx_ids) if all_tx_ids else set()

    paid_count = 0
    for order in target_orders:
        method = order["payment_method"]
        expected_milli = int(order.get("expected_amount_milli") or 0)
        if expected_milli <= 0:
            continue
        order_created_ms = int(
            order["created_at"].astimezone(timezone.utc).timestamp() * 1000
        )

        matched_tx: dict[str, Any] | None = None
        for tx in txs_by_method.get(method, []):
            if tx["tx_id"] in used_txs:
                continue
            if tx["amount_milli"] != expected_milli:
                continue
            if tx["tx_time_ms"] < order_created_ms - 120_000:
                continue
            matched_tx = tx
            break

        if not matched_tx:
            continue

        try:
            completed, keys = await db.complete_order_with_tx(
                order_id=int(order["id"]),
                tx_id=matched_tx["tx_id"],
                provider=matched_tx["provider"],
            )
        except Exception as exc:
            logger.warning(
                "Binance complete_order_with_tx error for order #%s: %s",
                order["id"],
                exc,
            )
            continue
        if not completed:
            continue

        used_txs.add(matched_tx["tx_id"])
        paid_count += 1
        # Сохраняем title для уведомления админу
        completed["item_title"] = order.get("item_title", "")
        try:
            await _deliver_completed_binance_order(bot, db, config, completed, keys)
        except Exception as exc:
            logger.warning(
                "Binance delivery error for order #%s: %s",
                order["id"],
                exc,
            )

    return paid_count, "ok"


async def binance_watcher_task(bot: Bot, db: Database, config: Config) -> None:
    """Фоновый цикл автопроверки Binance-платежей каждые 25 секунд (в простое не шлёт запросов к Binance!)."""
    logger.info("Фоновый монитор оплат Binance запущен (интервал 25 сек).")
    while True:
        await asyncio.sleep(25)
        try:
            paid, status = await check_and_finalize_binance_orders(bot, db, config)
            if paid > 0:
                logger.info("Binance Watcher: автоматически зачислено заказов: %d", paid)
            elif status == "geo_451":
                await asyncio.sleep(120)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Ошибка в binance_watcher_task: %s", exc)
