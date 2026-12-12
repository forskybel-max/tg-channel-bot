import asyncio
import html
import logging
from datetime import datetime, timezone
from typing import Any

from aiogram import Bot
from aiogram.enums import ButtonStyle
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import Config
from app.database import Database
from app.emojis import ce, fmt_usd, strip_custom_emoji_from_markup
from app.services.activateit_client import (
    ACTIVATEIT_FAILED_STATES,
    ACTIVATEIT_SUCCESS_STATES,
    ActivateItClient,
    build_activateit_account_payload,
    describe_activateit_reason,
)
from app.services.subhelp_client import (
    SubHelpClient,
    build_gemini_account_payload,
    decrypt_creds,
    describe_subhelp_reason,
    mask_cdk,
)

logger = logging.getLogger(__name__)

# Повторы на эти коды означают проблему с самим CDK (не с аккаунтом клиента)
_CDK_SIDE_ERROR_CODES = {
    "invalid_code",
    "code_unavailable",
    "code_activation_conflict",
    "product_not_allowed",
    "unauthorized",
    "api_not_configured",
}


def format_elapsed_ru(created_at: datetime | None) -> str:
    if not created_at:
        return "0 с"
    now = datetime.now(timezone.utc)
    dt = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
    total_sec = max(0, int((now - dt).total_seconds()))
    if total_sec < 60:
        return f"{total_sec} с"
    mins = total_sec // 60
    if mins < 60:
        return f"{mins} мин"
    hours = mins // 60
    rem_mins = mins % 60
    return f"{hours} ч {rem_mins} мин" if rem_mins else f"{hours} ч"


def render_activation_card(
    job: dict[str, Any],
    *,
    profile_guide_url: str = "https://pay.google.com",
    use_ce: bool = True,
) -> tuple[str, InlineKeyboardMarkup]:
    """
    Формирует живую карточку статуса заказа (Скрины 2, 3, 4):
    - queued / submitting / processing / review -> прогресс-бар + этапы + кнопки Обновить | Меню
    - completed -> успешная активация
    - failed / action_required -> причина, решение, +$5.00 возврат на баланс + кнопки
    """
    status = str(job.get("status") or "queued")
    job_code = html.escape(str(job.get("job_code") or f"ORD-{job.get('id', '')}"))
    item_title = html.escape(str(job.get("item_title") or "Google AI Pro · 3 мес. (авто)"))
    email = html.escape(str(job.get("account_email") or "—"))
    elapsed = format_elapsed_ru(job.get("created_at"))
    amount_str = fmt_usd(int(job.get("refund_cents") or 500))
    job_id = int(job["id"])
    item_id = job.get("item_id")

    if status == "completed":
        text = (
            f"{ce('check_box', use_ce)} <b>Заказ <code>{job_code}</code> выполнен!</b>\n"
            f"{item_title}\n\n"
            f"<blockquote>"
            f"Аккаунт <code>{email}</code>\n"
            f"Статус <b>Подписка активирована</b>\n"
            f"Прошло <b>{elapsed}</b>\n"
            f"Сумма <b>{amount_str}</b>"
            f"</blockquote>\n\n"
            f"Подписка уже активна на вашем аккаунте. "
            f"<i>Спасибо, что выбрали нас</i> {ce('party', use_ce)}"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="💬 Поддержка", callback_data="nav:support"),
                    InlineKeyboardButton(text="↩️ Меню", callback_data="nav:home"),
                ]
            ]
        )
        return text, kb

    if status in ("failed", "action_required"):
        if str(job.get("provider") or "subhelp") == "activateit":
            short_reason, solution_html, show_profile_btn = describe_activateit_reason(
                str(job.get("reason_code") or ""),
                str(job.get("reason_code") or ""),
                str(job.get("reason_message") or ""),
            )
        else:
            short_reason, solution_html, show_profile_btn = describe_subhelp_reason(
                str(job.get("reason_code") or ""),
                str(job.get("reason_message") or ""),
            )
        is_refunded = bool(job.get("refunded"))
        order_id = job.get("order_id")
        if is_refunded:
            footer_line = f"{ce('check_box', use_ce)} <b>+{amount_str} вернулись на баланс.</b>"
            status_label = "Не выполнен · Возврат на баланс"
        else:
            footer_line = (
                "💡 <b>Оплата сохранена</b> — исправьте данные и отправьте их заново "
                "(повторно платить не нужно)."
            )
            status_label = "Ошибка активации · Повторите ввод"
        text = (
            f"❌ <b>Заказ <code>{job_code}</code> не выполнен</b>\n"
            f"{item_title}\n\n"
            f"<blockquote>"
            f"Аккаунт <code>{email}</code>\n"
            f"Статус <b>{status_label}</b>\n"
            f"Причина  {html.escape(short_reason)}\n"
            f"Прошло  <b>{elapsed}</b>"
            f"</blockquote>\n\n"
            f"<b>Решение:</b> {solution_html}\n\n"
            f"{footer_line}"
        )
        rows: list[list[InlineKeyboardButton]] = []
        if not is_refunded and order_id:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🔑 Ввести данные заново",
                        callback_data=f"act:enter:{int(order_id)}",
                        style=ButtonStyle.SUCCESS,
                    )
                ]
            )
        guide_row: list[InlineKeyboardButton] = [
            InlineKeyboardButton(
                text="📖 Инструкция 2FA",
                url="https://telegra.ph/Instrukciya-Google-AI-Pro-NeuroAdmin-12-11-2",
            )
        ]
        if show_profile_btn and profile_guide_url:
            guide_row.append(
                InlineKeyboardButton(
                    text="📜 Как удалить профиль",
                    url=profile_guide_url,
                )
            )
        rows.append(guide_row)
        bottom_row: list[InlineKeyboardButton] = []
        if is_refunded and item_id:
            bottom_row.append(
                InlineKeyboardButton(
                    text="⌛️ Попробовать снова",
                    callback_data=f"item:view:{int(item_id)}",
                )
            )
        else:
            bottom_row.append(
                InlineKeyboardButton(text="💬 Поддержка", callback_data="nav:support")
            )
        bottom_row.append(InlineKeyboardButton(text="↩️ Меню", callback_data="nav:home"))
        rows.append(bottom_row)
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    # Активные состояния: queued / submitting / processing / review (Скрин 4)
    if status == "queued":
        header_stage = "Очередь · Ожидание слота"
        bar = "▪ ▫ ▫ ▫ ▫"
        stage_idx = 0
        status_short = "В очереди"
        note = (
            "Заказ принят и ожидает свободный слот активации. "
            "Он отслеживается автоматически — ничего нажимать не нужно."
        )
    elif status == "submitting":
        header_stage = "Запуск активации"
        bar = "▪ ▪ ▫ ▫ ▫"
        stage_idx = 1
        status_short = "Запускаем"
        note = "Передаём заявку в систему автоактивации."
    elif status == "review":
        header_stage = "Финальная проверка"
        bar = "▪ ▪ ▪ ▪ ▫"
        stage_idx = 4
        status_short = "Проверка результата"
        note = (
            "Статус активации уточняется у поставщика. "
            "Мы автоматически сообщим итоговый результат."
        )
    else:
        # processing: плавно двигаем индикатор по прошедшему времени
        created_at = job.get("created_at")
        dt = (
            created_at
            if (created_at and created_at.tzinfo)
            else (created_at.replace(tzinfo=timezone.utc) if created_at else datetime.now(timezone.utc))
        )
        mins_passed = max(0, int((datetime.now(timezone.utc) - dt).total_seconds() // 60))
        if mins_passed < 2:
            stage_idx, bar, header_stage = 1, "▪ ▪ ▫ ▫ ▫", "Вход в Google и проверка 2FA"
        elif mins_passed < 6:
            stage_idx, bar, header_stage = 2, "▪ ▪ ▪ ▫ ▫", "Проверка доступности предложения"
        elif mins_passed < 15:
            stage_idx, bar, header_stage = 3, "▪ ▪ ▪ ▪ ▫", "Настройка платёжного профиля ($0.00)"
        else:
            stage_idx, bar, header_stage = 4, "▪ ▪ ▪ ▪ ▫", "Активация подписки Google AI"
        status_short = "В обработке"
        note = "Заказ в работе и отслеживается автоматически."

    stages = [
        "Очередь · Ожидание слота",
        "Вход в Google и проверка 2FA",
        "Проверка доступности предложения",
        "Настройка платёжного профиля ($0.00)",
        "Активация подписки Google AI",
    ]
    stage_lines: list[str] = []
    for i, label in enumerate(stages):
        if i < stage_idx:
            stage_lines.append(f"✓ {label}")
        elif i == stage_idx:
            stage_lines.append(f"▸ <b>{label}</b>")
        else:
            stage_lines.append(f"◦ {label}")

    text = (
        f"⌛️ <b>Заказ <code>{job_code}</code></b>\n"
        f"{item_title}\n\n"
        f"<blockquote>"
        f"<b>Этапы обработки</b> · {header_stage}\n"
        f"<code>{bar}</code>\n\n"
        + "\n".join(stage_lines)
        + f"\n\n<i>{note}</i>"
        f"</blockquote>\n\n"
        f"<blockquote>"
        f"Аккаунт <code>{email}</code>\n"
        f"Статус <b>{status_short}</b>\n"
        f"Прошло <b>{elapsed}</b>\n"
        f"Сумма <b>{amount_str}</b>"
        f"</blockquote>\n\n"
        f"<i>Обновляется в реальном времени · напишем сразу, как всё будет готово.</i>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⌛️ Обновить", callback_data=f"act:refresh:{job_id}"),
                InlineKeyboardButton(text="↩️ Меню", callback_data="nav:home"),
            ]
        ]
    )
    return text, kb


async def send_or_update_job_card(
    bot: Bot,
    db: Database,
    job: dict[str, Any],
    *,
    force_new_message: bool = False,
) -> None:
    """Обновляет живое сообщение статуса у пользователя (или отправляет новое при финале)."""
    settings = await db.get_all_settings()
    use_ce = settings.get("use_custom_emoji", "1") == "1"
    guide_url = settings.get("subhelp_profile_guide_url", "https://pay.google.com").strip()
    text, kb = render_activation_card(job, profile_guide_url=guide_url, use_ce=use_ce)

    chat_id = int(job.get("status_chat_id") or job["user_id"])
    msg_id = job.get("status_message_id")

    if msg_id and not force_new_message:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=int(msg_id),
                text=text,
                parse_mode="HTML",
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return
        except TelegramBadRequest as exc:
            err_s = str(exc).lower()
            if "message is not modified" in err_s:
                return
            if "custom_emoji" in err_s:
                try:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=int(msg_id),
                        text=text,
                        parse_mode="HTML",
                        reply_markup=strip_custom_emoji_from_markup(kb),
                        disable_web_page_preview=True,
                    )
                    return
                except Exception:
                    pass
        except Exception:
            pass

    # Если редактирование невозможно или финал (нужен push) — отправляем новое сообщение
    try:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=strip_custom_emoji_from_markup(kb),
            disable_web_page_preview=True,
        )
    except Exception as exc:
        logger.warning("Не удалось отправить карточку активации #%s: %s", job["id"], exc)
        return

    # При отправке нового финального сообщения удаляем старую карточку «в процессе», чтобы не захламлять чат
    if force_new_message and msg_id and int(msg_id) != sent.message_id:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=int(msg_id))
        except Exception:
            pass
    await db.set_job_status_message(int(job["id"]), chat_id, sent.message_id)


async def notify_admins_queued_job(
    bot: Bot,
    config: Config,
    job: dict[str, Any],
    *,
    failure_note: str = "",
) -> None:
    """Шлёт админам алерт о заказе с данными аккаунта под спойлером и выбором способа активации."""
    job_id = int(job["id"])
    job_code = html.escape(str(job.get("job_code") or f"ORD-{job_id}"))
    title = html.escape(str(job.get("item_title") or "Google AI Pro · 3 мес. (авто)"))
    email = html.escape(str(job.get("account_email") or "—"))
    amount_str = fmt_usd(int(job.get("refund_cents") or 500))
    uname = f"@{job['username']}" if job.get("username") else f"ID {job['user_id']}"

    creds_block = ""
    creds = decrypt_creds(str(job.get("encrypted_creds") or ""), config.bot_token)
    if creds:
        c_email = str(creds.get("email") or "").strip()
        c_pass = str(creds.get("password") or "")
        c_2fa = str(creds.get("twofa") or "").strip()
        c_b2 = str(creds.get("backupCode2") or "").strip()
        full_line = f"{c_email}|{c_pass}|{c_2fa}" + (f"|{c_b2}" if c_b2 else "")
        creds_block = (
            f"\n🔐 <b>Данные аккаунта:</b>\n"
            f"<tg-spoiler>"
            f"Строка: <code>{html.escape(full_line)}</code>\n"
            f"Почта: <code>{html.escape(c_email)}</code>\n"
            f"Пароль: <code>{html.escape(c_pass)}</code>\n"
            f"2FA: <code>{html.escape(c_2fa)}</code>"
            + (f"\nРезерв 2: <code>{html.escape(c_b2)}</code>" if c_b2 else "")
            + "</tg-spoiler>\n"
        )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔑 CDK SubHelp",
                    callback_data=f"adm:act_cdk:{job_id}",
                ),
                InlineKeyboardButton(
                    text="🔑 CDK ActivateIt (Лачуга)",
                    callback_data=f"adm:act_cdk_ai:{job_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✅ Выполнено вручную",
                    callback_data=f"adm:act_manual_ok:{job_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Запросить данные у клиента заново",
                    callback_data=f"adm:act_reenter:{job_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="↩️ Вернуть деньги на баланс",
                    callback_data=f"adm:act_refund_ask:{job_id}",
                )
            ],
        ]
    )
    if failure_note:
        header = f"⚠️ <b>Активация не прошла — заказ возвращён в выбор способа!</b>\n{failure_note}\n\n"
    else:
        header = "🚨 <b>Новая заявка на активацию!</b>\n\n"
    msg = (
        f"{header}"
        f"Заказ: <code>{job_code}</code>\n"
        f"Товар: <b>{title}</b> ({amount_str})\n"
        f"Аккаунт: <code>{email}</code>\n"
        f"Покупатель: {html.escape(uname)}\n"
        f"{creds_block}\n"
        f"Выбери способ активации, запроси новые данные у клиента (если данные неверные) или оформи возврат."
    )
    for aid in config.admin_ids:
        try:
            await bot.send_message(aid, msg, parse_mode="HTML", reply_markup=kb)
        except Exception:
            pass


async def _check_and_return_cdk(db: Database, job: dict[str, Any]) -> str:
    """Проверяет привязанный SubHelp CDK и возвращает на склад, если он ещё valid=True."""
    cdk_code = str(job.get("cdk_code") or "").strip()
    if not cdk_code or not job.get("item_id"):
        return "код не привязан"
    if str(job.get("provider") or "subhelp") != "subhelp":
        return f"код {mask_cdk(cdk_code)} (провайдер {job.get('provider')})"
    api_key = (await db.get_setting("subhelp_api_key")).strip()
    if not api_key:
        return f"ключ API не задан, код {mask_cdk(cdk_code)} не проверен"
    client = SubHelpClient(api_key)
    chk = await client.check_code(str(job.get("product") or "gemini"), cdk_code)
    valid_flag = (chk.get("data") or {}).get("valid") if chk.get("ok") else None
    if valid_flag is True:
        await db.return_stock_key(int(job["item_id"]), cdk_code)
        return f"код {mask_cdk(cdk_code)} проверен (valid=true) и возвращён на склад ✅"
    if valid_flag is False:
        return f"код {mask_cdk(cdk_code)} помечен недоступным (valid=false) ⚠️"
    return f"статус кода {mask_cdk(cdk_code)} не подтверждён (valid=null) — проверь вручную"


async def handle_terminal_failure(
    bot: Bot,
    db: Database,
    config: Config,
    job: dict[str, Any],
    *,
    status: str = "failed",
    reason_code: str = "",
    reason_message: str = "",
) -> dict[str, Any]:
    """
    Обрабатывает ошибку активации БЕЗ отмены заказа и БЕЗ возврата средств:
    1. Проверяет CDK через POST /codes/check — если valid=True, возвращает код на склад.
    2. Возвращает заявку обратно в статус queued (сохраняя encrypted_creds и ротируя Idempotency-Key).
    3. Отправляет админу меню выбора способа активации с причиной ошибки и кнопкой «Запросить данные у клиента заново».
    """
    job_id = int(job["id"])
    cdk_status_note = await _check_and_return_cdk(db, job)
    prev_subhelp_id = str(job.get("subhelp_activation_id") or "")

    updated = await db.update_activation_job(
        job_id,
        status="queued",
        cdk_code="",
        subhelp_activation_id="",
        reason_code=reason_code,
        reason_message=reason_message,
        rotate_idempotency_key=True,
    )
    queued_job = updated or job
    queued_job["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"
    queued_job["username"] = job.get("username") or ""

    # Карточку клиента держим в очереди без паники (не закрываем заказ)
    await send_or_update_job_card(bot, db, queued_job, force_new_message=False)

    err_detail = f"Причина: <code>{html.escape(reason_code or 'unknown')}</code>"
    if reason_message:
        err_detail += f"\nДетали: <i>{html.escape(str(reason_message)[:250])}</i>"
    err_detail += f"\nCDK: {html.escape(cdk_status_note)}"
    if prev_subhelp_id:
        err_detail += f"\nID попытки: <code>{html.escape(prev_subhelp_id)}</code>"

    await notify_admins_queued_job(bot, config, queued_job, failure_note=err_detail)
    return queued_job


async def request_client_reenter_creds(
    bot: Bot,
    db: Database,
    config: Config,
    job: dict[str, Any],
    *,
    reason_code: str = "",
    reason_message: str = "",
) -> dict[str, Any] | None:
    """
    По кнопке админа: затирает плохие данные, НЕ возвращает деньги,
    освобождает слот заказа и отправляет клиенту карточку с кнопкой «Ввести данные заново».
    """
    job_id = int(job["id"])
    r_code = reason_code or str(job.get("reason_code") or "invalid_account")
    r_msg = reason_message or str(job.get("reason_message") or "")
    failed_job = await db.mark_activation_job_failed(
        job_id,
        status="action_required",
        reason_code=r_code,
        reason_message=r_msg,
    )
    if not failed_job:
        return None
    failed_job["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"
    failed_job["username"] = job.get("username") or ""
    await send_or_update_job_card(bot, db, failed_job, force_new_message=True)
    return failed_job


async def handle_admin_refund_job(
    bot: Bot,
    db: Database,
    config: Config,
    job: dict[str, Any],
    *,
    reason_code: str = "temporarily_unavailable",
    reason_message: str = "Refunded by admin",
) -> dict[str, Any] | None:
    """Ручной возврат средств на баланс клиента по подтверждению админа."""
    job_id = int(job["id"])
    cdk_status_note = await _check_and_return_cdk(db, job)
    refunded_job = await db.refund_failed_activation_job(
        job_id,
        status="failed",
        reason_code=reason_code,
        reason_message=reason_message,
    )
    if not refunded_job:
        return None
    refunded_job["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"
    refunded_job["username"] = job.get("username") or ""
    await send_or_update_job_card(bot, db, refunded_job, force_new_message=True)

    amount_str = fmt_usd(int(refunded_job.get("refund_cents") or 0))
    for aid in config.admin_ids:
        try:
            await bot.send_message(
                aid,
                f"↩️ <b>Возврат по заявке <code>{html.escape(refunded_job['job_code'])}</code> выполнен</b>\n"
                f"Аккаунт: <code>{html.escape(refunded_job['account_email'])}</code>\n"
                f"Возвращено клиенту: <b>+{amount_str}</b> на баланс\n"
                f"CDK: {html.escape(cdk_status_note)}",
                parse_mode="HTML",
            )
        except Exception:
            pass
    return refunded_job


async def handle_completed_job(
    bot: Bot,
    db: Database,
    config: Config,
    job: dict[str, Any],
) -> dict[str, Any]:
    """Фиксирует успешную активацию, обновляет карточку клиента и уведомляет админа."""
    job_id = int(job["id"])
    updated = await db.update_activation_job(
        job_id,
        status="completed",
        reason_code="activation_completed",
        wipe_creds=True,
    )
    final_job = updated or job
    final_job["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"

    await send_or_update_job_card(bot, db, final_job, force_new_message=True)

    for aid in config.admin_ids:
        try:
            await bot.send_message(
                aid,
                f"✅ <b>Автоактивация <code>{html.escape(final_job['job_code'])}</code> завершена!</b>\n"
                f"Товар: <b>{html.escape(final_job['item_title'])}</b>\n"
                f"Аккаунт: <code>{html.escape(final_job['account_email'])}</code>\n"
                f"SubHelp ID: <code>{html.escape(final_job.get('subhelp_activation_id') or '—')}</code>",
                parse_mode="HTML",
            )
        except Exception:
            pass
    return final_job


async def submit_job_to_subhelp(
    bot: Bot,
    db: Database,
    config: Config,
    job_id: int,
) -> tuple[bool, str]:
    """
    Отправляет задачу с привязанным CDK в POST /api/v1/activations.
    Соблюдает идемпотентность SubHelp API и мгновенно затирает encrypted_creds после принятия.
    """
    job = await db.get_activation_job(job_id)
    if not job:
        return False, "job_not_found"

    api_key = (await db.get_setting("subhelp_api_key")).strip()
    if not api_key:
        await db.update_activation_job(job_id, status="queued")
        for aid in config.admin_ids:
            try:
                await bot.send_message(
                    aid,
                    f"⚠️ Не задан <b>SubHelp API Key</b> — заказ <code>{html.escape(job['job_code'])}</code> остался в очереди.\n"
                    f"Задай ключ в /admin → ⚡ SubHelp API.",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return False, "no_api_key"

    cdk_code = str(job.get("cdk_code") or "").strip()
    if not cdk_code:
        await db.update_activation_job(job_id, status="queued")
        return False, "no_cdk"

    creds = decrypt_creds(str(job.get("encrypted_creds") or ""), config.bot_token)
    if not creds:
        await handle_terminal_failure(
            bot,
            db,
            config,
            job,
            status="failed",
            reason_code="invalid_account",
            reason_message="Credentials unavailable",
        )
        return False, "missing_creds"

    product = str(job.get("product") or "gemini").strip().lower()
    if product == "gemini":
        account_payload, err_code = build_gemini_account_payload(creds, cdk_code)
        if not account_payload:
            # Код не потрачен — вернём на склад и вернём баланс клиенту с понятной подсказкой
            if job.get("item_id"):
                await db.return_stock_key(int(job["item_id"]), cdk_code)
            await db.update_activation_job(job_id, cdk_code="")
            job["cdk_code"] = ""
            await handle_terminal_failure(
                bot,
                db,
                config,
                job,
                status="action_required",
                reason_code=err_code,
            )
            return False, err_code
    else:
        account_payload = creds

    client = SubHelpClient(api_key)
    idem_key = str(job["idempotency_key"])
    res = await client.start_activation(
        product=product,
        code=cdk_code,
        account=account_payload,
        idempotency_key=idem_key,
    )

    # При сетевом таймауте пробуем восстановить заявку по тому же Idempotency-Key (без дубля!)
    if res.get("network_error") or res.get("http_status") == 408:
        rec = await client.recover_by_idempotency_key(idem_key)
        if rec.get("ok") and rec.get("data"):
            res = rec
        else:
            # Оставляем задачу в queued? Нет, если уже могли отправить, ставим processing с задержкой
            # или если 404 — сохраняем в queued для безопасного повтора тем же Idempotency-Key
            await db.update_activation_job(
                job_id,
                status="queued",
                reason_code="network_timeout",
                next_poll_delay_sec=20,
            )
            for aid in config.admin_ids:
                try:
                    await bot.send_message(
                        aid,
                        f"⚠️ Сетевой таймаут SubHelp API на заказе <code>{html.escape(job['job_code'])}</code>.\n"
                        f"Idempotency-Key сохранён, проверь заявку вручную в /admin → ⚡ SubHelp API.",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            return False, "network_timeout"

    if res.get("ok") and res.get("data"):
        data = res["data"]
        act_id = str(data.get("id") or "")
        act_status = str(data.get("status") or "processing")
        r_code = str(data.get("code") or "")
        r_msg = str(data.get("message") or "")
        retryable = bool(data.get("retryable", False))
        delay_sec = int(res.get("retry_after_sec") or 18)

        # Не затираем encrypted_creds до завершения активации — при ошибке админ сможет повторить другим способом
        updated = await db.update_activation_job(
            job_id,
            status=act_status,
            subhelp_activation_id=act_id,
            reason_code=r_code,
            reason_message=r_msg,
            retryable=retryable,
            next_poll_delay_sec=delay_sec,
            wipe_creds=False,
        )
        fresh = updated or job
        fresh["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"

        if act_status == "completed":
            await handle_completed_job(bot, db, config, fresh)
        elif act_status in ("failed", "action_required"):
            await handle_terminal_failure(
                bot,
                db,
                config,
                fresh,
                status=act_status,
                reason_code=r_code,
                reason_message=r_msg,
            )
        else:
            await send_or_update_job_card(bot, db, fresh, force_new_message=False)
        return True, act_status

    # Ошибка от HTTP API (ok: false)
    err = res.get("error") or {}
    err_code = str(err.get("code") or f"http_{res.get('http_status', 0)}")
    err_msg = str(err.get("message") or "")

    if err_code in _CDK_SIDE_ERROR_CODES:
        # Проблема со стороны CDK/ключа админа — возвращаем в выбор активации
        updated = await db.update_activation_job(
            job_id,
            status="queued",
            cdk_code="",
            reason_code=err_code,
            reason_message=err_msg,
            rotate_idempotency_key=True,
        )
        queued_job = updated or job
        queued_job["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"
        queued_job["username"] = job.get("username") or ""
        note = (
            f"Ошибка CDK SubHelp: <code>{html.escape(err_code)}</code>\n"
            f"CDK: <code>{mask_cdk(cdk_code)}</code>"
            + (f"\nДетали: <i>{html.escape(err_msg[:200])}</i>" if err_msg else "")
        )
        await notify_admins_queued_job(bot, config, queued_job, failure_note=note)
        return False, err_code

    # Ошибка валидации аккаунта (invalid_account и т.п.) -> возврат на баланс клиенту + возврат CDK на склад
    await handle_terminal_failure(
        bot,
        db,
        config,
        job,
        status="failed",
        reason_code=err_code,
        reason_message=err_msg,
    )
    return False, err_code


_ACTIVATEIT_CDK_ERRORS = {
    "bad_key",
    "key_merged",
    "no_credit",
    "key_settling",
    "maintenance",
    "disabled",
    "service_closed",
}


def _extract_activateit_order(data: dict[str, Any]) -> tuple[str, str]:
    """Достаёт (order_id, state) из ответа POST /api/v1/orders."""
    orders = data.get("orders")
    if isinstance(orders, list) and orders and isinstance(orders[0], dict):
        o = orders[0]
        return str(o.get("id") or ""), str(o.get("state") or "processing")
    order = data.get("order")
    if isinstance(order, dict):
        return str(order.get("id") or ""), str(order.get("state") or "processing")
    return str(data.get("id") or ""), str(data.get("state") or "processing")


async def submit_job_to_activateit(
    bot: Bot,
    db: Database,
    config: Config,
    job_id: int,
) -> tuple[bool, str]:
    """Отправляет задачу активации в https://redeem.activateit.online/api/v1."""
    job = await db.get_activation_job(job_id)
    if not job:
        return False, "not_found"

    cdk_code = str(job.get("cdk_code") or "").strip()
    if not cdk_code:
        await db.update_activation_job(job_id, status="queued")
        return False, "no_cdk"

    creds = decrypt_creds(str(job.get("encrypted_creds") or ""), config.bot_token)
    if not creds:
        await handle_terminal_failure(
            bot,
            db,
            config,
            job,
            status="failed",
            reason_code="invalid_account",
            reason_message="Credentials unavailable",
        )
        return False, "missing_creds"

    payload, err_code = build_activateit_account_payload(creds)
    if not payload:
        await db.update_activation_job(job_id, status="queued", cdk_code="")
        job["cdk_code"] = ""
        await handle_terminal_failure(
            bot,
            db,
            config,
            job,
            status="action_required",
            reason_code=err_code,
        )
        return False, err_code

    client = ActivateItClient()
    res = await client.start_activation(key=cdk_code, payload=payload)

    # При сетевом таймауте проверяем через /orders/list, не создался ли заказ на стороне ActivateIt
    if res.get("network_error") or res.get("http_status") in (408, 502, 504):
        listed = await client.list_orders(cdk_code, q=str(job.get("account_email") or ""))
        orders = (listed.get("data") or {}).get("orders") if listed.get("ok") else None
        matched = next(
            (o for o in (orders or []) if isinstance(o, dict) and str(o.get("id") or "")),
            None,
        )
        if matched:
            res = {"ok": True, "data": {"order": matched}, "retry_after_sec": 18}
        else:
            await db.update_activation_job(
                job_id,
                status="queued",
                reason_code="network_timeout",
                next_poll_delay_sec=20,
            )
            for aid in config.admin_ids:
                try:
                    await bot.send_message(
                        aid,
                        f"⚠️ Сетевой таймаут ActivateIt API на заказе <code>{html.escape(job['job_code'])}</code>.\n"
                        f"Заказ оставлен в очереди, проверь в /admin → ⚡ SubHelp API.",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            return False, "network_timeout"

    # Если ActivateIt отвечает in_progress / dup_account и отдаёт id — подхватываем его в поллинг
    data = res.get("data") or {}
    err_code = str(res.get("error_code") or "")
    if not res.get("ok") and err_code in ("in_progress", "dup_account") and data.get("id"):
        res = {"ok": True, "data": {"id": data.get("id"), "state": "processing"}, "retry_after_sec": 18}
        data = res["data"]

    if res.get("ok"):
        act_id, raw_state = _extract_activateit_order(data)
        st_l = raw_state.lower()
        if st_l in ACTIVATEIT_SUCCESS_STATES:
            mapped_status = "completed"
        elif st_l in ACTIVATEIT_FAILED_STATES:
            mapped_status = "failed"
        else:
            mapped_status = "processing"

        updated = await db.update_activation_job(
            job_id,
            status=mapped_status,
            provider="activateit",
            subhelp_activation_id=act_id,
            reason_code=st_l if mapped_status == "failed" else "",
            reason_message=str(data.get("message") or ""),
            next_poll_delay_sec=int(res.get("retry_after_sec") or 18),
            wipe_creds=False,
        )
        fresh = updated or job
        fresh["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"

        if mapped_status == "completed":
            await handle_completed_job(bot, db, config, fresh)
        elif mapped_status == "failed":
            await handle_terminal_failure(
                bot,
                db,
                config,
                fresh,
                status="failed",
                reason_code=st_l,
                reason_message=str(data.get("message") or ""),
            )
        else:
            await send_or_update_job_card(bot, db, fresh, force_new_message=False)
        return True, mapped_status

    err_code = err_code or f"http_{res.get('http_status', 0)}"
    err_msg = str(res.get("error_message") or "")
    if err_code in _ACTIVATEIT_CDK_ERRORS:
        updated = await db.update_activation_job(
            job_id,
            status="queued",
            cdk_code="",
            reason_code=err_code,
            reason_message=err_msg,
        )
        queued_job = updated or job
        queued_job["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"
        queued_job["username"] = job.get("username") or ""
        note = (
            f"Ошибка CDK ActivateIt: <code>{html.escape(err_code)}</code>\n"
            f"CDK: <code>{mask_cdk(cdk_code)}</code>"
            + (f"\nДетали: <i>{html.escape(err_msg[:200])}</i>" if err_msg else "")
        )
        await notify_admins_queued_job(bot, config, queued_job, failure_note=note)
        return False, err_code

    await handle_terminal_failure(
        bot,
        db,
        config,
        job,
        status="failed",
        reason_code=err_code,
        reason_message=err_msg,
    )
    return False, err_code


async def _poll_activateit_job(
    bot: Bot,
    db: Database,
    config: Config,
    job: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    """Опрашивает GET /api/v1/orders/{id} на redeem.activateit.online."""
    act_id = str(job.get("subhelp_activation_id") or "").strip()
    if not act_id:
        return job, "no_activation_id"

    client = ActivateItClient()
    res = await client.get_order(act_id)
    if not res.get("ok") or not res.get("data"):
        delay = int(res.get("retry_after_sec") or 25)
        await db.update_activation_job(int(job["id"]), next_poll_delay_sec=delay)
        return job, "poll_retry"

    data = res["data"]
    raw_state = str(data.get("state") or "processing").strip().lower()
    err_msg = str(data.get("message") or data.get("error") or "")

    if raw_state in ACTIVATEIT_SUCCESS_STATES:
        updated = await db.update_activation_job(
            int(job["id"]),
            status="completed",
            reason_code="",
            reason_message="",
        )
        fresh = updated or job
        fresh["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"
        fresh["username"] = job.get("username") or ""
        final = await handle_completed_job(bot, db, config, fresh)
        return final, "completed"

    if raw_state in ACTIVATEIT_FAILED_STATES:
        updated = await db.update_activation_job(
            int(job["id"]),
            status="failed",
            reason_code=raw_state,
            reason_message=err_msg,
        )
        fresh = updated or job
        fresh["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"
        fresh["username"] = job.get("username") or ""
        final = await handle_terminal_failure(
            bot,
            db,
            config,
            fresh,
            status="failed",
            reason_code=raw_state,
            reason_message=err_msg,
        )
        return final, "failed"

    updated = await db.update_activation_job(
        int(job["id"]),
        status="processing",
        next_poll_delay_sec=18,
    )
    fresh = updated or job
    fresh["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"
    fresh["username"] = job.get("username") or ""
    await send_or_update_job_card(bot, db, fresh, force_new_message=False)
    return fresh, raw_state


async def poll_single_activation_job(
    bot: Bot,
    db: Database,
    config: Config,
    job: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    """Опрашивает активную заявку в соответствующем провайдере (SubHelp или ActivateIt)."""
    if str(job.get("provider") or "subhelp") == "activateit":
        return await _poll_activateit_job(bot, db, config, job)

    api_key = (await db.get_setting("subhelp_api_key")).strip()
    if not api_key:
        return job, "no_api_key"

    act_id = str(job.get("subhelp_activation_id") or "").strip()
    if not act_id:
        return job, "no_activation_id"

    client = SubHelpClient(api_key)
    res = await client.get_activation(act_id)
    if not res.get("ok") or not res.get("data"):
        delay = int(res.get("retry_after_sec") or 30)
        await db.update_activation_job(int(job["id"]), next_poll_delay_sec=delay)
        return job, "poll_retry"

    data = res["data"]
    new_status = str(data.get("status") or job.get("status") or "processing")
    r_code = str(data.get("code") or "")
    r_msg = str(data.get("message") or "")
    retryable = bool(data.get("retryable", False))
    delay_sec = int(res.get("retry_after_sec") or 18)
    prev_status = str(job.get("status") or "")

    updated = await db.update_activation_job(
        int(job["id"]),
        status=new_status,
        reason_code=r_code,
        reason_message=r_msg,
        retryable=retryable,
        next_poll_delay_sec=delay_sec,
    )
    fresh = updated or job
    fresh["item_title"] = job.get("item_title") or "Google AI Pro · 3 мес. (авто)"
    fresh["username"] = job.get("username") or ""

    if new_status == "completed":
        final = await handle_completed_job(bot, db, config, fresh)
        return final, "completed"

    if new_status in ("failed", "action_required"):
        final = await handle_terminal_failure(
            bot,
            db,
            config,
            fresh,
            status=new_status,
            reason_code=r_code,
            reason_message=r_msg,
        )
        return final, new_status

    # Если перешло в review впервые — предупреждаем админа
    if new_status == "review" and prev_status != "review":
        for aid in config.admin_ids:
            try:
                await bot.send_message(
                    aid,
                    f"🔎 <b>Заказ <code>{html.escape(fresh['job_code'])}</code> перешёл в статус REVIEW</b>\n"
                    f"Аккаунт: <code>{html.escape(fresh['account_email'])}</code>\n"
                    f"SubHelp ID: <code>{html.escape(act_id)}</code>\n"
                    f"Код: <code>{html.escape(r_code)}</code>\n"
                    f"Бот продолжает опрашивать статус; это НЕ подтверждённая ошибка.",
                    parse_mode="HTML",
                )
            except Exception:
                pass

    await send_or_update_job_card(bot, db, fresh, force_new_message=False)
    return fresh, new_status


async def dispatch_queued_jobs_from_stock(
    bot: Bot,
    db: Database,
    config: Config,
    item_id: int,
) -> int:
    """
    Автоматически подхватывает ожидающие в очереди задачи для item_id,
    когда админ загружает новые CDK-коды на склад.
    """
    queued = await db.get_queued_activation_jobs(item_id=item_id, limit=25)
    started = 0
    for job in queued:
        cdk = await db.claim_next_stock_key(
            item_id=item_id,
            user_id=int(job["user_id"]),
            order_id=job.get("order_id"),
        )
        if not cdk:
            break
        attached = await db.attach_cdk_to_job(int(job["id"]), cdk)
        if not attached:
            await db.return_stock_key(item_id, cdk)
            continue
        await submit_job_to_subhelp(bot, db, config, int(job["id"]))
        started += 1
        await asyncio.sleep(1.0)
    return started


async def subhelp_watcher_task(bot: Bot, db: Database, config: Config) -> None:
    """Фоновый опрос активных заявок SubHelp API каждые 18 секунд (в простое — 0 HTTP-запросов!)."""
    logger.info("Фоновый монитор автоактиваций SubHelp запущен (интервал 18 сек).")
    while True:
        await asyncio.sleep(18)
        try:
            due_jobs = await db.get_pending_activation_jobs_to_poll(limit=15)
            if not due_jobs:
                continue
            for job in due_jobs:
                try:
                    await poll_single_activation_job(bot, db, config, job)
                except Exception as exc:
                    logger.warning("Ошибка опроса SubHelp job #%s: %s", job.get("id"), exc)
                await asyncio.sleep(1.2)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Ошибка в subhelp_watcher_task: %s", exc)
