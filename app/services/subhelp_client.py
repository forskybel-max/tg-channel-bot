import base64
import hashlib
import json
import logging
import re
from typing import Any

import aiohttp
from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

SUBHELP_BASE_URL = "https://subhelp.pro/api/v1"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_OTP6_RE = re.compile(r"^[\s-]*(?:[0-9][\s-]*){6}$")
_BACKUP8_RE = re.compile(r"^[\s-]*(?:[0-9][\s-]*){8}$")
_BASE32_RE = re.compile(r"^[\s-]*(?:[A-Za-z2-7][\s-]*){16,128}$")
_TWO_BACKUP_CODE_PREFIX_RE = re.compile(
    r"^\s*(?:G3M|PRONEW|PLUS12|PLUS1M|PRO20|ULTRA5|ULTRA20|PXF)-",
    re.IGNORECASE,
)


def mask_cdk(code: str) -> str:
    """Безопасная маска CDK-кода для логов и уведомлений (без раскрытия полного кода)."""
    clean = (code or "").strip()
    if len(clean) <= 8:
        return "****"
    return f"{clean[:5]}…{clean[-4:]}"


def _derive_fernet_key(secret_seed: str) -> bytes:
    digest = hashlib.sha256(f"subhelp-creds-v1:{secret_seed}".encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def encrypt_creds(payload: dict[str, Any], secret_seed: str) -> str:
    """Шифрует временные учётные данные аккаунта (Fernet AES-128-CBC + HMAC-SHA256)."""
    fernet = Fernet(_derive_fernet_key(secret_seed))
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return fernet.encrypt(raw).decode("ascii")


def decrypt_creds(token: str, secret_seed: str) -> dict[str, Any] | None:
    """Расшифровывает временные учётные данные аккаунта."""
    if not token:
        return None
    try:
        fernet = Fernet(_derive_fernet_key(secret_seed))
        raw = fernet.decrypt(token.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except (InvalidToken, ValueError, TypeError):
        return None


def parse_gemini_accounts(
    raw_text: str,
    expected_qty: int,
) -> tuple[list[dict[str, str]], str]:
    """
    Парсит и валидирует 1..20 строк аккаунтов Google для SubHelp API v1.
    Поддерживаемые форматы строки:
      - email@gmail.com|password|BASE32_2FA_SECRET
      - email@gmail.com|password|BACKUP_8DIGIT_1|BACKUP_8DIGIT_2 (для G3M / 2 резервных кода)
      - email@gmail.com|password|BACKUP_8DIGIT_1 (для SSOP / 1 резервный код)
    Возвращает (список_аккаунтов, текст_ошибки).
    """
    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    if not lines:
        return [], (
            "❌ Сообщение пустое.\n"
            "Отправьте данные в формате:\n<code>email@gmail.com|password|2FA_SECRET</code>"
        )

    if len(lines) != expected_qty:
        return [], (
            f"❌ Ожидалось строк: <b>{expected_qty}</b>, а вы отправили: <b>{len(lines)}</b>.\n"
            f"Отправьте ровно {expected_qty} акк. (по 1 на строке) в формате:\n"
            f"<code>email@gmail.com|password|2FA_SECRET</code>"
        )

    parsed: list[dict[str, str]] = []
    for idx, line in enumerate(lines, start=1):
        parts = [p.strip() for p in line.split("|")]
        if len(parts) not in (3, 4):
            return [], (
                f"❌ Ошибка в строке #{idx}: неверный формат.\n"
                "Используйте разделитель <code>|</code>:\n"
                "<code>email@gmail.com|password|2FA_SECRET</code>\n"
                "или 2 резервных 8-значных кода:\n"
                "<code>email@gmail.com|password|12345678|87654321</code>"
            )

        email = parts[0]
        password = parts[1]
        twofa = parts[2]
        backup2 = parts[3] if len(parts) == 4 else ""

        if not _EMAIL_RE.match(email) or len(email) > 254:
            return [], f"❌ Ошибка в строке #{idx}: некорректный email (<code>{email[:60]}</code>)."

        if not password or len(password) > 256 or "\x00" in password or "\r" in password or "\n" in password:
            return [], f"❌ Ошибка в строке #{idx}: пароль пустой или содержит недопустимые символы."

        if _OTP6_RE.match(twofa):
            return [], (
                f"❌ Ошибка в строке #{idx}: вы указали <b>6-значный одноразовый код</b> вместо ключа 2FA!\n\n"
                "Нужен длинный секретный ключ настройки Google Authenticator (16–128 символов Base32) "
                "либо 2 неиспользованных 8-значных резервных кода.\n"
                "Найти его можно в: myaccount.google.com/two-step-verification/authenticator"
            )

        is_base32 = bool(_BASE32_RE.match(twofa))
        is_backup8 = bool(_BACKUP8_RE.match(twofa))

        if not is_base32 and not is_backup8:
            return [], (
                f"❌ Ошибка в строке #{idx}: некорректный ключ 2FA.\n"
                "Укажите длинный Base32-секрет Authenticator (16–128 символов, буквы A-Z и цифры 2-7) "
                "или 8-значные резервные коды."
            )

        if backup2:
            if not is_backup8 or not _BACKUP8_RE.match(backup2):
                return [], (
                    f"❌ Ошибка в строке #{idx}: четвёртое поле используется только для второго "
                    "8-значного резервного кода (оба кода должны состоять ровно из 8 цифр)."
                )
            d1 = re.sub(r"[\s-]", "", twofa)
            d2 = re.sub(r"[\s-]", "", backup2)
            if d1 == d2:
                return [], f"❌ Ошибка в строке #{idx}: два резервных 8-значных кода должны быть разными."

        acc: dict[str, str] = {
            "email": email,
            "password": password,
            "twofa": twofa,
        }
        if backup2:
            acc["backupCode2"] = backup2
        parsed.append(acc)

    return parsed, ""


def build_gemini_account_payload(
    creds: dict[str, Any],
    cdk_code: str,
) -> tuple[dict[str, str] | None, str]:
    """
    Собирает строго валидный объект account для POST /api/v1/activations (product='gemini')
    с учётом правил OpenAPI для префиксов SSOP-* vs G3M-*.
    """
    email = str(creds.get("email") or "").strip()
    password = str(creds.get("password") or "")
    twofa = str(creds.get("twofa") or "").strip()
    backup2 = str(creds.get("backupCode2") or "").strip()

    if not email or not password or not twofa:
        return None, "missing_creds"

    payload: dict[str, str] = {
        "email": email,
        "password": password,
        "twofa": twofa,
    }

    is_backup8 = bool(_BACKUP8_RE.match(twofa))
    needs_two_backups = bool(_TWO_BACKUP_CODE_PREFIX_RE.match(cdk_code or ""))

    if needs_two_backups:
        if is_backup8:
            if not backup2:
                return None, "backup_code2_required"
            payload["backupCode2"] = backup2
        # Если Base32-секрет — backupCode2 строго не передаём
    else:
        # Для SSOP/M6/M12/M24 поле backupCode2 запрещено схемой
        pass

    return payload, ""


def describe_subhelp_reason(
    reason_code: str,
    raw_message: str = "",
) -> tuple[str, str, bool]:
    """
    Возвращает (краткая_причина_ru, решение_html, show_profile_guide_btn)
    для красивой карточки ошибки (Скрины 2 и 3).
    """
    code = (reason_code or "").strip().lower()
    msg_l = (raw_message or "").strip().lower()

    if any(k in code for k in ("2fa", "twofa", "totp", "otp", "backup_code")) or "2fa" in msg_l or "authenticator" in msg_l:
        return (
            "Google не принял код 2FA.",
            'В <a href="https://myaccount.google.com/two-step-verification/authenticator">'
            "myaccount.google.com/two-step-verification/authenticator</a> нажмите "
            "«Далее → Подтвердить» с кодом (или обновите секретный ключ) и повторите заказ.",
            False,
        )

    if any(k in code for k in ("payment_profile", "billing_profile", "payments_profile", "profile_exists")) or (
        "payment profile" in msg_l or "billing profile" in msg_l or "платёжн" in msg_l
    ):
        return (
            "На аккаунте уже есть платёжный профиль.",
            'Закройте его в <a href="https://pay.google.com">pay.google.com</a> '
            "(Настройки → Закрыть платёжный профиль) и повторите, либо возьмите чистый Gmail.",
            True,
        )

    if any(k in code for k in ("password", "wrong_pass", "invalid_cred", "auth_failed", "login_failed")) or "password" in msg_l:
        return (
            "Неверный логин или пароль от Google-аккаунта.",
            "Проверьте правильность почты и пароля (без лишних пробелов) и повторите заказ.",
            False,
        )

    if any(k in code for k in ("already_subscribed", "active_subscription", "existing_sub", "ineligible", "not_eligible", "offer_unavailable")):
        return (
            "Предложение Google AI Pro недоступно для этого аккаунта.",
            "На аккаунте уже есть активная подписка или ограничение региона/возраста. "
            "Попробуйте другой чистый Gmail-аккаунт.",
            True,
        )

    if code == "backup_code2_required":
        return (
            "Для этого типа активации нужны 2 разных 8-значных резервных кода или длинный Base32-ключ 2FA.",
            'Скопируйте длинный ключ настройки в <a href="https://myaccount.google.com/two-step-verification/authenticator">'
            "Google Authenticator</a> (или 2 резервных кода) и повторите заказ.",
            False,
        )

    if any(k in code for k in ("invalid_account", "account_locked", "account_disabled", "phone_verification", "captcha")):
        return (
            "Google запросил дополнительную проверку аккаунта.",
            "Войдите в аккаунт вручную, подтвердите безопасность и убедитесь, что включён Authenticator 2FA, затем повторите заказ.",
            False,
        )

    if any(k in code for k in ("cooldown", "rate_limited", "temporarily_unavailable", "provider_unavailable")):
        return (
            "Сервис активации временно перегружен.",
            "Подождите пару минут и повторите заказ — средства уже вернулись на баланс.",
            False,
        )

    fallback_reason = (
        f"Активация отклонена ({code})." if code else "Активация не смогла завершиться."
    )
    return (
        fallback_reason,
        "Проверьте настройки 2FA и отсутствие старого платёжного профиля на аккаунте, "
        "либо обратитесь в поддержку — средства уже вернулись на баланс.",
        False,
    )


class SubHelpClient:
    """Асинхронный клиент SubHelp Customer API v1 (https://subhelp.pro/api/v1)."""

    def __init__(self, api_key: str, base_url: str = SUBHELP_BASE_URL):
        self.api_key = (api_key or "").strip()
        self.base_url = base_url.rstrip("/")

    def _headers(self, idempotency_key: str = "", is_json: bool = False) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        if is_json:
            h["Content-Type"] = "application/json"
        if idempotency_key:
            h["Idempotency-Key"] = idempotency_key
        return h

    @staticmethod
    def _parse_retry_after(resp_headers: Any, data_obj: dict[str, Any] | None) -> int:
        sec_from_header = 0
        ra = resp_headers.get("Retry-After") if resp_headers else None
        if ra:
            try:
                sec_from_header = max(0, int(float(str(ra).strip())))
            except ValueError:
                sec_from_header = 0

        sec_from_body = 0
        if isinstance(data_obj, dict) and data_obj.get("retryAfterMs"):
            try:
                ms = int(data_obj["retryAfterMs"])
                sec_from_body = max(1, (ms + 999) // 1000)
            except (ValueError, TypeError):
                sec_from_body = 0

        return max(15, sec_from_header, sec_from_body)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str = "",
        timeout_sec: int = 30,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = self._headers(
            idempotency_key=idempotency_key,
            is_json=(json_body is not None),
        )
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(
                    method,
                    url,
                    headers=headers,
                    json=json_body,
                ) as resp:
                    http_status = resp.status
                    try:
                        body = await resp.json(content_type=None)
                    except Exception:
                        text = await resp.text()
                        body = {"ok": False, "error": {"code": "invalid_json", "message": text[:200], "retryable": http_status >= 500}}

                    if not isinstance(body, dict):
                        body = {"ok": False, "error": {"code": "invalid_response", "message": "", "retryable": False}}

                    data_obj = body.get("data") if isinstance(body.get("data"), dict) else None
                    err_obj = body.get("error") if isinstance(body.get("error"), dict) else None
                    return {
                        "ok": bool(body.get("ok")),
                        "http_status": http_status,
                        "request_id": str(body.get("requestId") or ""),
                        "data": data_obj,
                        "error": err_obj,
                        "retry_after_sec": self._parse_retry_after(resp.headers, data_obj),
                        "network_error": False,
                    }
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            logger.warning("SubHelp network error on %s %s: %s", method, path, type(exc).__name__)
            return {
                "ok": False,
                "http_status": 0,
                "request_id": "",
                "data": None,
                "error": {"code": "network_timeout", "message": str(exc)[:120], "retryable": True},
                "retry_after_sec": 20,
                "network_error": True,
            }

    async def get_products(self) -> dict[str, Any]:
        return await self._request("GET", "/products", timeout_sec=15)

    async def check_code(self, product: str, code: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/codes/check",
            json_body={"product": product, "code": code.strip()},
            timeout_sec=20,
        )

    async def start_activation(
        self,
        *,
        product: str,
        code: str,
        account: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/activations",
            json_body={
                "product": product,
                "code": code.strip(),
                "account": account,
            },
            idempotency_key=idempotency_key,
            timeout_sec=45,
        )

    async def recover_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any]:
        return await self._request(
            "GET",
            "/activations/by-idempotency-key",
            idempotency_key=idempotency_key,
            timeout_sec=20,
        )

    async def get_activation(self, activation_id: str) -> dict[str, Any]:
        return await self._request(
            "GET",
            f"/activations/{activation_id}",
            timeout_sec=20,
        )
