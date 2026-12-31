import hashlib
import hmac
import json
import logging
import urllib.parse
from aiohttp import web
from aiogram import Bot
from aiogram.enums import ButtonStyle
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InlineQueryResultCachedPhoto,
    InputTextMessageContent,
)

from app.config import Config
from app.database import Database

logger = logging.getLogger(__name__)

SHARE_CARD_CAPTION = (
    "🎅 <b>Новогодняя раздача ИИ-подписок!</b>\n\n"
    "🎁 Раздаём подписки <b>ChatGPT Plus</b>, <b>Google AI (Gemini)</b> "
    "и закрытые ИИ-материалы абсолютно бесплатно!\n\n"
    "👋 <i>Залетай по кнопке ниже, подписывайся на канал и забирай подарок за приглашённых друзей!</i>"
)

SHARE_FALLBACK_TEXT = (
    "🎁 Новогодняя раздача ИИ-подписок! Забирай ChatGPT Plus, Google AI (Gemini) "
    "и бесплатные гайды по ИИ за бонусы в боте!"
)


def sign_share_card_uid(bot_token: str, user_id: int) -> str:
    return hmac.new(
        bot_token.encode("utf-8"),
        f"share_card:{int(user_id)}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:24]


def verify_share_card_uid(bot_token: str, user_id: int, sig: str) -> bool:
    if not sig or user_id <= 0:
        return False
    expected = sign_share_card_uid(bot_token, user_id)
    return hmac.compare_digest(expected, sig.strip())


def build_share_card_webapp_url(
    public_web_url: str, bot_token: str, user_id: int
) -> str:
    base = (public_web_url or "").strip().rstrip("/")
    if not base.startswith("https://") or not bot_token or user_id <= 0:
        return ""
    sig = sign_share_card_uid(bot_token, user_id)
    return f"{base}/share-card?uid={int(user_id)}&sig={sig}"


def build_card_reply_markup(
    ref_link: str, styled: bool = True
) -> InlineKeyboardMarkup:
    btn_kwargs: dict = {
        "text": "🎁 Забрать подарок",
        "url": ref_link,
    }
    if styled:
        btn_kwargs["style"] = ButtonStyle.DANGER
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(**btn_kwargs)]]
    )


async def create_prepared_share_card_id(
    bot: Bot,
    db: Database,
    user_id: int,
    bot_username: str,
) -> str:
    ref_link = f"https://t.me/{bot_username}?start=ny_ref_{user_id}"
    settings = await db.get_all_settings()
    card_photo_id = (
        settings.get("share_card_photo_id", "").strip()
        or settings.get("exchange_photo_id", "").strip()
        or settings.get("bonus_banner_photo_id", "").strip()
    )

    if card_photo_id:
        for styled in (True, False):
            try:
                res = InlineQueryResultCachedPhoto(
                    id=f"ny_prep_{user_id}",
                    photo_file_id=card_photo_id,
                    caption=SHARE_CARD_CAPTION,
                    parse_mode="HTML",
                    reply_markup=build_card_reply_markup(ref_link, styled=styled),
                )
                prep = await bot.save_prepared_inline_message(
                    user_id=user_id,
                    result=res,
                    allow_user_chats=True,
                    allow_group_chats=True,
                    allow_channel_chats=True,
                )
                return prep.id
            except TelegramBadRequest as exc:
                logger.warning("save_prepared_inline_message photo failed (styled=%s): %s", styled, exc)

    try:
        art = InlineQueryResultArticle(
            id=f"ny_prep_art_{user_id}",
            title="🎁 Новогодняя раздача ИИ-подписок!",
            input_message_content=InputTextMessageContent(
                message_text=SHARE_CARD_CAPTION,
                parse_mode="HTML",
                disable_web_page_preview=True,
            ),
            reply_markup=build_card_reply_markup(ref_link, styled=False),
        )
        prep = await bot.save_prepared_inline_message(
            user_id=user_id,
            result=art,
            allow_user_chats=True,
            allow_group_chats=True,
            allow_channel_chats=True,
        )
        return prep.id
    except Exception as exc:
        logger.warning("save_prepared_inline_message article failed: %s", exc)
        return ""


async def handle_share_card_webapp(
    request: web.Request,
    bot: Bot,
    db: Database,
    config: Config,
) -> web.Response:
    raw_uid = (request.query.get("uid") or "").strip()
    sig = (request.query.get("sig") or "").strip()
    if not raw_uid.isdigit() or not verify_share_card_uid(
        config.bot_token, int(raw_uid), sig
    ):
        return web.Response(
            text="Недействительная ссылка карточки.",
            status=403,
            content_type="text/plain",
            charset="utf-8",
        )

    uid = int(raw_uid)
    me = await bot.get_me()
    bot_uname = me.username or "neuro_admin_store_bot"
    ref_link = f"https://t.me/{bot_uname}?start=ny_ref_{uid}"
    fallback_url = (
        f"https://t.me/share/url?url={urllib.parse.quote(ref_link)}"
        f"&text={urllib.parse.quote(SHARE_FALLBACK_TEXT)}"
    )

    prep_id = await create_prepared_share_card_id(bot, db, uid, bot_uname)

    html_page = f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
  <title>Поделиться карточкой</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    body {{
      margin: 0;
      background: var(--tg-theme-bg-color, #17212b);
      color: var(--tg-theme-text-color, #ffffff);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      text-align: center;
    }}
    .wrap {{ padding: 24px; max-width: 320px; }}
    .icon {{ font-size: 40px; margin-bottom: 12px; }}
    .title {{ font-size: 17px; font-weight: 600; margin-bottom: 6px; }}
    .sub {{ font-size: 14px; opacity: 0.72; line-height: 1.4; margin-bottom: 18px; }}
    .btn {{
      display: inline-block;
      padding: 10px 22px;
      border-radius: 10px;
      background: var(--tg-theme-button-color, #2b5278);
      color: var(--tg-theme-button-text-color, #ffffff);
      border: none;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="icon">🎁</div>
    <div class="title">Отправка новогодней карточки</div>
    <div class="sub">Выберите друзей или чат в появившемся окне Telegram</div>
    <button class="btn" id="closeBtn" type="button">Закрыть</button>
  </div>
  <script>
    (function() {{
      var tg = window.Telegram && window.Telegram.WebApp;
      var prepId = {json.dumps(prep_id)};
      var fallbackUrl = {json.dumps(fallback_url)};
      var closeBtn = document.getElementById("closeBtn");
      closeBtn.addEventListener("click", function() {{
        if (tg) tg.close(); else window.close();
      }});
      if (tg) {{
        tg.ready();
        if (prepId && typeof tg.shareMessage === "function") {{
          tg.shareMessage(prepId, function() {{
            tg.close();
          }});
        }} else {{
          tg.openTelegramLink(fallbackUrl);
          tg.close();
        }}
      }} else {{
        window.location.href = fallbackUrl;
      }}
    }})();
  </script>
</body>
</html>"""
    return web.Response(
        text=html_page,
        content_type="text/html",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )
