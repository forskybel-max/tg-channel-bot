import os
import random
import secrets
import ssl
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse
import asyncpg

from app.config import (
    ACTIVATION_GUIDE_URL,
    ACTIVATION_SITE_URL,
    DEFAULT_INFO_TEXT,
    DEFAULT_MAX_TX_RUB,
    DEFAULT_VERIFICATION_CODE,
    DEFAULT_WELCOME_TEXT,
)
from app.product_types import is_skill_item, is_stock_based
from app.validators import (
    INT32_MAX,
    encode_delivered_payload,
    escape_ilike,
    parse_pos_int,
)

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
    "attachments_json",
    "copy_snippet",
    "stock_mode",
    "is_paid",
    "price_usd_cents",
    "price_rub",
    "price_stars",
    "price_bonus_stars",
    "bulk_discounts_json",
    "activation_url",
    "guide_url",
    "is_active",
    "sort_order",
}

ALLOWED_CATEGORY_FIELDS = {
    "title",
    "icon",
    "banner_photo_id",
    "sort_order",
    "is_active",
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
            ca_file = os.getenv("DB_SSL_CA_FILE", "").strip()
            if ca_file and os.path.isfile(ca_file):
                ssl_ctx = ssl.create_default_context(cafile=ca_file)
                ssl_ctx.check_hostname = True
                ssl_ctx.verify_mode = ssl.CERT_REQUIRED
            else:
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
                    icon TEXT NOT NULL DEFAULT '',
                    banner_photo_id TEXT NOT NULL DEFAULT '',
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                ALTER TABLE categories
                    ADD COLUMN IF NOT EXISTS icon TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS banner_photo_id TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;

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
                    attachments_json TEXT NOT NULL DEFAULT '[]',
                    copy_snippet TEXT NOT NULL DEFAULT '',
                    stock_mode TEXT NOT NULL DEFAULT 'unlimited',
                    is_paid BOOLEAN NOT NULL DEFAULT FALSE,
                    price_usd_cents INTEGER NOT NULL DEFAULT 0,
                    price_rub INTEGER NOT NULL DEFAULT 0,
                    price_stars INTEGER NOT NULL DEFAULT 0,
                    price_bonus_stars INTEGER NOT NULL DEFAULT 0,
                    bulk_discounts_json TEXT NOT NULL DEFAULT '[]',
                    activation_url TEXT NOT NULL DEFAULT '',
                    guide_url TEXT NOT NULL DEFAULT '',
                    claims_count INTEGER NOT NULL DEFAULT 0,
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                ALTER TABLE items
                    ADD COLUMN IF NOT EXISTS icon_emoji_id TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS stock_mode TEXT NOT NULL DEFAULT 'unlimited',
                    ADD COLUMN IF NOT EXISTS price_usd_cents INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS instruction_text TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS price_bonus_stars INTEGER NOT NULL DEFAULT 0,
                    ADD COLUMN IF NOT EXISTS bulk_discounts_json TEXT NOT NULL DEFAULT '[]',
                    ADD COLUMN IF NOT EXISTS activation_url TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS guide_url TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS attachments_json TEXT NOT NULL DEFAULT '[]';

                UPDATE items
                SET stock_mode = 'keys'
                WHERE is_paid = TRUE AND stock_mode NOT IN ('keys', 'accounts', 'links', 'digital');

                UPDATE items
                SET stock_mode = 'keys'
                WHERE stock_mode IN ('subhelp_auto', 'manual_order');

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
                    item_id INTEGER REFERENCES items(id) ON DELETE SET NULL,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    payment_method TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    currency TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    delivery_status TEXT NOT NULL DEFAULT 'delivered',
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
                    ADD COLUMN IF NOT EXISTS delivered_payload TEXT NOT NULL DEFAULT '',
                    ADD COLUMN IF NOT EXISTS delivery_status TEXT NOT NULL DEFAULT 'delivered';

                CREATE TABLE IF NOT EXISTS used_payment_txs (
                    tx_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE RESTRICT,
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
                    order_id INTEGER REFERENCES orders(id) ON DELETE SET NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                ALTER TABLE bonus_transactions
                    ADD COLUMN IF NOT EXISTS order_id INTEGER REFERENCES orders(id) ON DELETE SET NULL;

                CREATE TABLE IF NOT EXISTS bot_fsm_states (
                    storage_key TEXT PRIMARY KEY,
                    state TEXT,
                    data JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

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
                CREATE INDEX IF NOT EXISTS idx_orders_waiting_codes ON orders(item_id, created_at ASC, id ASC) WHERE status = 'paid' AND delivery_status = 'waiting_codes';
                CREATE INDEX IF NOT EXISTS idx_orders_ext_invoice ON orders(external_invoice_id) WHERE external_invoice_id != '';
                CREATE INDEX IF NOT EXISTS idx_orders_pending_exp ON orders(expires_at) WHERE status = 'pending' AND expires_at IS NOT NULL;
                CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_pending_usdt_milli ON orders(payment_method, expected_amount_milli) WHERE status = 'pending' AND expected_amount_milli > 0;
                CREATE INDEX IF NOT EXISTS idx_bonus_tx_user_id ON bonus_transactions(user_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_bonus_tx_order_id ON bonus_transactions(order_id) WHERE order_id IS NOT NULL;

                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint WHERE conname = 'users_no_self_ref'
                    ) THEN
                        ALTER TABLE users ADD CONSTRAINT users_no_self_ref CHECK (referred_by IS NULL OR referred_by <> user_id) NOT VALID;
                    END IF;
                END $$;

                DO $$
                DECLARE
                    c_name TEXT;
                BEGIN
                    SELECT conname INTO c_name
                    FROM pg_constraint
                    WHERE conrelid = 'orders'::regclass
                      AND contype = 'f'
                      AND confrelid = 'items'::regclass
                      AND confdeltype = 'c'
                    LIMIT 1;
                    IF c_name IS NOT NULL THEN
                        EXECUTE format('ALTER TABLE orders DROP CONSTRAINT %I', c_name);
                        ALTER TABLE orders ADD CONSTRAINT orders_item_id_fkey FOREIGN KEY (item_id) REFERENCES items(id) ON DELETE SET NULL;
                    END IF;

                    SELECT conname INTO c_name
                    FROM pg_constraint
                    WHERE conrelid = 'used_payment_txs'::regclass
                      AND contype = 'f'
                      AND confrelid = 'orders'::regclass
                      AND confdeltype = 'c'
                    LIMIT 1;
                    IF c_name IS NOT NULL THEN
                        EXECUTE format('ALTER TABLE used_payment_txs DROP CONSTRAINT %I', c_name);
                        ALTER TABLE used_payment_txs ADD CONSTRAINT used_payment_txs_order_id_fkey FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE RESTRICT;
                    END IF;
                END $$;

                ALTER TABLE bot_settings ENABLE ROW LEVEL SECURITY;
                ALTER TABLE users ENABLE ROW LEVEL SECURITY;
                ALTER TABLE categories ENABLE ROW LEVEL SECURITY;
                ALTER TABLE items ENABLE ROW LEVEL SECURITY;
                ALTER TABLE item_stock ENABLE ROW LEVEL SECURITY;
                ALTER TABLE user_items ENABLE ROW LEVEL SECURITY;
                ALTER TABLE orders ENABLE ROW LEVEL SECURITY;
                ALTER TABLE used_payment_txs ENABLE ROW LEVEL SECURITY;
                ALTER TABLE bonus_transactions ENABLE ROW LEVEL SECURITY;
                ALTER TABLE bot_fsm_states ENABLE ROW LEVEL SECURITY;
                """
            )

            defaults = {
                "welcome_text": DEFAULT_WELCOME_TEXT,
                "welcome_photo_id": "",
                "catalog_photo_id": "",
                "guides_photo_id": "",
                "profile_photo_id": "",
                "exchange_photo_id": "",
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
                "enable_platega": "0",
                "platega_merchant_id": "",
                "platega_api_secret": "",
                "platega_min_rub": "10",
                "stars_per_usd": "77",
                "rub_per_usd": "95",
                "auto_rub_rate": "1",
                "rub_rate_markup_pct": "5",
                "rub_live_base": "",
                "rub_live_source": "",
                "rub_live_updated_at": "",
                "max_tx_rub": str(DEFAULT_MAX_TX_RUB),
                "verification_code": DEFAULT_VERIFICATION_CODE,
                "ref_join_bonus": "1",
                "ref_first_buy_bonus": "10",
                "ref_repeat_buy_bonus": "2",
                "self_first_buy_bonus": "5",
                "self_repeat_buy_bonus": "2",
                "bonus_banner_photo_id": "",
                "share_card_photo_id": "",
            }
            for k, v in defaults.items():
                await conn.execute(
                    "INSERT INTO bot_settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING",
                    k,
                    v,
                )

            category_icon_upgrades = [
                ("google ai", ["", "💎", "5796314805564346672"], "5794295402136081349"),
                ("chatgpt", ["", "🤖"], "5796185041717433060"),
                ("claude", ["", "🧡"], "5472164874886846699"),
                ("perplexity", ["", "🔎"], "5309965701241379366"),
                ("capcut", ["", "🎬", "5375464961822695044"], "5299027188337653178"),
                ("spotify", ["", "🎵"], "5796304385973686816"),
                ("fortnite", ["", "🎮"], "5467583879948803288"),
                ("прокси", ["", "🌐"], "5224450179368767019"),
                ("скиллы", ["", "⚡️", "⚡", "5431449001532594346"], "5280871893426022975"),
                ("разное", ["", "🧩"], "5213306719215577669"),
            ]
            for cat_title_l, legacy_icons, new_icon in category_icon_upgrades:
                await conn.execute(
                    """
                    UPDATE categories
                    SET icon = $3
                    WHERE section = 'shop'
                      AND lower(title) = $1
                      AND icon = ANY($2::text[])
                    """,
                    cat_title_l,
                    legacy_icons,
                    new_icon,
                )

            migr_links = await conn.fetchval(
                "SELECT value FROM bot_settings WHERE key = 'migr_item_links_v1'"
            )
            if not migr_links:
                await conn.execute(
                    """
                    UPDATE items
                    SET activation_url = $1, guide_url = $2
                    WHERE stock_mode = 'keys' AND activation_url = '' AND guide_url = ''
                    """,
                    ACTIVATION_SITE_URL,
                    ACTIVATION_GUIDE_URL,
                )
                await conn.execute(
                    "INSERT INTO bot_settings (key, value) VALUES ('migr_item_links_v1', '1') ON CONFLICT (key) DO NOTHING"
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

    async def process_purchase_bonuses(
        self,
        buyer_id: int,
        order_id: int | None = None,
    ) -> dict[str, Any]:
        pool = self._require_pool()
        settings = await self.get_all_settings()

        def _int_set(key: str, default: int) -> int:
            try:
                return max(0, int(settings.get(key, str(default)) or str(default)))
            except ValueError:
                return default

        ref_first = _int_set("ref_first_buy_bonus", 10)
        ref_repeat = _int_set("ref_repeat_buy_bonus", 2)
        self_first = _int_set("self_first_buy_bonus", 5)
        self_repeat = _int_set("self_repeat_buy_bonus", 2)

        async with pool.acquire() as conn:
            async with conn.transaction():
                if order_id is not None:
                    ord_row = await conn.fetchrow(
                        """
                        SELECT id, user_id, item_id, order_type, payment_method, status, delivery_status
                        FROM orders
                        WHERE id = $1
                        FOR UPDATE
                        """,
                        int(order_id),
                    )
                    if not ord_row:
                        return {}
                    if int(ord_row["user_id"]) != int(buyer_id):
                        return {}
                    if (
                        ord_row["status"] != "paid"
                        or ord_row["order_type"] != "item"
                        or ord_row["payment_method"] == "bonus"
                        or ord_row["delivery_status"] != "delivered"
                    ):
                        # Не начисляем бонусы для заказов в ожидании кодов, пополнений, бонусных обменов или неоплаченных
                        return {}

                    if ord_row["item_id"] is not None:
                        item_row = await conn.fetchrow(
                            """
                            SELECT i.title, i.stock_mode, i.is_paid,
                                   COALESCE(c.title, '') AS category_title
                            FROM items i
                            LEFT JOIN categories c ON c.id = i.category_id
                            WHERE i.id = $1
                            """,
                            int(ord_row["item_id"]),
                        )
                        if item_row and (
                            not bool(item_row["is_paid"])
                            or is_skill_item(dict(item_row))
                        ):
                            # За бесплатные товары и скиллы бонусы не начисляются (и не сжигают слот 1-й покупки)
                            return {}

                    already_rewarded = await conn.fetchval(
                        """
                        SELECT 1
                        FROM bonus_transactions
                        WHERE order_id = $1
                          AND reason IN ('self_first_buy', 'self_repeat_buy', 'ref_first_buy', 'ref_repeat_buy')
                        LIMIT 1
                        """,
                        int(order_id),
                    )
                    if already_rewarded:
                        return {}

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
                        INSERT INTO bonus_transactions (user_id, amount, reason, related_user_id, order_id)
                        VALUES ($1, $2, $3, $1, $4)
                        """,
                        buyer_id,
                        buyer_bonus,
                        "self_first_buy" if is_first else "self_repeat_buy",
                        int(order_id) if order_id is not None else None,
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
                            INSERT INTO bonus_transactions (user_id, amount, reason, related_user_id, order_id)
                            VALUES ($1, $2, $3, $4, $5)
                            """,
                            referrer_id,
                            ref_bonus,
                            "ref_first_buy" if is_first else "ref_repeat_buy",
                            buyer_id,
                            int(order_id) if order_id is not None else None,
                        )

                return {
                    "is_first": is_first,
                    "buyer_bonus": buyer_bonus,
                    "referrer_id": referrer_id,
                    "ref_bonus": ref_bonus,
                    "buyer_username": u["username"] or "",
                    "buyer_name": u["full_name"] or "",
                }

    async def _revoke_purchase_bonuses_in_tx(
        self,
        conn: asyncpg.Connection,
        order_id: int,
        buyer_id: int,
        settings: dict[str, str],
    ) -> dict[str, int | None]:
        """
        Откатывает начисленные бонусы (покупателю и рефереру) и paid_orders_count при отмене/возврате заказа.
        Безопасно обрабатывает отмену как 1-й, так и повторной покупки в любом порядке.
        """
        already_clawed = await conn.fetchval(
            """
            SELECT 1
            FROM bonus_transactions
            WHERE order_id = $1
              AND reason IN ('order_cancel_clawback', 'ref_cancel_clawback')
            LIMIT 1
            """,
            order_id,
        )
        if already_clawed:
            return {"buyer_clawback": 0, "referrer_id": None, "ref_clawback": 0}

        reward_rows = await conn.fetch(
            """
            SELECT id, user_id, amount, reason, related_user_id
            FROM bonus_transactions
            WHERE order_id = $1
              AND reason IN ('self_first_buy', 'self_repeat_buy', 'ref_first_buy', 'ref_repeat_buy')
            """,
            order_id,
        )
        if not reward_rows:
            return {"buyer_clawback": 0, "referrer_id": None, "ref_clawback": 0}

        def _int_set(key: str, default: int) -> int:
            try:
                return max(0, int(settings.get(key, str(default)) or str(default)))
            except ValueError:
                return default

        ref_first = _int_set("ref_first_buy_bonus", 10)
        ref_repeat = _int_set("ref_repeat_buy_bonus", 2)
        self_first = _int_set("self_first_buy_bonus", 5)
        self_repeat = _int_set("self_repeat_buy_bonus", 2)

        u_row = await conn.fetchrow(
            """
            UPDATE users
            SET paid_orders_count = GREATEST(0, paid_orders_count - 1)
            WHERE user_id = $1
            RETURNING paid_orders_count, bonus_stars
            """,
            buyer_id,
        )
        remaining_orders = int(u_row["paid_orders_count"]) if u_row else 0
        current_buyer_bonus = int(u_row["bonus_stars"]) if u_row else 0

        order_buyer_earned = sum(
            int(r["amount"])
            for r in reward_rows
            if r["reason"] in ("self_first_buy", "self_repeat_buy")
        )
        net_buyer_earned = int(
            await conn.fetchval(
                """
                SELECT COALESCE(SUM(amount), 0)
                FROM bonus_transactions
                WHERE user_id = $1
                  AND reason IN ('self_first_buy', 'self_repeat_buy', 'order_cancel_clawback')
                """,
                buyer_id,
            )
            or 0
        )
        target_buyer = (
            0
            if remaining_orders <= 0
            else (self_first + (remaining_orders - 1) * self_repeat)
        )
        buyer_clawback = min(
            max(0, order_buyer_earned),
            max(0, net_buyer_earned - target_buyer),
        )
        if remaining_orders <= 0 and order_buyer_earned > 0:
            buyer_clawback = max(0, net_buyer_earned)
        actual_buyer_deduct = min(current_buyer_bonus, buyer_clawback)
        if buyer_clawback > 0:
            if actual_buyer_deduct > 0:
                await conn.execute(
                    "UPDATE users SET bonus_stars = GREATEST(0, bonus_stars - $2) WHERE user_id = $1",
                    buyer_id,
                    actual_buyer_deduct,
                )
            await conn.execute(
                """
                INSERT INTO bonus_transactions (user_id, amount, reason, related_user_id, order_id)
                VALUES ($1, $2, 'order_cancel_clawback', $1, $3)
                """,
                buyer_id,
                -actual_buyer_deduct,
                order_id,
            )

        ref_tx = next(
            (r for r in reward_rows if r["reason"] in ("ref_first_buy", "ref_repeat_buy")),
            None,
        )
        referrer_id = int(ref_tx["user_id"]) if ref_tx else None
        ref_clawback = 0
        if referrer_id:
            order_ref_earned = sum(
                int(r["amount"])
                for r in reward_rows
                if r["reason"] in ("ref_first_buy", "ref_repeat_buy")
            )
            ref_u_row = await conn.fetchrow(
                "SELECT bonus_stars FROM users WHERE user_id = $1 FOR UPDATE",
                referrer_id,
            )
            current_ref_bonus = int(ref_u_row["bonus_stars"]) if ref_u_row else 0
            net_ref_earned = int(
                await conn.fetchval(
                    """
                    SELECT COALESCE(SUM(amount), 0)
                    FROM bonus_transactions
                    WHERE user_id = $1
                      AND related_user_id = $2
                      AND reason IN ('ref_first_buy', 'ref_repeat_buy', 'ref_cancel_clawback')
                    """,
                    referrer_id,
                    buyer_id,
                )
                or 0
            )
            target_ref = (
                0
                if remaining_orders <= 0
                else (ref_first + (remaining_orders - 1) * ref_repeat)
            )
            ref_clawback = min(
                max(0, order_ref_earned),
                max(0, net_ref_earned - target_ref),
            )
            if remaining_orders <= 0 and order_ref_earned > 0:
                ref_clawback = max(0, net_ref_earned)
            actual_ref_deduct = min(current_ref_bonus, ref_clawback)
            if ref_clawback > 0:
                if actual_ref_deduct > 0:
                    await conn.execute(
                        "UPDATE users SET bonus_stars = GREATEST(0, bonus_stars - $2) WHERE user_id = $1",
                        referrer_id,
                        actual_ref_deduct,
                    )
                await conn.execute(
                    """
                    INSERT INTO bonus_transactions (user_id, amount, reason, related_user_id, order_id)
                    VALUES ($1, $2, 'ref_cancel_clawback', $3, $4)
                    """,
                    referrer_id,
                    -actual_ref_deduct,
                    buyer_id,
                    order_id,
                )

        return {
            "buyer_clawback": buyer_clawback,
            "referrer_id": referrer_id,
            "ref_clawback": ref_clawback,
        }

    async def spend_bonus_for_item(
        self, user_id: int, item_id: int, quantity: int = 1
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """
        Обмен бонусных звёзд на товар (поддерживает и бесплатные гайды, и выдачу кодов со склада).
        Если кодов на складе не хватает — заказ НЕ отменяется, а переходит в delivery_status='waiting_codes'.
        Возвращает (ok, status_msg, order_info).
        """
        qty = max(1, int(quantity))
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                # Сначала блокируем строку пользователя — защита от гонки двойного клика на non-stock товаре
                u = await conn.fetchrow(
                    "SELECT bonus_stars FROM users WHERE user_id = $1 FOR UPDATE",
                    user_id,
                )
                item = await conn.fetchrow(
                    """
                    SELECT i.*, COALESCE(c.is_active, TRUE) AS cat_active
                    FROM items i
                    LEFT JOIN categories c ON c.id = i.category_id
                    WHERE i.id = $1
                    """,
                    item_id,
                )
                if not item or not item["is_active"] or not item["cat_active"]:
                    return False, "unavailable", None

                is_keys = is_stock_based(item)
                if not is_keys:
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
                if total_cost <= 0 or total_cost > INT32_MAX:
                    return False, "invalid_price", None

                balance = int(u["bonus_stars"]) if u else 0
                if balance < total_cost:
                    return False, f"insufficient:{balance}:{total_cost}", None

                claimed_keys: list[str] = []
                stock_ids: list[int] = []
                delivery_status = "delivered"
                missing_count = 0

                if is_keys:
                    # FIFO-защита: не обгоняем старые waiting_codes заказы
                    has_waiting = await conn.fetchval(
                        """
                        SELECT 1 FROM orders
                        WHERE item_id = $1 AND status = 'paid' AND delivery_status = 'waiting_codes'
                        LIMIT 1
                        """,
                        item_id,
                    )
                    if has_waiting:
                        delivery_status = "waiting_codes"
                        missing_count = qty
                    else:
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
                        claimed_keys = [r["payload"] for r in stock_rows]
                        stock_ids = [r["id"] for r in stock_rows]
                        if len(stock_rows) < qty:
                            delivery_status = "waiting_codes"
                            missing_count = qty - len(stock_rows)

                order_code = generate_order_code()
                delivered_out = claimed_keys if delivery_status == "delivered" else []
                delivered_str = encode_delivered_payload(delivered_out)
                order_id = await conn.fetchval(
                    """
                    INSERT INTO orders (
                        order_code, order_type, user_id, item_id, quantity,
                        payment_method, amount, currency, status, delivery_status,
                        delivered_payload, receipt_note
                    )
                    VALUES ($1, 'item', $2, $3, $4, 'bonus', $5, 'BONUS', 'paid', $6, $7, 'Bonus exchange')
                    RETURNING id
                    """,
                    order_code,
                    user_id,
                    item_id,
                    qty,
                    total_cost,
                    delivery_status,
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
                    INSERT INTO bonus_transactions (user_id, amount, reason, order_id)
                    VALUES ($1, $2, 'spend_bonus', $3)
                    """,
                    user_id,
                    -total_cost,
                    int(order_id),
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
                        "keys": delivered_out,
                        "delivery_status": delivery_status,
                        "reserved_count": len(stock_ids),
                        "missing_count": missing_count,
                    },
                )

    async def pay_with_balance(
        self, user_id: int, item_id: int, quantity: int, total_usd_cents: int
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Мгновенная покупка товара с внутреннего баланса пользователя (USD центы)."""
        qty = max(1, int(quantity))
        cost_cents = int(total_usd_cents)
        if cost_cents <= 0 or cost_cents > INT32_MAX:
            return False, "invalid_price", None
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                # Сначала блокируем пользователя — защита от гонки двойного клика
                u = await conn.fetchrow(
                    "SELECT balance_cents FROM users WHERE user_id = $1 FOR UPDATE",
                    user_id,
                )
                item = await conn.fetchrow(
                    """
                    SELECT i.*, COALESCE(c.is_active, TRUE) AS cat_active
                    FROM items i
                    LEFT JOIN categories c ON c.id = i.category_id
                    WHERE i.id = $1
                    """,
                    item_id,
                )
                if not item or not item["is_active"] or not item["cat_active"]:
                    return False, "unavailable", None
                if not item["is_paid"]:
                    return False, "not_paid", None

                is_keys = is_stock_based(item)
                if not is_keys:
                    already = await conn.fetchval(
                        "SELECT 1 FROM user_items WHERE user_id = $1 AND item_id = $2",
                        user_id,
                        item_id,
                    )
                    if already:
                        return False, "already_owned", None
                    qty = 1

                bal = int(u["balance_cents"]) if u else 0
                if bal < cost_cents:
                    return False, f"insufficient:{bal}:{cost_cents}", None

                claimed_keys: list[str] = []
                stock_ids: list[int] = []
                delivery_status = "delivered"
                missing_count = 0

                if is_keys:
                    has_waiting = await conn.fetchval(
                        """
                        SELECT 1 FROM orders
                        WHERE item_id = $1 AND status = 'paid' AND delivery_status = 'waiting_codes'
                        LIMIT 1
                        """,
                        item_id,
                    )
                    if has_waiting:
                        delivery_status = "waiting_codes"
                        missing_count = qty
                    else:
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
                        claimed_keys = [r["payload"] for r in stock_rows]
                        stock_ids = [r["id"] for r in stock_rows]
                        if len(stock_rows) < qty:
                            delivery_status = "waiting_codes"
                            missing_count = qty - len(stock_rows)

                order_code = generate_order_code()
                delivered_out = claimed_keys if delivery_status == "delivered" else []
                delivered_str = encode_delivered_payload(delivered_out)
                order_id = await conn.fetchval(
                    """
                    INSERT INTO orders (
                        order_code, order_type, user_id, item_id, quantity,
                        payment_method, amount, currency, status, delivery_status,
                        delivered_payload, receipt_note
                    )
                    VALUES ($1, 'item', $2, $3, $4, 'balance', $5, 'USD_CENTS', 'paid', $6, $7, 'Paid from balance')
                    RETURNING id
                    """,
                    order_code,
                    user_id,
                    item_id,
                    qty,
                    cost_cents,
                    delivery_status,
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
                        "keys": delivered_out,
                        "delivery_status": delivery_status,
                        "reserved_count": len(stock_ids),
                        "missing_count": missing_count,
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

    async def create_category(
        self, title: str, section: str = "guides", icon: str = ""
    ) -> int:
        pool = self._require_pool()
        cat_id = await pool.fetchval(
            """
            INSERT INTO categories (title, section, icon, sort_order)
            VALUES (
                $1,
                $2,
                $3,
                COALESCE((SELECT MAX(sort_order) FROM categories WHERE section = $2), 0) + 1
            )
            RETURNING id
            """,
            title.strip(),
            section,
            (icon or "").strip(),
        )
        return int(cat_id)

    async def get_categories(
        self,
        section: str | None = None,
        only_with_active_items: bool = False,
        include_hidden: bool = True,
    ) -> list[dict[str, Any]]:
        pool = self._require_pool()
        is_paid_filter = None
        if section == "guides":
            is_paid_filter = False
        elif section == "shop":
            is_paid_filter = True

        active_clause = "" if include_hidden else "AND c.is_active = TRUE"
        if section:
            rows = await pool.fetch(
                f"""
                SELECT c.*,
                       COUNT(i.id) FILTER (
                           WHERE i.is_active = TRUE AND ($2::boolean IS NULL OR i.is_paid = $2)
                       ) AS active_count
                FROM categories c
                LEFT JOIN items i ON i.category_id = c.id
                WHERE c.section = $1 {active_clause}
                GROUP BY c.id
                ORDER BY c.sort_order ASC, c.id ASC
                """,
                section,
                is_paid_filter,
            )
        else:
            where_all = "" if include_hidden else "WHERE c.is_active = TRUE"
            rows = await pool.fetch(
                f"""
                SELECT c.*,
                       COUNT(i.id) FILTER (WHERE i.is_active = TRUE) AS active_count
                FROM categories c
                LEFT JOIN items i ON i.category_id = c.id
                {where_all}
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

    async def update_category_field(
        self, cat_id: int, field: str, value: Any
    ) -> None:
        if field not in ALLOWED_CATEGORY_FIELDS:
            raise ValueError(f"Forbidden category field update: {field}")
        pool = self._require_pool()
        await pool.execute(
            f"UPDATE categories SET {field} = $1 WHERE id = $2",
            value,
            cat_id,
        )

    async def move_category(self, cat_id: int, direction: int) -> bool:
        """Сдвигает категорию вверх (direction < 0) или вниз (direction > 0) внутри её раздела."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT id, section FROM categories WHERE id = $1", cat_id
                )
                if not row:
                    return False
                section = row["section"]
                rows = await conn.fetch(
                    """
                    SELECT id, sort_order
                    FROM categories
                    WHERE section = $1
                    ORDER BY sort_order ASC, id ASC
                    FOR UPDATE
                    """,
                    section,
                )
                if len(rows) < 2:
                    return False

                orders = [int(r["sort_order"]) for r in rows]
                if len(set(orders)) < len(orders):
                    for idx_num, r in enumerate(rows, start=1):
                        await conn.execute(
                            "UPDATE categories SET sort_order = $1 WHERE id = $2",
                            idx_num,
                            int(r["id"]),
                        )
                    orders = list(range(1, len(rows) + 1))

                ids = [int(r["id"]) for r in rows]
                if cat_id not in ids:
                    return False
                pos = ids.index(cat_id)
                target = pos - 1 if direction < 0 else pos + 1
                if target < 0 or target >= len(ids):
                    return False

                await conn.execute(
                    "UPDATE categories SET sort_order = $1 WHERE id = $2",
                    orders[target],
                    ids[pos],
                )
                await conn.execute(
                    "UPDATE categories SET sort_order = $1 WHERE id = $2",
                    orders[pos],
                    ids[target],
                )
                return True

    async def seed_ai_categories(self) -> int:
        """Создаёт недостающие категории магазина в разделе 'shop'. Возвращает число созданных."""
        preset = [
            ("Google AI", "5794295402136081349"),
            ("ChatGPT", "5796185041717433060"),
            ("Claude", "5472164874886846699"),
            ("Perplexity", "5309965701241379366"),
            ("CapCut", "5299027188337653178"),
            ("Spotify", "5796304385973686816"),
            ("Fortnite", "5467583879948803288"),
            ("Прокси", "5224450179368767019"),
            ("Скиллы", "5280871893426022975"),
            ("Разное", "5213306719215577669"),
        ]
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                existing_rows = await conn.fetch(
                    "SELECT lower(title) AS t FROM categories WHERE section = 'shop'"
                )
                existing = {str(r["t"]) for r in existing_rows}
                max_order = int(
                    await conn.fetchval(
                        "SELECT COALESCE(MAX(sort_order), 0) FROM categories WHERE section = 'shop'"
                    )
                    or 0
                )
                created = 0
                for title, icon in preset:
                    if title.lower() in existing:
                        continue
                    max_order += 1
                    await conn.execute(
                        """
                        INSERT INTO categories (title, section, icon, sort_order, is_active)
                        VALUES ($1, 'shop', $2, $3, TRUE)
                        """,
                        title,
                        icon,
                        max_order,
                    )
                    existing.add(title.lower())
                    created += 1
                return created

    async def auto_assign_items_by_keywords(self) -> int:
        """Назначает категории платным товарам без категории по ключевым словам в названии."""
        rules: list[tuple[tuple[str, ...], str]] = [
            (("google", "gemini"), "google ai"),
            (("gpt", "openai", "chatgpt", "sora"), "chatgpt"),
            (("claude", "anthropic"), "claude"),
            (("perplexity",), "perplexity"),
            (("capcut",), "capcut"),
            (("spotify",), "spotify"),
            (("fortnite", "в-бакс", "vbuck"), "fortnite"),
            (("proxy", "прокси"), "прокси"),
            (
                (
                    "skill",
                    "скилл",
                    "reels",
                    "blender",
                    "voxel",
                    "parallax",
                    "montage",
                    "cartoon",
                    "documentary",
                    "vox",
                ),
                "скиллы",
            ),
        ]
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                cat_rows = await conn.fetch(
                    "SELECT id, lower(title) AS t FROM categories WHERE section = 'shop'"
                )
                cat_map = {str(r["t"]): int(r["id"]) for r in cat_rows}
                if not cat_map:
                    return 0

                item_rows = await conn.fetch(
                    "SELECT id, title FROM items WHERE is_paid = TRUE AND category_id IS NULL"
                )
                assigned = 0
                for it in item_rows:
                    title_l = str(it["title"] or "").lower()
                    matched_cat_id: int | None = None
                    for keywords, cat_key in rules:
                        if cat_key in cat_map and any(kw in title_l for kw in keywords):
                            matched_cat_id = cat_map[cat_key]
                            break
                    if matched_cat_id is not None:
                        await conn.execute(
                            "UPDATE items SET category_id = $1 WHERE id = $2",
                            matched_cat_id,
                            int(it["id"]),
                        )
                        assigned += 1
                return assigned

    async def delete_category(self, cat_id: int) -> None:
        pool = self._require_pool()
        await pool.execute("DELETE FROM categories WHERE id = $1", cat_id)

    # --- Материалы и Склад (item_stock) ---

    async def create_item(
        self,
        title: str,
        description: str = "",
        cover_photo_id: str = "",
        icon_emoji_id: str = "",
        content_text: str = "",
        instruction_text: str = "",
        file_id: str = "",
        file_type: str = "",
        attachments_json: str = "[]",
        copy_snippet: str = "",
        category_id: int | None = None,
        stock_mode: str = "unlimited",
        is_paid: bool = False,
        price_usd_cents: int = 0,
        price_rub: int = 0,
        price_stars: int = 0,
        price_bonus_stars: int = 0,
        is_active: bool = True,
        activation_url: str = "",
        guide_url: str = "",
    ) -> int:
        pool = self._require_pool()
        item_id = await pool.fetchval(
            """
            INSERT INTO items (
                category_id, title, description, cover_photo_id, icon_emoji_id,
                content_text, instruction_text, file_id, file_type, attachments_json, copy_snippet,
                stock_mode, is_paid, price_usd_cents, price_rub, price_stars, price_bonus_stars,
                activation_url, guide_url, is_active
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20)
            RETURNING id
            """,
            category_id,
            title.strip(),
            description.strip(),
            cover_photo_id,
            (icon_emoji_id or "").strip(),
            content_text.strip(),
            instruction_text.strip(),
            file_id,
            file_type,
            (attachments_json or "[]").strip() or "[]",
            copy_snippet.strip(),
            stock_mode,
            is_paid,
            max(0, int(price_usd_cents)),
            max(0, int(price_rub)),
            max(0, int(price_stars)),
            max(0, int(price_bonus_stars)),
            (activation_url or "").strip(),
            (guide_url or "").strip(),
            bool(is_active),
        )
        return int(item_id)

    async def duplicate_item(self, item_id: int) -> int | None:
        """Создаёт скрытую копию товара без склада и счётчиков."""
        pool = self._require_pool()
        new_id = await pool.fetchval(
            """
            INSERT INTO items (
                category_id, title, description, cover_photo_id, icon_emoji_id,
                content_text, instruction_text, file_id, file_type, attachments_json, copy_snippet,
                stock_mode, is_paid, price_usd_cents, price_rub, price_stars,
                price_bonus_stars, bulk_discounts_json, activation_url, guide_url,
                claims_count, is_active, sort_order
            )
            SELECT
                category_id, title || ' (копия)', description, cover_photo_id, icon_emoji_id,
                content_text, instruction_text, file_id, file_type, attachments_json, copy_snippet,
                stock_mode, is_paid, price_usd_cents, price_rub, price_stars,
                price_bonus_stars, bulk_discounts_json, activation_url, guide_url,
                0, FALSE, sort_order
            FROM items
            WHERE id = $1
            RETURNING id
            """,
            item_id,
        )
        return int(new_id) if new_id is not None else None

    async def update_item_field(self, item_id: int, field: str, value: Any) -> None:
        if field not in ALLOWED_ITEM_FIELDS:
            raise ValueError(f"Forbidden field update: {field}")
        pool = self._require_pool()
        await pool.execute(
            f"UPDATE items SET {field} = $1 WHERE id = $2",
            value,
            item_id,
        )

    async def update_item_attachments(
        self,
        item_id: int,
        attachments_json: str,
        first_file_id: str = "",
        first_file_type: str = "",
    ) -> None:
        """Сохраняет список вложений и синхронизирует legacy-поля file_id/file_type."""
        pool = self._require_pool()
        await pool.execute(
            """
            UPDATE items
            SET attachments_json = $1, file_id = $2, file_type = $3
            WHERE id = $4
            """,
            (attachments_json or "[]").strip() or "[]",
            first_file_id,
            first_file_type,
            item_id,
        )

    async def add_stock_items(self, item_id: int, payloads: list[str]) -> tuple[int, int]:
        """Добавляет уникальные строки/ключи на склад (дедупликация включая ранее проданные). Возвращает (добавлено, всего_в_наличии)."""
        seen: set[str] = set()
        clean: list[str] = []
        for raw in payloads:
            s = (raw or "").replace("\x00", "").strip()
            if s and s not in seen:
                seen.add(s)
                clean.append(s)
        if not clean:
            avail = await self.get_stock_count(item_id)
            return 0, avail

        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                # Блокируем строку товара для защиты от конкурентной загрузки дублей
                await conn.execute("SELECT id FROM items WHERE id = $1 FOR UPDATE", item_id)
                existing_rows = await conn.fetch(
                    """
                    SELECT payload FROM item_stock
                    WHERE item_id = $1 AND payload = ANY($2::text[])
                    """,
                    item_id,
                    clean,
                )
                existing_set = {str(r["payload"]) for r in existing_rows}
                to_insert = [line for line in clean if line not in existing_set]
                if to_insert:
                    await conn.executemany(
                        "INSERT INTO item_stock (item_id, payload) VALUES ($1, $2)",
                        [(item_id, line) for line in to_insert],
                    )
                await conn.execute(
                    "UPDATE items SET stock_mode = 'keys' WHERE id = $1 AND stock_mode = 'unlimited'",
                    item_id,
                )
                avail = await conn.fetchval(
                    "SELECT COUNT(*) FROM item_stock WHERE item_id = $1 AND is_sold = FALSE",
                    item_id,
                )
                return len(to_insert), int(avail or 0)

    async def get_stock_count(self, item_id: int) -> int:
        pool = self._require_pool()
        cnt = await pool.fetchval(
            "SELECT COUNT(*) FROM item_stock WHERE item_id = $1 AND is_sold = FALSE",
            item_id,
        )
        return int(cnt or 0)

    async def get_unsold_stock_page(
        self, item_id: int, limit: int = 10, offset: int = 0
    ) -> tuple[list[dict[str, Any]], int, int]:
        """Возвращает (список_кодов_на_странице, всего_в_наличии, всего_выдано)."""
        pool = self._require_pool()
        counts = await pool.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE is_sold = FALSE) AS unsold_cnt,
                COUNT(*) FILTER (WHERE is_sold = TRUE) AS sold_cnt
            FROM item_stock
            WHERE item_id = $1
            """,
            item_id,
        )
        unsold_cnt = int(counts["unsold_cnt"] or 0) if counts else 0
        sold_cnt = int(counts["sold_cnt"] or 0) if counts else 0
        rows = await pool.fetch(
            """
            SELECT id, payload, created_at
            FROM item_stock
            WHERE item_id = $1 AND is_sold = FALSE
            ORDER BY id ASC
            LIMIT $2 OFFSET $3
            """,
            item_id,
            max(1, int(limit)),
            max(0, int(offset)),
        )
        return [dict(r) for r in rows], unsold_cnt, sold_cnt

    async def delete_stock_row(self, stock_id: int, item_id: int) -> str | None:
        """Удаляет один непроданный код по его ID. Возвращает удалённый payload или None."""
        pool = self._require_pool()
        payload = await pool.fetchval(
            """
            DELETE FROM item_stock
            WHERE id = $1 AND item_id = $2 AND is_sold = FALSE
            RETURNING payload
            """,
            stock_id,
            item_id,
        )
        return str(payload) if payload is not None else None

    async def delete_stock_by_payloads(
        self, item_id: int, payloads: list[str]
    ) -> tuple[int, list[str]]:
        """Удаляет непроданные коды по точному совпадению строк. Возвращает (удалено, не_найденные)."""
        clean = list(dict.fromkeys(p.strip() for p in payloads if p.strip()))
        if not clean:
            return 0, []
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            DELETE FROM item_stock
            WHERE item_id = $1 AND is_sold = FALSE AND payload = ANY($2::text[])
            RETURNING payload
            """,
            item_id,
            clean,
        )
        deleted_set = {str(r["payload"]) for r in rows}
        not_found = [c for c in clean if c not in deleted_set]
        return len(rows), not_found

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
                   COALESCE(c.title, '') AS category_title,
                   (SELECT COUNT(*) FROM item_stock s WHERE s.item_id = i.id AND s.is_sold = FALSE) AS stock_count
            FROM items i
            LEFT JOIN categories c ON c.id = i.category_id
        """
        if category_id is not None:
            rows = await pool.fetch(
                base_select
                + """
                WHERE i.is_active = TRUE
                  AND i.is_paid = $1
                  AND i.category_id = $2
                  AND (c.id IS NULL OR c.is_active = TRUE)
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
                WHERE i.is_active = TRUE
                  AND i.is_paid = $1
                  AND (c.id IS NULL OR c.is_active = TRUE)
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
                   c.title AS category_title,
                   (SELECT COUNT(*) FROM item_stock s WHERE s.item_id = i.id AND s.is_sold = FALSE) AS stock_count
            FROM items i
            LEFT JOIN categories c ON c.id = i.category_id
            WHERE i.is_active = TRUE
              AND i.price_bonus_stars > 0
              AND (c.id IS NULL OR c.is_active = TRUE)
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

    async def get_items_admin_page(
        self,
        offset: int = 0,
        limit: int = 15,
        category_id: int | None = None,
        query: str = "",
    ) -> tuple[list[dict[str, Any]], int]:
        pool = self._require_pool()
        conditions: list[str] = []
        params: list[Any] = []

        if category_id is not None:
            if category_id == 0:
                conditions.append("i.category_id IS NULL")
            else:
                params.append(int(category_id))
                conditions.append(f"i.category_id = ${len(params)}")

        q = (query or "").strip()
        if q:
            q_num = q.lstrip("#")
            parsed_id = parse_pos_int(q_num)
            escaped_q = f"%{escape_ilike(q)}%"
            if parsed_id is not None and q.startswith("#"):
                params.append(parsed_id)
                conditions.append(f"i.id = ${len(params)}")
            elif parsed_id is not None:
                params.append(parsed_id)
                id_idx = len(params)
                params.append(escaped_q)
                like_idx = len(params)
                conditions.append(f"(i.id = ${id_idx} OR i.title ILIKE ${like_idx} ESCAPE '\\')")
            else:
                params.append(escaped_q)
                conditions.append(f"i.title ILIKE ${len(params)} ESCAPE '\\'")

        where_sql = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        total = int(
            await pool.fetchval(
                f"SELECT COUNT(*) FROM items i {where_sql}",
                *params,
            )
            or 0
        )

        lim_idx = len(params) + 1
        off_idx = len(params) + 2
        rows = await pool.fetch(
            f"""
            SELECT i.*,
                   c.title AS category_title,
                   (SELECT COUNT(*) FROM item_stock s WHERE s.item_id = i.id AND s.is_sold = FALSE) AS stock_count
            FROM items i
            LEFT JOIN categories c ON c.id = i.category_id
            {where_sql}
            ORDER BY i.is_paid DESC, i.sort_order ASC, i.id DESC
            LIMIT ${lim_idx} OFFSET ${off_idx}
            """,
            *params,
            max(1, int(limit)),
            max(0, int(offset)),
        )
        return [dict(r) for r in rows], total

    async def search_catalog_items(
        self, query: str, limit: int = 20
    ) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return []
        pool = self._require_pool()
        pattern = f"%{escape_ilike(q)}%"
        rows = await pool.fetch(
            """
            SELECT i.*,
                   COALESCE(c.title, '') AS category_title,
                   (SELECT COUNT(*) FROM item_stock s WHERE s.item_id = i.id AND s.is_sold = FALSE) AS stock_count
            FROM items i
            LEFT JOIN categories c ON c.id = i.category_id
            WHERE i.is_active = TRUE
              AND (c.id IS NULL OR c.is_active = TRUE)
              AND (i.title ILIKE $1 ESCAPE '\\' OR i.description ILIKE $1 ESCAPE '\\')
            ORDER BY i.is_paid DESC, i.sort_order ASC, i.id DESC
            LIMIT $2
            """,
            pattern,
            max(1, int(limit)),
        )
        return [dict(r) for r in rows]

    async def delete_item(self, item_id: int) -> bool:
        """
        Удаляет товар. Если по товару существуют заказы (оплаченные/ожидающие/pending),
        НЕ стирает историю заказов, а архивирует (is_active = FALSE) и возвращает False.
        Возвращает True, если товар был удалён полностью.
        """
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                has_orders = await conn.fetchval(
                    "SELECT 1 FROM orders WHERE item_id = $1 LIMIT 1",
                    item_id,
                )
                if has_orders:
                    await conn.execute(
                        "UPDATE items SET is_active = FALSE WHERE id = $1",
                        item_id,
                    )
                    return False
                await conn.execute("DELETE FROM items WHERE id = $1", item_id)
                return True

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
            SELECT i.*,
                   c.title AS category_title,
                   ui.access_type,
                   ui.created_at AS granted_at
            FROM user_items ui
            JOIN items i ON i.id = ui.item_id
            LEFT JOIN categories c ON c.id = i.category_id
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

        # Фоллбэк: диапазон 101..999 с проверкой занятости
        for off in range(101, 1000):
            if off % 10 != 0 and (base_milli + off) not in used:
                return base_milli + off
        for off in range(1001, 5000):
            if (base_milli + off) not in used:
                return base_milli + off
        return base_milli + random.randint(5001, 9999)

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

    async def set_order_external_invoice(
        self, order_id: int, external_invoice_id: str
    ) -> None:
        pool = self._require_pool()
        await pool.execute(
            "UPDATE orders SET external_invoice_id = $2, updated_at = NOW() WHERE id = $1",
            order_id,
            external_invoice_id.strip(),
        )

    async def get_order_by_external_invoice_id(
        self, external_invoice_id: str
    ) -> dict[str, Any] | None:
        ext_id = external_invoice_id.strip()
        if not ext_id:
            return None
        pool = self._require_pool()
        row = await pool.fetchrow(
            """
            SELECT o.*, COALESCE(i.title, 'Пополнение баланса') AS item_title,
                   COALESCE(u.username, '') AS username,
                   COALESCE(u.full_name, '') AS full_name
            FROM orders o
            LEFT JOIN items i ON i.id = o.item_id
            LEFT JOIN users u ON u.user_id = o.user_id
            WHERE o.external_invoice_id IN ($1, $2)
            ORDER BY o.id DESC
            LIMIT 1
            """,
            ext_id,
            f"platega:{ext_id}",
        )
        return dict(row) if row else None

    async def get_active_platega_orders(self) -> list[dict[str, Any]]:
        """Помечает просроченные счета как expired и возвращает активные pending-заказы Platega."""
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
              AND o.payment_method = 'platega'
              AND o.external_invoice_id != ''
            ORDER BY o.created_at ASC
            """
        )
        return [dict(r) for r in rows]

    async def mark_order_status_if_pending(
        self, order_id: int, new_status: str
    ) -> bool:
        pool = self._require_pool()
        val = await pool.fetchval(
            """
            UPDATE orders
            SET status = $2, updated_at = NOW()
            WHERE id = $1 AND status = 'pending'
            RETURNING id
            """,
            order_id,
            new_status,
        )
        return val is not None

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
        Атомарно блокирует pending-заказ, фиксирует tx_id в used_payment_txs (защита от повторного зачёта)
        и завершает заказ (выдача ключей со склада с учётом FIFO-очереди или пополнение баланса).
        Никогда не бросает RuntimeError на уже истёкшем/отменённом заказе — возвращает (None, []).
        """
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                # 1. Сначала блокируем заказ — избегаем RuntimeError и грязных откатов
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

                # 2. Фиксируем tx_id атомарно (защита от replay/дублей)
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

                order = dict(order_row)
                claimed_keys: list[str] = []
                delivery_status = "delivered"
                reserved_count = 0
                missing_count = 0

                if order["order_type"] == "topup":
                    topup_amt = max(0, int(order["amount"]))
                    await conn.execute(
                        "UPDATE users SET balance_cents = balance_cents + $2 WHERE user_id = $1",
                        order["user_id"],
                        topup_amt,
                    )
                elif order["item_id"] is not None:
                    item_row = await conn.fetchrow(
                        "SELECT stock_mode, is_paid FROM items WHERE id = $1",
                        order["item_id"],
                    )
                    qty = max(1, int(order.get("quantity") or 1))
                    is_keys = bool(item_row) and is_stock_based(item_row)
                    if is_keys:
                        has_waiting = await conn.fetchval(
                            """
                            SELECT 1 FROM orders
                            WHERE item_id = $1 AND status = 'paid' AND delivery_status = 'waiting_codes'
                            LIMIT 1
                            """,
                            order["item_id"],
                        )
                        if has_waiting:
                            delivery_status = "waiting_codes"
                            missing_count = qty
                        else:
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
                            reserved_count = len(stock_rows)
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
                            if reserved_count < qty:
                                delivery_status = "waiting_codes"
                                missing_count = qty - reserved_count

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

                delivered_out = claimed_keys if delivery_status == "delivered" else []
                delivered_str = encode_delivered_payload(delivered_out)
                await conn.execute(
                    """
                    UPDATE orders
                    SET status = 'paid',
                        delivery_status = $2,
                        external_invoice_id = CASE WHEN external_invoice_id = '' THEN $3 ELSE external_invoice_id END,
                        delivered_payload = $4,
                        updated_at = NOW()
                    WHERE id = $1
                    """,
                    order_id,
                    delivery_status,
                    tx_id,
                    delivered_str,
                )
                order["status"] = "paid"
                order["delivery_status"] = delivery_status
                if not order.get("external_invoice_id"):
                    order["external_invoice_id"] = tx_id
                order["delivered_payload"] = delivered_str
                order["reserved_count"] = reserved_count
                order["missing_count"] = missing_count
                return order, delivered_out

    async def create_and_complete_stars_order(
        self,
        *,
        user_id: int,
        item_id: int | None,
        order_type: str,
        amount: int,
        currency: str,
        quantity: int,
        charge_id: str,
    ) -> tuple[dict[str, Any] | None, list[str], bool]:
        """
        Идемпотентное создание и завершение заказа Telegram Stars по telegram_payment_charge_id.
        Возвращает (order, delivered_keys, is_duplicate).
        """
        tx_id = f"stars:{charge_id}"
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                exists_tx = await conn.fetchval(
                    "SELECT 1 FROM used_payment_txs WHERE tx_id = $1",
                    tx_id,
                )
                if exists_tx:
                    return None, [], True

                qty = max(1, int(quantity))
                code = generate_order_code()
                order_id = await conn.fetchval(
                    """
                    INSERT INTO orders (
                        order_code, order_type, user_id, item_id, quantity,
                        payment_method, amount, currency, status,
                        external_invoice_id, receipt_note
                    )
                    VALUES ($1, $2, $3, $4, $5, 'stars', $6, $7, 'pending', $8, $9)
                    RETURNING id
                    """,
                    code,
                    order_type,
                    user_id,
                    item_id,
                    qty,
                    max(0, int(amount)),
                    currency,
                    tx_id,
                    charge_id,
                )
                inserted_tx = await conn.fetchval(
                    """
                    INSERT INTO used_payment_txs (tx_id, provider, order_id)
                    VALUES ($1, 'telegram_stars', $2)
                    ON CONFLICT (tx_id) DO NOTHING
                    RETURNING tx_id
                    """,
                    tx_id,
                    int(order_id),
                )
                if not inserted_tx:
                    await conn.execute("DELETE FROM orders WHERE id = $1", int(order_id))
                    return None, [], True

        order, delivered = await self.complete_order_atomically(int(order_id))
        return order, delivered, False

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
            WHERE id = $1 AND status = 'pending'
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
                delivery_status = "delivered"
                reserved_count = 0
                missing_count = 0

                if order["order_type"] == "topup":
                    topup_amt = max(0, int(order["amount"]))
                    await conn.execute(
                        "UPDATE users SET balance_cents = balance_cents + $2 WHERE user_id = $1",
                        order["user_id"],
                        topup_amt,
                    )
                elif order["item_id"] is not None:
                    item_row = await conn.fetchrow(
                        "SELECT stock_mode, is_paid FROM items WHERE id = $1",
                        order["item_id"],
                    )
                    qty = max(1, int(order.get("quantity") or 1))
                    is_keys = bool(item_row) and is_stock_based(item_row)
                    if is_keys:
                        has_waiting = await conn.fetchval(
                            """
                            SELECT 1 FROM orders
                            WHERE item_id = $1 AND status = 'paid' AND delivery_status = 'waiting_codes'
                            LIMIT 1
                            """,
                            order["item_id"],
                        )
                        if has_waiting:
                            delivery_status = "waiting_codes"
                            missing_count = qty
                        else:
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
                            reserved_count = len(stock_rows)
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
                            if reserved_count < qty:
                                delivery_status = "waiting_codes"
                                missing_count = qty - reserved_count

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

                delivered_out = claimed_keys if delivery_status == "delivered" else []
                delivered_str = encode_delivered_payload(delivered_out)
                await conn.execute(
                    """
                    UPDATE orders
                    SET status = 'paid',
                        delivery_status = $2,
                        reviewed_by = $3,
                        delivered_payload = $4,
                        updated_at = NOW()
                    WHERE id = $1
                    """,
                    order_id,
                    delivery_status,
                    reviewer_id,
                    delivered_str,
                )
                order["status"] = "paid"
                order["delivery_status"] = delivery_status
                order["delivered_payload"] = delivered_str
                order["reserved_count"] = reserved_count
                order["missing_count"] = missing_count
                return order, delivered_out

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

    # --- Очередь заказов, ожидающих пополнения кодов (waiting_codes) ---

    async def get_waiting_code_orders(
        self, item_id: int | None = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        """Оплаченные заказы, которым не хватило кодов на складе (FIFO)."""
        pool = self._require_pool()
        if item_id is not None:
            rows = await pool.fetch(
                """
                SELECT o.*,
                       COALESCE(i.title, 'Товар') AS item_title,
                       COALESCE(i.stock_mode, 'keys') AS stock_mode,
                       COALESCE(i.price_usd_cents, 0) AS item_price_usd_cents,
                       COALESCE(u.username, '') AS username,
                       COALESCE(u.full_name, '') AS full_name,
                       (SELECT COUNT(*)::int FROM item_stock s WHERE s.order_id = o.id AND s.is_sold = TRUE) AS reserved_count
                FROM orders o
                LEFT JOIN items i ON i.id = o.item_id
                LEFT JOIN users u ON u.user_id = o.user_id
                WHERE o.status = 'paid'
                  AND o.order_type = 'item'
                  AND o.delivery_status = 'waiting_codes'
                  AND o.item_id = $1
                ORDER BY o.created_at ASC, o.id ASC
                LIMIT $2
                """,
                item_id,
                limit,
            )
        else:
            rows = await pool.fetch(
                """
                SELECT o.*,
                       COALESCE(i.title, 'Товар') AS item_title,
                       COALESCE(i.stock_mode, 'keys') AS stock_mode,
                       COALESCE(i.price_usd_cents, 0) AS item_price_usd_cents,
                       COALESCE(u.username, '') AS username,
                       COALESCE(u.full_name, '') AS full_name,
                       (SELECT COUNT(*)::int FROM item_stock s WHERE s.order_id = o.id AND s.is_sold = TRUE) AS reserved_count
                FROM orders o
                LEFT JOIN items i ON i.id = o.item_id
                LEFT JOIN users u ON u.user_id = o.user_id
                WHERE o.status = 'paid'
                  AND o.order_type = 'item'
                  AND o.delivery_status = 'waiting_codes'
                ORDER BY o.created_at ASC, o.id ASC
                LIMIT $1
                """,
                limit,
            )
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            qty = max(1, int(d.get("quantity") or 1))
            res = int(d.get("reserved_count") or 0)
            d["missing_count"] = max(0, qty - res)
            result.append(d)
        return result

    async def count_waiting_code_orders(self, item_id: int | None = None) -> int:
        pool = self._require_pool()
        if item_id is not None:
            val = await pool.fetchval(
                """
                SELECT COUNT(*)
                FROM orders
                WHERE status = 'paid'
                  AND order_type = 'item'
                  AND delivery_status = 'waiting_codes'
                  AND item_id = $1
                """,
                item_id,
            )
        else:
            val = await pool.fetchval(
                """
                SELECT COUNT(*)
                FROM orders
                WHERE status = 'paid'
                  AND order_type = 'item'
                  AND delivery_status = 'waiting_codes'
                """
            )
        return int(val or 0)

    async def get_user_waiting_code_orders(self, user_id: int) -> list[dict[str, Any]]:
        """Оплаченные заказы пользователя, ожидающие пополнения кодов."""
        pool = self._require_pool()
        rows = await pool.fetch(
            """
            SELECT o.*,
                   COALESCE(i.title, 'Товар') AS item_title,
                   COALESCE(i.stock_mode, 'keys') AS stock_mode,
                   (SELECT COUNT(*)::int FROM item_stock s WHERE s.order_id = o.id AND s.is_sold = TRUE) AS reserved_count
            FROM orders o
            LEFT JOIN items i ON i.id = o.item_id
            WHERE o.user_id = $1
              AND o.status = 'paid'
              AND o.order_type = 'item'
              AND o.delivery_status = 'waiting_codes'
            ORDER BY o.created_at DESC
            """,
            user_id,
        )
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            qty = max(1, int(d.get("quantity") or 1))
            res = int(d.get("reserved_count") or 0)
            d["missing_count"] = max(0, qty - res)
            result.append(d)
        return result

    async def get_order_reserved_stock_count(self, order_id: int) -> int:
        pool = self._require_pool()
        val = await pool.fetchval(
            "SELECT COUNT(*) FROM item_stock WHERE order_id = $1 AND is_sold = TRUE",
            order_id,
        )
        return int(val or 0)

    async def fulfill_waiting_orders_for_item(self, item_id: int) -> dict[str, Any]:
        """
        Атомарно распределяет появившиеся на складе коды по ожидающим заказам товара (FIFO).
        Полностью укомплектованные заказы переводит в delivery_status='delivered'.
        Возвращает {"fulfilled": [{"order": ..., "keys": [...]}], "still_waiting": [...], "stock_left": int}.
        """
        pool = self._require_pool()
        fulfilled: list[dict[str, Any]] = []
        still_waiting: list[dict[str, Any]] = []

        async with pool.acquire() as conn:
            async with conn.transaction():
                waiting_rows = await conn.fetch(
                    """
                    SELECT o.*,
                           COALESCE(i.title, 'Товар') AS item_title,
                           COALESCE(u.username, '') AS username,
                           COALESCE(u.full_name, '') AS full_name
                    FROM orders o
                    LEFT JOIN items i ON i.id = o.item_id
                    LEFT JOIN users u ON u.user_id = o.user_id
                    WHERE o.item_id = $1
                      AND o.status = 'paid'
                      AND o.order_type = 'item'
                      AND o.delivery_status = 'waiting_codes'
                    ORDER BY o.created_at ASC, o.id ASC
                    FOR UPDATE OF o
                    """,
                    item_id,
                )

                for row in waiting_rows:
                    order = dict(row)
                    oid = int(order["id"])
                    uid = int(order["user_id"])
                    qty = max(1, int(order.get("quantity") or 1))

                    reserved_cnt = int(
                        await conn.fetchval(
                            "SELECT COUNT(*) FROM item_stock WHERE order_id = $1 AND is_sold = TRUE",
                            oid,
                        )
                        or 0
                    )
                    need = max(0, qty - reserved_cnt)

                    if need > 0:
                        stock_rows = await conn.fetch(
                            """
                            SELECT id, payload FROM item_stock
                            WHERE item_id = $1 AND is_sold = FALSE
                            ORDER BY id ASC
                            LIMIT $2
                            FOR UPDATE SKIP LOCKED
                            """,
                            item_id,
                            need,
                        )
                        if stock_rows:
                            await conn.execute(
                                """
                                UPDATE item_stock
                                SET is_sold = TRUE, sold_to_user_id = $2, order_id = $3, sold_at = NOW()
                                WHERE id = ANY($1::int[])
                                """,
                                [r["id"] for r in stock_rows],
                                uid,
                                oid,
                            )
                            reserved_cnt += len(stock_rows)

                    if reserved_cnt >= qty:
                        all_rows = await conn.fetch(
                            "SELECT payload FROM item_stock WHERE order_id = $1 AND is_sold = TRUE ORDER BY id ASC",
                            oid,
                        )
                        all_keys = [
                            str(r["payload"]).strip()
                            for r in all_rows
                            if str(r["payload"]).strip()
                        ]
                        delivered_str = encode_delivered_payload(all_keys)
                        await conn.execute(
                            """
                            UPDATE orders
                            SET delivery_status = 'delivered',
                                delivered_payload = $2,
                                updated_at = NOW()
                            WHERE id = $1
                            """,
                            oid,
                            delivered_str,
                        )
                        order["delivery_status"] = "delivered"
                        order["delivered_payload"] = delivered_str
                        fulfilled.append({"order": order, "keys": all_keys})
                    else:
                        still_waiting.append(
                            {
                                "order_id": oid,
                                "order_code": str(order.get("order_code") or oid),
                                "missing": qty - reserved_cnt,
                            }
                        )

                stock_left = int(
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM item_stock WHERE item_id = $1 AND is_sold = FALSE",
                        item_id,
                    )
                    or 0
                )

        return {
            "fulfilled": fulfilled,
            "still_waiting": still_waiting,
            "stock_left": stock_left,
        }

    async def refund_waiting_order(
        self,
        order_id: int,
        admin_id: int,
        *,
        refund_usd_cents: int = 0,
        refund_bonus_stars: int = 0,
        allow_delivered: bool = False,
    ) -> dict[str, Any] | None:
        """
        Атомарно отменяет оплаченный заказ:
        - для waiting_codes освобождает частично зарезервированные коды обратно на склад;
        - возвращает средства на баланс или бонусы (если указано);
        - откатывает начисленные за этот заказ бонусы (покупателю и рефереру) и paid_orders_count.
        """
        pool = self._require_pool()
        settings = await self.get_all_settings()
        async with pool.acquire() as conn:
            async with conn.transaction():
                if allow_delivered:
                    row = await conn.fetchrow(
                        """
                        SELECT * FROM orders
                        WHERE id = $1 AND status = 'paid' AND order_type = 'item'
                        FOR UPDATE
                        """,
                        order_id,
                    )
                else:
                    row = await conn.fetchrow(
                        """
                        SELECT * FROM orders
                        WHERE id = $1 AND status = 'paid' AND delivery_status = 'waiting_codes'
                        FOR UPDATE
                        """,
                        order_id,
                    )
                if not row:
                    return None

                # Сразу переводим заказ в 'refunded' — защищает от гонки двух возвратов при проверке other_paid
                updated = await conn.fetchrow(
                    """
                    UPDATE orders
                    SET status = 'refunded',
                        delivery_status = 'cancelled',
                        reviewed_by = $2,
                        updated_at = NOW()
                    WHERE id = $1
                    RETURNING *
                    """,
                    order_id,
                    admin_id,
                )
                if not updated:
                    return None

                prev_delivery_status = str(row["delivery_status"] or "")
                if prev_delivery_status == "waiting_codes":
                    await conn.execute(
                        """
                        UPDATE item_stock
                        SET is_sold = FALSE, sold_to_user_id = NULL, order_id = NULL, sold_at = NULL
                        WHERE order_id = $1 AND is_sold = TRUE
                        """,
                        order_id,
                    )

                uid = int(row["user_id"])
                item_id = int(row["item_id"]) if row["item_id"] is not None else None
                qty = max(1, int(row["quantity"] or 1))

                # Единый порядок блокировок: сначала users, затем items (предотвращает deadlock с покупками)
                if refund_bonus_stars > 0:
                    await conn.execute(
                        "UPDATE users SET bonus_stars = bonus_stars + $2 WHERE user_id = $1",
                        uid,
                        int(refund_bonus_stars),
                    )
                    await conn.execute(
                        """
                        INSERT INTO bonus_transactions (user_id, amount, reason, order_id)
                        VALUES ($1, $2, 'order_refund', $3)
                        """,
                        uid,
                        int(refund_bonus_stars),
                        order_id,
                    )
                if refund_usd_cents > 0:
                    await conn.execute(
                        "UPDATE users SET balance_cents = balance_cents + $2 WHERE user_id = $1",
                        uid,
                        int(refund_usd_cents),
                    )

                revoked = {"buyer_clawback": 0, "referrer_id": None, "ref_clawback": 0}
                if row["order_type"] == "item" and row["payment_method"] != "bonus":
                    revoked = await self._revoke_purchase_bonuses_in_tx(
                        conn, order_id, uid, settings
                    )

                if item_id is not None:
                    await conn.execute(
                        "UPDATE items SET claims_count = GREATEST(0, claims_count - $2) WHERE id = $1",
                        item_id,
                        qty,
                    )
                    other_paid = await conn.fetchval(
                        """
                        SELECT 1 FROM orders
                        WHERE user_id = $1 AND item_id = $2 AND status = 'paid' AND id != $3
                        LIMIT 1
                        """,
                        uid,
                        item_id,
                        order_id,
                    )
                    if not other_paid:
                        await conn.execute(
                            "DELETE FROM user_items WHERE user_id = $1 AND item_id = $2 AND access_type != 'free'",
                            uid,
                            item_id,
                        )

                res_dict = dict(updated)
                res_dict["revoked_bonuses"] = revoked
                return res_dict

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
