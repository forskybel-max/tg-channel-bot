import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DEFAULT_WELCOME_TEXT = "<b>Добро пожаловать в НейроАдмин!</b>"

PRIVACY_POLICY_URL = "https://telegra.ph/Politika-konfidencialnosti-12-13-50"
TERMS_OF_SERVICE_URL = "https://telegra.ph/Polzovatelskoe-soglashenie-12-13-26"
ACTIVATION_SITE_URL = "https://neurostore.work.gd/"
ACTIVATION_GUIDE_URL = "https://telegra.ph/Instrukciya-Google-AI-Pro-NeuroAdmin-12-11-2"
TWOFA_SITE_URL = "https://2fa.fun/"
SUPPORT_USERNAME = "@neuroadminhelp"
SUPPORT_URL = "https://t.me/neuroadminhelp"
DEFAULT_MAX_TX_RUB = 10000
DEFAULT_VERIFICATION_CODE = ""
DEFAULT_PLATEGA_API_URL = "https://app.platega.io"
DEFAULT_PUBLIC_WEB_URL = "https://tg-channel-bot-eu-u5rh.onrender.com"

DEFAULT_INFO_TEXT = (
    "ℹ️ <b>О проекте и навигация</b>\n\n"
    "Здесь регулярно выходят практические гайды, чек-листы, полезные материалы и цифровые подписки.\n\n"
    f"• Поддержка и вопросы по заказам: <b>{SUPPORT_USERNAME}</b>\n"
    f"• Максимальная сумма одной транзакции: <b>{DEFAULT_MAX_TX_RUB:,} ₽</b>."
).replace(",", " ")


@dataclass
class Config:
    bot_token: str
    admin_ids: list[int]
    database_url: str
    default_channel_id: str = ""
    default_channel_url: str = ""
    platega_merchant_id: str = ""
    platega_api_secret: str = ""
    platega_api_url: str = DEFAULT_PLATEGA_API_URL
    public_web_url: str = DEFAULT_PUBLIC_WEB_URL


def _parse_admin_ids(raw: str) -> list[int]:
    result: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            result.append(int(part))
    return result


def _normalize_db_url(url: str) -> str:
    url = url.strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    return url


def load_config() -> Config:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    admin_ids_raw = os.getenv("ADMIN_IDS", "").strip()
    database_url = _normalize_db_url(os.getenv("DATABASE_URL", ""))

    missing: list[str] = []
    if not bot_token or "your_bot_token" in bot_token:
        missing.append("BOT_TOKEN (токен нового бота от @BotFather)")
    if not admin_ids_raw or admin_ids_raw == "123456789":
        missing.append("ADMIN_IDS (ваш числовой Telegram ID, можно узнать у @userinfobot)")
    if not database_url or "YOUR-PASSWORD" in database_url:
        missing.append(
            "DATABASE_URL (строка подключения PostgreSQL из Supabase -> Connect -> Transaction/Session Pooler)"
        )

    if missing:
        bullet_list = "\n  - ".join(missing)
        raise ValueError(
            f"Не заполнены обязательные переменные в файле .env:\n  - {bullet_list}\n"
            "Скопируйте .env.example в .env и заполните значения."
        )

    return Config(
        bot_token=bot_token,
        admin_ids=_parse_admin_ids(admin_ids_raw),
        database_url=database_url,
        default_channel_id=os.getenv("CHANNEL_ID", "@neuro_admin_official").strip() or "@neuro_admin_official",
        default_channel_url=os.getenv("CHANNEL_URL", "https://t.me/neuro_admin_official").strip() or "https://t.me/neuro_admin_official",
        platega_merchant_id=os.getenv("PLATEGA_MERCHANT_ID", "").strip(),
        platega_api_secret=os.getenv("PLATEGA_API_SECRET", "").strip(),
        platega_api_url=os.getenv("PLATEGA_API_URL", DEFAULT_PLATEGA_API_URL).strip().rstrip("/") or DEFAULT_PLATEGA_API_URL,
        public_web_url=os.getenv("RENDER_EXTERNAL_URL", DEFAULT_PUBLIC_WEB_URL).strip().rstrip("/") or DEFAULT_PUBLIC_WEB_URL,
    )
