import asyncio
import html
import json
import logging
import os
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ButtonStyle
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.config import Config
from app.database import Database
from app.emojis import ce, ce_id, fmt_usd, item_icon_html
from app.handlers.payments import notify_purchase_bonuses
from app.handlers.user import render_screen
from app.keyboards import (
    build_admin_item_manage_kb,
    build_admin_main_kb,
    build_admin_pay_settings_kb,
    build_admin_ref_settings_kb,
    build_admin_settings_kb,
    build_admin_subhelp_kb,
    build_cancel_kb,
    build_order_review_kb,
    format_price_badge,
)
from app.services.delivery import deliver_item_content, notify_admins_manual_order
from app.services.payment_gateways import (
    BinanceClient,
    BinanceGeoBlockError,
    CryptoBotClient,
    CrystalPayClient,
    parse_bulk_discounts,
)
from app.services.subhelp_client import SubHelpClient
from app.services.subhelp_watcher import (
    dispatch_queued_jobs_from_stock,
    handle_admin_refund_job,
    handle_completed_job,
    handle_terminal_failure,
    request_client_reenter_creds,
    submit_job_to_activateit,
    submit_job_to_subhelp,
)

logger = logging.getLogger(__name__)


class AdminStates(StatesGroup):
    # Создание материала
    new_title = State()
    new_description = State()
    new_content = State()
    new_prices = State()

    # Редактирование материала и склада
    edit_item_field = State()
    edit_item_file = State()
    edit_item_cover = State()
    edit_item_icon = State()
    add_stock_keys = State()

    # Категории
    new_cat_title = State()

    # Настройки
    edit_setting_text = State()
    edit_setting_photo = State()

    # Управление бонусами, балансом и эмодзи
    give_bonus = State()
    give_balance = State()
    inspect_emoji = State()

    # Рассылка
    broadcast_msg = State()
    broadcast_btn = State()

    # Ответ в поддержку
    reply_user = State()

    # Вставка CDK-кода для ожидающей активации SubHelp
    paste_job_cdk = State()

    # Ручная выдача товара под заказ (manual_order)
    deliver_manual_order = State()


def _extract_html(message: Message) -> str:
    if message.text or message.caption:
        try:
            return (message.html_text or "").strip()
        except Exception:
            return (message.text or message.caption or "").strip()
    return ""


def _extract_media(message: Message) -> tuple[str, str]:
    if message.document:
        return message.document.file_id, "document"
    if message.video:
        return message.video.file_id, "video"
    if message.photo:
        return message.photo[-1].file_id, "photo"
    if message.audio:
        return message.audio.file_id, "audio"
    return "", ""


def _parse_usd_to_cents(raw: str) -> int | None:
    s = raw.strip().replace("$", "").replace(",", ".")
    try:
        val = float(s)
        if val < 0:
            return None
        return round(val * 100)
    except ValueError:
        return None


def _build_restock_message(
    item: dict[str, Any], added_count: int, settings: dict[str, str]
) -> str:
    """Формирует красивую карточку пополнения товара 1-в-1 как на Скрине 6."""
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    stock_now = int(item.get("stock_count") or 0)
    price_str = format_price_badge(item, settings)
    avail_str = str(stock_now) if item.get("stock_mode") == "keys" else "∞"

    return (
        f"{ce('megaphone', use_ce)} <b>Пополнение товара</b>\n\n"
        f"{item_icon_html(item, use_ce=use_ce)} <b>{html.escape(item['title'])}</b>\n"
        f"{ce('gear', use_ce)} Добавлено: <b>{added_count}</b>\n"
        f"{ce('dollar', use_ce)} Цена: <b>{price_str}</b>\n"
        f"{ce('folder', use_ce)} В наличии: <b>{avail_str}</b>"
    )


def setup_admin_router(config: Config, db: Database) -> Router:
    router = Router(name="admin")
    cached_bot_username = ""

    router.message.filter(F.from_user.id.in_(config.admin_ids))
    router.callback_query.filter(F.from_user.id.in_(config.admin_ids))

    async def get_bot_username(bot: Bot) -> str:
        nonlocal cached_bot_username
        if not cached_bot_username:
            me = await bot.get_me()
            cached_bot_username = me.username or ""
        return cached_bot_username

    async def show_admin_home(event: Message | CallbackQuery) -> None:
        stats = await db.get_stats()
        queued_act = await db.count_queued_activation_jobs()
        pending_manual = await db.count_manual_fulfill_orders()
        text = (
            "⚙️ <b>Панель управления ботом</b>\n\n"
            f"👥 Пользователей: <b>{stats['total_users']}</b> (за 24ч: +{stats['new_24h']})\n"
            f"🤝 Приглашено по рефке: <b>{stats['total_referrals']}</b>\n"
            f"⭐️ Бонусов на балансах: <b>{stats['total_bonus_circulation']} ⭐️</b>\n"
            f"📘 Гайдов: <b>{stats['free_items']}</b> | 🛒 Товаров: <b>{stats['paid_items']}</b>\n"
            f"💰 Оплаченных заказов: <b>{stats['paid_orders']}</b>\n"
            f"📩 К ручной выдаче (под заказ): <b>{pending_manual}</b>\n"
            f"⚡ Очередь SubHelp API (ждут CDK): <b>{queued_act}</b>\n"
            f"🧾 Чеков на проверке: <b>{stats['pending_orders']}</b>"
        )
        await render_screen(
            event,
            text,
            build_admin_main_kb(
                pending_orders=stats["pending_orders"],
                queued_activations=queued_act,
                pending_manual_orders=pending_manual,
            ),
        )

    async def show_admin_item(
        event: Message | CallbackQuery, bot: Bot, item_id: int
    ) -> None:
        item = await db.get_item(item_id)
        if not item:
            if isinstance(event, CallbackQuery):
                await event.answer("Материал не найден", show_alert=True)
            return

        bot_username = await get_bot_username(bot)
        deep_link = f"https://t.me/{bot_username}?start=item_{item['id']}"

        kind_str = (
            "🛒 Каталог" if item.get("is_paid") else "📘 Бесплатные гайды"
        )
        status_str = "🟢 Опубликован" if item.get("is_active") else "🔴 Скрыт"
        cat_str = html.escape(item.get("category_title") or "Без папки")
        stock_mode = str(item.get("stock_mode") or "unlimited")
        if stock_mode == "subhelp_auto":
            sub_prod = html.escape(str(item.get("subhelp_product") or "gemini"))
            stock_str = f"⚡ SubHelp API ({sub_prod} • {item.get('stock_count', 0)} CDK на складе)"
        elif stock_mode == "manual_order":
            stock_str = "✋ Под заказ (ручная выдача после оплаты)"
        elif stock_mode == "keys":
            stock_str = f"📦 Склад ключей ({item.get('stock_count', 0)} шт. в наличии)"
        else:
            stock_str = "♾ Безлимитный (файл/текст)"
        discounts = parse_bulk_discounts(item.get("bulk_discounts_json") or "[]")
        disc_str = (
            ", ".join(f"{d['min_qty']}+→{fmt_usd(d['price_cents'])}" for d in discounts)
            if discounts
            else "нет"
        )

        text = (
            f"🛠 <b>Товар #{item['id']}: {html.escape(item['title'])}</b>\n\n"
            f"• <b>Раздел:</b> {kind_str} | {status_str}\n"
            f"• <b>Категория:</b> {cat_str}\n"
            f"• <b>Режим выдачи:</b> {stock_str}\n"
            f"• <b>Цены:</b> <b>{fmt_usd(int(item.get('price_usd_cents') or 0))}</b> | "
            f"⭐️ {item.get('price_stars', 0)} | 🎁 {item.get('price_bonus_stars', 0)} бон. | {item.get('price_rub', 0)} ₽\n"
            f"• <b>Опт:</b> {disc_str}\n"
            f"• <b>Инструкция:</b> {'✅ есть' if item.get('instruction_text') else 'нет'} | "
            f"<b>Файл:</b> {'✅ ' + item['file_type'] if item.get('file_id') else 'нет'}\n"
            f"• <b>Продано / выдано:</b> {item.get('claims_count', 0)} шт.\n\n"
            f"🔗 <code>{deep_link}</code>"
        )
        await render_screen(
            event,
            text,
            build_admin_item_manage_kb(item, bot_username=bot_username),
        )

    @router.message(Command("admin"))
    async def cmd_admin(message: Message, state: FSMContext) -> None:
        await state.clear()
        await show_admin_home(message)

    @router.callback_query(F.data == "adm:menu")
    async def cb_admin_menu(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_admin_home(call)

    # ==========================================
    # НАСТРОЙКА ПЛАТЁЖНЫХ СИСТЕМ
    # ==========================================

    async def show_pay_settings_screen(event: Message | CallbackQuery) -> None:
        s = await db.get_all_settings()
        b_key = "✅ задан" if s.get("binance_api_key") else "❌ нет"
        b_sec = "✅ задан" if s.get("binance_api_secret") else "❌ нет"
        b_prx = "✅ задан" if s.get("binance_proxy") else "нет (напрямую)"
        cb_status = "✅ токен задан" if s.get("cryptobot_token") else "❌ нет токена"
        cp_login = f"<code>{html.escape(s['crystalpay_login'])}</code>" if s.get("crystalpay_login") else "❌ нет"
        cp_sec = "✅ задан" if s.get("crystalpay_secret") else "❌ нет"
        cp_salt = "✅ задан" if s.get("crystalpay_salt") else "❌ нет"
        ext_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        cp_webhook = (
            f"<code>{html.escape(ext_url)}/webhook/crystalpay</code>"
            if ext_url
            else "<code>https://ВАШ-ДОМЕН/webhook/crystalpay</code>"
        )
        trc_s = f"<code>{html.escape(s['trc20_address'])}</code>" if s.get("trc20_address") else "не задан"
        bep_s = f"<code>{html.escape(s['bep20_address'])}</code>" if s.get("bep20_address") else "не задан"
        uid_s = f"<code>{html.escape(s['binance_uid'])}</code>" if s.get("binance_uid") else "не задан"

        text = (
            "💳 <b>Автоматические платёжные системы</b>\n\n"
            f"🏦 <b>СБП Автооплата (CrystalPay):</b>\n"
            f"• Логин кассы: {cp_login}\n"
            f"• Secret: {cp_sec} | Salt: {cp_salt}\n"
            f"• Callback URL: {cp_webhook}\n\n"
            f"🟡 <b>Binance Auto-Pay (без проверки чеков!):</b>\n"
            f"• API Key: {b_key} | Secret: {b_sec}\n"
            f"• Прокси: {b_prx}\n"
            f"• Binance UID: {uid_s}\n"
            f"• USDT BEP-20: {bep_s}\n"
            f"• USDT TRC-20: {trc_s}\n\n"
            f"💎 <b>CryptoBot API:</b> {cb_status}\n\n"
            f"<i>💡 Для CrystalPay вставьте Логин кассы, Secret и Salt, нажмите «🧪 Тест CrystalPay» и включите переключатель.</i>"
        )
        await render_screen(event, text, build_admin_pay_settings_kb(s))

    @router.callback_query(F.data == "adm:crystalpay_test")
    async def cb_crystalpay_test(call: CallbackQuery) -> None:
        s = await db.get_all_settings()
        login = s.get("crystalpay_login", "").strip()
        sec = s.get("crystalpay_secret", "").strip()
        salt = s.get("crystalpay_salt", "").strip()
        if not login or not sec:
            await call.answer(
                "Сначала укажите Логин кассы и Secret от CrystalPay!",
                show_alert=True,
            )
            return

        await call.answer("Проверяю подключение к api.crystalpay.io...")
        client = CrystalPayClient(auth_login=login, auth_secret=sec, salt=salt)
        try:
            info = await client.get_me()
            name = html.escape(str(info.get("name") or login))
            salt_note = (
                "🔒 Salt задан (вебхуки защищены подписью)."
                if salt
                else "⚠️ Salt не указан — добавьте Salt, чтобы работала мгновенная автовыдача по вебхуку!"
            )
            if call.message:
                await call.message.answer(
                    f"✅ <b>CrystalPay подключен!</b>\n"
                    f"• Касса: <b>{name}</b> (<code>{html.escape(login)}</code>)\n"
                    f"{salt_note}\n\n"
                    f"Включите переключатель <b>🟢 СБП Авто (CrystalPay)</b>, чтобы кнопка появилась у покупателей.",
                    parse_mode="HTML",
                )
        except Exception as exc:
            if call.message:
                await call.message.answer(
                    f"❌ <b>Ошибка подключения CrystalPay:</b>\n<code>{html.escape(str(exc))}</code>",
                    parse_mode="HTML",
                )

    @router.callback_query(F.data == "adm:binance_test")
    async def cb_binance_test(call: CallbackQuery) -> None:
        s = await db.get_all_settings()
        key = s.get("binance_api_key", "").strip()
        sec = s.get("binance_api_secret", "").strip()
        prx = s.get("binance_proxy", "").strip()
        if not key or not sec:
            await call.answer(
                "Сначала укажите Binance API Key и Binance Secret!", show_alert=True
            )
            return

        await call.answer("Проверяю подключение к api.binance.com...")
        client = BinanceClient(api_key=key, api_secret=sec, proxy=prx)
        try:
            info = await client.test_connection()
            read_ok = "✅" if info.get("enableReading") else "❌"
            wd_warn = (
                "\n⚠️ Внимание: включён вывод средств! Для безопасности выключите Enable Withdrawals в Binance."
                if info.get("enableWithdrawals")
                else "\n🔒 Безопасно: ключ только для чтения (вывод выключен)."
            )
            if call.message:
                await call.message.answer(
                    f"✅ <b>Binance API подключен и работает!</b>\n"
                    f"• Права на чтение (Enable Reading): {read_ok}{wd_warn}",
                    parse_mode="HTML",
                )
        except BinanceGeoBlockError as exc:
            if call.message:
                await call.message.answer(
                    f"🚫 <b>Геоблок Binance (HTTP 451)!</b>\n\n{html.escape(str(exc))}",
                    parse_mode="HTML",
                )
        except Exception as exc:
            if call.message:
                await call.message.answer(
                    f"❌ <b>Ошибка подключения Binance:</b>\n<code>{html.escape(str(exc))}</code>",
                    parse_mode="HTML",
                )

    @router.callback_query(F.data == "adm:pay_settings")
    async def cb_pay_settings(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_pay_settings_screen(call)

    @router.callback_query(F.data.startswith("adm:pay_toggle:"))
    async def cb_pay_toggle(call: CallbackQuery) -> None:
        key = (call.data or "").split(":")[-1]
        cur = await db.get_setting(key, "0")
        await db.set_setting(key, "0" if cur == "1" else "1")
        await call.answer("Обновлено!")
        await show_pay_settings_screen(call)

    @router.callback_query(F.data == "adm:balance_give")
    async def cb_balance_give(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(AdminStates.give_balance)
        await render_screen(
            call,
            "💰 <b>Пополнение / списание внутреннего баланса (USD)</b>\n\n"
            "Отправьте через пробел: <code>Telegram_ID Сумма_USD</code>\n"
            "• Начислить $5: <code>6994033812 5</code>\n"
            "• Списать $2.50: <code>6994033812 -2.5</code>",
            build_cancel_kb("adm:pay_settings"),
        )

    @router.message(AdminStates.give_balance)
    async def process_balance_give(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        parts = (message.text or "").strip().split()
        if len(parts) != 2 or not parts[0].isdigit():
            await message.answer("Формат: <code>ID Сумма</code>, например: <code>6994033812 5</code>", parse_mode="HTML")
            return
        try:
            delta_cents = round(float(parts[1].replace(",", ".")) * 100)
        except ValueError:
            await message.answer("Укажите корректную сумму в USD.")
            return

        uid = int(parts[0])
        new_bal = await db.adjust_user_balance(uid, delta_cents)
        if new_bal is None:
            await message.answer("Пользователь с таким ID не найден в базе.")
            return

        await state.clear()
        await message.answer(
            f"✅ Баланс пользователя <code>{uid}</code> обновлён: <b>{fmt_usd(new_bal)}</b>",
            parse_mode="HTML",
        )
        if delta_cents > 0:
            try:
                await bot.send_message(
                    uid,
                    f"💰 Администратор пополнил ваш баланс на <b>+{fmt_usd(delta_cents)}</b>!\n"
                    f"Текущий баланс: <b>{fmt_usd(new_bal)}</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        await show_pay_settings_screen(message)

    # ==========================================
    # СТАТИСТИКА
    # ==========================================

    @router.callback_query(F.data == "adm:stats")
    async def cb_stats(call: CallbackQuery) -> None:
        await call.answer()
        st = await db.get_stats()
        top_lines = []
        for idx, it in enumerate(st["top_items"], start=1):
            ic = "🛒" if it["is_paid"] else "📘"
            top_lines.append(
                f"{idx}. {ic} {html.escape(it['title'])} — <b>{it['claims_count']}</b>"
            )
        top_block = "\n".join(top_lines) if top_lines else "<i>Пока нет выдач</i>"

        text = (
            "📊 <b>Статистика бота</b>\n\n"
            f"👥 Всего пользователей: <b>{st['total_users']}</b>\n"
            f"🟢 Активных (для рассылки): <b>{st['active_users']}</b>\n"
            f"🆕 Новых за 24 часа: <b>+{st['new_24h']}</b>\n"
            f"📅 Новых за 7 дней: <b>+{st['new_7d']}</b>\n\n"
            f"🤝 Приглашено рефералов: <b>{st['total_referrals']}</b>\n"
            f"⭐️ Бонусных звёзд у юзеров: <b>{st['total_bonus_circulation']} ⭐️</b>\n"
            f"📥 Всего выдано материалов: <b>{st['total_claims']}</b>\n"
            f"💰 Оплаченных заказов: <b>{st['paid_orders']}</b>\n\n"
            f"🏆 <b>Топ позиций:</b>\n{top_block}"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:stats")],
                [InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")],
            ]
        )
        await render_screen(call, text, kb)

    # ==========================================
    # КАТЕГОРИИ
    # ==========================================

    async def render_categories_admin(event: Message | CallbackQuery) -> None:
        cats = await db.get_categories()
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text="➕ Папка в «Гайды»",
                    callback_data="adm:cat_add:guides",
                    style=ButtonStyle.PRIMARY,
                ),
                InlineKeyboardButton(
                    text="➕ Папка в «Каталог»",
                    callback_data="adm:cat_add:shop",
                    style=ButtonStyle.SUCCESS,
                ),
            ]
        ]
        for c in cats:
            sec_badge = "📚 Гайды:" if c["section"] == "guides" else "🛒 Каталог:"
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{sec_badge} {c['title']} ({c['active_count']})",
                        callback_data="adm:noop",
                    ),
                    InlineKeyboardButton(
                        text="🗑 Удалить",
                        callback_data=f"adm:cat_del:{c['id']}",
                        style=ButtonStyle.DANGER,
                    ),
                ]
            )
        rows.append([InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")])
        await render_screen(
            event,
            "📁 <b>Категории для разделов «Гайды» и «Каталог»</b>",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data == "adm:noop")
    async def cb_noop(call: CallbackQuery) -> None:
        await call.answer()

    @router.callback_query(F.data == "adm:cats")
    async def cb_cats(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await render_categories_admin(call)

    @router.callback_query(F.data.startswith("adm:cat_add:"))
    async def cb_cat_add(call: CallbackQuery, state: FSMContext) -> None:
        section = (call.data or "").split(":")[-1]
        await call.answer()
        await state.set_state(AdminStates.new_cat_title)
        await state.update_data(cat_section=section)
        sec_name = "📚 Гайды" if section == "guides" else "🛒 Каталог"
        await render_screen(
            call,
            f"📁 Введите название новой категории для раздела <b>«{sec_name}»</b>:",
            build_cancel_kb("adm:cats"),
        )

    @router.message(AdminStates.new_cat_title)
    async def process_new_cat_title(message: Message, state: FSMContext) -> None:
        title = (message.text or "").strip()
        if not title:
            await message.answer("Отправьте текстовое название категории.")
            return
        data = await state.get_data()
        await state.clear()
        await db.create_category(title=title, section=data.get("cat_section", "guides"))
        await render_categories_admin(message)

    @router.callback_query(F.data.startswith("adm:cat_del:"))
    async def cb_cat_del(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if raw_id.isdigit():
            await db.delete_category(int(raw_id))
            await call.answer("Категория удалена")
        await render_categories_admin(call)

    # ==========================================
    # СОЗДАНИЕ, СКЛАД И ПОПОЛНЕНИЕ ТОВАРОВ (СКРИН 6)
    # ==========================================

    @router.callback_query(F.data == "adm:items")
    async def cb_items_list(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        items = await db.get_all_items_admin()

        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text="➕ Добавить гайд / товар",
                    callback_data="adm:add_item",
                    style=ButtonStyle.SUCCESS,
                )
            ]
        ]
        for it in items[:40]:
            ic = "🛒" if it["is_paid"] else "📘"
            st = "🟢" if it["is_active"] else "🔴"
            stock_tag = (
                f" [📦{it['stock_count']}]"
                if it.get("stock_mode") == "keys"
                else (" [✋]" if it.get("stock_mode") == "manual_order" else "")
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{st} {ic} #{it['id']} {it['title']}{stock_tag}"[:64],
                        callback_data=f"adm:item:{it['id']}",
                    )
                ]
            )
        rows.append([InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")])
        await render_screen(
            call,
            f"📚 <b>Все товары, гайды и склад ({len(items)})</b>\n\nНажмите на позицию для настройки или пополнения склада:",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data == "adm:add_item")
    async def cb_add_item_start(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="📘 В «Гайды» (Бесплатный файл / ссылка)",
                        callback_data="adm:new_type:free",
                        style=ButtonStyle.SUCCESS,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🛒 В «Каталог» — Под заказ (ручная выдача)",
                        callback_data="adm:new_type:manual_order",
                        style=ButtonStyle.SUCCESS,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🛒 В «Каталог» — Штучный товар (ключи/аккаунты)",
                        callback_data="adm:new_type:keys",
                        style=ButtonStyle.PRIMARY,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🛒 В «Каталог» — Безлимитный (курс/доступ)",
                        callback_data="adm:new_type:paid",
                        style=ButtonStyle.PRIMARY,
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
        await render_screen(call, "➕ <b>Добавление позиции</b>\n\nВыберите формат:", kb)

    @router.callback_query(F.data.startswith("adm:new_type:"))
    async def cb_new_type(call: CallbackQuery, state: FSMContext) -> None:
        kind = (call.data or "").split(":")[-1]
        is_paid = kind in ("paid", "keys", "manual_order")
        stock_mode = (
            "keys"
            if kind == "keys"
            else ("manual_order" if kind == "manual_order" else "unlimited")
        )
        await call.answer()
        await state.set_state(AdminStates.new_title)
        await state.update_data(is_paid=is_paid, stock_mode=stock_mode)
        await render_screen(
            call,
            "✏️ <b>Шаг 1 из 3 — Название</b>\n\nВведите название (например: <code>Google AI Plus — 12 месяцев</code>):",
            build_cancel_kb("adm:menu"),
        )

    @router.message(AdminStates.new_title)
    async def process_new_title(message: Message, state: FSMContext) -> None:
        title = (message.text or "").strip()
        if not title:
            await message.answer("Отправьте название текстом.")
            return
        await state.update_data(title=title)
        await state.set_state(AdminStates.new_description)
        await message.answer(
            "📝 <b>Шаг 2 из 3 — Описание карточки</b>\n\n"
            "Отправьте описание для витрины (или <code>-</code>, чтобы пропустить):",
            parse_mode="HTML",
            reply_markup=build_cancel_kb("adm:menu"),
        )

    @router.message(AdminStates.new_description)
    async def process_new_desc(message: Message, state: FSMContext) -> None:
        raw = _extract_html(message)
        desc = "" if raw == "-" else raw
        await state.update_data(description=desc)
        data = await state.get_data()

        if data.get("stock_mode") == "manual_order":
            await state.update_data(initial_keys=[], content_text="", file_id="", file_type="")
            await state.set_state(AdminStates.new_prices)
            await message.answer(
                "💲 <b>Шаг 3 из 3 — Цена товара (под заказ)</b>\n\n"
                "Отправьте цену в <b>USD</b> (Stars и ₽ пересчитаются автоматически по курсу!) и опционально цену в <b>бонусах</b>:\n"
                "• <code>12</code> → <b>$12</b> (авто-расчёт Stars и ₽)\n"
                "• <code>12 600</code> → <b>$12</b> ИЛИ <b>600 бонусных звёзд</b>\n"
                "• <code>0 25</code> → товар ТОЛЬКО за <b>25 бонусных звёзд</b>",
                parse_mode="HTML",
                reply_markup=build_cancel_kb("adm:menu"),
            )
            return

        if data.get("stock_mode") == "keys":
            await state.set_state(AdminStates.new_content)
            await message.answer(
                "📦 <b>Шаг 3 из 3 — Загрузка ключей на склад (или <code>-</code>, чтобы загрузить позже)</b>\n\n"
                "Отправьте список уникальных товаров — <b>каждый товар с новой строки</b> (или прикрепите <code>.txt</code> файл):",
                parse_mode="HTML",
                reply_markup=build_cancel_kb("adm:menu"),
            )
            return

        await state.set_state(AdminStates.new_content)
        await message.answer(
            "🎁 <b>Шаг 3 из 3 — Выдаваемый материал</b>\n\n"
            "Отправьте PDF/архив/видео/фото или текст со ссылкой, которые бот выдаст пользователю:",
            parse_mode="HTML",
            reply_markup=build_cancel_kb("adm:menu"),
        )

    async def _extract_stock_lines(message: Message, bot: Bot) -> list[str]:
        if message.document:
            f = await bot.get_file(message.document.file_id)
            buf = await bot.download_file(f.file_path)
            raw_text = buf.read().decode("utf-8", errors="replace")
            return [line.strip() for line in raw_text.splitlines() if line.strip()]
        if message.text:
            return [line.strip() for line in message.text.splitlines() if line.strip()]
        return []

    @router.message(AdminStates.new_content)
    async def process_new_content(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        if data.get("stock_mode") == "manual_order":
            await state.update_data(initial_keys=[], content_text="", file_id="", file_type="")
            await state.set_state(AdminStates.new_prices)
            await message.answer(
                "💲 <b>Шаг 3 из 3 — Цена товара (под заказ)</b>\n\n"
                "Отправьте цену в <b>USD</b> (Stars и ₽ пересчитаются автоматически по курсу!) и опционально цену в <b>бонусах</b>:\n"
                "• <code>12</code> → <b>$12</b> (авто-расчёт Stars и ₽)\n"
                "• <code>12 600</code> → <b>$12</b> ИЛИ <b>600 бонусных звёзд</b>\n"
                "• <code>0 25</code> → товар ТОЛЬКО за <b>25 бонусных звёзд</b>",
                parse_mode="HTML",
                reply_markup=build_cancel_kb("adm:menu"),
            )
            return

        if data.get("stock_mode") == "keys":
            raw_txt = (message.text or "").strip()
            lines = [] if raw_txt == "-" else await _extract_stock_lines(message, bot)
            await state.update_data(initial_keys=lines, content_text="", file_id="", file_type="")
        else:
            content_text = _extract_html(message)
            file_id, file_type = _extract_media(message)
            if not content_text and not file_id:
                await message.answer("Отправьте текст, ссылку или файл.")
                return
            await state.update_data(
                initial_keys=[], content_text=content_text, file_id=file_id, file_type=file_type
            )

        if data.get("is_paid"):
            await state.set_state(AdminStates.new_prices)
            await message.answer(
                "💲 <b>Укажите цену товара</b>\n\n"
                "Отправьте цену в <b>USD</b> (Stars и ₽ пересчитаются автоматически по курсу!) и опционально цену в <b>бонусах</b>:\n"
                "• <code>3</code> → <b>$3</b> (авто-расчёт Stars и ₽)\n"
                "• <code>3 150</code> → <b>$3</b> ИЛИ <b>150 бонусных звёзд</b>\n"
                "• <code>0 25</code> → товар ТОЛЬКО за <b>25 бонусных звёзд</b>",
                parse_mode="HTML",
                reply_markup=build_cancel_kb("adm:menu"),
            )
            return

        await state.clear()
        item_id = await db.create_item(
            title=data["title"],
            description=data.get("description", ""),
            content_text=content_text,
            file_id=file_id,
            file_type=file_type,
            stock_mode="unlimited",
            is_paid=False,
        )
        await show_admin_item(message, bot, item_id)

    @router.message(AdminStates.new_prices)
    async def process_new_prices(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        parts = (message.text or "").strip().split()
        if not parts or len(parts) > 2:
            await message.answer(
                "Введите цену в USD (например <code>3</code>) или две цифры: <code>USD Бонусы</code> (например <code>3 150</code>).",
                parse_mode="HTML",
            )
            return

        usd_cents = _parse_usd_to_cents(parts[0])
        bonus_price = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else 0
        if usd_cents is None:
            await message.answer("Укажите корректную цену в USD, например <code>3</code> или <code>2.5</code>.", parse_mode="HTML")
            return

        data = await state.get_data()
        await state.clear()
        item_id = await db.create_item(
            title=data["title"],
            description=data.get("description", ""),
            content_text=data.get("content_text", ""),
            file_id=data.get("file_id", ""),
            file_type=data.get("file_type", ""),
            stock_mode=data.get("stock_mode", "unlimited"),
            is_paid=True,
            price_usd_cents=usd_cents,
            price_bonus_stars=bonus_price,
        )
        init_keys = data.get("initial_keys") or []
        if init_keys:
            await db.add_stock_items(item_id, init_keys)
        await show_admin_item(message, bot, item_id)

    @router.callback_query(F.data.startswith("adm:stock_add:"))
    async def cb_stock_add(call: CallbackQuery, state: FSMContext) -> None:
        item_id = int((call.data or "").split(":")[-1])
        await call.answer()
        await state.set_state(AdminStates.add_stock_keys)
        await state.update_data(stock_item_id=item_id)
        await render_screen(
            call,
            "📦 <b>Пополнение склада товара</b>\n\n"
            "Отправьте список новых ключей/ссылок/аккаунтов — <b>каждая позиция с новой строки</b> "
            "(или прикрепите <code>.txt</code> файл):",
            build_cancel_kb(f"adm:item:{item_id}"),
        )

    @router.message(AdminStates.add_stock_keys)
    async def process_stock_add(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        item_id = int(data["stock_item_id"])
        lines = await _extract_stock_lines(message, bot)
        if not lines:
            await message.answer("Не найдено ни одной строки. Отправьте ключи текстом или .txt файлом.")
            return

        await state.clear()
        added, total = await db.add_stock_items(item_id, lines)
        item = await db.get_item(item_id)
        settings = await db.get_all_settings()

        auto_started_note = ""
        if item and item.get("stock_mode") == "subhelp_auto":
            started = await dispatch_queued_jobs_from_stock(bot, db, config, item_id)
            if started > 0:
                total = await db.get_stock_count(item_id)
                auto_started_note = f"\n⚡ <b>Автоматически запущено из очереди: {started} шт.!</b>"

        preview = _build_restock_message(item, added, settings)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="📣 Разослать по базе бота",
                        callback_data=f"adm:restock_send:bot:{item_id}:{added}",
                        style=ButtonStyle.SUCCESS,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📢 Опубликовать в канал",
                        callback_data=f"adm:restock_send:channel:{item_id}:{added}",
                        style=ButtonStyle.PRIMARY,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="⬅️ Вернуться к товару",
                        callback_data=f"adm:item:{item_id}",
                    )
                ],
            ]
        )
        await message.answer(
            f"✅ <b>На склад добавлено {added} шт.!</b> Всего в наличии: <b>{total} шт.</b>{auto_started_note}\n\n"
            f"👁 <b>Предпросмотр уведомления о пополнении:</b>\n{'─' * 20}\n{preview}",
            parse_mode="HTML",
            reply_markup=kb,
        )

    @router.callback_query(F.data.startswith("adm:restock_ask:"))
    async def cb_restock_ask(call: CallbackQuery) -> None:
        parts = (call.data or "").split(":")
        item_id, added = int(parts[2]), int(parts[3])
        item = await db.get_item(item_id)
        if not item:
            await call.answer("Товар не найден", show_alert=True)
            return
        settings = await db.get_all_settings()
        preview = _build_restock_message(item, added, settings)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="📣 Разослать по базе бота",
                        callback_data=f"adm:restock_send:bot:{item_id}:{added}",
                        style=ButtonStyle.SUCCESS,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📢 Опубликовать в канал",
                        callback_data=f"adm:restock_send:channel:{item_id}:{added}",
                        style=ButtonStyle.PRIMARY,
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="⬅️ Назад к товару",
                        callback_data=f"adm:item:{item_id}",
                    )
                ],
            ]
        )
        await call.answer()
        await render_screen(
            call,
            f"👁 <b>Предпросмотр карточки пополнения:</b>\n{'─' * 20}\n{preview}",
            kb,
        )

    @router.callback_query(F.data.startswith("adm:restock_send:"))
    async def cb_restock_send(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        target_type, item_id, added = parts[2], int(parts[3]), int(parts[4])
        item = await db.get_item(item_id)
        if not item or not call.message:
            await call.answer("Товар не найден", show_alert=True)
            return

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        text = _build_restock_message(item, added, settings)
        cart_cid = ce_id("cart", enabled=use_ce)

        if target_type == "channel":
            ch_id = settings.get("channel_id", "").strip()
            if not ch_id:
                await call.answer("Сначала укажите ID канала в Настройках бота!", show_alert=True)
                return
            bot_uname = await get_bot_username(bot)
            buy_url = f"https://t.me/{bot_uname}?start=item_{item_id}"
            btn = (
                InlineKeyboardButton(text="Купить", url=buy_url, icon_custom_emoji_id=cart_cid)
                if cart_cid
                else InlineKeyboardButton(text="🛒 Купить", url=buy_url)
            )
            try:
                await bot.send_message(
                    chat_id=int(ch_id) if ch_id.lstrip("-").isdigit() else ch_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[btn]]),
                )
                await call.answer("✅ Опубликовано в канал!", show_alert=True)
            except Exception as exc:
                await call.answer(f"Ошибка публикации в канал: {exc}", show_alert=True)
            return

        # Рассылка по всем активным пользователям бота
        await call.answer("Рассылка о пополнении запущена!")
        btn = (
            InlineKeyboardButton(
                text="Купить", callback_data=f"item:view:{item_id}", icon_custom_emoji_id=cart_cid
            )
            if cart_cid
            else InlineKeyboardButton(text="🛒 Купить", callback_data=f"item:view:{item_id}")
        )
        buy_kb = InlineKeyboardMarkup(inline_keyboard=[[btn]])
        users = await db.get_all_active_user_ids()
        status_msg = await call.message.edit_text(f"⏳ Отправляем уведомление о пополнении... (0 / {len(users)})")
        sent = 0
        for uid in users:
            try:
                await bot.send_message(uid, text, parse_mode="HTML", reply_markup=buy_kb)
                sent += 1
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
            except TelegramForbiddenError:
                await db.set_user_blocked(uid, True)
            except Exception:
                pass
            await asyncio.sleep(0.04)

        await status_msg.edit_text(
            f"✅ <b>Уведомление о пополнении доставлено {sent} пользователям!</b>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ К товару", callback_data=f"adm:item:{item_id}")]]
            ),
        )

    @router.callback_query(F.data.startswith("adm:item:"))
    async def cb_item_manage(
        call: CallbackQuery, state: FSMContext, bot: Bot
    ) -> None:
        await state.clear()
        await call.answer()
        raw_id = (call.data or "").split(":")[-1]
        if raw_id.isdigit():
            await show_admin_item(call, bot, int(raw_id))

    @router.callback_query(F.data.startswith("adm:item_toggle_stock:"))
    async def cb_item_toggle_stock(call: CallbackQuery, bot: Bot) -> None:
        item_id = int((call.data or "").split(":")[-1])
        item = await db.get_item(item_id)
        if not item:
            return
        cur = str(item.get("stock_mode") or "unlimited")
        cycle = {
            "unlimited": "keys",
            "keys": "manual_order",
            "manual_order": "subhelp_auto",
            "subhelp_auto": "unlimited",
        }
        new_mode = cycle.get(cur, "unlimited")
        await db.update_item_field(item_id, "stock_mode", new_mode)
        if new_mode == "subhelp_auto" and not (item.get("subhelp_product") or "").strip():
            await db.update_item_field(item_id, "subhelp_product", "gemini")
        labels = {
            "unlimited": "♾ Безлимитный",
            "keys": "📦 Склад ключей",
            "manual_order": "✋ Под заказ (ручная выдача)",
            "subhelp_auto": "⚡ Автоактивация SubHelp API",
        }
        await call.answer(f"Режим: {labels[new_mode]}")
        await show_admin_item(call, bot, item_id)

    @router.callback_query(F.data.startswith("adm:item_subhelp_prod:"))
    async def cb_item_subhelp_prod(call: CallbackQuery, bot: Bot) -> None:
        item_id = int((call.data or "").split(":")[-1])
        item = await db.get_item(item_id)
        if not item:
            return
        prods = ["gemini", "chatgpt", "claude", "perplexity", "duolingo"]
        cur = str(item.get("subhelp_product") or "gemini").lower()
        nxt = prods[(prods.index(cur) + 1) % len(prods)] if cur in prods else "gemini"
        await db.update_item_field(item_id, "subhelp_product", nxt)
        await call.answer(f"Продукт SubHelp: {nxt}")
        await show_admin_item(call, bot, item_id)

    @router.callback_query(F.data.startswith("adm:item_test:"))
    async def cb_item_test(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit() or not call.message:
            await call.answer()
            return
        item = await db.get_item(int(raw_id))
        if not item:
            await call.answer("Не найдено", show_alert=True)
            return
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        await call.answer("Отправляю тестовую выдачу 👁")
        demo_keys = ["DEMO-KEY-XXXX-YYYY"] if item.get("stock_mode") == "keys" else None
        await deliver_item_content(
            bot,
            call.message.chat.id,
            item,
            order_code="TEST",
            delivered_keys=demo_keys,
            payment_kind="stars" if item.get("is_paid") else "free",
            bonus_earned=20 if item.get("is_paid") else 0,
            use_ce=use_ce,
        )

    @router.callback_query(F.data.startswith("adm:item_toggle_active:"))
    async def cb_item_toggle_active(call: CallbackQuery, bot: Bot) -> None:
        item_id = int((call.data or "").split(":")[-1])
        item = await db.get_item(item_id)
        if not item:
            return
        new_val = not bool(item.get("is_active"))
        await db.update_item_field(item_id, "is_active", new_val)
        await call.answer("Опубликовано!" if new_val else "Скрыто")
        await show_admin_item(call, bot, item_id)

    @router.callback_query(F.data.startswith("adm:item_toggle_paid:"))
    async def cb_item_toggle_paid(call: CallbackQuery, bot: Bot) -> None:
        item_id = int((call.data or "").split(":")[-1])
        item = await db.get_item(item_id)
        if not item:
            return
        new_val = not bool(item.get("is_paid"))
        await db.update_item_field(item_id, "is_paid", new_val)
        await db.update_item_field(item_id, "category_id", None)
        await call.answer("Перенесено в Каталог!" if new_val else "Перенесено в Гайды!")
        await show_admin_item(call, bot, item_id)

    @router.callback_query(F.data.startswith("adm:item_edit:"))
    async def cb_item_edit_field(call: CallbackQuery, state: FSMContext) -> None:
        parts = (call.data or "").split(":")
        if len(parts) != 4 or not parts[2].isdigit():
            return
        item_id = int(parts[2])
        field = parts[3]

        prompts = {
            "title": "Введите новое название:",
            "description": "Отправьте новое описание карточки (или <code>-</code>, чтобы очистить):",
            "content_text": "Отправьте внутренний текст/ссылку (или <code>-</code>):",
            "instruction_text": (
                "📁 <b>Инструкция к товару</b>\n\n"
                "Отправьте пошаговую инструкцию (показывается в карточке и по кнопке «Инструкция» после покупки, "
                "или <code>-</code> чтобы убрать):"
            ),
            "price_usd_cents": "💲 Введите цену в <b>USD</b> (например: <code>3</code>, <code>2.50</code> или <code>0</code>):",
            "price_stars": "⭐️ Введите фиксированную цену в <b>TG Stars</b> (<code>0</code> = авто-пересчёт из USD):",
            "price_bonus_stars": "🎁 Введите цену в <b>бонусных звёздах</b> (<code>0</code> = убрать из Обмена бонусов):",
            "price_rub": "💳 Введите фиксированную цену в <b>рублях</b> (<code>0</code> = авто-пересчёт из USD):",
            "bulk_discounts_json": (
                "🏷 <b>Оптовые скидки (для штучных товаров)</b>\n\n"
                "Отправьте через запятую в формате <code>МинКолво:ЦенаUSD</code>\n"
                "Пример: <code>10:2.70, 30:2.30, 50:2</code>\n"
                "(Отправьте <code>-</code>, чтобы убрать оптовые скидки):"
            ),
            "copy_snippet": "Отправьте текст для кнопки копирования (до 256 симв., или <code>-</code>):",
        }
        await call.answer()
        await state.set_state(AdminStates.edit_item_field)
        await state.update_data(edit_item_id=item_id, edit_field=field)
        await render_screen(
            call,
            prompts.get(field, "Введите новое значение:"),
            build_cancel_kb(f"adm:item:{item_id}"),
        )

    @router.message(AdminStates.edit_item_field)
    async def process_edit_item_field(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        item_id = int(data["edit_item_id"])
        field = data["edit_field"]

        if field == "price_usd_cents":
            cents = _parse_usd_to_cents(message.text or "")
            if cents is None:
                await message.answer("Введите корректное число в USD (например: <code>3</code> или <code>2.50</code>).", parse_mode="HTML")
                return
            val: Any = cents
        elif field == "bulk_discounts_json":
            raw = (message.text or "").strip()
            if raw == "-":
                val = "[]"
            else:
                parsed = []
                for chunk in raw.split(","):
                    if ":" not in chunk:
                        continue
                    q_s, p_s = chunk.split(":", 1)
                    if q_s.strip().isdigit():
                        c = _parse_usd_to_cents(p_s)
                        if c and c > 0:
                            parsed.append({"min_qty": int(q_s.strip()), "price_cents": c})
                if not parsed:
                    await message.answer("Используйте формат <code>10:2.70, 30:2.30</code> или <code>-</code>.", parse_mode="HTML")
                    return
                val = json.dumps(parsed)
        elif field in ("price_rub", "price_stars", "price_bonus_stars"):
            raw_num = (message.text or "").strip()
            if not raw_num.isdigit():
                await message.answer("Введите целое неотрицательное число.")
                return
            val = int(raw_num)
        elif field in ("description", "content_text", "instruction_text"):
            txt = _extract_html(message)
            val = "" if txt == "-" else txt
        else:
            txt = (message.text or "").strip()
            if field == "title" and not txt:
                await message.answer("Название не может быть пустым.")
                return
            val = "" if txt == "-" else txt

        await state.clear()
        await db.update_item_field(item_id, field, val)
        await show_admin_item(message, bot, item_id)

    @router.callback_query(F.data.startswith("adm:item_file:"))
    async def cb_item_file(call: CallbackQuery, state: FSMContext) -> None:
        item_id = int((call.data or "").split(":")[-1])
        await call.answer()
        await state.set_state(AdminStates.edit_item_file)
        await state.update_data(edit_item_id=item_id)
        await render_screen(
            call,
            "📎 Отправьте новый файл (PDF/документ, видео, фото или аудио), или <code>-</code> чтобы удалить файл:",
            build_cancel_kb(f"adm:item:{item_id}"),
        )

    @router.message(AdminStates.edit_item_file)
    async def process_item_file(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        item_id = int(data["edit_item_id"])
        if (message.text or "").strip() == "-":
            await state.clear()
            await db.update_item_field(item_id, "file_id", "")
            await db.update_item_field(item_id, "file_type", "")
            await show_admin_item(message, bot, item_id)
            return

        file_id, file_type = _extract_media(message)
        if not file_id:
            await message.answer("Прикрепите файл или отправьте <code>-</code>.", parse_mode="HTML")
            return
        await state.clear()
        await db.update_item_field(item_id, "file_id", file_id)
        await db.update_item_field(item_id, "file_type", file_type)
        await show_admin_item(message, bot, item_id)

    @router.callback_query(F.data.startswith("adm:item_cover:"))
    async def cb_item_cover(call: CallbackQuery, state: FSMContext) -> None:
        item_id = int((call.data or "").split(":")[-1])
        await call.answer()
        await state.set_state(AdminStates.edit_item_cover)
        await state.update_data(edit_item_id=item_id)
        await render_screen(
            call,
            "🖼 Отправьте картинку (как фото) для обложки карточки, или <code>-</code> чтобы убрать:",
            build_cancel_kb(f"adm:item:{item_id}"),
        )

    @router.message(AdminStates.edit_item_cover)
    async def process_item_cover(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        item_id = int(data["edit_item_id"])
        if (message.text or "").strip() == "-":
            await state.clear()
            await db.update_item_field(item_id, "cover_photo_id", "")
            await show_admin_item(message, bot, item_id)
            return
        if not message.photo:
            await message.answer("Отправьте именно фото или <code>-</code>.", parse_mode="HTML")
            return
        await state.clear()
        await db.update_item_field(item_id, "cover_photo_id", message.photo[-1].file_id)
        await show_admin_item(message, bot, item_id)

    @router.callback_query(F.data.startswith("adm:item_icon:"))
    async def cb_item_icon(call: CallbackQuery, state: FSMContext) -> None:
        item_id = int((call.data or "").split(":")[-1])
        await call.answer()
        await state.set_state(AdminStates.edit_item_icon)
        await state.update_data(edit_item_id=item_id)
        await render_screen(
            call,
            "✨ <b>Иконка товара (вместо 💎 в каталоге и карточке)</b>\n\n"
            "Отправьте:\n"
            "• <b>любой кастомный эмодзи</b> (Telegram Premium) — бот сам вытащит его ID;\n"
            "• <b>числовой ID</b> кастомного эмодзи (например <code>5796314805564346672</code>);\n"
            "• <b>обычный эмодзи</b> (например <code>🤖</code> или <code>🔥</code>);\n"
            "• или <code>-</code>, чтобы вернуть стандартную иконку.",
            build_cancel_kb(f"adm:item:{item_id}"),
        )

    @router.message(AdminStates.edit_item_icon)
    async def process_item_icon(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        data = await state.get_data()
        item_id = int(data["edit_item_id"])
        raw = (message.text or "").strip()

        if raw == "-":
            await state.clear()
            await db.update_item_field(item_id, "icon_emoji_id", "")
            await show_admin_item(message, bot, item_id)
            return

        entities = (message.entities or []) + (message.caption_entities or [])
        ce_list = [e for e in entities if e.type == "custom_emoji" and e.custom_emoji_id]
        if ce_list:
            icon_val = str(ce_list[0].custom_emoji_id)
        elif raw.isdigit() and len(raw) >= 10:
            icon_val = raw
        elif raw and len(raw) <= 12:
            icon_val = raw
        else:
            await message.answer(
                "Отправьте кастомный эмодзи, обычный эмодзи, его числовой ID или <code>-</code> для сброса.",
                parse_mode="HTML",
            )
            return

        await state.clear()
        await db.update_item_field(item_id, "icon_emoji_id", icon_val)
        await show_admin_item(message, bot, item_id)

    @router.callback_query(F.data.startswith("adm:item_cat:"))
    async def cb_item_cat_choose(call: CallbackQuery) -> None:
        item_id = int((call.data or "").split(":")[-1])
        item = await db.get_item(item_id)
        if not item:
            return
        section = "shop" if item.get("is_paid") else "guides"
        cats = await db.get_categories(section=section)
        rows = [
            [
                InlineKeyboardButton(
                    text="📂 Без папки (в корне раздела)",
                    callback_data=f"adm:item_setcat:{item_id}:0",
                )
            ]
        ]
        for c in cats:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"📁 {c['title']}",
                        callback_data=f"adm:item_setcat:{item_id}:{c['id']}",
                        style=ButtonStyle.PRIMARY,
                    )
                ]
            )
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:item:{item_id}")])
        await call.answer()
        await render_screen(call, "📁 Выберите категорию:", InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("adm:item_setcat:"))
    async def cb_item_setcat(call: CallbackQuery, bot: Bot) -> None:
        parts = (call.data or "").split(":")
        item_id, cat_id = int(parts[2]), int(parts[3])
        await db.update_item_field(item_id, "category_id", cat_id if cat_id > 0 else None)
        await call.answer("Категория обновлена")
        await show_admin_item(call, bot, item_id)

    @router.callback_query(F.data.startswith("adm:item_del_ask:"))
    async def cb_item_del_ask(call: CallbackQuery) -> None:
        item_id = int((call.data or "").split(":")[-1])
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🗑 Да, удалить навсегда",
                        callback_data=f"adm:item_del_yes:{item_id}",
                        style=ButtonStyle.DANGER,
                    )
                ],
                [InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"adm:item:{item_id}")],
            ]
        )
        await call.answer()
        await render_screen(call, f"⚠️ Точно удалить материал #{item_id}?", kb)

    @router.callback_query(F.data.startswith("adm:item_del_yes:"))
    async def cb_item_del_yes(call: CallbackQuery, state: FSMContext) -> None:
        item_id = int((call.data or "").split(":")[-1])
        await db.delete_item(item_id)
        await call.answer("Удалено")
        await cb_items_list(call, state)

    # ==========================================
    # РЕФЕРАЛКА, БОНУСЫ И ID ЭМОДЗИ
    # ==========================================

    async def show_ref_settings_screen(event: Message | CallbackQuery) -> None:
        s = await db.get_all_settings()
        st = await db.get_stats()
        banner_state = "установлен ✅" if s.get("bonus_banner_photo_id") else "нет"
        text = (
            "⭐️ <b>Управление реферальной и бонусной системой</b>\n\n"
            f"🤝 Всего приглашено по реф. ссылкам: <b>{st['total_referrals']} чел.</b>\n"
            f"🪙 Бонусов на балансах юзеров: <b>{st['total_bonus_circulation']} ⭐️</b>\n"
            f"🖼 Баннер раздела «Бонусная система»: <b>{banner_state}</b>"
        )
        await render_screen(event, text, build_admin_ref_settings_kb(s))

    @router.callback_query(F.data == "adm:ref_settings")
    async def cb_ref_settings(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_ref_settings_screen(call)

    @router.callback_query(F.data == "adm:bonus_give")
    async def cb_bonus_give(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(AdminStates.give_bonus)
        await render_screen(
            call,
            "➕ <b>Начисление / списание бонусных звёзд</b>\n\n"
            "Отправьте через пробел: <code>Telegram_ID Количество</code>\n"
            "• Начислить 50 звёзд: <code>6994033812 50</code>\n"
            "• Списать 20 звёзд: <code>6994033812 -20</code>",
            build_cancel_kb("adm:ref_settings"),
        )

    @router.message(AdminStates.give_bonus)
    async def process_bonus_give(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        parts = (message.text or "").strip().split()
        if (
            len(parts) != 2
            or not parts[0].isdigit()
            or not parts[1].lstrip("-").isdigit()
        ):
            await message.answer("Формат: <code>ID Число</code>, например: <code>6994033812 50</code>", parse_mode="HTML")
            return

        target_uid, delta = int(parts[0]), int(parts[1])
        new_bal = await db.adjust_user_bonus(target_uid, delta)
        if new_bal is None:
            await message.answer("Пользователь с таким ID ещё не запускал бота.")
            return

        await state.clear()
        await message.answer(
            f"✅ Новый бонусный баланс пользователя <code>{target_uid}</code>: <b>{new_bal} ⭐️</b>",
            parse_mode="HTML",
        )
        if delta > 0:
            try:
                await bot.send_message(
                    chat_id=target_uid,
                    text=f"🎁 Вам начислено <b>+{delta} ⭐️</b> бонусных звёзд! Баланс: <b>{new_bal} ⭐️</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        await show_ref_settings_screen(message)

    @router.callback_query(F.data == "adm:emoji_id")
    async def cb_emoji_id_start(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(AdminStates.inspect_emoji)
        await render_screen(
            call,
            "✨ <b>Инспектор кастомных анимированных эмодзи</b>\n\n"
            "Отправьте сюда сообщение с любым кастомным эмодзи — я вытащу его точный <code>emoji_id</code>!",
            build_cancel_kb("adm:menu"),
        )

    @router.message(AdminStates.inspect_emoji)
    async def process_inspect_emoji(message: Message, state: FSMContext) -> None:
        entities = (message.entities or []) + (message.caption_entities or [])
        ce_list = [e for e in entities if e.type == "custom_emoji" and e.custom_emoji_id]
        if not ce_list:
            await message.answer("В сообщении не найдено кастомных эмодзи Telegram Premium.")
            return

        await state.clear()
        lines = ["✨ <b>Найденные кастомные эмодзи:</b>\n"]
        for idx, ent in enumerate(ce_list, start=1):
            cid = ent.custom_emoji_id
            lines.append(
                f"{idx}. ID: <code>{cid}</code>\n"
                f"HTML: <code>&lt;tg-emoji emoji-id=\"{cid}\"&gt;⭐️&lt;/tg-emoji&gt;</code>"
            )
        await message.answer(
            "\n\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")]]
            ),
        )

    # ==========================================
    # ЗАЯВКИ НА ОПЛАТУ (ПОЛУАВТОМАТ / ПЕРЕВОДЫ)
    # ==========================================

    @router.callback_query(F.data == "adm:orders")
    async def cb_orders_list(call: CallbackQuery) -> None:
        await call.answer()
        pending = await db.get_pending_orders()
        if not pending:
            await render_screen(
                call,
                "🧾 <b>Заявки на проверку оплаты</b>\n\nСейчас нет неразобранных чеков — все чисто! ✅",
                InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")]]
                ),
            )
            return

        rows = []
        for o in pending[:25]:
            code = o.get("order_code") or str(o["id"])
            amt_s = (
                fmt_usd(int(o["amount"]))
                if o["currency"] == "USD_CENTS"
                else f"{o['amount']} {o['currency']}"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🧾 #{code} • {o['item_title']} ({amt_s})"[:64],
                        callback_data=f"adm:ord_view:{o['id']}",
                        style=ButtonStyle.PRIMARY,
                    )
                ]
            )
        rows.append([InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")])
        await render_screen(
            call,
            f"🧾 <b>Ожидают проверки ({len(pending)}):</b>",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data.startswith("adm:ord_view:"))
    async def cb_order_view(call: CallbackQuery, bot: Bot) -> None:
        order_id = int((call.data or "").split(":")[-1])
        order = await db.get_order(order_id)
        if not order or not call.message:
            await call.answer("Заявка не найдена", show_alert=True)
            return

        await call.answer()
        uname = f"@{order['username']}" if order.get("username") else "без @username"
        amt_s = (
            fmt_usd(int(order["amount"]))
            if order["currency"] == "USD_CENTS"
            else f"{order['amount']} {order['currency']}"
        )
        caption = (
            f"🧾 <b>Заявка #{order.get('order_code') or order['id']}</b> ({order['status']})\n"
            f"Способ: <b>{order['payment_method'].upper()}</b>\n"
            f"Товар: <b>{html.escape(order['item_title'])}</b> (×{order.get('quantity', 1)})\n"
            f"Сумма: <b>{amt_s}</b>\n"
            f"Покупатель: <b>{html.escape(order.get('full_name') or '')}</b> ({uname}, <code>{order['user_id']}</code>)"
        )
        if order.get("receipt_note"):
            caption += f"\nКомментарий: <i>{html.escape(order['receipt_note'][:400])}</i>"

        kb = (
            build_order_review_kb(order["id"], order["user_id"])
            if order["status"] == "pending"
            else InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ К заявкам", callback_data="adm:orders")]]
            )
        )
        fid, ftype = order.get("receipt_file_id", ""), order.get("receipt_file_type", "")
        if ftype == "photo" and fid:
            await bot.send_photo(call.message.chat.id, fid, caption=caption[:1024], parse_mode="HTML", reply_markup=kb)
        elif ftype == "document" and fid:
            await bot.send_document(call.message.chat.id, fid, caption=caption[:1024], parse_mode="HTML", reply_markup=kb)
        else:
            await render_screen(call, caption, kb)

    @router.callback_query(F.data.startswith("adm:ord_ok:"))
    async def cb_order_approve(call: CallbackQuery, bot: Bot) -> None:
        order_id = int((call.data or "").split(":")[-1])
        resolved, keys = await db.resolve_order(order_id, "paid", call.from_user.id)
        if not resolved:
            await call.answer("Эта заявка уже обработана!", show_alert=True)
            return

        await call.answer("✅ Подтверждено! Товар отправлен покупателю.")
        if call.message:
            try:
                await call.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await call.message.answer(
                f"✅ Заказ <b>#{resolved.get('order_code') or order_id}</b> подтвержден!",
                parse_mode="HTML",
            )

        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"

        if resolved.get("order_type") == "topup":
            try:
                await bot.send_message(
                    resolved["user_id"],
                    f"{ce('check_box', use_ce)} <b>Баланс пополнен на {fmt_usd(int(resolved['amount']))}!</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return

        buyer_bonus = await notify_purchase_bonuses(bot, db, int(resolved["user_id"]))
        item = await db.get_item(int(resolved["item_id"])) if resolved.get("item_id") else None
        if item:
            try:
                await deliver_item_content(
                    bot,
                    int(resolved["user_id"]),
                    item,
                    order_code=resolved.get("order_code") or str(order_id),
                    delivered_keys=keys,
                    payment_kind=resolved.get("payment_method", "manual"),
                    bonus_earned=buyer_bonus,
                    use_ce=use_ce,
                    order_id=order_id,
                    quantity=int(resolved.get("quantity") or 1),
                )
            except Exception as exc:
                logger.warning("Ошибка выдачи заказа #%s: %s", order_id, exc)

            if item.get("stock_mode") == "manual_order":
                buyer_u = await db.get_user(int(resolved["user_id"]))
                amt_s = (
                    fmt_usd(int(resolved["amount"]))
                    if resolved.get("currency") == "USD_CENTS"
                    else f"{resolved.get('amount')} {resolved.get('currency', '')}"
                )
                await notify_admins_manual_order(
                    bot,
                    config.admin_ids,
                    order_id=order_id,
                    order_code=resolved.get("order_code") or str(order_id),
                    item_title=item["title"],
                    quantity=int(resolved.get("quantity") or 1),
                    payment_label=str(resolved.get("payment_method", "manual")).upper(),
                    amount_str=amt_s,
                    buyer_id=int(resolved["user_id"]),
                    buyer_name=(buyer_u.get("full_name") or str(resolved["user_id"])) if buyer_u else str(resolved["user_id"]),
                    buyer_username=(buyer_u.get("username") or "") if buyer_u else "",
                )

    @router.callback_query(F.data.startswith("adm:ord_no:"))
    async def cb_order_reject(call: CallbackQuery, bot: Bot) -> None:
        order_id = int((call.data or "").split(":")[-1])
        resolved, _ = await db.resolve_order(order_id, "rejected", call.from_user.id)
        if not resolved:
            await call.answer("Заявка уже обработана!", show_alert=True)
            return

        await call.answer("❌ Заявка отклонена")
        if call.message:
            try:
                await call.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await call.message.answer(
                f"❌ Заказ <b>#{resolved.get('order_code') or order_id}</b> отклонен.",
                parse_mode="HTML",
            )

        try:
            await bot.send_message(
                chat_id=resolved["user_id"],
                text=(
                    f"⚠️ <b>Заявка на оплату #{resolved.get('order_code') or order_id} отклонена.</b>\n"
                    "Если возникла ошибка, напишите в «💬 Поддержка»."
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass

    # ==========================================
    # НАСТРОЙКИ БОТА
    # ==========================================

    async def show_settings_screen(event: Message | CallbackQuery) -> None:
        s = await db.get_all_settings()
        ch_id = html.escape(s.get("channel_id") or "не задан")
        ch_url = html.escape(s.get("channel_url") or "не задана")
        w_photo = "установлен ✅" if s.get("welcome_photo_id") else "нет"
        text = (
            "⚙️ <b>Общие настройки бота</b>\n\n"
            f"• <b>Канал подписки:</b> <code>{ch_id}</code>\n"
            f"• <b>Ссылка на канал:</b> {ch_url}\n"
            f"• <b>Баннер /start:</b> {w_photo}"
        )
        await render_screen(event, text, build_admin_settings_kb(s))

    @router.callback_query(F.data == "adm:settings")
    async def cb_settings(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_settings_screen(call)

    @router.callback_query(F.data.startswith("adm:set_toggle:"))
    async def cb_set_toggle(call: CallbackQuery) -> None:
        key = (call.data or "").split(":")[-1]
        cur = await db.get_setting(key, "0")
        await db.set_setting(key, "0" if cur == "1" else "1")
        await call.answer("Обновлено!")
        await show_settings_screen(call)

    @router.callback_query(F.data.startswith("adm:set_edit:"))
    async def cb_set_edit(call: CallbackQuery, state: FSMContext) -> None:
        key = (call.data or "").split(":")[-1]
        ref_keys = {
            "ref_join_bonus",
            "ref_first_buy_bonus",
            "ref_repeat_buy_bonus",
            "self_first_buy_bonus",
            "self_repeat_buy_bonus",
        }
        pay_keys = {
            "binance_api_key",
            "binance_api_secret",
            "binance_proxy",
            "cryptobot_token",
            "crystalpay_login",
            "crystalpay_secret",
            "crystalpay_salt",
            "trc20_address",
            "bep20_address",
            "binance_uid",
            "payment_requisites",
            "stars_per_usd",
            "rub_per_usd",
        }
        subhelp_keys = {
            "subhelp_api_key",
            "subhelp_profile_guide_url",
        }
        dest = (
            "ref"
            if key in ref_keys
            else (
                "pay"
                if key in pay_keys
                else ("subhelp" if key in subhelp_keys else "settings")
            )
        )
        cancel_cb = (
            "adm:ref_settings"
            if dest == "ref"
            else (
                "adm:pay_settings"
                if dest == "pay"
                else ("adm:subhelp_menu" if dest == "subhelp" else "adm:settings")
            )
        )

        hints = {
            "subhelp_api_key": (
                "🔑 <b>SubHelp Customer API Key</b>\n\n"
                "Отправьте ваш персональный Bearer-ключ от <code>subhelp.pro/api</code> "
                "(или <code>-</code>, чтобы очистить).\n"
                "<i>Сообщение автоматически удалится из чата после сохранения.</i>"
            ),
            "subhelp_profile_guide_url": (
                "📜 <b>Ссылка для кнопки «Как удалить профиль»</b>\n\n"
                "Отправьте ссылку на инструкцию (например <code>https://pay.google.com</code> или ваш пост в Telegraph/Telegram):"
            ),
            "channel_id": "📢 Отправьте <code>@username</code> канала, ID <code>-100...</code> или перешлите пост из канала:",
            "channel_url": "🔗 Отправьте ссылку на канал (<code>https://t.me/...</code>):",
            "binance_api_key": (
                "🔑 <b>Binance API Key (только Read-Only!)</b>\n\n"
                "Отправьте ваш API Key из Binance → Управление API (или <code>-</code>, чтобы очистить).\n"
                "<i>Сообщение автоматически удалится из чата после сохранения для безопасности.</i>"
            ),
            "binance_api_secret": (
                "🔐 <b>Binance Secret Key</b>\n\n"
                "Отправьте ваш Secret Key от Binance (или <code>-</code>, чтобы очистить).\n"
                "<i>Сообщение автоматически удалится из чата после сохранения.</i>"
            ),
            "binance_proxy": (
                "🌐 <b>HTTP-прокси для Binance (опционально)</b>\n\n"
                "Нужен только если ваш сервер в США и Binance отдаёт HTTP 451.\n"
                "Формат: <code>http://user:pass@ip:port</code> (или <code>-</code>, чтобы работать напрямую):"
            ),
            "cryptobot_token": "🔑 Отправьте API Token из <code>@CryptoBot → Crypto Pay → Мои приложения</code> (или <code>-</code> чтобы очистить):",
            "crystalpay_login": (
                "👤 <b>CrystalPay Логин кассы</b>\n\n"
                "Отправьте логин вашей кассы CrystalPay (например: <code>neuroadmin</code>), "
                "или <code>-</code>, чтобы очистить."
            ),
            "crystalpay_secret": (
                "🔐 <b>CrystalPay Secret</b>\n\n"
                "Отправьте ваш <code>Secret</code> ключ от кассы CrystalPay (или <code>-</code>, чтобы очистить).\n"
                "<i>Сообщение автоматически удалится из чата после сохранения.</i>"
            ),
            "crystalpay_salt": (
                "🧂 <b>CrystalPay Salt</b>\n\n"
                "Отправьте ваш <code>Salt</code> ключ от кассы CrystalPay (нужен для проверки подписи вебхуков, "
                "или <code>-</code>, чтобы очистить).\n"
                "<i>Сообщение автоматически удалится из чата после сохранения.</i>"
            ),
            "trc20_address": "🔺 Отправьте ваш кошелёк <b>USDT TRC-20</b> (или <code>-</code>):",
            "bep20_address": "🟡 Отправьте ваш кошелёк <b>USDT BEP-20</b> (или <code>-</code>):",
            "binance_uid": "🟡 Отправьте ваш <b>Binance UID</b> (или <code>-</code>):",
            "payment_requisites": "🏦 Отправьте реквизиты <b>СБП / карты</b> (или <code>-</code>):",
            "stars_per_usd": "⭐️ Сколько Telegram Stars брать за $1 (например: <code>77</code>):",
            "rub_per_usd": "₽ Курс рубля к $1 для расчёта СБП (например: <code>95</code>):",
            "welcome_text": "👋 Отправьте новый приветственный текст для /start:",
            "info_text": "ℹ️ Отправьте новый текст «О проекте»:",
            "ref_join_bonus": "👥 Сколько бонусных звёзд за приглашённого друга (например <code>1</code>):",
            "ref_first_buy_bonus": "🔥 Сколько звёзд рефереру за ПЕРВУЮ покупку друга (например <code>15</code>):",
            "ref_repeat_buy_bonus": "🔄 Сколько звёзд рефереру за следующие покупки друга (например <code>5</code>):",
            "self_first_buy_bonus": "🛍 Кэшбэк звёздами покупателю за 1-ю покупку (например <code>20</code>):",
            "self_repeat_buy_bonus": "🛍 Кэшбэк звёздами за следующие покупки (например <code>5</code>):",
        }
        await call.answer()
        await state.set_state(AdminStates.edit_setting_text)
        await state.update_data(setting_key=key, setting_dest=dest)
        await render_screen(call, hints.get(key, "Введите значение:"), build_cancel_kb(cancel_cb))

    @router.message(AdminStates.edit_setting_text)
    async def process_setting_text(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        key = data["setting_key"]
        dest = data.get("setting_dest", "settings")

        int_keys = {
            "ref_join_bonus",
            "ref_first_buy_bonus",
            "ref_repeat_buy_bonus",
            "self_first_buy_bonus",
            "self_repeat_buy_bonus",
            "stars_per_usd",
            "rub_per_usd",
        }
        if key in int_keys:
            raw_num = (message.text or "").strip()
            if not raw_num.isdigit():
                await message.answer("Введите целое число.")
                return
            val = raw_num
        elif key == "channel_id" and message.forward_from_chat:
            val = str(message.forward_from_chat.id)
            if message.forward_from_chat.username and not await db.get_setting("channel_url"):
                await db.set_setting("channel_url", f"https://t.me/{message.forward_from_chat.username}")
        elif key in ("welcome_text", "info_text", "payment_instructions"):
            raw = _extract_html(message)
            val = "" if raw == "-" else raw
        else:
            raw = (message.text or "").strip()
            val = "" if raw == "-" else raw

        # Удаляем сообщение с секретными ключами из истории чата Telegram
        if key in (
            "binance_api_key",
            "binance_api_secret",
            "cryptobot_token",
            "crystalpay_secret",
            "crystalpay_salt",
            "subhelp_api_key",
        ):
            try:
                await message.delete()
            except Exception:
                pass

        # Если вставлен токен CryptoBot — сразу проверяем его через getMe!
        if key == "cryptobot_token" and val:
            try:
                info = await CryptoBotClient(token=val).get_me()
                await db.set_setting("enable_cryptobot", "1")
                await message.answer(
                    f"✅ <b>CryptoBot успешно подключен!</b> Приложение: <b>{html.escape(str(info.get('name', 'CryptoPay')))}</b>",
                    parse_mode="HTML",
                )
            except Exception as exc:
                await message.answer(
                    f"⚠️ Токен сохранён, но тест CryptoBot вернул ошибку: <code>{html.escape(str(exc))}</code>",
                    parse_mode="HTML",
                )

        await state.clear()
        await db.set_setting(key, val)
        if dest == "ref":
            await show_ref_settings_screen(message)
        elif dest == "pay":
            await show_pay_settings_screen(message)
        elif dest == "subhelp":
            await show_subhelp_screen(message)
        else:
            await show_settings_screen(message)

    @router.callback_query(F.data.startswith("adm:set_photo:"))
    async def cb_set_photo(call: CallbackQuery, state: FSMContext) -> None:
        key = (call.data or "").split(":")[-1]
        cancel_cb = "adm:ref_settings" if key == "bonus_banner_photo_id" else "adm:settings"
        await call.answer()
        await state.set_state(AdminStates.edit_setting_photo)
        await state.update_data(setting_key=key)
        await render_screen(
            call,
            "🖼 Отправьте картинку (как Фото) для баннера, или <code>-</code> чтобы убрать:",
            build_cancel_kb(cancel_cb),
        )

    @router.message(AdminStates.edit_setting_photo)
    async def process_setting_photo(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        key = data["setting_key"]
        if (message.text or "").strip() == "-":
            await state.clear()
            await db.set_setting(key, "")
        elif not message.photo:
            await message.answer("Отправьте фото или <code>-</code>.", parse_mode="HTML")
            return
        else:
            await state.clear()
            await db.set_setting(key, message.photo[-1].file_id)

        if key == "bonus_banner_photo_id":
            await show_ref_settings_screen(message)
        else:
            await show_settings_screen(message)

    # ==========================================
    # РАССЫЛКА ПО БАЗЕ
    # ==========================================

    @router.callback_query(F.data == "adm:broadcast")
    async def cb_broadcast_start(call: CallbackQuery, state: FSMContext) -> None:
        await call.answer()
        await state.set_state(AdminStates.broadcast_msg)
        await render_screen(
            call,
            "📢 <b>Создание рассылки по базе</b>\n\nОтправьте пост (текст, фото, видео или документ):",
            build_cancel_kb("adm:menu"),
        )

    @router.message(AdminStates.broadcast_msg)
    async def process_broadcast_msg(message: Message, state: FSMContext) -> None:
        await state.update_data(bc_chat_id=message.chat.id, bc_message_id=message.message_id)
        await state.set_state(AdminStates.broadcast_btn)
        await message.answer(
            "🔗 Добавить кнопку под пост? Формат: <code>Текст | https://...</code> или <code>-</code>:",
            parse_mode="HTML",
            reply_markup=build_cancel_kb("adm:menu"),
        )

    @router.message(AdminStates.broadcast_btn)
    async def process_broadcast_btn(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        raw = (message.text or "").strip()
        btn_markup: InlineKeyboardMarkup | None = None
        btn_text, btn_url = "", ""
        if raw != "-":
            if "|" not in raw:
                await message.answer("Формат: <code>Текст | https://...</code> или <code>-</code>.", parse_mode="HTML")
                return
            left, right = [p.strip() for p in raw.split("|", maxsplit=1)]
            if not left or not right.startswith(("http://", "https://", "tg://")):
                await message.answer("Ссылка должна начинаться с https://")
                return
            btn_text, btn_url = left, right
            btn_markup = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=btn_text, url=btn_url, style=ButtonStyle.PRIMARY)]]
            )

        await state.update_data(bc_btn_text=btn_text, bc_btn_url=btn_url)
        data = await state.get_data()
        users = await db.get_all_active_user_ids()
        await message.answer("👁 <b>Предпросмотр:</b>", parse_mode="HTML")
        await bot.copy_message(
            chat_id=message.chat.id,
            from_chat_id=data["bc_chat_id"],
            message_id=data["bc_message_id"],
            reply_markup=btn_markup,
        )
        await message.answer(
            f"Отправляем <b>{len(users)}</b> активным пользователям?",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=f"🚀 Отправить ({len(users)})", callback_data="adm:bc_go", style=ButtonStyle.SUCCESS)],
                    [InlineKeyboardButton(text="✖️ Отмена", callback_data="adm:menu", style=ButtonStyle.DANGER)],
                ]
            ),
        )

    @router.callback_query(F.data == "adm:bc_go")
    async def cb_broadcast_go(call: CallbackQuery, state: FSMContext, bot: Bot) -> None:
        data = await state.get_data()
        await state.clear()
        if not data.get("bc_message_id") or not call.message:
            await call.answer("Сессия истекла", show_alert=True)
            return
        await call.answer("Рассылка запущена!")
        btn_markup = (
            InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=data["bc_btn_text"], url=data["bc_btn_url"], style=ButtonStyle.PRIMARY)]]
            )
            if data.get("bc_btn_text") and data.get("bc_btn_url")
            else None
        )
        user_ids = await db.get_all_active_user_ids()
        status_msg = await call.message.edit_text(f"⏳ Рассылка... (0 / {len(user_ids)})")
        sent, blocked, errors = 0, 0, 0
        for uid in user_ids:
            try:
                await bot.copy_message(uid, data["bc_chat_id"], data["bc_message_id"], reply_markup=btn_markup)
                sent += 1
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after + 1)
            except TelegramForbiddenError:
                blocked += 1
                await db.set_user_blocked(uid, True)
            except Exception:
                errors += 1
            await asyncio.sleep(0.05)

        await status_msg.edit_text(
            f"✅ <b>Рассылка завершена!</b>\nДоставлено: <b>{sent}</b> | Блок: <b>{blocked}</b> | Ошибок: <b>{errors}</b>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")]]
            ),
        )

    # ==========================================
    # ОТВЕТ ПОЛЬЗОВАТЕЛЮ
    # ==========================================

    @router.callback_query(F.data.startswith("adm:reply:"))
    async def cb_reply_user(call: CallbackQuery, state: FSMContext) -> None:
        uid = int((call.data or "").split(":")[-1])
        await call.answer()
        await state.set_state(AdminStates.reply_user)
        await state.update_data(reply_uid=uid)
        if call.message:
            await call.message.answer(
                f"↩️ Отправьте ответ пользователю <code>{uid}</code>:",
                parse_mode="HTML",
                reply_markup=build_cancel_kb("adm:menu"),
            )

    @router.message(AdminStates.reply_user)
    async def process_reply_user(message: Message, state: FSMContext, bot: Bot) -> None:
        data = await state.get_data()
        uid = data.get("reply_uid")
        await state.clear()
        if not uid:
            return
        try:
            await bot.send_message(uid, "💬 <b>Ответ от поддержки:</b>", parse_mode="HTML")
            await message.copy_to(uid)
            await message.answer("✅ Ответ доставлен!")
        except Exception as exc:
            await message.answer(f"⚠️ Не удалось доставить: {exc}")

    # ==========================================
    # SUBHELP API v1 (АВТОАКТИВАЦИИ И ОЧЕРЕДЬ CDK)
    # ==========================================

    async def show_subhelp_screen(event: Message | CallbackQuery) -> None:
        s = await db.get_all_settings()
        has_key = bool(s.get("subhelp_api_key", "").strip())
        guide_url = s.get("subhelp_profile_guide_url", "https://pay.google.com").strip()
        queued = await db.count_queued_activation_jobs()

        text = (
            "⚡ <b>SubHelp Customer API v1 (Автоактивации)</b>\n\n"
            f"• <b>API Key:</b> {'✅ задан' if has_key else '❌ не задан'}\n"
            f"• <b>Очередь без CDK:</b> <b>{queued}</b>\n"
            f"• <b>Гайд по профилю:</b> <code>{html.escape(guide_url or 'не задан')}</code>\n\n"
            "<i>💡 Как работать:\n"
            "1. Вставь персональный Bearer-ключ от subhelp.pro/api и нажми «🧪 Проверить SubHelp API».\n"
            "2. В «📚 Товары и склад» открой черновик «Google AI Pro · 3 мес. (авто)», добавь обложку и опубликуй.\n"
            "3. Если загрузишь CDK-коды на склад — бот активирует заказы 100% сам; если склад пуст — заказы попадут в «⏳ Очередь активаций» и прилетит алерт с кнопкой вставки 1 кода.</i>"
        )
        await render_screen(event, text, build_admin_subhelp_kb(s, queued_count=queued))

    @router.callback_query(F.data == "adm:subhelp_menu")
    async def cb_subhelp_menu(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_subhelp_screen(call)

    @router.callback_query(F.data == "adm:subhelp_test")
    async def cb_subhelp_test(call: CallbackQuery) -> None:
        api_key = (await db.get_setting("subhelp_api_key")).strip()
        if not api_key:
            await call.answer("Сначала укажите SubHelp API Key!", show_alert=True)
            return
        await call.answer("Проверяю SubHelp API...")
        client = SubHelpClient(api_key)
        res = await client.get_products()
        if res.get("ok") and res.get("data"):
            prods_raw = res["data"].get("products") if isinstance(res["data"], dict) else []
            names: list[str] = []
            if isinstance(prods_raw, list):
                for p in prods_raw:
                    if isinstance(p, dict):
                        names.append(str(p.get("product") or p.get("id") or p))
                    else:
                        names.append(str(p))
            prod_str = ", ".join(f"<code>{html.escape(n)}</code>" for n in names) or "—"
            msg = (
                "✅ <b>SubHelp API успешно подключён!</b>\n\n"
                f"Разрешённые продукты: {prod_str}\n"
                f"Request ID: <code>{html.escape(res.get('request_id') or '—')}</code>"
            )
        else:
            err = res.get("error") or {}
            msg = (
                "❌ <b>Ошибка проверки SubHelp API</b>\n\n"
                f"HTTP: <code>{res.get('http_status')}</code>\n"
                f"Код: <code>{html.escape(str(err.get('code') or 'unknown'))}</code>\n"
                f"Сообщение: {html.escape(str(err.get('message') or '—')[:300])}"
            )
        if call.message:
            await call.message.answer(msg, parse_mode="HTML")

    @router.callback_query(F.data == "adm:act_queue")
    async def cb_act_queue(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        queued = await db.get_queued_activation_jobs(limit=20)
        if not queued:
            await render_screen(
                call,
                "⏳ <b>Очередь активаций пуста!</b>\n\nВсе оплаченные заказы уже отправлены в работу или выполнены.",
                InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="⬅️ К SubHelp API", callback_data="adm:subhelp_menu")]]
                ),
            )
            return

        rows: list[list[InlineKeyboardButton]] = []
        lines = [f"⏳ <b>Ожидают CDK-код ({len(queued)}):</b>\n"]
        for j in queued:
            jid = int(j["id"])
            jcode = html.escape(str(j.get("job_code") or f"ORD-{jid}"))
            em = html.escape(str(j.get("account_email") or "—"))
            amt = fmt_usd(int(j.get("refund_cents") or 500))
            lines.append(f"• <code>{jcode}</code> — <code>{em}</code> ({amt})")
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🔑 SubHelp · {jcode}",
                        callback_data=f"adm:act_cdk:{jid}",
                        style=ButtonStyle.SUCCESS,
                    ),
                    InlineKeyboardButton(
                        text="🔑 Лачуга",
                        callback_data=f"adm:act_cdk_ai:{jid}",
                        style=ButtonStyle.PRIMARY,
                    ),
                    InlineKeyboardButton(
                        text="✅ Ручн.",
                        callback_data=f"adm:act_manual_ok:{jid}",
                    ),
                    InlineKeyboardButton(
                        text="🔄 Данные",
                        callback_data=f"adm:act_reenter:{jid}",
                    ),
                    InlineKeyboardButton(
                        text="↩️",
                        callback_data=f"adm:act_refund_ask:{jid}",
                        style=ButtonStyle.DANGER,
                    ),
                ]
            )
        rows.append([InlineKeyboardButton(text="⬅️ К SubHelp API", callback_data="adm:subhelp_menu")])
        await render_screen(
            call,
            "\n".join(lines),
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    async def _start_paste_cdk(
        call: CallbackQuery, state: FSMContext, provider: str
    ) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        job_id = int(raw_id)
        job = await db.get_activation_job(job_id)
        if not job or job.get("status") != "queued":
            await call.answer("Эта заявка уже не в очереди!", show_alert=True)
            return
        await call.answer()
        await state.set_state(AdminStates.paste_job_cdk)
        await state.update_data(paste_cdk_job_id=job_id, paste_cdk_provider=provider)
        if provider == "activateit":
            hint = "Отправьте купленный CDK-код от <code>lachuga.shop</code> / <code>redeem.activateit.online</code>:"
            prov_label = "ActivateIt (Лачуга)"
        else:
            hint = "Отправьте купленный CDK-код из <code>@substore_ai</code> (например <code>SSOP-...</code> или <code>G3M-...</code>):"
            prov_label = "SubHelp"
        await render_screen(
            call,
            f"🔑 <b>Вставка CDK-кода ({prov_label}) для <code>{html.escape(job['job_code'])}</code></b>\n\n"
            f"Товар: <b>{html.escape(job.get('item_title') or 'Google AI Pro')}</b>\n"
            f"Аккаунт: <code>{html.escape(job['account_email'])}</code>\n\n"
            f"{hint}",
            build_cancel_kb("adm:act_queue"),
        )

    @router.callback_query(F.data.startswith("adm:act_cdk:"))
    async def cb_act_cdk_start(call: CallbackQuery, state: FSMContext) -> None:
        await _start_paste_cdk(call, state, "subhelp")

    @router.callback_query(F.data.startswith("adm:act_cdk_ai:"))
    async def cb_act_cdk_ai_start(call: CallbackQuery, state: FSMContext) -> None:
        await _start_paste_cdk(call, state, "activateit")

    @router.callback_query(F.data.startswith("adm:act_manual_ok:"))
    async def cb_act_manual_ok(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        job_id = int(raw_id)
        job = await db.get_activation_job(job_id)
        if not job or job.get("status") != "queued":
            await call.answer("Эта заявка уже не в очереди!", show_alert=True)
            return
        await db.update_activation_job(job_id, provider="manual")
        await handle_completed_job(bot, db, config, job)
        await call.answer("✅ Заявка закрыта как выполненная вручную!", show_alert=True)
        try:
            await call.message.edit_text(
                f"✅ <b>Заявка <code>{html.escape(job['job_code'])}</code> выполнена вручную!</b>\n"
                f"Аккаунт: <code>{html.escape(job['account_email'])}</code>\n"
                f"Клиент уведомлён, временные данные удалены.",
                parse_mode="HTML",
            )
        except Exception:
            pass

    @router.message(AdminStates.paste_job_cdk)
    async def process_paste_job_cdk(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        cdk = (message.text or "").strip()
        # Если вставили полную ссылку вида https://subhelp.pro/gemini=G3M-..., берём сам код после '='
        if cdk.startswith(("http://", "https://")) and "=" in cdk:
            cdk = cdk.rsplit("=", 1)[-1].strip()
        try:
            await message.delete()
        except Exception:
            pass
        if not cdk or len(cdk) < 6:
            await message.answer("❌ Код слишком короткий. Отправьте корректный CDK-код:")
            return
        data = await state.get_data()
        job_id = int(data.get("paste_cdk_job_id") or 0)
        provider = str(data.get("paste_cdk_provider") or "subhelp").strip().lower()
        await state.clear()

        attached = await db.attach_cdk_to_job(job_id, cdk, provider=provider)
        if not attached:
            await message.answer("⚠️ Заявка уже не в очереди (возможно, уже запущена).")
            return

        prov_name = "ActivateIt API" if provider == "activateit" else "SubHelp API"
        status_msg = await message.answer(
            f"⏳ Запускаю {prov_name} для <code>{html.escape(attached['job_code'])}</code>...",
            parse_mode="HTML",
        )
        if provider == "activateit":
            ok, st = await submit_job_to_activateit(bot, db, config, job_id)
        else:
            ok, st = await submit_job_to_subhelp(bot, db, config, job_id)
        if ok:
            await status_msg.edit_text(
                f"✅ Заявка <code>{html.escape(attached['job_code'])}</code> принята {prov_name} (статус: <b>{html.escape(st)}</b>)!\n"
                "Дальше бот отслеживает её автоматически.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="⏳ К очереди", callback_data="adm:act_queue")]]
                ),
            )
        else:
            await status_msg.edit_text(
                f"⚠️ Запуск <code>{html.escape(attached['job_code'])}</code> ({prov_name}) вернул: <code>{html.escape(st)}</code>.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="⏳ К очереди", callback_data="adm:act_queue")]]
                ),
            )

    @router.callback_query(F.data.startswith("adm:act_refund_ask:"))
    async def cb_act_refund_ask(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        job_id = int(raw_id)
        job = await db.get_activation_job(job_id)
        if not job or job.get("refunded"):
            await call.answer("Заявка уже закрыта или возврат выполнен", show_alert=True)
            return
        await call.answer()
        amt = fmt_usd(int(job.get("refund_cents") or 500))
        await render_screen(
            call,
            f"⚠️ <b>Отменить <code>{html.escape(job['job_code'])}</code> и вернуть {amt} на баланс пользователя?</b>\n\n"
            f"Аккаунт: <code>{html.escape(job['account_email'])}</code>",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"✅ Да, вернуть {amt}",
                            callback_data=f"adm:act_refund_ok:{job_id}",
                            style=ButtonStyle.DANGER,
                        ),
                        InlineKeyboardButton(
                            text="✖️ Отмена",
                            callback_data="adm:act_queue",
                        ),
                    ]
                ]
            ),
        )

    @router.callback_query(F.data.startswith("adm:act_reenter:"))
    async def cb_act_reenter(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        job_id = int(raw_id)
        job = await db.get_activation_job(job_id)
        if not job or job.get("status") != "queued":
            await call.answer("Эта заявка уже не в очереди!", show_alert=True)
            return
        res = await request_client_reenter_creds(bot, db, config, job)
        if not res:
            await call.answer("Не удалось запросить повторный ввод", show_alert=True)
            return
        await call.answer("🔄 Запрос на повторный ввод отправлен клиенту!", show_alert=True)
        try:
            await call.message.edit_text(
                f"🔄 <b>Запрошены новые данные у клиента по <code>{html.escape(job['job_code'])}</code></b>\n"
                f"Аккаунт: <code>{html.escape(job['account_email'])}</code>\n"
                f"Оплата сохранена, старые данные удалены. Клиенту отправлена кнопка «Ввести данные заново».",
                parse_mode="HTML",
            )
        except Exception:
            pass

    @router.callback_query(F.data.startswith("adm:act_refund_ok:"))
    async def cb_act_refund_ok(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        job_id = int(raw_id)
        job = await db.get_activation_job(job_id)
        if not job or job.get("refunded"):
            await call.answer("Возврат уже выполнен ранее", show_alert=True)
            return
        await call.answer("Возвращаю средства на баланс...")
        await handle_admin_refund_job(
            bot,
            db,
            config,
            job,
            reason_code="temporarily_unavailable",
            reason_message="Refunded by admin",
        )
        await show_subhelp_screen(call)

    # ==========================================
    # РУЧНАЯ ВЫДАЧА ЗАКАЗОВ (ПОД ЗАКАЗ — manual_order)
    # ==========================================

    async def show_manual_orders_queue(event: Message | CallbackQuery) -> None:
        orders = await db.get_manual_fulfill_orders(limit=25)
        if not orders:
            await render_screen(
                event,
                "📩 <b>Очередь ручной выдачи пуста!</b>\n\nВсе оплаченные заказы уже выданы покупателям. ✅",
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:mord_queue")],
                        [InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")],
                    ]
                ),
            )
            return

        rows: list[list[InlineKeyboardButton]] = []
        lines = [f"📩 <b>Ожидают ручной выдачи ({len(orders)}):</b>\n"]
        for o in orders:
            oid = int(o["id"])
            code = html.escape(str(o.get("order_code") or oid))
            title = html.escape(str(o.get("item_title") or "Товар"))
            qty = max(1, int(o.get("quantity") or 1))
            uname = f"@{o['username']}" if o.get("username") else f"ID {o['user_id']}"
            amt_s = (
                fmt_usd(int(o["amount"]))
                if o.get("currency") == "USD_CENTS"
                else f"{o.get('amount')} {o.get('currency', '')}"
            )
            lines.append(f"• <code>#{code}</code> — <b>{title}</b> (×{qty}, {amt_s}) · {html.escape(uname)}")
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"📩 Выдать #{code} ({str(o.get('item_title') or '')[:18]})",
                        callback_data=f"adm:mord_deliver:{oid}",
                        style=ButtonStyle.SUCCESS,
                    ),
                    InlineKeyboardButton(
                        text="↩️ Возврат",
                        callback_data=f"adm:mord_refund_ask:{oid}",
                        style=ButtonStyle.DANGER,
                    ),
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:mord_queue"),
                InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu"),
            ]
        )
        await render_screen(
            event,
            "\n".join(lines),
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data == "adm:mord_queue")
    async def cb_mord_queue(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await call.answer()
        await show_manual_orders_queue(call)

    @router.callback_query(F.data.startswith("adm:mord_deliver:"))
    async def cb_mord_deliver_start(call: CallbackQuery, state: FSMContext) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        order_id = int(raw_id)
        order = await db.get_order(order_id)
        if not order or order.get("status") != "paid" or (order.get("delivered_payload") or "").strip():
            await call.answer("Этот заказ уже выдан или отменён!", show_alert=True)
            return

        await call.answer()
        await state.set_state(AdminStates.deliver_manual_order)
        await state.update_data(mord_id=order_id)
        code = html.escape(str(order.get("order_code") or order_id))
        uname = f"@{order['username']}" if order.get("username") else f"ID {order['user_id']}"
        await render_screen(
            call,
            f"📩 <b>Выдача заказа <code>#{code}</code></b>\n\n"
            f"• <b>Товар:</b> <b>{html.escape(order['item_title'])}</b> (×{order.get('quantity', 1)})\n"
            f"• <b>Покупатель:</b> <b>{html.escape(order.get('full_name') or '')}</b> ({html.escape(uname)})\n\n"
            "Отправьте данные товара (аккаунт, код + ссылку или инструкцию) одним сообщением — "
            "бот сразу передаст их покупателю и сохранит в его заказе:",
            build_cancel_kb("adm:mord_queue"),
        )

    @router.message(AdminStates.deliver_manual_order)
    async def process_deliver_manual_order(
        message: Message, state: FSMContext, bot: Bot
    ) -> None:
        raw_payload = (message.text or message.caption or "").strip()
        if not raw_payload:
            await message.answer("Отправьте текстовые данные товара (аккаунт / код / ссылку).")
            return

        data = await state.get_data()
        order_id = int(data.get("mord_id") or 0)
        await state.clear()
        if not order_id or not message.from_user:
            return

        fulfilled = await db.fulfill_manual_order(order_id, raw_payload, message.from_user.id)
        if not fulfilled:
            await message.answer(
                "⚠️ Этот заказ уже был выдан или отменён ранее.",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="📩 К очереди выдачи", callback_data="adm:mord_queue")]]
                ),
            )
            return

        item = await db.get_item(int(fulfilled["item_id"])) if fulfilled.get("item_id") else None
        settings = await db.get_all_settings()
        use_ce = settings.get("use_custom_emoji", "1") == "1"
        code = str(fulfilled.get("order_code") or order_id)
        lines = [ln for ln in raw_payload.splitlines() if ln.strip()]

        try:
            if item:
                await deliver_item_content(
                    bot,
                    int(fulfilled["user_id"]),
                    item,
                    order_code=code,
                    delivered_keys=lines,
                    payment_kind="manual_fulfill",
                    use_ce=use_ce,
                    order_id=order_id,
                    quantity=int(fulfilled.get("quantity") or 1),
                )
            else:
                await bot.send_message(
                    int(fulfilled["user_id"]),
                    f"✅ <b>Ваш заказ <code>#{html.escape(code)}</code> выдан!</b>\n\n"
                    f"<code>{html.escape(raw_payload)}</code>",
                    parse_mode="HTML",
                )
            await message.answer(
                f"✅ <b>Заказ <code>#{html.escape(code)}</code> успешно выдан покупателю!</b>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="📩 К очереди выдачи", callback_data="adm:mord_queue")],
                        [InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")],
                    ]
                ),
            )
        except Exception as exc:
            await message.answer(
                f"⚠️ Данные сохранены в заказе <code>#{html.escape(code)}</code>, но не удалось отправить в ЛС покупателю: <code>{html.escape(str(exc))}</code>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="📩 К очереди выдачи", callback_data="adm:mord_queue")]]
                ),
            )

    async def _calc_manual_order_refund(order: dict[str, Any]) -> tuple[int, int, str]:
        """Возвращает (refund_usd_cents, refund_bonus_stars, human_label)."""
        currency = str(order.get("currency") or "")
        amount = int(order.get("amount") or 0)
        if currency == "BONUS":
            return 0, max(0, amount), f"{amount} бонусных звёзд"
        if currency == "USD_CENTS" and amount > 0:
            return amount, 0, f"{fmt_usd(amount)} на баланс"
        item = await db.get_item(int(order["item_id"])) if order.get("item_id") else None
        qty = max(1, int(order.get("quantity") or 1))
        if item and int(item.get("price_usd_cents") or 0) > 0:
            cents = int(item["price_usd_cents"]) * qty
            return cents, 0, f"{fmt_usd(cents)} на баланс"
        settings = await db.get_all_settings()
        if currency == "XTR":
            rate = max(1, int(settings.get("stars_per_usd", "77") or "77"))
            cents = max(1, round((amount / rate) * 100))
            return cents, 0, f"{fmt_usd(cents)} на баланс"
        if currency == "RUB":
            rate = max(1, int(settings.get("rub_per_usd", "95") or "95"))
            cents = max(1, round((amount / rate) * 100))
            return cents, 0, f"{fmt_usd(cents)} на баланс"
        return 0, 0, "$0"

    @router.callback_query(F.data.startswith("adm:mord_refund_ask:"))
    async def cb_mord_refund_ask(call: CallbackQuery) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        order_id = int(raw_id)
        order = await db.get_order(order_id)
        if not order or order.get("status") != "paid" or (order.get("delivered_payload") or "").strip():
            await call.answer("Этот заказ уже выдан или отменён", show_alert=True)
            return
        await call.answer()
        _, _, ref_label = await _calc_manual_order_refund(order)
        code = html.escape(str(order.get("order_code") or order_id))
        await render_screen(
            call,
            f"⚠️ <b>Отменить заказ <code>#{code}</code> и вернуть {html.escape(ref_label)}?</b>\n\n"
            f"Товар: <b>{html.escape(order['item_title'])}</b> (×{order.get('quantity', 1)})\n"
            f"Покупатель: <b>{html.escape(order.get('full_name') or '')}</b> (<code>{order['user_id']}</code>)",
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"✅ Да, вернуть ({ref_label})"[:64],
                            callback_data=f"adm:mord_refund_ok:{order_id}",
                            style=ButtonStyle.DANGER,
                        )
                    ],
                    [InlineKeyboardButton(text="✖️ Отмена", callback_data="adm:mord_queue")],
                ]
            ),
        )

    @router.callback_query(F.data.startswith("adm:mord_refund_ok:"))
    async def cb_mord_refund_ok(call: CallbackQuery, bot: Bot) -> None:
        raw_id = (call.data or "").split(":")[-1]
        if not raw_id.isdigit():
            await call.answer()
            return
        order_id = int(raw_id)
        order = await db.get_order(order_id)
        if not order or order.get("status") != "paid" or (order.get("delivered_payload") or "").strip():
            await call.answer("Заказ уже обработан", show_alert=True)
            return

        ref_cents, ref_bonus, ref_label = await _calc_manual_order_refund(order)
        refunded = await db.refund_manual_order(
            order_id,
            call.from_user.id,
            refund_usd_cents=ref_cents,
            refund_bonus_stars=ref_bonus,
        )
        if not refunded:
            await call.answer("Заказ уже был обработан ранее", show_alert=True)
            return

        await call.answer(f"↩️ Возвращено: {ref_label}")
        code = html.escape(str(order.get("order_code") or order_id))
        try:
            await bot.send_message(
                int(order["user_id"]),
                f"↩️ <b>Заказ <code>#{code}</code> ({html.escape(order['item_title'])}) отменён.</b>\n\n"
                f"Средства возвращены: <b>{html.escape(ref_label)}</b>.\n"
                "Вы можете оформить другой товар или написать в «💬 Поддержка».",
                parse_mode="HTML",
            )
        except Exception:
            pass
        await show_manual_orders_queue(call)

    # ==========================================
    # ЛОГИ ПОКУПОК (ИСТОРИЯ ЗАКАЗОВ ДЛЯ АДМИНА)
    # ==========================================

    def _format_order_amount_short(order: dict[str, Any]) -> str:
        cur = str(order.get("currency") or "")
        amt = int(order.get("amount") or 0)
        if cur == "USD_CENTS":
            return fmt_usd(amt)
        if cur == "XTR":
            return f"⭐️ {amt}"
        if cur == "BONUS":
            return f"🎁 {amt} бон."
        if cur == "RUB":
            return f"{amt} ₽"
        return f"{amt} {cur}".strip()

    async def show_purchase_logs(
        event: Message | CallbackQuery,
        status_filter: str = "all",
        page: int = 0,
    ) -> None:
        valid_filters = ("all", "paid", "pending", "refunded")
        flt = status_filter if status_filter in valid_filters else "all"
        per_page = 8
        page = max(0, int(page))

        orders, total = await db.get_orders_log(
            status_filter=flt, limit=per_page, offset=page * per_page
        )
        total_pages = max(1, (total + per_page - 1) // per_page)
        if page >= total_pages:
            page = total_pages - 1
            orders, total = await db.get_orders_log(
                status_filter=flt, limit=per_page, offset=page * per_page
            )

        summary = await db.get_purchase_log_summary()
        rev_parts: list[str] = []
        if summary["paid_usd_cents"] > 0:
            rev_parts.append(fmt_usd(summary["paid_usd_cents"]))
        if summary["paid_stars"] > 0:
            rev_parts.append(f"⭐️ {summary['paid_stars']}")
        if summary["paid_rub"] > 0:
            rev_parts.append(f"{summary['paid_rub']} ₽")
        if summary["paid_bonus"] > 0:
            rev_parts.append(f"🎁 {summary['paid_bonus']} бон.")
        rev_str = " · ".join(rev_parts) if rev_parts else "$0"

        st_icons = {
            "paid": "✅",
            "pending": "⏳",
            "refunded": "↩️",
            "rejected": "❌",
            "cancelled": "🚫",
        }
        method_labels = {
            "stars": "Stars",
            "cryptobot": "CryptoBot",
            "crystalpay": "СБП (CrystalPay)",
            "binance_uid": "Binance UID",
            "bep20": "BEP20",
            "trc20": "TRC20",
            "balance": "Баланс",
            "bonus": "Бонусы",
            "manual": "СБП/Карта",
        }

        lines = [
            f"📜 <b>Логи покупок</b> (стр. {page + 1}/{total_pages} · всего: {total})",
            f"💰 Оплачено товаров: <b>{summary['paid_items_count']}</b> ({rev_str})",
        ]
        if summary["topups_usd_cents"] > 0:
            lines.append(
                f"💳 Пополнений баланса: <b>{fmt_usd(summary['topups_usd_cents'])}</b>"
            )
        lines.append("")

        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text=("• Все" if flt == "all" else "Все"),
                    callback_data="adm:plogs:all:0",
                    style=ButtonStyle.PRIMARY if flt == "all" else None,
                ),
                InlineKeyboardButton(
                    text=("• ✅ Оплач." if flt == "paid" else "✅ Оплач."),
                    callback_data="adm:plogs:paid:0",
                    style=ButtonStyle.SUCCESS if flt == "paid" else None,
                ),
                InlineKeyboardButton(
                    text=("• ⏳ Ожид." if flt == "pending" else "⏳ Ожид."),
                    callback_data="adm:plogs:pending:0",
                    style=ButtonStyle.PRIMARY if flt == "pending" else None,
                ),
                InlineKeyboardButton(
                    text=("• ↩️ Отм." if flt == "refunded" else "↩️ Отм."),
                    callback_data="adm:plogs:refunded:0",
                    style=ButtonStyle.DANGER if flt == "refunded" else None,
                ),
            ]
        ]

        if not orders:
            lines.append("<i>Заказов по выбранному фильтру пока нет.</i>")
        else:
            for o in orders:
                oid = int(o["id"])
                code = str(o.get("order_code") or oid)
                st = str(o.get("status") or "")
                ic = st_icons.get(st, "•")
                dt_str = (
                    o["created_at"].strftime("%d.%m %H:%M")
                    if o.get("created_at")
                    else "—"
                )
                title = html.escape(str(o.get("item_title") or "Заказ"))
                qty = max(1, int(o.get("quantity") or 1))
                qty_s = f" ×{qty}" if o.get("order_type") == "item" and qty > 1 else ""
                amt_s = _format_order_amount_short(o)
                m_lbl = method_labels.get(
                    str(o.get("payment_method") or ""),
                    str(o.get("payment_method") or "").upper(),
                )
                uname = (
                    f"@{html.escape(o['username'])}"
                    if o.get("username")
                    else f"ID <code>{o['user_id']}</code>"
                )
                lines.append(
                    f"{ic} <code>{dt_str}</code> · <code>#{html.escape(code)}</code> · "
                    f"<b>{title}</b>{qty_s}\n"
                    f"   └ {amt_s} ({m_lbl}) · {uname}"
                )
                btn_title = f"{ic} #{code} · {str(o.get('item_title') or 'Заказ')[:22]} ({amt_s})"
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=btn_title[:64],
                            callback_data=f"adm:plog_view:{oid}:{flt}:{page}",
                        )
                    ]
                )

        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️ Назад", callback_data=f"adm:plogs:{flt}:{page - 1}"
                )
            )
        nav_row.append(
            InlineKeyboardButton(
                text="🔄 Обновить", callback_data=f"adm:plogs:{flt}:{page}"
            )
        )
        if page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text="Вперёд ➡️", callback_data=f"adm:plogs:{flt}:{page + 1}"
                )
            )
        rows.append(nav_row)
        rows.append([InlineKeyboardButton(text="⬅️ В админку", callback_data="adm:menu")])

        await render_screen(
            event,
            "\n".join(lines)[:4096],
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data.startswith("adm:plogs:"))
    async def cb_purchase_logs(call: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        parts = (call.data or "").split(":")
        flt = parts[2] if len(parts) >= 3 else "all"
        page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        await call.answer()
        await show_purchase_logs(call, status_filter=flt, page=page)

    @router.callback_query(F.data.startswith("adm:plog_view:"))
    async def cb_purchase_log_view(call: CallbackQuery) -> None:
        parts = (call.data or "").split(":")
        if len(parts) < 3 or not parts[2].isdigit():
            await call.answer()
            return
        order_id = int(parts[2])
        flt = parts[3] if len(parts) >= 4 else "all"
        page = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 0

        order = await db.get_order(order_id)
        if not order:
            await call.answer("Заказ не найден", show_alert=True)
            return
        await call.answer()

        code = html.escape(str(order.get("order_code") or order_id))
        created_s = (
            order["created_at"].strftime("%d.%m.%Y %H:%M UTC")
            if order.get("created_at")
            else "—"
        )
        updated_s = (
            order["updated_at"].strftime("%d.%m.%Y %H:%M UTC")
            if order.get("updated_at")
            else "—"
        )
        uname = f"@{order['username']}" if order.get("username") else "без @username"
        amt_s = _format_order_amount_short(order)
        item = await db.get_item(int(order["item_id"])) if order.get("item_id") else None
        is_pending_manual = (
            bool(item)
            and item.get("stock_mode") == "manual_order"
            and order.get("status") == "paid"
            and not (order.get("delivered_payload") or "").strip()
        )

        lines = [
            f"📄 <b>Детали заказа <code>#{code}</code></b> (ID: {order_id})",
            "",
            f"• <b>Статус:</b> <code>{html.escape(str(order.get('status') or ''))}</code>",
            f"• <b>Тип:</b> {'Пополнение баланса' if order.get('order_type') == 'topup' else 'Покупка товара'}",
            f"• <b>Позиция:</b> <b>{html.escape(str(order.get('item_title') or '—'))}</b> (×{order.get('quantity', 1)})",
            f"• <b>Оплата:</b> {html.escape(str(order.get('payment_method') or '').upper())} — <b>{html.escape(amt_s)}</b>",
            f"• <b>Покупатель:</b> <b>{html.escape(str(order.get('full_name') or ''))}</b> ({html.escape(uname)}, <code>{order['user_id']}</code>)",
            f"• <b>Создан:</b> <code>{created_s}</code>",
            f"• <b>Обновлён:</b> <code>{updated_s}</code>",
        ]
        if order.get("external_invoice_id"):
            lines.append(
                f"• <b>Tx / Invoice ID:</b> <code>{html.escape(str(order['external_invoice_id'])[:80])}</code>"
            )
        if order.get("receipt_note"):
            lines.append(
                f"• <b>Примечание:</b> <i>{html.escape(str(order['receipt_note'])[:250])}</i>"
            )

        payload = (order.get("delivered_payload") or "").strip()
        if payload:
            preview = payload if len(payload) <= 500 else payload[:500] + "…"
            lines.append("")
            lines.append(f"📦 <b>Выданные данные:</b>\n<code>{html.escape(preview)}</code>")
        elif is_pending_manual:
            lines.append("")
            lines.append("⏳ <b>Ожидает ручной выдачи администратором!</b>")

        # Если это заказ на автоактивацию SubHelp — показываем статусы задач
        act_jobs = await db.get_activation_jobs_by_order(order_id)
        if act_jobs:
            lines.append("")
            lines.append("⚡ <b>Автоактивации SubHelp:</b>")
            for j in act_jobs[:10]:
                j_st = html.escape(str(j.get("status") or ""))
                j_em = html.escape(str(j.get("account_email") or "—"))
                j_code = html.escape(str(j.get("job_code") or f"#{j['id']}"))
                reason = f" ({html.escape(str(j['reason_code']))})" if j.get("reason_code") else ""
                lines.append(f"  • <code>{j_code}</code> · <code>{j_em}</code> → <b>{j_st}</b>{reason}")

        kb_rows: list[list[InlineKeyboardButton]] = []
        if is_pending_manual:
            kb_rows.append(
                [
                    InlineKeyboardButton(
                        text="📩 Выдать товар",
                        callback_data=f"adm:mord_deliver:{order_id}",
                        style=ButtonStyle.SUCCESS,
                    ),
                    InlineKeyboardButton(
                        text="↩️ Возврат",
                        callback_data=f"adm:mord_refund_ask:{order_id}",
                        style=ButtonStyle.DANGER,
                    ),
                ]
            )
        kb_rows.append(
            [
                InlineKeyboardButton(
                    text="💬 Написать покупателю",
                    callback_data=f"adm:reply:{order['user_id']}",
                    style=ButtonStyle.PRIMARY,
                )
            ]
        )
        kb_rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️ К логам покупок",
                    callback_data=f"adm:plogs:{flt}:{page}",
                ),
                InlineKeyboardButton(text="⚙️ Админка", callback_data="adm:menu"),
            ]
        )
        await render_screen(
            call,
            "\n".join(lines)[:4096],
            InlineKeyboardMarkup(inline_keyboard=kb_rows),
        )

    return router
