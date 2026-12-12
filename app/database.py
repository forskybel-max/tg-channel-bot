import random
import secrets
import ssl
import string
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse
import asyncpg

from app.config import DEFAULT_INFO_TEXT, DEFAULT_WELCOME_TEXT

ALLOWED_ITEM_FIELDS = {
    "category_id",
    "title",
    "description",
    "cover_photo_id",
    "icon_emoji_id",
    "content_text",
    "instruction_text",
    "file_id",
    "file_type",
    "copy_snippet",
    "stock_mode",
    "subhelp_product",
    "is_paid",
    "price_usd_cents",
    "price_rub",
    "price_stars",
    "price_bonus_stars",
    "bulk_discounts_json",
    "is_active",
    "sort_order",
}

ORDER_CODE_ALPHABET = "0123456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def generate_order_code(length: int = 4) -> str:
    return "".join(secrets.choice(ORDER_CODE_ALPHABET) for _ in range(length))


class Database:
    def __init__(self, database_url: str):
        self.database_url = database_url
        self.pool: asyncpg.Pool | None = None
        self._settings_cache: dict[str, str] | None = None
        self._settings_cache_ts: float = 0.0

    async def connect(self) -> None:
        parsed = urlparse(self.database_url)
        host = (parsed.hostname or "").lower()
        is_local = host in ("localhost", "127.0.0.1", "::1")

        ssl_ctx: ssl.SSLContext | None = None
        if not is_local:
            ssl_ctx = ssl.create_default_context()
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE

        self.pool = await asyncpg.create_pool(
            dsn=self.database_url,
            min_size=1,
            max_size=10,
            statement_cache_size=0,
            command_timeout=30,
            ssl=ssl_ctx,
        )

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    def _require_pool(self) -> asyncpg.Pool:
        if self.pool is None:
            raise RuntimeError(
                "Database pool is not initialized. Call await db.connect() first."
            )
        return self.pool

    async def init_schema(
        self, default_channel_id: str = "", default_channel_url: str = ""
    ) -> None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT DEFAULT '',
                    full_name TEXT DEFAULT '',
                    source_param TEXT DEFAULT '',
                    referred_by BIGINT REFERENCES users(user_id) ON DELETE SET NULL,
                    ref_rewarded BOOLEAN NOT NULL DEFAULT FALSE,
                    balance_cents INTEGER NOT NULL DEFAULT 0,
                    bonus_stars INTEGER NOT NULL DEFAULT 0,
                    referrals_count INTEGER NOT NULL DEFAULT 0,
                    paid_orders_count INTEGER NOT NULL DEFAULT 0,
                    is_blocked BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_active_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                ALTER TABLE users
                    ADD COLUMN IF NOT EXISTS referred_by BIGINT REFERENCES users(user_id) ON DELETE SET NULL,
                    ADD COLUMN IF NOT EXISTS ref_rewarded BOOLEAN NOT NULL DEFAULT FALSE,
                    ADD COLUMN IF NOT EXISTS balance_cents INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS bonus_stars INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS referrals_count INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS paid_orders_count INTEGER NOT NULL DEFAULT 0;

                CREATE TABLE IF NOT EXISTS categories (
                    id SERIAL PRIMARY KEY,
                    title TEXT NOT NULL,
                    section TEXT NOT NULL DEFAULT 'guides',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                CREATE TABLE IF NOT EXISTS items (
                    id SERIAL PRIMARY KEY,
                    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    cover_photo_id TEXT NOT NULL DEFAULT '',
                    content_text TEXT NOT NULL DEFAULT '',
                    instruction_text TEXT NOT NULL DEFAULT '',
                    file_id TEXT NOT NULL DEFAULT '',
                    file_type TEXT NOT NULL DEFAULT '',
                    copy_snippet TEXT NOT NULL DEFAULT '',
                    stock_mode TEXT NOT NULL DEFAULT 'unlimited',
                    is_paid BOOLEAN NOT NULL DEFAULT FALSE,
                    price_usd_cents INTEGER NOT NULL DEFAULT 0,
                    price_rub INTEGER NOT NULL DEFAULT 0,
                    price_stars INTEGER NOT NULL DEFAULT 0,
                    price_bonus_stars INTEGER NOT NULL DEFAULT 0,
                    bulk_discounts_json TEXT NOT NULL DEFAULT '[]',
                    claims_count INTEGER NOT NULL DEFAULT 0,
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                ALTER TABLE items
                    ADD COLUMN IF NOT EXISTS icon_emoji_id TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS stock_mode TEXT NOT NULL DEFAULT 'unlimited',
                    ADD COLUMN IF NOT EXISTS subhelp_product TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS price_usd_cents INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS instruction_text TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS price_bonus_stars INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS bulk_discounts_json TEXT NOT NULL DEFAULT '[]';

                CREATE TABLE IF NOT EXISTS user_items (
                    user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                    access_type TEXT NOT NULL DEFAULT 'free',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (user_id, item_id)
                );

                CREATE TABLE IF NOT EXISTS orders (
                    id SERIAL PRIMARY KEY,
                    order_code TEXT NOT NULL DEFAULT '',
                    order_type TEXT NOT NULL DEFAULT 'item',
                    user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    item_id INTEGER REFERENCES items(id) ON DELETE CASCADE,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    payment_method TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    currency TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    external_invoice_id TEXT NOT NULL DEFAULT '',
                    delivered_payload TEXT NOT NULL DEFAULT '',
                    receipt_file_id TEXT NOT NULL DEFAULT '',
                    receipt_file_type TEXT NOT NULL DEFAULT '',
                    receipt_note TEXT NOT NULL DEFAULT '',
                    reviewed_by BIGINT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                ALTER TABLE orders
                    ADD COLUMN IF NOT EXISTS order_code TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS order_type TEXT NOT NULL DEFAULT 'item',
                    ADD COLUMN IF NOT EXISTS quantity INTEGER NOT NULL DEFAULT 1,
                    ADD COLUMN IF NOT EXISTS expected_amount_milli BIGINT NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ,
                    ADD COLUMN IF NOT EXISTS invoice_chat_id BIGINT,
                    ADD COLUMN IF NOT EXISTS invoice_message_id BIGINT,
                    ADD COLUMN IF NOT EXISTS external_invoice_id TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS delivered_payload TEXT NOT NULL DEFAULT '';

                CREATE TABLE IF NOT EXISTS used_payment_txs (
                    tx_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                CREATE TABLE IF NOT EXISTS item_stock (
                    id SERIAL PRIMARY KEY,
                    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                    payload TEXT NOT NULL,
                    is_sold BOOLEAN NOT NULL DEFAULT FALSE,
                    sold_to_user_id BIGINT REFERENCES users(user_id) ON DELETE SET NULL,
                    order_id INTEGER REFERENCES orders(id) ON DELETE SET NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    sold_at TIMESTAMPTZ
                );

                CREATE TABLE IF NOT EXISTS bonus_transactions (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    amount INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    related_user_id BIGINT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                CREATE TABLE IF NOT EXISTS activation_jobs (
                    id SERIAL PRIMARY KEY,
                    job_code TEXT NOT NULL DEFAULT '',
                    order_id INTEGER REFERENCES orders(id) ON DELETE CASCADE,
                    user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    item_id INTEGER REFERENCES items(id) ON DELETE SET NULL,
                    product TEXT NOT NULL DEFAULT 'gemini',
                    account_email TEXT NOT NULL DEFAULT '',
                    encrypted_creds TEXT NOT NULL DEFAULT '',
                    cdk_code TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT 'subhelp',
                    idempotency_key TEXT NOT NULL UNIQUE,
                    subhelp_activation_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    reason_code TEXT NOT NULL DEFAULT '',
                    reason_message TEXT NOT NULL DEFAULT '',
                    retryable BOOLEAN NOT NULL DEFAULT FALSE,
                    refund_cents INTEGER NOT NULL DEFAULT 0,
                    refunded BOOLEAN NOT NULL DEFAULT FALSE,
                    status_chat_id BIGINT,
                    status_message_id BIGINT,
                    next_poll_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                ALTER TABLE activation_jobs
                    ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'subhelp';

                CREATE INDEX IF NOT EXISTS idx_users_referred_by ON users(referred_by);
                CREATE INDEX IF NOT EXISTS idx_items_category_id ON items(category_id);
                CREATE INDEX IF NOT EXISTS idx_items_paid_active ON items(is_paid, is_active, sort_order);
                CREATE INDEX IF NOT EXISTS idx_items_bonus_stars ON items(price_bonus_stars) WHERE is_active = TRUE AND price_bonus_stars > 0;
                CREATE INDEX IF NOT EXISTS idx_item_stock_avail ON item_stock(item_id, id) WHERE is_sold = FALSE;
                CREATE INDEX IF NOT EXISTS idx_item_stock_order ON item_stock(order_id);
                CREATE INDEX IF NOT EXISTS idx_user_items_item_id ON user_items(item_id);
                CREATE INDEX IF NOT EXISTS idx_orders_user_id ON orders(user_id);
                CREATE INDEX IF NOT EXISTS idx_orders_item_id ON orders(item_id);
                CREATE INDEX IF NOT EXISTS idx_orders_code ON orders(order_code);
                CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_bonus_tx_user_id ON bonus_transactions(user_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_activation_jobs_poll ON activation_jobs(status, next_poll_at);
                CREATE INDEX IF NOT EXISTS idx_activation_jobs_order ON activation_jobs(order_id);
                CREATE INDEX IF NOT EXISTS idx_activation_jobs_user ON activation_jobs(user_id, created_at DESC);

                ALTER TABLE bot_settings ENABLE ROW LEVEL SECURITY;
                ALTER TABLE users ENABLE ROW LEVEL SECURITY;
                ALTER TABLE categories ENABLE ROW LEVEL SECURITY;
                ALTER TABLE items ENABLE ROW LEVEL SECURITY;
                ALTER TABLE item_stock ENABLE ROW LEVEL SECURITY;
                ALTER TABLE user_items ENABLE ROW LEVEL SECURITY;
                ALTER TABLE orders ENABLE ROW LEVEL SECURITY;
                ALTER TABLE used_payment_txs ENABLE ROW LEVEL SECURITY;
                ALTER TABLE bonus_transactions ENABLE ROW LEVEL SECURITY;
                ALTER TABLE activation_jobs ENABLE ROW LEVEL SECURITY;
                """
            )

            defaults = {
                "welcome_text": DEFAULT_WELCOME_TEXT,
                "welcome_photo_id": "",
                "info_text": DEFAULT_INFO_TEXT,
                "require_sub": "1" if default_channel_id else "0",
                "channel_id": default_channel_id,
                "channel_url": default_channel_url,
                "show_users_count": "0",
                "show_paid_section": "1",
                "show_profile_in_home": "1",
                "use_custom_emoji": "1",
                "enable_stars": "1",
                "enable_balance": "1",
                "enable_cryptobot": "0",
                "cryptobot_token": "",
                "cryptobot_testnet": "0",
                "enable_crystalpay": "0",
                "crystalpay_login": "",
                "crystalpay_secret": "",
                "crystalpay_salt": "",
                "enable_trc20": "0",
                "trc20_address": "",
                "enable_bep20": "0",
                "bep20_address": "",
                "enable_binance_uid": "0",
                "binance_uid": "",
                "binance_api_key": "",
                "binance_api_secret": "",
                "binance_proxy": "",
                "binance_invoice_ttl_min": "30",
                "subhelp_api_key": "",
                "subhelp_profile_guide_url": "https://pay.google.com",
                "enable_manual_pay": "0",
                "payment_requisites": "",
                "payment_instructions": (
                    "Переведите точную сумму по реквизитам выше, затем нажмите "
                    "<b>«✅ Я оплатил»</b> и отправьте скриншот чека."
                ),
                "stars_per_usd": "77",
                "rub_per_usd": "95",
                "ref_join_bonus": "1",
                "ref_first_buy_bonus": "15",
                "ref_repeat_buy_bonus": "5",
                "self_first_buy_bonus": "20",
                "self_repeat_buy_bonus": "5",
                "bonus_banner_photo_id": "",
            }
            for k, v in defaults.items():
                await conn.execute(
                    "INSERT INTO bot_settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING",
                    k,
                    v,
                )

    # --- Настройки (с in-memory кэшем на 60 сек) ---

    async def get_setting(self, key: str, default: str = "") -> str:
        settings = await self.get_all_settings()
        return settings.get(key, default)

    async def get_all_settings(self) -> dict[str, str]:
        now = time.monotonic()
        if self._settings_cache is not None and (now - self._settings_cache_ts) < 60.0:
            return dict(self._settings_cache)

        pool = self._require_pool()
        rows = await pool.fetch("SELECT key, value FROM bot_settings")
        data = {r["key"]: r["value"] for r in rows}
        self._settings_cache = data
        self._settings_cache_ts = now
        return dict(data)

    async def set_setting(self, key: str, value: str) -> None:
        pool = self._require_pool()
        await pool.execute(
            """
            INSERT INTO bot_settings (key, value) VALUES ($1, $2)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """,
            key,
            value,
        )
        self._settings_cache = None

    # --- Пользователи, Баланс, Профиль и Рефералка ---

    async def upsert_user(
        self,
        user_id: int,
        username: str,
        full_name: str,
        source_param: str = "",
        referrer_id: int | None = None,
    ) -> bool:
        pool = self._require_pool()
        valid_ref: int | None = None
        if referrer_id and referrer_id != user_id:
            exists = await pool.fetchval(
                "SELECT 1 FROM users WHERE user_id = $1", referrer_id
            )
            if exists:
                valid_ref = referrer_id

        row = await pool.fetchrow(
            """
            INSERT INTO users (
                user_id, username, full_name, source_param, referred_by, is_blocked, last_active_at
            )
            VALUES ($1, $2, $3, $4, $5, FALSE, NOW())
            ON CONFLICT (user_id) DO UPDATE SET
                username = EXCLUDED.username,
                full_name = EXCLUDED.full_name,
                referred_by = COALESCE(users.referred_by, EXCLUDED.referred_by),
                is_blocked = FALSE,
                last_active_at = NOW()
            RETURNING (xmax = 0) AS is_new
            """,
            user_id,
            username or "",
            full_name or "",
            source_param or "",
            valid_ref,
        )
        return bool(row["is_new"]) if row else False

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        pool = self._require_pool()
        row = await pool.fetchrow("SELECT * FROM users WHERE user_id = $1", user_id)
        return dict(row) if row else None

    async def adjust_user_balance(self, user_id: int, delta_cents: int) -> int | None:
        pool = self._require_pool()
        new_bal = await pool.fetchval(
            """
            UPDATE users
            SET balance_cents = GREATEST(0, balance_cents + $2)
            WHERE user_id = $1
            RETURNING balance_cents
            """,
            user_id,
            int(delta_cents),
        )
        return int(new_bal) if new_bal is not None else None

    async def process_referral_join(self, user_id: int) -> dict[str, Any] | None:
        pool = self._require_pool()
        settings = await self.get_all_settings()
        try:
            join_bonus = max(0, int(settings.get("ref_join_bonus", "1") or "1"))
        except ValueError:
            join_bonus = 1

        async with pool.acquire() as conn:
            async with conn.transaction():
                u = await conn.fetchrow(
                    """
                    SELECT user_id, username, full_name, referred_by, ref_rewarded
                    FROM users
                    WHERE user_id = $1
                    FOR UPDATE
                    """,
                    user_id,
                )
                if not u or u["ref_rewarded"] or not u["referred_by"]:
                    return None

                referrer_id = int(u["referred_by"])
                if referrer_id == user_id:
                    return None

                await conn.execute(
                    "UPDATE users SET ref_rewarded = TRUE WHERE user_id = $1",
                    user_id,
                )
                await conn.execute(
                    """
                    UPDATE users
                    SET bonus_stars = bonus_stars + $2,
                        referrals_count = referrals_count + 1
                    WHERE user_id = $1
                    """,
                    referrer_id,
                    join_bonus,
                )
                if join_bonus > 0:
                    await conn.execute(
                        """
                        INSERT INTO bonus_transactions (user_id, amount, reason, related_user_id)
                        VALUES ($1, $2, 'ref_join', $3)
                        """,
                        referrer_id,
                        join_bonus,
                        user_id,
                    )
                return {
                    "referrer_id": referrer_id,
                    "bonus": join_bonus,
                    "friend_id": user_id,
                    "friend_username": u["username"] or "",
                    "friend_name": u["full_name"] or "",
                }

    async def process_purchase_bonuses(self, buyer_id: int) -> dict[str, Any]:
        pool = self._require_pool()
        settings = await self.get_all_settings()

        def _int_set(key: str, default: int) -> int:
            try:
                return max(0, int(settings.get(key, str(default)) or str(default)))
            except ValueError:
                return default

        ref_first = _int_set("ref_first_buy_bonus", 15)
        ref_repeat = _int_set("ref_repeat_buy_bonus", 5)
        self_first = _int_set("self_first_buy_bonus", 20)
        self_repeat = _int_set("self_repeat_buy_bonus", 5)

        async with pool.acquire() as conn:
            async with conn.transaction():
                u = await conn.fetchrow(
                    """
                    UPDATE users
                    SET paid_orders_count = paid_orders_count + 1
                    WHERE user_id = $1
                    RETURNING paid_orders_count, referred_by, username, full_name
                    """,
                    buyer_id,
                )
                if not u:
                    return {}

                orders_cnt = int(u["paid_orders_count"])
                is_first = orders_cnt == 1
                buyer_bonus = self_first if is_first else self_repeat

                if buyer_bonus > 0:
                    await conn.execute(
                        "UPDATE users SET bonus_stars = bonus_stars + $2 WHERE user_id = $1",
                        buyer_id,
                        buyer_bonus,
                    )
                    await conn.execute(
                        """
                        INSERT INTO bonus_transactions (user_id, amount, reason, related_user_id)
                        VALUES ($1, $2, $3, $1)
                        """,
                        buyer_id,
                        buyer_bonus,
                        "self_first_buy" if is_first else "self_repeat_buy",
                    )

                referrer_id = int(u["referred_by"]) if u["referred_by"] else None
                ref_bonus = 0
                if referrer_id and referrer_id != buyer_id:
                    ref_bonus = ref_first if is_first else ref_repeat
                    if ref_bonus > 0:
                        await conn.execute(
                            "UPDATE users SET bonus_stars = bonus_stars + $2 WHERE user_id = $1",
                            referrer_id,
                            ref_bonus,
                        )
                        await conn.execute(
                            """
                            INSERT INTO bonus_transactions (user_id, amount, reason, related_user_id)
                            VALUES ($1, $2, $3, $4)
                            """,
                            referrer_id,
                            ref_bonus,
                            "ref_first_buy" if is_first else "ref_repeat_buy",
                            buyer_id,
                        )

                return {
                    "is_first": is_first,
                    "buyer_bonus": buyer_bonus,
                    "referrer_id": referrer_id,
                    "ref_bonus": ref_bonus,
                    "buyer_username": u["username"] or "",
                    "buyer_name": u["full_name"] or "",
                }

    async def spend_bonus_for_item(
        self, user_id: int, item_id: int, quantity: int = 1
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """
        Обмен бонусных звёзд на товар (поддерживает и безлимитные, и штучный склад ключей!).
        Возвращает (ok, status_msg, order_info).
        """
        qty = max(1, int(quantity))
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                item = await conn.fetchrow(
                    "SELECT * FROM items WHERE id = $1",
                    item_id,
                )
                if not item or not item["is_active"]:
                    return False, "unavailable", None

                is_keys = item["stock_mode"] == "keys"
                is_multi = item["stock_mode"] in ("keys", "subhelp_auto", "manual_order")
                if not is_multi:
                    already = await conn.fetchval(
                        "SELECT 1 FROM user_items WHERE user_id = $1 AND item_id = $2",
                        user_id,
                        item_id,
                    )
                    if already:
                        return False, "already_owned", None
                    qty = 1

                unit_cost = int(item["price_bonus_stars"] or 0)
                if unit_cost <= 0:
                    return False, "not_for_bonus", None
                total_cost = unit_cost * qty

                u = await conn.fetchrow(
                    "SELECT bonus_stars FROM users WHERE user_id = $1 FOR UPDATE",
                    user_id,
                )
                balance = int(u["bonus_stars"]) if u else 0
                if balance < total_cost:
                    return False, f"insufficient:{balance}:{total_cost}", None

                claimed_keys: list[str] = []
                if is_keys:
                    stock_rows = await conn.fetch(
                        """
                        SELECT id, payload FROM item_stock
                        WHERE item_id = $1 AND is_sold = FALSE
                        ORDER BY id ASC
                        LIMIT $2
                        FOR UPDATE SKIP LOCKED
                        """,
                        item_id,
                        qty,
                    )
                    if len(stock_rows) < qty:
                        return False, f"out_of_stock:{len(stock_rows)}", None
                    claimed_keys = [r["payload"] for r in stock_rows]
                    stock_ids = [r["id"] for r in stock_rows]
                else:
                    stock_ids = []

                order_code = generate_order_code()
                delivered_str = "\n".join(claimed_keys)
                order_id = await conn.fetchval(
                    """
                    INSERT INTO orders (
                        order_code, order_type, user_id, item_id, quantity,
                        payment_method, amount, currency, status,
                        delivered_payload, receipt_note
                    )
                    VALUES ($1, 'item', $2, $3, $4, 'bonus', $5, 'BONUS', 'paid', $6, 'Bonus exchange')
                    RETURNING id
                    """,
                    order_code,
                    user_id,
                    item_id,
                    qty,
                    total_cost,
                    delivered_str,
                )

                if stock_ids:
                    await conn.execute(
                        """
                        UPDATE item_stock
                        SET is_sold = TRUE, sold_to_user_id = $2, order_id = $3, sold_at = NOW()
                        WHERE id = ANY($1::int[])
                        """,
                        stock_ids,
                        user_id,
                        order_id,
                    )

                await conn.execute(
                    "UPDATE users SET bonus_stars = bonus_stars - $2 WHERE user_id = $1",
                    user_id,
                    total_cost,
                )
                await conn.execute(
                    """
                    INSERT INTO bonus_transactions (user_id, amount, reason)
                    VALUES ($1, $2, 'spend_bonus')
                    """,
                    user_id,
                    -total_cost,
                )
                await conn.execute(
                    """
                    INSERT INTO user_items (user_id, item_id, access_type)
                    VALUES ($1, $2, 'bonus')
                    ON CONFLICT (user_id, item_id) DO NOTHING
                    """,
                    user_id,
                    item_id,
                )
                await conn.execute(
                    "UPDATE items SET claims_count = claims_count + $2 WHERE id = $1",
                    item_id,
                    qty,
                )
                return (
                    True,
                    "ok",
                    {
                        "order_id": int(order_id),
                        "order_code": order_code,
                        "total_cost": total_cost,
                        "keys": claimed_keys,
                    },
                )

    async def pay_with_balance(
        self, user_id: int, item_id: int, quantity: int, total_usd_cents: int
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Мгновенная покупка товара с внутреннего баланса пользователя (USD центы)."""
        qty = max(1, int(quantity))
        cost_cents = max(1, int(total_usd_cents))
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                item = await conn.fetchrow("SELECT * FROM items WHERE id = $1", item_id)
                if not item or not item["is_active"]:
                    return False, "unavailable", None

                is_keys = item["stock_mode"] == "keys"
                is_multi = item["stock_mode"] in ("keys", "subhelp_auto", "manual_order")
                if not is_multi:
                    qty = 1

                u = await conn.fetchrow(
                    "SELECT balance_cents FROM users WHERE user_id = $1 FOR UPDATE",
                    user_id,
                )
                bal = int(u["balance_cents"]) if u else 0
                if bal < cost_cents:
                    return False, f"insufficient:{bal}:{cost_cents}", None

                claimed_keys: list[str] = []
                stock_ids: list[int] = []
                if is_keys:
                    stock_rows = await conn.fetch(
                        """
                        SELECT id, payload FROM item_stock
                        WHERE item_id = $1 AND is_sold = FALSE
                        ORDER BY id ASC
                        LIMIT $2
                        FOR UPDATE SKIP LOCKED
                        """,
                        item_id,
                        qty,
                    )
                    if len(stock_rows) < qty:
                        return False, f"out_of_stock:{len(stock_rows)}", None
                    claimed_keys = [r["payload"] for r in stock_rows]
                    stock_ids = [r["id"] for r in stock_rows]

                order_code = generate_order_code()
                delivered_str = "\n".join(claimed_keys)
                order_id = await conn.fetchval(
                    """
                    INSERT INTO orders (
                        order_code, order_type, user_id, item_id, quantity,
                        payment_method, amount, currency, status,
                        delivered_payload, receipt_note
                    )
                    VALUES ($1, 'item', $2, $3, $4, 'balance', $5, 'USD_CENTS', 'paid', $6, 'Paid from balance')
                    RETURNING id
                    """,
                    order_code,
                    user_id,
                    item_id,
                    qty,
                    cost_cents,
                    delivered_str,
                )
                if stock_ids:
                    await conn.execute(
                        """
                        UPDATE item_stock
                        SET is_sold = TRUE, sold_to_user_id = $2, order_id = $3, sold_at = NOW()
                        WHERE id = ANY($1::int[])
                        """,
                        stock_ids,
                        user_id,
                        order_id,
                    )
                await conn.execute(
                    "UPDATE users SET balance_cents = balance_cents - $2 WHERE user_id = $1",
                    user_id,
                    cost_cents,
                )
                await conn.execute(
                    """
                    INSERT INTO user_items (user_id, item_id, access_type)
                    VALUES ($1, $2, 'balance')
                    ON CONFLICT (user_id, item_id) DO NOTHING
                    """,
                    user_id,
                    item_id,
                )
                await conn.execute(
                    "UPDATE items SET claims_count = claims_count + $2 WHERE id = $1",
                    item_id,
                    qty,
                )
                return (
                    True,
                    "ok",
                    {
                        "order_id": int(order_id),
                        "order_code": order_code,
                        "keys": claimed_keys,
                    },
                )

    async def adjust_user_bonus(self, user_id: int, delta: int) -> int | None:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                new_bal = await conn.fetchval(
                    """
                    UPDATE users
                    SET bonus_stars = GREATEST(0, bonus_stars + $2)
                    WHERE user_id = $1
                    RETURNING bonus_stars
                    """,
                    user_id,
                    int(delta),
                )
                if new_bal is None:
                    return None
                await conn.execute(
                    """
                    INSERT INTO bonus_transactions (user_id, amount, reason)
                    VALUES ($1, $2, 'admin_adjust')
                    """,
                    user_id,
                    int(delta),
                )
                return int(new_bal)

    async def get_user_bonus_history(
        self, user_id: int, limit: int = 15
    ) -> list[dict[str, Any]]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT * FROM bonus_transactions
            WHERE user_id = $1
            ORDER BY created_at DESC
            LIMIT $2
            """,
            user_id,
            limit,
        )
        return [dict(r) for r in rows]

    async def set_user_blocked(self, user_id: int, blocked: bool = True) -> None:
        pool = self._require_pool()
        await pool.execute(
            "UPDATE users SET is_blocked = $2 WHERE user_id = $1", user_id, blocked
        )

    async def get_all_active_user_ids(self) -> list[int]:
        pool = self._require_pool()
        rows = await pool.fetch(
            "SELECT user_id FROM users WHERE is_blocked = FALSE ORDER BY created_at ASC"
        )
        return [int(r["user_id"]) for r in rows]

    async def get_total_users_count(self) -> int:
        pool = self._require_pool()
        cnt = await pool.fetchval("SELECT COUNT(*) FROM users")
        return int(cnt or 0)

    async def get_stats(self) -> dict[str, Any]:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            total_users = await conn.fetchval("SELECT COUNT(*) FROM users") or 0
            active_users = (
                await conn.fetchval(
                    "SELECT COUNT(*) FROM users WHERE is_blocked = FALSE"
                )
                or 0
            )
            new_24h = (
                await conn.fetchval(
                    "SELECT COUNT(*) FROM users WHERE created_at >= NOW() - INTERVAL '24 hours'"
                )
                or 0
            )
            new_7d = (
                await conn.fetchval(
                    "SELECT COUNT(*) FROM users WHERE created_at >= NOW() - INTERVAL '7 days'"
                )
                or 0
            )
            free_items = (
                await conn.fetchval("SELECT COUNT(*) FROM items WHERE is_paid = FALSE")
                or 0
            )
            paid_items = (
                await conn.fetchval("SELECT COUNT(*) FROM items WHERE is_paid = TRUE")
                or 0
            )
            total_claims = await conn.fetchval("SELECT COUNT(*) FROM user_items") or 0
            paid_orders = (
                await conn.fetchval("SELECT COUNT(*) FROM orders WHERE status = 'paid'")
                or 0
            )
            pending_orders = (
                await conn.fetchval(
                    "SELECT COUNT(*) FROM orders WHERE status = 'pending' AND receipt_file_type != ''"
                )
                or 0
            )
            total_referrals = (
                await conn.fetchval(
                    "SELECT COUNT(*) FROM users WHERE ref_rewarded = TRUE"
                )
                or 0
            )
            total_bonus_circulation = (
                await conn.fetchval("SELECT COALESCE(SUM(bonus_stars), 0) FROM users")
                or 0
            )
            top_items = await conn.fetch(
                """
                SELECT id, title, claims_count, is_paid
                FROM items
                ORDER BY claims_count DESC, id DESC
                LIMIT 5
                """
            )
            return {
                "total_users": int(total_users),
                "active_users": int(active_users),
                "new_24h": int(new_24h),
                "new_7d": int(new_7d),
                "free_items": int(free_items),
                "paid_items": int(paid_items),
                "total_claims": int(total_claims),
                "paid_orders": int(paid_orders),
                "pending_orders": int(pending_orders),
                "total_referrals": int(total_referrals),
                "total_bonus_circulation": int(total_bonus_circulation),
                "top_items": [dict(r) for r in top_items],
            }

    # --- Категории ---

    async def create_category(self, title: str, section: str = "guides") -> int:
        pool = self._require_pool()
        cat_id = await pool.fetchval(
            "INSERT INTO categories (title, section) VALUES ($1, $2) RETURNING id",
            title.strip(),
            section,
        )
        return int(cat_id)

    async def get_categories(
        self, section: str | None = None, only_with_active_items: bool = False
    ) -> list[dict[str, Any]]:
        pool = self._require_pool()
        is_paid_filter = None
        if section == "guides":
            is_paid_filter = False
        elif section == "shop":
            is_paid_filter = True

        if section:
            rows = await pool.fetch(
                """
                SELECT c.*,
                       COUNT(i.id) FILTER (
                           WHERE i.is_active = TRUE AND ($2::boolean IS NULL OR i.is_paid = $2)
                       ) AS active_count
                FROM categories c
                LEFT JOIN items i ON i.category_id = c.id
                WHERE c.section = $1
                GROUP BY c.id
                ORDER BY c.sort_order ASC, c.id ASC
                """,
                section,
                is_paid_filter,
            )
        else:
            rows = await pool.fetch(
                """
                SELECT c.*,
                       COUNT(i.id) FILTER (WHERE i.is_active = TRUE) AS active_count
                FROM categories c
                LEFT JOIN items i ON i.category_id = c.id
                GROUP BY c.id
                ORDER BY c.section ASC, c.sort_order ASC, c.id ASC
                """
            )

        result = [dict(r) for r in rows]
        if only_with_active_items:
            result = [r for r in result if int(r.get("active_count") or 0) > 0]
        return result

    async def get_category(self, cat_id: int) -> dict[str, Any] | None:
        pool = self._require_pool()
        row = await pool.fetchrow("SELECT * FROM categories WHERE id = $1", cat_id)
        return dict(row) if row else None

    async def delete_category(self, cat_id: int) -> None:
        pool = self._require_pool()
        await pool.execute("DELETE FROM categories WHERE id = $1", cat_id)

    # --- Материалы и Склад (item_stock) ---

    async def create_item(
        self,
        title: str,
        description: str = "",
        cover_photo_id: str = "",
        content_text: str = "",
        instruction_text: str = "",
        file_id: str = "",
        file_type: str = "",
        copy_snippet: str = "",
        category_id: int | None = None,
        stock_mode: str = "unlimited",
        is_paid: bool = False,
        price_usd_cents: int = 0,
        price_rub: int = 0,
        price_stars: int = 0,
        price_bonus_stars: int = 0,
    ) -> int:
        pool = self._require_pool()
        item_id = await pool.fetchval(
            """
            INSERT INTO items (
                category_id, title, description, cover_photo_id,
                content_text, instruction_text, file_id, file_type, copy_snippet,
                stock_mode, is_paid, price_usd_cents, price_rub, price_stars, price_bonus_stars, is_active
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, TRUE)
            RETURNING id
            """,
            category_id,
            title.strip(),
            description.strip(),
            cover_photo_id,
            content_text.strip(),
            instruction_text.strip(),
            file_id,
            file_type,
            copy_snippet.strip(),
            stock_mode,
            is_paid,
            max(0, int(price_usd_cents)),
            max(0, int(price_rub)),
            max(0, int(price_stars)),
            max(0, int(price_bonus_stars)),
        )
        return int(item_id)

    async def update_item_field(self, item_id: int, field: str, value: Any) -> None:
        if field not in ALLOWED_ITEM_FIELDS:
            raise ValueError(f"Forbidden field update: {field}")
        pool = self._require_pool()
        await pool.execute(
            f"UPDATE items SET {field} = $1 WHERE id = $2",
            value,
            item_id,
        )

    async def add_stock_items(self, item_id: int, payloads: list[str]) -> tuple[int, int]:
        """Добавляет уникальные строки/ключи на склад. Возвращает (добавлено, всего_в_наличии)."""
        clean = [p.strip() for p in payloads if p.strip()]
        if not clean:
            avail = await self.get_stock_count(item_id)
            return 0, avail

        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.executemany(
                    "INSERT INTO item_stock (item_id, payload) VALUES ($1, $2)",
                    [(item_id, line) for line in clean],
                )
                await conn.execute(
                    "UPDATE items SET stock_mode = 'keys' WHERE id = $1 AND stock_mode = 'unlimited'",
                    item_id,
                )
                avail = await conn.fetchval(
                    "SELECT COUNT(*) FROM item_stock WHERE item_id = $1 AND is_sold = FALSE",
                    item_id,
                )
                return len(clean), int(avail or 0)

    async def get_stock_count(self, item_id: int) -> int:
        pool = self._require_pool()
        cnt = await pool.fetchval(
            "SELECT COUNT(*) FROM item_stock WHERE item_id = $1 AND is_sold = FALSE",
            item_id,
        )
        return int(cnt or 0)

    async def clear_unsold_stock(self, item_id: int) -> int:
        pool = self._require_pool()
        res = await pool.execute(
            "DELETE FROM item_stock WHERE item_id = $1 AND is_sold = FALSE",
            item_id,
        )
        try:
            return int(res.split()[-1])
        except Exception:
            return 0

    async def get_item(self, item_id: int) -> dict[str, Any] | None:
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            SELECT i.*,
                   c.title AS category_title,
                   (SELECT COUNT(*) FROM item_stock s WHERE s.item_id = i.id AND s.is_sold = FALSE) AS stock_count
            FROM items i
            LEFT JOIN categories c ON c.id = i.category_id
            WHERE i.id = $1
            """,
            item_id,
        )
        return dict(row) if row else None

    async def get_catalog_items(
        self,
        is_paid: bool,
        category_id: int | None = None,
        uncategorized_only: bool = False,
    ) -> list[dict[str, Any]]:
        pool = self._require_pool()
        base_select = """
            SELECT i.*,
                   (SELECT COUNT(*) FROM item_stock s WHERE s.item_id = i.id AND s.is_sold = FALSE) AS stock_count
            FROM items i
        """
        if category_id is not None:
            rows = await pool.fetch(
                base_select
                + """
                WHERE i.is_active = TRUE AND i.is_paid = $1 AND i.category_id = $2
                ORDER BY i.sort_order ASC, i.id DESC
                """,
                is_paid,
                category_id,
            )
        elif uncategorized_only:
            rows = await pool.fetch(
                base_select
                + """
                WHERE i.is_active = TRUE AND i.is_paid = $1 AND i.category_id IS NULL
                ORDER BY i.sort_order ASC, i.id DESC
                """,
                is_paid,
            )
        else:
            rows = await pool.fetch(
                base_select
                + """
                WHERE i.is_active = TRUE AND i.is_paid = $1
                ORDER BY i.sort_order ASC, i.id DESC
                """,
                is_paid,
            )
        return [dict(r) for r in rows]

    async def get_bonus_exchange_items(self) -> list[dict[str, Any]]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT i.*,
                   (SELECT COUNT(*) FROM item_stock s WHERE s.item_id = i.id AND s.is_sold = FALSE) AS stock_count
            FROM items i
            WHERE i.is_active = TRUE AND i.price_bonus_stars > 0
            ORDER BY i.price_bonus_stars ASC, i.sort_order ASC, i.id DESC
            """
        )
        return [dict(r) for r in rows]

    async def get_all_items_admin(self) -> list[dict[str, Any]]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT i.*,
                   c.title AS category_title,
                   (SELECT COUNT(*) FROM item_stock s WHERE s.item_id = i.id AND s.is_sold = FALSE) AS stock_count
            FROM items i
            LEFT JOIN categories c ON c.id = i.category_id
            ORDER BY i.is_paid ASC, i.sort_order ASC, i.id DESC
            """
        )
        return [dict(r) for r in rows]

    async def delete_item(self, item_id: int) -> None:
        pool = self._require_pool()
        await pool.execute("DELETE FROM items WHERE id = $1", item_id)

    # --- Доступы пользователя ---

    async def has_access(self, user_id: int, item_id: int) -> bool:
        pool = self._require_pool()
        val = await pool.fetchval(
            "SELECT 1 FROM user_items WHERE user_id = $1 AND item_id = $2",
            user_id,
            item_id,
        )
        return val is not None

    async def grant_access(
        self, user_id: int, item_id: int, access_type: str = "free"
    ) -> bool:
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                inserted = await conn.fetchval(
                    """
                    INSERT INTO user_items (user_id, item_id, access_type)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (user_id, item_id) DO NOTHING
                    RETURNING 1
                    """,
                    user_id,
                    item_id,
                    access_type,
                )
                if inserted:
                    await conn.execute(
                        "UPDATE items SET claims_count = claims_count + 1 WHERE id = $1",
                        item_id,
                    )
                    return True
                return False

    async def get_user_items(self, user_id: int) -> list[dict[str, Any]]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT i.*, ui.access_type, ui.created_at AS granted_at
            FROM user_items ui
            JOIN items i ON i.id = ui.item_id
            WHERE ui.user_id = $1
            ORDER BY ui.created_at DESC
            """,
            user_id,
        )
        return [dict(r) for r in rows]

    async def get_user_paid_orders(
        self, user_id: int, limit: int = 15
    ) -> list[dict[str, Any]]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT o.*, COALESCE(i.title, 'Пополнение баланса') AS item_title
            FROM orders o
            LEFT JOIN items i ON i.id = o.item_id
            WHERE o.user_id = $1 AND o.status = 'paid'
            ORDER BY o.created_at DESC
            LIMIT $2
            """,
            user_id,
            limit,
        )
        return [dict(r) for r in rows]

    # --- Заказы (Stars, CryptoBot, Binance Auto-Pay, Переводы, Баланс) ---

    async def allocate_unique_usdt_milli(
        self, base_usd_cents: int, payment_method: str
    ) -> int:
        """
        Подбирает уникальную 3-значную дробную сумму в милли-USDT (напр. 3047 = 3.047 USDT),
        которая не занята ни одним активным pending-заказом по этому методу.
        """
        pool = self._require_pool()
        await pool.execute(
            """
            UPDATE orders
            SET status = 'expired', updated_at = NOW()
            WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at <= NOW()
            """
        )
        rows = await pool.fetch(
            """
            SELECT expected_amount_milli FROM orders
            WHERE status = 'pending'
              AND payment_method = $1
              AND expected_amount_milli > 0
              AND (expires_at IS NULL OR expires_at > NOW())
            """,
            payment_method,
        )
        used = {int(r["expected_amount_milli"]) for r in rows}
        base_milli = max(100, int(base_usd_cents) * 10)  # $3.00 = 3000

        # Сначала пробуем 1..99 без кратных 10, чтобы всегда были видны 3 знака (напр. 3.047)
        candidates = [base_milli + off for off in range(1, 100) if off % 10 != 0]
        random.shuffle(candidates)
        for c in candidates:
            if c not in used:
                return c

        # Фоллбэк: диапазон 101..499
        for off in range(101, 500):
            if off % 10 != 0 and (base_milli + off) not in used:
                return base_milli + off
        return base_milli + random.randint(501, 999)

    async def create_order(
        self,
        user_id: int,
        item_id: int | None,
        payment_method: str,
        amount: int,
        currency: str,
        status: str = "pending",
        quantity: int = 1,
        order_type: str = "item",
        external_invoice_id: str = "",
        expected_amount_milli: int = 0,
        ttl_minutes: int | None = None,
        receipt_file_id: str = "",
        receipt_file_type: str = "",
        receipt_note: str = "",
        order_code: str = "",
    ) -> tuple[int, str]:
        pool = self._require_pool()
        code = order_code or generate_order_code()
        expires_at = (
            datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)
            if ttl_minutes and ttl_minutes > 0
            else None
        )
        order_id = await pool.fetchval(
            """
            INSERT INTO orders (
                order_code, order_type, user_id, item_id, quantity,
                payment_method, amount, currency, expected_amount_milli, expires_at,
                status, external_invoice_id, receipt_file_id, receipt_file_type, receipt_note
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
            RETURNING id
            """,
            code,
            order_type,
            user_id,
            item_id,
            max(1, int(quantity)),
            payment_method,
            int(amount),
            currency,
            int(expected_amount_milli),
            expires_at,
            status,
            external_invoice_id,
            receipt_file_id,
            receipt_file_type,
            receipt_note,
        )
        return int(order_id), code

    async def set_order_invoice_message(
        self, order_id: int, chat_id: int, message_id: int
    ) -> None:
        pool = self._require_pool()
        await pool.execute(
            "UPDATE orders SET invoice_chat_id = $2, invoice_message_id = $3 WHERE id = $1",
            order_id,
            chat_id,
            message_id,
        )

    async def get_active_binance_orders(self) -> list[dict[str, Any]]:
        """Помечает просроченные счета как expired и возвращает активные Binance-заказы."""
        pool = self._require_pool()
        await pool.execute(
            """
            UPDATE orders
            SET status = 'expired', updated_at = NOW()
            WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at <= NOW()
            """
        )
        rows = await pool.fetch(
            """
            SELECT o.*, COALESCE(i.title, 'Пополнение баланса') AS item_title
            FROM orders o
            LEFT JOIN items i ON i.id = o.item_id
            WHERE o.status = 'pending'
              AND o.payment_method IN ('binance_uid', 'bep20', 'trc20')
              AND o.expected_amount_milli > 0
            ORDER BY o.created_at ASC
            """
        )
        return [dict(r) for r in rows]

    async def get_used_payment_tx_ids(self, tx_ids: list[str]) -> set[str]:
        if not tx_ids:
            return set()
        pool = self._require_pool()
        rows = await pool.fetch(
            "SELECT tx_id FROM used_payment_txs WHERE tx_id = ANY($1::text[])",
            tx_ids,
        )
        return {str(r["tx_id"]) for r in rows}

    async def complete_order_with_tx(
        self, order_id: int, tx_id: str, provider: str
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """
        Атомарно фиксирует tx_id в used_payment_txs (защита от повторного зачёта одной транзакции)
        и завершает заказ (выдача ключей со склада или пополнение баланса).
        """
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                inserted_tx = await conn.fetchval(
                    """
                    INSERT INTO used_payment_txs (tx_id, provider, order_id)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (tx_id) DO NOTHING
                    RETURNING tx_id
                    """,
                    tx_id,
                    provider,
                    order_id,
                )
                if not inserted_tx:
                    return None, []

                order_row = await conn.fetchrow(
                    """
                    SELECT * FROM orders
                    WHERE id = $1 AND status = 'pending'
                    FOR UPDATE
                    """,
                    order_id,
                )
                if not order_row:
                    # Откат транзакции, если заказ уже не pending
                    raise RuntimeError("Order no longer pending")

                order = dict(order_row)
                claimed_keys: list[str] = []

                if order["order_type"] == "topup":
                    await conn.execute(
                        "UPDATE users SET balance_cents = balance_cents + $2 WHERE user_id = $1",
                        order["user_id"],
                        int(order["amount"]),
                    )
                elif order["item_id"] is not None:
                    item_row = await conn.fetchrow(
                        "SELECT stock_mode FROM items WHERE id = $1",
                        order["item_id"],
                    )
                    qty = max(1, int(order.get("quantity") or 1))
                    if item_row and item_row["stock_mode"] == "keys":
                        stock_rows = await conn.fetch(
                            """
                            SELECT id, payload FROM item_stock
                            WHERE item_id = $1 AND is_sold = FALSE
                            ORDER BY id ASC
                            LIMIT $2
                            FOR UPDATE SKIP LOCKED
                            """,
                            order["item_id"],
                            qty,
                        )
                        claimed_keys = [r["payload"] for r in stock_rows]
                        if stock_rows:
                            await conn.execute(
                                """
                                UPDATE item_stock
                                SET is_sold = TRUE, sold_to_user_id = $2, order_id = $3, sold_at = NOW()
                                WHERE id = ANY($1::int[])
                                """,
                                [r["id"] for r in stock_rows],
                                order["user_id"],
                                order_id,
                            )

                    await conn.execute(
                        """
                        INSERT INTO user_items (user_id, item_id, access_type)
                        VALUES ($1, $2, $3)
                        ON CONFLICT (user_id, item_id) DO NOTHING
                        """,
                        order["user_id"],
                        order["item_id"],
                        order["payment_method"],
                    )
                    await conn.execute(
                        "UPDATE items SET claims_count = claims_count + $2 WHERE id = $1",
                        order["item_id"],
                        qty,
                    )

                delivered_str = "\n".join(claimed_keys)
                await conn.execute(
                    """
                    UPDATE orders
                    SET status = 'paid',
                        external_invoice_id = $2,
                        delivered_payload = $3,
                        updated_at = NOW()
                    WHERE id = $1
                    """,
                    order_id,
                    tx_id,
                    delivered_str,
                )
                order["status"] = "paid"
                order["external_invoice_id"] = tx_id
                order["delivered_payload"] = delivered_str
                return order, claimed_keys

    async def attach_receipt_to_order(
        self,
        order_id: int,
        file_id: str,
        file_type: str,
        note: str,
    ) -> None:
        pool = self._require_pool()
        await pool.execute(
            """
            UPDATE orders
            SET receipt_file_id = $2, receipt_file_type = $3, receipt_note = $4, updated_at = NOW()
            WHERE id = $1
            """,
            order_id,
            file_id,
            file_type,
            note,
        )

    async def cancel_order(self, order_id: int, user_id: int) -> bool:
        pool = self._require_pool()
        val = await pool.fetchval(
            """
            UPDATE orders
            SET status = 'cancelled', updated_at = NOW()
            WHERE id = $1 AND user_id = $2 AND status = 'pending'
            RETURNING id
            """,
            order_id,
            user_id,
        )
        return val is not None

    async def get_order(self, order_id: int) -> dict[str, Any] | None:
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            SELECT o.*, COALESCE(i.title, 'Пополнение баланса') AS item_title,
                   u.username, u.full_name
            FROM orders o
            LEFT JOIN items i ON i.id = o.item_id
            JOIN users u ON u.user_id = o.user_id
            WHERE o.id = $1
            """,
            order_id,
        )
        return dict(row) if row else None

    async def get_order_by_external_invoice_id(
        self, external_invoice_id: str
    ) -> dict[str, Any] | None:
        ext_id = str(external_invoice_id or "").strip()
        if not ext_id:
            return None
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            SELECT o.*, COALESCE(i.title, 'Пополнение баланса') AS item_title,
                   u.username, u.full_name
            FROM orders o
            LEFT JOIN items i ON i.id = o.item_id
            JOIN users u ON u.user_id = o.user_id
            WHERE o.external_invoice_id = $1
            ORDER BY o.id DESC
            LIMIT 1
            """,
            ext_id,
        )
        return dict(row) if row else None

    async def get_pending_orders(self) -> list[dict[str, Any]]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT o.*, COALESCE(i.title, 'Пополнение баланса') AS item_title,
                   u.username, u.full_name
            FROM orders o
            LEFT JOIN items i ON i.id = o.item_id
            JOIN users u ON u.user_id = o.user_id
            WHERE o.status = 'pending' AND o.receipt_file_type != ''
            ORDER BY o.created_at ASC
            """
        )
        return [dict(r) for r in rows]

    async def complete_order_atomically(
        self,
        order_id: int,
        reviewer_id: int | None = None,
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """
        Атомарно переводит заказ из 'pending' -> 'paid':
        - для order_type == 'topup' зачисляет balance_cents пользователю;
        - для order_type == 'item' с stock_mode == 'keys' резервирует qty ключей со склада (FOR UPDATE SKIP LOCKED);
        - открывает доступ в user_items и обновляет claims_count.
        """
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                order_row = await conn.fetchrow(
                    """
                    SELECT * FROM orders
                    WHERE id = $1 AND status = 'pending'
                    FOR UPDATE
                    """,
                    order_id,
                )
                if not order_row:
                    return None, []

                order = dict(order_row)
                claimed_keys: list[str] = []

                if order["order_type"] == "topup":
                    await conn.execute(
                        "UPDATE users SET balance_cents = balance_cents + $2 WHERE user_id = $1",
                        order["user_id"],
                        int(order["amount"]),
                    )
                elif order["item_id"] is not None:
                    item_row = await conn.fetchrow(
                        "SELECT stock_mode FROM items WHERE id = $1",
                        order["item_id"],
                    )
                    qty = max(1, int(order.get("quantity") or 1))
                    if item_row and item_row["stock_mode"] == "keys":
                        stock_rows = await conn.fetch(
                            """
                            SELECT id, payload FROM item_stock
                            WHERE item_id = $1 AND is_sold = FALSE
                            ORDER BY id ASC
                            LIMIT $2
                            FOR UPDATE SKIP LOCKED
                            """,
                            order["item_id"],
                            qty,
                        )
                        claimed_keys = [r["payload"] for r in stock_rows]
                        if stock_rows:
                            await conn.execute(
                                """
                                UPDATE item_stock
                                SET is_sold = TRUE, sold_to_user_id = $2, order_id = $3, sold_at = NOW()
                                WHERE id = ANY($1::int[])
                                """,
                                [r["id"] for r in stock_rows],
                                order["user_id"],
                                order_id,
                            )

                    await conn.execute(
                        """
                        INSERT INTO user_items (user_id, item_id, access_type)
                        VALUES ($1, $2, $3)
                        ON CONFLICT (user_id, item_id) DO NOTHING
                        """,
                        order["user_id"],
                        order["item_id"],
                        order["payment_method"],
                    )
                    await conn.execute(
                        "UPDATE items SET claims_count = claims_count + $2 WHERE id = $1",
                        order["item_id"],
                        qty,
                    )

                delivered_str = "\n".join(claimed_keys)
                await conn.execute(
                    """
                    UPDATE orders
                    SET status = 'paid', reviewed_by = $2, delivered_payload = $3, updated_at = NOW()
                    WHERE id = $1
                    """,
                    order_id,
                    reviewer_id,
                    delivered_str,
                )
                order["status"] = "paid"
                order["delivered_payload"] = delivered_str
                return order, claimed_keys

    async def resolve_order(
        self, order_id: int, new_status: str, admin_id: int
    ) -> tuple[dict[str, Any] | None, list[str]]:
        if new_status == "paid":
            return await self.complete_order_atomically(order_id, reviewer_id=admin_id)
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            UPDATE orders
            SET status = $2, reviewed_by = $3, updated_at = NOW()
            WHERE id = $1 AND status = 'pending'
            RETURNING *
            """,
            order_id,
            new_status,
            admin_id,
        )
        return (dict(row), []) if row else (None, [])

    # --- Автоактивации SubHelp API (activation_jobs) ---

    async def claim_next_stock_key(
        self, item_id: int, user_id: int, order_id: int | None
    ) -> str | None:
        """Атомарно забирает 1 неиспользованный CDK-код со склада для автоактивации."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT id, payload FROM item_stock
                    WHERE item_id = $1 AND is_sold = FALSE
                    ORDER BY id ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                    """,
                    item_id,
                )
                if not row:
                    return None
                await conn.execute(
                    """
                    UPDATE item_stock
                    SET is_sold = TRUE, sold_to_user_id = $2, order_id = $3, sold_at = NOW()
                    WHERE id = $1
                    """,
                    row["id"],
                    user_id,
                    order_id,
                )
                return str(row["payload"]).strip()

    async def return_stock_key(self, item_id: int, payload: str) -> None:
        """Возвращает неиспользованный CDK-код обратно на склад."""
        clean = (payload or "").strip()
        if not clean or not item_id:
            return
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                existing = await conn.fetchval(
                    """
                    SELECT id FROM item_stock
                    WHERE item_id = $1 AND payload = $2
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    item_id,
                    clean,
                )
                if existing is not None:
                    await conn.execute(
                        """
                        UPDATE item_stock
                        SET is_sold = FALSE, sold_to_user_id = NULL, order_id = NULL, sold_at = NULL
                        WHERE id = $1
                        """,
                        existing,
                    )
                else:
                    await conn.execute(
                        "INSERT INTO item_stock (item_id, payload) VALUES ($1, $2)",
                        item_id,
                        clean,
                    )

    async def create_activation_job(
        self,
        *,
        order_id: int,
        user_id: int,
        item_id: int,
        product: str,
        account_email: str,
        encrypted_creds: str,
        refund_cents: int,
        cdk_code: str = "",
        status: str = "queued",
    ) -> dict[str, Any]:
        """Создаёт задачу автоактивации с заранее сохранённым Idempotency-Key."""
        pool = self._require_pool()
        idem_key = f"subhelp-{uuid.uuid4()}"
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    INSERT INTO activation_jobs (
                        job_code, order_id, user_id, item_id, product,
                        account_email, encrypted_creds, cdk_code,
                        idempotency_key, status, refund_cents
                    )
                    VALUES ('', $1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                    RETURNING *
                    """,
                    order_id,
                    user_id,
                    item_id,
                    product.strip().lower() or "gemini",
                    account_email.strip(),
                    encrypted_creds,
                    cdk_code.strip(),
                    idem_key,
                    status,
                    max(0, int(refund_cents)),
                )
                job_id = int(row["id"])
                job_code = f"ORD-{1000 + job_id}"
                updated = await conn.fetchrow(
                    """
                    UPDATE activation_jobs
                    SET job_code = $2
                    WHERE id = $1
                    RETURNING *
                    """,
                    job_id,
                    job_code,
                )
                return dict(updated)

    async def set_job_status_message(
        self, job_id: int, chat_id: int, message_id: int
    ) -> None:
        pool = self._require_pool()
        await pool.execute(
            """
            UPDATE activation_jobs
            SET status_chat_id = $2, status_message_id = $3, updated_at = NOW()
            WHERE id = $1
            """,
            job_id,
            chat_id,
            message_id,
        )

    async def attach_cdk_to_job(
        self, job_id: int, cdk_code: str, provider: str = "subhelp"
    ) -> dict[str, Any] | None:
        """Привязывает CDK и провайдера к ожидающей задаче (queued -> submitting)."""
        pool = self._require_pool()
        clean_provider = (provider or "subhelp").strip().lower() or "subhelp"
        row = await pool.fetchrow(
            """
            UPDATE activation_jobs
            SET cdk_code = $2, provider = $3, status = 'submitting', updated_at = NOW()
            WHERE id = $1 AND status = 'queued'
            RETURNING *
            """,
            job_id,
            cdk_code.strip(),
            clean_provider,
        )
        return dict(row) if row else None

    async def update_activation_job(
        self,
        job_id: int,
        *,
        status: str | None = None,
        provider: str | None = None,
        subhelp_activation_id: str | None = None,
        reason_code: str | None = None,
        reason_message: str | None = None,
        retryable: bool | None = None,
        next_poll_delay_sec: int | None = None,
        wipe_creds: bool = False,
        cdk_code: str | None = None,
        rotate_idempotency_key: bool = False,
    ) -> dict[str, Any] | None:
        sets: list[str] = ["updated_at = NOW()"]
        params: list[Any] = [job_id]
        idx = 2

        if status is not None:
            sets.append(f"status = ${idx}")
            params.append(status)
            idx += 1
        if provider is not None:
            sets.append(f"provider = ${idx}")
            params.append(provider.strip().lower() or "subhelp")
            idx += 1
        if subhelp_activation_id is not None:
            sets.append(f"subhelp_activation_id = ${idx}")
            params.append(subhelp_activation_id)
            idx += 1
        if reason_code is not None:
            sets.append(f"reason_code = ${idx}")
            params.append(reason_code)
            idx += 1
        if reason_message is not None:
            sets.append(f"reason_message = ${idx}")
            params.append(reason_message)
            idx += 1
        if retryable is not None:
            sets.append(f"retryable = ${idx}")
            params.append(bool(retryable))
            idx += 1
        if next_poll_delay_sec is not None:
            delay = max(12, int(next_poll_delay_sec))
            sets.append(f"next_poll_at = NOW() + make_interval(secs => ${idx})")
            params.append(delay)
            idx += 1
        if wipe_creds:
            sets.append("encrypted_creds = ''")
        if cdk_code is not None:
            sets.append(f"cdk_code = ${idx}")
            params.append(cdk_code.strip())
            idx += 1
        if rotate_idempotency_key:
            sets.append(f"idempotency_key = ${idx}")
            params.append(f"subhelp-{uuid.uuid4()}")
            idx += 1

        pool = self._require_pool()
        row = await pool.fetchrow(
            f"UPDATE activation_jobs SET {', '.join(sets)} WHERE id = $1 RETURNING *",
            *params,
        )
        return dict(row) if row else None

    async def get_activation_job(self, job_id: int) -> dict[str, Any] | None:
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            SELECT j.*, COALESCE(i.title, 'Автоактивация') AS item_title,
                   u.username, u.full_name
            FROM activation_jobs j
            LEFT JOIN items i ON i.id = j.item_id
            LEFT JOIN users u ON u.user_id = j.user_id
            WHERE j.id = $1
            """,
            job_id,
        )
        return dict(row) if row else None

    async def get_activation_jobs_by_order(self, order_id: int) -> list[dict[str, Any]]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT j.*, COALESCE(i.title, 'Автоактивация') AS item_title
            FROM activation_jobs j
            LEFT JOIN items i ON i.id = j.item_id
            WHERE j.order_id = $1
            ORDER BY j.id ASC
            """,
            order_id,
        )
        return [dict(r) for r in rows]

    async def get_user_activation_jobs(
        self, user_id: int, limit: int = 15
    ) -> list[dict[str, Any]]:
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT j.*, COALESCE(i.title, 'Автоактивация') AS item_title
            FROM activation_jobs j
            LEFT JOIN items i ON i.id = j.item_id
            WHERE j.user_id = $1
            ORDER BY j.created_at DESC
            LIMIT $2
            """,
            user_id,
            limit,
        )
        return [dict(r) for r in rows]

    async def get_user_orders_needing_creds(self, user_id: int) -> list[dict[str, Any]]:
        """Оплаченные заказы на subhelp_auto, для которых пользователь ещё не ввёл все аккаунты."""
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT o.*, i.title AS item_title, i.subhelp_product, i.price_usd_cents AS item_price_usd_cents,
                   COUNT(j.id)::int AS submitted_count
            FROM orders o
            JOIN items i ON i.id = o.item_id
            LEFT JOIN activation_jobs j
              ON j.order_id = o.id
             AND (j.status NOT IN ('failed', 'action_required') OR j.refunded = TRUE)
            WHERE o.user_id = $1
              AND o.status = 'paid'
              AND o.order_type = 'item'
              AND i.stock_mode = 'subhelp_auto'
            GROUP BY o.id, i.title, i.subhelp_product, i.price_usd_cents
            HAVING COUNT(j.id) < o.quantity
            ORDER BY o.created_at DESC
            """,
            user_id,
        )
        return [dict(r) for r in rows]

    async def get_pending_activation_jobs_to_poll(
        self, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Возвращает задачи в статусе processing/review, готовые к очередному опросу SubHelp API."""
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT j.*, COALESCE(i.title, 'Автоактивация') AS item_title,
                   u.username, u.full_name
            FROM activation_jobs j
            LEFT JOIN items i ON i.id = j.item_id
            LEFT JOIN users u ON u.user_id = j.user_id
            WHERE j.status IN ('processing', 'review')
              AND j.subhelp_activation_id != ''
              AND j.next_poll_at <= NOW()
            ORDER BY j.next_poll_at ASC
            LIMIT $1
            """,
            limit,
        )
        return [dict(r) for r in rows]

    async def get_queued_activation_jobs(
        self, item_id: int | None = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        """Возвращает задачи в очереди без CDK (для админки или автоподхвата при пополнении склада)."""
        pool = self._require_pool()
        if item_id is not None:
            rows = await pool.fetch(
                """
                SELECT j.*, COALESCE(i.title, 'Автоактивация') AS item_title,
                       u.username, u.full_name
                FROM activation_jobs j
                LEFT JOIN items i ON i.id = j.item_id
                LEFT JOIN users u ON u.user_id = j.user_id
                WHERE j.status = 'queued' AND j.item_id = $1
                ORDER BY j.created_at ASC
                LIMIT $2
                """,
                item_id,
                limit,
            )
        else:
            rows = await pool.fetch(
                """
                SELECT j.*, COALESCE(i.title, 'Автоактивация') AS item_title,
                       u.username, u.full_name
                FROM activation_jobs j
                LEFT JOIN items i ON i.id = j.item_id
                LEFT JOIN users u ON u.user_id = j.user_id
                WHERE j.status = 'queued'
                ORDER BY j.created_at ASC
                LIMIT $1
                """,
                limit,
            )
        return [dict(r) for r in rows]

    async def count_queued_activation_jobs(self) -> int:
        pool = self._require_pool()
        val = await pool.fetchval(
            "SELECT COUNT(*) FROM activation_jobs WHERE status = 'queued'"
        )
        return int(val or 0)

    async def mark_activation_job_failed(
        self,
        job_id: int,
        *,
        status: str = "failed",
        reason_code: str | None = None,
        reason_message: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Атомарно переводит задачу в failed/action_required и затирает секреты БЕЗ возврата средств.
        Позволяет пользователю исправить данные и повторно отправить аккаунт по тому же заказу.
        """
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT * FROM activation_jobs
                    WHERE id = $1
                    FOR UPDATE
                    """,
                    job_id,
                )
                if not row:
                    return None
                if row["status"] in ("failed", "action_required", "completed") or row["refunded"]:
                    return None

                updated = await conn.fetchrow(
                    """
                    UPDATE activation_jobs
                    SET status = $2,
                        reason_code = COALESCE($3, reason_code),
                        reason_message = COALESCE($4, reason_message),
                        encrypted_creds = '',
                        updated_at = NOW()
                    WHERE id = $1
                    RETURNING *
                    """,
                    job_id,
                    status,
                    reason_code,
                    reason_message,
                )
                return dict(updated) if updated else None

    async def refund_failed_activation_job(
        self,
        job_id: int,
        *,
        status: str = "failed",
        reason_code: str | None = None,
        reason_message: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Атомарно переводит задачу в failed/action_required, затирает секреты и ровно один раз
        возвращает refund_cents на внутренний баланс пользователя.
        """
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT * FROM activation_jobs
                    WHERE id = $1
                    FOR UPDATE
                    """,
                    job_id,
                )
                if not row:
                    return None
                if row["refunded"]:
                    return None

                refund_cents = max(0, int(row["refund_cents"] or 0))
                if refund_cents > 0:
                    await conn.execute(
                        "UPDATE users SET balance_cents = balance_cents + $2 WHERE user_id = $1",
                        int(row["user_id"]),
                        refund_cents,
                    )

                updated = await conn.fetchrow(
                    """
                    UPDATE activation_jobs
                    SET status = $2,
                        reason_code = COALESCE($3, reason_code),
                        reason_message = COALESCE($4, reason_message),
                        refunded = TRUE,
                        encrypted_creds = '',
                        updated_at = NOW()
                    WHERE id = $1
                    RETURNING *
                    """,
                    job_id,
                    status,
                    reason_code,
                    reason_message,
                )
                return dict(updated) if updated else None

    # --- Ручная выдача под заказ (stock_mode = 'manual_order') ---

    async def get_manual_fulfill_orders(self, limit: int = 30) -> list[dict[str, Any]]:
        """Оплаченные заказы на товары в режиме manual_order, ещё не выданные администратором."""
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT o.*, i.title AS item_title, i.stock_mode,
                   i.price_usd_cents AS item_price_usd_cents,
                   u.username, u.full_name
            FROM orders o
            JOIN items i ON i.id = o.item_id
            JOIN users u ON u.user_id = o.user_id
            WHERE o.status = 'paid'
              AND o.order_type = 'item'
              AND i.stock_mode = 'manual_order'
              AND o.delivered_payload = ''
            ORDER BY o.created_at ASC
            LIMIT $1
            """,
            limit,
        )
        return [dict(r) for r in rows]

    async def count_manual_fulfill_orders(self) -> int:
        pool = self._require_pool()
        val = await pool.fetchval(
            """
            SELECT COUNT(*)
            FROM orders o
            JOIN items i ON i.id = o.item_id
            WHERE o.status = 'paid'
              AND o.order_type = 'item'
              AND i.stock_mode = 'manual_order'
              AND o.delivered_payload = ''
            """
        )
        return int(val or 0)

    async def get_user_pending_manual_orders(self, user_id: int) -> list[dict[str, Any]]:
        """Оплаченные заказы пользователя в режиме manual_order, ожидающие выдачи админом."""
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT o.*, i.title AS item_title
            FROM orders o
            JOIN items i ON i.id = o.item_id
            WHERE o.user_id = $1
              AND o.status = 'paid'
              AND o.order_type = 'item'
              AND i.stock_mode = 'manual_order'
              AND o.delivered_payload = ''
            ORDER BY o.created_at DESC
            """,
            user_id,
        )
        return [dict(r) for r in rows]

    async def fulfill_manual_order(
        self, order_id: int, payload: str, admin_id: int
    ) -> dict[str, Any] | None:
        """Сохраняет выданные админом данные (аккаунт/код/ссылку) в заказ (ровно 1 раз)."""
        clean = (payload or "").strip()
        if not clean:
            return None
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            UPDATE orders
            SET delivered_payload = $2,
                reviewed_by = $3,
                updated_at = NOW()
            WHERE id = $1
              AND status = 'paid'
              AND delivered_payload = ''
            RETURNING *
            """,
            order_id,
            clean,
            admin_id,
        )
        return dict(row) if row else None

    async def refund_manual_order(
        self,
        order_id: int,
        admin_id: int,
        *,
        refund_usd_cents: int = 0,
        refund_bonus_stars: int = 0,
    ) -> dict[str, Any] | None:
        """Атомарно отменяет невыданный manual_order и возвращает средства на баланс или бонусы."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT * FROM orders
                    WHERE id = $1 AND status = 'paid' AND delivered_payload = ''
                    FOR UPDATE
                    """,
                    order_id,
                )
                if not row:
                    return None

                uid = int(row["user_id"])
                if refund_bonus_stars > 0:
                    await conn.execute(
                        "UPDATE users SET bonus_stars = bonus_stars + $2 WHERE user_id = $1",
                        uid,
                        int(refund_bonus_stars),
                    )
                    await conn.execute(
                        """
                        INSERT INTO bonus_transactions (user_id, amount, reason)
                        VALUES ($1, $2, 'order_refund')
                        """,
                        uid,
                        int(refund_bonus_stars),
                    )
                elif refund_usd_cents > 0:
                    await conn.execute(
                        "UPDATE users SET balance_cents = balance_cents + $2 WHERE user_id = $1",
                        uid,
                        int(refund_usd_cents),
                    )

                updated = await conn.fetchrow(
                    """
                    UPDATE orders
                    SET status = 'refunded',
                        reviewed_by = $2,
                        updated_at = NOW()
                    WHERE id = $1
                    RETURNING *
                    """,
                    order_id,
                    admin_id,
                )
                return dict(updated) if updated else None

    # --- Логи покупок для администратора ---

    async def get_orders_log(
        self,
        status_filter: str = "all",
        limit: int = 8,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Возвращает страницу логов заказов/покупок и общее количество по фильтру."""
        pool = self._require_pool()
        where_clause = "TRUE"
        if status_filter == "paid":
            where_clause = "o.status = 'paid'"
        elif status_filter == "pending":
            where_clause = "o.status = 'pending'"
        elif status_filter == "refunded":
            where_clause = "o.status IN ('refunded', 'rejected', 'cancelled')"

        total = await pool.fetchval(
            f"SELECT COUNT(*) FROM orders o WHERE {where_clause}"
        )
        rows = await pool.fetch(
            f"""
            SELECT o.*,
                   COALESCE(i.title, 'Пополнение баланса') AS item_title,
                   COALESCE(i.stock_mode, '') AS stock_mode,
                   COALESCE(u.username, '') AS username,
                   COALESCE(u.full_name, '') AS full_name
            FROM orders o
            LEFT JOIN items i ON i.id = o.item_id
            LEFT JOIN users u ON u.user_id = o.user_id
            WHERE {where_clause}
            ORDER BY o.created_at DESC, o.id DESC
            LIMIT $1 OFFSET $2
            """,
            max(1, int(limit)),
            max(0, int(offset)),
        )
        return [dict(r) for r in rows], int(total or 0)

    async def get_purchase_log_summary(self) -> dict[str, int]:
        """Сводка по оплаченным покупкам и пополнениям для шапки логов."""
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE status = 'paid' AND order_type = 'item') AS paid_items_count,
                COALESCE(SUM(amount) FILTER (WHERE status = 'paid' AND order_type = 'item' AND currency = 'USD_CENTS'), 0) AS paid_usd_cents,
                COALESCE(SUM(amount) FILTER (WHERE status = 'paid' AND order_type = 'item' AND currency = 'XTR'), 0) AS paid_stars,
                COALESCE(SUM(amount) FILTER (WHERE status = 'paid' AND order_type = 'item' AND currency = 'RUB'), 0) AS paid_rub,
                COALESCE(SUM(amount) FILTER (WHERE status = 'paid' AND order_type = 'item' AND currency = 'BONUS'), 0) AS paid_bonus,
                COALESCE(SUM(amount) FILTER (WHERE status = 'paid' AND order_type = 'topup' AND currency = 'USD_CENTS'), 0) AS topups_usd_cents
            FROM orders
            """
        )
        if not row:
            return {
                "paid_items_count": 0,
                "paid_usd_cents": 0,
                "paid_stars": 0,
                "paid_rub": 0,
                "paid_bonus": 0,
                "topups_usd_cents": 0,
            }
        return {k: int(row[k] or 0) for k in row.keys()}
