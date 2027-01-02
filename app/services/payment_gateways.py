import hashlib
import hmac
import json
import logging
import math
import time
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

import aiohttp

from app.config import DEFAULT_MAX_TX_RUB, DEFAULT_PLATEGA_API_URL
from app.emojis import fmt_usd
from app.services.exchange_rate import (
    compute_favorable_rub_rate,
    parse_live_base_rate,
    parse_markup_pct,
)

logger = logging.getLogger(__name__)


def get_rub_per_usd(settings: dict[str, str]) -> int:
    """
    Возвращает актуальный курс RUB за $1.
    Если включён авто-курс и есть сохранённый рыночный курс — считает рынок + наценка (округление вверх).
    Иначе использует ручной rub_per_usd.
    """
    if settings.get("auto_rub_rate") == "1":
        live_base = parse_live_base_rate(settings)
        if live_base is not None:
            return compute_favorable_rub_rate(live_base, parse_markup_pct(settings))
    try:
        return max(1, int(settings.get("rub_per_usd", "95") or "95"))
    except ValueError:
        return 95


def get_max_tx_rub(settings: dict[str, str]) -> int:
    try:
        return max(100, int(settings.get("max_tx_rub", str(DEFAULT_MAX_TX_RUB)) or str(DEFAULT_MAX_TX_RUB)))
    except ValueError:
        return DEFAULT_MAX_TX_RUB


def rub_for_usd_cents(usd_cents: int, settings: dict[str, str]) -> int:
    """Точный пересчёт USD-центов в целые рубли (с округлением вверх)."""
    if usd_cents <= 0:
        return 0
    rub_per_usd = get_rub_per_usd(settings)
    return max(1, (int(usd_cents) * rub_per_usd + 99) // 100)


def get_max_topup_usd_cents(settings: dict[str, str]) -> int:
    """Максимальная сумма пополнения в USD-центах, не превышающая лимит max_tx_rub."""
    max_rub = get_max_tx_rub(settings)
    rub_per_usd = get_rub_per_usd(settings)
    return (max_rub * 100) // rub_per_usd


def max_qty_within_rub_limit(
    item: dict[str, Any],
    settings: dict[str, str],
    hard_cap: int,
) -> int:
    """Возвращает максимальное количество шт. (<= hard_cap), при котором итог в ₽ <= max_tx_rub."""
    cap = max(0, int(hard_cap))
    if cap == 0:
        return 0

    max_rub = get_max_tx_rub(settings)
    base_pricing = calculate_order_pricing(item, 1, settings)
    if base_pricing["unit_rub"] <= 0:
        return cap

    discounts = parse_bulk_discounts(item.get("bulk_discounts_json") or "[]")
    # Проверяем границы по каждому оптовому тарифу:
    # На каждом диапазоне [tier_start, tier_end] unit_rub постоянен.
    tier_starts = [1] + [d["min_qty"] for d in discounts if 1 < d["min_qty"] <= cap]
    tier_starts = sorted(set(tier_starts))

    best_qty = 0
    for idx, start_q in enumerate(tier_starts):
        end_q = (tier_starts[idx + 1] - 1) if (idx + 1 < len(tier_starts)) else cap
        end_q = min(end_q, cap)
        if start_q > end_q:
            continue
        p = calculate_order_pricing(item, start_q, settings)
        u_rub = p["unit_rub"]
        if u_rub <= 0:
            best_qty = max(best_qty, end_q)
            continue
        fit_q = min(end_q, max_rub // u_rub)
        if fit_q >= start_q:
            best_qty = max(best_qty, fit_q)
    return best_qty


def format_rub(amount: int) -> str:
    """10000 -> '10 000 ₽'."""
    return f"{int(amount):,} ₽".replace(",", " ")


def format_usd_with_rub(
    usd_cents: int,
    settings: dict[str, str],
    rub_override: int | None = None,
) -> str:
    """Форматирует USD-центы с рублёвым эквивалентом в скобках: '$0.00 (0 ₽)', '$12 (1 140 ₽)'."""
    rub = (
        int(rub_override)
        if rub_override is not None and int(rub_override) >= 0
        else rub_for_usd_cents(usd_cents, settings)
    )
    return f"{fmt_usd(usd_cents)} ({format_rub(rub)})"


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
    rub_per_usd = get_rub_per_usd(settings)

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
            else rub_for_usd_cents(unit_usd_cents, settings)
        )
    else:
        unit_stars = base_stars
        unit_rub = base_rub
        if base_stars > 0:
            unit_usd_cents = max(1, round((base_stars / stars_per_usd) * 100))
            if unit_rub <= 0:
                unit_rub = rub_for_usd_cents(unit_usd_cents, settings)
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
        target_net = network.strip().upper()
        deposits: list[dict[str, Any]] = []
        for tx in rows:
            # status 1 = Success, 6 = Credited but cannot withdraw (уже зачислено на баланс!)
            status = int(tx.get("status", -1))
            if status not in (1, 6):
                continue
            tx_coin = str(tx.get("coin") or "USDT").strip().upper()
            if tx_coin != "USDT":
                continue
            tx_net = str(tx.get("network") or "").strip().upper()
            if tx_net and tx_net != target_net:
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
                    "provider": f"binance_{target_net.lower()}",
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
                raw_text = await resp.text()
                try:
                    data = json.loads(raw_text) if raw_text else {}
                except Exception:
                    raise RuntimeError(
                        f"CryptoBot API HTTP {resp.status}: {raw_text[:200]}"
                    )
                if resp.status >= 400 or not data.get("ok"):
                    err = data.get("error", raw_text[:200])
                    raise RuntimeError(f"CryptoBot API error (HTTP {resp.status}): {err}")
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


def verify_platega_webhook_headers(
    headers: Mapping[str, str],
    expected_merchant_id: str,
    expected_api_secret: str,
) -> bool:
    """Сверяет заголовки X-MerchantId и X-Secret вебхука Platega (без учёта регистра имён)."""
    exp_mid = (expected_merchant_id or "").strip()
    exp_sec = (expected_api_secret or "").strip()
    if not exp_mid or not exp_sec:
        return False

    lower_map = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    got_mid = lower_map.get("x-merchantid", "")
    got_sec = lower_map.get("x-secret", "")
    if not got_mid or not got_sec:
        return False

    return hmac.compare_digest(got_mid, exp_mid) and hmac.compare_digest(
        got_sec, exp_sec
    )


class PlategaClient:
    """Асинхронный клиент Platega API (универсальная пейформа v2, статус транзакции, балансы)."""

    def __init__(
        self,
        merchant_id: str,
        api_secret: str,
        base_url: str = DEFAULT_PLATEGA_API_URL,
    ):
        self.merchant_id = merchant_id.strip()
        self.api_secret = api_secret.strip()
        self.base_url = (base_url or DEFAULT_PLATEGA_API_URL).strip().rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {
            "X-MerchantId": self.merchant_id,
            "X-Secret": self.api_secret,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            kwargs: dict[str, Any] = {"headers": self._headers()}
            if payload is not None:
                kwargs["json"] = payload
            async with session.request(method.upper(), url, **kwargs) as resp:
                text = await resp.text()
                data: Any = None
                if text:
                    try:
                        data = json.loads(text)
                    except Exception:
                        data = None
                if resp.status == 401:
                    raise RuntimeError(
                        "Platega HTTP 401: Неверная пара X-MerchantId / X-Secret"
                    )
                if resp.status >= 400:
                    detail = ""
                    if isinstance(data, dict):
                        detail = str(
                            data.get("message")
                            or data.get("error")
                            or data.get("title")
                            or data.get("detail")
                            or text[:300]
                        )
                    else:
                        detail = text[:300]
                    raise RuntimeError(f"Platega API HTTP {resp.status}: {detail}")
                return data if data is not None else {}

    async def get_balances(self) -> list[dict[str, Any]]:
        """GET /balance/all — проверка авторизации и получение текущих балансов мерчанта."""
        res = await self._request("GET", "/balance/all")
        if isinstance(res, list):
            return [r for r in res if isinstance(r, dict)]
        if isinstance(res, dict) and isinstance(res.get("balances"), list):
            return [r for r in res["balances"] if isinstance(r, dict)]
        return []

    def build_universal_payload(
        self,
        *,
        amount_rub: int | float,
        description: str,
        payload: str,
        user_id: int,
        return_url: str = "",
        failed_url: str = "",
        currency: str = "RUB",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "paymentDetails": {
                "amount": amount_rub,
                "currency": currency,
            },
            "description": (description or "Оплата заказа")[:255],
            "payload": (payload or "")[:255],
            "metadata": {
                "user_email": f"{int(user_id)}@telegram.org",
            },
        }
        if return_url:
            body["return"] = return_url
        if failed_url:
            body["failedUrl"] = failed_url
        return body

    async def create_universal_transaction(
        self,
        *,
        amount_rub: int | float,
        description: str,
        payload: str,
        user_id: int,
        return_url: str = "",
        failed_url: str = "",
        currency: str = "RUB",
    ) -> dict[str, Any]:
        """POST /v2/transaction/process — универсальная пейформа с выбором способа оплаты."""
        body = self.build_universal_payload(
            amount_rub=amount_rub,
            description=description,
            payload=payload,
            user_id=user_id,
            return_url=return_url,
            failed_url=failed_url,
            currency=currency,
        )
        res = await self._request("POST", "/v2/transaction/process", payload=body)
        if not isinstance(res, dict):
            raise RuntimeError(f"Platega unexpected response: {res!r}")
        tx_id = str(res.get("transactionId") or res.get("id") or "").strip()
        pay_url = str(res.get("url") or res.get("redirect") or "").strip()
        if not tx_id or not pay_url:
            raise RuntimeError(f"Platega не вернула transactionId/url: {res}")
        return {
            "transaction_id": tx_id,
            "pay_url": pay_url,
            "status": str(res.get("status") or "PENDING").upper(),
            "expires_in": str(res.get("expiresIn") or ""),
            "raw": res,
        }

    async def get_transaction(self, transaction_id: str) -> dict[str, Any]:
        """GET /transaction/{transactionId} — актуальный статус и детали платежа."""
        tid = transaction_id.strip()
        res = await self._request("GET", f"/transaction/{tid}")
        return res if isinstance(res, dict) else {}
