import hashlib
import hmac
import json
import logging
import math
import time
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

import aiohttp

logger = logging.getLogger(__name__)


class BinanceGeoBlockError(RuntimeError):
    """Ошибка HTTP 451 от Binance при запросе с IP США."""


def parse_bulk_discounts(raw_json: str) -> list[dict[str, int]]:
    try:
        data = json.loads(raw_json or "[]")
        result = []
        for entry in data:
            mq = int(entry.get("min_qty", 0))
            pc = int(entry.get("price_cents", 0))
            if mq >= 2 and pc > 0:
                result.append({"min_qty": mq, "price_cents": pc})
        result.sort(key=lambda x: x["min_qty"])
        return result
    except Exception:
        return []


def calculate_order_pricing(
    item: dict[str, Any],
    quantity: int,
    settings: dict[str, str],
) -> dict[str, int]:
    qty = max(1, int(quantity))
    try:
        stars_per_usd = max(1, int(settings.get("stars_per_usd", "77") or "77"))
    except ValueError:
        stars_per_usd = 77
    try:
        rub_per_usd = max(1, int(settings.get("rub_per_usd", "95") or "95"))
    except ValueError:
        rub_per_usd = 95

    base_usd_cents = int(item.get("price_usd_cents") or 0)
    base_stars = int(item.get("price_stars") or 0)
    base_rub = int(item.get("price_rub") or 0)
    base_bonus = int(item.get("price_bonus_stars") or 0)

    unit_usd_cents = base_usd_cents
    discounts = parse_bulk_discounts(item.get("bulk_discounts_json") or "[]")
    discount_ratio = 1.0
    if base_usd_cents > 0 and discounts:
        for d in discounts:
            if qty >= d["min_qty"]:
                unit_usd_cents = d["price_cents"]
        discount_ratio = unit_usd_cents / base_usd_cents

    if unit_usd_cents > 0:
        unit_stars = (
            max(1, round(base_stars * discount_ratio))
            if base_stars > 0
            else max(1, math.ceil((unit_usd_cents / 100.0) * stars_per_usd))
        )
        unit_rub = (
            max(1, round(base_rub * discount_ratio))
            if base_rub > 0
            else max(1, math.ceil((unit_usd_cents / 100.0) * rub_per_usd))
        )
    else:
        unit_stars = base_stars
        unit_rub = base_rub
        if base_stars > 0:
            unit_usd_cents = max(1, round((base_stars / stars_per_usd) * 100))
        elif base_rub > 0:
            unit_usd_cents = max(1, round((base_rub / rub_per_usd) * 100))

    return {
        "quantity": qty,
        "unit_usd_cents": unit_usd_cents,
        "total_usd_cents": unit_usd_cents * qty,
        "unit_stars": unit_stars,
        "total_stars": unit_stars * qty,
        "unit_rub": unit_rub,
        "total_rub": unit_rub * qty,
        "unit_bonus": base_bonus,
        "total_bonus": base_bonus * qty,
    }


def decimal_to_milli(raw: str | int | float) -> int:
    """Точно конвертирует строку суммы (напр. '3.12500000') в целые тысячные (3125) без ошибок float."""
    try:
        dec = Decimal(str(raw).strip())
        return int((dec * Decimal(1000)).quantize(Decimal("1")))
    except (InvalidOperation, ValueError):
        return 0


def format_milli_usdt(milli: int) -> str:
    """3125 -> '3.125'."""
    return f"{milli / 1000:.3f}"


class BinanceClient:
    """
    Асинхронный Read-Only клиент официального Binance API:
    - GET /sapi/v1/pay/transactions (входящие переводы Binance UID / Binance Pay)
    - GET /sapi/v1/capital/deposit/hisrec (входящие депозиты USDT BEP-20 / TRC-20)
    """

    BASE_URL = "https://api.binance.com"

    def __init__(self, api_key: str, api_secret: str, proxy: str = ""):
        self.api_key = api_key.strip()
        self.api_secret = api_secret.strip()
        self.proxy = proxy.strip() or None

    def _sign_query(self, params: dict[str, Any]) -> str:
        clean = {k: v for k, v in params.items() if v is not None}
        clean["timestamp"] = int(time.time() * 1000)
        clean["recvWindow"] = 15000
        qs = urlencode(clean)
        sig = hmac.new(
            self.api_secret.encode("utf-8"),
            qs.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{qs}&signature={sig}"

    async def _signed_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        qs = self._sign_query(params or {})
        url = f"{self.BASE_URL}{path}?{qs}"
        headers = {"X-MBX-APIKEY": self.api_key}
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers, proxy=self.proxy) as resp:
                if resp.status == 451:
                    raise BinanceGeoBlockError(
                        "HTTP 451: Сервер находится в регионе США (заблокирован Binance). "
                        "Перенесите сервис на Render в Frankfurt (EU) или укажите европейский прокси в настройках Binance."
                    )
                text = await resp.text()
                try:
                    data = json.loads(text)
                except Exception:
                    raise RuntimeError(f"Binance HTTP {resp.status}: {text[:200]}")

                if resp.status >= 400:
                    code = data.get("code") if isinstance(data, dict) else resp.status
                    msg = data.get("msg") if isinstance(data, dict) else text[:200]
                    raise RuntimeError(f"Binance API error ({code}): {msg}")
                return data

    async def test_connection(self) -> dict[str, Any]:
        """Проверяет доступность api.binance.com, отсутствие геоблока (451) и валидность Read-Only ключа."""
        timeout = aiohttp.ClientTimeout(total=12)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"{self.BASE_URL}/api/v3/time", proxy=self.proxy
            ) as resp:
                if resp.status == 451:
                    raise BinanceGeoBlockError(
                        "HTTP 451: IP этого сервера заблокирован Binance (регион США). "
                        "Нужен регион Frankfurt (EU) на Render или европейский прокси."
                    )
                if resp.status != 200:
                    raise RuntimeError(f"Binance /api/v3/time HTTP {resp.status}")

        restrictions = await self._signed_get("/sapi/v1/account/apiRestrictions")
        return {
            "enableReading": bool(restrictions.get("enableReading", False)),
            "enableWithdrawals": bool(restrictions.get("enableWithdrawals", False)),
            "ipRestrict": bool(restrictions.get("ipRestrict", False)),
        }

    async def get_pay_incoming_usdt(self, start_time_ms: int) -> list[dict[str, Any]]:
        """Возвращает входящие переводы USDT через Binance Pay / Binance UID."""
        res = await self._signed_get(
            "/sapi/v1/pay/transactions",
            {"startTime": int(start_time_ms), "limit": 50},
        )
        rows = res.get("data", []) if isinstance(res, dict) else []
        incoming: list[dict[str, Any]] = []
        for tx in rows:
            if str(tx.get("currency", "")).upper() != "USDT":
                continue
            milli = decimal_to_milli(tx.get("amount", "0"))
            if milli <= 0:
                continue  # отрицательные значения — это исходящие переводы
            tx_id = str(tx.get("transactionId") or tx.get("orderId") or "").strip()
            if not tx_id:
                continue
            incoming.append(
                {
                    "tx_id": f"bpay:{tx_id}",
                    "provider": "binance_uid",
                    "amount_milli": milli,
                    "tx_time_ms": int(tx.get("transactionTime") or 0),
                }
            )
        return incoming

    async def get_deposit_usdt(
        self, network: str, start_time_ms: int
    ) -> list[dict[str, Any]]:
        """Возвращает зачисленные депозиты USDT по сети ('BSC' для BEP-20, 'TRX' для TRC-20)."""
        res = await self._signed_get(
            "/sapi/v1/capital/deposit/hisrec",
            {
                "coin": "USDT",
                "network": network,
                "startTime": int(start_time_ms),
                "limit": 50,
            },
        )
        rows = res if isinstance(res, list) else []
        deposits: list[dict[str, Any]] = []
        for tx in rows:
            # status 1 = Success, 6 = Credited but cannot withdraw (уже зачислено на баланс!)
            status = int(tx.get("status", -1))
            if status not in (1, 6):
                continue
            milli = decimal_to_milli(tx.get("amount", "0"))
            if milli <= 0:
                continue
            tx_hash = str(tx.get("txId") or tx.get("id") or "").strip()
            if not tx_hash:
                continue
            deposits.append(
                {
                    "tx_id": f"bdep:{tx_hash}",
                    "provider": f"binance_{network.lower()}",
                    "amount_milli": milli,
                    "tx_time_ms": int(tx.get("insertTime") or 0),
                }
            )
        return deposits


class CryptoBotClient:
    """Асинхронный клиент официального Crypto Pay API (@CryptoBot / @CryptoTestnetBot)."""

    def __init__(self, token: str, testnet: bool = False):
        self.token = token.strip()
        self.base_url = (
            "https://testnet-pay.crypt.bot/api"
            if testnet
            else "https://pay.crypt.bot/api"
        )

    async def _request(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        headers = {
            "Crypto-Pay-API-Token": self.token,
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{self.base_url}/{method}",
                headers=headers,
                json=payload or {},
            ) as resp:
                data = await resp.json()
                if not data.get("ok"):
                    err = data.get("error", {})
                    raise RuntimeError(f"CryptoBot API error: {err}")
                return data.get("result")

    async def get_me(self) -> dict[str, Any]:
        return await self._request("getMe")

    async def create_invoice(
        self,
        amount_usd: float,
        description: str,
        payload: str,
        expires_in: int = 3600,
    ) -> dict[str, Any]:
        req = {
            "currency_type": "fiat",
            "fiat": "USD",
            "accepted_assets": "USDT,TON,BTC,ETH,LTC,BNB,TRX,USDC",
            "amount": f"{max(0.01, amount_usd):.2f}",
            "description": description[:1024],
            "payload": payload[:4096],
            "allow_comments": False,
            "allow_anonymous": True,
            "expires_in": expires_in,
        }
        return await self._request("createInvoice", req)

    async def get_invoice_status(self, invoice_id: str | int) -> str:
        res = await self._request("getInvoices", {"invoice_ids": str(invoice_id)})
        items = res.get("items", []) if isinstance(res, dict) else res
        if not items:
            return "unknown"
        return str(items[0].get("status", "unknown"))


class CrystalPayClient:
    """
    Асинхронный клиент CrystalPay API v2 (https://api.crystalpay.io/v2) для автооплаты по СБП / картам / крипте.
    Авторизация через auth_login + auth_secret, подпись вебхуков: sha1(f"{id}:{salt}").
    """

    BASE_URL = "https://api.crystalpay.io/v2"

    def __init__(self, auth_login: str, auth_secret: str, salt: str = ""):
        self.auth_login = auth_login.strip()
        self.auth_secret = auth_secret.strip()
        self.salt = salt.strip()

    async def _post(self, endpoint: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "auth_login": self.auth_login,
            "auth_secret": self.auth_secret,
        }
        if payload:
            body.update(payload)

        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{self.BASE_URL}/{endpoint.lstrip('/')}",
                json=body,
                headers={"Content-Type": "application/json"},
            ) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text) if text else {}
                except Exception:
                    raise RuntimeError(f"CrystalPay HTTP {resp.status}: {text[:200]}")

                if resp.status >= 400 or data.get("error"):
                    errs = data.get("errors")
                    if isinstance(errs, list) and errs:
                        err_msg = "; ".join(str(e) for e in errs)
                    else:
                        err_msg = str(data.get("message") or data.get("error") or text[:200])
                    raise RuntimeError(f"CrystalPay API error: {err_msg}")
                return data

    async def get_me(self) -> dict[str, Any]:
        """Проверяет auth_login и auth_secret и возвращает данные кассы."""
        return await self._post("me/info/")

    async def create_invoice(
        self,
        amount_rub: int | float,
        description: str,
        extra: str,
        redirect_url: str = "",
        callback_url: str = "",
        lifetime: int = 60,
    ) -> dict[str, Any]:
        """Создаёт счёт в RUB и возвращает invoice_id + url на страницу оплаты (СБП и др.)."""
        req: dict[str, Any] = {
            "amount": round(float(amount_rub), 2),
            "amount_currency": "RUB",
            "type": "purchase",
            "lifetime": max(1, min(4320, int(lifetime))),
            "description": description[:255],
            "extra": extra[:255],
        }
        if redirect_url:
            req["redirect_url"] = redirect_url
        if callback_url:
            req["callback_url"] = callback_url

        data = await self._post("invoice/create/", req)
        inv_id = str(data.get("id") or "").strip()
        pay_url = str(data.get("url") or "").strip()
        if not inv_id or not pay_url:
            raise RuntimeError(f"CrystalPay вернул неполный ответ: {data}")
        return {
            "invoice_id": inv_id,
            "url": pay_url,
            "raw": data,
        }

    async def get_invoice_state(self, invoice_id: str) -> str:
        """Возвращает состояние инвойса: payed / notpayed / processing / wrongamount / failed."""
        inv_id = str(invoice_id).strip()
        if not inv_id:
            return "unknown"
        data = await self._post("invoice/info/", {"id": inv_id})
        return str(data.get("state") or "unknown").strip().lower()

    @staticmethod
    def verify_callback_signature(invoice_id: str, signature: str, salt: str) -> bool:
        """Проверяет SHA-1 подпись callback-уведомления: sha1(f'{invoice_id}:{salt}')."""
        if not invoice_id or not signature or not salt:
            return False
        raw = f"{invoice_id.strip()}:{salt.strip()}"
        expected = hashlib.sha1(raw.encode("utf-8")).hexdigest().lower()
        return hmac.compare_digest(expected, signature.strip().lower())
