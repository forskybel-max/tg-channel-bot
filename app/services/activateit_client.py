import logging
import re
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

ACTIVATEIT_BASE_URL = "https://redeem.activateit.online/api/v1"

_BACKUP8_RE = re.compile(r"^[\s-]*(?:[0-9][\s-]*){8}$")

ACTIVATEIT_SUCCESS_STATES = {"activated", "link_ready"}
ACTIVATEIT_FAILED_STATES = {"failed", "sub_failed", "cancelled", "bad_login", "verify"}
ACTIVATEIT_TERMINAL_STATES = ACTIVATEIT_SUCCESS_STATES | ACTIVATEIT_FAILED_STATES


def build_activateit_account_payload(
    creds: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """
    Собирает payload для POST https://redeem.activateit.online/api/v1/orders.
    Формат:
      - TOTP: {"accounts": [{"email": ..., "password": ..., "totp": ...}]}
      - 2 резервных кода: {"accounts": [{"email": ..., "password": ...}], "method": "backup", "codes": [c1, c2]}
    """
    email = str(creds.get("email") or "").strip()
    password = str(creds.get("password") or "")
    twofa = str(creds.get("twofa") or "").strip()
    backup2 = str(creds.get("backupCode2") or "").strip()

    if not email or not password or not twofa:
        return None, "missing_creds"

    is_backup8 = bool(_BACKUP8_RE.match(twofa))
    if is_backup8:
        if not backup2 or not _BACKUP8_RE.match(backup2):
            return None, "backup_code2_required"
        c1 = re.sub(r"[\s-]", "", twofa)
        c2 = re.sub(r"[\s-]", "", backup2)
        return {
            "accounts": [{"email": email, "password": password}],
            "method": "backup",
            "codes": [c1, c2],
        }, ""

    clean_totp = re.sub(r"[\s-]", "", twofa).upper()
    return {
        "accounts": [{"email": email, "password": password, "totp": clean_totp}],
    }, ""


def describe_activateit_reason(
    state: str,
    reason_code: str = "",
    raw_message: str = "",
) -> tuple[str, str, bool]:
    """
    Возвращает (краткая_причина_ru, решение_html, show_profile_guide_btn)
    для карточки ошибки ActivateIt.
    """
    st = (state or "").strip().lower()
    code = (reason_code or "").strip().lower()
    msg_l = (raw_message or "").strip().lower()

    if st == "bad_login" or any(k in code for k in ("password", "bad_login", "auth")) or "password" in msg_l:
        return (
            "Неверный логин или пароль от Google-аккаунта.",
            "Проверьте правильность почты и пароля (без лишних пробелов) и повторите заказ.",
            False,
        )

    if st == "verify" or any(k in code for k in ("2fa", "totp", "verify", "otp", "backup")) or "2fa" in msg_l:
        return (
            "Google не принял код 2FA или запросил подтверждение.",
            'В <a href="https://myaccount.google.com/two-step-verification/authenticator">'
            "myaccount.google.com/two-step-verification/authenticator</a> проверьте/обновите "
            "секретный ключ или войдите вручную и повторите заказ.",
            False,
        )

    if any(k in code for k in ("payment_profile", "billing", "profile")) or "payment" in msg_l:
        return (
            "На аккаунте уже есть платёжный профиль.",
            'Закройте его в <a href="https://pay.google.com">pay.google.com</a> '
            "(Настройки → Закрыть платёжный профиль) и повторите, либо возьмите чистый Gmail.",
            True,
        )

    if st == "sub_failed" or any(k in code for k in ("ineligible", "already_subscribed", "offer")):
        return (
            "Предложение Google AI недоступно для этого аккаунта.",
            "На аккаунте уже есть активная подписка или ограничение региона/возраста. "
            "Попробуйте другой чистый Gmail-аккаунт.",
            True,
        )

    if st == "cancelled":
        return (
            "Активация отменена.",
            "Средства уже возвращены на ваш внутренний баланс. Можете оформить заказ повторно.",
            False,
        )

    label = code or st
    return (
        f"Активация отклонена ({label})." if label else "Активация не смогла завершиться.",
        "Проверьте настройки 2FA и отсутствие старого платёжного профиля на аккаунте, "
        "либо обратитесь в поддержку — средства уже вернулись на баланс.",
        False,
    )


class ActivateItClient:
    """Асинхронный клиент веб-активатора https://redeem.activateit.online/api/v1."""

    def __init__(self, base_url: str = ACTIVATEIT_BASE_URL):
        self.base_url = base_url.rstrip("/")

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout_sec: int = 30,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0",
        }
        if json_body is not None:
            headers["Content-Type"] = "application/json"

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
                        body = {"error": "invalid_json", "message": text[:200]}

                    if not isinstance(body, dict):
                        body = {"error": "invalid_response"}

                    ok = 200 <= http_status < 300 and not body.get("error")
                    retry_sec = 15
                    if body.get("retry"):
                        try:
                            retry_sec = max(5, int(body["retry"]))
                        except (ValueError, TypeError):
                            pass

                    return {
                        "ok": ok,
                        "http_status": http_status,
                        "data": body,
                        "error_code": str(body.get("error") or ""),
                        "error_message": str(body.get("message") or body.get("detail") or ""),
                        "retry_after_sec": retry_sec,
                        "network_error": False,
                    }
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            logger.warning("ActivateIt network error on %s %s: %s", method, path, type(exc).__name__)
            return {
                "ok": False,
                "http_status": 0,
                "data": {},
                "error_code": "network_timeout",
                "error_message": str(exc)[:120],
                "retry_after_sec": 20,
                "network_error": True,
            }

    async def get_status(self) -> dict[str, Any]:
        return await self._request("GET", "/status", timeout_sec=15)

    async def check_key(self, key: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/key",
            json_body={"key": key.strip()},
            timeout_sec=20,
        )

    async def start_activation(
        self,
        *,
        key: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        body = {"key": key.strip(), **payload}
        return await self._request(
            "POST",
            "/orders",
            json_body=body,
            timeout_sec=45,
        )

    async def get_order(self, order_id: str) -> dict[str, Any]:
        return await self._request(
            "GET",
            f"/orders/{order_id}",
            timeout_sec=20,
        )

    async def list_orders(self, key: str, q: str = "", page: int = 1, size: int = 20) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/orders/list",
            json_body={"key": key.strip(), "q": q, "page": page, "size": size},
            timeout_sec=20,
        )
