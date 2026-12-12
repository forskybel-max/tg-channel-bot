import html
import logging
import math
import os
import re
from datetime import datetime, timezone

from aiogram import Bot, F, Router
from aiogram.enums import ButtonStyle
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

from app.config import Config
from app.database import Database
from app.emojis import ce, fmt_usd, plural_ru
from app.handlers.user import SubscriptionGateMiddleware, render_screen
from app.keyboards import (
    build_cancel_kb,
    build_checkout_kb,
    build_invoice_kb,
    build_order_review_kb,
)
from app.services.binance_watcher import (
    BINANCE_METHODS,
    check_and_finalize_binance_orders,
)
from app.services.delivery import deliver_item_content, notify_admins_manual_order
from app.services.payment_gateways import (
    CryptoBotClient,
    CrystalPayClient,
    calculate_order_pricing,
    format_milli_usdt,
)
from app.services.subhelp_client import encrypt_creds, parse_gemini_accounts
from app.services.subhelp_watcher import (
    notify_admins_queued_job,
    poll_single_activation_job,
    send_or_update_job_card,
    submit_job_to_subhelp,
)

logger = logging.getLogger(__name__)


class PaymentStates(StatesGroup):
    waiting_custom_qty = State()
    waiting_receipt = State()
    waiting_topup_amount = State()
    waiting_activation_creds = State()


def _strip_html(raw: str) -> str:
    clean = re.sub(r"<[^>]+>", "", raw or "").strip()
    return clean or "Оплата цифрового товара"


async def notify_purchase_bonuses(bot: Bot, db: Database, buyer_id: int) -> int:
    """
    Начисляет бонусы за покупку рефереру и самому покупателю.
    Возвращает количество бонусных звёзд, начисленных покупателю (чтобы показать в карточке заказа).
    """
    res = await db.process_purchase_bonuses(buyer_id)
    if not res:
        return 0

    settings = await db.get_all_settings()
    use_ce = settings.get("use_custom_emoji", "1") == "1"

    buyer_bonus = int(res.get("buyer_bonus") or 0)
    if buyer_bonus > 0:
        first_label = "за первую покупку" if res.get("is_first") else "за покупку"
        try:
            await bot.send_message(
                chat_id=buyer_id,
                text=(
                    f"{ce('coin', use_ce)} Тебе начислено <b>{buyer_bonus}</b> "
                    f"{ce('star', use_ce)} {first_label}"
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass

    referrer_id = res.get("referrer_id")
    ref_bonus = int(res.get("ref_bonus") or 0)
    if referrer_id and ref_bonus > 0:
        uname = res.get("buyer_username")
        if uname:
            buyer_label = f"@{html.escape(uname)}"
        else:
            bname = html.escape(res.get("buyer_name") or f"ID {buyer_id}")
            buyer_label = f"<b>{bname}</b>"

        action_str = (
            "за первую покупку" if res.get("is_first") else "за покупку"
        )
        ref_msg = (
            f"{ce('coin', use_ce)} Тебе начислено <b>{ref_bonus}</b> {ce('star', use_ce)} "
            f"{action_str} {buyer_label}"
        )
        try:
            await bot.send_message(
                chat_id=int(referrer_id),
                text=ref_msg,
                parse_mode="HTML",
            )
        except Exception:
            pass

    return buyer_bonus


async def finalize_crystalpay_order(
    bot: Bot, db: Database, config: Config, order_id: int
) -> bool:
    """
    Атомарно завершает оплаченный заказ CrystalPay (вызывается и из webhook, и из кнопки проверки).
    Возвращает True, если заказ был переведён в paid именно этим вызовом.
    """
    completed, keys = await db.complete_order_atomically(order_id)
    if not completed:
        return False

    settings = await db.get_all_settings()
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    user_id = int(completed["user_id"])

    inv_chat_id = completed.get("invoice_chat_id")
    inv_msg_id = completed.get("invoice_message_id")
    if inv_chat_id and inv_msg_id:
        try:
            await bot.delete_message(chat_id=int(inv_chat_id), message_id=int(inv_msg_id))
        except Exception:
            pass

    order_full = await db.get_order(order_id) or completed
    u_name = order_full.get("username") or ""
    full_name = order_full.get("full_name") or f"ID {user_id}"
    uname_str = f"@{u_name}" if u_name else "без @username"

    if completed["order_type"] == "topup":
        u = await db.get_user(user_id)
        amt_cents = int(completed["amount"])
        bal = fmt_usd(int(u["balance_cents"])) if u else fmt_usd(amt_cents)
        try:
            await bot.send_message(
                chat_id=user_id,
                text=(
                    f"{ce('check_box', use_ce)} <b>Баланс успешно пополнен на {fmt_usd(amt_cents)} через СБП!</b>\n"
                    f"Счёт: <code>#{completed['order_code']}</code>\n"
                    f"{ce('money_bag', use_ce)} Текущий баланс: <b>{bal}</b>"
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass
        for admin_id in config.admin_ids:
            try:
                await bot.send_message(
                    admin_id,
                    f"🏦 <b>Пополнение баланса по СБП (CrystalPay)!</b>\n"
                    f"Счёт: <code>#{completed['order_code']}</code>\n"
                    f"Сумма: <b>{fmt_usd(amt_cents)}</b>\n"
                    f"Пользователь: <b>{html.escape(full_name)}</b> ({uname_str}, <code>{user_id}</code>)",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return True

    item = (
        await db.get_item(int(completed["item_id"]))
        if completed.get("item_id")
        else None
    )
    buyer_bonus = await notify_purchase_bonuses(bot, db, user_id)
    qty = int(completed.get("quantity") or 1)
    if item:
        await deliver_item_content(
            bot,
            user_id,
            item,
            order_code=completed["order_code"],
            delivered_keys=keys,
            payment_kind="crystalpay",
            bonus_earned=buyer_bonus,
            use_ce=use_ce,
            order_id=int(completed["id"]),
            quantity=qty,
        )

    amt_str = (
        f"{completed['amount']} ₽"
        if completed.get("currency") == "RUB"
        else fmt_usd(int(completed["amount"]))
    )
    item_title = item["title"] if item else str(order_full.get("item_title") or "Товар")
    if item and item.get("stock_mode") == "manual_order":
        await notify_admins_manual_order(
            bot,
            config.admin_ids,
            order_id=int(completed["id"]),
            order_code=completed["order_code"],
            item_title=item_title,
            quantity=qty,
            payment_label="СБП (CrystalPay)",
            amount_str=amt_str,
            buyer_id=user_id,
            buyer_name=full_name,
            buyer_username=u_name,
        )
    else:
        for admin_id in config.admin_ids:
            try:
                await bot.send_message(
                    admin_id,
                    f"🏦 <b>Авто-продажа по СБП (CrystalPay)!</b>\n"
                    f"Заказ: <code>#{completed['order_code']}</code>\n"
                    f"Товар: <b>{html.escape(item_title)}</b> (×{qty})\n"
                    f"Сумма: <b>{amt_str}</b>\n"
                    f"Покупатель: <b>{html.escape(full_name)}</b> ({uname_str}, <code>{user_id}</code>)",
                    parse_mode="HTML",
                )
            except Exception:
                pass
    return True


def setup_payments_router(config: Config, db: Database) -> Router:
    router = Router(name="payments")
    router.callback_query.middleware(SubscriptionGateMiddleware(config=config, db=db))

    async def show_checkout_screen(
        event: Message | CallbackQuery,
        user_id: int,
        item_id: int,
        quantity: int,
    ) -> None:
        item = await db.get_item(item_id)
        if not item or not item.get("is_active"):
            if isinstance(event, CallbackQuery):
                await event.answer("Товар недоступен", show_alert=True)
            return

        qty = max(1, int(quantity))
        if item.get("stock_mode") == "keys":
            stock = int(item.get("stock_count") or 0)
            if stock <= 0:
                if isinstance(event, CallbackQuery):
                    await event.answer("Товар закончился на складе!", show_alert=True)
                return
            if qty > stock:
                qty = stock
        elif item.get("stock_mode") in ("subhelp_auto", "manual_order"):
            if qty > 20:
                qty = 20
        else:
            qty = 1

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        u = await db.get_user(user_id)
        bal_cents = int(u["balance_cents"]) if u else 0
        bonus_stars = int(u["bonus_stars"]) if u else 0
        pricing = calculate_order_pricing(item, qty, settings)

        if pricing["total_usd_cents"] > 0:
            total_str = f"<b>{fmt_usd(pricing['total_usd_cents'])}</b>"
            unit_str = f"<b>{fmt_usd(pricing['unit_usd_cents'])}</b>"
            if pricing["total_stars"] > 0:
                total_str += f" <i>({pricing['total_stars']} ⭐️)</i>"
        elif pricing["total_stars"] > 0:
            total_str = f"<b>{pricing['total_stars']}</b> {ce('star', use_ce)}"
            unit_str = f"<b>{pricing['unit_stars']}</b> {ce('star', use_ce)}"
        elif pricing["total_rub"] > 0:
            total_str = f"<b>{pricing['total_rub']} ₽</b>"
            unit_str = f"<b>{pricing['unit_rub']} ₽</b>"
        else:
            b_word = plural_ru(pricing["total_bonus"], ("бонус", "бонуса", "бонусов"))
            total_str = f"<b>{pricing['total_bonus']} {b_word}</b> {ce('star', use_ce)}"
            unit_str = f"<b>{pricing['unit_bonus']}</b> {ce('star', use_ce)}"

        text = (
            f"{ce('gear', use_ce)} <b>Расчёт заказа</b>\n\n"
            f"Товар: <b>{html.escape(item['title'])}</b>\n"
            f"{ce('green_dot', use_ce)} Количество: <b>{qty}</b>\n"
            f"{ce('chart', use_ce)} Итого: {total_str}\n"
            f"Цена за 1 шт.: {unit_str}\n\n"
            f"Выберите способ оплаты:"
        )
        kb = build_checkout_kb(
            item=item,
            quantity=qty,
            settings=settings,
            user_balance_cents=bal_cents,
            user_bonus_stars=bonus_stars,
        )
        await render_screen(event, text, kb)

    # ==========================================
    # 0. РАСЧЁТ ЗАКАЗА И ВЫБОР КОЛИЧЕСТВА
    # ==========================================

    @router.callback_query(F.data.startswith("checkout:"))
    async def cb_checkout(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        parts = (call.data or "").split(":")
        if len(parts) != 3 or not (parts[1].isdigit() and parts[2].isdigit()):
            await call.answer()
            return
        await call.answer()
        await show_checkout_screen(call, call.from_user.id, int(parts[1]), int(parts[2]))

    @router.callback_query(F.data.startswith("checkout_custom:"))
    async def cb_checkout_custom(call: CallbackQuery, state: FSMContext) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        item_id = int(raw_id)
        item = await db.get_item(item_id)
        if not item:
            await call.answer("Товар не найден", show_alert=True)
            return
        is_auto = item.get("stock_mode") == "subhelp_auto"
        is_manual_order = item.get("stock_mode") == "manual_order"
        max_qty = 20 if (is_auto or is_manual_order) else int(item.get("stock_count") or 0)
        if max_qty < 1:
            await call.answer("Товар закончился на складе!", show_alert=True)
            return
        await call.answer()
        await state.set_state(PaymentStates.waiting_custom_qty)
        await state.update_data(qty_item_id=item_id, qty_max=max_qty)
        hint_line = (
            "Максимум за 1 заказ: <b>20 аккаунтов</b> (введите число от 1 до 20):"
            if is_auto
            else (
                "Максимум за 1 заказ: <b>20 шт.</b> (введите число от 1 до 20):"
                if is_manual_order
                else f"Доступно на складе: <b>{max_qty} шт.</b> (введите число от 1 до {max_qty}):"
            )
        )
        await render_screen(
            call,
            f"📋 <b>Введите нужное количество</b> для товара <b>{html.escape(item['title'])}</b>\n\n"
            f"{hint_line}",
            build_cancel_kb(f"item:view:{item_id}"),
        )

    @router.message(PaymentStates.waiting_custom_qty)
    async def process_custom_qty(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").strip()
        data = await state.get_data()
        item_id = int(data.get("qty_item_id", 0))
        max_qty = int(data.get("qty_max", 1))
        if not raw.isdigit() or int(raw) < 1 or int(raw) > max_qty:
            await message.answer(
                f"Введите целое число от <b>1</b> до <b>{max_qty}</b>.", parse_mode="HTML"
            )
            return
        await state.clear()
        await show_checkout_screen(message, message.from_user.id, item_id, int(raw))

    # ==========================================
    # 1. TELEGRAM STARS (XTR) — ПОКУПКА И ПОПОЛНЕНИЕ
    # ==========================================

    @router.callback_query(F.data.startswith("pay:stars:"))
    async def cb_pay_stars(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        if len(parts) < 3 or not parts[2].isdigit() or not call.message:
            await call.answer()
            return

        item_id = int(parts[2])
        qty = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 1
        item = await db.get_item(item_id)
        if not item or not item.get("is_active"):
            await call.answer("Материал недоступен", show_alert=True)
            return

        if item.get("stock_mode") == "keys":
            stock = int(item.get("stock_count") or 0)
            if stock < qty:
                await call.answer(f"На складе осталось только {stock} шт.!", show_alert=True)
                return
        elif item.get("stock_mode") not in ("subhelp_auto", "manual_order") and await db.has_access(
            call.from_user.id, item_id
        ):
            await call.answer("У вас уже открыт доступ!", show_alert=True)
            await deliver_item_content(bot, call.message.chat.id, item)
            return

        settings = await db.get_all_settings()
        pricing = calculate_order_pricing(item, qty, settings)
        stars_amount = pricing["total_stars"]
        if settings.get("enable_stars", "1") != "1" or stars_amount <= 0:
            await call.answer(
                "Оплата через Telegram Stars недоступна для этого товара",
                show_alert=True,
            )
            return

        await call.answer()
        title = (item.get("title") or "Товар")[:32]
        desc = f"Количество: {qty} шт. | " + _strip_html(item.get("description") or title)

        await bot.send_invoice(
            chat_id=call.message.chat.id,
            title=title,
            description=desc[:250],
            payload=f"stars_item:{item_id}:{qty}:{call.from_user.id}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"{title} ×{qty}", amount=stars_amount)],
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"⭐️ Оплатить {stars_amount} Stars",
                            pay=True,
                            style=ButtonStyle.PRIMARY,
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="✖️ Отмена",
                            callback_data=f"checkout:{item_id}:{qty}",
                            style=ButtonStyle.DANGER,
                        )
                    ],
                ]
            ),
        )

    @router.pre_checkout_query()
    async def on_pre_checkout(query: PreCheckoutQuery) -> None:
        payload = query.invoice_payload or ""
        if payload.startswith("stars_item:"):
            parts = payload.split(":")
            if len(parts) >= 2 and parts[1].isdigit():
                item = await db.get_item(int(parts[1]))
                qty = int(parts[2]) if len(parts) >= 4 and parts[2].isdigit() else 1
                if not item or not item.get("is_active"):
                    await query.answer(
                        ok=False, error_message="Этот товар сейчас снят с продажи."
                    )
                    return
                if item.get("stock_mode") == "keys" and int(item.get("stock_count") or 0) < qty:
                    await query.answer(
                        ok=False, error_message="Недостаточно товара на складе."
                    )
                    return
        await query.answer(ok=True)

    @router.message(F.successful_payment)
    async def on_successful_stars_payment(message: Message, bot: Bot) -> None:
        sp = message.successful_payment
        if not sp or not message.from_user:
            return

        payload = sp.invoice_payload or ""
        user = message.from_user
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"

        # Пополнение баланса через Stars
        if payload.startswith("stars_topup:"):
            parts = payload.split(":")
            if len(parts) >= 2 and parts[1].isdigit():
                usd_cents = int(parts[1])
                order_id, code = await db.create_order(
                    user_id=user.id,
                    item_id=None,
                    payment_method="stars",
                    amount=usd_cents,
                    currency="USD_CENTS",
                    status="pending",
                    order_type="topup",
                    receipt_note=sp.telegram_payment_charge_id,
                )
                await db.complete_order_atomically(order_id)
                u = await db.get_user(user.id)
                new_bal = fmt_usd(int(u["balance_cents"])) if u else fmt_usd(usd_cents)
                await message.answer(
                    f"{ce('check_box', use_ce)} <b>Баланс пополнен на {fmt_usd(usd_cents)}!</b>\n"
                    f"Номер операции: <code>#{code}</code>\n"
                    f"{ce('money_bag', use_ce)} Текущий баланс: <b>{new_bal}</b>",
                    parse_mode="HTML",
                )
            return

        if not payload.startswith("stars_item:"):
            return

        parts = payload.split(":")
        if len(parts) < 2 or not parts[1].isdigit():
            return

        item_id = int(parts[1])
        qty = int(parts[2]) if len(parts) >= 4 and parts[2].isdigit() else 1
        item = await db.get_item(item_id)

        order_id, order_code = await db.create_order(
            user_id=user.id,
            item_id=item_id,
            payment_method="stars",
            amount=sp.total_amount,
            currency=sp.currency,
            status="pending",
            quantity=qty,
            receipt_note=sp.telegram_payment_charge_id,
        )
        _, keys = await db.complete_order_atomically(order_id)
        buyer_bonus = await notify_purchase_bonuses(bot, db, user.id)

        if item:
            await deliver_item_content(
                bot,
                message.chat.id,
                item,
                order_code=order_code,
                delivered_keys=keys,
                payment_kind="stars",
                bonus_earned=buyer_bonus,
                use_ce=use_ce,
                order_id=order_id,
                quantity=qty,
            )

        if item and item.get("stock_mode") == "manual_order":
            await notify_admins_manual_order(
                bot,
                config.admin_ids,
                order_id=order_id,
                order_code=order_code,
                item_title=item["title"],
                quantity=qty,
                payment_label="Telegram Stars",
                amount_str=f"⭐️ {sp.total_amount} XTR",
                buyer_id=user.id,
                buyer_name=user.full_name,
                buyer_username=user.username or "",
            )
        else:
            uname = f"@{user.username}" if user.username else "без @username"
            item_title = html.escape(item["title"]) if item else f"#{item_id}"
            notify_text = (
                f"💰 <b>Новая продажа за Telegram Stars!</b>\n"
                f"Заказ: <code>#{order_code}</code>\n"
                f"Товар: <b>{item_title}</b> (×{qty})\n"
                f"Сумма: <b>⭐️ {sp.total_amount} XTR</b>\n"
                f"Покупатель: <b>{html.escape(user.full_name)}</b> ({uname}, <code>{user.id}</code>)"
            )
            for admin_id in config.admin_ids:
                try:
                    await bot.send_message(admin_id, notify_text, parse_mode="HTML")
                except Exception:
                    pass

    # ==========================================
    # 2. CRYPTOBOT (АВТООПЛАТА USDT / TON / BTC)
    # ==========================================

    @router.callback_query(F.data.startswith("pay:cryptobot:"))
    async def cb_pay_cryptobot(call: CallbackQuery) -> None:
        parts = (call.data or "").split(":")
        if len(parts) < 4 or not (parts[2].isdigit() and parts[3].isdigit()):
            await call.answer()
            return

        item_id, qty = int(parts[2]), int(parts[3])
        item = await db.get_item(item_id)
        if not item or not item.get("is_active"):
            await call.answer("Товар недоступен", show_alert=True)
            return

        if item.get("stock_mode") == "keys" and int(item.get("stock_count") or 0) < qty:
            await call.answer("Недостаточно товара на складе!", show_alert=True)
            return

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        token = settings.get("cryptobot_token", "").strip()
        if settings.get("enable_cryptobot") != "1" or not token:
            await call.answer("Оплата через CryptoBot временно недоступна", show_alert=True)
            return

        pricing = calculate_order_pricing(item, qty, settings)
        usd_amount = pricing["total_usd_cents"] / 100.0
        if usd_amount <= 0:
            await call.answer("Не задана цена в USD", show_alert=True)
            return

        await call.answer("Создаю счёт в CryptoBot...")
        order_id, order_code = await db.create_order(
            user_id=call.from_user.id,
            item_id=item_id,
            payment_method="cryptobot",
            amount=pricing["total_usd_cents"],
            currency="USD_CENTS",
            status="pending",
            quantity=qty,
        )

        client = CryptoBotClient(
            token=token, testnet=(settings.get("cryptobot_testnet") == "1")
        )
        try:
            inv = await client.create_invoice(
                amount_usd=usd_amount,
                description=f"Заказ #{order_code}: {item['title']} (×{qty})",
                payload=f"order:{order_id}:{order_code}",
            )
            inv_id = str(inv["invoice_id"])
            pay_url = inv.get("bot_invoice_url") or inv.get("pay_url") or ""
            pool = db._require_pool()
            await pool.execute(
                "UPDATE orders SET external_invoice_id = $2 WHERE id = $1",
                order_id,
                inv_id,
            )
        except Exception as exc:
            logger.exception("CryptoBot create_invoice error: %s", exc)
            await db.cancel_order(order_id, call.from_user.id)
            await call.message.answer(
                "⚠️ Не удалось создать счёт в CryptoBot. Проверьте токен в админке или выберите другой способ оплаты."
            )
            return

        text = (
            f"{ce('pig', use_ce)} <b>Оплата заказа</b> <code>#{order_code}</code>\n"
            f"{'─' * 22}\n\n"
            f"{ce('diamond', use_ce)} <b>Способ: CryptoBot</b>\n"
            f"— К оплате: <code>{usd_amount:.2f} USD</code> (USDT / TON / BTC)\n"
            f"— Товар: <b>{html.escape(item['title'])}</b> (×{qty})\n\n"
            f"<blockquote>{ce('warn', use_ce)} Нажмите кнопку «Перейти к оплате» ниже, оплатите счёт в @CryptoBot, "
            f"а затем нажмите «Проверить оплату» — выдача мгновенная!</blockquote>"
        )
        kb = build_invoice_kb(
            order_id=order_id,
            amount_copy="",
            address_copy="",
            pay_url=pay_url,
            is_auto_check=True,
            use_ce=use_ce,
        )
        await render_screen(call, text, kb)

    # ==========================================
    # 2Б. CRYSTALPAY (АВТООПЛАТА СБП)
    # ==========================================

    @router.callback_query(F.data.startswith("pay:crystalpay:"))
    async def cb_pay_crystalpay(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        if len(parts) < 4 or not (parts[2].isdigit() and parts[3].isdigit()):
            await call.answer()
            return

        item_id, qty = int(parts[2]), int(parts[3])
        item = await db.get_item(item_id)
        if not item or not item.get("is_active"):
            await call.answer("Товар недоступен", show_alert=True)
            return

        if item.get("stock_mode") == "keys" and int(item.get("stock_count") or 0) < qty:
            await call.answer("Недостаточно товара на складе!", show_alert=True)
            return

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        login = settings.get("crystalpay_login", "").strip()
        sec = settings.get("crystalpay_secret", "").strip()
        salt = settings.get("crystalpay_salt", "").strip()
        if settings.get("enable_crystalpay") != "1" or not login or not sec:
            await call.answer("Автооплата по СБП временно недоступна", show_alert=True)
            return

        pricing = calculate_order_pricing(item, qty, settings)
        rub_amount = int(pricing["total_rub"])
        if rub_amount <= 0:
            await call.answer("Не задана цена в рублях", show_alert=True)
            return

        await call.answer("Создаю ссылку на оплату СБП...")
        order_id, order_code = await db.create_order(
            user_id=call.from_user.id,
            item_id=item_id,
            payment_method="crystalpay",
            amount=rub_amount,
            currency="RUB",
            status="pending",
            quantity=qty,
        )

        me = await bot.get_me()
        bot_url = f"https://t.me/{me.username}" if me and me.username else ""
        ext_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        cb_url = f"{ext_url}/webhook/crystalpay" if ext_url else ""

        client = CrystalPayClient(auth_login=login, auth_secret=sec, salt=salt)
        try:
            inv = await client.create_invoice(
                amount_rub=rub_amount,
                description=f"Заказ #{order_code}: {item['title']} (×{qty})",
                extra=f"order:{order_id}:{order_code}",
                redirect_url=bot_url,
                callback_url=cb_url,
            )
            pool = db._require_pool()
            await pool.execute(
                "UPDATE orders SET external_invoice_id = $2 WHERE id = $1",
                order_id,
                inv["invoice_id"],
            )
            pay_url = inv["url"]
        except Exception as exc:
            logger.exception("CrystalPay create_invoice error: %s", exc)
            await db.cancel_order(order_id, call.from_user.id)
            if call.message:
                await call.message.answer(
                    "⚠️ Не удалось создать счёт СБП (CrystalPay). Попробуйте чуть позже или выберите другой способ оплаты."
                )
            return

        text = (
            f"{ce('pig', use_ce)} <b>Оплата заказа</b> <code>#{order_code}</code>\n"
            f"{'─' * 22}\n\n"
            f"{ce('id_card', use_ce)} <b>Способ: СБП (автооплата)</b>\n"
            f"— К оплате: <code>{rub_amount} ₽</code>\n"
            f"— Товар: <b>{html.escape(item['title'])}</b> (×{qty})\n\n"
            f"<blockquote>{ce('warn', use_ce)} Нажмите «Перейти к оплате» ниже, выберите СБП и оплатите счёт — "
            f"бот выдаст товар автоматически (или нажмите «Проверить оплату»).</blockquote>"
        )
        kb = build_invoice_kb(
            order_id=order_id,
            amount_copy="",
            address_copy="",
            pay_url=pay_url,
            is_auto_check=True,
            use_ce=use_ce,
        )
        sent_msg = await render_screen(call, text, kb)
        if sent_msg:
            await db.set_order_invoice_message(order_id, sent_msg.chat.id, sent_msg.message_id)

    @router.callback_query(F.data.startswith("pay:check:"))
    async def cb_pay_check(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit() or not call.message:
            await call.answer()
            return

        order_id = int(raw_id)
        order = await db.get_order(order_id)
        if not order or order["user_id"] != call.from_user.id:
            await call.answer("Счёт не найден", show_alert=True)
            return
        if order["status"] == "paid":
            await call.answer("✅ Этот заказ уже оплачен и выдан!", show_alert=True)
            return
        if order["status"] != "pending":
            await call.answer("Этот счёт отменён или истёк (30 мин). Создайте новый!", show_alert=True)
            return

        # Автопроверка для Binance (UID / BEP-20 / TRC-20)
        if order.get("payment_method") in BINANCE_METHODS:
            paid, status = await check_and_finalize_binance_orders(
                bot, db, config, specific_order_id=order_id
            )
            if paid > 0:
                await call.answer("✅ Оплата получена! Товар отправлен.")
                return
            if status == "geo_451":
                await call.answer(
                    "⚠️ Сервер в регионе США заблокирован Binance (HTTP 451). Сообщите администратору!",
                    show_alert=True,
                )
                return
            if status == "no_keys":
                await call.answer(
                    "⚠️ Ключи Binance API ещё не настроены администратором.",
                    show_alert=True,
                )
                return
            if status == "order_not_active":
                await call.answer(
                    "⏳ Срок действия счёта истёк. Создайте новый счёт.",
                    show_alert=True,
                )
                return
            await call.answer(
                "⏳ Платёж пока не найден. Убедитесь, что перевели точную сумму с 3 знаками после запятой, и нажмите ещё раз через 15–30 секунд!",
                show_alert=True,
            )
            return

        # Автопроверка для СБП (CrystalPay)
        if order.get("payment_method") == "crystalpay":
            settings = await db.get_all_settings()
            login = settings.get("crystalpay_login", "").strip()
            sec = settings.get("crystalpay_secret", "").strip()
            salt = settings.get("crystalpay_salt", "").strip()
            ext_id = str(order.get("external_invoice_id") or "").strip()
            if not login or not sec or not ext_id:
                await call.answer("Не удалось проверить счёт СБП", show_alert=True)
                return

            client = CrystalPayClient(auth_login=login, auth_secret=sec, salt=salt)
            try:
                inv_state = await client.get_invoice_state(ext_id)
            except Exception as exc:
                logger.warning("CrystalPay check error: %s", exc)
                await call.answer(
                    "Ошибка связи с CrystalPay, попробуйте через пару секунд",
                    show_alert=True,
                )
                return

            if inv_state == "payed":
                done = await finalize_crystalpay_order(bot, db, config, order_id)
                if done:
                    await call.answer("✅ Оплата по СБП подтверждена!")
                else:
                    await call.answer("✅ Этот заказ уже оплачен и выдан!", show_alert=True)
                return

            if inv_state in ("failed", "cancelled", "canceled", "expired"):
                await db.cancel_order(order_id, call.from_user.id)
                await call.answer(
                    "❌ Этот счёт отменён или истёк. Создайте новый счёт.",
                    show_alert=True,
                )
                return

            await call.answer(
                "⏳ Оплата по СБП пока не поступила. Оплатите по ссылке и нажмите «Проверить оплату» через пару секунд!",
                show_alert=True,
            )
            return

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        token = settings.get("cryptobot_token", "").strip()
        if not token or not order.get("external_invoice_id"):
            await call.answer("Не удалось проверить счёт", show_alert=True)
            return

        client = CryptoBotClient(
            token=token, testnet=(settings.get("cryptobot_testnet") == "1")
        )
        try:
            inv_status = await client.get_invoice_status(order["external_invoice_id"])
        except Exception as exc:
            logger.warning("CryptoBot check error: %s", exc)
            await call.answer("Ошибка связи с CryptoBot, попробуйте через пару секунд", show_alert=True)
            return

        if inv_status != "paid":
            await call.answer(
                "⏳ Оплата пока не поступила. Оплатите счёт и нажмите «Проверить оплату» ещё раз!",
                show_alert=True,
            )
            return

        completed, keys = await db.complete_order_atomically(order_id)
        if not completed:
            await call.answer("Заказ уже обработан", show_alert=True)
            return

        await call.answer("✅ Оплата подтверждена!")
        try:
            await call.message.delete()
        except Exception:
            pass

        if completed["order_type"] == "topup":
            u = await db.get_user(call.from_user.id)
            bal = fmt_usd(int(u["balance_cents"])) if u else fmt_usd(int(completed["amount"]))
            await call.message.answer(
                f"{ce('check_box', use_ce)} <b>Баланс успешно пополнен на {fmt_usd(int(completed['amount']))}!</b>\n"
                f"Счёт: <code>#{completed['order_code']}</code>\n"
                f"{ce('money_bag', use_ce)} Текущий баланс: <b>{bal}</b>",
                parse_mode="HTML",
            )
            return

        item = await db.get_item(int(completed["item_id"])) if completed.get("item_id") else None
        buyer_bonus = await notify_purchase_bonuses(bot, db, call.from_user.id)
        if item:
            await deliver_item_content(
                bot,
                call.message.chat.id,
                item,
                order_code=completed["order_code"],
                delivered_keys=keys,
                payment_kind="cryptobot",
                bonus_earned=buyer_bonus,
                use_ce=use_ce,
                order_id=int(completed["id"]),
                quantity=int(completed.get("quantity") or 1),
            )

        user = call.from_user
        if item and item.get("stock_mode") == "manual_order":
            await notify_admins_manual_order(
                bot,
                config.admin_ids,
                order_id=int(completed["id"]),
                order_code=completed["order_code"],
                item_title=order["item_title"],
                quantity=int(completed.get("quantity") or 1),
                payment_label="CryptoBot",
                amount_str=fmt_usd(int(completed["amount"])),
                buyer_id=user.id,
                buyer_name=user.full_name,
                buyer_username=user.username or "",
            )
        else:
            uname = f"@{user.username}" if user.username else "без @username"
            for admin_id in config.admin_ids:
                try:
                    await bot.send_message(
                        admin_id,
                        f"💎 <b>Авто-продажа через CryptoBot!</b>\n"
                        f"Заказ: <code>#{completed['order_code']}</code>\n"
                        f"Товар: <b>{html.escape(order['item_title'])}</b> (×{completed['quantity']})\n"
                        f"Сумма: <b>{fmt_usd(int(completed['amount']))}</b>\n"
                        f"Покупатель: <b>{html.escape(user.full_name)}</b> ({uname})",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

    # ==========================================
    # 3. ОПЛАТА С ВНУТРЕННЕГО БАЛАНСА
    # ==========================================

    @router.callback_query(F.data.startswith("pay:balance:"))
    async def cb_pay_balance(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        if len(parts) < 4 or not (parts[2].isdigit() and parts[3].isdigit()) or not call.message:
            await call.answer()
            return

        item_id, qty = int(parts[2]), int(parts[3])
        item = await db.get_item(item_id)
        if not item or not item.get("is_active"):
            await call.answer("Товар недоступен", show_alert=True)
            return

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        pricing = calculate_order_pricing(item, qty, settings)
        cost_cents = pricing["total_usd_cents"]

        ok, status, info = await db.pay_with_balance(
            call.from_user.id, item_id, qty, cost_cents
        )
        if not ok or not info:
            if status.startswith("insufficient:"):
                _, bal, need = status.split(":")
                await call.answer(
                    f"❌ Недостаточно средств на балансе!\nУ вас: {fmt_usd(int(bal))}, нужно: {fmt_usd(int(need))}.\nПополните баланс в разделе «Профиль».",
                    show_alert=True,
                )
                return
            if status.startswith("out_of_stock:"):
                left = status.split(":")[1]
                await call.answer(f"На складе осталось только {left} шт.!", show_alert=True)
                return
            await call.answer("Не удалось оплатить с баланса", show_alert=True)
            return

        await call.answer("✅ Оплачено с баланса!")
        try:
            await call.message.delete()
        except Exception:
            pass

        buyer_bonus = await notify_purchase_bonuses(bot, db, call.from_user.id)
        await deliver_item_content(
            bot,
            call.message.chat.id,
            item,
            order_code=info["order_code"],
            delivered_keys=info["keys"],
            payment_kind="balance",
            bonus_earned=buyer_bonus,
            use_ce=use_ce,
            order_id=int(info["order_id"]),
            quantity=qty,
        )

        user = call.from_user
        if item.get("stock_mode") == "manual_order":
            await notify_admins_manual_order(
                bot,
                config.admin_ids,
                order_id=int(info["order_id"]),
                order_code=info["order_code"],
                item_title=item["title"],
                quantity=qty,
                payment_label="Внутренний баланс",
                amount_str=fmt_usd(cost_cents),
                buyer_id=user.id,
                buyer_name=user.full_name,
                buyer_username=user.username or "",
            )
        else:
            uname = f"@{user.username}" if user.username else "без @username"
            for admin_id in config.admin_ids:
                try:
                    await bot.send_message(
                        admin_id,
                        f"💰 <b>Продажа с внутреннего баланса!</b>\n"
                        f"Заказ: <code>#{info['order_code']}</code>\n"
                        f"Товар: <b>{html.escape(item['title'])}</b> (×{qty})\n"
                        f"Сумма: <b>{fmt_usd(cost_cents)}</b>\n"
                        f"Покупатель: <b>{html.escape(user.full_name)}</b> ({uname}, <code>{user.id}</code>)",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

    # ==========================================
    # 4. ОБМЕН ЗА БОНУСНЫЕ ЗВЁЗДЫ (С КРАСИВОЙ ВЫДАЧЕЙ)
    # ==========================================

    @router.callback_query(F.data.startswith("pay:bonus:"))
    async def cb_pay_bonus(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        if len(parts) < 3 or not parts[2].isdigit() or not call.message:
            await call.answer()
            return

        item_id = int(parts[2])
        qty = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 1
        item = await db.get_item(item_id)
        if not item or not item.get("is_active"):
            await call.answer("Материал недоступен", show_alert=True)
            return

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"

        ok, status, info = await db.spend_bonus_for_item(call.from_user.id, item_id, qty)
        if not ok or not info:
            if status == "already_owned":
                await call.answer("У вас уже открыт доступ!", show_alert=True)
                await deliver_item_content(bot, call.message.chat.id, item, use_ce=use_ce)
                return
            if status.startswith("insufficient:"):
                _, bal, cost = status.split(":")
                await call.answer(
                    f"❌ Недостаточно бонусных звёзд!\nВаш баланс: {bal} ⭐️, нужно: {cost} ⭐️.\nПриглашайте друзей в разделе «Бонусная система»!",
                    show_alert=True,
                )
                return
            if status.startswith("out_of_stock:"):
                left = status.split(":")[1]
                await call.answer(f"На складе осталось только {left} шт.!", show_alert=True)
                return
            await call.answer("Этот товар нельзя обменять за бонусы", show_alert=True)
            return

        await call.answer("🎉 Обмен выполнен!")
        try:
            await call.message.delete()
        except Exception:
            pass

        await deliver_item_content(
            bot,
            call.message.chat.id,
            item,
            order_code=info["order_code"],
            delivered_keys=info["keys"],
            payment_kind="bonus",
            bonus_spent=info["total_cost"],
            use_ce=use_ce,
            order_id=int(info["order_id"]),
            quantity=qty,
        )

        user = call.from_user
        b_word = plural_ru(info["total_cost"], ("бонус", "бонуса", "бонусов"))
        if item.get("stock_mode") == "manual_order":
            await notify_admins_manual_order(
                bot,
                config.admin_ids,
                order_id=int(info["order_id"]),
                order_code=info["order_code"],
                item_title=item["title"],
                quantity=qty,
                payment_label="Обмен бонусов",
                amount_str=f"{info['total_cost']} {b_word}",
                buyer_id=user.id,
                buyer_name=user.full_name,
                buyer_username=user.username or "",
            )
        else:
            uname = f"@{user.username}" if user.username else "без @username"
            notify_text = (
                f"🎁 <b>Обмен бонусных звёзд!</b>\n"
                f"Заказ: <code>#{info['order_code']}</code>\n"
                f"Товар: <b>{html.escape(item['title'])}</b> (×{qty})\n"
                f"Списано: <b>{info['total_cost']} {b_word}</b>\n"
                f"Пользователь: <b>{html.escape(user.full_name)}</b> ({uname}, <code>{user.id}</code>)"
            )
            for admin_id in config.admin_ids:
                try:
                    await bot.send_message(admin_id, notify_text, parse_mode="HTML")
                except Exception:
                    pass

    # ==========================================
    # 5. BINANCE AUTO-PAY (UID / BEP-20 / TRC-20) И СБП (СКРИНЫ 7 И 9)
    # ==========================================

    async def _create_and_show_binance_invoice(
        call: CallbackQuery,
        method: str,
        usd_cents: int,
        item_id: int | None,
        qty: int,
        order_type: str,
        settings: dict[str, str],
    ) -> None:
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        api_key = settings.get("binance_api_key", "").strip()
        api_secret = settings.get("binance_api_secret", "").strip()
        if not api_key or not api_secret:
            await call.answer(
                "⚠️ Администратор ещё не подключил Read-Only ключ Binance API в настройках!",
                show_alert=True,
            )
            return

        method_meta = {
            "binance_uid": (
                "Способ: Binance UID",
                settings.get("binance_uid", "").strip(),
                "UID для перевода",
                "Скопировать UID",
            ),
            "bep20": (
                "Сеть: USDT BEP-20",
                settings.get("bep20_address", "").strip(),
                "Адрес для перевода",
                "Скопировать адрес",
            ),
            "trc20": (
                "Сеть: USDT TRC-20",
                settings.get("trc20_address", "").strip(),
                "Адрес для перевода",
                "Скопировать адрес",
            ),
        }
        if method not in method_meta:
            await call.answer("Способ оплаты не поддерживается", show_alert=True)
            return

        net_label, address, addr_title, copy_btn_lbl = method_meta[method]
        if not address:
            await call.answer("Реквизиты для этого способа ещё не указаны", show_alert=True)
            return

        try:
            ttl_min = max(10, int(settings.get("binance_invoice_ttl_min", "30") or "30"))
        except ValueError:
            ttl_min = 30

        unique_milli = await db.allocate_unique_usdt_milli(usd_cents, method)
        usdt_str = format_milli_usdt(unique_milli)

        await call.answer()
        order_id, order_code = await db.create_order(
            user_id=call.from_user.id,
            item_id=item_id,
            payment_method=method,
            amount=usd_cents,
            currency="USD_CENTS",
            status="pending",
            quantity=qty,
            order_type=order_type,
            expected_amount_milli=unique_milli,
            ttl_minutes=ttl_min,
        )

        title_head = (
            f"Пополнение баланса"
            if order_type == "topup"
            else f"Оплата заказа"
        )
        text = (
            f"{ce('pig', use_ce)} <b>{title_head}</b> <code>#{order_code}</code>\n"
            f"{'─' * 22}\n\n"
            f"{ce('diamond', use_ce)} <b>{net_label}</b>\n"
            f"— К оплате: <code>{usdt_str}</code> USDT\n\n"
            f"{ce('coin', use_ce)} <b>{addr_title}:</b>\n"
            f"<code>{html.escape(address)}</code>\n\n"
            f"<blockquote>{ce('warn', use_ce)} Переведите точную сумму — по ней бот определяет платёж. "
            f"Зачисление автоматическое, обычно до 1 минуты.</blockquote>\n\n"
            f"Скопируйте сумму целиком, без округления. Если кошелёк не принимает все знаки, "
            f"отмените счёт до перевода и выберите другой способ. Уже отправили деньги? Нажмите «Проверить оплату»."
        )
        kb = build_invoice_kb(
            order_id=order_id,
            amount_copy=usdt_str,
            address_copy=address,
            address_label=copy_btn_lbl,
            is_auto_check=True,
            use_ce=use_ce,
        )
        sent_msg = await render_screen(call, text, kb)
        if sent_msg:
            await db.set_order_invoice_message(order_id, sent_msg.chat.id, sent_msg.message_id)

    @router.callback_query(F.data.startswith("pay:direct:"))
    async def cb_pay_direct(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        parts = (call.data or "").split(":")
        if len(parts) < 5 or not (parts[3].isdigit() and parts[4].isdigit()):
            await call.answer()
            return

        method, item_id, qty = parts[2], int(parts[3]), int(parts[4])
        item = await db.get_item(item_id)
        if not item or not item.get("is_active"):
            await call.answer("Товар недоступен", show_alert=True)
            return

        if item.get("stock_mode") == "keys" and int(item.get("stock_count") or 0) < qty:
            await call.answer("Недостаточно товара на складе!", show_alert=True)
            return

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        pricing = calculate_order_pricing(item, qty, settings)

        # Полная автоматика через Binance API (без проверки чеков!)
        if method in BINANCE_METHODS:
            if pricing["total_usd_cents"] <= 0:
                await call.answer("У товара не указана цена в USD", show_alert=True)
                return
            await _create_and_show_binance_invoice(
                call=call,
                method=method,
                usd_cents=pricing["total_usd_cents"],
                item_id=item_id,
                qty=qty,
                order_type="item",
                settings=settings,
            )
            return

        # Запасной СБП / Карта (только если включён вручную)
        if method != "manual":
            await call.answer("Способ оплаты не поддерживается", show_alert=True)
            return

        address = settings.get("payment_requisites", "").strip()
        if not address:
            await call.answer("Реквизиты ещё не указаны", show_alert=True)
            return

        amount_int = pricing["total_rub"]
        await call.answer()
        order_id, order_code = await db.create_order(
            user_id=call.from_user.id,
            item_id=item_id,
            payment_method="manual",
            amount=amount_int,
            currency="RUB",
            status="pending",
            quantity=qty,
        )

        text = (
            f"{ce('pig', use_ce)} <b>Оплата заказа</b> <code>#{order_code}</code>\n"
            f"{'─' * 22}\n\n"
            f"{ce('id_card', use_ce)} <b>Способ: СБП / Карта</b>\n"
            f"— К оплате: <code>{amount_int} ₽</code>\n\n"
            f"{ce('coin', use_ce)} <b>Реквизиты для перевода:</b>\n"
            f"<code>{html.escape(address)}</code>\n\n"
            f"<blockquote>{ce('warn', use_ce)} Переведите точную сумму и нажмите «Я оплатил (отправить чек)».</blockquote>"
        )
        kb = build_invoice_kb(
            order_id=order_id,
            amount_copy=str(amount_int),
            address_copy=address,
            address_label="Скопировать реквизиты",
            is_auto_check=False,
            use_ce=use_ce,
        )
        await render_screen(call, text, kb)

    @router.callback_query(F.data.startswith("pay:receipt:"))
    async def cb_pay_receipt(call: CallbackQuery, state: FSMContext) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        order_id = int(raw_id)
        order = await db.get_order(order_id)
        if not order or order["user_id"] != call.from_user.id or order["status"] != "pending":
            await call.answer("Счёт не найден или уже закрыт", show_alert=True)
            return

        await call.answer()
        await state.set_state(PaymentStates.waiting_receipt)
        await state.update_data(receipt_order_id=order_id)
        await render_screen(
            call,
            f"🧾 <b>Подтверждение оплаты счёта #{order['order_code']}</b>\n\n"
            f"Отправьте сюда <b>скриншот / PDF-чек</b> перевода или хэш транзакции (TxID):",
            build_cancel_kb(f"pay:cancel:{order_id}"),
        )

    @router.message(PaymentStates.waiting_receipt)
    async def process_manual_receipt(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        order_id = data.get("receipt_order_id")
        user = message.from_user
        if not order_id or not user:
            await state.clear()
            return

        order = await db.get_order(int(order_id))
        if not order or order["status"] != "pending":
            await state.clear()
            await message.answer("Этот счёт уже неактивен.")
            return

        file_id = ""
        file_type = ""
        note = (message.caption or message.text or "").strip()

        if message.photo:
            file_id = message.photo[-1].file_id
            file_type = "photo"
        elif message.document:
            file_id = message.document.file_id
            file_type = "document"
        elif note:
            file_type = "text"
        else:
            await message.answer("Отправьте скриншот чека (фото/файл) или текст с деталями перевода.")
            return

        await state.clear()
        await db.attach_receipt_to_order(order["id"], file_id, file_type, note)

        await message.answer(
            f"⏳ <b>Чек по заказу <code>#{order['order_code']}</code> отправлен на проверку!</b>\n\n"
            "Как только администратор подтвердит оплату, бот сразу пришлёт вам товар сюда в чат.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="↩️ Главное меню", callback_data="nav:home")]
                ]
            ),
        )

        amt_str = (
            fmt_usd(int(order["amount"]))
            if order["currency"] == "USD_CENTS"
            else f"{order['amount']} {order['currency']}"
        )
        uname = f"@{user.username}" if user.username else "без @username"
        admin_caption = (
            f"🧾 <b>Новая оплата на проверку #{order['order_code']}</b>\n"
            f"Способ: <b>{order['payment_method'].upper()}</b>\n"
            f"Товар: <b>{html.escape(order['item_title'])}</b> (×{order.get('quantity', 1)})\n"
            f"Сумма: <b>{amt_str}</b>\n"
            f"Покупатель: <b>{html.escape(user.full_name)}</b> ({uname}, <code>{user.id}</code>)"
        )
        if note:
            admin_caption += f"\nКомментарий: <i>{html.escape(note[:400])}</i>"

        review_kb = build_order_review_kb(order_id=order["id"], user_id=user.id)
        for admin_id in config.admin_ids:
            try:
                if file_type == "photo" and file_id:
                    await bot.send_photo(
                        chat_id=admin_id,
                        photo=file_id,
                        caption=admin_caption[:1024],
                        parse_mode="HTML",
                        reply_markup=review_kb,
                    )
                elif file_type == "document" and file_id:
                    await bot.send_document(
                        chat_id=admin_id,
                        document=file_id,
                        caption=admin_caption[:1024],
                        parse_mode="HTML",
                        reply_markup=review_kb,
                    )
                else:
                    await bot.send_message(
                        chat_id=admin_id,
                        text=admin_caption,
                        parse_mode="HTML",
                        reply_markup=review_kb,
                    )
            except Exception as exc:
                logger.warning("Ошибка отправки заявки #%s админу %s: %s", order["id"], admin_id, exc)

    @router.callback_query(F.data.startswith("pay:cancel:"))
    async def cb_pay_cancel(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        raw_id = (call.data or "").split(":")[-1]
        if raw_id.isdigit():
            await db.cancel_order(int(raw_id), call.from_user.id)
        await call.answer("Счёт отменён")
        await render_screen(
            call,
            "❌ <b>Счёт отменён.</b> Вы можете вернуться в каталог или главное меню.",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🛒 В каталог", callback_data="nav:shop")],
                    [InlineKeyboardButton(text="↩️ Главное меню", callback_data="nav:home")],
                ]
            ),
        )

    # ==========================================
    # 6. ПОПОЛНЕНИЕ ВНУТРЕННЕГО БАЛАНСА
    # ==========================================

    @router.callback_query(F.data == "topup:start")
    async def cb_topup_start(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="$3", callback_data="topup:amt:300"),
                    InlineKeyboardButton(text="$5", callback_data="topup:amt:500"),
                    InlineKeyboardButton(text="$10", callback_data="topup:amt:1000"),
                ],
                [
                    InlineKeyboardButton(text="$25", callback_data="topup:amt:2500"),
                    InlineKeyboardButton(text="$50", callback_data="topup:amt:5000"),
                ],
                [
                    InlineKeyboardButton(
                        text="✏️ Другая сумма ($)", callback_data="topup:custom"
                    )
                ],
                [InlineKeyboardButton(text="↩️ В профиль", callback_data="nav:profile")],
            ]
        )
        await render_screen(
            call,
            f"{ce('money_bag', use_ce)} <b>Пополнение баланса</b>\n\n"
            f"Выберите сумму пополнения в USD {ce('arrow_down', use_ce)}",
            kb,
        )

    @router.callback_query(F.data == "topup:custom")
    async def cb_topup_custom(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(PaymentStates.waiting_topup_amount)
        await render_screen(
            call,
            "✏️ Введите сумму пополнения в USD (например: <code>5</code> или <code>12.5</code>):",
            build_cancel_kb("nav:profile"),
        )

    @router.message(PaymentStates.waiting_topup_amount)
    async def process_topup_amount(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").strip().replace(",", ".")
        try:
            val = float(raw)
        except ValueError:
            await message.answer("Введите корректное число в USD, например: <code>5</code>", parse_mode="HTML")
            return
        cents = round(val * 100)
        if cents < 100 or cents > 1000000:
            await message.answer("Сумма должна быть от $1 до $10 000.")
            return
        await state.clear()
        await show_topup_methods(message, cents)

    async def show_topup_methods(event: Message | CallbackQuery, usd_cents: int) -> None:
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        try:
            stars_rate = max(1, int(settings.get("stars_per_usd", "77") or "77"))
        except ValueError:
            stars_rate = 77
        try:
            rub_rate = max(1, int(settings.get("rub_per_usd", "95") or "95"))
        except ValueError:
            rub_rate = 95
        stars_cost = max(1, round((usd_cents / 100.0) * stars_rate))
        rub_cost = max(1, math.ceil((usd_cents / 100.0) * rub_rate))

        rows: list[list[InlineKeyboardButton]] = []
        if (
            settings.get("enable_crystalpay") == "1"
            and settings.get("crystalpay_login", "").strip()
            and settings.get("crystalpay_secret", "").strip()
        ):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🏦 СБП · {rub_cost} ₽ (авто)",
                        callback_data=f"topup:pay:crystalpay:{usd_cents}",
                        style=ButtonStyle.SUCCESS,
                    )
                ]
            )
        binance_row: list[InlineKeyboardButton] = []
        has_b_keys = bool(
            settings.get("binance_api_key", "").strip()
            and settings.get("binance_api_secret", "").strip()
        )
        if has_b_keys:
            if settings.get("enable_trc20") == "1" and settings.get("trc20_address", "").strip():
                binance_row.append(
                    InlineKeyboardButton(text="🔺 TRC20", callback_data=f"topup:pay:trc20:{usd_cents}")
                )
            if settings.get("enable_binance_uid") == "1" and settings.get("binance_uid", "").strip():
                binance_row.append(
                    InlineKeyboardButton(text="🟡 Binance UID", callback_data=f"topup:pay:binance_uid:{usd_cents}")
                )
            if settings.get("enable_bep20") == "1" and settings.get("bep20_address", "").strip():
                binance_row.append(
                    InlineKeyboardButton(text="🟡 BEP20", callback_data=f"topup:pay:bep20:{usd_cents}")
                )
        if binance_row:
            rows.append(binance_row)

        if settings.get("enable_stars", "1") == "1":
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"⭐️ Telegram Stars ({stars_cost} ⭐️)",
                        callback_data=f"topup:pay:stars:{usd_cents}",
                    )
                ]
            )
        if settings.get("enable_cryptobot") == "1" and settings.get("cryptobot_token", "").strip():
            rows.append(
                [
                    InlineKeyboardButton(
                        text="💎 CryptoBot (USDT / TON)",
                        callback_data=f"topup:pay:cryptobot:{usd_cents}",
                    )
                ]
            )
        rows.append([InlineKeyboardButton(text="↩️ Назад", callback_data="topup:start")])
        await render_screen(
            event,
            f"{ce('money_bag', use_ce)} <b>Пополнение баланса на {fmt_usd(usd_cents)}</b>\n\nВыберите способ оплаты:",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data.startswith("topup:amt:"))
    async def cb_topup_amt(call: CallbackQuery) -> None:
        raw = (call.data or "").split(":")[-1]
        if not raw.isdigit():
            await call.answer()
            return
        await call.answer()
        await show_topup_methods(call, int(raw))

    @router.callback_query(F.data.startswith("topup:pay:"))
    async def cb_topup_pay(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        if len(parts) != 4 or not parts[3].isdigit() or not call.message:
            await call.answer()
            return
        method, usd_cents = parts[2], int(parts[3])
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"

        if method in BINANCE_METHODS:
            await _create_and_show_binance_invoice(
                call=call,
                method=method,
                usd_cents=usd_cents,
                item_id=None,
                qty=1,
                order_type="topup",
                settings=settings,
            )
            return

        if method == "stars":
            await call.answer()
            stars_rate = max(1, int(settings.get("stars_per_usd", "77") or "77"))
            stars_cost = max(1, round((usd_cents / 100.0) * stars_rate))
            await bot.send_invoice(
                chat_id=call.message.chat.id,
                title=f"Пополнение баланса {fmt_usd(usd_cents)}",
                description=f"Зачисление {fmt_usd(usd_cents)} на внутренний баланс бота",
                payload=f"stars_topup:{usd_cents}:{call.from_user.id}",
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label=f"Баланс {fmt_usd(usd_cents)}", amount=stars_cost)],
            )
            return

        if method == "crystalpay":
            login = settings.get("crystalpay_login", "").strip()
            sec = settings.get("crystalpay_secret", "").strip()
            salt = settings.get("crystalpay_salt", "").strip()
            if settings.get("enable_crystalpay") != "1" or not login or not sec:
                await call.answer("Автооплата по СБП не настроена", show_alert=True)
                return
            try:
                rub_rate = max(1, int(settings.get("rub_per_usd", "95") or "95"))
            except ValueError:
                rub_rate = 95
            rub_amount = max(1, math.ceil((usd_cents / 100.0) * rub_rate))
            await call.answer("Создаю ссылку на оплату СБП...")
            order_id, code = await db.create_order(
                user_id=call.from_user.id,
                item_id=None,
                payment_method="crystalpay",
                amount=usd_cents,
                currency="USD_CENTS",
                status="pending",
                order_type="topup",
            )
            me = await bot.get_me()
            bot_url = f"https://t.me/{me.username}" if me and me.username else ""
            ext_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
            cb_url = f"{ext_url}/webhook/crystalpay" if ext_url else ""

            client = CrystalPayClient(auth_login=login, auth_secret=sec, salt=salt)
            try:
                inv = await client.create_invoice(
                    amount_rub=rub_amount,
                    description=f"Пополнение баланса #{code} ({fmt_usd(usd_cents)})",
                    extra=f"topup:{order_id}:{code}",
                    redirect_url=bot_url,
                    callback_url=cb_url,
                )
                pool = db._require_pool()
                await pool.execute(
                    "UPDATE orders SET external_invoice_id = $2 WHERE id = $1",
                    order_id,
                    inv["invoice_id"],
                )
                pay_url = inv["url"]
            except Exception as exc:
                logger.warning("CrystalPay topup error: %s", exc)
                await db.cancel_order(order_id, call.from_user.id)
                await call.message.answer("⚠️ Ошибка создания счёта СБП (CrystalPay).")
                return

            sent_msg = await render_screen(
                call,
                f"{ce('pig', use_ce)} <b>Пополнение баланса</b> <code>#{code}</code>\n"
                f"{'─' * 22}\n\n"
                f"{ce('id_card', use_ce)} <b>Способ: СБП (автооплата)</b>\n"
                f"— К оплате: <code>{rub_amount} ₽</code> (зачисление: <b>{fmt_usd(usd_cents)}</b>)\n\n"
                f"<blockquote>{ce('warn', use_ce)} Оплатите по СБП — баланс пополнится автоматически (или нажмите «Проверить оплату»).</blockquote>",
                build_invoice_kb(
                    order_id=order_id,
                    amount_copy="",
                    address_copy="",
                    pay_url=pay_url,
                    is_auto_check=True,
                    use_ce=use_ce,
                ),
            )
            if sent_msg:
                await db.set_order_invoice_message(order_id, sent_msg.chat.id, sent_msg.message_id)
            return

        if method == "cryptobot":
            token = settings.get("cryptobot_token", "").strip()
            if not token:
                await call.answer("CryptoBot не настроен", show_alert=True)
                return
            await call.answer("Создаю счёт...")
            order_id, code = await db.create_order(
                user_id=call.from_user.id,
                item_id=None,
                payment_method="cryptobot",
                amount=usd_cents,
                currency="USD_CENTS",
                status="pending",
                order_type="topup",
            )
            client = CryptoBotClient(
                token=token, testnet=(settings.get("cryptobot_testnet") == "1")
            )
            try:
                inv = await client.create_invoice(
                    amount_usd=usd_cents / 100.0,
                    description=f"Пополнение баланса #{code} ({fmt_usd(usd_cents)})",
                    payload=f"topup:{order_id}:{code}",
                )
                pool = db._require_pool()
                await pool.execute(
                    "UPDATE orders SET external_invoice_id = $2 WHERE id = $1",
                    order_id,
                    str(inv["invoice_id"]),
                )
                pay_url = inv.get("bot_invoice_url") or inv.get("pay_url") or ""
            except Exception as exc:
                logger.warning("CryptoBot topup error: %s", exc)
                await db.cancel_order(order_id, call.from_user.id)
                await call.message.answer("⚠️ Ошибка создания счёта CryptoBot.")
                return

            await render_screen(
                call,
                f"{ce('pig', use_ce)} <b>Пополнение баланса</b> <code>#{code}</code>\n"
                f"{'─' * 22}\n\n"
                f"— К оплате: <code>{usd_cents / 100.0:.2f} USD</code>\n\n"
                f"<blockquote>{ce('warn', use_ce)} Оплатите счёт в CryptoBot и нажмите «Проверить оплату».</blockquote>",
                build_invoice_kb(
                    order_id=order_id,
                    amount_copy="",
                    address_copy="",
                    pay_url=pay_url,
                    is_auto_check=True,
                    use_ce=use_ce,
                ),
            )

    # ==========================================
    # 7. АВТОАКТИВАЦИЯ SUBHELP API (ВВОД ДАННЫХ, СТАТУС, ОБНОВЛЕНИЕ)
    # ==========================================

    @router.callback_query(F.data.startswith("act:enter:"))
    async def cb_act_enter(call: CallbackQuery, state: FSMContext) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        order_id = int(raw_id)
        order = await db.get_order(order_id)
        if not order or int(order["user_id"]) != call.from_user.id or order["status"] != "paid":
            await call.answer("Заказ не найден или ещё не оплачен", show_alert=True)
            return

        item = await db.get_item(int(order["item_id"])) if order.get("item_id") else None
        if not item or item.get("stock_mode") != "subhelp_auto":
            await call.answer("Для этого заказа автоактивация не требуется", show_alert=True)
            return

        existing_jobs = await db.get_activation_jobs_by_order(order_id)
        used_jobs = [
            j for j in existing_jobs
            if j.get("status") not in ("failed", "action_required") or j.get("refunded")
        ]
        qty = max(1, int(order.get("quantity") or 1))
        remaining = qty - len(used_jobs)
        if remaining <= 0:
            await call.answer("Все аккаунты по этому заказу уже отправлены в работу!", show_alert=True)
            return

        await call.answer()
        await state.set_state(PaymentStates.waiting_activation_creds)
        await state.update_data(
            act_order_id=order_id,
            act_item_id=int(item["id"]),
            act_remaining=remaining,
        )

        lines_hint = (
            "Отправьте данные <b>1 аккаунта</b> одной строкой:"
            if remaining == 1
            else f"Отправьте ровно <b>{remaining} аккаунтов</b> (по 1 на каждой строке):"
        )
        text = (
            f"🔑 <b>Ввод данных для активации</b> · <code>#{html.escape(order.get('order_code') or str(order_id))}</code>\n"
            f"Товар: <b>{html.escape(item['title'])}</b>\n\n"
            f"{lines_hint}\n"
            f"<code>email@gmail.com|password|2FA_SECRET</code>\n\n"
            f"<blockquote>"
            f"• <b>2FA_SECRET</b> — длинный ключ настройки Google Authenticator (16–128 символов Base32), "
            f"<b>не</b> 6-значный одноразовый код!\n"
            f"• Также поддерживаются 2 разных 8-значных резервных кода: "
            f"<code>email|password|12345678|87654321</code>\n"
            f"• Ваше сообщение с паролем будет <b>сразу удалено из чата</b> после получения.\n"
            f"• При ошибке активации <b>оплата сохраняется</b> — можно исправить данные и повторить ввод."
            f"</blockquote>\n\n"
            f'📖 <a href="https://telegra.ph/Instrukciya-Google-AI-Pro-NeuroAdmin-12-11-2">Подробная инструкция (как получить ключ 2FA)</a>'
        )
        await render_screen(call, text, build_cancel_kb("nav:my_items"))

    @router.message(PaymentStates.waiting_activation_creds)
    async def process_activation_creds(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        raw_text = (message.text or "").strip()
        # Немедленно удаляем сообщение с паролем и 2FA из истории чата!
        try:
            await message.delete()
        except Exception:
            pass

        data = await state.get_data()
        order_id = int(data.get("act_order_id") or 0)
        item_id = int(data.get("act_item_id") or 0)
        if not order_id or not item_id or not message.from_user:
            await state.clear()
            return

        order = await db.get_order(order_id)
        item = await db.get_item(item_id)
        if not order or not item or int(order["user_id"]) != message.from_user.id or order["status"] != "paid":
            await state.clear()
            await message.answer("❌ Заказ недоступен.", reply_markup=build_cancel_kb("nav:home"))
            return

        existing_jobs = await db.get_activation_jobs_by_order(order_id)
        used_jobs = [
            j for j in existing_jobs
            if j.get("status") not in ("failed", "action_required") or j.get("refunded")
        ]
        qty = max(1, int(order.get("quantity") or 1))
        remaining = qty - len(used_jobs)
        if remaining <= 0:
            await state.clear()
            await message.answer("Все аккаунты по этому заказу уже приняты в работу.")
            return

        accounts, err_text = parse_gemini_accounts(raw_text, expected_qty=remaining)
        if err_text:
            await message.answer(
                f"{err_text}\n\n<i>Ваше предыдущее сообщение удалено для безопасности. Попробуйте ещё раз:</i>",
                parse_mode="HTML",
                reply_markup=build_cancel_kb("nav:my_items"),
                disable_web_page_preview=True,
            )
            return

        await state.clear()

        # Определяем сумму возврата за 1 аккаунт (в USD центах)
        if order.get("currency") == "USD_CENTS" and int(order.get("amount") or 0) > 0:
            unit_refund_cents = max(1, int(order["amount"]) // qty)
        else:
            unit_refund_cents = max(0, int(item.get("price_usd_cents") or 500))

        product = (item.get("subhelp_product") or "gemini").strip().lower()
        uid = message.from_user.id
        uname = message.from_user.username or ""

        for acc in accounts:
            enc = encrypt_creds(acc, config.bot_token)
            cdk = await db.claim_next_stock_key(item_id, uid, order_id)
            initial_status = "submitting" if cdk else "queued"
            job = await db.create_activation_job(
                order_id=order_id,
                user_id=uid,
                item_id=item_id,
                product=product,
                account_email=acc["email"],
                encrypted_creds=enc,
                refund_cents=unit_refund_cents,
                cdk_code=cdk or "",
                status=initial_status,
            )
            job["item_title"] = item["title"]
            job["username"] = uname

            # Отправляем живую карточку Скрина 4
            await send_or_update_job_card(bot, db, job, force_new_message=False)

            if cdk:
                await submit_job_to_subhelp(bot, db, config, int(job["id"]))
            else:
                await notify_admins_queued_job(bot, config, job)

    @router.callback_query(F.data.startswith("act:view:"))
    async def cb_act_view(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        job = await db.get_activation_job(int(raw_id))
        if not job or (
            int(job["user_id"]) != call.from_user.id
            and call.from_user.id not in config.admin_ids
        ):
            await call.answer("Заявка не найдена", show_alert=True)
            return
        await call.answer()
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        guide_url = settings.get("subhelp_profile_guide_url", "https://pay.google.com").strip()
        from app.services.subhelp_watcher import render_activation_card

        text, kb = render_activation_card(job, profile_guide_url=guide_url, use_ce=use_ce)
        sent = await render_screen(call, text, kb)
        if sent and int(job["user_id"]) == call.from_user.id:
            await db.set_job_status_message(int(job["id"]), sent.chat.id, sent.message_id)

    @router.callback_query(F.data.startswith("act:refresh:"))
    async def cb_act_refresh(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        job = await db.get_activation_job(int(raw_id))
        if not job or (
            int(job["user_id"]) != call.from_user.id
            and call.from_user.id not in config.admin_ids
        ):
            await call.answer("Заявка не найдена", show_alert=True)
            return

        status = str(job.get("status") or "")
        if status in ("processing", "review") and job.get("subhelp_activation_id"):
            # Соблюдаем ограничение SubHelp API (>= 12 сек между опросами одного ID)
            upd = job.get("updated_at")
            now = datetime.now(timezone.utc)
            dt = upd if (upd and upd.tzinfo) else (upd.replace(tzinfo=timezone.utc) if upd else None)
            if dt and (now - dt).total_seconds() >= 12:
                await call.answer("Проверяю статус в реальном времени...")
                await poll_single_activation_job(bot, db, config, job)
                return

        await call.answer("Статус обновлён")
        await send_or_update_job_card(bot, db, job, force_new_message=False)

    return router
