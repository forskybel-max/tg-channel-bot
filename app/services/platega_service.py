import asyncio
import html
import json
import logging
from typing import Any

from aiohttp import web
from aiogram import Bot

from app.config import Config, DEFAULT_PLATEGA_API_URL
from app.database import Database
from app.emojis import ce, fmt_usd
from app.services.delivery import deliver_item_content, notify_admins_missing_codes
from app.services.payment_gateways import (
    PlategaClient,
    format_rub,
    format_usd_with_rub,
    verify_platega_webhook_headers,
)

logger = logging.getLogger(__name__)

PLATEGA_METHOD_NAMES: dict[str, str] = {
    "2": "СБП (QR)",
    "3": "ЕРИП",
    "6": "Подписка",
    "11": "Карта РФ",
    "12": "Межд. карта",
    "13": "Криптовалюта",
    "14": "SberPay",
    "16": "Alipay",
    "SBPQR": "СБП (QR)",
}


def get_platega_credentials(
    settings: dict[str, str],
    config: Config | None = None,
) -> tuple[str, str, str]:
    """Возвращает (merchant_id, api_secret, base_url): приоритет у bot_settings, fallback на env."""
    merchant_id = (
        settings.get("platega_merchant_id", "").strip()
        or (config.platega_merchant_id.strip() if config else "")
    )
    api_secret = (
        settings.get("platega_api_secret", "").strip()
        or (config.platega_api_secret.strip() if config else "")
    )
    base_url = (
        (config.platega_api_url.strip() if config and config.platega_api_url else "")
        or DEFAULT_PLATEGA_API_URL
    ).rstrip("/")
    return merchant_id, api_secret, base_url


def is_platega_enabled(
    settings: dict[str, str],
    config: Config | None = None,
) -> bool:
    merchant_id, api_secret, _ = get_platega_credentials(settings, config)
    return settings.get("enable_platega") == "1" and bool(merchant_id and api_secret)


def get_platega_min_rub(settings: dict[str, str]) -> int:
    try:
        return max(1, int(settings.get("platega_min_rub", "10") or "10"))
    except ValueError:
        return 10


def format_platega_balances(balances: list[dict[str, Any]]) -> str:
    if not balances:
        return "0 ₽ / 0 USDT"
    parts: list[str] = []
    for entry in balances:
        cur = str(entry.get("currency") or "").upper()
        amt = entry.get("available")
        if amt is None:
            amt = entry.get("amount", 0)
        frozen = entry.get("frozenBalance") or 0
        try:
            amt_f = float(amt)
        except (TypeError, ValueError):
            amt_f = 0.0
        line = f"{amt_f:.2f} {cur}"
        try:
            frozen_f = float(frozen)
            if frozen_f > 0:
                line += f" (в холде: {frozen_f:.2f})"
        except (TypeError, ValueError):
            pass
        parts.append(line)
    return " · ".join(parts)


def extract_order_id_from_payload(payload: str) -> int | None:
    """Извлекает внутренний order_id из payload вида 'order:123:AB12' или 'topup:123:AB12'."""
    from app.validators import parse_pos_int

    raw = (payload or "").strip()
    if not raw:
        return None
    parts = raw.split(":")
    if len(parts) >= 2 and parts[0] in ("order", "topup"):
        return parse_pos_int(parts[1])
    return parse_pos_int(raw)


def expected_rub_for_order(order: dict[str, Any]) -> int:
    if order.get("order_type") == "topup":
        milli = int(order.get("expected_amount_milli") or 0)
        return milli // 1000 if milli > 0 else 0
    if str(order.get("currency") or "").upper() == "RUB":
        return int(order.get("amount") or 0)
    return 0


def _platega_amount_matches(
    expected_rub: int,
    actual_amount: Any,
    currency: str,
    *,
    expected_usd_cents: int = 0,
    rub_per_usd: float = 100.0,
) -> bool:
    """
    Fail-closed проверка оплаченной суммы Platega:
    - отклоняет expected_rub <= 0, None, NaN/Inf, нечисловые значения и <= 0;
    - для RUB: paid + 1.0 >= expected_rub;
    - для USD/USDT/USDC: сверяет с expected_usd_cents (или конвертацией expected_rub / rub_per_usd);
    - для прочих валют отклоняет (fail-closed).
    """
    import math

    if expected_rub <= 0 or actual_amount is None:
        return False
    try:
        paid = float(actual_amount)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(paid) or paid <= 0:
        return False

    cur = (currency or "RUB").strip().upper()
    if cur == "RUB":
        return paid + 1.0 >= float(expected_rub)
    if cur in ("USD", "USDT", "USDC"):
        if expected_usd_cents > 0:
            exp_usd = expected_usd_cents / 100.0
        else:
            rate = max(30.0, float(rub_per_usd or 100.0))
            exp_usd = float(expected_rub) / rate
        # Допуск 5% на конвертацию/комиссию криптометода
        return paid >= exp_usd * 0.95
    return False


async def finalize_platega_order(
    bot: Bot,
    db: Database,
    config: Config,
    order: dict[str, Any],
    tx_id: str,
    *,
    paid_amount: Any = None,
    paid_currency: str = "RUB",
    payment_method_raw: Any = "",
) -> bool:
    """
    Идемпотентно завершает оплаченный Platega-заказ:
    фиксирует tx_id в used_payment_txs, выдаёт товар или зачисляет баланс,
    удаляет экран счёта, начисляет бонусы и уведомляет администраторов.
    """
    order_id = int(order["id"])
    clean_tx_id = str(tx_id).strip()
    completed, keys = await db.complete_order_with_tx(
        order_id=order_id,
        tx_id=f"platega:{clean_tx_id}",
        provider="platega",
    )
    if not completed:
        return False

    settings = await db.get_all_settings()
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    user_id = int(completed["user_id"])
    order_code = str(completed.get("order_code") or order_id)

    # Удаляем старый экран счёта, если сохранён message_id
    inv_chat = completed.get("invoice_chat_id")
    inv_msg = completed.get("invoice_message_id")
    if inv_chat and inv_msg:
        try:
            await bot.delete_message(chat_id=int(inv_chat), message_id=int(inv_msg))
        except Exception:
            pass

    delivery_status = str(completed.get("delivery_status") or "delivered")
    missing_count = int(completed.get("missing_count") or 0)
    pm_str = PLATEGA_METHOD_NAMES.get(
        str(payment_method_raw).strip(), str(payment_method_raw).strip()
    )
    method_label = f"Platega ({pm_str})" if pm_str else "Platega"

    item: dict[str, Any] | None = None
    if completed.get("order_type") == "topup":
        u = await db.get_user(user_id)
        amt_cents = int(completed["amount"])
        bal_cents = int(u["balance_cents"]) if u else amt_cents
        try:
            await bot.send_message(
                chat_id=user_id,
                text=(
                    f"{ce('check_box', use_ce)} <b>Баланс автоматически пополнен на {format_usd_with_rub(amt_cents, settings)}!</b>\n\n"
                    f"Счёт: <code>#{html.escape(order_code)}</code>\n"
                    f"{ce('money_bag', use_ce)} Текущий баланс: <b>{format_usd_with_rub(bal_cents, settings)}</b>"
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass
    else:
        from app.handlers.payments import notify_purchase_bonuses

        item = (
            await db.get_item(int(completed["item_id"]))
            if completed.get("item_id")
            else None
        )
        buyer_bonus = await notify_purchase_bonuses(
            bot, db, user_id, order_id=order_id
        )
        if item:
            try:
                await deliver_item_content(
                    bot,
                    user_id,
                    item,
                    order_code=order_code,
                    delivered_keys=keys,
                    payment_kind="platega",
                    bonus_earned=buyer_bonus,
                    use_ce=use_ce,
                    order_id=order_id,
                    quantity=int(completed.get("quantity") or 1),
                    delivery_status=delivery_status,
                )
            except Exception as exc:
                logger.warning("Ошибка выдачи Platega-заказа #%s: %s", order_id, exc)

    # Уведомление администраторам
    u = await db.get_user(user_id)
    uname = f"@{u['username']}" if (u and u.get("username")) else f"ID {user_id}"
    raw_uname = (u.get("username") or "") if u else ""
    fname_raw = (u.get("full_name") or str(user_id)) if u else str(user_id)
    fname = html.escape(fname_raw)

    exp_rub = expected_rub_for_order(completed)
    if completed.get("order_type") == "topup":
        rub_part = f" ({format_rub(exp_rub)})" if exp_rub > 0 else ""
        amount_str = f"{fmt_usd(int(completed['amount']))}{rub_part}"
    elif paid_amount is not None and str(paid_currency or "RUB").upper() == "RUB":
        try:
            amount_str = format_rub(round(float(paid_amount)))
        except (TypeError, ValueError):
            amount_str = format_rub(int(completed["amount"]))
    else:
        amount_str = format_rub(int(completed["amount"]))

    if item and delivery_status == "waiting_codes":
        await notify_admins_missing_codes(
            bot,
            config.admin_ids,
            item_id=int(item["id"]),
            order_id=order_id,
            order_code=order_code,
            item_title=item["title"],
            quantity=int(completed.get("quantity") or 1),
            missing_count=missing_count,
            payment_label=method_label,
            amount_str=amount_str,
            buyer_id=user_id,
            buyer_name=fname_raw,
            buyer_username=raw_uname,
            stock_mode=str(item.get("stock_mode") or "keys"),
        )
        return True

    title_str = (
        "Пополнение баланса"
        if completed.get("order_type") == "topup"
        else html.escape(
            (item["title"] if item else "")
            or order.get("item_title")
            or f"Товар #{completed.get('item_id')}"
        )
    )
    for aid in config.admin_ids:
        try:
            await bot.send_message(
                aid,
                f"💳 <b>Авто-оплата {html.escape(method_label)}!</b>\n"
                f"Заказ: <code>#{html.escape(order_code)}</code>\n"
                f"Позиция: <b>{title_str}</b> (×{completed.get('quantity', 1)})\n"
                f"Сумма: <b>{html.escape(amount_str)}</b>\n"
                f"Покупатель: <b>{fname}</b> ({html.escape(uname)}, <code>{user_id}</code>)",
                parse_mode="HTML",
            )
        except Exception:
            pass
    return True


async def check_and_finalize_platega_order(
    bot: Bot,
    db: Database,
    config: Config,
    order_id: int,
) -> tuple[bool, str]:
    """Проверяет статус конкретного заказа в Platega API и финализирует при CONFIRMED."""
    order = await db.get_order(order_id)
    if not order:
        return False, "not_found"
    if order["status"] == "paid":
        return True, "already_paid"
    if order["status"] != "pending":
        return False, "not_pending"

    tx_id = str(order.get("external_invoice_id") or "").strip()
    if tx_id.startswith("platega:"):
        tx_id = tx_id[len("platega:") :]
    if not tx_id:
        return False, "no_tx_id"

    settings = await db.get_all_settings()
    merchant_id, api_secret, base_url = get_platega_credentials(settings, config)
    if not merchant_id or not api_secret:
        return False, "no_keys"

    client = PlategaClient(
        merchant_id=merchant_id,
        api_secret=api_secret,
        base_url=base_url,
    )
    try:
        tx = await client.get_transaction(tx_id)
    except Exception as exc:
        logger.warning("Platega get_transaction(%s) error: %s", tx_id, exc)
        return False, "api_error"

    status = str(tx.get("status") or "").strip().upper()
    if status == "CONFIRMED":
        pd = tx.get("paymentDetails") if isinstance(tx.get("paymentDetails"), dict) else {}
        paid_amt = pd.get("amount", tx.get("amount"))
        paid_cur = str(pd.get("currency") or tx.get("currency") or "RUB")
        exp_rub = expected_rub_for_order(order)
        exp_usd_cents = int(order["amount"]) if order.get("order_type") == "topup" else 0
        rub_rate = float(settings.get("rub_per_usd", "95") or "95")
        if not _platega_amount_matches(
            exp_rub,
            paid_amt,
            paid_cur,
            expected_usd_cents=exp_usd_cents,
            rub_per_usd=rub_rate,
        ):
            logger.error(
                "Platega amount mismatch for order #%s: expected %s RUB, got %s %s",
                order_id,
                exp_rub,
                paid_amt,
                paid_cur,
            )
            return False, "amount_mismatch"
        done = await finalize_platega_order(
            bot,
            db,
            config,
            order,
            tx_id,
            paid_amount=paid_amt,
            paid_currency=paid_cur,
            payment_method_raw=tx.get("paymentMethod", ""),
        )
        return done, ("confirmed" if done else "already_processed")

    if status == "CANCELED":
        await db.mark_order_status_if_pending(order_id, "cancelled")
        return False, "canceled"

    return False, (status.lower() or "pending")


async def handle_platega_webhook(
    request: web.Request,
    bot: Bot,
    db: Database,
    config: Config,
) -> web.Response:
    """HTTP POST /webhook/platega — обработчик уведомлений Platega."""
    raw_body = await request.read()
    body_text = raw_body.decode("utf-8", errors="replace").strip()

    # Пустой POST-запрос при сохранении Callback URL в ЛК Platega (раздел 3.1 БЗ)
    if not body_text or body_text == "{}":
        logger.info("Platega webhook probe received -> 200 OK")
        return web.json_response({"status": "ok"})

    settings = await db.get_all_settings()
    merchant_id, api_secret, base_url = get_platega_credentials(settings, config)
    if not verify_platega_webhook_headers(request.headers, merchant_id, api_secret):
        logger.warning("Platega webhook rejected: invalid X-MerchantId / X-Secret")
        return web.json_response({"error": "unauthorized"}, status=401)

    try:
        data = json.loads(body_text)
    except Exception:
        logger.warning("Platega webhook invalid JSON: %s", body_text[:200])
        return web.json_response({"error": "invalid_json"}, status=400)

    if not isinstance(data, dict):
        return web.json_response({"status": "ignored"})

    tx_id = str(data.get("id") or data.get("transactionId") or "").strip()
    status = str(data.get("status") or "").strip().upper()
    payload_str = str(data.get("payload") or "").strip()

    if not tx_id or not status:
        logger.info("Platega webhook without id/status -> 200 OK: %s", body_text[:200])
        return web.json_response({"status": "ok"})

    logger.info(
        "Platega webhook received: tx_id=%s status=%s amount=%s currency=%s payload=%s",
        tx_id,
        status,
        data.get("amount"),
        data.get("currency"),
        payload_str,
    )

    order = await db.get_order_by_external_invoice_id(tx_id)
    if not order and payload_str:
        parsed_oid = extract_order_id_from_payload(payload_str)
        if parsed_oid is not None:
            cand = await db.get_order(parsed_oid)
            if cand and cand.get("payment_method") == "platega":
                ext = str(cand.get("external_invoice_id") or "").strip()
                if not ext or ext in (tx_id, f"platega:{tx_id}"):
                    order = cand

    if status == "CONFIRMED":
        if not order:
            logger.warning("Platega webhook CONFIRMED for unknown tx_id=%s payload=%s", tx_id, payload_str)
            return web.json_response({"status": "order_not_found"})

        if order["status"] == "paid":
            logger.info("Platega webhook duplicate CONFIRMED ignored for order #%s", order["id"])
            return web.json_response({"status": "already_processed"})

        # Контрольная проверка через GET /transaction/{id} (защита от подделки)
        client = PlategaClient(
            merchant_id=merchant_id,
            api_secret=api_secret,
            base_url=base_url,
        )
        try:
            verified = await client.get_transaction(tx_id)
            v_status = str(verified.get("status") or "").strip().upper()
            if v_status != "CONFIRMED":
                logger.warning(
                    "Platega webhook verification mismatch for tx_id=%s: API status=%s",
                    tx_id,
                    v_status,
                )
                return web.json_response({"status": "not_confirmed_in_api"})
            # Если заказ найден через payload, проверяем, что payload из API совпадает
            v_payload = str(verified.get("payload") or "").strip()
            if v_payload:
                v_oid = extract_order_id_from_payload(v_payload)
                if v_oid is not None and v_oid != int(order["id"]):
                    logger.error(
                        "Platega webhook payload order_id mismatch: tx=%s order=#%s api_payload=%s",
                        tx_id,
                        order["id"],
                        v_payload,
                    )
                    return web.json_response({"status": "payload_mismatch"})
            pd = verified.get("paymentDetails") if isinstance(verified.get("paymentDetails"), dict) else {}
            paid_amt = pd.get("amount", verified.get("amount"))
            paid_cur = str(pd.get("currency") or verified.get("currency") or "RUB")
        except Exception as exc:
            logger.warning(
                "Platega webhook GET /transaction/%s failed (%s); rejecting for retry",
                tx_id,
                exc,
            )
            return web.json_response({"error": "verification_failed"}, status=502)

        exp_rub = expected_rub_for_order(order)
        exp_usd_cents = int(order["amount"]) if order.get("order_type") == "topup" else 0
        try:
            rub_rate = float(settings.get("rub_per_usd", "95") or "95")
        except ValueError:
            rub_rate = 95.0
        if not _platega_amount_matches(
            exp_rub,
            paid_amt,
            paid_cur,
            expected_usd_cents=exp_usd_cents,
            rub_per_usd=rub_rate,
        ):
            logger.error(
                "Platega webhook amount mismatch order #%s: expected %s RUB, got %s %s",
                order["id"],
                exp_rub,
                paid_amt,
                paid_cur,
            )
            return web.json_response({"status": "amount_mismatch"})

        # Если заказ уже истёк/отменён, но реальная оплата подтверждена API — уведомляем админов вместо HTTP 500
        if order["status"] != "pending":
            order_code = str(order.get("order_code") or order["id"])
            alert_text = (
                f"🚨 <b>Поздняя подтверждённая оплата Platega!</b>\n\n"
                f"• <b>Заказ:</b> <code>#{html.escape(order_code)}</code> (статус в БД: <code>{html.escape(str(order['status']))}</code>)\n"
                f"• <b>Транзакция:</b> <code>{html.escape(tx_id)}</code>\n"
                f"• <b>Оплачено:</b> <code>{html.escape(str(paid_amt))} {html.escape(paid_cur)}</code>\n"
                f"• <b>Покупатель ID:</b> <code>{order['user_id']}</code>\n\n"
                f"<i>Заказ успел истечь или был отменён до прихода оплаты. Выдайте товар вручную или зачислите на баланс.</i>"
            )
            for aid in config.admin_ids:
                try:
                    await bot.send_message(aid, alert_text, parse_mode="HTML")
                except Exception:
                    pass
            return web.json_response({"status": "late_payment_alerted"})

        try:
            await finalize_platega_order(
                bot,
                db,
                config,
                order,
                tx_id,
                paid_amount=paid_amt,
                paid_currency=paid_cur,
                payment_method_raw=verified.get("paymentMethod") or data.get("paymentMethod", ""),
            )
        except Exception as exc:
            logger.error("Platega finalize_platega_order failed for #%s: %s", order["id"], exc)
            return web.json_response({"status": "finalize_error"})
        return web.json_response({"status": "ok"})

    if status == "CANCELED":
        if order and order["status"] == "pending":
            await db.mark_order_status_if_pending(int(order["id"]), "cancelled")
        return web.json_response({"status": "ok"})

    if status in ("CHARGEBACKED", "DISPUTED", "PARTIALLY_REFUNDED"):
        order_code = str(order.get("order_code") or order["id"]) if order else "не найден"
        buyer_str = (
            f"<code>{order['user_id']}</code>"
            + (f" (@{html.escape(order['username'])})" if order.get("username") else "")
            if order
            else "—"
        )
        alert_text = (
            f"⚠️ <b>Platega: статус {html.escape(status)}!</b>\n\n"
            f"• <b>Заказ:</b> <code>#{html.escape(order_code)}</code>\n"
            f"• <b>Транзакция:</b> <code>{html.escape(tx_id)}</code>\n"
            f"• <b>Сумма:</b> <code>{html.escape(str(data.get('amount', '—')))} {html.escape(str(data.get('currency', '')))}</code>\n"
            f"• <b>Покупатель:</b> {buyer_str}"
        )
        for aid in config.admin_ids:
            try:
                await bot.send_message(aid, alert_text, parse_mode="HTML")
            except Exception:
                pass
        return web.json_response({"status": "ok"})

    return web.json_response({"status": "ok"})


async def platega_watcher_task(bot: Bot, db: Database, config: Config) -> None:
    """Резервный фоновый монитор pending-заказов Platega (раз в 30 сек; в простое не шлёт запросов)."""
    logger.info("Резервный фоновый монитор Platega запущен (интервал 30 сек).")
    while True:
        await asyncio.sleep(30)
        try:
            active_orders = await db.get_active_platega_orders()
            if not active_orders:
                continue
            for order in active_orders:
                try:
                    done, st = await check_and_finalize_platega_order(
                        bot, db, config, int(order["id"])
                    )
                    if done and st == "confirmed":
                        logger.info("Platega Watcher: автозачислен заказ #%s", order["id"])
                except Exception as exc:
                    logger.warning("Platega Watcher error on order #%s: %s", order["id"], exc)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Ошибка в platega_watcher_task: %s", exc)
