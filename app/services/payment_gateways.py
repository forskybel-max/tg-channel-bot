import logging
import math
import json
from typing import Any
import aiohttp

logger = logging.getLogger(__name__)


def parse_bulk_discounts(raw_json: str) -> list[dict[str, int]]:
    """
    Парсит JSON оптовых скидок вида [{"min_qty": 10, "price_cents": 270}, ...]
    и возвращает отсортированный по min_qty список.
    """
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
    """
    Рассчитывает цену за 1 шт. и итоговую стоимость с учётом оптовых скидок и курсов валют.
    Возвращает словарь с unit_usd_cents, total_usd_cents, unit_stars, total_stars,
    unit_rub, total_rub, unit_bonus, total_bonus.
    """
    qty = max(1, int(quantity))
    try:
        stars_per_usd = max(1, int(settings.get("stars_per_usd", "55") or "55"))
    except ValueError:
        stars_per_usd = 55
    try:
        rub_per_usd = max(1, int(settings.get("rub_per_usd", "95") or "95"))
    except ValueError:
        rub_per_usd = 95

    base_usd_cents = int(item.get("price_usd_cents") or 0)
    base_stars = int(item.get("price_stars") or 0)
    base_rub = int(item.get("price_rub") or 0)
    base_bonus = int(item.get("price_bonus_stars") or 0)

    # Применяем оптовую скидку по USD цене (если задана)
    unit_usd_cents = base_usd_cents
    discounts = parse_bulk_discounts(item.get("bulk_discounts_json") or "[]")
    discount_ratio = 1.0
    if base_usd_cents > 0 and discounts:
        for d in discounts:
            if qty >= d["min_qty"]:
                unit_usd_cents = d["price_cents"]
        discount_ratio = unit_usd_cents / base_usd_cents

    # Авто-пересчёт недостающих валют из USD или Stars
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
        """Возвращает 'active' | 'paid' | 'expired' | 'unknown'."""
        res = await self._request("getInvoices", {"invoice_ids": str(invoice_id)})
        items = res.get("items", []) if isinstance(res, dict) else res
        if not items:
            return "unknown"
        return str(items[0].get("status", "unknown"))
