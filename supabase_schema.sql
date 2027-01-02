-- Схема таблиц для Supabase (PostgreSQL)
-- Бот автоматически проверяет и создает все таблицы и колонки при запуске.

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

CREATE TABLE IF NOT EXISTS categories (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    section TEXT NOT NULL DEFAULT 'guides', -- 'guides' | 'shop'
    icon TEXT NOT NULL DEFAULT '',
    banner_photo_id TEXT NOT NULL DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS items (
    id SERIAL PRIMARY KEY,
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    cover_photo_id TEXT NOT NULL DEFAULT '',
    icon_emoji_id TEXT NOT NULL DEFAULT '',
    content_text TEXT NOT NULL DEFAULT '',
    instruction_text TEXT NOT NULL DEFAULT '',
    file_id TEXT NOT NULL DEFAULT '',
    file_type TEXT NOT NULL DEFAULT '',
    attachments_json TEXT NOT NULL DEFAULT '[]',
    copy_snippet TEXT NOT NULL DEFAULT '',
    stock_mode TEXT NOT NULL DEFAULT 'unlimited', -- 'unlimited' (гайды) | 'keys' (коды/CDK) | 'accounts' (аккаунты) | 'links' (уникальные ссылки) | 'digital' (общий цифровой товар)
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
    order_type TEXT NOT NULL DEFAULT 'item', -- 'item' | 'topup'
    user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    item_id INTEGER REFERENCES items(id) ON DELETE SET NULL,
    quantity INTEGER NOT NULL DEFAULT 1,
    payment_method TEXT NOT NULL,            -- 'stars' | 'cryptobot' | 'balance' | 'bonus' | 'manual' | 'trc20' | 'bep20' | 'binance_uid'
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL,                  -- 'XTR' | 'USD_CENTS' | 'BONUS' | 'RUB'
    expected_amount_milli BIGINT NOT NULL DEFAULT 0,
    expires_at TIMESTAMPTZ,
    invoice_chat_id BIGINT,
    invoice_message_id BIGINT,
    status TEXT NOT NULL DEFAULT 'pending',  -- 'pending' | 'paid' | 'rejected' | 'cancelled' | 'expired' | 'refunded'
    delivery_status TEXT NOT NULL DEFAULT 'delivered', -- 'delivered' | 'waiting_codes' | 'cancelled'
    external_invoice_id TEXT NOT NULL DEFAULT '',
    delivered_payload TEXT NOT NULL DEFAULT '',
    receipt_file_id TEXT NOT NULL DEFAULT '',
    receipt_file_type TEXT NOT NULL DEFAULT '',
    receipt_note TEXT NOT NULL DEFAULT '',
    reviewed_by BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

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

REVOKE ALL ON TABLE bot_settings, users, categories, items, item_stock, user_items, orders, used_payment_txs, bonus_transactions, bot_fsm_states FROM anon, authenticated;
