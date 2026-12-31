import html
import logging
import re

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

from app.config import Config, SUPPORT_URL, SUPPORT_USERNAME
from app.database import Database
from app.emojis import ce, fmt_usd, plural_ru
from app.handlers.user import SubscriptionGateMiddleware, render_screen
from app.keyboards import (
    build_cancel_kb,
    build_checkout_kb,
    build_invoice_kb,
    make_btn,
)
from app.product_types import allows_quantity, is_digital, is_stock_based
from app.services.binance_watcher import (
    BINANCE_METHODS,
    check_and_finalize_binance_orders,
)
from app.services.delivery import deliver_item_content, notify_admins_missing_codes
from app.services.payment_gateways import (
    CryptoBotClient,
    PlategaClient,
    calculate_order_pricing,
    format_milli_usdt,
    format_rub,
    format_usd_with_rub,
    get_max_topup_usd_cents,
    get_max_tx_rub,
    max_qty_within_rub_limit,
    rub_for_usd_cents,
)
from app.services.platega_service import (
    check_and_finalize_platega_order,
    get_platega_credentials,
    get_platega_min_rub,
    is_platega_enabled,
)

logger = logging.getLogger(__name__)


class PaymentStates(StatesGroup):
    waiting_custom_qty = State()
    waiting_topup_amount = State()


def _strip_html(raw: str) -> str:
    clean = re.sub(r"<[^>]+>", "", raw or "").strip()
    return clean or "Оплата цифрового товара"


async def notify_purchase_bonuses(
    bot: Bot,
    db: Database,
    buyer_id: int,
    order_id: int | None = None,
) -> int:
    """
    Начисляет бонусы за фактически выданную покупку рефереру и самому покупателю.
    Возвращает количество бонусных звёзд, начисленных покупателю (чтобы показать в карточке заказа).
    """
    res = await db.process_purchase_bonuses(buyer_id, order_id=order_id)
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
        if allows_quantity(item):
            hard_cap = max(20, int(item.get("stock_count") or 0))
            if qty > hard_cap:
                qty = hard_cap
        else:
            qty = 1

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        max_tx_rub = get_max_tx_rub(settings)
        u = await db.get_user(user_id)
        bal_cents = int(u["balance_cents"]) if u else 0
        bonus_stars = int(u["bonus_stars"]) if u else 0
        pricing = calculate_order_pricing(item, qty, settings)

        if pricing["total_rub"] > max_tx_rub:
            err_msg = (
                f"❌ Сумма заказа ({format_rub(pricing['total_rub'])}) превышает лимит одной транзакции "
                f"({format_rub(max_tx_rub)}). Выберите меньшее количество."
            )
            if isinstance(event, CallbackQuery):
                await event.answer(err_msg, show_alert=True)
            else:
                await event.answer(err_msg)
            return

        if pricing["total_rub"] > 0 and pricing["total_usd_cents"] > 0:
            total_str = f"<b>{format_rub(pricing['total_rub'])}</b> ({fmt_usd(pricing['total_usd_cents'])})"
            unit_str = f"<b>{format_rub(pricing['unit_rub'])}</b> ({fmt_usd(pricing['unit_usd_cents'])})"
            if pricing["total_stars"] > 0:
                total_str += f" <i>({pricing['total_stars']} ⭐️)</i>"
        elif pricing["total_usd_cents"] > 0:
            total_str = f"<b>{fmt_usd(pricing['total_usd_cents'])}</b>"
            unit_str = f"<b>{fmt_usd(pricing['unit_usd_cents'])}</b>"
            if pricing["total_stars"] > 0:
                total_str += f" <i>({pricing['total_stars']} ⭐️)</i>"
        elif pricing["total_stars"] > 0:
            total_str = f"<b>{pricing['total_stars']}</b> {ce('star', use_ce)}"
            unit_str = f"<b>{pricing['unit_stars']}</b> {ce('star', use_ce)}"
        elif pricing["total_rub"] > 0:
            total_str = f"<b>{format_rub(pricing['total_rub'])}</b>"
            unit_str = f"<b>{format_rub(pricing['unit_rub'])}</b>"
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
            f"<blockquote>‼️ <b>НЕ НАШЛИ ПОДХОДЯЩИЙ СПОСОБ ОПЛАТЫ?</b>\n"
            f'Напишите в поддержку <a href="{SUPPORT_URL}">{SUPPORT_USERNAME}</a> — подберём удобный вариант!</blockquote>\n\n'
            f"Выберите способ оплаты:"
        )
        kb = build_checkout_kb(
            item=item,
            quantity=qty,
            settings=settings,
            user_balance_cents=bal_cents,
            user_bonus_stars=bonus_stars,
            config=config,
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
        settings = await db.get_all_settings()
        max_tx_rub = get_max_tx_rub(settings)
        hard_cap = max(20, int(item.get("stock_count") or 0))
        max_qty = max_qty_within_rub_limit(item, settings, hard_cap=hard_cap)
        if max_qty < 1:
            await call.answer(
                f"Стоимость товара превышает лимит одной транзакции ({format_rub(max_tx_rub)})!",
                show_alert=True,
            )
            return
        await call.answer()
        await state.set_state(PaymentStates.waiting_custom_qty)
        await state.update_data(qty_item_id=item_id, qty_max=max_qty)
        hint_line = (
            f"Максимум за 1 заказ: <b>{max_qty} шт.</b> "
            f"(с учётом лимита <b>{format_rub(max_tx_rub)}</b> на 1 операцию).\n"
            f"Введите число от 1 до {max_qty}:"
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
        qty = int(raw)
        item = await db.get_item(item_id)
        settings = await db.get_all_settings()
        max_tx_rub = get_max_tx_rub(settings)
        if item:
            pricing = calculate_order_pricing(item, qty, settings)
            if pricing["total_rub"] > max_tx_rub:
                await message.answer(
                    f"❌ Сумма заказа ({format_rub(pricing['total_rub'])}) превышает лимит одной операции "
                    f"<b>{format_rub(max_tx_rub)}</b>. Введите меньшее количество.",
                    parse_mode="HTML",
                )
                return
        await state.clear()
        await show_checkout_screen(message, message.from_user.id, item_id, qty)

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

        is_code_item = is_stock_based(item) or is_digital(item)
        if not allows_quantity(item):
            qty = 1
        if not is_code_item and await db.has_access(call.from_user.id, item_id):
            await call.answer("У вас уже открыт доступ!", show_alert=True)
            await deliver_item_content(bot, call.message.chat.id, item)
            return

        settings = await db.get_all_settings()
        max_tx_rub = get_max_tx_rub(settings)
        pricing = calculate_order_pricing(item, qty, settings)
        if pricing["total_rub"] > max_tx_rub:
            await call.answer(
                f"Сумма заказа превышает лимит одной транзакции ({format_rub(max_tx_rub)})!",
                show_alert=True,
            )
            return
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
                            text="✖ Отмена",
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
                new_bal_cents = int(u["balance_cents"]) if u else usd_cents
                await message.answer(
                    f"{ce('check_box', use_ce)} <b>Баланс пополнен на {format_usd_with_rub(usd_cents, settings)}!</b>\n"
                    f"Номер операции: <code>#{code}</code>\n"
                    f"{ce('money_bag', use_ce)} Текущий баланс: <b>{format_usd_with_rub(new_bal_cents, settings)}</b>",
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
        completed, keys = await db.complete_order_atomically(order_id)
        delivery_status = str((completed or {}).get("delivery_status") or "delivered")
        missing_count = int((completed or {}).get("missing_count") or 0)
        buyer_bonus = await notify_purchase_bonuses(
            bot, db, user.id, order_id=order_id
        )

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
                delivery_status=delivery_status,
            )

        if item and delivery_status == "waiting_codes":
            await notify_admins_missing_codes(
                bot,
                config.admin_ids,
                item_id=item_id,
                order_id=order_id,
                order_code=order_code,
                item_title=item["title"],
                quantity=qty,
                missing_count=missing_count,
                payment_label="Telegram Stars",
                amount_str=f"⭐️ {sp.total_amount} XTR",
                buyer_id=user.id,
                buyer_name=user.full_name,
                buyer_username=user.username or "",
                stock_mode=str(item.get("stock_mode") or "keys"),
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
    # 1.5. PLATEGA (АВТООПЛАТА СБП / КРИПТА)
    # ==========================================

    cached_bot_username: dict[str, str] = {"value": ""}

    async def _get_bot_return_url(bot: Bot) -> str:
        uname = cached_bot_username["value"]
        if not uname:
            try:
                me = await bot.get_me()
                uname = (me.username or "").strip()
                cached_bot_username["value"] = uname
            except Exception:
                uname = ""
        return f"https://t.me/{uname}" if uname else ""

    async def _create_and_show_platega_invoice(
        call: CallbackQuery,
        bot: Bot,
        *,
        rub_amount: int,
        usd_cents: int,
        item: dict | None,
        qty: int,
        order_type: str,
        settings: dict[str, str],
    ) -> None:
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        if not is_platega_enabled(settings, config):
            await call.answer("Оплата через Platega временно недоступна", show_alert=True)
            return

        min_rub = get_platega_min_rub(settings)
        max_tx_rub = get_max_tx_rub(settings)
        if rub_amount < min_rub:
            await call.answer(
                f"Минимальная сумма оплаты через Platega — {format_rub(min_rub)}",
                show_alert=True,
            )
            return
        if rub_amount > max_tx_rub:
            await call.answer(
                f"Сумма превышает лимит одной транзакции ({format_rub(max_tx_rub)})!",
                show_alert=True,
            )
            return

        merchant_id, api_secret, base_url = get_platega_credentials(settings, config)
        await call.answer("Создаю счёт в Platega...")

        if order_type == "topup":
            order_id, order_code = await db.create_order(
                user_id=call.from_user.id,
                item_id=None,
                payment_method="platega",
                amount=usd_cents,
                currency="USD_CENTS",
                status="pending",
                quantity=1,
                order_type="topup",
                expected_amount_milli=int(rub_amount) * 1000,
                ttl_minutes=30,
            )
            desc = f"Пополнение баланса #{order_code} ({fmt_usd(usd_cents)})"
            payload_str = f"topup:{order_id}:{order_code}"
        else:
            item_id = int(item["id"]) if item else None
            order_id, order_code = await db.create_order(
                user_id=call.from_user.id,
                item_id=item_id,
                payment_method="platega",
                amount=int(rub_amount),
                currency="RUB",
                status="pending",
                quantity=qty,
                order_type="item",
                ttl_minutes=30,
            )
            item_title = (item.get("title") if item else "Товар") or "Товар"
            desc = f"Заказ #{order_code}: {item_title} (×{qty})"
            payload_str = f"order:{order_id}:{order_code}"

        return_url = await _get_bot_return_url(bot)
        client = PlategaClient(
            merchant_id=merchant_id,
            api_secret=api_secret,
            base_url=base_url,
        )
        try:
            tx = await client.create_universal_transaction(
                amount_rub=int(rub_amount),
                description=desc,
                payload=payload_str,
                user_id=call.from_user.id,
                return_url=return_url,
                failed_url=return_url,
                currency="RUB",
            )
            await db.set_order_external_invoice(order_id, tx["transaction_id"])
            pay_url = tx["pay_url"]
        except Exception as exc:
            logger.exception("Platega create_universal_transaction error: %s", exc)
            await db.cancel_order(order_id, call.from_user.id)
            if call.message:
                await call.message.answer(
                    "⚠️ Не удалось создать платёж в Platega. Попробуйте ещё раз или выберите другой способ оплаты."
                )
            return

        if order_type == "topup":
            text = (
                f"{ce('pig', use_ce)} <b>Пополнение баланса</b> <code>#{order_code}</code>\n"
                f"{'─' * 22}\n\n"
                f"{ce('platega', use_ce)} <b>Способ: Platega (СБП / Крипта)</b>\n"
                f"— К оплате: <code>{format_rub(rub_amount)}</code> (зачислится <b>{fmt_usd(usd_cents)}</b>)\n\n"
                f"<blockquote>{ce('warn', use_ce)} Нажмите «Перейти к оплате» и выберите удобный способ (СБП или крипту). "
                f"Зачисление автоматическое сразу после подтверждения!</blockquote>"
            )
        else:
            item_title_esc = html.escape((item.get("title") if item else "") or "Товар")
            text = (
                f"{ce('pig', use_ce)} <b>Оплата заказа</b> <code>#{order_code}</code>\n"
                f"{'─' * 22}\n\n"
                f"{ce('platega', use_ce)} <b>Способ: Platega (СБП / Крипта)</b>\n"
                f"— К оплате: <code>{format_rub(rub_amount)}</code>\n"
                f"— Товар: <b>{item_title_esc}</b> (×{qty})\n\n"
                f"<blockquote>{ce('warn', use_ce)} Нажмите «Перейти к оплате» и выберите удобный способ (СБП или крипту). "
                f"Выдача товара автоматическая сразу после оплаты!</blockquote>"
            )

        kb = build_invoice_kb(
            order_id=order_id,
            amount_copy="",
            address_copy="",
            pay_url=pay_url,
            is_auto_check=True,
            use_ce=use_ce,
            pay_emoji_key="platega",
            pay_fallback="💳",
        )
        sent_msg = await render_screen(call, text, kb)
        if sent_msg:
            await db.set_order_invoice_message(
                order_id, sent_msg.chat.id, sent_msg.message_id
            )

    @router.callback_query(F.data.startswith("pay:platega:"))
    async def cb_pay_platega(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        if len(parts) < 4 or not (parts[2].isdigit() and parts[3].isdigit()):
            await call.answer()
            return

        item_id, qty = int(parts[2]), int(parts[3])
        item = await db.get_item(item_id)
        if not item or not item.get("is_active"):
            await call.answer("Товар недоступен", show_alert=True)
            return
        if not allows_quantity(item):
            qty = 1

        settings = await db.get_all_settings()
        pricing = calculate_order_pricing(item, qty, settings)
        await _create_and_show_platega_invoice(
            call,
            bot,
            rub_amount=pricing["total_rub"],
            usd_cents=pricing["total_usd_cents"],
            item=item,
            qty=qty,
            order_type="item",
            settings=settings,
        )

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

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        token = settings.get("cryptobot_token", "").strip()
        if settings.get("enable_cryptobot") != "1" or not token:
            await call.answer("Оплата через CryptoBot временно недоступна", show_alert=True)
            return

        max_tx_rub = get_max_tx_rub(settings)
        pricing = calculate_order_pricing(item, qty, settings)
        if pricing["total_rub"] > max_tx_rub:
            await call.answer(
                f"Сумма заказа превышает лимит одной транзакции ({format_rub(max_tx_rub)})!",
                show_alert=True,
            )
            return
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

        # Автопроверка для Platega
        if order.get("payment_method") == "platega":
            done, st = await check_and_finalize_platega_order(bot, db, config, order_id)
            if done:
                await call.answer("✅ Оплата получена! Заказ выполнен.")
                return
            if st == "canceled":
                await call.answer("❌ Платёж отменён или истёк. Создайте новый счёт.", show_alert=True)
                return
            if st == "no_keys":
                await call.answer("⚠️ Ключи Platega ещё не настроены администратором.", show_alert=True)
                return
            if st == "api_error":
                await call.answer("⚠️ Ошибка связи с Platega, попробуйте через пару секунд.", show_alert=True)
                return
            await call.answer(
                "⏳ Оплата пока не подтверждена. Если вы уже оплатили — подождите 10–20 секунд, выдача придёт автоматически!",
                show_alert=True,
            )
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
            amt_cents = int(completed["amount"])
            bal_cents = int(u["balance_cents"]) if u else amt_cents
            await call.message.answer(
                f"{ce('check_box', use_ce)} <b>Баланс успешно пополнен на {format_usd_with_rub(amt_cents, settings)}!</b>\n"
                f"Счёт: <code>#{completed['order_code']}</code>\n"
                f"{ce('money_bag', use_ce)} Текущий баланс: <b>{format_usd_with_rub(bal_cents, settings)}</b>",
                parse_mode="HTML",
            )
            return

        item = await db.get_item(int(completed["item_id"])) if completed.get("item_id") else None
        delivery_status = str(completed.get("delivery_status") or "delivered")
        missing_count = int(completed.get("missing_count") or 0)
        buyer_bonus = await notify_purchase_bonuses(
            bot, db, call.from_user.id, order_id=int(completed["id"])
        )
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
                delivery_status=delivery_status,
            )

        user = call.from_user
        if item and delivery_status == "waiting_codes":
            await notify_admins_missing_codes(
                bot,
                config.admin_ids,
                item_id=int(item["id"]),
                order_id=int(completed["id"]),
                order_code=completed["order_code"],
                item_title=order["item_title"],
                quantity=int(completed.get("quantity") or 1),
                missing_count=missing_count,
                payment_label="CryptoBot",
                amount_str=fmt_usd(int(completed["amount"])),
                buyer_id=user.id,
                buyer_name=user.full_name,
                buyer_username=user.username or "",
                stock_mode=str(item.get("stock_mode") or "keys"),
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
        max_tx_rub = get_max_tx_rub(settings)
        pricing = calculate_order_pricing(item, qty, settings)
        if pricing["total_rub"] > max_tx_rub:
            await call.answer(
                f"Сумма заказа превышает лимит одной транзакции ({format_rub(max_tx_rub)})!",
                show_alert=True,
            )
            return
        cost_cents = pricing["total_usd_cents"]

        ok, status, info = await db.pay_with_balance(
            call.from_user.id, item_id, qty, cost_cents
        )
        if not ok or not info:
            if status.startswith("insufficient:"):
                _, bal, need = status.split(":")
                need_rub = pricing["total_rub"] if pricing["total_rub"] > 0 else None
                await call.answer(
                    f"❌ Недостаточно средств на балансе!\n"
                    f"У вас: {format_usd_with_rub(int(bal), settings)}, "
                    f"нужно: {format_usd_with_rub(int(need), settings, rub_override=need_rub)}.\n"
                    f"Пополните баланс в разделе «Профиль».",
                    show_alert=True,
                )
                return
            await call.answer("Не удалось оплатить с баланса", show_alert=True)
            return

        await call.answer("✅ Оплачено с баланса!")
        try:
            await call.message.delete()
        except Exception:
            pass

        delivery_status = str(info.get("delivery_status") or "delivered")
        missing_count = int(info.get("missing_count") or 0)
        buyer_bonus = await notify_purchase_bonuses(
            bot, db, call.from_user.id, order_id=int(info["order_id"])
        )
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
            delivery_status=delivery_status,
        )

        user = call.from_user
        if delivery_status == "waiting_codes":
            await notify_admins_missing_codes(
                bot,
                config.admin_ids,
                item_id=item_id,
                order_id=int(info["order_id"]),
                order_code=info["order_code"],
                item_title=item["title"],
                quantity=qty,
                missing_count=missing_count,
                payment_label="Внутренний баланс",
                amount_str=fmt_usd(cost_cents),
                buyer_id=user.id,
                buyer_name=user.full_name,
                buyer_username=user.username or "",
                stock_mode=str(item.get("stock_mode") or "keys"),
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
                    f"❌ Недостаточно бонусов!\nВаш баланс: {bal}, нужно: {cost}.\nПриглашайте друзей в разделе «Бонусная система»!",
                    show_alert=True,
                )
                return
            await call.answer("Этот товар нельзя обменять за бонусы", show_alert=True)
            return

        await call.answer("🎉 Обмен выполнен!")
        try:
            await call.message.delete()
        except Exception:
            pass

        delivery_status = str(info.get("delivery_status") or "delivered")
        missing_count = int(info.get("missing_count") or 0)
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
            delivery_status=delivery_status,
        )

        user = call.from_user
        b_word = plural_ru(info["total_cost"], ("бонус", "бонуса", "бонусов"))
        if delivery_status == "waiting_codes":
            await notify_admins_missing_codes(
                bot,
                config.admin_ids,
                item_id=item_id,
                order_id=int(info["order_id"]),
                order_code=info["order_code"],
                item_title=item["title"],
                quantity=qty,
                missing_count=missing_count,
                payment_label="Обмен бонусов",
                amount_str=f"{info['total_cost']} {b_word}",
                buyer_id=user.id,
                buyer_name=user.full_name,
                buyer_username=user.username or "",
                stock_mode=str(item.get("stock_mode") or "keys"),
            )
        else:
            uname = f"@{user.username}" if user.username else "без @username"
            notify_text = (
                f"🎁 <b>Обмен бонусов!</b>\n"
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

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        max_tx_rub = get_max_tx_rub(settings)
        pricing = calculate_order_pricing(item, qty, settings)
        if pricing["total_rub"] > max_tx_rub:
            await call.answer(
                f"Сумма заказа превышает лимит одной транзакции ({format_rub(max_tx_rub)})!",
                show_alert=True,
            )
            return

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

        await call.answer("Способ оплаты больше не поддерживается", show_alert=True)

    @router.callback_query(F.data.startswith("pay:cancel:"))
    async def cb_pay_cancel(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        raw_id = (call.data or "").split(":")[-1]
        if raw_id.isdigit():
            await db.cancel_order(int(raw_id), call.from_user.id)
        await call.answer("Счёт отменён")
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        await render_screen(
            call,
            "❌ <b>Счёт отменён.</b> Вы можете вернуться в каталог или главное меню.",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        make_btn(
                            text="В каталог",
                            emoji_key="cart",
                            fallback_prefix="🛒",
                            use_ce=use_ce,
                            callback_data="nav:shop",
                        )
                    ],
                    [
                        make_btn(
                            text="Главное меню",
                            emoji_key="back",
                            fallback_prefix="↩",
                            use_ce=use_ce,
                            callback_data="nav:home",
                        )
                    ],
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
        max_tx_rub = get_max_tx_rub(settings)
        max_cents = get_max_topup_usd_cents(settings)

        preset_cents = [
            c for c in (300, 500, 1000, 2500, 5000)
            if rub_for_usd_cents(c, settings) <= max_tx_rub
        ]
        rows: list[list[InlineKeyboardButton]] = []
        for idx in range(0, len(preset_cents), 2):
            chunk = preset_cents[idx : idx + 2]
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{fmt_usd(c)} (~{format_rub(rub_for_usd_cents(c, settings))})",
                        callback_data=f"topup:amt:{c}",
                        style=ButtonStyle.PRIMARY,
                    )
                    for c in chunk
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"✏️ Другая сумма (до {fmt_usd(max_cents)})",
                    callback_data="topup:custom",
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )
        rows.append(
            [
                make_btn(
                    text="В профиль",
                    emoji_key="back",
                    fallback_prefix="↩",
                    use_ce=use_ce,
                    callback_data="nav:profile",
                )
            ]
        )

        await render_screen(
            call,
            f"{ce('money_bag', use_ce)} <b>Пополнение баланса</b>\n\n"
            f"Выберите сумму пополнения {ce('arrow_down', use_ce)}\n"
            f"<i>Лимит одной операции: до <b>{format_rub(max_tx_rub)}</b> (до {fmt_usd(max_cents)})</i>",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data == "topup:custom")
    async def cb_topup_custom(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        settings = await db.get_all_settings()
        max_tx_rub = get_max_tx_rub(settings)
        max_cents = get_max_topup_usd_cents(settings)
        await state.set_state(PaymentStates.waiting_topup_amount)
        await render_screen(
            call,
            f"✏️ Введите сумму пополнения в USD (от <code>1</code> до <code>{max_cents / 100:.2f}</code>):\n\n"
            f"<i>Лимит одной транзакции: не более <b>{format_rub(max_tx_rub)}</b>.</i>",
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
        settings = await db.get_all_settings()
        max_tx_rub = get_max_tx_rub(settings)
        max_cents = get_max_topup_usd_cents(settings)
        if cents < 100 or cents > max_cents or rub_for_usd_cents(cents, settings) > max_tx_rub:
            await message.answer(
                f"Сумма одного пополнения должна быть от <b>$1</b> до <b>{fmt_usd(max_cents)}</b> "
                f"(лимит одной транзакции — <b>{format_rub(max_tx_rub)}</b>).",
                parse_mode="HTML",
            )
            return
        await state.clear()
        await show_topup_methods(message, cents)

    async def show_topup_methods(event: Message | CallbackQuery, usd_cents: int) -> None:
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        max_tx_rub = get_max_tx_rub(settings)
        rub_equiv = rub_for_usd_cents(usd_cents, settings)
        if usd_cents < 100 or rub_equiv > max_tx_rub:
            err = f"❌ Сумма пополнения превышает лимит одной транзакции ({format_rub(max_tx_rub)})."
            if isinstance(event, CallbackQuery):
                await event.answer(err, show_alert=True)
            else:
                await event.answer(err)
            return
        try:
            stars_rate = max(1, int(settings.get("stars_per_usd", "77") or "77"))
        except ValueError:
            stars_rate = 77
        stars_cost = max(1, round((usd_cents / 100.0) * stars_rate))

        rows: list[list[InlineKeyboardButton]] = []
        if is_platega_enabled(settings, config) and rub_equiv >= get_platega_min_rub(settings):
            rows.append(
                [
                    make_btn(
                        text=f"Platega · СБП / Крипта ({format_rub(rub_equiv)})",
                        emoji_key="platega",
                        fallback_prefix="💳",
                        use_ce=use_ce,
                        callback_data=f"topup:pay:platega:{usd_cents}",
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
                    make_btn(
                        text="TRC20",
                        emoji_key="usdt",
                        fallback_prefix="💵",
                        use_ce=use_ce,
                        callback_data=f"topup:pay:trc20:{usd_cents}",
                    )
                )
            if settings.get("enable_binance_uid") == "1" and settings.get("binance_uid", "").strip():
                binance_row.append(
                    make_btn(
                        text="Binance UID",
                        emoji_key="binance",
                        fallback_prefix="🟡",
                        use_ce=use_ce,
                        callback_data=f"topup:pay:binance_uid:{usd_cents}",
                    )
                )
            if settings.get("enable_bep20") == "1" and settings.get("bep20_address", "").strip():
                binance_row.append(
                    make_btn(
                        text="BEP20",
                        emoji_key="usdt",
                        fallback_prefix="💵",
                        use_ce=use_ce,
                        callback_data=f"topup:pay:bep20:{usd_cents}",
                    )
                )
        if binance_row:
            rows.append(binance_row)

        if settings.get("enable_stars", "1") == "1":
            rows.append(
                [
                    make_btn(
                        text=f"Telegram Stars ({stars_cost})",
                        emoji_key="star",
                        fallback_prefix="⭐️",
                        use_ce=use_ce,
                        callback_data=f"topup:pay:stars:{usd_cents}",
                    )
                ]
            )
        if settings.get("enable_cryptobot") == "1" and settings.get("cryptobot_token", "").strip():
            rows.append(
                [
                    make_btn(
                        text="CryptoBot (USDT / TON)",
                        emoji_key="ton",
                        fallback_prefix="💎",
                        use_ce=use_ce,
                        callback_data=f"topup:pay:cryptobot:{usd_cents}",
                    )
                ]
            )
        rows.append(
            [
                make_btn(
                    text="Назад",
                    emoji_key="back",
                    fallback_prefix="↩",
                    use_ce=use_ce,
                    callback_data="topup:start",
                )
            ]
        )
        await render_screen(
            event,
            f"{ce('money_bag', use_ce)} <b>Пополнение баланса на {fmt_usd(usd_cents)} (~{format_rub(rub_equiv)})</b>\n\nВыберите способ оплаты:",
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
        max_tx_rub = get_max_tx_rub(settings)
        if usd_cents < 100 or rub_for_usd_cents(usd_cents, settings) > max_tx_rub:
            await call.answer(
                f"Сумма пополнения превышает лимит одной транзакции ({format_rub(max_tx_rub)})!",
                show_alert=True,
            )
            return

        if method == "platega":
            rub_equiv = rub_for_usd_cents(usd_cents, settings)
            await _create_and_show_platega_invoice(
                call,
                bot,
                rub_amount=rub_equiv,
                usd_cents=usd_cents,
                item=None,
                qty=1,
                order_type="topup",
                settings=settings,
            )
            return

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

    return router
